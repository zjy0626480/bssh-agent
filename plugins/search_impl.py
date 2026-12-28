"""web_search：多后端并行搜索 + 查询扩展 + RRF 融合（虚拟机版）。

支持的后端：
  bing          cn.bing.com，中文索引
  bing-global   www.bing.com，国际索引
  duckduckgo    html.duckduckgo.com（部分网络不可达，会自动标记失败）
  tavily        Tavily Search API（需要 .env 里的 TAVILY_API_KEY）

相对单后端搜索，这里做了五层增强：
  1. 查询扩展     把「X 是什么时候发布的」拆出核心词，多路并行扩大召回
  2. 时效性过滤   问题含「最新/今天/新闻」时，Tavily 走 news 主题近 30 天
  3. 结果去噪     剔除广告位、正文为空的条目
  4. 站点限流     同一域名最多占 2 条，避免一个站刷满结果页
  5. 结果缓存     同一问题 5 分钟内重复提问直接命中缓存

所有后端并行执行，按归一化 URL 去重，用 Reciprocal Rank Fusion（RRF）
融合排序，并记录每个后端的耗时、条数和错误，方便展示“多后端融合”的过程。

用法：
    from web_search import search, describe_backends, format_results
    report = search("Python 3.13 发布时间", limit=5)
"""

from __future__ import annotations

import base64
import calendar
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

import requests
from lxml import html as LH

from core import signals

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 dsh-tui-agent/0.3"
)

BING_CN_URL = "https://cn.bing.com/search"
BING_GLOBAL_URL = "https://www.bing.com/search"
DDG_URL = "https://html.duckduckgo.com/html/"
# DuckDuckGo 在部分网络持续超时（每次白等十几秒），本轮熔断后直接跳过；
# 与 Tavily 的失效熔断同一思路，只按进程存活、不跨题写盘。
_DDG_GATE = {"dead_until": 0.0, "reason": ""}
DDG_DEAD_TTL = 900.0


def _ddg_dead_reason() -> str:
    if _DDG_GATE["dead_until"] > time.time():
        return f"DuckDuckGo 暂不可用（{_DDG_GATE['reason']}）"
    return ""


def _note_ddg_dead(reason: str = "超时不可达") -> None:
    _DDG_GATE["dead_until"] = time.time() + DDG_DEAD_TTL
    _DDG_GATE["reason"] = reason

DEFAULT_BACKENDS = "bocha,firecrawl,tavily,bing,bing-global"

_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")


def is_cjk_query(text: str) -> bool:
    """判断查询是否以中文（CJK）为主体：按字符占比，而不是有没有中文。

    中文主体题交给博查当主检索、英文主体题交给 Tavily 当主检索，避免
    「英文题被中文引擎返回的热点文章占掉首位」或反过来。
    """
    body = text or ""
    cjk = len(_CJK_CHAR_RE.findall(body))
    latin = len(_LATIN_CHAR_RE.findall(body))
    return cjk >= 2 and cjk * 2 >= latin

# 字典/字词类站点：只用来识别「引擎把长查询拆成单字」这种退化，不参与排序权重。
DICT_HOSTS = (
    "zdic.net", "hanyuguoxue.com", "guoxuedashi.net", "zdic.com", "cidianwang.com",
    "iciba.com", "cambridge.org", "dictionary.cambridge.org", "youdao.com",
)
DICT_TITLE_MARKS = ("（汉语", "(汉语", "（漢語", "汉语汉字", "汉语文字", "汉字）", "漢典", "词典网")

# 权威站点判定：只看域名特征，与题目领域无关。
# 用途有两个：给结果加权（一手来源优先），以及为「二段检索」挑目标站点。
AUTHORITY_SUFFIXES = (
    ".gov", ".gov.cn", ".edu", ".edu.cn", ".int", ".ac.uk", ".ac.jp",
    ".org.cn", ".org.uk", ".go.jp", ".go.kr", ".europa.eu",
)
AUTHORITY_HOSTS = (
    "who.int", "un.org", "unesco.org", "worldbank.org", "imf.org", "oecd.org",
    "wipo.int", "iso.org", "iec.ch", "itu.int", "bipm.org", "ietf.org", "w3.org",
    "rfc-editor.org", "nber.org", "nature.com", "sciencedirect.com",
    "zh.wikipedia.org", "en.wikipedia.org",
)

# 二段检索：首轮结果里某个权威站点出现 ≥2 次，说明它很可能就是这个题目的权威出处，
# 再补一条 site: 查询把它的一手页面顶上来。目标站点取自「本轮结果」，不是领域词表，
# 因此对任意题目都成立；最多补一条，避免拖长耗时。
FOLLOWUP_MIN_HITS = 2
FOLLOWUP_TIMEOUT = 8.0
FOLLOWUP_MAX_ITEMS = 3

# 结果页里的日期：用于「截止到某日」类题目判断材料时效
DATE_RE = re.compile(r"(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})")

# 说明：不再维护「领域词 → 指定站点」的映射表。
# 那种表对写过的题目有效，题库一随机就失效，属于对着题目写死。
# 现在改成通用两步：先按实体检索，再从结果里发现权威站点做定向补检索（见 search()）。
RRF_K = 60
TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "ref", "ref_src", "spm", "from"}

# 同一域名在最终结果里最多占几条
MAX_PER_HOST = 2
# 缓存有效期（秒），设 0 关闭
CACHE_TTL = int(os.environ.get("DSH_SEARCH_CACHE_TTL", "300") or 0)

# 广告位/低质区块的标签特征
AD_MARKERS = ("b_ad", "b_adlast", "b_ans", "ads")

# 时效性意图词：命中后让 Tavily 走 news 主题
FRESH_WORDS = (
    "最新", "最近", "今天", "今日", "昨天", "本周", "这周", "本月", "刚刚",
    "实时", "新闻", "快讯", "近期", "latest", "today", "news", "now",
)

# 「什么时候发布的」这类说法，抽掉后补一个高召回的核心词
TIME_NOISE = (
    "是什么时候发布的", "什么时候发布的", "什么时候上市的", "什么时候出的",
    "何时发布", "发布时间", "发布日期", "上线时间", "上市时间",
)
TIME_HINT = "发布时间"

# 正文为空的结果直接丢掉的判定阈值
MIN_SNIPPET_CHARS = 12

_CACHE: dict[tuple, tuple[float, dict]] = {}


def load_env() -> None:
    """读取项目 .env，不覆盖已有的环境变量。

    以前只读 plugins/.env，而密钥实际放在项目根的 .env，导致 Tavily 一直报
    "未配置 TAVILY_API_KEY"、多后端退化成一个。这里复用 core 的路径规则，
    再保留插件目录兜底。
    """
    try:
        from core.config import load_env_file

        load_env_file()
    except Exception:  # core 不可用时（单独拷走插件）退回旧逻辑
        pass

    env_file = Path(__file__).with_name(".env")
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


# ---------------- 查询处理 ----------------

def _clean(text: str) -> str:
    return " ".join((text or "").split())


# ---------------- 问句 → 关键词 ----------------
# 中文问句直接丢给引擎会被切成单字（「…回答多少个问题」→「赵」字词条），
# 这里用一套纯规则把它压成关键词。规则只描述「问句长什么样」，
# 不含任何题目实体，换任何题都成立。

# 提问脚手架：留在检索词里只会稀释权重
SCAFFOLD_PHRASES = (
    "请问一下", "请问", "我想知道", "想知道", "帮我查一下", "帮我查", "帮忙查", "查一下",
    "据了解", "据悉", "据统计", "据报",
)

# 属性词：答案要查的那个字段。用来把「某某回答」这类粘连串还原成实体名，
# 也用来判断题干在问什么（数量/日期/金额/身份）。
ATTR_WORDS = (
    "回答数", "提问数", "粉丝数", "获赞数", "回答", "提问", "问题", "数量", "总数", "人数",
    "金额", "总额", "价格", "费用", "开支", "開支", "成本", "收入", "营收", "營業收入",
    "利润", "利潤", "净利润", "市值", "价值", "估值", "占比", "比例", "百分比",
    "日期", "时间", "年份", "编号", "版本", "排名", "名次", "成绩",
    "学历", "学校", "专业", "年级", "学位", "年龄", "身高", "面积", "长度", "重量", "速度",
    "地点", "地址", "成员", "得主", "获奖", "奖项", "作品", "作者", "导演", "主演", "译名",
    "公告", "年报", "中报", "财报", "业绩", "数据", "统计", "结果", "原文", "条款", "规定",
    "共计", "一共", "总共", "合计", "累计",
)
ATTR_WORDS_SORTED = tuple(sorted(ATTR_WORDS, key=len, reverse=True))

# 话语词：出现在题干里但不指向任何实体。取主体词时必须跳过，
# 否则「提出…这一说法」「截至…」会被当成题干主体，跑题判定就失效了。
GENERIC_WORDS = frozenset({
    "提出", "首次", "最早", "这一", "这种", "这个", "那个", "其中", "关于", "说法", "名字",
    "截至", "截止", "目前", "现在", "当前", "当时", "期间", "当中", "之后", "之前", "以后",
    "以上", "以下", "分别", "以及", "还有", "就是", "是否", "为何", "怎么", "什么",
})

# 角色/平台/字段描述词：题干里用来说明「去哪个平台」「查谁的什么字段」，
# 不指向具体实体。只从「实体候选」里剔除（跑题判定、主体方向、空手重搜用），
# 不改写原始检索词。否则「知乎大V 王武帝 获赞最高」这类问句会把「获赞最高」
# 或「知乎大」当成实体去重搜。
_NON_ENTITY_WORDS = (
    "粉丝互动榜", "互动榜", "排行榜", "榜单", "排名第一", "获赞最高", "点赞最多",
    "播放量最高", "播放最多", "观看最多", "热度最高", "最受欢迎", "最高赞", "最多赞",
    "个人主页", "视频页", "主页", "频道", "账号", "昵称", "年龄", "所在地", "学历",
    "博主", "答主", "主播", "UP主", "up主", "大V", "大v", "网红", "创作者",
    "微博", "知乎", "抖音", "快手", "小红书", "B站", "b站", "豆瓣", "贴吧", "YouTube",
    "官方", "官网", "官方网站", "网站", "平台", "列表", "通知", "公告", "图片",
    "图注", "公布", "标注", "公开", "找到", "统计", "排名", "获赞", "点赞",
    "粉丝", "视频", "资料", "热门", "涉及", "学院",
)
_NON_ENTITY_RE = re.compile(
    "|".join(re.escape(word) for word in sorted(_NON_ENTITY_WORDS, key=len, reverse=True)),
    re.I,
)
# 英文检索词里的功能词、疑问词与请求词，不是专名。
# 英文题干几乎都是「Which ... / Please list ... / ... is from which ...」结构，
# 不过滤会让「主体」方向变成 "which/please/th" 这类垃圾查询，既白烧 Tavily
# 额度又把无关结果混进融合池；也会让跑题判定把功能词当成了实体。
_EN_STOPWORDS = frozenset({
    "of", "the", "and", "in", "on", "for", "to", "a", "an", "with", "by", "at",
    "from", "is", "are", "was", "were", "be", "been", "being", "it", "its",
    "this", "that", "these", "those", "as", "or", "if", "but", "not", "no",
    "into", "about", "after", "before", "between", "during", "through", "under",
    "over", "than", "then", "per", "also", "only", "just", "very", "can", "could",
    "should", "would", "will", "shall", "may", "might", "must", "do", "does", "did",
    "have", "has", "had", "having", "you", "your", "we", "our", "they", "their",
    "he", "she", "him", "his", "her", "them", "me", "my", "i", "us", "who", "whom",
    "whose", "what", "which", "when", "where", "why", "how", "please", "kindly",
    "list", "all", "each", "every", "any", "some", "many", "much", "more", "most",
    "other", "another", "such", "same", "own", "so", "too", "there", "here",
})
# 即使全大写也仍按功能词处理的基础冠词/介词（避免句首大写 "The" 被当专名）
_EN_BASE_FUNCTION = frozenset({
    "the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "at", "by",
    "from", "is", "are", "was", "were", "be", "as", "it", "its", "this", "that",
})

