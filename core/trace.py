"""core.trace：执行轨迹记录。

刷榜要看 trace，答辩也要看，所以每一步工具调用都落一条结构化记录：
    {"t": 0.83, "kind": "tool", "name": "web_search", "args": {...},
     "ok": true, "elapsed_ms": 812, "summary": "bing OK 8条..."}
最后整份轨迹可导出 JSON，交给 Runner 或留在本地对比调优。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class Trace:
    def __init__(self, query: str = "", trace_id: str = "") -> None:
        self.query = query
        self.trace_id = trace_id or f"t{int(time.time() * 1000)}"
        self.started = time.perf_counter()
        self.steps: list[dict[str, Any]] = []
        self.counters = {"tool_calls": 0, "rounds": 0, "tokens_in": 0, "tokens_out": 0}

    def add(self, kind: str, **payload: Any) -> dict:
        step = {
            "t": round(time.perf_counter() - self.started, 3),
            "kind": kind,
            **payload,
        }
        self.steps.append(step)
        return step

    def tool(self, name: str, args: dict, result: Any, elapsed_ms: int) -> dict:
        self.counters["tool_calls"] += 1
        summary = (getattr(result, "content", "") or getattr(result, "error", "") or "")[:160]
        return self.add(
            "tool",
            name=name,
            args=args,
            ok=bool(getattr(result, "ok", False)),
            elapsed_ms=elapsed_ms,
            summary=" ".join(summary.split()),
        )

    def usage(self, usage: dict | None) -> None:
        usage = usage or {}
        self.counters["tokens_in"] += int(usage.get("prompt_tokens") or 0)
        self.counters["tokens_out"] += int(usage.get("completion_tokens") or 0)

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "query": self.query,
            "elapsed_ms": self.elapsed_ms,
            "counters": dict(self.counters),
            "steps": self.steps,
        }

    def save(self, directory: str | Path) -> Path:
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{self.trace_id}.json"
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def summary(self) -> str:
        c = self.counters
        return (
            f"{len(self.steps)} 步 · 工具 {c['tool_calls']} 次 · "
            f"轮次 {c['rounds']} · token {c['tokens_in']}/{c['tokens_out']} · "
            f"{self.elapsed_ms}ms"
        )
