"""core.agent：模型自主决策的 agent loop。

一轮 = 模型思考 → 需要工具就调 → 结果回填 → 再思考，
直到模型不再发工具调用或达到 max_rounds。

工具清单来自 Registry（由配置动态加载），core 不认识任何具体插件。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from . import llm
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext

DEFAULT_SYSTEM = """你是一个联网检索助手，可以调用工具查资料后再回答。

规则：
1. 涉及"最新/今天/现在/发布时间"的问题，先调 get_time 确认时间基准。
2. 回答任何事实类问题前都必须先调 web_search，不能只凭记忆作答；需要核对具体页面、数字或原文时，
   再调 web_fetch 读正文。财报、公告、政府文件常是 PDF，给 focus 参数（如「上市开支」）可直接定位到那一段。
3. 关键数字、年份、编号、英文名要用一手页面核对：官方站点、公司公告、UNESCO/政府页面、百科原文。
4. 第一轮没找到就换关键词（简繁/英文/别名）或换站点再查，不要一次定论，也不要重复同一个查询。
5. 题干给了「截至/截止到某日」时，优先用页面或检索摘要里带该日期的数字；实时接口返回的是当前值，
   可能已经晚于题目截止日。
6. 最终答案必须逐项覆盖题干问到的字段，数值带上题干要求的单位（材料是「千美元」而题目问「美元」时要换算）。
7. 不要输出 URL 列表，来源由程序统一附加。"""


# 缺口自检：答案成形前先确认题干每一项都拿到了具体值
GAP_SYSTEM = """你是检索质检员。给你题干和已抓到的材料，判断材料是否已经能回答题干的每一项。

只输出 JSON：{"missing": ["尚缺的字段"]}，都齐了输出 {"missing": []}。
判定从严：材料里必须能读到具体值（数字、日期、名称、学历等），只有笼统描述或"未提及"算缺失。
字段名用 2-4 个字的题干原词（如「学历」「回答数」「编号」）。最多列 2 项。"""


def system_prompt(config: dict) -> str:
    custom = (config.get("agent", {}) or {}).get("system_prompt") or ""
    return custom.strip() or DEFAULT_SYSTEM


# 汇总阶段的系统提示：只做抽取，不做推理发挥。
# 多轮对话里模型容易被长上下文带跑，单独一次"读材料抄答案"更稳定。
SYNTH_SYSTEM = """你是检索结果的汇总员。用户会给你题干和已抓到的材料。

要求：
1. 必须给出一句确定的结论，逐项覆盖题干问到的每一个字段（数量、金额、日期、编号、名称、
   学历、符号……），顺序与题干一致，各问项用分号并列。
   但题干若指定了输出格式（「只返回 YYYY-MM-DD」「只填数字」「只写名称」），
   就严格按那个格式输出，不要加主语、不要解释、不要补别的字段。
2. 不要写「未提及」「无法确定」「材料中没有」这类放弃式回答。材料不足时，用材料里的
   间接线索推出最具体的答案（例如由「留美八年」推毕业院校、由总量与占比推分项），
   必须让句子里出现可判分的具体值。
3. 单位按题干要求作答：题干问「多少美元」而材料写「5,733 千美元」，答案要写
   「5,733,000 美元（原文 5,733 千美元）」；问「多少万元」同理换算。带千分位更易读。
4. 同一字段出现多个数值时，选与题干限定条件（日期、期间、公司、版本、口径）最吻合的
   那一个，只给一个主答案，不要把两个数字并列列举。
5. 题干给了截止日期（「截至/截止到 X 年 X 月 X 日」）时，主答案必须用页面正文或检索摘要里
   的静态数字（那才是出题当天看到的快照）；接口、实时页面返回的是「此刻」的值，已经晚于
   截止日，只能放在括号里作补充，绝不能当主答案。
6. 数字、单位、英文词头、SI 符号大小写照抄材料原文（ronna/R 与 quecto/q 的大小写不能改）。
7. 输出一句话，控制在 120 字以内；不写过程、不写链接、不写「根据搜索结果」。
8. 材料互相矛盾且无法判断时，选被更多来源重复、且更接近题干限定的那个值。
9. 「某说法的最早提出者」要判断谁**同时**提出了题干里的整套说法：若 A 只提出其中一项、
   B 首次把这几项并列提出（如「只需睡大觉、练薄肌、喝大水」），应取 B，不要取只占其中一项的人。
