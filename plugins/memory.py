"""memory 插件：让 Agent 记住做过的事，并靠 Yes/No 反馈自我改进。

存储：一行一条 JSON（JSONL），默认 `.bssh/../var/memory.jsonl`，路径来自配置。

三类记录：
  run        每回答完一题写一条（问题、耗时、来源数、是否成功）
  feedback   用户 Yes/No 反馈 + 备注，权重最高
  note       主动记下的经验（哪个站好用、哪类题该换关键词）

召回：按字符二元组 + 英文词的重合度打分，取前 k 条注入 answer 的提示词。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from core import config as cfg
from core.types import ToolResult, ToolSpec

NAME = "memory"
_SETTINGS: dict = {"path": "var/memory.jsonl", "recall": 3}


def setup(settings: dict) -> None:
    if settings:
        _SETTINGS.update(settings)


def _store_path() -> Path:
    path = cfg.resolve(_SETTINGS.get("path", "var/memory.jsonl"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_all(limit: int = 500) -> list[dict]:
    path = _store_path()
    if not path.exists():
        return []
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records[-limit:]


def add(kind: str, **fields) -> dict:
    record = {"ts": int(time.time()), "kind": kind, **fields}
    with _store_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def _tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens = {w for w in re.findall(r"[a-z][a-z0-9.\-]{1,}", lowered) if len(w) > 1}
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _age_days(ts) -> float:
    try:
        return max(0.0, (time.time() - float(ts)) / 86400.0)
    except (TypeError, ValueError):
        return 365.0


def _decay(days: float, half_life: float = 60.0) -> float:
    """指数衰减：60 天前的经验权重减半，避免老记录一直占位。"""
    return 0.5 ** (days / half_life)


def recall(query: str, k: int | None = None) -> list[str]:
    """召回与当前问题最相关的历史经验，返回可直接拼进提示词的短句。

    打分 = 词重合度 × 类型权重 × 时间衰减；同一问题只保留最高分那条，
    重合太弱（只擦到一两个二字词）直接丢弃，防止"票房"匹配到"票"这类噪声。
    """
    k = int(k or _SETTINGS.get("recall", 3))
    query_tokens = _tokens(query)
    if not query_tokens:
        return []

    scored: list[tuple[float, dict]] = []
    for record in load_all():
        text = " ".join(str(record.get(key, "")) for key in ("query", "note"))
        overlap = len(query_tokens & _tokens(text))
        if not overlap:
            continue
        if overlap < 2 and len(query_tokens) > 4:
            continue
        weight = {"feedback": 3.0, "note": 2.0, "run": 0.6}.get(record.get("kind", ""), 1.0)
        if record.get("verdict") == "no":
            weight += 1.5  # 踩过的坑最值得提醒
        elif record.get("verdict") == "yes":
            weight += 0.5
        scored.append((overlap * weight * _decay(_age_days(record.get("ts"))), record))

    scored.sort(key=lambda item: item[0], reverse=True)

    lines: list[str] = []
    seen: set[str] = set()
    for _score, record in scored:
        dedup = (record.get("query") or "")[:40]
        if dedup and dedup in seen:
            continue
        if dedup:
            seen.add(dedup)
        verdict = record.get("verdict")
        prefix = {"yes": "上次同类问题用户认可：", "no": "上次同类问题用户不满意："}.get(verdict, "")
        note = record.get("note") or ""
        if record.get("kind") == "run":
            outline = (
                f"问过「{record.get('query', '')}」，用 {record.get('backends', '')} 检索，"
                f"{record.get('elapsed_ms', 0)}ms，来源 {record.get('sources', 0)} 条"
            )
            if record.get("ok"):
                lines.append(outline)
            continue
        lines.append(f"{prefix}{note or record.get('query', '')}")
        if len(lines) >= k:
            break
    return [line for line in lines if line.strip()]


def feedback(query: str, verdict: str, note: str = "") -> dict:
    verdict = "yes" if str(verdict).lower() in ("yes", "y", "1", "true", "对", "好") else "no"
    return add("feedback", query=query, verdict=verdict, note=note)


# ---------- 钩子 ----------

def _hook_before_answer(payload: dict) -> dict:
    memories = recall(payload.get("query", ""))
    payload["memories"] = list(dict.fromkeys((payload.get("memories") or []) + memories))
    return payload


def _hook_after_answer(payload: dict) -> dict:
    answer = payload.get("answer") or {}
    report = payload.get("report") or {}
    add(
        "run",
        query=payload.get("query", ""),
        ok=bool(answer.get("ok")),
        model=answer.get("model", ""),
        elapsed_ms=answer.get("elapsed_ms", 0),
        sources=len(payload.get("digest") or []),
        backends="/".join((report.get("backends") or {}).keys()),
        hits=len(report.get("results") or []),
    )
    return payload


HOOKS = {"before_answer": _hook_before_answer, "after_answer": _hook_after_answer}


# ---------- 工具 ----------

def _handle_recall(args: dict, ctx) -> ToolResult:
    query = args.get("query") or ctx.query
    lines = recall(query, args.get("k"))
    if not lines:
        return ToolResult(ok=True, content="没有相关历史经验")
    return ToolResult(ok=True, content="\n".join(f"- {line}" for line in lines), data={"memories": lines})


def _handle_write(args: dict, ctx) -> ToolResult:
    note = (args.get("note") or "").strip()
    if not note:
        return ToolResult(ok=False, error="note 不能为空")
    record = add("note", query=ctx.query, note=note, verdict=args.get("verdict", ""))
    return ToolResult(ok=True, content=f"已记住：{note}", data={"record": record})


def _handle_feedback(args: dict, ctx) -> ToolResult:
    query = args.get("query") or ctx.query
    note = args.get("note", "")
    record = feedback(query, args.get("verdict", "no"), note)
    return ToolResult(ok=True, content=f"已记录反馈：{record['verdict']}", data={"record": record})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="memory_recall",
            description="检索历史经验（问过什么、哪个后端好用、用户是否满意）。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要召回的主题，默认当前问题"},
                    "k": {"type": "integer", "description": "返回条数，默认 3"},
                },
                "required": [],
            },
            handler=_handle_recall,
        ),
        ToolSpec(
            name="memory_write",
            description="把一条经验写进长期记忆，例如某个网站需要登录、某类题该换关键词。",
            parameters={
                "type": "object",
                "properties": {
                    "note": {"type": "string", "description": "要记住的经验"},
                    "verdict": {"type": "string", "description": "可选 yes/no，表示这条经验是否有效"},
                },
                "required": ["note"],
            },
            handler=_handle_write,
        ),
        ToolSpec(
            name="memory_feedback",
            description="记录用户对本次答案的 Yes/No 反馈，用于后续自我修正。",
            parameters={
                "type": "object",
                "properties": {
                    "verdict": {"type": "string", "description": "yes 或 no"},
                    "query": {"type": "string", "description": "对应问题"},
                    "note": {"type": "string", "description": "为什么不行/哪里好"},
                },
                "required": ["verdict"],
            },
            handler=_handle_feedback,
        ),
    ]