# 提问词：中文问句的属性词通常在提问词之前，从这里截断比删词更稳
QUESTION_CUT_RE = re.compile(
    r"(是多少|有多少|有多大|有多长|有多重|有多高|多少|几个|几张|几条|几位|几次|几种|几家|几所"
    r"|第几|哪一[部个位家所条章节]?|哪些|哪个|哪家|哪所|哪位|哪一年|什么|谁|如何|为什么|是否|吗|呢)[？?！!。]?"
)

# 「截至 2026 年 12 月 9 日」这类时点限定：单独抽出来，既要能从检索词里摘掉，
# 也要能作为「找那个时点的快照值」的线索传给查询变体。
ASOF_RE = re.compile(
    r"(?:截至|截止到|截止至|截止|截至到)\s*(20\d{2})\s*[年\-/]\s*"
    r"(?:(\d{1,2})\s*(?:[月\-/]\s*(\d{1,2})\s*日?)?)?"
    r"\s*(?:为止|之前|以前)?\s*[，,、;；]?\s*"
)

_TRAILING_PARTICLES_RE = re.compile(r"[是为有叫在于由其中]{1,3}$")


def asof_anchor(query: str) -> tuple[int, int] | None:
    """题干里的「截至某年（某月）」→ (year, month)；只有年份时 month 为 0。"""
    found = ASOF_RE.search(query or "")
    if not found:
        return None
    try:
        return int(found.group(1)), int(found.group(2) or 0)
    except (TypeError, ValueError):
        return None


def asof_stamp(query: str) -> str:
    """截止日的完整日期戳，保留到「日」。

    快照类数值（回答数、粉丝数、排名…）取的是某一具体日期的值：
    「截至12月9日」和「12月」在检索里是两个口径，后者会混进整月的实时值。
    这里按题干实际给出的精度生成「2026年12月9日 / 2026年12月 / 2026年」，
    供检索变体使用，不改 asof_anchor 的二元组签名。
    """
    found = ASOF_RE.search(query or "")
    if not found:
        return ""
    year, month, day = found.group(1), found.group(2), found.group(3)
    if not year:
        return ""
    if month and day:
        return f"{int(year)}年{int(month)}月{int(day)}日"
    if month:
        return f"{int(year)}年{int(month)}月"
    return f"{year}年"


# 快照型问题：问句形状判断统一来自 core.signals（与 agent / web_fetch 同一份）。
# ASOF_RE 仍保留在上面，用于抽取具体年月日生成日期变体。
_SNAPSHOT_FIELD_RE = signals.SNAPSHOT_FIELD_RE


def wants_snapshot(query: str) -> bool:
    """题干是否「截止某日 + 时点快照型字段」（回答数/粉丝/排名/累计…）。

    纯问句形状判断，不含任何实体。只有这类题才会因"实时值 ≠ 指定日快照值"失分，
    才值得为它并行展开多个日期变体去碰存档页/统计页。
    """
    return signals.wants_snapshot(query)


def asof_date_variants(query: str, span: int = 1) -> list[str]:
    """快照型题的日期变体：精确日及前后各 span 天的完整日期戳。

    历史存档页的采集日常常与统计日差一两天（比如"12月9日的数据"记在
    12月8日或10日的快照里），只搜精确日会落空。这里按题干给出的精确日
    生成相邻日期戳，交给并行检索去碰运气——是通用的日历运算，不针对任何
    具体题目或站点。题干只给到月/年时返回空串列表（已有 asof_stamp 覆盖）。
    """
    found = ASOF_RE.search(query or "")
    if not (found and found.group(1) and found.group(2) and found.group(3)):
        return []
    try:
        year, month, day = int(found.group(1)), int(found.group(2)), int(found.group(3))
        center = date(year, month, day)
    except (ValueError, TypeError):
        return []
    result: list[str] = []
    for offset in range(-span, span + 1):
        shifted = center + timedelta(days=offset)
        result.append(f"{shifted.year}年{shifted.month}月{shifted.day}日")
    return result


def keyword_query(query: str, limit: int = 48) -> str:
    """把自然语言问句压成搜索引擎友好的关键词串（纯规则，不调模型）。

    「截至某日，某人在某平台一共回答了多少个问题？」→「某人在某平台」
    三步：① 去图片/链接/「截至…日」「请问」这类脚手架；
    ② 在第一个提问词处截断（属性词在它之前）；③ 压空白与标点。
    截断后太短（比如只剩「中国」）就不截，避免把必要限定词丢掉。
    """
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query or "")
    text = re.sub(r"https?://\S+", " ", text)
    text = ASOF_RE.sub(" ", text)
    for phrase in SCAFFOLD_PHRASES:
        text = text.replace(phrase, " ")
    # 多句题干只取第一句：第一句通常含实体和主要字段，后面的追问会稀释检索词
    text = re.split(r"[？?！!。]", text)[0]
    text = _clean(text)

    cut = QUESTION_CUT_RE.search(text)
    if cut and len(text[: cut.start()].strip(" ，,、")) >= 6:
        text = text[: cut.start()]

    text = re.sub(r"[\s\u3000]+", " ", text).strip(" ，。；：、,.;:？?！!“”\"'（）()")
    text = _TRAILING_PARTICLES_RE.sub("", text).strip(" ，。；：、,.;:")
    if len(text) > limit:
        if _CJK_CHAR_RE.search(text):
            text = text[:limit]
        else:
            # 英文问句在词中间硬截断会得到半个词（引擎无法匹配）：
            # 放宽到 80 字符并按空格收口，保住完整问句主干
            cut = text[: max(limit, 80)]
            text = cut.rsplit(" ", 1)[0] if " " in cut else cut
        text = text.strip(" ，。；：、,.;:")
    return text


def _strip_attr(run: str) -> str:
    """去掉串尾的属性词：「某甲回答」→「某甲」，「营业开支」→「营业」。

    中文没有分词，题干「实体+属性」会粘成一串；只削尾部的属性词，
    不动开头，避免把实体名削坏（两字以内不再削）。
    """
    text = run
    changed = True
    while changed and len(text) > 2:
        changed = False
        for word in ATTR_WORDS_SORTED:
            if len(text) > len(word) and text.endswith(word):
                text = text[: -len(word)]
                changed = True
                break
    return text


# 引号里的整体专名（「微博博主『某某』」「频道 @xxx」「账号“X”」）：
# 这类名字常被拆成通用词去搜——中文名被切成单字、英文名撞上词典释义。
# 括号内的内容必须作为一个不可分割的实体整体参与检索。
_QUOTED_NAME_RE = re.compile(
    r"[「『“\"']([^」』”\"']{2,40})[」』”\"']"
)


def quoted_names(text: str) -> list[str]:
    """取出题干里被引号整体标注的专名，按出现顺序去重。"""
    found: list[str] = []
    for match in _QUOTED_NAME_RE.finditer(text or ""):
        name = match.group(1).strip(" ，。；：、,.;:·-—_")
        # 纯数字/纯符号不是名字；太长的整句也不是（那是引用而非专名）；
        # 「视频」「主页」这类被引号括起来的页面标签是描述词，不是实体。
        if not (2 <= len(name) <= 24 and re.search(r"[A-Za-z\u4e00-\u9fff]", name)):
            continue
        if len(_NON_ENTITY_RE.sub("", name).strip(" ，。；：、,.;:·-—_")) < 2:
            continue
        if name not in found:
            found.append(name)
    return found


def _candidates(text: str) -> list[str]:
    """从（已压成关键词的）题干里取实体候选，按「像实体」的程度排序。

    只保留 2-8 字的短串，并跳过属性词与话语词——它们是「要查什么」，
    不是「查谁」。同时压一下「被单个字母粘住」的串：
    「某平台大v某人」里的平台名紧挨着一个 v，几乎不会是真正的主语。
    """
    text = text or ""
    scored: list[tuple[int, int, str]] = []
    # 引号专名整体优先（最高权重、最靠前），且不再把内部英文单词单独拆出来。
    # 只由「有无引号」这一标点形状触发，与具体名字无关。
    named = quoted_names(text)
    for position, name in enumerate(named):
        scored.append((6, position, name))
    # 引号里的页面标签（「视频」页）等也要抹掉，避免残留碎片被当成实体
    text = _QUOTED_NAME_RE.sub(lambda m: " " * len(m.group(0)), text)
    # 描述词按等长空格抹掉，保留后续 token 的位置顺序用于同分时排序
    text = _NON_ENTITY_RE.sub(lambda m: " " * len(m.group(0)), text)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9._+-]{1,}", text):
        lowered = token.lower()
        if lowered in _EN_STOPWORDS and not (
            token.isupper() and len(token) >= 2 and lowered not in _EN_BASE_FUNCTION
        ):
            # 常见功能词跳过；全大写缩写（WHO/US/II）不按功能词处理
            continue
        if len(token) < 3 and not token.isupper():
            # "th" 这类截断残片（常来自 "19th"）不是实体
            continue
        scored.append((3, 0, lowered))
    for match in re.finditer(r"[\u4e00-\u9fff]+", text):
        run = match.group(0).lstrip("年月日号第")
        run = re.sub(r"^(?:进入|访问|打开|查看|查询|统计|请问|关于|对于|在|从|于|该|其)+", "", run)
        run = re.sub(r"(?:的|中|里|上|下|页|条|项|等|在|时|后|前|吗|呢|吧|了)+$", "", run)
        cleaned = _strip_attr(run)
        if cleaned in GENERIC_WORDS or cleaned in ATTR_WORDS:
            continue
        if QUESTION_CUT_RE.search(cleaned):
            continue
        if not (2 <= len(cleaned) <= 8):
            continue
        score = 3 if len(cleaned) <= 4 else 2
        after = text[match.end() : match.end() + 2]
        before = text[max(0, match.start() - 2) : match.start()]
        if re.match(r"[A-Za-z]", after or "") and not re.match(r"[A-Za-z]{2,}", after or ""):
            score -= 2
        if re.match(r"[A-Za-z]", before or ""):
            score -= 1
        scored.append((score, match.start(), cleaned))
    ordered = [name for _score, _pos, name in sorted(scored, key=lambda item: (-item[0], item[1]))]
    return list(dict.fromkeys(ordered))


