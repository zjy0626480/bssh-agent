"""web_search 插件：多后端并行检索 + RRF 融合。

真正的抓取/解析逻辑在同目录的 search_impl.py（保持原来的实现不动），
这里只做三件事：把配置注入、把结果转成 ToolResult、给模型一份可读清单。
"""

from __future__ import annotations

import os

from core.types import ToolResult, ToolSpec

from . import search_impl

NAME = "web_search"
_SETTINGS: dict = {}


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})
    backends = _SETTINGS.get("backends")
    if backends:
        os.environ.setdefault("DSH_SEARCH_BACKENDS", ",".join(backends))
    ttl = _SETTINGS.get("cache_ttl")
    if ttl is not None:
        os.environ.setdefault("DSH_SEARCH_CACHE_TTL", str(ttl))


def _handle(args: dict, ctx) -> ToolResult:
    query = (args.get("query") or ctx.query or "").strip()
    if not query:
        return ToolResult(ok=False, error="query 不能为空")

    limit = int(args.get("limit") or _SETTINGS.get("limit") or 5)
    backends = args.get("backends") or _SETTINGS.get("backends")
    timeout = float(args.get("timeout") or _SETTINGS.get("timeout") or 12)

    report = search_impl.search(query, limit=limit, backends=backends, timeout=timeout)
    if not report.get("ok"):
        # 跑题结果已被过滤成空：直接告诉模型换什么词，别再让它拿"没有结果"去猜
        if report.get("offtopic"):
            primary = report.get("primary") or ""
            hint = f"这批结果都没命中主体「{primary}」，已全部丢弃。" if primary else "这批结果疑似跑题，已全部丢弃。"
            return ToolResult(
                ok=False,
                error=hint + "请改用 2-8 个字的实体名单独重搜（不要带属性词），拿到页面后再补细节。",
                data={"report": report},
            )
        return ToolResult(
            ok=False,
            error="；".join(report.get("errors") or ["没有结果"]),
            data={"report": report},
        )

    lines = [f"共 {len(report['results'])} 条（{search_impl.describe_backends(report)}）"]
    if report.get("retried"):
        # 检索层自己把长问句换成了短查询：告诉模型一声，避免它以为原查询也命中了
        lines.append(f"（原查询没有可用结果，已自动改用「{report['retried']}」重搜）")
    if report.get("offtopic"):
        # 引擎把长查询拆字时，返回的是一堆同字词条。与其让模型硬读，不如让它换短词重搜。
        lines.append(
            "⚠ 这批结果疑似没命中题干主体，请改用 2-8 个字的实体名单独重搜，"
            "或用 site: 限定到具体站点后再补属性词。"
        )
    for index, item in enumerate(report["results"], 1):
        marks = []
        if item.get("official"):
            marks.append("官方")
        if item.get("date"):
            marks.append(item["date"])
        tag = f"〔{'·'.join(marks)}〕" if marks else ""
        lines.append(
            f"{index}. {tag}{item['title']} [{'/'.join(item.get('sources', []))}]\n"
            f"   {item['url']}\n   {' '.join((item.get('snippet') or '').split())[:340]}"
        )
    return ToolResult(ok=True, content="\n".join(lines)[:2600], data={"report": report})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="web_search",
            description=(
                "多搜索引擎并行检索并按 RRF 融合排序，返回标题、URL 和摘要。"
                "信息不足、需要最新事实时调用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词：2-8 个字，主体名 + 属性词（如「某某 就读学校」"
                        "「某某 2025 年报 营收」），不要整句复述题干",
                    },
                    "limit": {"type": "integer", "description": "返回条数，默认 5"},
                    "backends": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选，指定后端：bing / bing-global / duckduckgo / tavily",
                    },
                },
                "required": ["query"],
            },
            handler=_handle,
        )
    ]
