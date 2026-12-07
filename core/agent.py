"""core.agent：模型自主决策的 agent loop。

一轮 = 模型思考 → 需要工具就调 → 结果回填 → 再思考，
直到模型不再发工具调用或达到 max_rounds。

工具清单来自 Registry（由配置动态加载），core 不认识任何具体插件。
"""

from __future__ import annotations

import json
from typing import Any

from . import llm
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext

DEFAULT_SYSTEM = """你是一个联网检索助手，可以调用工具查资料后再回答。

规则：
1. 涉及"最新/今天/现在/发布时间"的问题，先调 get_time 确认时间基准。
2. 信息不足就调 web_search；摘要不足以回答时，再调 web_fetch 读正文。
3. 如果题目里有图片（消息中会给出图片链接或图片内容），先看清图片再决定检索关键词。
4. 最终答案直接给结论，不要复述工具调用过程，不要编造材料里没有的日期和数字。
5. 不要输出 URL 列表，来源由程序统一附加。"""


def system_prompt(config: dict) -> str:
    custom = (config.get("agent", {}) or {}).get("system_prompt") or ""
    return custom.strip() or DEFAULT_SYSTEM


class Agent:
    def __init__(self, config: dict, registry: Registry) -> None:
        self.config = config
        self.registry = registry

    def ask(
        self,
        query: str,
        images: list[str] | None = None,
        on_event=None,
        trace: Trace | None = None,
    ) -> dict[str, Any]:
        bus = EventBus(on_event)
        trace = trace or Trace(query)
        context = ToolContext(query=query, settings=self.config.get("tools", {}), trace=trace)
        context.images = list(images or [])

        user_payload = self.registry.run_hook(
            "user_message",
            {"query": query, "images": context.images, "content": query},
        )
        messages: list[dict] = [
            {"role": "system", "content": system_prompt(self.config)},
            {"role": "user", "content": user_payload.get("content", query)},
        ]
        if user_payload.get("images"):
            context.images = user_payload["images"]

        max_rounds = int((self.config.get("agent", {}) or {}).get("max_rounds", 6))
        max_calls = int((self.config.get("agent", {}) or {}).get("max_tool_calls", 12))
        calls_made = 0
        model_used = ""

        for round_no in range(1, max_rounds + 1):
            trace.counters["rounds"] = round_no
            bus.emit("round", "running", f"第 {round_no} 轮思考")
            reply = llm.chat(self.config, messages, tools=self.registry.schemas())
            if not reply.ok:
                bus.emit("answer", "error", reply.error or "模型不可用")
                return {
                    "ok": False,
                    "query": query,
                    "answer": "",
                    "error": reply.error,
                    "trace": trace.to_dict(),
                    "events": bus.events,
                    "rounds": round_no,
                }

            model_used = reply.model
            trace.usage(reply.usage)

            if not reply.tool_calls:
                bus.emit("answer", "ok", f"{reply.model} · {reply.elapsed_ms}ms")
                return {
                    "ok": True,
                    "query": query,
                    "answer": reply.text,
                    "model": reply.model,
                    "usage": reply.usage,
                    "rounds": round_no,
                    "trace": trace.to_dict(),
                    "events": bus.events,
                }

            messages.append(
                {
                    "role": "assistant",
                    "content": reply.text or "",
                    "tool_calls": reply.tool_calls,
                }
            )

            for call in reply.tool_calls:
                if calls_made >= max_calls:
                    break
                function = call.get("function") or {}
                name = function.get("name", "")
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}

                bus.emit("tool", "running", f"{name} {json.dumps(args, ensure_ascii=False)[:120]}")
                result = self.registry.call(name, args, context)
                calls_made += 1
                bus.emit(
                    "tool",
                    "ok" if result.ok else "error",
                    (result.content or result.error)[:160],
                    name=name,
                    elapsed_ms=result.elapsed_ms,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "name": name,
                        "content": result.content if result.ok else f"ERROR: {result.error}",
                    }
                )

        # 轮次耗尽：把当前掌握的信息交给模型做最后一次总结
        messages.append(
            {"role": "user", "content": "工具调用轮次已用完，请基于现有信息直接给出最终答案。"}
        )
        final = llm.chat(self.config, messages)
        trace.usage(final.usage)
        bus.emit("answer", "ok" if final.ok else "error", final.error or "达到最大轮次")
        return {
            "ok": final.ok,
            "query": query,
            "answer": final.text,
            "model": model_used or final.model,
            "rounds": max_rounds,
            "trace": trace.to_dict(),
            "events": bus.events,
        }
