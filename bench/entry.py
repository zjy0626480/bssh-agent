"""bench/entry.py — 刷榜用外包装（不改 Agent 本体）。

Runner 要的是：一个能独立答题的命令行程序 + 一份 JSON 结果 + 执行轨迹。
所以这里只做三件事：读题 → 调 index → 输出 JSON。

用法：
    python bench/entry.py "Python 3.13 是什么时候发布的？"
    python bench/entry.py --stdin < question.txt
    python bench/entry.py "题干（含 https://x.com/a.png 图片链接）" --json --out result.json
    python bench/entry.py "问题" --agent            # 用模型自主决策的 loop

输出（stdout，纯 JSON）：
    {"id": "...", "question": "...", "answer": "...", "ok": true,
     "sources": [...], "images": [...], "usage": {...},
     "elapsed_ms": 3120, "trace": {"steps": [...]}}
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import index  # noqa: E402


def build_payload(question: str, result: dict, task_id: str = "") -> dict:
    """把研究结果压成 Runner 需要的结构（与具体模型/插件解耦，便于单测）。"""
    answer = result.get("answer") or {}
    text = answer.get("text", "") or ""
    return {
        "id": task_id or result.get("trace", {}).get("trace_id", ""),
        "question": question,
        "ok": bool(result.get("ok")) and bool(answer.get("ok")),
        "short_answer": index.extract_short_answer(text),
        "answer": text,
        "sources": [
            {"title": item.get("title", ""), "url": item.get("url", "")}
            for item in (result.get("sources") or [])
        ],
        "images": result.get("images") or [],
        "images_dropped": (result.get("answer") or {}).get("images_dropped", False),
        "model": answer.get("model", ""),
        "usage": answer.get("usage") or {},
        "elapsed_ms": result.get("elapsed_ms", 0),
        "budget": result.get("budget") or {},
        "error": answer.get("error", "") if not answer.get("ok") else "",
        "trace": result.get("trace") or {},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WebSearchBench 接入包装")
    parser.add_argument("question", nargs="?", help="题目（可包含图片链接）")
    parser.add_argument("--stdin", action="store_true", help="从标准输入读题")
    parser.add_argument("--agent", action="store_true", help="用模型自主决策的 agent loop")
    parser.add_argument("--id", default="", help="题目 id，原样回填到结果里")
    parser.add_argument("--limit", type=int, default=None, help="检索条数")
    parser.add_argument("--deadline", type=float, default=None, help="单题总预算（秒），默认取配置 budget.deadline_s")
    parser.add_argument("--json", action="store_true", help="只输出 JSON（默认行为）")
    parser.add_argument("--out", default="", help="同时把结果写到文件")
    args = parser.parse_args(argv)

    question = args.question or ""
    if args.stdin:
        question = sys.stdin.read().strip()
    if not question:
        print(json.dumps({"ok": False, "error": "没有题目"}, ensure_ascii=False))
        return 2

    started = time.perf_counter()
    config = index.load_config()

    if args.agent:
        agent = index.Agent(config, index.build_registry(config))
        raw = agent.ask(question)
        result = {
            "ok": raw.get("ok"),
            "answer": {"ok": raw.get("ok"), "text": raw.get("answer", ""), "model": raw.get("model", "")},
            "search": {},
            "sources": [],
            "images": [],
            "trace": raw.get("trace") or {},
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    else:
        result = index.run_research(
            question,
            limit=args.limit,
            config=config,
            save_trace=True,
            deadline_s=args.deadline,
        )

    payload = build_payload(question, result, args.id)
    text = json.dumps(payload, ensure_ascii=False)

    if args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
