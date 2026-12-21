"""core.pipeline：固定研究链（演示 / 刷榜走这条，稳定且省 token）。

    get_time → web_search → web_fetch → 大模型整理 → 来源

与 core.agent 的区别：编排写死，模型不参与"调哪个工具"的决策，
但同样通过 Registry 调工具，所以插件换实现、加插件都不需要改这里。
"""

from __future__ import annotations

import re
import time
from typing import Any

from . import config as cfg
from . import llm
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext

ANSWER_SYSTEM_PROMPT = """你是一个联网搜索助手。每次会给你：当前时间、多个搜索引擎融合后的检索结果、以及若干网页正文节选（可能还有题目图片）。

请直接回答用户的问题，输出 Markdown，遵守：
1. 第一句必须是直接结论：一句话说清答案，尽量不超过 60 字，含关键实体/数字/日期。然后空一行再展开细节。不要以"根据搜索结果""我搜索了"开头。
2. 需要展开时用 2-4 个小标题或分点，简洁具体，全文控制在 500 字以内。
3. 只能用给定材料里的事实，不要编造日期、数字、人名。材料只覆盖了问题的一部分时，先把拿到的部分答清楚，
   再说明还缺哪一项；不要把整道题答成"现有资料未提及"。
4. 题目问金额/数量时，单位按题目口径换算（材料用「千/万/百万 + 单位」、题目问基础单位，就折算成完整数字）。
5. 不要输出 URL 列表，来源由程序统一附加，你在正文里不要写链接。
6. 如果题目含图片，先描述图片里的关键信息，再结合检索结果作答。
7. 不要使用 emoji。"""


# ---------- 文本整理 ----------

