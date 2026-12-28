"""web_search 插件：多后端并行检索 + RRF 融合。

真正的抓取/解析逻辑在同目录的 search_impl.py（保持原来的实现不动），
这里只做三件事：把配置注入、把结果转成 ToolResult、给模型一份可读清单。
"""

from __future__ import annotations

import os

from core import signals
from core.types import ToolResult, ToolSpec

from . import search_impl

NAME = "web_search"
_SETTINGS: dict = {}
# 工具返回给模型的检索结果上限（字符）；提示类钩子放在正文之前，不会被长列表挤掉。
# 5 条结果（标题 + URL + 340 字摘要）常略超 2800，留出余量让第 5 条也完整进上下文。
CONTENT_LIMIT = 3200


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})
    backends = _SETTINGS.get("backends")
    if backends:
        os.environ.setdefault("DSH_SEARCH_BACKENDS", ",".join(backends))
    ttl = _SETTINGS.get("cache_ttl")
    if ttl is not None:
        os.environ.setdefault("DSH_SEARCH_CACHE_TTL", str(ttl))


def _hook_state(ctx, query: str, ok: bool) -> tuple[int, bool]:
    """记录每题累计的检索尝试与连续空手次数（存在 trace.counters 里，逐题清零）。"""
    counters = getattr(getattr(ctx, "trace", None), "counters", None)
    if not isinstance(counters, dict):
        return 0, False
    repeated = bool(query) and counters.get("last_search_query") == query
    counters["search_attempts"] = int(counters.get("search_attempts") or 0) + 1
    counters["search_miss_streak"] = (
        0 if ok else int(counters.get("search_miss_streak") or 0) + 1
    )
    counters["last_search_query"] = query
    return int(counters["search_miss_streak"]), repeated


def _route_hint(query: str, ok: bool, streak: int, repeated: bool) -> str:
    """换条路钩子：多轮没命中时在工具返回里提示换思路。

    只给「换写法/换主体/换来源类型」这类通用方向，不指定去哪个站点、也不给答案；
    提示由工具自己挂在结果前面，不写进系统提示词，避免对具体题目做定向注入。
    """
    if ok and not repeated and streak == 0:
        return ""
    parts: list[str] = []
    if repeated:
        parts.append(f"「{query[:30]}」刚搜过又搜了一遍，结果不会变，换一个新查询。")
    if not ok and streak >= 2:
        parts.append(
            f"【换条路钩子】已连续 {streak} 次没有可用结果，停用当前思路："
            "重读题干核对实体名和要查的字段有没有拆错；换一种完全不同的检索角度——"
            "换写法（全称/简称/别名/英文/拼音/繁体）、换主体（改查事件/作品/机构/作品名）、"
            "换来源类型（官方公告/百科/新闻/论坛/原始文件），或去掉限定词只留 2-8 字主体名再搜。"
        )
    elif not ok:
        parts.append(
            "【换条路提示】这次没命中：把查询缩成 2-8 字主体名单独搜，"
            "或换同义写法/英文/繁体/换来源类型再试；别在原句上反复重搜。"
        )
    elif repeated:
        parts.append("可换个角度核对：换来源类型或换关键词，不要重复同一查询。")
    return " ".join(parts)


