"""core.agent：模型自主决策的 agent loop。

一轮 = 模型思考 → 需要工具就调 → 结果回填 → 再思考，
直到模型不再发工具调用或达到 max_rounds。

工具清单来自 Registry（由配置动态加载），core 不认识任何具体插件。
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import llm
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext

DEFAULT_SYSTEM = """你是一个联网检索助手，可以调用工具查资料后再回答。

规则：
1. 涉及"最新/今天/现在/发布时间"的问题，先调 get_time 确认时间基准。
2. 回答任何事实类问题前都必须先调 web_search，不能只凭记忆作答；需要核对具体页面、数字或原文时，再调 web_fetch 读正文。
3. 如果题目里有图片（消息中会给出图片链接或图片内容），先看清图片再决定检索关键词。
4. 最终答案直接给结论，不要复述工具调用过程，不要编造材料里没有的日期和数字。
5. 不要输出 URL 列表，来源由程序统一附加。"""


def system_prompt(config: dict) -> str:
    custom = (config.get("agent", {}) or {}).get("system_prompt") or ""
    return custom.strip() or DEFAULT_SYSTEM


# 汇总阶段的系统提示：只做抽取，不做推理发挥。
# 多轮对话里模型容易被长上下文带跑，单独一次"读材料抄答案"更稳定。
SYNTH_SYSTEM = """你是检索结果的汇总员。用户会给你题干和已抓到的材料。

