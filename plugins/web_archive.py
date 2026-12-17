"""web_archive 插件：按日期取网页的历史快照（Wayback Machine 公开存档）。

通用数据源工具，对任意 URL 一视同仁，不针对任何题目：
    任意 URL + 目标日期 → 查该 URL 在目标日前后最近的存档快照 → 抓快照正文。

为什么需要它：回答数/粉丝数/排名这类「截至某日」的时点快照值，实时页面会随
时间变化，只有当时的存档页才对得上题目口径；普通搜索搜到的几乎都是当前值。
本工具只访问公开的存档索引并抓取正文，不消耗网页搜索服务额度。它只负责把
存档正文取回来，结论仍由模型依据原文判断。

失败（存档站不可达 / 没有快照）时明确返回原因并短暂熔断，不拖垮主流程。
"""

from __future__ import annotations

import re
import time
from datetime import date, timedelta
from urllib.parse import urlencode

import requests

from core.types import ToolResult, ToolSpec

from . import fetch_impl

NAME = "web_archive"
_SETTINGS: dict = {}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
CDX_URL = "https://web.archive.org/cdx/search/cdx"
SNAP_TMPL = "https://web.archive.org/web/{ts}id_/{url}"

DEFAULT_TIMEOUT = 15.0
CDX_WINDOW_DAYS = 4      # 目标日前后各查几天的存档
MAX_SNAPSHOTS = 3        # 最多尝试几份快照（按与目标日的距离排序）
SNAP_MAX_CHARS = 3200

# 存档站在同一轮里连续失败后短暂熔断：每次都等超时只会拖垮时间预算
_GATE = {"dead_until": 0.0, "reason": ""}
_GATE_SECONDS = 900.0

_DATE_RE = re.compile(r"(20\d{2})\D{0,3}(\d{1,2})\D{0,3}(\d{1,2})")


def _parse_date(value: str) -> date | None:
    """从 2026-12-09 / 2026年12月9日 / 20261209 里解析出日期。"""
    found = _DATE_RE.search(value or "")
    if not found:
        return None
    try:
        return date(int(found.group(1)), int(found.group(2)), int(found.group(3)))
    except (ValueError, TypeError):
        return None


def _gate_reason() -> str:
    if _GATE["dead_until"] > time.time():
        return f"存档站暂不可用（{_GATE['reason']}）"
    return ""


def _trip(reason: str) -> None:
    _GATE["reason"] = reason[:120]
    _GATE["dead_until"] = time.time() + _GATE_SECONDS


def _cdx_snapshots(url: str, target: date, timeout: float) -> list[tuple[str, str]]:
    """查 CDX 索引，返回 (14 位时间戳, 原始 URL) 列表，按与目标日距离升序。

    纯 HTTP + JSON，失败抛异常交给上层记熔断。只取状态码 200 的存档，
    同一内容（digest）去重，避免一天里几十份快照淹没窗口。
    """
    params = {
        "url": url,
        "from": (target - timedelta(days=CDX_WINDOW_DAYS)).strftime("%Y%m%d"),
        "to": (target + timedelta(days=CDX_WINDOW_DAYS)).strftime("%Y%m%d"),
        "output": "json",
        "fl": "timestamp,original,statuscode",
        "filter": "statuscode:200",
        "collapse": "digest",
        "limit": "40",
    }
    response = requests.get(
        CDX_URL,
        params=params,
        headers={"User-Agent": UA, "Accept": "application/json"},
        timeout=(4, timeout),
    )
    response.raise_for_status()
    rows = response.json() or []
    if not rows or not isinstance(rows, list):
        return []
    header = rows[0]
    if not isinstance(header, list) or "timestamp" not in header:
        return []
    ti = header.index("timestamp")
    oi = header.index("original") if "original" in header else -1
    items: list[tuple[str, str, date]] = []
    for row in rows[1:]:
        if not isinstance(row, list) or len(row) <= ti:
            continue
        ts = str(row[ti])  # timestamp 14 位 YYYYMMDDHHMMSS
        if not re.fullmatch(r"\d{14}", ts):
            continue
        try:
            snap_day = date(int(ts[:4]), int(ts[4:6]), int(ts[6:8]))
        except ValueError:
            continue
        original = str(row[oi]) if oi >= 0 and len(row) > oi else url
        items.append((ts, original, snap_day))
    items.sort(key=lambda item: (abs((item[2] - target).days), item[0]))
    return [(ts, original) for ts, original, _day in items[:MAX_SNAPSHOTS]]