def expand_queries(query: str) -> list[str]:
    """把长问句拆成几条更利于搜索引擎命中的查询（最多 3 条）。

    除了按题型补的定向查询，总会附带一条纯规则压出来的关键词串：
    引擎对整句中文问句容易退化成单字匹配，关键词式写法命中率高得多。
    """
    variants = _expand_by_shape(query)
    cleaned = keyword_query(query)
    if cleaned and len(cleaned) >= 2 and all(
        _clean(cleaned).lower() != _clean(item).lower() for item in variants
    ):
        variants.append(cleaned)
    # 题干带「截至某年某月」时再补一条带时点的查询：
    # 快照类数值（回答数、粉丝数、排名…）只有当时的存档页/统计页才有，
    # 不带时点搜到的都是当前实时值，和题目口径对不上。
    stamp = asof_stamp(query)
    if stamp and cleaned:
        stamped = _clean(f"{cleaned} {stamp}")
        if all(_clean(stamped).lower() != _clean(item).lower() for item in variants):
            variants.append(stamped)
    return variants[:3]


# 列表统计题 / 图内数据题 / 极值定位题：问句形状信号统一来自 core.signals，
# 检索层不再维护自己的正则副本，避免与 agent / web_fetch 的判断漂移。
_LIST_TASK_RE = signals.LIST_DEPENDENT_RE
_IMAGE_TASK_RE = signals.IMAGE_DEPENDENT_RE
_EXTREME_ITEM_RE = signals.EXTREME_ITEM_RE


def _wants_list_task(query: str) -> bool:
    return signals.wants_list(query)


def _wants_image_task(query: str) -> bool:
    return signals.wants_image(query)


def _wants_extreme_item(query: str) -> bool:
    return signals.wants_extreme(query)


# 指定来源题：题干点名了要去某个官网/主页/频道/账号查，而不是问一个泛事实。
# 这类题的通用搜索很容易被同名品牌、百科、二手报道带偏，必须做站内定向。
# 问句形状判断统一来自 core.signals（与 agent / web_fetch 同一份）。
_SPECIFIED_SOURCE_RE = signals.SPECIFIED_SOURCE_RE
_HANDLE_RE = signals.HANDLE_RE


def _wants_specified_source(query: str) -> bool:
    return signals.wants_specified_source(query)


# 英文问句骨架词：疑问词/请求词/功能词。去掉它们后剩下的实词串才是搜索意图本身。
_EN_QUESTION_WORDS = frozenset({
    "which", "what", "who", "whom", "whose", "when", "where", "why", "how",
    "please", "kindly", "list", "tell", "give", "find", "show", "name", "called",
    "known", "many", "much", "does", "did", "is", "are", "was", "were", "the",
    "a", "an", "of", "in", "on", "for", "to", "and", "or", "with", "by", "at",
    "from", "as", "that", "this", "these", "those", "it", "its", "be", "been",
    "has", "have", "had", "do", "can", "could", "should", "would", "will",
    "shall", "may", "about", "into", "over", "under", "between", "after",
    "before", "during", "through", "than", "then", "also", "only", "just",
})


def _english_content_query(text: str, limit: int = 100) -> str:
    """英文实词查询：去疑问词/请求词/功能词，保留原大小写、数字与连字符词。"""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’._+\-]*", text or "")
    kept: list[str] = []
    for word in words:
        word = word.strip(".,;:!?")
        if len(word) < 2:
            continue
        lowered = word.lower().strip("'’.")
        if lowered in _EN_QUESTION_WORDS or lowered in _EN_STOPWORDS:
            # 全大写缩写（WHO/US/UN）即使撞上疑问词/功能词也要保留：它往往是题干主体
            if not (word.isupper() and len(word) >= 2 and lowered not in _EN_BASE_FUNCTION):
                continue
        if word not in kept:
            kept.append(word)
    joined = " ".join(kept)
    if len(joined) > limit:
        cut = joined[:limit]
        joined = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return _clean(joined)


def plan_directions(query: str, original: str = "") -> list[tuple[str, str]]:
    """把一次检索拆成 3-5 个并行的「方向子任务」（总分总架构）。

    主流程把题干拆成多个方向，各方向独立并行检索；某个方向空手就整条丢弃，
    最后统一 RRF 融合成一份结果——和「多个子代理并行爬、爬不到就放弃该子代理、
    最后汇总」是同一套逻辑。方向只按问句形状和通用改写规则生成（不指定站点、
    不预置答案路径），所以对随机下发的题目都成立。
    """
    base = expand_queries(query)
    cleaned = keyword_query(query)
    stamp = asof_stamp(query)

    directions: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _compact(value: str) -> str:
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", (value or "").lower())

    def add(label: str, value: str, keep_prefix: bool = False) -> None:
        value = _clean(value).strip()
        key = value.lower()
        if not value or key in seen:
            return
        compact = _compact(value)
        for existing in seen:
            other = _compact(existing)
            if not compact or not other:
                continue
            # 与前一条只差标点，或只是前一条被硬截断的前半段（长句缩写/原题方向）：
            # 同一查询不再占一个并行任务，省掉重复的付费后端调用。
            # 主体/实词/专名这类「刻意压短」的方向不参与前缀去重，否则会被原句吞掉。
            if compact == other or (not keep_prefix and other.startswith(compact)):
                return
        seen.add(key)
        directions.append((label, value))

    for position, item in enumerate(base):
        if position == 0:
            label = "原句"
        elif "filetype:pdf" in item.lower():
            label = "原始文件"
        elif any(mark in item for mark in ("提出者", "原始出处", "首发")):
            label = "溯源"
        elif stamp and stamp in item:
            label = "时点"
        elif cleaned and item == cleaned:
            label = "关键词"
        else:
            label = "变体"
        add(label, item)

    # 快照型题的邻近日期方向：历史存档页的采集日常与题目统计日差一两天，
    # 精确日那一趟（base 里的「时点」）落空时，前后各一天还能碰一碰。
    # 只对「截止日 + 累计数/排名」这类题启用，普通事实题不额外耗检索额度。
    if wants_snapshot(query) and cleaned:
        for variant in asof_date_variants(query, span=1):
            if variant == stamp:
                continue  # 精确日已在 base 的「时点」方向里，不重复
            add("时点邻近", _clean(f"{cleaned} {variant}"))

    # 原题方向：把题干整句（去图片/链接）也当一路独立检索。
    # 不同引擎偏好不同：有的吃短关键词，有的吃自然问句（实测长问句对部分后端召回更全）。
    orig_text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", original or "")
    orig_text = re.sub(r"https?://\S+", " ", orig_text)
    orig_text = " ".join(orig_text.split()).strip(" ，。；：、,.!！?？")
    if 6 <= len(orig_text):
        add("原题", orig_text[:80])

    # 题型专用方向：列表统计题要命中列表/归档页，图内数据题要命中带图的原文页，
    # 指定来源题要命中账号/站内页。优先级按「越具体越优先」，且只替代原来的
    # 「主体」方向，不增加并行路数、不多烧检索额度。
    specialized = False
    search_text = f"{query} {original}"
    handle = _HANDLE_RE.search(search_text)
    named = quoted_names(search_text)
    if handle:
        # @账号是平台上的唯一标识：原样检索比把账号拆成普通词命中率高得多。
        add("账号", f"@{handle.group(1)}", keep_prefix=True)
        specialized = True
    elif named:
        # 引号标注的专名（博主名/账号名/作品名）整体检索：
        # 拆成单字或拼音会撞上词典页/同名品牌，整体反而是最精确的键。
        add("专名", named[0], keep_prefix=True)
        if len(named) > 1:
            add("专名2", named[1], keep_prefix=True)
        specialized = True
    elif _wants_extreme_item(search_text) and cleaned:
        # 极值题要命中「按赞/播放排序」的条目页，而不是泛泛的账号简介：
        # 加一条排序方向，让结果里出现能点进去的具体条目。
        add("极值", _clean(f"{cleaned} 最高 热门"), keep_prefix=True)
        specialized = True
    elif _wants_list_task(search_text) and cleaned:
        add("列表", _clean(f"{cleaned} 列表 通知"), keep_prefix=True)
        specialized = True
    elif _wants_image_task(search_text) and cleaned:
        add("图注", _clean(f"{cleaned} 图片 图注"), keep_prefix=True)
        specialized = True
    elif _wants_specified_source(search_text) and cleaned:
        # 「进入某官网 / 某人主页 / 某频道视频页」这类题，正文答案只在站内页；
        # 加一条站名信号方向，让结果里出现可定向的官方域名，供 site: 补检使用。
        add("站内", _clean(f"{cleaned} 官方 主页"), keep_prefix=True)
        specialized = True

    # 主体方向：只搜实体名本身。中文引擎对带属性词的长查询容易退化，
    # 短实体名往往一击命中（纯通用规律，与具体题目无关）。
    # 英文题没有「短实体名」可抽（抽出来只会是 which/please 这类功能词），
    # 改补一条去掉疑问词/功能词后的实词查询，搜索引擎对实词短语的召回更稳。
    if not specialized:
        if is_cjk_query(query):
            for name in _candidates(cleaned or query)[:2]:
                if len(name) >= 2:
                    add("主体", name, keep_prefix=True)
                    break
        else:
            # 实词方向从完整题干抽取（cleaned 可能已在 80 字符处截断）
            content_query = _english_content_query(query)
            if content_query:
                add("实词", content_query, keep_prefix=True)

    # 快照型题多留两个方向给邻近日期，其余题维持原来的 5 路上限（不额外烧额度）
    return directions[:7 if wants_snapshot(query) else 5]


# 财务问句的中英/简繁术语对照：港股与外资公司的公告、财报原文多是英文或繁体，
# 中文查询直接检索容易只命中新闻稿。这里只按通用财务术语改写查询，不含题目实体。
FIN_WORDS_EN = (
    ("上市", "listing"),
    ("招股", "ipo"),
    ("中期", "interim"),
    ("年度", "annual"),
    ("全年", "annual"),
    ("業績", "results"),
    ("业绩", "results"),
    ("報告", "report"),
    ("报告", "report"),
    ("年報", "annual report"),
    ("年报", "annual report"),
    ("中報", "interim report"),
    ("中报", "interim report"),
    ("開支", "expenses"),
    ("开支", "expenses"),
    ("費用", "expenses"),
    ("费用", "expenses"),
    ("支出", "expenses"),
    ("營業收入", "revenue"),
    ("营业收入", "revenue"),
    ("營收", "revenue"),
    ("营收", "revenue"),
    ("收入", "revenue"),
    ("淨利潤", "net profit"),
    ("净利润", "net profit"),
    ("利潤", "profit"),
    ("利润", "profit"),
    ("毛利", "gross profit"),
    ("虧損", "loss"),
    ("亏损", "loss"),
    ("成本", "cost"),
    ("研發", "research and development"),
    ("研发", "research and development"),
    ("銷售", "sales"),
    ("销售", "sales"),
)