要求：
1. 只从材料里抽取答案，逐项覆盖题干问到的每一个字段（数量、日期、编号、名称、学历……）。
2. 材料里同一字段有多个值时，选与题干限定条件最吻合的那个；冲突无法判断时把两种都写出来。
3. 数字、单位、符号大小写、英文全名照抄材料原文。
4. 输出一句话结论，各问项用分号并列，控制在 120 字以内；不写过程、不写链接。
5. 材料确实没有的字段，写「未提及 XXX」，不要凭常识补。"""


def synth_answer(config: dict, query: str, evidence: list[str]) -> str:
    """把收集到的材料压成最终一句答案（温度 0，尽量确定）。"""
    material = "\n\n".join(evidence)[:6000] or "（没有抓到任何材料）"
    messages = [
        {"role": "system", "content": SYNTH_SYSTEM},
        {"role": "user", "content": f"题干：{query}\n\n材料：\n{material}"},
    ]
    reply = llm.chat(config, messages, temperature=0.0, timeout=60.0)
    return (reply.text or "").strip() if reply.ok else ""


def unique_sources(items: list[dict], limit: int = 8) -> list[dict]:
    """按 URL 去重，保留前 limit 条，避免同一页面反复抓取后来源列表刷屏。"""
    merged: list[dict] = []
    seen: set[str] = set()
    for item in items:
        url = item.get("url") or ""
        if not url or url in seen:
            continue
        seen.add(url)
        merged.append(item)
        if len(merged) >= limit:
            break
    return merged


def tool_summary(name: str, result) -> tuple[str, list[dict]]:
    """给前端一行可读的结果摘要，同时收集可展示的来源（标题 + URL）。"""
    data = getattr(result, "data", None) or {}
    content = getattr(result, "content", "") or ""
    if not getattr(result, "ok", False):
        return "失败", []
    if name == "web_search":
        report = data.get("report") or {}
        items = report.get("results") or []
        found = [
            {"title": str(item.get("title") or ""), "url": str(item.get("url") or "")}
            for item in items
            if item.get("url")
        ]
        return f"{len(items)} 条", found
    if name in ("web_fetch", "browser_fetch"):
        page = data.get("page") or {}
        chars = page.get("chars") or len(content)
        found = (
            [{"title": str(page.get("title") or ""), "url": str(page.get("url") or "")}]
            if page.get("url")
            else []
        )
        return f"{chars} 字", found
    return (" ".join(content.split())[:60] or "完成"), []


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
        deadline_s: float | None = None,
        seed: str = "",
    ) -> dict[str, Any]:
        bus = EventBus(on_event)
        trace = trace or Trace(query)
        deadline = time.monotonic() + float(deadline_s) if deadline_s else None
        context = ToolContext(query=query, settings=self.config.get("tools", {}), trace=trace)
        context.images = list(images or [])

        content = query
        if seed:
            content = (
                f"{query}\n\n（预检索提示：以下为搜索服务生成的初步答案，可能有误，请用工具核对后再作答）\n{seed}"
            )
        user_payload = self.registry.run_hook(
            "user_message",
            {"query": query, "images": context.images, "content": content},
        )
        messages: list[dict] = [
            {"role": "system", "content": system_prompt(self.config)},
            {"role": "user", "content": user_payload.get("content", query)},
        ]
        if user_payload.get("images"):
            context.images = user_payload["images"]

        agent_cfg = self.config.get("agent", {}) or {}
        max_rounds = int(agent_cfg.get("max_rounds", 6))
        max_calls = int(agent_cfg.get("max_tool_calls", 12))
        allow = [name for name in (agent_cfg.get("tools") or []) if isinstance(name, str)]
        schemas = [
            item
            for item in self.registry.schemas()
            if not allow or (item.get("function") or {}).get("name") in allow
        ]
        calls_made = 0
        model_used = ""
        own_answer = ""
        evidence: list[str] = [f"[预检索答案]\n{seed}"] if seed else []
        seen_calls: dict[str, str] = {}
        sources: list[dict] = []
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        def absorb(usage: dict | None) -> None:
            for key in usage_total:
                try:
                    usage_total[key] += int((usage or {}).get(key) or 0)
                except (TypeError, ValueError):
                    pass

        for round_no in range(1, max_rounds + 1):
            trace.counters["rounds"] = round_no
            if deadline and time.monotonic() > deadline:
                trace.counters["deadline_hit"] = 1
                bus.emit("round", "skip", "时间预算用完，直接总结")
                break
            remaining = max(5.0, deadline - time.monotonic()) if deadline else None
            bus.emit("round", "running", f"第 {round_no} 轮思考", round=round_no)
            reply = llm.chat(
                self.config,
                messages,
                tools=schemas,
                timeout=min(remaining, 90.0) if remaining else None,
            )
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
                    "sources": unique_sources(sources),
                }

            model_used = reply.model
            trace.usage(reply.usage)
            absorb(reply.usage)

            if not reply.tool_calls:
                own_answer = (reply.text or "").strip()
                bus.emit("answer", "ok", f"{reply.model} · {reply.elapsed_ms}ms")
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": reply.text or "",
                    "tool_calls": reply.tool_calls,
                }
            )

            for call in reply.tool_calls:
                function = call.get("function") or {}
                name = function.get("name", "")
                if calls_made >= max_calls:
                    # 必须给每个 tool_call 回一条消息，否则下一次请求的结构不合法
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "name": name,
                            "content": "SKIPPED：检索次数已达上限，请基于已有信息作答。",
                        }
                    )
                    continue
                raw_args = function.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}

                signature = name + json.dumps(args, ensure_ascii=False, sort_keys=True)
                if signature in seen_calls:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "name": name,
                            "content": "重复调用：结果同上一次，请换关键词或换页面，或直接作答。",
                        }
                    )
                    continue
                bus.emit(
                    "tool",
                    "running",
                    f"{name} {json.dumps(args, ensure_ascii=False)[:120]}",
                    name=name,
                    arguments=args,
                )
                result = self.registry.call(name, args, context)
                calls_made += 1
                seen_calls[signature] = name
                summary, found = tool_summary(name, result)
                if result.ok:
                    sources.extend(found)
                bus.emit(
                    "tool",
                    "ok" if result.ok else "error",
                    (result.content or result.error)[:160],
                    name=name,
                    arguments=args,
                    summary=summary,
                    elapsed_ms=result.elapsed_ms,
                )
                content = result.content if result.ok else f"ERROR: {result.error}"
                if result.ok and name in ("web_search", "web_fetch", "browser_fetch"):
                    label = json.dumps(args, ensure_ascii=False)[:120]
                    evidence.append(f"[{name} {label}]\n{content}")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id", ""),
                        "name": name,
                        "content": content,
                    }
                )

            if calls_made >= max_calls:
                messages.append(
                    {
                        "role": "user",
                        "content": "检索次数已用完，请立刻只输出最终答案：一句话，包含题目问到的每一项。",
                    }
                )

        # 统一汇总：只喂证据、温度 0，避免多轮上下文把结论带偏
        final_text = synth_answer(self.config, query, evidence) if evidence else ""
        if not final_text:
            final_text = own_answer
        ok = bool(final_text)
        bus.emit("answer", "ok" if ok else "error", "证据汇总完成" if ok else "没有可用材料")
        return {
            "ok": ok,
            "query": query,
            "answer": final_text,
            "model": model_used,
            "usage": usage_total,
            "rounds": round_no,
            "trace": trace.to_dict(),
            "events": bus.events,
            "sources": unique_sources(sources),
        }
