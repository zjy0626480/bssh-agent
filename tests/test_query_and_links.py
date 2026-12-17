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

expanded = search_impl.expand_queries(LONG_Q)
check("扩展查询不超过 3 条", len(expanded) <= 3, str(expanded))
check("扩展查询包含时点变体", any("2026年12月" in item for item in expanded), str(expanded))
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
check("多方向拆分 3-4 路", 3 <= len(dirs) <= 4, str(dirs))
check("方向含主体子任务", "主体" in labels, str(labels))
check("方向含时点子任务", "时点" in labels, str(labels))
fin_dirs = search_impl.plan_directions(FIN_Q)
fin_labels = [label for label, _q in fin_dirs]
check("文件型问句产出原始文件方向", "原始文件" in fin_labels, str(fin_labels))
check("方向内查询不重复", len({q for _l, q in dirs}) == len(dirs), str(dirs))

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
check("有数字的答案不算弱", not agent_mod._weak_answer("共 21,477 个", "回答数是多少"), "")
check("非数值题不因缺数字判弱", not agent_mod._weak_answer("某大学大一学生", "提出者是谁"), "")
check("数值意图识别", agent_mod._wants_number("共有多少项") and not agent_mod._wants_number("他是谁"), "")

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

# ---------------------------------------------------------------- 汇总
passed = sum(1 for _name, ok, _detail in results if ok)
for name, ok, detail in results:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
print(f"\n{passed}/{len(results)} 通过")
raise SystemExit(0 if passed == len(results) else 1)