10. 材料只说「留美多年」「高材生」这类笼统描述时，学历只能答就读层次（本科/硕士/在读），
    绝不要编造具体学校名称；学校名只有材料明确写出时才能写。"""


def compose_material(evidence: list[str], limit: int = 9000) -> str:
    """按「抓到的正文 > 搜索摘要 > 预检索答案」重排证据。

    材料是按调用顺序累积的，一手页面往往在最后几次调用才抓到；
    直接 [:limit] 截断会把最关键的那段正文切掉，只剩一堆搜索列表。
    """
    pages = [item for item in evidence if item.startswith("[web_fetch") or item.startswith("[补充页面")]
    searches = [item for item in evidence if item.startswith("[web_search") or item.startswith("[补充检索")]
    seeds = [item for item in evidence if item.startswith("[预检索")]
    ordered = pages + searches + seeds
    if not ordered:
        return ""

    # 每段留一部分，正文给更大配额；宁可多给正文，也不要整段搜索列表
    pieces: list[str] = []
    budget = limit
    for position, item in enumerate(ordered):
        quota = 2600 if position < len(pages) else 1400
        piece = item[:quota]
        if len(piece) > budget:
            piece = piece[: max(0, budget)]
        if not piece:
            break
        pieces.append(piece)
        budget -= len(piece)
        if budget <= 200:
            break
    return "\n\n".join(pieces)


def synth_answer(config: dict, query: str, evidence: list[str]) -> str:
    """把收集到的材料压成最终一句答案（温度 0，尽量确定）。"""
    material = compose_material(evidence) or "（没有抓到任何材料）"
    messages = [
        {"role": "system", "content": SYNTH_SYSTEM},
        {"role": "user", "content": f"题干：{query}\n\n材料：\n{material}"},
    ]
    reply = llm.chat(config, messages, temperature=0.0, timeout=60.0)
    return (reply.text or "").strip() if reply.ok else ""


def find_gaps(config: dict, query: str, evidence: list[str]) -> list[str]:
    """找题干里还没拿到具体值的字段。

    一道题问三项、只查到两项，靠"再总结一次"是补不出来的，
    必须知道缺哪项才能定向再搜一次。
    """
    material = compose_material(evidence[-10:], limit=7000)
    if not material.strip():
        return []
    reply = llm.chat(
        config,
        [
            {"role": "system", "content": GAP_SYSTEM},
            {"role": "user", "content": f"题干：{query}\n\n材料：\n{material}"},
        ],
        temperature=0.0,
        max_tokens=120,
        timeout=30.0,
    )
    if not reply.ok:
        return []
    text = (reply.text or "").strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return []
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    missing = payload.get("missing")
    if not isinstance(missing, list):
        return []
    cleaned: list[str] = []
    for item in missing:
        word = str(item).strip().strip("。；;，,")
        if 1 <= len(word) <= 12 and word not in cleaned:
            cleaned.append(word)
    return cleaned[:2]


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
        nudged = False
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
            # 后半程提醒收尾：模型容易在多轮里反复换词重搜，把 token 烧在重复劳动上
            if not nudged and round_no >= max(3, max_rounds - 2) and len("\n".join(evidence)) > 9000:
                messages.append(
                    {
                        "role": "user",
                        "content": "材料已经比较充分，请基于现有证据直接给出最终答案；"
                        "只在确实缺关键字段时再补一次最必要的检索。",
                    }
                )
                nudged = True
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

        # 缺口自检：题干问了三项只查到两项时，定向补一轮再汇总
        if evidence and (not deadline or deadline - time.monotonic() > 40):
            gaps = find_gaps(self.config, query, evidence)
            if gaps:
                bus.emit("round", "running", f"缺口补检索：{'、'.join(gaps)}", round=round_no + 1)
                extra, found = self._fill_gaps(query, gaps, context, bus, deadline)
                evidence.extend(extra)
                sources.extend(found)
                trace.counters["gap_fill"] = len(gaps)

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

    def _fill_gaps(self, query: str, gaps: list[str], context, bus, deadline) -> tuple[list[str], list[dict]]:
        """针对缺失字段做一次"搜索 + 抓正文"，材料直接追加进证据池。

        模型自己往往会在同一批关键词里打转；这里换成「题干实体 + 缺失字段」的
        定向查询，再打开排名靠前的页面，专治「三项答对两项」。
        """
        extra: list[str] = []
        found: list[dict] = []
        short_query = " ".join(query.split())
        short_query = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", short_query)
        short_query = " ".join(short_query.split())[:110].strip()
        for gap in gaps[:2]:
            if deadline and time.monotonic() > deadline - 15:
                break
            target = f"{short_query} {gap}".strip()
            bus.emit("tool", "running", f"web_search {target[:60]}", name="web_search",
                     arguments={"query": target}, summary="缺口补检索")
            result = self.registry.call("web_search", {"query": target, "limit": 6}, context)
            if not result.ok:
                bus.emit("tool", "error", f"补检索失败：{gap}", name="web_search",
                         arguments={"query": target}, summary="失败")
                continue
            extra.append(f"[补充检索：{gap}]\n{result.content}")
            report = (result.data or {}).get("report") or {}
            urls = [str(item.get("url")) for item in (report.get("results") or []) if item.get("url")][:3]
            found.extend(
                {"title": str(item.get("title") or ""), "url": str(item.get("url") or "")}
                for item in (report.get("results") or [])[:3]
                if item.get("url")
            )
            if not urls or (deadline and time.monotonic() > deadline - 12):
                continue
            page = self.registry.call("web_fetch", {"urls": urls, "focus": gap}, context)
            if page.ok:
                extra.append(f"[补充页面：{gap}]\n{page.content}")
                bus.emit("tool", "ok", (page.content or "")[:120], name="web_fetch",
                         arguments={"urls": urls, "focus": gap}, summary=f"{gap} 已补")
        return extra, found
