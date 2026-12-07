"""get_time：返回当前时间，供 agent 处理“最新/今天/刚刚”这类时效问题。

用法：
    from tool_time import get_time
    info = get_time("Asia/Shanghai")
    print(info["text"])
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


def get_time(timezone_name: str = "Asia/Shanghai", fmt: str | None = None) -> dict:
    """返回指定时区的当前时间；时区用 IANA 名称，默认 Asia/Shanghai。"""
    timezone_name = (timezone_name or "Asia/Shanghai").strip()
    now_utc = datetime.now(timezone.utc)

    try:
        now = now_utc.astimezone(ZoneInfo(timezone_name))
    except (ZoneInfoNotFoundError, ValueError):
        return {
            "ok": False,
            "error": f"无效时区 {timezone_name!r}，请用 Asia/Shanghai 或 UTC 这类 IANA 名称",
        }

    offset = now.utcoffset()
    offset_minutes = int(offset.total_seconds() // 60) if offset else 0
    sign = "+" if offset_minutes >= 0 else "-"
    offset_label = f"UTC{sign}{abs(offset_minutes) // 60:02d}:{abs(offset_minutes) % 60:02d}"

    if fmt:
        try:
            rendered = now.strftime(fmt)
        except ValueError as exc:
            return {"ok": False, "error": f"时间格式无效：{exc}"}
    else:
        rendered = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {offset_label}"

    return {
        "ok": True,
        "timezone": timezone_name,
        "iso": now.isoformat(timespec="seconds"),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": WEEKDAYS[now.weekday()],
        "utc_offset": offset_label,
        "text": f"{rendered} {WEEKDAYS[now.weekday()]}",
        "utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
    }


if __name__ == "__main__":
    print(get_time()["text"])


# ---------------- 插件接口 ----------------

from core.types import ToolResult, ToolSpec

NAME = "time_tool"


def setup(settings: dict) -> None:
    global _DEFAULT_TZ
    _DEFAULT_TZ = (settings or {}).get("timezone", "Asia/Shanghai")


_DEFAULT_TZ = "Asia/Shanghai"


def _handle(args: dict, ctx) -> ToolResult:
    tz = (args.get("timezone") or _DEFAULT_TZ or "Asia/Shanghai").strip()
    info = get_time(tz, args.get("fmt"))
    if not info.get("ok"):
        return ToolResult(ok=False, error=info.get("error", "取时间失败"), data=info)
    return ToolResult(ok=True, content=info["text"], data=info)


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="get_time",
            description="获取指定时区的当前时间。遇到最新/今天/刚刚这类时效问题时先调用它。",
            parameters={
                "type": "object",
                "properties": {
                    "timezone": {"type": "string", "description": "IANA 时区，如 Asia/Shanghai、UTC"},
                    "fmt": {"type": "string", "description": "可选 strftime 格式"},
                },
                "required": [],
            },
            handler=_handle,
        )
    ]