FIN_WORDS_TRAD = (
    ("营业收入", "營業收入"),
    ("净利润", "淨利潤"),
    ("开支", "開支"),
    ("费用", "費用"),
    ("业绩", "業績"),
    ("年报", "年報"),
    ("中报", "中報"),
    ("营收", "營收"),
    ("利润", "利潤"),
    ("亏损", "虧損"),
    ("研发", "研發"),
    ("销售", "銷售"),
    ("报告", "報告"),
)


def _english_fin_query(text: str) -> str:
    """把中文财务问句改写成英文术语查询（供国际索引/英文公告命中）。

    英文/数字主体原样保留，中文实体候选带一个，科目词按出现顺序翻译并拼成
    连续短语（如 interim results、listing expenses），年份也保留。
    """
    pieces: list[str] = []
    for token in re.findall(r"[A-Za-z][A-Za-z0-9.+-]{1,}", text or ""):
        if token.lower() not in {item.lower() for item in pieces}:
            pieces.append(token)
    cleaned = keyword_query(text)
    for name in _candidates(cleaned or text)[:1]:
        if len(name) >= 2 and not re.search(r"[A-Za-z]", name) and name not in pieces:
            pieces.append(name)
    hits: list[tuple[int, str, str]] = []
    for zh, en in FIN_WORDS_EN:
        pos = text.find(zh)
        if pos >= 0:
            hits.append((pos, zh, en))
    hits.sort(key=lambda item: (item[0], -len(item[1])))
    kept: list[tuple[int, str, str]] = []
    for pos, zh, en in hits:
        end = pos + len(zh)
        if any(
            pos >= other_pos and end <= other_pos + len(other_zh)
            for other_pos, other_zh, _e in kept
        ):
            continue
        kept.append((pos, zh, en))
    translated: list[str] = []
    for _pos, _zh, en in kept:
        if en not in translated:
            translated.append(en)
    year = re.search(r"(20\d{2})", text or "")
    if year and year.group(1) not in pieces:
        pieces.append(year.group(1))
    pieces.extend(translated)
    return _clean(" ".join(pieces))


def _traditional_fin_query(text: str) -> str:
    """把简体科目词换成繁体写法（港台公告常用繁体列示科目名）。"""
    result = text or ""
    for simplified, traditional in FIN_WORDS_TRAD:
        result = result.replace(simplified, traditional)
    return _clean(result)


def _expand_by_shape(query: str) -> list[str]:
    """按题型补定向查询（财务科目、溯源、履历、时点）。

    这些分支都只描述「问句形状」：出现「开支/费用/净利润」就补一条查公告 PDF 的，
    出现「最早提出」就补一条溯源查询。没命中任何形状就只返回原句。
    """
    original = _clean(query).strip("？?。.！!，, ")
    if not original:
        return []

    # 财务科目类：某科目（开支、费用、营收、利润…）的具体金额只写在
    # 交易所公告和年报/中报 PDF 里，新闻稿通常只写大盘数字。追加一条限定 PDF
    # 的查询，比在新闻稿里反复换词更容易命中原始报表。
    if any(
        word in original
        for word in ("开支", "費用", "费用", "营业成本", "营收", "营业收入", "净利润", "毛利", "归母")
    ):
        core = _clean(
            re.sub(r"是多少|多少|具体|金额|总额|美元|港元|人民币|港币", " ", original)
        ).strip("？?。.！!，, 、")
        if len(core) >= 4:
            variants = [original]
            # 英文术语变体：港股/外资公司公告原文多为英文，中文关键词常只命中新闻稿
            english = _english_fin_query(original)
            if english and all(_clean(english).lower() != _clean(item).lower() for item in variants):
                variants.append(english)
            # 繁体变体：港台公告与繁体新闻常用繁体科目名（開支/業績/年報）
            traditional = _traditional_fin_query(original)
            if traditional and all(
                _clean(traditional).lower() != _clean(item).lower() for item in variants
            ):
                variants.append(traditional)
            pdf_variant = _clean(f"{core} 公告 年报 中期业绩 filetype:pdf")
            if all(_clean(pdf_variant).lower() != _clean(item).lower() for item in variants):
                if len(variants) < 3:
                    variants.append(pdf_variant)
                else:
                    variants[-1] = pdf_variant
            return variants[:3]

    # 「最早/首次提出」类问题：曝光度高的人会挤满结果页，追加一条溯源查询
    # （「… 提出者 是谁」），把首发报道和采访捞出来。
    if any(word in original for word in ("最早提出", "首次提出", "最早由谁", "原创者", "出处是谁")):
        core = original
        for word in ("最早提出者", "最早提出", "首次提出", "是谁", "的学历", "什么学历", "出处"):
            core = core.replace(word, " ")
        core = _clean(core).strip("？?。.！!，, 、\"“”")[:40]
        core = re.sub(r"[\"“”'']", " ", core)
        core = _clean(core)
        if len(core) >= 4:
            variants = [original, _clean(f"{core} 提出者 是谁 原始出处")]
            # 同时问学历/出身的，再补一条「当事人 + 就读/任职」：
            # 这类字段通常只写在采访原文里，靠「提出者 是谁」翻不到那一句。
            if any(word in original for word in ("学历", "哪所", "就读", "毕业", "大学生", "出身")):
                variants.append(_clean(f"{core} 提出者 就读 学校 专业"))
            return variants

    # 人物履历类：只搜「某人 学历」得到的多是二手转载，追加「就读 学校 专业」
    # 更容易命中媒体/校方/官方简历这类一手来源（它们才写得全）。
    if any(word in original for word in ("学历", "哪所", "毕业于", "就读", "大学生")) and not re.search(
        r"\d{3,}", original
    ):
        core = original
        for word in ("的学历", "什么学历", "学历是什么", "学历", "哪所大学", "哪所学校", "毕业于", "就读", "大学生"):
            core = core.replace(word, " ")
        core = re.sub(r"[？?。.！!，,、\"“”'']", " ", core)
        core = _clean(core)[:46]
        if len(core) >= 3:
            return [original, _clean(f"{core} 就读 学校 专业")]

    # 权威站点定向交给 search() 的二段检索处理：
    # 先看首轮结果里哪家权威站点反复出现，再对它做 site: 补检索，不在这里靠领域词猜站点。

    base = original
    hint = ""
    for phrase in TIME_NOISE:
        if phrase in base:
            base = base.replace(phrase, " ")
            hint = TIME_HINT
            break

    base = _clean(base).strip("？?。.！!，, 、")
    if not hint or not base or len(base) < 2:
        return [original]

    variant = _clean(f"{base} {hint}")
    if variant == original:
        return [original]
    return [original, variant]


def is_fresh_query(query: str) -> bool:
    lowered = (query or "").lower()
    for word in FRESH_WORDS:
        if word.isascii():
            # 英文按词边界匹配："known"/"snow" 里的 "now" 不是时效意图
            if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", lowered):
                return True
        elif word in lowered:
            return True
    return False


# ---------------- URL 与文本工具 ----------------

def _normalise_url(url: str) -> str:
    """去重用：去掉锚点、跟踪参数和结尾斜杠。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url.strip().lower()
    if not parsed.scheme or not parsed.netloc:
        return url.strip().lower()
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, urlencode(query), "")
    )


def _host(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


# 搜索引擎自己的结果页不是证据：抓取它只能拿到「在 X 中搜索 Y」的壳子。
# 这类链接经常混进 site: 检索结果，模型一打开就以为拿到了官方页面，
# 实际只是另一个搜索框。这里按域名 + URL 形状统一剔除，与具体题目无关。
_SEARCH_RESULT_HOSTS = {
    "bing.com", "cn.bing.com", "google.com", "www.google.com",
    "baidu.com", "duckduckgo.com", "html.duckduckgo.com", "sogou.com",
    "so.com", "search.brave.com", "search.yahoo.com", "yandex.com",
}


def _is_search_result_page(url: str) -> bool:
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return False
    host = _host(url)
    path = (parsed.path or "").lower()
    query = (parsed.query or "").lower()
    if host in _SEARCH_RESULT_HOSTS:
        return (
            path.startswith("/search")
            or path in {"/s", "/results", "/web"}
            or "q=" in query
            or "query=" in query
        )
    # 内容站自己的站内搜索页（如 /search?q=）也只是另一个搜索框，不是原文。
    # 必须同时有搜索路径和搜索参数才剔除，避免误伤标题里带 search 的正常文章页。
    if path.startswith("/search") or path in {"/s", "/search/"}:
        return any(mark in query for mark in ("q=", "wd=", "keyword=", "query="))
    return False


def _unwrap_bing(href: str) -> str:
    """Bing 有时用 /ck/a?u=a1<base64> 包装真实地址。"""
    if not href:
        return ""
    parsed = urlparse(href)
    if parsed.netloc.endswith("bing.com") and parsed.path.startswith("/ck/a"):
        encoded = parse_qs(parsed.query).get("u", [""])[0]
        if encoded.startswith("a1"):
            body = encoded[2:]
            padding = "=" * (-len(body) % 4)
            try:
                return base64.urlsafe_b64decode(body + padding).decode(
                    "utf-8", "ignore"
                )
            except Exception:
                return href
    return href


def _unwrap_ddg(href: str) -> str:
    parsed = urlparse(href)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path == "/l/":
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        return target or href
    if href.startswith("//"):
        return "https:" + href
    return href


def _decode_html(raw: bytes, header_encoding: str | None) -> str:
    """显式解码：lxml 直接吃 bytes 时可能按 Latin-1 解，中文会变乱码。"""
    candidates = []
    if header_encoding and header_encoding.lower() not in (
        "iso-8859-1",
        "latin-1",
        "ascii",
    ):
        candidates.append(header_encoding)
    candidates.append("utf-8")
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    match = re.search(rb'charset=["\']?([A-Za-z0-9_-]+)', raw[:4096])
    if match:
        try:
            return raw.decode(match.group(1).decode("ascii", "ignore"))
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("gb18030", errors="replace")


def _get(url: str, params: dict, timeout: float, retries: int = 1) -> requests.Response:
    """带一次重试：搜索引擎偶发返回空壳页或 5xx，重试比直接判失败更稳。

    重试时把读超时砍短——首次已经等满 timeout，再等一次会把整轮检索拖到 2 倍。
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        read_timeout = timeout if attempt == 0 else min(timeout, 5.0)
        try:
            response = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=(4, read_timeout),
                allow_redirects=True,
            )
            response.raise_for_status()
            if len(response.content) < 1500 and attempt < retries:
                time.sleep(0.3)  # 空壳页，稍等再试
                continue
            return response
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.4)
    if last_exc is None:
        raise RuntimeError(f"请求失败：{url}")
    raise last_exc