def _source_key(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def collect_sources(report: dict, page: dict | None, limit: int = 4) -> list[dict]:
    sources: list[dict] = []
    seen: set[str] = set()
    if page and page.get("ok"):
        key = _source_key(page.get("url", ""))
        if key:
            seen.add(key)
        sources.append({"title": page.get("title") or page.get("url", ""), "url": page.get("url", ""), "kind": "正文"})

    for item in report.get("results") or []:
        url = item.get("url", "")
        key = _source_key(url)
        if not key or key in seen:
            continue
        seen.add(key)
        sources.append({"title": item.get("title", ""), "url": url, "kind": "/".join(item.get("sources", []))})
        if len(sources) >= limit:
            break
    return sources[:limit]


def _query_tokens(query: str) -> set[str]:
    tokens = {w for w in re.findall(r"[a-zA-Z][a-zA-Z0-9.\-]{1,}", query.lower()) if len(w) > 1}
    for run in re.findall(r"[\u4e00-\u9fff]+", query):
        tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens


def _first_sentences(text: str, count: int = 2, limit: int = 260) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    parts = re.split(r"(?<=[。！？.!?])\s*", text)
    return " ".join(p for p in parts[:count] if p)[:limit]


_MD_MARK = re.compile(r"[*_`]+")
_CONCLUSION_HEAD = re.compile(r"^\s*(?:结论|答案|简答|答)\s*[:：]\s*")
_PROCESS_HEAD = re.compile(r"^\s*(?:根据|据|依据|按照)[^，。；]{0,24}?(?:结果|资料|材料|信息|报道)?\s*[，,]\s*")
_SENTENCE_END = re.compile(r"(?<=[。！？!?])")


def extract_short_answer(text: str, limit: int = 120) -> str:
    """从长篇答案里抠出"可被机器判分"的一句结论。

    刷榜通常拿答案做字符串/实体比对，整段自然语言会判错，所以单独给一个短字段。
    规则抽取，不额外调模型，避免多花 token 和引入格式风险。
    """
    raw = (text or "").strip()
    if not raw:
        return ""

    # 本地摘要兜底时正文是"时间基准 / 检索 / 摘录"多行流水，优先取摘录那句
    excerpt_match = re.search(r"^摘录[:：]\s*(.+)$", raw, re.MULTILINE)
    if excerpt_match:
        raw = excerpt_match.group(1).strip()

    # 第一段（空行分隔）承载结论；若模型没分段，就取前两行
    blocks = [block.strip() for block in re.split(r"\n\s*\n", raw) if block.strip()]
    first = blocks[0] if blocks else raw
    first = " ".join(first.splitlines()[:2])
    first = _MD_MARK.sub("", first).replace("`", "")
    first = _CONCLUSION_HEAD.sub("", first)
    first = _PROCESS_HEAD.sub("", first)
    # 判分只比实体和数值：来源链接、出处括号是噪声，还会把 120 字预算吃掉
    first = re.sub(r"[（(]\s*(?:来源|资料来源|数据来源|出处)\s*[:：][^)）]*[)）]", "", first)
    first = re.sub(r"https?://\S+", "", first)
    # 去掉链接后留下的空括号，如「（见 、 ）」
    first = re.sub(r"[（(]\s*(?:见|参见|详见)?\s*[、，,;；/\s]*[)）]", "", first)
    first = " ".join(first.split())
    if not first:
        return ""

    # 判分只认一个值：把「接口实时显示…」「另据…」这类补充分句去掉，
    # 并列两个数字会让比对逻辑直接判错（曾因此丢掉快照题）。
    if len(re.split(r"[；;]", first)) > 1:
        kept = [
            part
            for part in re.split(r"([；;])", first)
            if part in ("；", ";")
            or not re.search(r"接口|实时|另据|另有|此外|备注|注[:：]", part)
        ]
        joined = "".join(kept).strip("；; ，,")
        if joined:
            first = joined

    # 太长就退到第一句，仍超长则硬截断
    if len(first) > limit:
        sentences = [part for part in _SENTENCE_END.split(first) if part.strip()]
        if sentences and len(sentences[0]) <= limit:
            first = sentences[0]
    return first[:limit].strip().rstrip("，,、；;：:")


def best_excerpt(text: str, query: str, limit: int = 260) -> str:
    """挑一条信息量最大的句子：优先带日期/发布字样，避开页头噪声。"""
    sentences = [" ".join(s.split()) for s in re.split(r"(?<=[。！？!?])\s*|\n+", text)]
    sentences = [s for s in sentences if 15 <= len(s) <= 400]
    if not sentences:
        return _first_sentences(text, limit=limit)

    tokens = _query_tokens(query)
    date_pattern = re.compile(
        r"(?:19|20)\d{2}\s*年|(?:19|20)\d{2}[-/.]\d{1,2}"
        r"|\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\b",
        re.IGNORECASE,
    )
    noise = ("作者", "浏览量", "版权", "登录", "广告", "责任编辑")
    best, best_score = "", -1.0
    for index, sentence in enumerate(sentences):
        score = 0.0
        if date_pattern.search(sentence):
            score += 3.0
        if re.search(r"发布|上线|released|release date", sentence, re.IGNORECASE):
            score += 2.0
        score += 0.5 * sum(1 for t in tokens if t in sentence.lower())
        if any(w in sentence for w in noise):
            score -= 3.0
        score -= index * 0.01
        if score > best_score:
            best, best_score = sentence, score
    return (best or sentences[0])[:limit]


def build_digest(time_info: dict, report: dict, page: dict | None, query: str = "") -> list[str]:
    """不依赖大模型也能读的要点，模型不可用时兜底。"""
    lines: list[str] = []
    if time_info.get("ok"):
        lines.append(f"时间基准：{time_info.get('text')}（{time_info.get('timezone')}）")
    if report.get("ok"):
        lines.append(
            f"检索：{len(report.get('results') or [])} 条去重结果，耗时 {report.get('elapsed_ms')} ms"
        )
        for index, item in enumerate((report.get("results") or [])[:3], 1):
            lines.append(f"{index}. {item.get('title', '')}（{'/'.join(item.get('sources', []))}）")
    else:
        lines.append("检索失败，没有可用的结果。")
    if page and page.get("ok"):
        if page.get("title"):
            lines.append(f"正文：{page['title']}，{page.get('chars')} 字，{page.get('elapsed_ms')} ms")
        excerpt = best_excerpt(page.get("text", ""), query)
        if excerpt:
            lines.append(f"摘录：{excerpt}")
    elif page:
        lines.append(f"抓取失败：{page.get('error', '未知错误')}")
    return lines


def _format_material(query: str, time_info: dict, report: dict, page: dict | None, memories: list[str]) -> str:
    lines = [f"当前时间：{time_info.get('text', '未知')}（{time_info.get('timezone', '')}）"]
    if memories:
        lines.append("\n历史经验（来自记忆插件，仅供参考，需与检索结果交叉验证）：")
        lines.extend(f"- {m}" for m in memories)
    lines.append(f"\n用户问题：{query}")

    if report.get("ok"):
        lines.append("\n检索结果（按融合相关度排序）：")
        for index, item in enumerate(report.get("results") or [], 1):
            snippet = " ".join((item.get("snippet") or "").split())[:220]
            lines.append(f"{index}. {item.get('title', '')}\n   摘要：{snippet}\n   来源站：{item.get('url', '')}")
    else:
        lines.append("\n检索结果：无（搜索后端全部失败）")

    if page and page.get("ok"):
        text = " ".join((page.get("text") or "").split())[:3000]
        lines.append(f"\n网页正文（{page.get('title') or page.get('url')}）：\n{text}")
    else:
        lines.append("\n网页正文：无（抓取失败），请只依据检索摘要作答，并说明证据有限。")

    lines.append("\n请回答用户问题。")
    return "\n".join(lines)


# ---------- 主流程 ----------

def _left(deadline: float) -> float:
    """离总预算还剩多少秒；负数表示已超时。"""
    return deadline - time.monotonic()


def build_answer(
    query: str,
    time_info: dict,
    report: dict,
    page: dict | None,
    images: list[str] | None = None,
    config: dict | None = None,
    registry: Registry | None = None,
    memories: list[str] | None = None,
    llm_timeout: float | None = None,
) -> dict[str, Any]:
    """把工具结果交给大模型整理成答案；失败返回 ok=False，由调用方退回摘要。

    多模态与记忆都通过插件钩子参与，core 不知道它们的存在：
      extract_images  从题干里抽图片链接
      before_answer   召回历史经验（memories）
      answer_content  把文字 + 图片拼成模型能吃的 content
    """
    config = config or cfg.load()
    registry = registry or Registry(config).load_plugins()
    images = list(images or [])
    if not images:
        images = registry.run_hook("extract_images", {"query": query, "images": []}).get("images") or []

    if memories is None:
        payload = registry.run_hook(
            "before_answer",
            {"query": query, "time": time_info, "report": report, "page": page, "memories": [], "images": images},
        )
        memories = payload.get("memories") or []

    material = _format_material(query, time_info, report, page, memories)
    content = registry.run_hook("answer_content", {"content": material, "images": images, "query": query}).get("content", material)
    reply = llm.chat(
        config,
        [{"role": "system", "content": ANSWER_SYSTEM_PROMPT}, {"role": "user", "content": content}],
        timeout=llm_timeout,
    )

    # 模型不支持图片时（例如纯文本模型收到 image_url），退回纯文字再试一次
    images_dropped = False
    if not reply.ok and images:
        text_only = registry.run_hook("answer_content", {"content": material, "images": [], "query": query}).get(
            "content", material
        )
        retry = llm.chat(
            config,
            [{"role": "system", "content": ANSWER_SYSTEM_PROMPT}, {"role": "user", "content": text_only}],
            timeout=llm_timeout,
        )
        if retry.ok:
            reply = retry
            images_dropped = True

    return {
        "ok": reply.ok,
        "text": reply.text,
        "model": reply.model,
        "elapsed_ms": reply.elapsed_ms,
        "usage": reply.usage,
        "error": "" if reply.ok else reply.error,
        "images": images,
        "images_dropped": images_dropped,
        "material": material,
    }


def run_research(
    query: str,
    on_event=None,
    limit: int | None = None,
    backends=None,
    max_chars: int | None = None,
    timezone_name: str = "Asia/Shanghai",
    timeout: float | None = None,
    images: list[str] | None = None,
    config: dict | None = None,
    registry: Registry | None = None,
    save_trace: bool = False,
    deadline_s: float | None = None,
) -> dict[str, Any]:
    config = config or cfg.load()
    registry = registry or Registry(config).load_plugins()
    bus = EventBus(on_event)
    trace = Trace(query)
    tools = config.get("tools", {})

    # 总预算：刷榜有单题时限，跑飞了宁可交半成品也不能超时判负
    budget = float(deadline_s or cfg.get(config, "budget.deadline_s", 150) or 150)
    deadline = time.monotonic() + budget
    trimmed: list[str] = []

    search_cfg = tools.get("web_search", {})
    fetch_cfg = tools.get("web_fetch", {})
    limit = int(limit or search_cfg.get("limit", 5))
    max_chars = int(max_chars or fetch_cfg.get("max_chars", 3000))
    timeout = float(timeout or search_cfg.get("timeout", 12))

    images = list(images or [])
    if not images:
        extracted = registry.run_hook("extract_images", {"query": query, "images": []})
        images = extracted.get("images") or []
        if images:
            bus.emit("image", "ok", f"题目含 {len(images)} 张图片", count=len(images))

    ctx = ToolContext(query=query, settings=tools, trace=trace, images=images)

    bus.emit("time", "running", "读取当前时间")
    time_result = registry.call("get_time", {"timezone": timezone_name}, ctx)
    time_info = dict(time_result.data) if time_result.ok else {"ok": False, "error": time_result.error}
    time_info.setdefault("ok", time_result.ok)
    bus.emit("time", "ok" if time_result.ok else "error", time_info.get("text") or time_info.get("error", ""))

    bus.emit("search", "running", f"多后端检索：{query}")
    if _left(deadline) < 3:
        report = {"ok": False, "error": "时间预算不足，跳过检索", "results": [], "backends": {}}
        bus.emit("search", "skip", "时间预算不足")
        trimmed.append("search")
    else:
        search_result = registry.call(
            "web_search",
            {
                "query": query,
                "limit": limit,
                "backends": backends,
                "timeout": min(timeout, max(2.0, _left(deadline) * 0.45)),
            },
            ctx,
        )
        report = dict(search_result.data.get("report") or {})
        if report.get("ok"):
            bus.emit("search", "ok", report.get("engine") or f"{len(report.get('results') or [])} 条结果")
        else:
            bus.emit("search", "error", "；".join(search_result.data.get("errors") or ["没有结果"]))

    page: dict | None = None
    if not report.get("ok"):
        bus.emit("fetch", "skip", "没有可抓取的结果")
    elif _left(deadline) < 4:
        bus.emit("fetch", "skip", "时间预算不足")
        trimmed.append("fetch")
    else:
        candidates = [item["url"] for item in (report.get("results") or [])[:3] if item.get("url")]
        bus.emit("fetch", "running", f"并行试抓 {len(candidates)} 条候选")
        fetch_result = registry.call(
            "web_fetch",
            {
                "urls": candidates,
                "max_chars": max_chars,
                # 抓取是"够用就走"，不必给到 18s：单条给太多，一旦全部失败就白等
                "timeout": min(float(fetch_cfg.get("timeout", 12)), max(6.0, _left(deadline) * 0.5)),
                "tries": fetch_cfg.get("tries", 3),
            },
            ctx,
        )
        page = dict(fetch_result.data.get("page") or {}) if fetch_result.ok else {"ok": False, "error": fetch_result.error}
        for attempt in page.get("attempts", []):
            if attempt.get("picked"):
                bus.emit("fetch-attempt", "ok", f"{attempt['url']} · {attempt.get('chars')} 字", url=attempt["url"], http_status=attempt.get("status"))
            elif attempt.get("ok"):
                bus.emit("fetch-attempt", "spare", f"{attempt['url']} · {attempt.get('chars')} 字", url=attempt["url"], http_status=attempt.get("status"))
            else:
                bus.emit("fetch-attempt", "fail", f"{attempt['url']} · {attempt.get('status') or attempt.get('error')}", url=attempt["url"], http_status=attempt.get("status"))
        if page.get("ok"):
            bus.emit("fetch", "ok", f"{page.get('title') or '(无标题)'} · {page.get('chars')} 字 · 第 {page.get('tried', 1)} 条")
        else:
            bus.emit("fetch", "error", page.get("error", "抓取失败"))

    digest = build_digest(time_info, report, page, query)
    left = _left(deadline)
    if left < 6:
        # 预算见底：不调模型，直接把本地摘要当答案，保证有东西可交
        answer = {
            "ok": False,
            "text": "\n".join(digest),
            "model": "",
            "elapsed_ms": 0,
            "usage": {},
            "error": "时间预算不足，返回本地摘要",
            "images": images,
            "images_dropped": False,
        }
        bus.emit("answer", "skip", "时间预算不足，返回本地摘要")
        trimmed.append("answer")
    else:
        bus.emit("answer", "running", "大模型整理答案")
        answer = build_answer(
            query,
            time_info,
            report,
            page,
            images=images,
            config=config,
            registry=registry,
            llm_timeout=max(5.0, left - 1.5),
        )
        if answer.get("ok"):
            bus.emit("answer", "ok", f"{answer.get('model')} · {answer.get('elapsed_ms')} ms")
        else:
            bus.emit("answer", "error", answer.get("error") or "退回本地摘要")

    trace.usage(answer.get("usage"))
    sources = collect_sources(report, page)
    registry.run_hook("after_answer", {"query": query, "answer": answer, "digest": digest, "report": report, "page": page})

    result = {
        "ok": bool(answer.get("ok") or report.get("ok")),
        "query": query,
        "time": time_info,
        "search": report,
        "page": page,
        "answer": answer,
        "sources": sources,
        "digest": digest,
        "images": images,
        "events": bus.events,
        "trace": trace.to_dict(),
        "elapsed_ms": trace.elapsed_ms,
        "budget": {"deadline_s": budget, "trimmed": trimmed, "left_s": round(_left(deadline), 1)},
    }
    if save_trace:
        trace_dir = cfg.get(config, "paths.traces", "var/traces")
        result["trace_path"] = str(trace.save(cfg.resolve(trace_dir)))
    return result
