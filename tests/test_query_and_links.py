"""tests/test_query_and_links.py —— 检索/抓取通用能力的离线守门测试。

这些函数决定「随机题目」能不能被正确检索，但它们本身是纯规则的，
所以可以完全离线验证（不联网、不调模型、不花钱）：

1. 问句 → 关键词：脚手架（截至/请问/多少）必须被摘掉，实体必须留着
2. 实体候选：不能把「提出」「多少」这类话语词当成检索主体
3. 时点锚点：「截至 2026 年 12 月」要能抽出来，供快照类题目用
4. 页面内的原始文件链接：只按结构识别（扩展名/锚文本），导航链接必须滤掉
5. 放弃式答案识别与输出格式收敛

用法： python tests/test_query_and_links.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import agent as agent_mod  # noqa: E402
from plugins import fetch_impl, search_impl  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


# ---------------------------------------------------------------- 1. 问句 → 关键词
LONG_Q = "截止到 2026年12月9日，某平台的某位答主共计回答多少个问题？"
kw = search_impl.keyword_query(LONG_Q)
check("关键词去掉「截至…日」脚手架", "截至" not in kw and "截止" not in kw, kw)
check("关键词保留实体名", "答主" in kw, kw)
check("关键词不在提问词后残留", "多少" not in kw and "问题" not in kw, kw)

FIN_Q = "某公司 2026 年中期业绩当中，上市开支是多少美元？"
fin_kw = search_impl.keyword_query(FIN_Q)
check("财务问句保留公司名与科目", "某公司" in fin_kw and "上市开支" in fin_kw, fin_kw)
check("财务问句去掉「是多少」", "是多少" not in fin_kw, fin_kw)

MULTI_Q = "某电影是哪一年上映的？它的全球票房是多少美元？"
multi_kw = search_impl.keyword_query(MULTI_Q)
check("多句题干只取第一句", "全球票房" not in multi_kw, multi_kw)

check("关键词不超过长度上限", len(search_impl.keyword_query(LONG_Q, 12)) <= 12, kw)
check("空白问句返回空串", search_impl.keyword_query("   ") == "", "")

# ---------------------------------------------------------------- 2. 实体候选
check("主体词不取「截至」", search_impl._primary_term(LONG_Q) not in ("截至", "截止", "截止到"), "")
check(
    "主体词不取「提出」",
    search_impl._primary_term("提出“甲说乙说”这一说法的人叫什么名字？") not in ("提出", "这一"),
    "",
)
check(
    "英文主体词原样保留",
    search_impl._primary_term("某公司 2026 年营收是多少") == "某公司",
    search_impl._primary_term("某公司 2026 年营收是多少"),
)
check(
    "候选里不含纯属性词",
    "回答" not in search_impl._candidates("某人 回答数"),
    str(search_impl._candidates("某人 回答数")),
)

# 角色/平台/字段描述词不是实体：空手重搜不能退化成「知乎大」「获赞最高」
_named_q = "知乎大V 王武帝 获赞最高 回答"
_named_cands = search_impl._candidates(search_impl.keyword_query(_named_q))
check("候选剔除平台与字段描述词", _named_cands == ["王武帝"], str(_named_cands))
check("主体词取真实实体", search_impl._primary_term(_named_q) == "王武帝", _named_cands and _named_cands[0])
check(
    "引号里的页面标签不当作专名",
    search_impl.quoted_names("YouTube 频道 @NGCTaiwan 的「视频」页") == [],
    str(search_impl.quoted_names("YouTube 频道 @NGCTaiwan 的「视频」页")),
)
_channel_q = "YouTube 频道 @NGCTaiwan 的「视频」页中，播放量最高的视频涉及什么领域？"
check(
    "频道题主体取账号而非页面词",
    search_impl._primary_term(_channel_q) == "ngctaiwan",
    search_impl._primary_term(_channel_q),
)
_douyin_q = "马王堆堆花🌸 抖音 年龄 所在地"
check(
    "平台与字段词不当主体",
    search_impl._primary_term(_douyin_q) == "马王堆堆花",
    search_impl._primary_term(_douyin_q),
)

# DuckDuckGo 持续超时：本轮熔断后直接跳过，不再每次白等十几秒
import time as _time
import requests as _requests

_orig_get = search_impl._get
_orig_ddg_gate = dict(search_impl._DDG_GATE)
try:
    search_impl._DDG_GATE.update({"dead_until": 0.0, "reason": ""})

    def _ddg_timeout(*_a, **_k):
        raise _requests.Timeout("timed out")

    search_impl._get = _ddg_timeout
    try:
        search_impl._search_duckduckgo("测试", 5, 1.0)
    except Exception:
        pass
    check(
        "DuckDuckGo 超时后熔断",
        bool(search_impl._ddg_dead_reason()),
        str(search_impl._DDG_GATE),
    )
    _calls = {"n": 0}

    def _ddg_should_skip(*_a, **_k):
        _calls["n"] += 1
        return []

    search_impl._get = _ddg_should_skip
    _skipped = False
    try:
        search_impl._search_duckduckgo("再试", 5, 1.0)
    except RuntimeError as _exc:
        _skipped = "暂不可用" in str(_exc)
    check(
        "熔断期间不再请求 DuckDuckGo",
        _skipped and _calls["n"] == 0,
        f"calls={_calls['n']}",
    )
finally:
    search_impl._get = _orig_get
    search_impl._DDG_GATE.clear()
    search_impl._DDG_GATE.update(_orig_ddg_gate)

# ---------------------------------------------------------------- 2b. 三后端语种分工
check(
    "中文问句判为 CJK 主体",
    search_impl.is_cjk_query("密子君 抖音 个人主页") and search_impl.is_cjk_query("王武帝 知乎"),
    "",
)
check(
    "英文问句不误判为 CJK 主体",
    not search_impl.is_cjk_query("Dove's Guide Arundel Castle bells")
    and not search_impl.is_cjk_query("fast.ai weight decay accuracy plot"),
    "",
)
check(
    "中英混排按字符占比判断语种",
    search_impl.is_cjk_query("密子君 Douyin 主页")
    and not search_impl.is_cjk_query("National Geographic TW YouTube 頻道 最熱門影片"),
    "",
)
_jobs_zh = search_impl._plan_jobs(
    ["bocha", "firecrawl", "tavily", "bing"],
    ["密子君 主页 抖音", "密子君", "密子君 抖音"],
)
_zh_counts = {name: sum(1 for n, _q in _jobs_zh if n == name) for name in ("bocha", "firecrawl", "tavily", "bing")}
check(
    "中文题多变体只给博查/Bing，Tavily 与 Firecrawl 只跑主查询",
    _zh_counts == {"bocha": 3, "firecrawl": 1, "tavily": 1, "bing": 3},
    str(_zh_counts),
)
_jobs_en = search_impl._plan_jobs(
    ["bocha", "firecrawl", "tavily", "bing"],
    ["fast.ai weight decay plot", "fast.ai regularization", "weight decay accuracy"],
)
_en_counts = {name: sum(1 for n, _q in _jobs_en if n == name) for name in ("bocha", "firecrawl", "tavily", "bing")}
check(
    "英文题多变体只给 Tavily/Bing，博查与 Firecrawl 只跑主查询",
    _en_counts == {"bocha": 1, "firecrawl": 1, "tavily": 3, "bing": 3},
    str(_en_counts),
)
_w_zh = search_impl._family_weights("王武帝 知乎 回答")
_w_en = search_impl._family_weights("fast.ai weight decay accuracy plot")
check("中文题权重博查 > Firecrawl > Tavily", _w_zh["bocha"] > _w_zh["firecrawl"] > _w_zh["tavily"], str(_w_zh))
check("英文题权重 Tavily > Firecrawl > 博查", _w_en["tavily"] > _w_en["firecrawl"] > _w_en["bocha"], str(_w_en))
_ranked_en = {
    "bocha": [
        {"title": "fast.ai 相关中文文章", "url": "https://cn.example/a", "snippet": "fast.ai 教程与热点文章，内容较长足够展示"}
    ],
    "tavily": [
        {
            "title": "fast.ai blog",
            "url": "https://en.example/b",
            "snippet": "fast.ai blog L2 regularization weight decay accuracy plot details",
        }
    ],
}
_picked_en = search_impl.fuse(_ranked_en, ["bocha", "tavily"], 2, "fast.ai weight decay plot")
check("英文题融合时 Tavily 结果排在博查前面", bool(_picked_en) and _picked_en[0]["sources"] == ["tavily"], str(_picked_en[:1]))
_ranked_zh = {
    "tavily": [
        {
            "title": "某人的知乎回答",
            "url": "https://t.example/b",
            "snippet": "王武帝 知乎 高赞回答正文内容较长足够展示",
        }
    ],
    "bocha": [
        {
            "title": "王武帝 知乎 回答列表",
            "url": "https://b.example/a",
            "snippet": "王武帝 知乎 获赞最高的回答内容摘要较长足够展示",
        }
    ],
}
_picked_zh = search_impl.fuse(_ranked_zh, ["tavily", "bocha"], 2, "王武帝 知乎 获赞最高的回答")
check("中文题融合时博查结果排在 Tavily 前面", bool(_picked_zh) and _picked_zh[0]["sources"] == ["bocha"], str(_picked_zh[:1]))

# ---------------------------------------------------------------- 3. 时点锚点
check("能抽出年月", search_impl.asof_anchor("截至 2026年12月9日 的数据") == (2026, 12), "")
check("只有年份也能抽", search_impl.asof_anchor("截至2025年，某项排名") == (2025, 0), "")
check("无时点返回 None", search_impl.asof_anchor("某公司 2026 年营收") is None, "")
# 快照类题目要保留到「日」：只要年月会把整月的实时值混进来
check("完整日期戳精确到日", search_impl.asof_stamp("截至 2026年12月9日 的数据") == "2026年12月9日", "")
check("只给年月时戳到月", search_impl.asof_stamp("截至 2026年12月 的数据") == "2026年12月", "")
check("只给年份时戳到年", search_impl.asof_stamp("截至2025年 的数据") == "2025年", "")
check("无时点戳为空", search_impl.asof_stamp("某公司营收") == "", "")

expanded = search_impl.expand_queries(LONG_Q)
check("扩展查询不超过 3 条", len(expanded) <= 3, str(expanded))
check("扩展查询包含时点变体", any("2026年12月9日" in item for item in expanded), str(expanded))
check("扩展查询不重复", len(set(expanded)) == len(expanded), str(expanded))

# ---------------------------------------------------------------- 4. 页面内原始文件链接
HTML = """
<html><body>
<nav><a href="/about">关于我们</a><a href="/login">登录</a></nav>
<article>
  <p>公司今日发布中期业绩，详情见公告。</p>
  <a href="/announcements/2026/interim-results.pdf">2026 中期业绩公告 (PDF)</a>
  <a href="https://other.example.com/report.pdf">年度报告全文</a>
  <a href="/news/123">相关新闻</a>