# ---------------- 相关性打分 ----------------

def _query_terms(query: str) -> set[str]:
    """英文按词、中文按 2-gram 切，用于粗略判断结果是否切题。"""
    lowered = (query or "").lower()
    terms = set(re.findall(r"[a-z0-9][a-z0-9._+-]*", lowered))
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        if len(run) == 1:
            terms.add(run)
        else:
            terms.update(run[i : i + 2] for i in range(len(run) - 1))
    return {term for term in terms if len(term) >= 2 or term.isdigit()}


def _primary_term(query: str) -> str:
    """题干的主体词（人名/机构/作品/产品），用于提示与结果过滤。

    先把问句压成关键词，再取实体候选：题干里的「截至」「多少」「提出」这类
    脚手架与属性词都会被跳过，否则会把提问词当成检索主体。
    """
    found = _candidates(keyword_query(query) or (query or ""))
    return found[0] if found else ""


def _looks_offtopic(query: str, results: list[dict]) -> bool:
    """粗略判断这批结果是否根本没命中题干主体。

    典型退化：中文引擎把长查询拆成单字，返回「赵（汉语汉字）」这类字典页，
    表面上"有结果"，实际一条都用不上。这里只用与题目无关的通用信号：
    题干词项在结果里的命中率、字典类词条的占比，以及主体词是否完全不出现。
    """
    if not results:
        return True
    terms = _query_terms(query)
    best = max((_relevance(terms, item) for item in results), default=0.0)
    dict_hits = 0
    for item in results:
        host = (item.get("host") or "").lower() or (urlparse(item.get("url") or "").netloc or "").lower()
        title = item.get("title") or ""
        if any(host == name or host.endswith("." + name) for name in DICT_HOSTS):
            dict_hits += 1
        elif any(mark in title for mark in DICT_TITLE_MARKS):
            dict_hits += 1
    share = dict_hits / max(1, len(results))

    # 题干主体（人名/机构/梗名）在所有结果里一次都没出现 —— 这批结果换个题也能用，
    # 就是跑题。用「任一候选出现即可」而不是单一主体词：中文题干里主体词经常被
    # 平台名、属性词粘住，只认一个词容易误杀正确结果。
    entities = _candidates(keyword_query(query) or query)
    if entities:
        joined = " ".join(
            f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('url') or ''}"
            for item in results
        ).lower()
        if not any(name in joined for name in entities):
            return True

    return best < 0.12 or (best < 0.25 and share >= 0.6)


def _relevance(terms: set[str], item: dict) -> float:
    """0~1 的相关度：标题命中权重最高，其次摘要，最后 URL。"""
    if not terms:
        return 0.0
    title = (item.get("title") or "").lower()
    snippet = (item.get("snippet") or "").lower()
    url = (item.get("url") or "").lower()
    hit = 0
    for term in terms:
        if term in title:
            hit += 2
        elif term in snippet:
            hit += 1
        elif term in url:
            hit += 1
    return min(1.0, hit / (len(terms) * 2))


# ---------------- 后端实现 ----------------

def _parse_bing(text: str, limit: int) -> list[dict]:
    tree = LH.fromstring(text)
    items: list[dict] = []
    nodes = tree.xpath(
        '//li[contains(concat(" ", normalize-space(@class), " "), " b_algo ")]'
    )
    for node in nodes:
        classes = (node.get("class") or "").lower()
        if any(marker in classes for marker in AD_MARKERS):
            continue  # 广告位直接跳过
        anchors = node.xpath(".//h2/a[@href]") or node.xpath(".//h3/a[@href]")
        if not anchors:
            continue
        anchor = anchors[0]
        title = _clean(anchor.text_content())
        url = _unwrap_bing(anchor.get("href", ""))
        if not title or not url.startswith("http"):
            continue
        snippet = _clean(" ".join(node.xpath(".//p//text()")))
        items.append({"title": title, "url": url, "snippet": snippet[:300]})
        if len(items) >= limit:
            break
    return items


def _search_bing(query: str, limit: int, timeout: float, fresh: bool = False) -> list[dict]:
    params = {"q": query, "setlang": "zh-hans", "ensearch": "0"}
    if fresh:
        params["qft"] = "sortbydate"  # 让中文索引偏向最新页面
    response = _get(BING_CN_URL, params, timeout)
    items = _parse_bing(_decode_html(response.content, response.encoding), limit)
    if not items:
        raise RuntimeError("Bing 中文索引没有解析到结果")
    return items


def _search_bing_global(
    query: str, limit: int, timeout: float, fresh: bool = False
) -> list[dict]:
    params = {"q": query, "setlang": "en"}
    if fresh:
        params["qft"] = "sortbydate"
    response = _get(BING_GLOBAL_URL, params, timeout)
    items = _parse_bing(_decode_html(response.content, response.encoding), limit)
    if not items:
        raise RuntimeError("Bing 国际索引没有解析到结果")
    return items


def _search_duckduckgo(
    query: str, limit: int, timeout: float, fresh: bool = False
) -> list[dict]:
    dead = _ddg_dead_reason()
    if dead:
        raise RuntimeError(dead)
    try:
        response = _get(DDG_URL, {"q": query, "kl": "cn-zh"}, timeout)
    except requests.RequestException:
        _note_ddg_dead("超时或连接失败")
        raise
    tree = LH.fromstring(_decode_html(response.content, response.encoding))
    items: list[dict] = []
    for node in tree.xpath('//div[contains(@class, "result")]'):
        classes = (node.get("class") or "").lower()
        if "result--ad" in classes:
            continue
        anchors = node.xpath('.//a[contains(@class, "result__a")][@href]')
        if not anchors:
            continue
        anchor = anchors[0]
        title = _clean(anchor.text_content())
        url = _unwrap_ddg(anchor.get("href", ""))
        if not title or not url.startswith("http"):
            continue
        snippet_nodes = node.xpath('.//a[contains(@class, "result__snippet")]')
        snippet = _clean(snippet_nodes[0].text_content()) if snippet_nodes else ""
        items.append({"title": title, "url": url, "snippet": snippet[:300]})
        if len(items) >= limit:
            break
    if not items:
        raise RuntimeError("DuckDuckGo 没有解析到结果")
    return items


# Tavily 额度/鉴权一旦失效，本轮不再试：每多问一次就多等一个超时，
# 而额度用尽时它一定失败——不如把时间留给还活着的后端。
_TAVILY_GATE = {"dead_until": 0.0, "reason": "", "key": ""}


def _tavily_dead_reason(key: str = "") -> str:
    # 换了 key（重新配置额度）就立刻重试，不要被上一把 key 的失败挡住。
    if key and _TAVILY_GATE["key"] and key != _TAVILY_GATE["key"]:
        _TAVILY_GATE.update({"dead_until": 0.0, "reason": ""})
    _TAVILY_GATE["key"] = key or _TAVILY_GATE["key"]
    if _TAVILY_GATE["dead_until"] > time.time():
        return f"Tavily 暂不可用（{_TAVILY_GATE['reason']}）"
    return ""


def _note_tavily_error(exc: Exception) -> None:
    text = str(exc)
    if re.search(r"\b(401|402|403|432|433)\b", text):
        _TAVILY_GATE["dead_until"] = time.time() + 1800
        _TAVILY_GATE["reason"] = "额度或鉴权失效"


def _tavily_request(api_key: str, payload: dict, timeout: float) -> dict:
    """Tavily REST 调用：Bearer 认证，连接/读取分别设超时。"""
    response = requests.post(
        "https://api.tavily.com/search",
        json=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        timeout=(6, timeout),
    )
    response.raise_for_status()
    return response.json()


def quick_answer(query: str, timeout: float = 30.0, limit: int = 5) -> dict:
    """向 Tavily 直接要一个带引用的综合答案（advanced + include_answer）。

    这是"先给结论、再去核对"的入口：答案由搜索服务基于抓到的网页生成，
    我们只负责透传，不做二次加工；调用失败时返回 ok=False，上层照常走检索链路。
    """
    load_env()
    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key:
        return {"ok": False, "error": "未配置 TAVILY_API_KEY", "answer": "", "results": []}
    dead = _tavily_dead_reason(api_key)
    if dead:
        return {"ok": False, "error": dead, "answer": "", "results": []}
    payload = {
        "query": query,
        "max_results": limit,
        "search_depth": "advanced",
        "include_answer": "advanced",
    }
    try:
        response = _tavily_request(api_key, payload, timeout)
    except Exception as exc:
        _note_tavily_error(exc)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "answer": "", "results": []}

    rows = []
    for row in (response.get("results") or [])[:limit]:
        if row.get("url"):
            rows.append(
                {
                    "title": _clean(row.get("title", "")),
                    "url": row["url"],
                    "snippet": _clean(row.get("content", ""))[:220],
                }
            )
    answer = (response.get("answer") or "").strip()
    return {"ok": bool(answer or rows), "answer": answer, "results": rows}


def _search_tavily(
    query: str, limit: int, timeout: float, fresh: bool = False
) -> list[dict]:
    load_env()
    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 TAVILY_API_KEY")
    dead = _tavily_dead_reason(api_key)
    if dead:
        raise RuntimeError(dead)
    # 直接用 REST 接口，省掉 tavily-python 依赖（打包和部署都更轻）
    # advanced 深度会做多轮召回 + 正文抽取，摘要信息量明显高于 basic；
    # chunks_per_source 让每条结果多给几段最相关正文，省掉一次网页抓取。
    payload: dict = {
        "query": query,
        "max_results": max(limit, 6),
        "search_depth": "advanced",
        "chunks_per_source": 3,
        "include_answer": False,
    }

    response = None
    if fresh:
        # 时效性问题优先抓近 30 天新闻；返回空则退回通用检索
        try:
            response = _tavily_request(api_key, {**payload, "topic": "news", "days": 30}, timeout)
        except Exception:
            response = None
        if response is not None and not response.get("results"):
            response = None
    if response is None:
        try:
            response = _tavily_request(api_key, payload, timeout)
        except Exception as exc:
            _note_tavily_error(exc)
            raise

    items = []
    for row in response.get("results", [])[:limit]:
        url = row.get("url", "")
        if not url:
            continue
        items.append(
            {
                "title": _clean(row.get("title", "")),
                "url": url,
                # advanced 模式下 content 是正文片段而非一句话摘要，放宽到 600 字
                "snippet": _clean(row.get("content", ""))[:600],
            }
        )
    if not items:
        raise RuntimeError("Tavily 没有返回结果")
    return items


# 官方文档示例里两个域名都在用（api.bochaai.com / api.bocha.cn），互为备用
BOCHA_URLS = (
    "https://api.bochaai.com/v1/web-search",
    "https://api.bocha.cn/v1/web-search",
)

