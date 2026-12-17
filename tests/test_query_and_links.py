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

# ---------------------------------------------------------------- 汇总
passed = sum(1 for _name, ok, _detail in results if ok)
for name, ok, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
print(f"\n{passed}/{len(results)} 通过")
raise SystemExit(0 if passed == len(results) else 1)
