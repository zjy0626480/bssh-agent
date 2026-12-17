"""tests/test_hk_disclosure.py —— 港股公告原文检索的离线测试（不联网）。

覆盖：
1. JSONP 解析与正股筛选（排除窝轮/牛熊证）
2. 公告排序（业绩公告 > 月报表等噪声公告，按年份加权重）
3. 关键词切分与命中判定
4. 处理器全链路（网络层用桩替换）：输出含公告链接与命中段落
5. 工具注册信息

用法： python tests/test_hk_disclosure.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from plugins import hk_disclosure as hk  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


# ---------------------------------------------------------------- 1. JSONP 与选股
data = hk.parse_jsonp('callback({"more":"1","stockInfo":[{"stockId":7,"code":"00100","name":"MINIMAX-W"}]});')
info = data.get("stockInfo") or []
check("JSONP 可解析出 stockInfo", len(info) == 1 and info[0].get("stockId") == 7, str(data)[:80])
check("空响应返回空字典", hk.parse_jsonp("") == {}, "")

rows = [
    {"stockId": 1, "code": "13245", "name": "騰訊中銀七三購A"},
    {"stockId": 2, "code": "13637", "name": "騰訊中銀七一購A"},
    {"stockId": 7609, "code": "00700", "name": "騰訊控股"},
    {"stockId": 3, "code": "09988", "name": "阿里巴巴－Ｗ"},
]
picked = hk.pick_company(rows, "騰訊")
check("排除窝轮后选到正股", bool(picked) and picked["code"] == "00700" and picked["stockId"] == "7609", str(picked))
check("查不到时返回 None", hk.pick_company([], "某公司") is None, "")

# ---------------------------------------------------------------- 2. 公告排序
ROWS = [
    {
        "TITLE": "Monthly Return of Equity Issuer on Movements in Securities",
        "DATE_TIME": "05/11/2026 19:08",
        "FILE_LINK": "/listedco/listconews/sehk/2026/1105/monthly.pdf",
    },
    {
        "TITLE": "INTERIM RESULTS ANNOUNCEMENT<br/>FOR THE SIX MONTHS ENDED JUNE 30, 2026",
        "DATE_TIME": "26/08/2026 17:41",
        "FILE_LINK": "/listedco/listconews/sehk/2026/0826/results.pdf",
    },
    {
        "TITLE": "2025 Interim Report",
        "DATE_TIME": "30/09/2025 19:08",
        "FILE_LINK": "/listedco/listconews/sehk/2025/0930/report2025.pdf",
    },
    {
        "TITLE": "FORM OF PROXY FOR THE ANNUAL GENERAL MEETING",
        "DATE_TIME": "26/08/2026 22:39",
        "FILE_LINK": "/listedco/listconews/sehk/2026/0826/proxy.pdf",
    },
]
ranked = hk.rank_docs(ROWS, keywords="中期业绩 开支", year=2026, limit=3)
check("业绩公告排在月报表/代表委任书之前", bool(ranked) and "INTERIM RESULTS" in ranked[0]["title"], str(ranked[:2]))
check("标题里的 HTML 实体被清理", bool(ranked) and "<br" not in ranked[0]["title"], ranked[0]["title"])
check("同类型优先题干年份", len(ranked) >= 2 and ranked[1]["date"].startswith("2025"), str([r["date"] for r in ranked]))
check("公告链接补成绝对地址", bool(ranked) and ranked[0]["url"].startswith("https://www1.hkexnews.hk/"), ranked[0]["url"])
check("日期解析为 ISO 格式", bool(ranked) and ranked[0]["date"] == "2026-08-26", ranked[0]["date"])

# ---------------------------------------------------------------- 3. 关键词与命中
terms = hk.extract_terms("minimax 2026 年中期业绩当中，上市开支是多少美元？")
check("关键词去掉年份与问句脚手架", "上市开支" in terms and not any(t == "是多少" for t in terms), str(terms))
check(
    "命中判定支持中文词→英文公告",
    hk._contains_any("Consolidated statement: Listing expenses 5,733 2,943", ["上市开支"]),
    "",
)
check("未出现的关键词不算命中", not hk._contains_any("Revenue 30.4 million", ["上市开支"]), "")

# ---------------------------------------------------------------- 4. 处理器全链路（打桩）
original_lookup = hk._lookup_company
original_list = hk._list_announcements
original_fetch = hk._fetch_pdf
FULL_TEXT = (
    "INTERIM RESULTS ANNOUNCEMENT\n"
    "Listing expenses 5,733 2,943\n"
    "Revenue increased by 283.1% to US$30.4 million\n"
)
try:
    hk._lookup_company = lambda name, timeout: {"code": "00100", "name": "MINIMAX-W", "stockId": "1000286746"}
    hk._list_announcements = lambda stock_id, from_date, to_date, timeout: ROWS
    hk._fetch_pdf = lambda url, keywords, timeout: (FULL_TEXT, "Listing expenses 5,733 2,943")

    result = hk._handle({"company": "minimax", "keywords": "上市开支 中期业绩", "year": 2026}, None)
    content = result.content if result else ""
    check("处理器成功返回", bool(result) and result.ok, getattr(result, "error", ""))
    check("输出含公告 PDF 链接", "https://www1.hkexnews.hk/" in content and "results.pdf" in content, content[:120])
    check("输出含命中段落与数字", "命中段落" in content and "5,733" in content, content[:200])
    check("data 里回传文档列表", len(((result.data or {}).get("documents")) or []) >= 1, "")
finally:
    hk._lookup_company = original_lookup
    hk._list_announcements = original_list
    hk._fetch_pdf = original_fetch

missing = hk._handle({}, None)
check("缺 company 时报错而不是抛异常", bool(missing) and not missing.ok, getattr(missing, "error", ""))

# ---------------------------------------------------------------- 5. 工具声明
specs = hk.tools()
check("工具名与参数 schema 正确", specs and specs[0].name == "hk_disclosure" and "company" in (specs[0].parameters.get("properties") or {}), "")

passed = sum(1 for _n, ok, _d in results if ok)
for name, ok, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
print(f"\n{passed}/{len(results)} 通过")
raise SystemExit(0 if passed == len(results) else 1)