# 博查按次计费，额度或鉴权一旦失效，本轮不再试：每多问一次都是白花的时间和钱
_BOCHA_GATE = {"dead_until": 0.0, "reason": "", "key": ""}


def _bocha_dead_reason(key: str = "") -> str:
    # 换了 key（补了额度）就立刻重试，不被上一把 key 的失败挡住
    if key and _BOCHA_GATE["key"] and key != _BOCHA_GATE["key"]:
        _BOCHA_GATE.update({"dead_until": 0.0, "reason": ""})
    _BOCHA_GATE["key"] = key or _BOCHA_GATE["key"]
    if _BOCHA_GATE["dead_until"] > time.time():
        return f"博查暂不可用（{_BOCHA_GATE['reason']}）"
    return ""


def _note_bocha_error(exc: Exception) -> None:
    text = str(exc)
    if any(code in text for code in (" 401 ", " 402 ", " 403 ", " 429 ", " 432 ", " 433 ")):
        _BOCHA_GATE["dead_until"] = time.time() + 1800
        _BOCHA_GATE["reason"] = "额度或鉴权失效"


def _search_bocha(
    query: str, limit: int, timeout: float, fresh: bool = False
) -> list[dict]:
    """博查（BochaAI）Web Search：面向 AI 的中文索引，国内可直连。

    实测特征（决定接入方式）：
    - summary 约 800 字，是「与问题语义最相关」的正文摘要；snippet 只有约 100 字，
      多是文章开头。所以 summary 优先。
    - 摘要会剥掉署名（人名/单位），所以「谁提出了 XX」这类题必须再抓一次正文，
      博查只负责告诉我们「哪篇文章」。
    - 不支持 site: 语法；对低曝光人名（如知乎大 V）几乎没有索引，
      这类查询要靠别的后端补。
    """
    load_env()
    api_key = os.environ.get("BOCHA_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 BOCHA_API_KEY")
    dead = _bocha_dead_reason(api_key)
    if dead:
        raise RuntimeError(dead)
    payload = {
        "query": query,
        "count": max(limit, 8),
        "page": 1,
        "summary": True,  # 顺带取摘要，作为 snippet 缺失时的兜底
        "freshness": "oneMonth" if fresh else "noLimit",
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body: dict | None = None
    last_error = ""
    for url in BOCHA_URLS:
        try:
            response = requests.post(url, json=payload, headers=headers, timeout=(6, timeout))
            response.raise_for_status()
            body = response.json()
            break
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            _note_bocha_error(exc)
            if _bocha_dead_reason(api_key):
                raise RuntimeError(last_error) from exc
    if body is None:
        raise RuntimeError(f"博查请求失败：{last_error}")

    code = body.get("code")
    if code not in (None, 200):
        # 不同网关版本分别用 msg / message，两个都认
        raise RuntimeError(f"博查返回错误：{body.get('msg') or body.get('message') or code}")

    pages = ((body.get("data") or {}).get("webPages") or {}).get("value") or []
    items: list[dict] = []
    for row in pages[:limit]:
        url = row.get("url") or ""
        if not url:
            continue
        snippet = _clean(row.get("snippet") or "")
        summary = _clean(row.get("summary") or "")
        # 实测：summary 约 800 字且是「与问题语义最相关」的正文摘要，snippet 只有约 100 字
        # 且基本是文章开头。答案是「哪篇文章 + 正文细节」，所以 summary 优先，snippet 兜底。
        text = summary or snippet
        items.append(
            {
                "title": _clean(row.get("name") or ""),
                "url": url,
                "snippet": text[:700],
                "date": (row.get("datePublished") or "")[:10],
            }
        )
    if not items:
        raise RuntimeError("博查没有返回结果")
    return items


# Firecrawl Search：POST /v2/search，Bearer 鉴权，返回 data.web 的 url/title/description。
# 计费 2 credits / 10 条；scrapeOptions 会按结果条数另计 credit，故默认不抓正文，
# 只把它当成「博查之外的第二套独立索引」，正文细节仍交给 web_fetch。
FIRECRAWL_URL = "https://api.firecrawl.dev/v2/search"

# 额度或鉴权失效后熔断，避免每个方向都白打一次
_FIRECRAWL_GATE = {"dead_until": 0.0, "reason": "", "key": ""}


def _firecrawl_dead_reason(key: str = "") -> str:
    if key and _FIRECRAWL_GATE["key"] and key != _FIRECRAWL_GATE["key"]:
        _FIRECRAWL_GATE.update({"dead_until": 0.0, "reason": ""})
    _FIRECRAWL_GATE["key"] = key or _FIRECRAWL_GATE["key"]
    if _FIRECRAWL_GATE["dead_until"] > time.time():
        return f"Firecrawl 暂不可用（{_FIRECRAWL_GATE['reason']}）"
    return ""


def _note_firecrawl_error(exc: Exception) -> None:
    text = str(exc)
    if any(code in text for code in (" 401 ", " 402 ", " 403 ", " 429 ", " 432 ", " 433 ")):
        _FIRECRAWL_GATE["dead_until"] = time.time() + 1800
        _FIRECRAWL_GATE["reason"] = "额度或鉴权失效"


def _search_firecrawl(
    query: str, limit: int, timeout: float, fresh: bool = False
) -> list[dict]:
    """Firecrawl Search：独立索引，description 通常贴着查询词，作为博查的第二来源。

    未配置 FIRECRAWL_API_KEY 时直接报错跳过，不影响其它后端；
    只查 web 源（不混 news/images），不默认传 scrapeOptions，省 credit。
    """
    load_env()
    api_key = os.environ.get("FIRECRAWL_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 FIRECRAWL_API_KEY")
    dead = _firecrawl_dead_reason(api_key)
    if dead:
        raise RuntimeError(dead)
    payload = {
        "query": query,
        "limit": max(1, min(limit, 8)),
        "sources": ["web"],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        # 实测该接口单次 3~18s 波动（冷启动更慢）；作为尽力而为后端，由调用方用
        # 独立宽限时间决定等多久，这里给足自身读超时，避免把慢请求误判成 key 失效。
        response = requests.post(
            FIRECRAWL_URL,
            json=payload,
            headers=headers,
            timeout=max(8.0, min(float(timeout), 20.0)),
        )
        response.raise_for_status()
        body = response.json()
    except Exception as exc:  # noqa: BLE001
        _note_firecrawl_error(exc)
        raise RuntimeError(f"Firecrawl 请求失败：{type(exc).__name__}: {exc}") from exc

    if body.get("success") is False:
        raise RuntimeError(
            f"Firecrawl 返回失败：{body.get('error') or body.get('message') or ''}"
        )

    data = body.get("data")
    # v2 返回 {"data": {"web": [...]}}；通用化兜底：data 直接是列表也能读
    rows: list[dict] = []
    if isinstance(data, dict):
        rows = data.get("web") or []
    elif isinstance(data, list):
        rows = data
    items: list[dict] = []
    for row in rows[:limit]:
        url = row.get("url") or ""
        if not url:
            continue
        text = _clean(
            row.get("description") or row.get("markdown") or row.get("snippet") or ""
        )
        items.append(
            {
                "title": _clean(row.get("title") or ""),
                "url": url,
                "snippet": text[:700],
                "date": (row.get("date") or "")[:10],
            }
        )
    if not items:
        raise RuntimeError("Firecrawl 没有返回结果")
    return items


BACKENDS = {
    "bing": _search_bing,
    "bing-global": _search_bing_global,
    "duckduckgo": _search_duckduckgo,
    "tavily": _search_tavily,
    "bocha": _search_bocha,
    "firecrawl": _search_firecrawl,
}

# 查询扩展变体交给所有后端跑：Tavily 对自然语言问句和关键词串的召回不同，
# 两个变体并行发出只多几百毫秒，覆盖度提升明显。
# Firecrawl 按次计费，不参与多变体：只用主查询跑一次，控制 credit 消耗。
# 另外只让「语言对口」的付费后端跑多变体（见 _plan_jobs）：中文题博查跑多变体、
# Tavily 只跑主查询；英文题反过来。这样省额度，也少让非母语引擎的噪声占结果位。
MULTI_QUERY_BACKENDS = {"bing", "bing-global", "duckduckgo", "tavily", "bocha"}


def _plan_jobs(chosen: list[str], queries: list[str]) -> list[tuple[str, str]]:
    """给每个 (后端, 查询变体) 排任务：付费后端只跑与它语种匹配的多变体。"""
    if not queries:
        return []
    cjk = is_cjk_query(queries[0])
    jobs: list[tuple[str, str]] = []
    for name in chosen:
        multi = name in MULTI_QUERY_BACKENDS
        if name == "tavily" and cjk:
            multi = False
        elif name == "bocha" and not cjk:
            multi = False
        variants = queries if multi else queries[:1]
        jobs.extend((name, q) for q in variants)
    return jobs

# 尽力而为的慢后端：照常并发提交，但只多等一个很短宽限，没回来就放弃，
# 不让单个慢接口拖住整轮搜索（实测 Firecrawl 冷启动可到 ~18s，热请求 ~3s）。
BEST_EFFORT_BACKENDS = {"firecrawl"}
BEST_EFFORT_GRACE_S = 5.0


def normalise_backends(value) -> list[str]:
    if isinstance(value, str):
        names = [part.strip().lower() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        names = [str(part).strip().lower() for part in value]
    else:
        names = []
    valid = [name for name in names if name in BACKENDS]
    return list(dict.fromkeys(valid)) or normalise_backends(DEFAULT_BACKENDS)


# ---------------- 主流程 ----------------

def _cache_get(key: tuple) -> dict | None:
    if CACHE_TTL <= 0:
        return None
    hit = _CACHE.get(key)
    if not hit:
        return None
    saved_at, payload = hit
    if time.time() - saved_at > CACHE_TTL:
        _CACHE.pop(key, None)
        return None
    return payload


def _cache_put(key: tuple, payload: dict) -> None:
    if CACHE_TTL <= 0:
        return
    if len(_CACHE) > 128:
        _CACHE.clear()
    _CACHE[key] = (time.time(), payload)


def is_authority_host(host: str) -> bool:
    """判断域名是否属于权威来源（政府/教育/国际组织/标准组织/权威百科）。

    只看域名后缀与已知组织域，与题目内容无关，任何领域都适用。
    """
    host = (host or "").lower().strip(".")
    if not host:
        return False
    if any(host == item or host.endswith("." + item) for item in AUTHORITY_HOSTS):
        return True
    return any(host.endswith(suffix) for suffix in AUTHORITY_SUFFIXES)


def _discover_authority(
    results: list[dict],
    min_hits: int = FOLLOWUP_MIN_HITS,
    require_official: bool = True,
    core_terms: tuple[str, ...] = (),
) -> str:
    """从首轮结果里发现「值得定向的站点」，用于二段 site: 补检。

    默认只认权威站点；指定来源题放宽为「结果里反复出现、且带着题干主体词的站点」，
    因为这类题的一手页可能在专业站、平台官方域或机构博客上，后缀并不权威。
    仍然不预设任何站点名或题目实体，候选完全由结果自己给出。
    """
    counts: dict[str, int] = {}
    order: dict[str, int] = {}
    for position, item in enumerate(results):
        host = (item.get("host") or "").lower()
        if not host or _is_search_result_page(item.get("url") or ""):
            continue
        if require_official and not is_authority_host(host):
            continue
        if core_terms:
            haystack = f"{item.get('title', '')} {item.get('url', '')}".lower()
            if not any(str(term).lower() in haystack for term in core_terms):
                continue
        counts[host] = counts.get(host, 0) + 1
        order.setdefault(host, position)
    if not counts:
        return ""
    best = max(counts, key=lambda h: (counts[h], -order.get(h, 0)))
    return best if counts[best] >= min_hits else ""


def _followup_query(query: str, host: str) -> str:
    """去掉题干里的问句噪声，拼成「核心实体 + site:域名」的定向查询。"""
    core = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query or "")
    core = re.sub(r"https?://\S+", " ", core)
    for phrase in ("请问", "请", "帮我", "查一下", "查询", "根据", "以下", "下面", "题干"):
        core = core.replace(phrase, " ")
    core = _clean(re.sub(r"[，。；：？！、,.;:?!]", " ", core)).strip()
    core = " ".join(core.split())[:80]
    return f"{core} site:{host}".strip() if core else ""


def _authority_followup(
    query: str,
    results: list[dict],
    chosen: list[str],
    limit: int,
    timeout: float,
    allow_any_host: bool = False,
) -> tuple[list[dict], str]:
    """首轮结果里某站点反复出现时，补一条 site: 查询把它的一手页面顶上来。

    默认只认权威站点；题干指定来源时放宽到「带主体词的重复站点」。
    只补一条、只用一个后端、超时很短，避免为了一点召回把整题时间预算吃掉。
    返回 (补充结果, 目标域名)，没有可补的返回 ([], "")。
    """
    if "site:" in (query or "").lower():
        return [], ""
    core_terms = _candidates(keyword_query(query) or query)[:2] if allow_any_host else ()
    host = _discover_authority(
        results,
        min_hits=1 if allow_any_host else FOLLOWUP_MIN_HITS,
        require_official=not allow_any_host,
        core_terms=core_terms,
    )
    if not host:
        return [], ""
    target = _followup_query(query, host)
    if not target:
        return [], ""
    # 二段 site: 补检按语种选索引：中文题用中文索引，英文题用国际索引，
    # 否则英文 site: 查询落到中文索引里常被本地化结果淹没。
    preference = (
        ("bing", "bing-global", "tavily") if is_cjk_query(query) else ("bing-global", "bing", "tavily")
    )
    backend = next((name for name in preference if name in BACKENDS), chosen[0])
    if backend not in BACKENDS:
        return [], ""
    try:
        items = BACKENDS[backend](target, min(limit, FOLLOWUP_MAX_ITEMS + 2), FOLLOWUP_TIMEOUT, False)
    except Exception:
        return [], ""
    fresh: list[dict] = []
    for item in items or []:
        url = item.get("url") or ""
        if not url or _is_search_result_page(url):
            continue
        if not allow_any_host and not is_authority_host((urlparse(url).netloc or "").lower()):
            continue
        fresh.append(item)
    return fresh[:FOLLOWUP_MAX_ITEMS], host


def _merge_variants(
    raw: dict[str, dict[str, list[dict]]], chosen: list[str], queries: list[str]
) -> dict[str, list[dict]]:
    """合并同一后端多个方向的检索结果，按「各方向轮询」而不是「一个方向占满」。

    方向之间是并列的子代理：如果按方向顺序拼接，排后面的方向（如原题自然问句）
    即使第 1 条就是答案页，也会被排在第 10 条之外，融合时根本进不了前几名。
    这里改成每个方向各取第 1 条、各取第 2 条……轮流排队，同 URL 只留第一次出现。
    """
    ranked: dict[str, list[dict]] = {}
    for name in chosen:
        per_query = [list(raw.get(name, {}).get(q, [])) for q in queries]
        bucket: list[dict] = []
        seen_urls: set[str] = set()
        longest = max((len(items) for items in per_query), default=0)
        for rank in range(longest):
            for items in per_query:
                if rank >= len(items):
                    continue
                row = items[rank]
                key = _normalise_url(row.get("url", ""))
                if not key or key in seen_urls:
                    continue
                seen_urls.add(key)
                bucket.append(row)
        if bucket:
            ranked[name] = bucket
    return ranked


def _parallel_search(
    chosen: list[str],
    queries: list[str],
    limit: int,
    timeout: float,
    fresh: bool,
) -> tuple[dict[str, dict[str, list[dict]]], dict[str, dict], list[str]]:
    """并行跑「后端 × 查询变体」，返回 (原始结果, 后端报告, 错误列表)。

    抽成函数是因为要跑两趟：首轮正常查，跑题/空手时再用关键词重查一次。
    """
    raw: dict[str, dict[str, list[dict]]] = {}
    reports: dict[str, dict] = {}
    errors: list[str] = []

    # 每个 (后端, 查询变体) 一个任务：变体用于扩大召回，不改变单后端的排序语义
    jobs = _plan_jobs(chosen, queries)
    if not jobs:
        return raw, reports, errors

    # 注意：不能用 with 管理线程池——as_completed 超时只是"不再等结果"，
    # with 退出时的 shutdown(wait=True) 仍会阻塞到慢后端跑完（实测能拖到 30s）。
    pool = ThreadPoolExecutor(max_workers=max(1, len(jobs)))
    started = {job: time.perf_counter() for job in jobs}

    def absorb(future, name: str, q: str, timed_out: bool = False) -> None:
        """收下一个任务的结果/错误写入 raw 与 reports；超时未完成只记报告。"""
        elapsed = int((time.perf_counter() - started[(name, q)]) * 1000)
        if timed_out and not future.done():
            if name == "duckduckgo":
                _note_ddg_dead("连续等待超时")
            if q == queries[0]:
                reports[name] = {
                    "ok": False,
                    "count": 0,
                    "ms": elapsed,
                    "error": "等待超时，已跳过",
                }
                errors.append(f"{name}: 等待超时，已跳过")
            return
        try:
            items = future.result(timeout=0)
        except Exception as exc:  # 单个后端失败不影响整体
            if name == "duckduckgo" and (
                isinstance(exc, requests.Timeout)
                or isinstance(exc, requests.ConnectionError)
                or "timed out" in str(exc).lower()
            ):
                _note_ddg_dead("超时或连接失败")
            if q == queries[0]:
                message = f"{type(exc).__name__}: {exc}"
                errors.append(f"{name}: {message}")
                reports[name] = {
                    "ok": False,
                    "count": 0,
                    "ms": elapsed,
                    "error": message[:200],
                }
            return
        raw.setdefault(name, {})[q] = items
        if q == queries[0]:
            reports[name] = {
                "ok": bool(items),
                "count": len(items),
                "ms": elapsed,
                "error": "",
            }

    try:
        futures = {
            pool.submit(BACKENDS[name], q, limit, timeout, fresh): (name, q)
            for name, q in jobs
        }
        fast = {f: k for f, k in futures.items() if k[0] not in BEST_EFFORT_BACKENDS}
        slow = {f: k for f, k in futures.items() if k[0] in BEST_EFFORT_BACKENDS}

        # 常规后端：按整体超时等待
        try:
            for future in as_completed(fast, timeout=timeout + 2):
                name, q = fast[future]
                absorb(future, name, q)
        except Exception:
            # 整体等待超时：没跑完的常规后端按超时记录
            for future, (name, q) in fast.items():
                if name not in reports:
                    absorb(future, name, q, timed_out=True)

        # 尽力而为后端：只多等很短宽限，没回来就丢掉，不拖慢整轮
        if slow:
            done, _pending = wait(list(slow), timeout=BEST_EFFORT_GRACE_S)
            for future in done:
                name, q = slow[future]
                absorb(future, name, q)
            for future, (name, q) in slow.items():
                if future not in done:
                    absorb(future, name, q, timed_out=True)
    finally:
        # 慢后端留在后台自己收尾，不再阻塞主流程
        pool.shutdown(wait=False, cancel_futures=True)
    return raw, reports, errors


def search(
    query: str,
    limit: int = 5,
    backends=None,
    timeout: float = 12.0,
    use_cache: bool = True,
    original: str = "",
) -> dict:
    """并行请求所有后端（含查询扩展变体），返回融合后的结果和后端报告。"""
    query = (query or "").strip()
    if not query:
        return {
            "ok": False,
            "query": query,
            "queries": [],
            "results": [],
            "backends": {},
            "errors": ["搜索关键词为空"],
            "elapsed_ms": 0,
        }

    limit = max(1, min(int(limit or 5), 10))
    chosen = normalise_backends(
        backends if backends is not None else os.environ.get("DSH_SEARCH_BACKENDS")
    )
    fresh = is_fresh_query(query)
    # 总分总：主流程把题干拆成 3-4 个并行方向（原句/关键词/时点/主体/原始文件），
    # 每个方向像一名子代理各自去查；空手的方向在融合时自动被丢弃，最后汇总去重。
    directions = plan_directions(query, original)
    queries = [item for _label, item in directions] or expand_queries(query)

    cache_key = (query, limit, tuple(chosen), fresh, original[:120])
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            payload = dict(cached)
            payload["cached"] = True
            payload["elapsed_ms"] = 0
            return payload

    started_all = time.perf_counter()
    raw, reports, errors = _parallel_search(chosen, queries, limit, timeout, fresh)

    # 按查询变体顺序合并（主查询结果在前），同 URL 只保留第一次出现
    ranked = _merge_variants(raw, chosen, queries)

    for name in chosen:
        reports.setdefault(
            name, {"ok": False, "count": 0, "ms": 0, "error": "无结果"}
        )

    results = fuse(ranked, chosen, limit, query)

    # 二段检索：从首轮结果里发现权威站点，补一条 site: 查询取一手页面。
    # 通用启发式，不依赖「哪个领域该去哪个站」的写死映射。
    followup_host = ""
    if results and not fresh:
        extra, followup_host = _authority_followup(
            query,
            results,
            chosen,
            limit,
            min(timeout, FOLLOWUP_TIMEOUT + 2),
            allow_any_host=_wants_specified_source(f"{query} {original}"),
        )
        if extra:
            known = {_normalise_url(item.get("url", "")) for item in results}
            injected: list[dict] = []
            for item in extra:
                key = _normalise_url(item.get("url", ""))
                if not key or key in known:
                    continue
                known.add(key)
                item.setdefault("sources", [])
                item.setdefault("host", (urlparse(item.get("url", "")).netloc or "").lower())
                item["official"] = True
                injected.append(item)
            if injected:
                # 一手页面插在首位之后：既顶上来，又不打乱最相关的那条
                results = results[:1] + injected + results[1:]
    if followup_host:
        reports["followup"] = {
            "ok": True,
            "count": FOLLOWUP_MAX_ITEMS,
            "ms": 0,
            "error": "",
            "site": followup_host,
        }

    # 跑题时把不含主体词的结果剔掉再交给模型。博查这类后端在低曝光实体上会返回
    # 「百万网红劈腿21人」这种靠单个数字蹭到的页面，留在列表里只会把模型带偏；
    # 全都不含主体词就返回空，让模型换个短词重搜——空手比带偏强。
    primary = _primary_term(query)
    offtopic = _looks_offtopic(query, results)
    names = _candidates(keyword_query(query) or query)
    if offtopic and names:
        results = [
            item
            for item in results
            if any(
                name in f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('url') or ''}".lower()
                for name in names
            )
        ]
        # 过滤后还留着命中主体词的结果：说明只是相关度分数偏低、并非跑题，
        # 保留它们即可；不能再拿「单字主体候选」重查一遍把对的结果覆盖成泛词页。
        offtopic = not results

    # 空手或跑题时自己再换查询，不等模型下一轮来试。
    # 顺序是「实体名单独搜 → 关键词串」：中文引擎对带属性词的长查询会退化成单字，
    # 而只搜实体往往一击命中（这是通用规律，不是某道题的特例）。
    retried = ""
    if (not results or offtopic) and not fresh:
        attempts: list[str] = []
        for name in _candidates(keyword_query(query) or query)[:2]:
            if len(name) >= 2 and name.lower() != _clean(query).lower() and name not in attempts:
                attempts.append(name)
        alt = keyword_query(query, 40)
        if alt and len(alt) >= 2 and alt.lower() != _clean(query).lower() and alt not in attempts:
            attempts.append(alt)
        for candidate in attempts[:2]:
            raw2, reports2, errors2 = _parallel_search(
                chosen, [candidate], limit, min(timeout, 7.0), fresh
            )
            ranked2 = _merge_variants(raw2, chosen, [candidate])
            alt_results = fuse(ranked2, chosen, limit, candidate) if ranked2 else []
            if alt_results and not _looks_offtopic(candidate, alt_results):
                results = alt_results
                retried = candidate
                primary = _primary_term(candidate) or primary
                offtopic = False
                reports.update(reports2)
                queries = queries + [candidate]
                directions.append(("重试", candidate))
                for name, mapping in (raw2 or {}).items():
                    raw.setdefault(name, {}).update(mapping)
                errors.extend(errors2)
                break

    # 每个方向的命中数：空手方向就是「没爬到的子代理」，在融合时已自然丢弃
    direction_report = []
    for label, dq in directions:
        hits = sum(len(raw.get(name, {}).get(dq, [])) for name in chosen)
        direction_report.append({"label": label, "query": dq, "count": hits, "ok": hits > 0})

    payload = {
        "ok": bool(results),
        "query": query,
        "queries": queries,
        "directions": direction_report,
        "fresh": fresh,
        "primary": primary,
        "results": results,
        "offtopic": offtopic,
        "retried": retried,
        "backends": reports,
        "followup": followup_host,
        "errors": errors,
        "elapsed_ms": int((time.perf_counter() - started_all) * 1000),
        "cached": False,
    }
    if payload["ok"]:
        _cache_put(cache_key, payload)
    return payload


BACKEND_FAMILY = {
    "bing": "bing",
    "bing-global": "bing",
    "duckduckgo": "duckduckgo",
    "tavily": "tavily",
    "bocha": "bocha",
    "firecrawl": "firecrawl",
}

FAMILY_WEIGHTS = {
    "bing": 1.0,
    "duckduckgo": 1.0,
    "tavily": 1.15,  # Tavily 已经做过正文抽取，通常质量更稳
    "bocha": 1.15,   # 博查同样返回正文摘要，中文召回稳
    "firecrawl": 1.1,  # 独立索引 + 相关片段的 description，作为第二检索源
}

# 按题目语种分工：中文题博查的索引密度与摘要质量最高；英文题 Tavily/Firecrawl
# 的海外索引更对口，博查在英文题上容易拿中文热点页凑数（实测会排到首位）。
CJK_FAMILY_WEIGHTS = {
    "bing": 1.0,
    "duckduckgo": 1.0,
    "tavily": 1.02,
    "bocha": 1.25,
    "firecrawl": 1.12,
}
LATIN_FAMILY_WEIGHTS = {
    "bing": 1.0,
    "duckduckgo": 1.0,
    "tavily": 1.22,
    "bocha": 0.9,
    "firecrawl": 1.15,
}

FAMILY_WEIGHTS_FALLBACK = 1.0


def _family_weights(query: str = "") -> dict[str, float]:
    if not (query or "").strip():
        return FAMILY_WEIGHTS
    return CJK_FAMILY_WEIGHTS if is_cjk_query(query) else LATIN_FAMILY_WEIGHTS


def _is_homepage(entry: dict) -> bool:
    """站点首页/门户首页对具体问题几乎没用，排到后面去。"""
    url = entry.get("url") or ""
    try:
        path = urlparse(url).path.strip("/")
    except ValueError:
        return False
    if path:
        return False
    title = (entry.get("title") or "").lower()
    return any(
        marker in title
        for marker in ("welcome", "首页", "官方网站", "home page", "百度一下")
    )


def fuse(
    ranked: dict[str, list[dict]],
    chosen: list[str],
    limit: int,
    query: str = "",
) -> list[dict]:
    """RRF 融合 + 轮次交错 + 站点限流。

    - 同一 family（Bing 中文/国际索引属于同一索引家族）只取最好排名计分，
      避免两个 Bing 结果互相叠加把 Tavily 完全挤掉。
    - 输出按轮次从各后端各取一条，保证每个可用后端都有代表结果。
    - 同一域名最多占 MAX_PER_HOST 条，避免单个站点刷满结果。
    - 第一轮跳过完全不相关的条目和站点首页；数量不够时再放宽，保证有结果。
    """
    terms = _query_terms(query)
    weights = _family_weights(query)
    entries: dict[str, dict] = {}
    for name in chosen:
        family = BACKEND_FAMILY.get(name, name)
        for rank, item in enumerate(ranked.get(name, []), 1):
            if len(_clean(item.get("snippet", ""))) < MIN_SNIPPET_CHARS and len(
                _clean(item.get("title", ""))
            ) < MIN_SNIPPET_CHARS:
                continue
            url = (item.get("url") or "").strip()
            if _is_search_result_page(url):
                continue
            key = _normalise_url(url) if url else _clean(item.get("title", "")).lower()
            if not key:
                continue
            entry = entries.get(key)
            if entry is None:
                entry = {
                    "title": item.get("title", ""),
                    "url": url,
                    "snippet": item.get("snippet", ""),
                    "host": _host(url),
                    "sources": [],
                    "family_rank": {},
                    "score": 0.0,
                    "relevance": 0.0,
                    "best_rank": rank,
                }
                entries[key] = entry
            if name not in entry["sources"]:
                entry["sources"].append(name)
            previous = entry["family_rank"].get(family)
            if previous is None or rank < previous:
                entry["family_rank"][family] = rank
            if len(item.get("snippet", "")) > len(entry["snippet"]):
                entry["snippet"] = item["snippet"]
            entry["best_rank"] = min(entry["best_rank"], rank)

    for entry in entries.values():
        entry["score"] = round(
            sum(
                weights.get(family, FAMILY_WEIGHTS_FALLBACK) / (RRF_K + rank)
                for family, rank in entry["family_rank"].items()
            ),
            5,
        )
        entry["relevance"] = round(_relevance(terms, entry), 3)
        entry["homepage"] = _is_homepage(entry)
        # 发布时间：题干带「截止到某日」时，模型必须靠它判断这条材料是否晚于截止日
        found = DATE_RE.search(entry.get("snippet") or "")
        entry["date"] = (
            f"{found.group(1)}-{int(found.group(2)):02d}-{int(found.group(3)):02d}"
            if found
            else ""
        )
        host = entry.get("host") or ""
        entry["official"] = is_authority_host(host)

    picked: list[dict] = []
    seen: set[str] = set()
    host_count: dict[str, int] = {}
    # 与题干语种匹配的付费后端先出结果（中文题博查、英文题 Tavily），
    # 再按轮次交错保证多样性
    ordered_backends = sorted(
        chosen,
        key=lambda name: -weights.get(
            BACKEND_FAMILY.get(name, name), FAMILY_WEIGHTS_FALLBACK
        ),
    )

    for strict in (True, False):
        if len(picked) >= limit:
            break
        cursors = {name: 0 for name in ordered_backends}
        while len(picked) < limit:
            advanced = False
            for name in ordered_backends:
                items = ranked.get(name, [])
                while cursors[name] < len(items):
                    item = items[cursors[name]]
                    cursors[name] += 1
                    key = (
                        _normalise_url(item.get("url", ""))
                        if item.get("url")
                        else _clean(item.get("title", "")).lower()
                    )
                    if not key or key in seen or key not in entries:
                        continue
                    entry = entries[key]
                    if strict and (entry["relevance"] < 0.1 or entry["homepage"]):
                        continue
                    host = entry.get("host") or ""
                    if host and host_count.get(host, 0) >= MAX_PER_HOST:
                        continue
                    seen.add(key)
                    if host:
                        host_count[host] = host_count.get(host, 0) + 1
                    entry.pop("family_rank", None)
                    picked.append(entry)
                    advanced = True
                    break
                if len(picked) >= limit:
                    break
            if not advanced or len(picked) >= limit:
                break
    return picked


def describe_backends(report: dict) -> str:
    """一行展示每个后端的状态，例如：bing OK 8条/820ms · tavily FAIL 超时。"""
    parts = []
    for name, info in report.get("backends", {}).items():
        if info.get("ok"):
            parts.append(f"{name} OK {info['count']}条/{info['ms']}ms")
        else:
            reason = (info.get("error") or "无结果").splitlines()[0][:40]
            parts.append(f"{name} FAIL {reason}/{info['ms']}ms")
    return " · ".join(parts) if parts else "无后端"


def format_results(report: dict) -> str:
    """纯文本结果，便于 CLI 或日志展示。"""
    if not report.get("ok"):
        detail = "；".join(report.get("errors") or ["没有结果"])
        return f"搜索失败：{detail}"
    lines = [f"搜索：{report['query']}（{report['elapsed_ms']} ms）"]
    if report.get("queries") and len(report["queries"]) > 1:
        lines.append(f"扩展查询：{' | '.join(report['queries'])}")
    for index, item in enumerate(report["results"], 1):
        sources = "/".join(item.get("sources", []))
        lines.append(
            f"{index}. {item['title']}  [{sources}]\n"
            f"   {item['url']}\n"
            f"   {item['snippet'][:300]}"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    text = " ".join(sys.argv[1:]) or "Python 3.13 发布时间"
    result = search(text)
    print(describe_backends(result))
    print(format_results(result))
