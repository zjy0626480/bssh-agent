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
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

import requests
from lxml import html as LH

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 dsh-tui-agent/0.3"
)

BING_CN_URL = "https://cn.bing.com/search"
BING_GLOBAL_URL = "https://www.bing.com/search"
DDG_URL = "https://html.duckduckgo.com/html/"

DEFAULT_BACKENDS = "bocha,tavily,bing,bing-global"

# 字典/字词类站点：只用来识别「引擎把长查询拆成单字」这种退化，不参与排序权重。
DICT_HOSTS = ("zdic.net", "hanyuguoxue.com", "guoxuedashi.net", "zdic.com", "cidianwang.com")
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
    "rfc-editor.org", "hkexnews.hk", "sec.gov", "nber.org", "nature.com", "sciencedirect.com",
    "zh.wikipedia.org", "baike.baidu.com",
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


def expand_queries(query: str) -> list[str]:
    """把长问句拆出一个更利于搜索引擎命中的核心查询。

    「Python 3.13 是什么时候发布的？」→ ["Python 3.13 是什么时候发布的？", "Python 3.13 发布时间"]
    只有一个变体时不会重复请求。
    """
    original = _clean(query).strip("？?。.！!，, ")
    if not original:
        return []

    # 财务科目类：某科目（上市开支、发行费用、归母净利润…）的具体金额只写在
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
            return [original, _clean(f"{core} 公告 年报 中期业绩 filetype:pdf")]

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
    return any(word in lowered for word in FRESH_WORDS)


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
    """题干的主体词：优先英文/数字词，其次第一段连续中文。

    「赵泠 知乎 回答数」的主体是「赵泠」，「喝大水 练薄肌 睡大觉」是「喝大水」，
    「MiniMax 上市开支」是「MiniMax」。主体词在结果里一次都不出现，就是跑题。
    """
    english = re.search(r"[A-Za-z0-9][A-Za-z0-9._+-]{1,}", query or "")
    if english:
        return english.group(0).lower()
    for run in re.findall(r"[\u4e00-\u9fff]+", query or ""):
        if len(run) >= 2:
            return run
    return ""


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

    # 主体词（人名/机构/梗名）在所有结果里一次都没出现 —— 这批结果换个题也能用，
    # 就是跑题。比"词项命中率"可靠，因为两字词项很容易被字典页蹭到。
    primary = _primary_term(query)
    if primary and len(primary) >= 2:
        joined = " ".join(
            f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('url') or ''}"
            for item in results
        ).lower()
        if primary not in joined:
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
    response = _get(DDG_URL, {"q": query, "kl": "cn-zh"}, timeout)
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


BACKENDS = {
    "bing": _search_bing,
    "bing-global": _search_bing_global,
    "duckduckgo": _search_duckduckgo,
    "tavily": _search_tavily,
    "bocha": _search_bocha,
}

# 查询扩展变体交给所有后端跑：Tavily 对自然语言问句和关键词串的召回不同，
# 两个变体并行发出只多几百毫秒，覆盖度提升明显。
MULTI_QUERY_BACKENDS = {"bing", "bing-global", "duckduckgo", "tavily", "bocha"}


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


def _discover_authority(results: list[dict], min_hits: int = FOLLOWUP_MIN_HITS) -> str:
    """从首轮结果里发现「反复出现的权威站点」，用于二段定向检索。

    这是通用能力：不预设题目属于哪个领域，让结果自己说话。
    """
    counts: dict[str, int] = {}
    order: dict[str, int] = {}
    for position, item in enumerate(results):
        host = (item.get("host") or "").lower()
        if not host or not is_authority_host(host):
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
    query: str, results: list[dict], chosen: list[str], limit: int, timeout: float
) -> tuple[list[dict], str]:
    """首轮结果里某权威站点反复出现时，补一条 site: 查询把它的一手页面顶上来。

    只补一条、只用一个后端、超时很短，避免为了一点召回把整题时间预算吃掉。
    返回 (补充结果, 目标域名)，没有可补的返回 ([], "")。
    """
    if "site:" in (query or "").lower():
        return [], ""
    host = _discover_authority(results)
    if not host:
        return [], ""
    target = _followup_query(query, host)
    if not target:
        return [], ""
    backend = next((name for name in ("bing", "bing-global", "tavily") if name in BACKENDS), chosen[0])
    if backend not in BACKENDS:
        return [], ""
    try:
        items = BACKENDS[backend](target, min(limit, FOLLOWUP_MAX_ITEMS + 2), FOLLOWUP_TIMEOUT, False)
    except Exception:
        return [], ""
    fresh: list[dict] = []
    for item in items or []:
        url = item.get("url") or ""
        if not url:
            continue
        if not is_authority_host((urlparse(url).netloc or "").lower()):
            continue
        fresh.append(item)
    return fresh[:FOLLOWUP_MAX_ITEMS], host