</article>
</body></html>
"""

links = fetch_impl._doc_links(HTML, "https://site.example.com/news/1", focus="上市开支")
urls = [item["url"] for item in links]
check("识别出相对路径的 PDF", any(u.endswith("interim-results.pdf") for u in urls), str(urls))
check("识别出跨域文档链接", any("other.example.com/report.pdf" in u for u in urls), str(urls))
check("相对路径被补成绝对地址", all(u.startswith("http") for u in urls), str(urls))
check("导航链接被滤掉", all("/about" not in u and "/login" not in u for u in urls), str(urls))
check("普通新闻链接被滤掉", all("/news/123" not in u for u in urls), str(urls))
check("PDF 排在前面", urls and urls[0].endswith(".pdf"), str(urls))

empty_links = fetch_impl._doc_links("<html><body>纯文本</body></html>", "https://a.example.com/")
check("无链接页面返回空", empty_links == [], str(empty_links))

# ---------------------------------------------------------------- 7. 多方向并行 + 换条路钩子
dirs = search_impl.plan_directions(LONG_Q)
labels = [label for label, _q in dirs]
# 快照型题（截止日+累计数）会额外展开前后各一天的日期方向，上限放宽到 7
check("多方向拆分 3-7 路", 3 <= len(dirs) <= 7, str(dirs))
check("方向含主体子任务", "主体" in labels, str(labels))
check("方向含时点子任务", "时点" in labels, str(labels))
fin_dirs = search_impl.plan_directions(FIN_Q)
fin_labels = [label for label, _q in fin_dirs]
check("文件型问句产出原始文件方向", "原始文件" in fin_labels, str(fin_labels))
check("方向内查询不重复", len({q for _l, q in dirs}) == len(dirs), str(dirs))
dirs_full = search_impl.plan_directions("北京中轴线 名录编号", original="请根据索引图找到世界遗产中心页面，查出该项目的名录编号")
full_labels = [label for label, _q in dirs_full]
check("带题干整句时产出原题方向", "原题" in full_labels, str(full_labels))
check("带题干后方向总数不超过 5", len(dirs_full) <= 5, str(dirs_full))

from plugins import web_search as web_search_mod  # noqa: E402

check("首次命中不插入钩子", web_search_mod._route_hint("某实体", True, 0, False) == "", "")
first_miss = web_search_mod._route_hint("某实体", False, 1, False)
check("单次未命中给换条路提示", "换条路提示" in first_miss, first_miss[:40])
deep_miss = web_search_mod._route_hint("某实体", False, 2, False)
check("连续未命中升级为换条路钩子", "换条路钩子" in deep_miss and "连续 2 次" in deep_miss, deep_miss[:40])
repeat_hint = web_search_mod._route_hint("某实体", True, 0, True)
check("重复查询被点名提醒", "又搜了一遍" in repeat_hint, repeat_hint[:40])

# 钩子状态挂在 trace.counters 上：空手一次 streak=1，命中后归零
class _Ctx:
    class trace:
        counters = {}


ctx = _Ctx()
s1, r1 = web_search_mod._hook_state(ctx, "甲", False)
s2, r2 = web_search_mod._hook_state(ctx, "甲", False)
s3, r3 = web_search_mod._hook_state(ctx, "乙", True)
check("空手计数递增且识别重复查询", s1 == 1 and s2 == 2 and r1 is False and r2 is True, str((s1, s2, r1, r2)))
check("命中后连续空手计数归零", s3 == 0 and r3 is False, str((s3, r3)))

# ---------------------------------------------------------------- 8. 答案侧规则
check("该有数字却没数字判为弱答案", agent_mod._weak_answer("材料中没有相关内容", "数量是多少"), "")
check("「未给出」也判为弱答案", agent_mod._weak_answer("材料未给出具体金额", "金额是多少"), "")
check("有数字的答案不算弱", not agent_mod._weak_answer("共 21,477 个", "回答数是多少"), "")
check("非数值题不因缺数字判弱", not agent_mod._weak_answer("某大学大一学生", "提出者是谁"), "")
check("数值意图识别", agent_mod._wants_number("共有多少项") and not agent_mod._wants_number("他是谁"), "")
# 问学历却只答笼统身份 → 弱答案，触发针对本人的定向补检
check("笼统学历判为弱答案", agent_mod._weak_answer("孙浩然，刚满18岁的大学生", "最早提出者的学历"), "")
check("「在读」判为弱答案", agent_mod._weak_answer("孙浩然，在读", "提出者学历是什么"), "")
check("具体学历不算弱", not agent_mod._weak_answer("孙浩然，某大学大一学生", "最早提出者的学历"), "")
check("带校名学历不算弱", not agent_mod._weak_answer("孙浩然，就读于北京大学", "提出者的学历"), "")
check("问提出者本人不触发学历弱判", not agent_mod._weak_answer("孙浩然", "最早提出者是谁"), "")
check(
    "材料里没有的数字被判为未落地",
    agent_mod._ungrounded_numbers("名录编号1712", "该项目名录编号为 1714") == ["1712"],
    str(agent_mod._ungrounded_numbers("名录编号1712", "该项目名录编号为 1714")),
)
check(
    "材料里出现过的数字通过校验",
    agent_mod._ungrounded_numbers("名录编号 1,714", "编号：1714，列入年份2024") == [],
    "",
)
check(
    "两千以内的短数字不做硬校验",
    agent_mod._ungrounded_numbers("共 3 项", "材料没写数量") == [],
    "",
)

import index  # noqa: E402

check(
    "只返回日期时收敛为日期",
    index._format_compliance("只返回日期：哪一年生效？", "于 2025年1月1日 起施行") == "2025年1月1日",
    index._format_compliance("只返回日期：哪一年生效？", "于 2025年1月1日 起施行"),
)
check(
    "只填数字时收敛为数字",
    index._format_compliance("只填数字", "约 21,477 个") == "21,477",
    index._format_compliance("只填数字", "约 21,477 个"),
)
check("未限定格式时不动答案", index._format_compliance("他是谁", "某大学生") == "", "")

# ---------------------------------------------------------------- 6. 材料排序
material = agent_mod.compose_material(
    [
        "[web_search {}]\n早期搜索",
        "[web_fetch {}]\n早期正文",
        "[补充检索：数值]\n补充搜索",
        "[补充文件：数值]\n原始文件正文",
    ]
)
check("最近抓到的原始文件排在最前", material.startswith("[补充文件"), material[:40])
check("早期正文仍在材料里", "早期正文" in material, "")

# ---------------------------------------------------------------- 9. 英文/繁体 PDF 定位与财务查询变体
focus_keys = fetch_impl.expand_focus_terms("上市开支")
check("中文科目展开出英文短语", "listing expenses" in focus_keys and "expenses" in focus_keys, str(focus_keys))

EN_PDF = (
    "Annual Report 2025\n"
    + "x" * 2600
    + "\nConsolidated statement\nListing expenses 5,733 2,943\nRevenue 30.4 million\n"
    + "y" * 2600
)
window = fetch_impl._focus_window(EN_PDF, "上市开支", 1200)
check("英文 PDF 用中文关键词也能定位命中段", "Listing expenses" in window and "5,733" in window, window[:160])
lower_window = fetch_impl._focus_window(EN_PDF, "listing expenses", 1200)
check("PDF 定位忽略大小写", "Listing expenses" in lower_window and "5,733" in lower_window, lower_window[:160])
check("无关时保留开头节选", fetch_impl._focus_window(EN_PDF, "完全无关词", 100) == EN_PDF[:100], "")

fin_variants = search_impl.expand_queries(FIN_Q)
check("财务问句生成英文变体", any("interim results" in item and "expenses" in item for item in fin_variants), str(fin_variants))
check("财务问句保留原始文件方向", any("filetype:pdf" in item for item in fin_variants), str(fin_variants))
trad = search_impl._traditional_fin_query("某公司 2026 年中期业绩 上市开支 营收")
check("繁体科目词改写", "業績" in trad and "開支" in trad and "營收" in trad, trad)
check("英文财务查询含术语", "interim results" in search_impl._english_fin_query(FIN_Q), search_impl._english_fin_query(FIN_Q))
notes_attr = agent_mod._synth_notes("XX 这个观点最早提出者的学历")
check("最早提出类问句追加溯源口径", "【溯源要求】" in notes_attr, notes_attr[:60])
notes_fin = agent_mod._synth_notes("某公司 2026 年中期业绩 营业收入是多少")
check("财报类问句追加报表口径", "【财报口径】" in notes_fin, notes_fin[:60])
check("普通问句不追加定向口径", agent_mod._synth_notes("某电影是哪年上映的") == "", "")
fin_keys = agent_mod._fin_keywords("某公司 2026 年中期业绩当中，上市开支是多少美元？")
check("预取关键词保留复合科目名", "上市开支" in fin_keys and "中期业绩" in fin_keys, fin_keys)
check(
    "预取公司名取英文主体",
    agent_mod._company_guess("minimax 2026 年中期业绩当中，上市开支是多少美元？") == "minimax",
    agent_mod._company_guess("minimax 2026 年中期业绩当中，上市开支是多少美元？"),
)

# ---------------------------------------------------------------- 8. 网页图片链路（题干给网址、图在页面里）
IMG_PAGE = """<html><head>
<meta property="og:image" content="/img/main-chart.png"></head><body>
<nav><img src="/logo.png" width="100" height="30"></nav>
<article><p>正文配图：<img src="/img/data-table.png" width="800" height="600" alt="数据表">
<img data-src="/img/signature.jpg" alt="签章"></p></article>
<footer><img src="/qrcode.png" width="90" height="90"></footer>
</body></html>"""
page_imgs = fetch_impl._page_images(IMG_PAGE, "https://demo.example.com/page", focus="数据")
img_urls = [item["url"] for item in page_imgs]
check("提取 og:image 主图", any(u.endswith("main-chart.png") for u in img_urls), str(img_urls))
check("提取正文内容图", any(u.endswith("data-table.png") for u in img_urls), str(img_urls))
check("提取延迟加载图", any(u.endswith("signature.jpg") for u in img_urls), str(img_urls))
check("滤掉导航 logo", all("logo" not in u for u in img_urls), str(img_urls))
check("滤掉页脚二维码", all("qrcode" not in u for u in img_urls), str(img_urls))
check("图片路径补成绝对地址", all(u.startswith("http") for u in img_urls), str(img_urls))

from plugins import web_fetch as web_fetch_mod  # noqa: E402

# web_fetch 把页内图片地址回填给模型，模型才能用 attach_image 看图
class _Ctx:
    query = ""
    images = []
    settings = {}

fake_page = {
    "ok": True,
    "title": "示例页",
    "url": "https://demo.example.com/page",
    "chars": 500,
    "quality": "high",
    "text": "正文内容",
    "doc_links": [],
    "page_images": [{"url": "https://demo.example.com/img/data-table.png", "alt": "数据表"}],
}
_orig_fetch = fetch_impl.fetch
try:
    fetch_impl.fetch = lambda *a, **k: fake_page
    wf_result = web_fetch_mod._handle({"url": fake_page["url"]}, _Ctx())
finally:
    fetch_impl.fetch = _orig_fetch
check("web_fetch 回填页内图片地址", "attach_image" in wf_result.content and "data-table.png" in wf_result.content, wf_result.content[-160:])

# ---------------------------------------------------------------- 10. 截止日快照加固
SNAP_Q = "截至 2026年12月9日，某平台大V一共回答了多少个问题？"
check(
    "识别快照型问题（截止日+累计数）",
    search_impl.wants_snapshot(SNAP_Q),
    SNAP_Q,
)
check(
    "普通事实题不算快照型",
    not search_impl.wants_snapshot("北京中轴线是哪年列入世界遗产名录的"),
    "",
)
check(
    "有截止日但非累计字段不算快照型",
    not search_impl.wants_snapshot("截至2026年12月，某标准的编号是多少"),
    "",
)
check(
    "无截止日不算快照型",
    not search_impl.wants_snapshot("某平台大V一共回答了多少个问题"),
    "",
)
check(
    "识别 agent 侧快照型",
    agent_mod._wants_snapshot(SNAP_Q),
    "",
)
variants = search_impl.asof_date_variants(SNAP_Q)
check(
    "日期变体含精确日及前后各一天",
    variants == ["2026年12月8日", "2026年12月9日", "2026年12月10日"],
    str(variants),
)
check(
    "跨月边界日期变体正确",
    search_impl.asof_date_variants("截至2026年1月1日累计用户数")
    == ["2025年12月31日", "2026年1月1日", "2026年1月2日"],
    str(search_impl.asof_date_variants("截至2026年1月1日累计用户数")),
)
check(
    "只给年月时无逐日变体",
    search_impl.asof_date_variants("截至2026年12月累计用户数") == [],
    str(search_impl.asof_date_variants("截至2026年12月累计用户数")),
)
snap_dirs = search_impl.plan_directions(SNAP_Q, SNAP_Q)
check(
    "快照题方向含时点邻近变体",
    any(label == "时点邻近" for label, _q in snap_dirs),
    str(snap_dirs),
)
check(
    "快照题方向上限放宽到 7",
    len(snap_dirs) <= 7,
    str(len(snap_dirs)),
)
plain_dirs = search_impl.plan_directions("北京中轴线是哪年列入名录的", "北京中轴线是哪年列入名录的")
check(
    "普通题方向不含时点邻近",
    all(label != "时点邻近" for label, _q in plain_dirs),
    str(plain_dirs),
)
check(
    "普通题方向仍限 5 路（不多烧额度）",
    len(plain_dirs) <= 5,
    str(len(plain_dirs)),
)
snap_notes = agent_mod._synth_notes(SNAP_Q)
check(
    "快照题汇总追加时点口径",
    "时点口径" in snap_notes and "实时值" in snap_notes,
    snap_notes[:80],
)
check(
    "普通题不追加时点口径",
    "时点口径" not in agent_mod._synth_notes("某电影是哪年上映的"),
    "",
)

# 存档工具解析（mock，不联网）
from plugins import web_archive as web_archive_mod  # noqa: E402
from datetime import date as _date  # noqa: E402

check("存档日期解析-横杠", web_archive_mod._parse_date("2026-12-09") == _date(2026, 12, 9), "")
check("存档日期解析-中文", web_archive_mod._parse_date("2026年12月8日") == _date(2026, 12, 8), "")
check("存档日期解析-紧凑", web_archive_mod._parse_date("20261210") == _date(2026, 12, 10), "")
check("存档日期解析-无日期", web_archive_mod._parse_date("没有日期") is None, "")


class _FakeResp:
    def __init__(self, rows):
        self._rows = rows

    def raise_for_status(self):
        pass

    def json(self):
        return self._rows


_rows = [
    ["timestamp", "original", "statuscode"],
    ["20261209010101", "https://x.example.com/p", "200"],
    ["20261207030303", "https://x.example.com/p", "200"],
    ["20261211020202", "https://x.example.com/p", "200"],
]
_orig_get = web_archive_mod.requests.get
try:
    web_archive_mod.requests.get = lambda *a, **k: _FakeResp(_rows)
    snaps = web_archive_mod._cdx_snapshots("https://x.example.com/p", _date(2026, 12, 9), 5)
finally:
    web_archive_mod.requests.get = _orig_get
check(
    "存档快照按与目标日距离排序",
    bool(snaps) and snaps[0][0].startswith("20261209") and len(snaps) == 3,
    str(snaps),
)

# ---------------------------------------------------------------- 11. v2 Trace 驱动的通用加固
LIST_Q = "进入某学院官方网站，统计该学院在 2024 年 8 月 1 日至 2024 年 9 月 30 日期间共发布了多少条本科生通知？"
IMG_Q = "博客里的折线图对比两条曲线，前 10 个 epoch 中哪几个整数 epoch 曲线 A 高于曲线 B？"

check("识别列表统计题", search_impl._wants_list_task(LIST_Q), LIST_Q)
check("识别图内数据题", search_impl._wants_image_task(IMG_Q), IMG_Q)
list_dirs = search_impl.plan_directions(LIST_Q, LIST_Q)
img_dirs = search_impl.plan_directions(IMG_Q, IMG_Q)
check("列表题方向含列表页", any(label == "列表" for label, _q in list_dirs), str(list_dirs))
check("图题方向含图片线索", any(label == "图注" for label, _q in img_dirs), str(img_dirs))
check("列表题方向不额外烧额度", len(list_dirs) <= 5, str(len(list_dirs)))
check("图题方向不额外烧额度", len(img_dirs) <= 5, str(len(img_dirs)))

check(
    "搜索引擎结果页被识别为非证据",
    search_impl._is_search_result_page("https://cn.bing.com/search?q=site%3Aexample.edu.cn+%E6%96%B9"),
    "",
)
check(
    "普通站内列表页不被误伤",
    not search_impl._is_search_result_page("https://www2.example.edu.cn/cs/22291/list.htm"),
    "",
)

check("列表题汇总追加列表口径", "列表口径" in agent_mod._synth_notes(LIST_Q), "")
check("图题汇总追加图内口径", "图内口径" in agent_mod._synth_notes(IMG_Q), "")

import json  # noqa: E402

cfg = json.loads((ROOT / ".bssh" / "config.json").read_text(encoding="utf-8"))
check("评测工具放开 attach_image", "attach_image" in (cfg.get("agent", {}).get("tools") or []), str(cfg.get("agent", {}).get("tools")))

img_ctx = _Ctx()
img_ctx.query = IMG_Q
try:
    fetch_impl.fetch = lambda *a, **k: fake_page
    wf_img = web_fetch_mod._handle({"url": fake_page["url"]}, img_ctx)
finally:
    fetch_impl.fetch = _orig_fetch
check("图题 web_fetch 明确要求先看图", "必须先用 attach_image" in wf_img.content, wf_img.content[-200:])

list_ctx = _Ctx()
list_ctx.query = LIST_Q
list_page = dict(fake_page)
list_page["text"] = "本科生通知\n2024-08-12 第一条通知\n2024-09-27 第二条通知\n下一页"
list_page["url"] = "https://www2.example.edu.cn/cs/22291/list.htm"
list_page["page_images"] = []
try:
    fetch_impl.fetch = lambda *a, **k: list_page
    wf_list = web_fetch_mod._handle({"url": list_page["url"]}, list_ctx)
finally:
    fetch_impl.fetch = _orig_fetch
check("列表页 web_fetch 追加逐条计数钩子", "这是列表/归档页钩子" in wf_list.content, wf_list.content[-200:])

# ---------------------------------------------------------------- 12. 本轮 v2 错题 Trace 驱动的通用加固
# 列表页条目被文本密度提取丢掉 / 反爬空壳走渲染降级 / 图床防盗链导致图读不到

from plugins import multimodal, web_fetch as web_fetch_mod2  # noqa: E402

LIST_HTML = """<html><head><title>本科生通知</title></head><body>
<div class="nav"><a href="/">首页</a><a href="/xygk/">学院概况</a><a href="/szdw/">师资队伍</a></div>
<ul class="news">
<li><span>2024-08-12</span><a href="/cs/2024/0812/c22291a1/page.htm">关于2024年秋季学期本科生注册的通知</a></li>
<li><a href="/cs/2024/0927/c22291a2/page.htm">关于2024年国庆假期调课的通知</a><span>2024-09-27</span></li>
<li><span>2025-01-03</span><a href="/cs/2025/0103/c22291a3/page.htm">2025年春季学期选课通知</a></li>
</ul>
<div class="pager"><a href="list9.htm">上一页</a><a href="list11.htm">下一页</a><a href="list136.htm">尾页</a></div>
</body></html>"""

_entries = fetch_impl._list_entries(LIST_HTML, "https://www2.example.edu.cn/cs/22291/list10.htm")
check("列表页条目被结构化提取", len(_entries) == 3, str(_entries))
check(
    "列表条目带日期/标题/链接且按日期倒序",
    bool(_entries)
    and _entries[0]["date"] == "2025-01-03"
    and "注册" in _entries[-1]["title"]
    and _entries[-1]["url"].startswith("https://www2.example.edu.cn/cs/2024/0812/"),
    str(_entries[:1]),
)
check("非条目导航链接不被当成列表条目", all("首页" not in item["title"] for item in _entries), str(_entries))
_meta = fetch_impl._pager_meta(
    "https://www2.example.edu.cn/cs/22291/list10.htm",
    [
        {"url": "https://www2.example.edu.cn/cs/22291/list9.htm", "text": "上一页", "kind": "分页"},
        {"url": "https://www2.example.edu.cn/cs/22291/list11.htm", "text": "下一页", "kind": "分页"},
        {"url": "https://www2.example.edu.cn/cs/22291/list136.htm", "text": "尾页", "kind": "分页"},
    ],
)
check("分页元信息识别当前页与总页数", _meta == {"current": 10, "total": 136}, str(_meta))


class _FakeHtmlResponse:
    def __init__(self, body: str, url: str, content_type: str = "text/html; charset=utf-8"):
        self.status_code = 200
        self.headers = {"Content-Type": content_type}
        self.url = url
        self.encoding = "utf-8"
        self._raw = body.encode("utf-8")

    def raise_for_status(self):
        return None

    def iter_content(self, size):
        yield self._raw

    def close(self):
        return None


_orig_get = fetch_impl.requests.get
_orig_post = fetch_impl.requests.post
_orig_fc = fetch_impl._firecrawl_scrape
_orig_tv = fetch_impl._tavily_extract
try:
    fetch_impl._firecrawl_scrape = lambda *a, **k: None
    fetch_impl._tavily_extract = lambda *a, **k: None
    fetch_impl._HOST_FAILS.clear()
    fetch_impl.requests.get = lambda *a, **k: _FakeHtmlResponse(
        LIST_HTML, "https://www2.example.edu.cn/cs/22291/list10.htm"
    )
    _page = fetch_impl.fetch("https://www2.example.edu.cn/cs/22291/list10.htm", max_chars=3000)
    check(
        "fetch 列表页时条目块补回正文开头",
        _page.get("ok") and _page["text"].startswith("【本页列表条目")
        and "2024-08-12 | " in _page["text"] and len(_page.get("list_entries") or []) == 3,
        _page.get("text", "")[:120],
    )
    check("fetch 返回列表条目与分页元信息", _page.get("list_meta") == {"current": 10, "total": 136}, str(_page.get("list_meta")))

    # 长导航栏 + 小 max_chars：条目块必须仍置顶，不能被导航挤出可见区（多页并行短预算场景）
    _long_nav = "".join(f'<a href="/nav{i}.htm">导航栏目名称{i}</a>' for i in range(180))
    _long_list_html = (
        '<html><head><title>本科生通知</title></head><body>'
        f'<div class="nav">{_long_nav}</div>'
        '<ul class="news">'
        '<li><span>2024-09-27</span><a href="/cs/2024/0927/c22291a1/page.htm">关于2024年国庆假期调课的通知</a></li>'
        '<li><span>2024-09-10</span><a href="/cs/2024/0910/c22291a2/page.htm">公共课重考安排</a></li>'
        '<li><span>2024-08-28</span><a href="/cs/2024/0828/c22291a3/page.htm">公共体育课重考通知</a></li>'
        '<li><span>2024-08-23</span><a href="/cs/2024/0823/c22291a4/page.htm">本科生教材发放通知</a></li>'
        '</ul></body></html>'
    )
    _keep_get = fetch_impl.requests.get
    fetch_impl.requests.get = lambda *a, **k: _FakeHtmlResponse(
        _long_list_html, "https://www2.example.edu.cn/cs/22291/list13.htm"
    )
    _long_page = fetch_impl.fetch("https://www2.example.edu.cn/cs/22291/list13.htm", max_chars=900)
    fetch_impl.requests.get = _keep_get
    _long_text = _long_page.get("text", "")
    check(
        "长导航列表页条目块置顶且截断后仍完整可见",
        _long_text.startswith("【本页列表条目")
        and all(d in _long_text for d in ("2024-09-27", "2024-09-10", "2024-08-28", "2024-08-23"))
        and _long_page.get("chars", 0) > 1000
        and len(_long_page.get("list_entries") or []) == 4,
        _long_text[:200],
    )

    # Firecrawl 渲染降级：HTTP 429 后自动走 scrape，返回 markdown 正文
    import requests as _rq  # noqa: E402

    class _FakeScrapeResp:
        status_code = 200
        content = b"{}"

        def json(self):
            return {
                "success": True,
                "data": {
                    "markdown": "# 抖音主页\n\n年龄：29 所在地：湖南长沙\n" + "正文" * 100,
                    "metadata": {"title": "某主页"},
                },
            }

    calls = {"get": 0, "post": 0, "body": None, "headers": None}

    def _raise_http(*a, **k):
        calls["get"] += 1
        resp = _rq.Response()
        resp.status_code = 429
        raise _rq.HTTPError("429 Client Error: Too Many Requests", response=resp)

    def _fake_post(url, json=None, headers=None, timeout=None):
        calls["post"] += 1
        calls["body"] = json
        calls["headers"] = headers
        assert url == fetch_impl.FIRECRAWL_SCRAPE_URL
        return _FakeScrapeResp()

    import os as _os  # noqa: E402
    _saved_key = _os.environ.get("FIRECRAWL_API_KEY")
    _os.environ["FIRECRAWL_API_KEY"] = "fc-test"
    fetch_impl._FC_SCRAPE_CACHE.clear()
    fetch_impl._FC_SCRAPE_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._HOST_FAILS.clear()
    fetch_impl._firecrawl_scrape = _orig_fc
    fetch_impl.requests.get = _raise_http
    fetch_impl.requests.post = _fake_post
    _scrape_page = fetch_impl.fetch("https://www.douyin.com/user/demo", max_chars=3000)
    _os.environ.pop("FIRECRAWL_API_KEY", None)
    if _saved_key is not None:
        _os.environ["FIRECRAWL_API_KEY"] = _saved_key
    check(
        "反爬 429 自动降级 Firecrawl 渲染抓取",
        _scrape_page.get("ok") and _scrape_page.get("via") == "firecrawl"
        and "年龄：29" in _scrape_page.get("text", ""),
        str(_scrape_page)[:200],
    )
    check(
        "Firecrawl scrape 请求只取 markdown 且只抓主内容",
        calls["post"] == 1 and calls["body"].get("formats") == ["markdown"]
        and calls["body"].get("onlyMainContent") is True
        and calls["headers"].get("Authorization") == "Bearer fc-test",
        str(calls["body"])[:200],
    )
finally:
    fetch_impl.requests.get = _orig_get
    fetch_impl.requests.post = _orig_post
    fetch_impl._firecrawl_scrape = _orig_fc
    fetch_impl._tavily_extract = _orig_tv
    fetch_impl._HOST_FAILS.clear()
    fetch_impl._FC_SCRAPE_CACHE.clear()
    fetch_impl._FC_SCRAPE_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._TV_EXTRACT_CACHE.clear()
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})

# ---- Tavily Extract 渲染兜底：Firecrawl 额度用尽/失败时的替代通道
class _FakeTavilyResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.content = b"{}"

    def json(self):
        return self._payload


_import_os = __import__("os")
_orig_fc_tv = fetch_impl._firecrawl_scrape
_orig_tv_tv = fetch_impl._tavily_extract
_orig_tv_key = fetch_impl._tavily_extract_key
_orig_post_tv = fetch_impl.requests.post
_orig_get_tv = fetch_impl.requests.get
_saved_tavily_env = _import_os.environ.get("TAVILY_API_KEY")
_saved_tv_depth = _import_os.environ.get("TAVILY_EXTRACT_DEPTH")
try:
    _import_os.environ["TAVILY_EXTRACT_DEPTH"] = "basic"
    fetch_impl._tavily_extract_key = lambda: "tvly-test"
    fetch_impl._TV_EXTRACT_CACHE.clear()
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})

    _tv_calls = {"post": 0, "url": "", "body": None, "headers": None}

    def _fake_tv_post(url, json=None, headers=None, timeout=None):
        _tv_calls["post"] += 1
        _tv_calls["url"] = url
        _tv_calls["body"] = json
        _tv_calls["headers"] = headers
        return _FakeTavilyResp(
            200,
            {
                "results": [
                    {
                        "url": "https://www.douyin.com/user/demo2",
                        "title": "某抖音主页",
                        "raw_content": "# 主页\n\n![](get_app.png)\n\n抖音号：mizijun0405\nIP属地：四川\n"
                        + "作品正文" * 80,
                    }
                ],
                "failed_results": [],
            },
        )

    fetch_impl.requests.post = _fake_tv_post
    _tv_page = fetch_impl._tavily_extract("https://www.douyin.com/user/demo2", timeout=6)
    check(
        "Tavily Extract 解析 raw_content 为正文并清掉图片噪声",
        _tv_page is not None and _tv_page.get("via") == "tavily-extract"
        and "抖音号：mizijun0405" in _tv_page["text"]
        and "![](get_app.png)" not in _tv_page["text"]
        and _tv_page.get("title") == "某抖音主页",
        str(_tv_page)[:220],
    )
    check(
        "Tavily Extract 默认 basic 档且带 Bearer 认证",
        _tv_calls["url"] == fetch_impl.TAVILY_EXTRACT_URL
        and _tv_calls["body"].get("urls") == ["https://www.douyin.com/user/demo2"]
        and _tv_calls["body"].get("extract_depth") == "basic"
        and _tv_calls["headers"].get("Authorization") == "Bearer tvly-test",
        str(_tv_calls["body"])[:160],
    )

    # _render_scrape：Firecrawl 成功就不碰 Tavily；Firecrawl 失败才换 Tavily
    fetch_impl._firecrawl_scrape = lambda *a, **k: {"ok": True, "text": "fc", "via": "firecrawl"}
    _before = _tv_calls["post"]
    _order_a = fetch_impl._render_scrape("https://a.example/page", timeout=5)
    _after_a = _tv_calls["post"]
    fetch_impl._firecrawl_scrape = lambda *a, **k: None
    _order_b = fetch_impl._render_scrape("https://www.douyin.com/user/demo2", timeout=5)
    check(
        "渲染通道优先 Firecrawl，失败才降级到 Tavily Extract",
        _order_a.get("via") == "firecrawl"
        and _after_a == _before
        and _order_b is not None
        and _order_b.get("via") == "tavily-extract",
        f"a={_order_a and _order_a.get('via')} b={_order_b and _order_b.get('via')} posts={_before}->{_after_a}->{_tv_calls['post']}",
    )

    # 432 额度/套餐上限：熔断后不再重复请求
    fetch_impl._TV_EXTRACT_CACHE.clear()
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl.requests.post = lambda *a, **k: _FakeTavilyResp(
        432, {"detail": {"error": "This request exceeds your plan's set usage limit."}}
    )
    _gate_calls = {"n": 0}

    def _count_post(*a, **k):
        _gate_calls["n"] += 1
        return _FakeTavilyResp(
            432, {"detail": {"error": "This request exceeds your plan's set usage limit."}}
        )

    fetch_impl.requests.post = _count_post
    _g1 = fetch_impl._tavily_extract("https://g.example/1", timeout=5)
    _g2 = fetch_impl._tavily_extract("https://g.example/2", timeout=5)
    check(
        "Tavily Extract 432 触发熔断且只请求一次",
        _g1 is None and _g2 is None and _gate_calls["n"] == 1
        and fetch_impl._TV_EXTRACT_STATE["dead_until"] > __import__("time").time(),
        f"calls={_gate_calls['n']} state={fetch_impl._TV_EXTRACT_STATE}",
    )

    # 无 key 时不发起请求
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._tavily_extract_key = lambda: ""
    _no_key_calls = {"n": 0}
    fetch_impl.requests.post = lambda *a, **k: (_no_key_calls.__setitem__("n", _no_key_calls["n"] + 1), _FakeTavilyResp())[1]
    check(
        "未配置 TAVILY_API_KEY 时 Extract 降级直接跳过",
        fetch_impl._tavily_extract("https://g.example/3", timeout=5) is None and _no_key_calls["n"] == 0,
        str(_no_key_calls),
    )

    # 端到端：403/429 场景 Firecrawl 不可用时 fetch() 走 Tavily Extract
    import requests as _rq2  # noqa: E402

    fetch_impl._tavily_extract_key = lambda: "tvly-test"
    fetch_impl._TV_EXTRACT_CACHE.clear()
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._PROXY_STATE["fails"] = 0
    fetch_impl._firecrawl_scrape = lambda *a, **k: None
    fetch_impl.requests.post = _fake_tv_post
    fetch_impl._HOST_FAILS.clear()

    def _raise_http2(*a, **k):
        resp = _rq2.Response()
        resp.status_code = 429
        raise _rq2.HTTPError("429 Client Error: Too Many Requests", response=resp)

    fetch_impl.requests.get = _raise_http2
    _e2e = fetch_impl.fetch("https://www.douyin.com/user/demo2", max_chars=3000, timeout=6)
    check(
        "fetch 反爬失败且 Firecrawl 不可用时降级 Tavily Extract",
        _e2e.get("ok") and _e2e.get("via") == "tavily-extract"
        and "抖音号：mizijun0405" in _e2e.get("text", ""),
        str(_e2e)[:200],
    )
finally:
    fetch_impl.requests.post = _orig_post_tv
    fetch_impl.requests.get = _orig_get_tv
    fetch_impl._firecrawl_scrape = _orig_fc_tv
    fetch_impl._tavily_extract = _orig_tv_tv
    fetch_impl._tavily_extract_key = _orig_tv_key
    fetch_impl._HOST_FAILS.clear()
    fetch_impl._FC_SCRAPE_CACHE.clear()
    fetch_impl._FC_SCRAPE_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._TV_EXTRACT_CACHE.clear()
    fetch_impl._TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": "", "key": ""})
    fetch_impl._PROXY_STATE["fails"] = 0
    if _saved_tavily_env is None:
        _import_os.environ.pop("TAVILY_API_KEY", None)
    else:
        _import_os.environ["TAVILY_API_KEY"] = _saved_tavily_env
    if _saved_tv_depth is None:
        _import_os.environ.pop("TAVILY_EXTRACT_DEPTH", None)
    else:
        _import_os.environ["TAVILY_EXTRACT_DEPTH"] = _saved_tv_depth

check(
    "图床防盗链按域名补 Referer",
    multimodal._referer_for("https://wx1.sinaimg.cn/a.jpg") == "https://weibo.com/"
    and multimodal._referer_for("https://example.com/a.jpg") == "",
    "",
)
check("HTML 错误页不被误判成图片", multimodal._sniff_image(b"<html>forbidden</html>", "text/html") == "", "")
check("JPEG magic 能被识别", multimodal._sniff_image(b"\xff\xd8\xff\xe0" + b"0" * 20, "") == "image/jpeg", "")

import requests as _requests2  # noqa: E402

_orig_req_get = _requests2.get
_seen_headers: list[dict] = []


class _FakeImgResp:
    def __init__(self, status=200, body=b"\xff\xd8\xff\xe0" + b"0" * 100, ctype="image/jpeg"):
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        self._body = body

    def iter_content(self, size):
        yield self._body


def _fake_img_get(url, timeout=None, stream=None, headers=None, **k):
    _seen_headers.append(dict(headers or {}))
    if headers and headers.get("Referer") == "https://weibo.com/":
        return _FakeImgResp(status=403, body=b"<html>forbidden</html>", ctype="text/html")
    return _FakeImgResp()


try:
    _requests2.get = _fake_img_get
    _uri, _err = multimodal.to_data_uri("https://wx1.sinaimg.cn/demo.jpg")
finally:
    _requests2.get = _orig_req_get
check(
    "图床带 Referer 失败后自动无 Referer 重试成功",
    not _err and _uri.startswith("data:image/jpeg;base64,")
    and _seen_headers and _seen_headers[0].get("Referer") == "https://weibo.com/",
    f"{_err} {_seen_headers}",
)


def _fake_img_error(url, timeout=None, stream=None, headers=None, **k):
    return _FakeImgResp(status=200, body=b"<html>not an image</html>", ctype="text/html")


try:
    _requests2.get = _fake_img_error
    _uri2, _err2 = multimodal.to_data_uri("https://wx1.sinaimg.cn/demo2.jpg")
finally:
    _requests2.get = _orig_req_get
check("返回 HTML 时明确报错而不是当图片", not _uri2 and "不是图片" in _err2, _err2)

_attach_ctx = type("C", (), {"images": []})()
_attach_fail = multimodal._handle_attach({"ref": "Z:/definitely/not/exists/none.jpg"}, _attach_ctx)
check(
    "attach_image 失败时返回明确 error",
    (not _attach_fail.ok) and bool(_attach_fail.error) and "图片读取失败" in _attach_fail.error,
    str(_attach_fail.error),
)

# 带图汇总若被模型拒绝（不支持图片输入），应退回纯文本再汇总，不丢材料
_synth_calls: list[dict] = []
_orig_chat = agent_mod.llm.chat


def _fake_chat(config, messages, **kwargs):
    _synth_calls.append({"content": messages[1]["content"]})
    if isinstance(messages[1]["content"], list):
        return agent_mod.llm.Reply(ok=False, error="HTTP 400: image_url not supported")
    return agent_mod.llm.Reply(ok=True, text="42")


try:
    agent_mod.llm.chat = _fake_chat
    _answer = agent_mod.synth_answer(
        {"llm": {"adapter": "openai", "base_url": "http://x", "model": "text-only", "api_key_env": "X"}},
        "示例问题",
        ["材料里写着 42"],
        images=["https://example.com/a.jpg"],
        content_builder=lambda text, images: [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ],
    )
finally:
    agent_mod.llm.chat = _orig_chat
check(
    "带图汇总被拒时回退纯文本仍能出答案",
    _answer == "42" and len(_synth_calls) == 2 and isinstance(_synth_calls[1]["content"], str),
    f"{_answer} calls={len(_synth_calls)}",
)

# 列表页钩子：总页数 + 分页链接（模型不再只翻相邻页）
wf_ctx = _Ctx()
wf_ctx.query = LIST_Q
wf_page = {
    "ok": True,
    "url": "https://www2.example.edu.cn/cs/22291/list10.htm",
    "title": "本科生通知",
    "chars": 800,
    "quality": "medium",
    "text": "【本页列表条目（3 条，日期 | 标题 | 链接）】\n2024-09-27 | 通知 | https://x/1\n",
    "page_images": [],
    "doc_links": [],
    "list_entries": [{"date": "2024-09-27", "title": "通知", "url": "https://x/1"}]
    + [{"date": "2024-09-0%d" % i, "title": "通知", "url": f"https://x/{i}"} for i in (1, 2)],
    "list_links": [
        {"url": "https://www2.example.edu.cn/cs/22291/list11.htm", "text": "下一页", "kind": "分页"},
        {"url": "https://www2.example.edu.cn/cs/22291/list136.htm", "text": "尾页", "kind": "分页"},
    ],
    "list_meta": {"current": 10, "total": 136},
}
try:
    fetch_impl.fetch = lambda *a, **k: wf_page
    wf_out = web_fetch_mod2._handle({"url": wf_page["url"]}, wf_ctx)
finally:
    fetch_impl.fetch = _orig_fetch
check(
    "列表页钩子给出栏目总页数并提示直达目标页",
    "本栏目共 136 页" in wf_out.content and "按日期比例估算页码" in wf_out.content
    and "list136.htm" in wf_out.content,
    wf_out.content[-240:],
)

# ---------------------------------------------------------------- 抓取长文/列表的结构化预处理
_custom_el_html = (
    "<html><head><title>示例长文</title></head><body>"
    "<div class='authors'>张三 李四</div>"
    "<d-article><p>" + "正文段落内容。" * 200 + "</p></d-article>"
    "</body></html>"
)
_custom_title, _custom_body = fetch_impl._extract_html(_custom_el_html)
check(
    "自定义元素包裹正文时不被小容器截断",
    "正文段落内容" in _custom_body and len(_custom_body) > 800,
    f"{len(_custom_body)} {_custom_body[:60]}",
)

_noisy_md = (
    "页脚\n"
    + "![](get_app_xxx.png)\n" * 12
    + "\n".join(f"- [栏目{i}](https://x/{i})" for i in range(6))
    + "\n正文 活动时间：2024年5月1日\n**加粗字段**\n- [单条正文链接](https://x/a)\n"
)
_cleaned = fetch_impl._clean_markdown_noise(_noisy_md)
check(
    "清理渲染 markdown 图片噪声与导航链接段",
    "![](" not in _cleaned
    and "栏目0" not in _cleaned
    and "正文 活动时间：2024年5月1日" in _cleaned
    and "**" not in _cleaned
    and "单条正文链接" in _cleaned,
    _cleaned[:200],
)

_big_csv = (
    "name,date,location\n"
    + "\n".join(f"site{i},2024-01-01,loc{i}" for i in range(600))
    + "\nArundel Castle,1067,West Sussex\n"
    + "\n".join(f"other{i},2024-02-01,loc{i}" for i in range(600))
)
_tab = fetch_impl._table_focus(_big_csv, ["arundel"], 1200)
check(
    "CSV 表格按关键词整行定位并带表头",
    _tab.startswith("name,date,location") and "Arundel Castle,1067" in _tab and "site1," not in _tab,
    _tab[:120],
)


class _FakeCsvResponse:
    status_code = 200
    headers = {"Content-Type": "text/csv; charset=utf-8"}
    encoding = "utf-8"

    def __init__(self, body: str, url: str):
        self.url = url
        self._raw = body.encode("utf-8")

    def raise_for_status(self):
        return None

    def iter_content(self, size):
        yield self._raw

    def close(self):
        return None


_orig_csv_get = fetch_impl.requests.get
try:
    fetch_impl.requests.get = lambda *a, **k: _FakeCsvResponse(
        _big_csv, "https://example.org/frames.csv"
    )
    _focused = fetch_impl.fetch(
        "https://example.org/frames.csv", max_chars=800, timeout=5, focus="Arundel Castle"
    )
finally:
    fetch_impl.requests.get = _orig_csv_get
check(
    "正常抓取路径也应用 focus（超长 CSV 能定位到命中行）",
    _focused.get("ok") and "Arundel Castle" in _focused.get("text", "") and _focused.get("truncated"),
    str(_focused)[:240],
)

_dated_text = "\n".join(["导航栏目内容"] * 200) + "\n发布时间：2017-06-27\n活动时间：2017-06-30\n正文内容"
_dated_block = fetch_impl._prepend_blocks(_dated_text)
_head = _dated_block.split("\n")[:8]
check(
    "页面日期/时间字段块提到正文最前",
    _dated_block.startswith("【页面日期/时间字段")
    and any("发布时间：2017-06-27" in line for line in _head)
    and any("活动时间：2017-06-30" in line for line in _head),
    _dated_block[:200],
)

_profile_text = (
    "![](get_app_xxx.png)\n" * 30
    + "抖音号：mizijun0405\nIP属地：四川\n美食分享｜记录生活\n"
    + "长正文" * 100
)
_profile_block = fetch_impl._prepend_blocks(_profile_text)
check(
    "个人主页公开资料字段块提到正文最前",
    _profile_block.startswith("【个人主页公开资料字段")
    and "抖音号：mizijun0405" in _profile_block[:200]
    and "IP属地：四川" in _profile_block[:200],
    _profile_block[:200],
)

_inline_profile = (
    "关注 1400 粉丝 500 获赞 2.0万 抖音号：dyba7atbhe4sIP属地：浙江36岁 "
    "最新作品发布时间： 2026-09-02 21:40 记录每天小生活，谢谢你那么美还关注我 私信 关注"
)
_inline_block = fetch_impl._social_profile_block(_inline_profile)
check(
    "同一行挤在一起的账号/IP属地/年龄也能拆出来",
    "抖音号：dyba7atbhe4s" in _inline_block
    and "IP属地：浙江" in _inline_block
    and "年龄：36岁" in _inline_block,
    _inline_block,
)

_yt_text = (
    "### [视频A](https://www.youtube.com/watch?v=aaa)\n6.4K3w ago\n"
    "### [视频B](https://www.youtube.com/watch?v=bbb)\n408K4mo ago\n"
    "### [视频C](https://www.youtube.com/watch?v=ccc)\n67K1mo ago\n"
    "### [视频D](https://www.youtube.com/watch?v=ddd)\n1.2M2y ago\n"
)
_yt_rank = fetch_impl._rank_youtube_markdown(_yt_text)
_yt_lines = _yt_rank.split("\n")
check(
    "视频列表按播放量从高到低排序",
    len(_yt_lines) >= 5
    and _yt_lines[1].startswith("1. 视频D")
    and "1,200,000" in _yt_lines[1]
    and _yt_lines[2].startswith("2. 视频B")
    and "408,000" in _yt_lines[2]
    and _yt_lines[3].startswith("3. 视频C"),
    _yt_rank[:240],
)

_orig_fetch_for_many = fetch_impl.fetch
try:
    fetch_impl.fetch = lambda url, **k: {
        "ok": True,
        "url": url,
        "title": url,
        "chars": 300,
        "quality": "high",
        "text": f"TEXT:{url}",
    }
    _many = fetch_impl.fetch_many(["https://a/1", "https://a/2", "https://a/3"], limit=2)
finally:
    fetch_impl.fetch = _orig_fetch_for_many
check(
    "fetch_many 分别抓取每个 URL（不择优）",
    [p["url"] for p in _many] == ["https://a/1", "https://a/2"]
    and _many[1]["text"] == "TEXT:https://a/2",
    str(_many)[:200],
)

_wf_ctx3 = _Ctx()
_wf_ctx3.query = "统计 2024 年期间发布的全部通知"
_orig_fetch_best = fetch_impl.fetch_best
_orig_fetch_many = fetch_impl.fetch_many
_best_calls = {"n": 0}
_many_calls = {"n": 0}


def _fake_best(urls, **k):
    _best_calls["n"] += 1
    return {"ok": True, "url": urls[0], "title": "候选页", "chars": 500, "quality": "high", "text": "候选正文"}


def _fake_many(urls, **k):
    _many_calls["n"] += 1
    return [
        {
            "ok": True,
            "url": u,
            "title": f"第{i}页",
            "chars": 500,
            "quality": "high",
            "text": f"正文页{i}",
        }
        for i, u in enumerate(urls, 1)
    ]


try:
    fetch_impl.fetch_best = _fake_best
    fetch_impl.fetch_many = _fake_many
    _multi_out = web_fetch_mod2._handle(
        {"urls": ["https://x/list1", "https://x/list2"], "all_pages": True}, _wf_ctx3
    )
    _cand_out = web_fetch_mod2._handle(
        {"urls": ["https://x/a", "https://x/b"]}, _wf_ctx3
    )
finally:
    fetch_impl.fetch_best = _orig_fetch_best
    fetch_impl.fetch_many = _orig_fetch_many
check(
    "web_fetch all_pages 逐页返回且默认多 url 仍走候选择优",
    _multi_out.ok
    and "正文页1" in _multi_out.content
    and "正文页2" in _multi_out.content
    and _many_calls["n"] == 1
    and _best_calls["n"] == 1
    and "候选正文" in _cand_out.content,
    f"many={_many_calls['n']} best={_best_calls['n']} multi={(_multi_out.content or '')[:160]}",
)

# ---------------------------------------------------------------- 知乎登录态接口（离线 mock）
import json as _zh_json  # noqa: E402
import os as _zh_os  # noqa: E402


class _ZhResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {"Content-Type": "application/json"}
        self.encoding = "utf-8"

    def json(self):
        return self._payload


_zh_list_payload = {
    "paging": {"totals": 33, "is_end": False, "is_start": True},
    "data": [
        {
            "id": "2001",
            "comment_count": 120,
            "question": {"id": "9001", "title": "问题甲"},
            "content": "<p>" + "甲回答正文内容" * 30 + "</p>",
            "excerpt": "摘要甲",
        },
        {
            "id": "2002",
            "comment_count": 80,
            "question": {"id": "9002", "title": "问题乙"},
            "content": "<p>" + "乙回答正文内容" * 30 + "</p>",
            "excerpt": "摘要乙",
        },
    ],
}
_zh_votes = {"2001": 5200, "2002": 3100}
_zh_calls: list[tuple[str, dict]] = []


def _fake_zh_get(url, **kwargs):
    _zh_calls.append((url, dict(kwargs.get("headers") or {})))
    if "/api/v4/answers/" in url:
        answer_id = url.split("/api/v4/answers/")[1].split("?")[0]
        if answer_id in _zh_votes:
            return _ZhResp({"voteup_count": _zh_votes[answer_id], "comment_count": 5})
        return _ZhResp(
            {
                "voteup_count": 999,
                "comment_count": 1,
                "content": "<p>单条回答正文</p>",
                "question": {"title": "问题丙"},
                "author": {"name": "答主"},
            }
        )
    if "/api/v4/members/demo-user/answers" in url:
        return _ZhResp(_zh_list_payload)
    if "/api/v4/members/demo-user?" in url:
        return _ZhResp(
            {
                "name": "演示答主",
                "headline": "演示领域",
                "description": "简介",
                "answer_count": 33,
                "articles_count": 2,
                "follower_count": 100,
            }
        )
    return _ZhResp({}, 404)


_orig_zh_get = fetch_impl.requests.get
_orig_zh_cookie = fetch_impl._zhihu_cookie
_orig_zh_gap = fetch_impl._ZHIHU_MIN_GAP
_orig_zh_cache = dict(fetch_impl._ZHIHU_CACHE)

_zh_os.environ["ZHIHU_COOKIE"] = _zh_json.dumps({"z_c0": "Z0=abc==", "_xsrf": "x1"})
_zh_parsed = fetch_impl._zhihu_cookie()
_zh_os.environ.pop("ZHIHU_COOKIE", None)
check(
    "知乎 Cookie 支持 JSON 归一化为请求头",
    _zh_parsed == "z_c0=Z0=abc==; _xsrf=x1",
    _zh_parsed,
)

try:
    fetch_impl.requests.get = _fake_zh_get
    fetch_impl._ZHIHU_MIN_GAP = 0.0
    fetch_impl._ZHIHU_CACHE.clear()
    _zh_os.environ["ZHIHU_COOKIE"] = "z_c0=test"
    _zh_ans = fetch_impl.fetch("https://www.zhihu.com/people/demo-user/answers", max_chars=3000, timeout=5)
    _zh_prof = fetch_impl.fetch("https://www.zhihu.com/people/demo-user", max_chars=3000, timeout=5)
    _zh_single = fetch_impl.fetch("https://www.zhihu.com/question/9001/answer/3003", max_chars=3000, timeout=5)
finally:
    fetch_impl.requests.get = _orig_zh_get
    fetch_impl._ZHIHU_MIN_GAP = _orig_zh_gap
    fetch_impl._ZHIHU_CACHE.clear()
    fetch_impl._ZHIHU_CACHE.update(_orig_zh_cache)
    _zh_os.environ.pop("ZHIHU_COOKIE", None)

_zh_ans_text = _zh_ans.get("text") or ""
check(
    "知乎回答列表走登录态接口并按赞同数排序",
    _zh_ans.get("ok")
    and _zh_ans.get("via") == "zhihu-cookie-api"
    and "按赞同数从高到低" in _zh_ans_text
    and "赞同 5200" in _zh_ans_text
    and "问题甲" in _zh_ans_text
    and _zh_ans_text.find("问题甲") < _zh_ans_text.find("问题乙")
    and "https://www.zhihu.com/question/9001/answer/2001" in _zh_ans_text
    and any(head.get("Cookie") == "z_c0=test" for _u, head in _zh_calls),
    _zh_ans_text[:160],
)
check(
    "知乎主页追加昵称/一句话介绍/简介",
    _zh_prof.get("ok")
    and "【知乎个人主页】昵称：演示答主" in (_zh_prof.get("text") or "")
    and "一句话介绍：演示领域" in (_zh_prof.get("text") or ""),
    (_zh_prof.get("text") or "")[:160],
)
check(
    "知乎单条回答页用登录态接口取正文与赞同数",
    _zh_single.get("ok")
    and "单条回答正文" in (_zh_single.get("text") or "")
    and "赞同 999" in (_zh_single.get("text") or "")
    and "问题丙" in (_zh_single.get("text") or ""),
    (_zh_single.get("text") or "")[:160],
)

_zh_calls_before = len(_zh_calls)
try:
    fetch_impl._zhihu_cookie = lambda: ""
    _zh_nocookie = fetch_impl._zhihu_cookie_fetch("https://www.zhihu.com/people/demo-user/answers", 3000, 5)
finally:
    fetch_impl._zhihu_cookie = _orig_zh_cookie
check(
    "未配置知乎 Cookie 时不走登录态接口",
    _zh_nocookie is None and len(_zh_calls) == _zh_calls_before,
    str(_zh_nocookie)[:120],
)

try:
    fetch_impl._zhihu_cookie = lambda: "z_c0=test"
    fetch_impl.requests.get = lambda *a, **k: _ZhResp({}, 403)
    fetch_impl._ZHIHU_CACHE.clear()
    _zh_rejected = fetch_impl._zhihu_cookie_fetch("https://www.zhihu.com/people/demo-user/answers", 3000, 5)
finally:
    fetch_impl._zhihu_cookie = _orig_zh_cookie
    fetch_impl.requests.get = _orig_zh_get
    fetch_impl._ZHIHU_CACHE.clear()
    fetch_impl._ZHIHU_CACHE.update(_orig_zh_cache)
check("知乎接口被拒/限流时回退原有抓取流程", _zh_rejected is None, str(_zh_rejected)[:120])

# ---------------------------------------------------------------- 版面空白/日期块/多页/小图放大（离线）
_nav_pad_html = (
    "<html><head><title>通知</title></head><body>"
    "<section class='header'>"
    + " " * 30000
    + "".join(f"<a href='/col{i}'>栏目{i}</a>" for i in range(12))
    + "</section>"
    "<div class='article'><p>" + "报告正文内容" * 150 + "</p></div>"
    "</body></html>"
)
_pad_title, _pad_body = fetch_impl._extract_html(_nav_pad_html)
check(
    "空白填充的页头导航不会挤掉正文容器",
    "报告正文内容" in _pad_body and len(_pad_body) > 600,
    f"{len(_pad_body)} {_pad_body[:80]}",
)

_mid_dates = (
    "发布时间：2017-06-27浏览次数：5503文章来源：计算机学院\n"
    "报告题目：X报告人：张三时间：2017年6月30日14:30地点：某会议室"
)
_mid_block = fetch_impl._key_date_lines(_mid_dates)
check(
    "成段长句里的时间字段也能扫出来并截掉浏览量后缀",
    "发布时间：2017-06-27" in _mid_block
    and "时间：2017年6月30日14:30" in _mid_block
    and "浏览次数" not in _mid_block,
    _mid_block,
)

_long_dated = (
    "发布时间：2024-09-01\n"
    + "正文" * 300
    + "\n活动时间：2024年9月10日\n"
    + "正文" * 300
)
_long_dated_out = fetch_impl._prepend_blocks(_long_dated)
check(
    "发布时间已在开头时，深层的活动时间仍被补到结构块最前",
    _long_dated_out.startswith("【页面日期/时间字段")
    and "活动时间：2024年9月10日" in _long_dated_out[:260],
    _long_dated_out[:180],
)

_s_ctx = _Ctx()
_s_ctx.query = "统计 2024 年 8 月到 9 月的通知"
_orig_best2 = fetch_impl.fetch_best
_orig_many2 = fetch_impl.fetch_many
_s_calls = {"best": 0, "many": 0}


def _s_fake_best(urls, **k):
    _s_calls["best"] += 1
    return {"ok": True, "url": urls[0], "title": "候选", "chars": 500, "quality": "high", "text": "候选正文"}


def _s_fake_many(urls, **k):
    _s_calls["many"] += 1
    return [
        {"ok": True, "url": u, "title": f"第{i}页", "chars": 500, "quality": "high", "text": f"分页正文{i}"}
        for i, u in enumerate(urls, 1)
    ]


try:
    fetch_impl.fetch_best = _s_fake_best
    fetch_impl.fetch_many = _s_fake_many
    _s_out = web_fetch_mod2._handle(
        {"urls": ["https://x.edu/cs/jwtz/list30.htm", "https://x.edu/cs/jwtz/list33.htm"]}, _s_ctx
    )
    _q_ctx = _Ctx()
    _q_ctx.query = "统计"
    _q_out = web_fetch_mod2._handle(
        {"urls": ["https://x.edu/list?page=1", "https://x.edu/list?page=2"]}, _q_ctx
    )
finally:
    fetch_impl.fetch_best = _orig_best2
    fetch_impl.fetch_many = _orig_many2
check(
    "同栏目翻页地址不带 all_pages 也自动逐页抓取",
    _s_calls["many"] == 2
    and _s_calls["best"] == 0
    and "分页正文1" in (_s_out.content or "")
    and "分页正文2" in (_s_out.content or "")
    and "分页正文2" in (_q_out.content or ""),
    f"many={_s_calls['many']} best={_s_calls['best']} {(_s_out.content or '')[:120]}",
)

try:
    from io import BytesIO as _BytesIO

    from PIL import Image as _PILImage
except Exception:
    _PILImage = None
if _PILImage is not None:
    _buf = _BytesIO()
    _PILImage.new("RGB", (200, 120), (255, 255, 255)).save(_buf, format="PNG")
    _up_raw, _up_mime = multimodal._upscale_small_image(_buf.getvalue(), "image/png", 4_000_000)
    with _PILImage.open(_BytesIO(_up_raw)) as _im:
        _up_size = _im.size
    _big_buf = _BytesIO()
    _PILImage.new("RGB", (1000, 800), (255, 255, 255)).save(_big_buf, format="PNG")
    _big_raw = _big_buf.getvalue()
    _stay_raw, _stay_mime = multimodal._upscale_small_image(_big_raw, "image/png", 4_000_000)
    _bad_raw, _bad_mime = multimodal._upscale_small_image(b"not an image", "image/png", 4_000_000)
    check(
        "小图自动放大后送多模态模型（大图与坏数据保持原样）",
        _up_size[0] > 200
        and _up_size[1] > 120
        and _up_mime == "image/png"
        and _stay_raw == _big_raw
        and _stay_mime == "image/png"
        and _bad_raw == b"not an image",
        f"{_up_size} {_up_mime} {_stay_mime}",
    )
else:
    check("小图自动放大后送多模态模型（大图与坏数据保持原样）", True, "PIL 未安装，跳过")

# ---------------------------------------------------------------- 汇总
passed = sum(1 for _name, ok, _detail in results if ok)
for name, ok, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
print(f"\n{passed}/{len(results)} 通过")
raise SystemExit(0 if passed == len(results) else 1)