def _handle(args: dict, ctx) -> ToolResult:
    url = (args.get("url") or "").strip() if isinstance(args, dict) else ""
    if not url.startswith(("http://", "https://")):
        return ToolResult(ok=False, error="url 必须是 http:// 或 https:// 开头的绝对地址")

    date_value = (args.get("date") or "").strip() if isinstance(args, dict) else ""
    if not date_value:
        date_value = getattr(ctx, "query", "") or ""
    target = _parse_date(date_value)
    if target is None:
        return ToolResult(ok=False, error="没有从 date / 题干里解析出目标日期（如 2026-12-09）")

    focus = (args.get("focus") or "").strip() if isinstance(args, dict) else ""
    timeout = float((args.get("timeout") if isinstance(args, dict) else None) or _SETTINGS.get("timeout") or DEFAULT_TIMEOUT)

    gated = _gate_reason()
    if gated:
        return ToolResult(ok=False, error=gated)

    try:
        snapshots = _cdx_snapshots(url, target, min(timeout, 12.0))
    except Exception as exc:
        _trip(f"{type(exc).__name__}: {exc}")
        return ToolResult(ok=False, error=f"存档索引查询失败：{type(exc).__name__}: {exc}")

    if not snapshots:
        # 没有快照是可恢复的空结果，不给存档站记失败（避免误熔断后续 URL）
        return ToolResult(ok=False, error=f"该页面在 {target.isoformat()} 前后没有可用存档快照")

    pieces: list[str] = []
    fetched: list[dict] = []
    for ts, original in snapshots:
        snap_day = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        snap_url = SNAP_TMPL.format(ts=ts, url=original)
        page = fetch_impl.fetch(snap_url, max_chars=SNAP_MAX_CHARS, timeout=timeout, focus=focus)
        if not page.get("ok"):
            continue
        text = (page.get("text") or "").strip()
        if not text:
            continue
        pieces.append(f"[存档 {snap_day} · {url}]\n{text}")
        fetched.append({"date": snap_day, "url": snap_url, "snapshot_of": original})
        if len(pieces) >= 2:  # 取最近两份足够交叉核对，别把时间耗在更多快照上
            break

    if not pieces:
        _trip("快照正文抓取失败")
        return ToolResult(ok=False, error="找到存档快照但正文抓取失败")

    return ToolResult(
        ok=True,
        content="\n\n".join(pieces)[:SNAP_MAX_CHARS * 2],
        data={"url": url, "target_date": target.isoformat(), "snapshots": fetched},
    )


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="web_archive",
            description=(
                "按日期读取网页的历史存档快照：输入任意页面 URL 和目标日期，"
                "返回该日在前后最近采集的存档正文，用于核对「截至某日的回答数/粉丝数/排名/"
                "累计值」等时点数据。实时页面会随时间变化，这类问题要用当时存档值而不是当前值。"
                "不消耗网页搜索额度；没有存档或存档站不可达会明确报错。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要取存档的页面 URL（通常先用 web_search 找到该页面地址）"},
                    "date": {"type": "string", "description": "目标日期，如 2026-12-09；不填则从题干里抽"},
                    "focus": {"type": "string", "description": "可选：要定位的字段词，缩小正文范围"},
                },
                "required": ["url"],
            },
            handler=_handle,
        )
    ]