def _handle(args: dict, ctx) -> ToolResult:
    query = (args.get("query") or ctx.query or "").strip()
    if not query:
        return ToolResult(ok=False, error="query 不能为空")

    limit = max(1, min(int(args.get("limit") or _SETTINGS.get("limit") or 5), 10))
    backends = args.get("backends") or _SETTINGS.get("backends")
    timeout = float(args.get("timeout") or _SETTINGS.get("timeout") or 12)
    timeout = max(2.0, min(timeout, 30.0))

    report = search_impl.search(
        query,
        limit=limit,
        backends=backends,
        timeout=timeout,
        original=getattr(ctx, "query", "") or "",
    )
    streak, repeated = _hook_state(ctx, query, bool(report.get("ok")))
    hook = _route_hint(query, bool(report.get("ok")), streak, repeated)

    if not report.get("ok"):
        # 跑题结果已被过滤成空：直接告诉模型换什么词，别再让它拿"没有结果"去猜
        if report.get("offtopic"):
            primary = report.get("primary") or ""
            hint = f"这批结果都没命中主体「{primary}」，已全部丢弃。" if primary else "这批结果疑似跑题，已全部丢弃。"
            error = hint + "请改用 2-8 个字的实体名单独重搜（不要带属性词），拿到页面后再补细节。"
        else:
            error = "；".join(report.get("errors") or ["没有结果"])
        if hook:
            error = f"{error}\n{hook}"
        return ToolResult(ok=False, error=error, data={"report": report})

    # 提示类内容（换条路钩子 / 自动改词 / 跑题 / 时点提醒）统一排在结果清单之前，
    # 结果清单太长被截断时也不会把提示切掉（渐进披露：先告诉模型怎么用，再给数据）。
    head = [f"共 {len(report['results'])} 条（{search_impl.describe_backends(report)}）"]
    if hook:
        head.append(hook)
    if report.get("retried"):
        # 检索层自己把长问句换成了短查询：告诉模型一声，避免它以为原查询也命中了
        head.append(f"（原查询没有可用结果，已自动改用「{report['retried']}」重搜）")
    if report.get("offtopic"):
        # 引擎把长查询拆字时，返回的是一堆同字词条。与其让模型硬读，不如让它换短词重搜。
        head.append(
            "⚠ 这批结果疑似没命中题干主体，请改用 2-8 个字的实体名单独重搜，"
            "或用 site: 限定到具体站点后再补属性词。"
        )
    # 时点快照钩子：题干带截止日、问累计数/排名时，提醒模型当前页面值可能已变，
    # 要核对指定日的快照。钩子挂在工具返回里，不写进系统提示词，避免定向注入。
    original_q = getattr(ctx, "query", "") or ""
    if signals.wants_snapshot(original_q):
        head.append(
            "【时点提醒】这题问的是「截至某日」的快照值，实时页面可能已经变化。"
            "若结果里有具体页面的网址，可用网页存档工具按该日期取历史快照核对；"
            "有多个带日期的数值时，取与题干日期最接近的那个，别用当前值代替。"
        )
    head_text = "\n".join(head)
    rows: list[str] = []
    for index, item in enumerate(report["results"], 1):
        marks = []
        if item.get("official"):
            marks.append("官方")
        if item.get("date"):
            marks.append(item["date"])
        tag = f"〔{'·'.join(marks)}〕" if marks else ""
        rows.append(
            f"{index}. {tag}{item['title']} [{'/'.join(item.get('sources', []))}]\n"
            f"   {item['url']}\n   {' '.join((item.get('snippet') or '').split())[:340]}"
        )
    body = "\n".join(rows)
    budget = max(800, CONTENT_LIMIT - len(head_text) - 1)  # 1 留给 head 与正文之间的换行
    content = head_text + ("\n" + body[:budget] if body else "")
    return ToolResult(ok=True, content=content, data={"report": report})


def _backend_names() -> list[str]:
    """当前配置启用的检索后端名（工具描述动态生成，不在 schema 里写死后端清单）。"""
    names = _SETTINGS.get("backends") or []
    if isinstance(names, str):
        names = [part.strip() for part in names.split(",") if part.strip()]
    return [str(name) for name in names if str(name).strip()]


def tools() -> list[ToolSpec]:
    backend_names = _backend_names()
    backend_note = f"（当前后端：{' / '.join(backend_names)}，每次调用并行使用全部后端）" if backend_names else ""
    return [
        ToolSpec(
            name="web_search",
            description=(
                "多搜索引擎并行检索并按 RRF 融合排序，返回标题、URL 和摘要"
                f"{backend_note}。信息不足、需要最新事实时调用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词：2-8 个字，主体名 + 属性词（如「某某 就读学校」"
                        "「某某 2025 年报 营收」），不要整句复述题干",
                    },
                    "limit": {"type": "integer", "description": "返回条数，默认 5，上限 10"},
                },
                "required": ["query"],
            },
            handler=_handle,
        )
    ]