def search(
    query: str,
    limit: int = 5,
    backends=None,
    timeout: float = 12.0,
    use_cache: bool = True,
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
    queries = expand_queries(query)
    fresh = is_fresh_query(query)

    cache_key = (query, limit, tuple(chosen), fresh)
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            payload = dict(cached)
            payload["cached"] = True
            payload["elapsed_ms"] = 0
            return payload

    raw: dict[str, dict[str, list[dict]]] = {}
    reports: dict[str, dict] = {}
    errors: list[str] = []
    started_all = time.perf_counter()

    # 每个 (后端, 查询变体) 一个任务：变体用于扩大召回，不改变单后端的排序语义
    jobs = []
    for name in chosen:
        variants = queries if name in MULTI_QUERY_BACKENDS else queries[:1]
        jobs.extend((name, q) for q in variants)

    # 注意：不能用 with 管理线程池——as_completed 超时只是"不再等结果"，
    # with 退出时的 shutdown(wait=True) 仍会阻塞到慢后端跑完（实测能拖到 30s）。
    pool = ThreadPoolExecutor(max_workers=max(1, len(jobs)))
    started = {job: time.perf_counter() for job in jobs}
    try:
        futures = {
            pool.submit(BACKENDS[name], q, limit, timeout, fresh): (name, q)
            for name, q in jobs
        }
        try:
            for future in as_completed(futures, timeout=timeout + 2):
                name, q = futures[future]
                elapsed = int((time.perf_counter() - started[(name, q)]) * 1000)
                try:
                    items = future.result(timeout=0)
                except Exception as exc:  # 单个后端失败不影响整体
                    if q == queries[0]:
                        message = f"{type(exc).__name__}: {exc}"
                        errors.append(f"{name}: {message}")
                        reports[name] = {
                            "ok": False,
                            "count": 0,
                            "ms": elapsed,
                            "error": message[:200],
                        }
                    continue
                raw.setdefault(name, {})[q] = items
                if q == queries[0]:
                    reports[name] = {
                        "ok": bool(items),
                        "count": len(items),
                        "ms": elapsed,
                        "error": "",
                    }
        except Exception:
            # 整体等待超时：没跑完的后端按超时记录
            for name, _q in jobs:
                if name in reports:
                    continue
                elapsed = int((time.perf_counter() - started[(name, _q)]) * 1000)
                reports[name] = {
                    "ok": False,
                    "count": 0,
                    "ms": elapsed,
                    "error": "整体等待超时",
                }
                errors.append(f"{name}: 整体等待超时")
    finally:
        # 慢后端留在后台自己收尾，不再阻塞主流程
        pool.shutdown(wait=False, cancel_futures=True)

    # 按查询变体顺序合并（主查询结果在前），同 URL 只保留第一次出现
    ranked: dict[str, list[dict]] = {}
    for name in chosen:
        bucket: list[dict] = []
        seen_urls: set[str] = set()
        for q in queries:
            for row in raw.get(name, {}).get(q, []):
                key = _normalise_url(row.get("url", ""))
                if not key or key in seen_urls:
                    continue
                seen_urls.add(key)
                bucket.append(row)
        if bucket:
            ranked[name] = bucket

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
            query, results, chosen, limit, min(timeout, FOLLOWUP_TIMEOUT + 2)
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
    if offtopic and primary and len(primary) >= 2:
        kept = [
            item
            for item in results
            if primary
            in f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('url') or ''}".lower()
        ]
        results = kept

    payload = {
        "ok": bool(results),
        "query": query,
        "queries": queries,
        "fresh": fresh,
        "primary": primary,
        "results": results,
        "offtopic": offtopic,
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
}

FAMILY_WEIGHTS = {
    "bing": 1.0,
    "duckduckgo": 1.0,
    "tavily": 1.15,  # Tavily 已经做过正文抽取，通常质量更稳
    "bocha": 1.15,   # 博查同样返回正文摘要，中文召回稳
}

FAMILY_WEIGHTS_FALLBACK = 1.0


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
    entries: dict[str, dict] = {}
    for name in chosen:
        family = BACKEND_FAMILY.get(name, name)
        for rank, item in enumerate(ranked.get(name, []), 1):
            if len(_clean(item.get("snippet", ""))) < MIN_SNIPPET_CHARS and len(
                _clean(item.get("title", ""))
            ) < MIN_SNIPPET_CHARS:
                continue
            url = (item.get("url") or "").strip()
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
                FAMILY_WEIGHTS.get(family, FAMILY_WEIGHTS_FALLBACK) / (RRF_K + rank)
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
    # 权重高的后端先出结果（Tavily 已做正文抽取），再按轮次交错保证多样性
    ordered_backends = sorted(
        chosen,
        key=lambda name: -FAMILY_WEIGHTS.get(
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
