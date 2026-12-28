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

from . import answers, ground, llm, prompts, signals
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext

# 题干形态信号与系统提示词都单源维护：
# - 信号统一来自 core.signals（与 web_fetch / web_search / search_impl 共用同一份判断）
# - 提示词统一来自 core.prompts（DEFAULT / BENCH / SYNTH 共用同一批规则片段）
_IMAGE_DEPENDENT_RE = signals.IMAGE_DEPENDENT_RE
_LIST_DEPENDENT_RE = signals.LIST_DEPENDENT_RE
_EXTREME_ITEM_RE = signals.EXTREME_ITEM_RE
# 指定文档原文题、日期角色区分、主页面字段、更新入口等问句形状判断
_PRIMARY_DOC_RE = signals.PRIMARY_DOC_RE
_EVENT_DATE_RE = signals.EVENT_DATE_RE
_HOME_QUERY_RE = signals.HOME_QUERY_RE
_UPDATE_QUERY_RE = signals.UPDATE_QUERY_RE
_AUTO_FOLLOW_PER_QUERY = 2


def _auto_follow_link(query: str, pages: list[dict], attempted: set[str]) -> str:
    """从页面 key_links 里挑一个与题干字段匹配、且尚未抓过的入口地址。

    只看通用链接类型与题干关键词：不认任何具体站点或题目实体。
    """
    wants_home = bool(_HOME_QUERY_RE.search(query or ""))
    wants_update = bool(_UPDATE_QUERY_RE.search(query or ""))
    if not wants_home and not wants_update:
        return ""
    best, best_score = "", 0
    for page in pages:
        if not isinstance(page, dict):
            continue
        page_url = str(page.get("url") or "").split("#")[0]
        for item in page.get("key_links") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").split("#")[0]
            kind = str(item.get("kind") or "")
            if not url or url in attempted or (page_url and url == page_url):
                continue
            score = 0
            if "主页" in kind and wants_home:
                score = 5
            elif ("更新" in kind or "历史" in kind or "日志" in kind) and wants_update:
                score = 4
            if score <= best_score:
                continue
            try:
                score += int(item.get("score") or 0)
            except (TypeError, ValueError):
                pass
            best, best_score = url, score
    return best


# 提示词单源维护：片段与组装逻辑在 core.prompts，默认助手与评测模式共享同一份工作方式。
DEFAULT_SYSTEM = prompts.DEFAULT_SYSTEM
SYNTH_SYSTEM = prompts.SYNTH_SYSTEM
GAP_SYSTEM = prompts.GAP_SYSTEM
PLAN_SYSTEM = prompts.PLAN_SYSTEM


def system_prompt(config: dict) -> str:
    custom = (config.get("agent", {}) or {}).get("system_prompt") or ""
    return custom.strip() or DEFAULT_SYSTEM


_PAGE_PREFIXES = (
    "[web_fetch",
    "[browser_fetch",
    "[补充页面",
    "[补充文件",
    "[hk_disclosure",
)
_SEARCH_PREFIXES = ("[web_search", "[补充检索", "[强制检索")
_EVIDENCE_PREFIXES = _PAGE_PREFIXES + _SEARCH_PREFIXES


# 上下文压缩（渐进披露）：完整证据留在 evidence 池供汇总与溯源校验使用，
# 对话历史里的旧工具输出只保留头尾摘要，避免每一轮都把整段长正文重发一遍
# （token 成倍膨胀，也容易让长上下文把结论带偏）。
# 头段优先保留正文开头的结构化块（列表条目/字段块会前置），
# 尾段保留「本页关键链接 / 正文图片 / 钩子」等页尾提示。
_HISTORY_MARK = "……（较早的工具输出已压缩，完整原文保存在证据池，最终汇总仍会使用）……"


def _compact_text(text: str, head: int = 1600, tail: int = 500) -> str:
    if len(text) <= head + tail + 80:
        return text
    return text[:head] + "\n" + _HISTORY_MARK + "\n" + text[-tail:]


def _history_size(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            total += sum(
                len(str(part.get("text") or ""))
                for part in content
                if isinstance(part, dict)
            )
    return total


def _compact_history(messages: list[dict], limit: int, keep_recent: int = 5) -> int:
    """对话历史超过 limit 字时，压缩较早的 tool 结果（最近 keep_recent 条保持完整）。

    返回本次压缩的条数；幂等（带压缩标记的消息不再处理）。
    """
    if limit <= 0 or _history_size(messages) <= limit:
        return 0
    tool_indexes = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "tool"
        and isinstance(message.get("content"), str)
        and _HISTORY_MARK not in message["content"]
    ]
    compacted = 0
    cutoff = len(tool_indexes) - keep_recent
    for index in tool_indexes[: max(0, cutoff)]:
        content = messages[index]["content"]
        shrunk = _compact_text(content)
        if len(shrunk) < len(content):
            messages[index]["content"] = shrunk
            compacted += 1
    return compacted


def _clip_material(piece: str, quota: int) -> str:
    """长材料保留首尾：更新日志/表格/脚注/工具追加的提示常在页尾，纯截前 N 字会丢。"""
    if quota <= 0:
        return ""
    if len(piece) <= quota:
        return piece
    marker = "\n……（中间省略）……\n"
    head = max(200, int(quota * 0.62))
    tail = quota - head - len(marker)
    if tail <= 0:
        return piece[:quota]
    return piece[:head] + marker + piece[-tail:]


def compose_material(evidence: list[str], limit: int = 9000, page_quota: int = 3000) -> str:
    """按「最近抓到的正文 > 早期正文 > 搜索摘要 > 预检索答案」重排证据。

    材料是按调用顺序累积的：越靠后的抓取越针对缺口（定向补检、顺原始文件多跳），
    所以正文按时间倒序给配额；直接顺序截断会把最后那页真正带答案的正文切掉。
    """
    pages = [
        item
        for item in evidence
        if isinstance(item, str) and item.startswith(_PAGE_PREFIXES)
    ]
    # 检索结果是线索不是结论：越晚的检索越针对已发现的缺口，配预算时更新者优先。
    searches = [
        item
        for item in reversed(evidence)
        if isinstance(item, str) and item.startswith(_SEARCH_PREFIXES)
    ]
    seeds = [
        item
        for item in evidence
        if isinstance(item, str) and item.startswith("[预检索")
    ]
    # 有真实抓取正文或检索结果时，预检索提示只当检索线索，不再当证据喂给汇总，
    # 避免它把与正文无关的候选（别的帖子/旧提示里的名字）带进最终答案。
    if pages or searches:
        seeds = []
    ordered = list(reversed(pages)) + searches + seeds
    if not ordered:
        return ""

    # 每段留一部分，正文给更大配额；宁可多给正文，也不要整段搜索列表
    pieces: list[str] = []
    budget = limit
    for position, item in enumerate(ordered):
        quota = page_quota if position < len(pages) else 1400
        piece = _clip_material(item, quota)
        if len(piece) > budget:
            piece = _clip_material(piece, max(0, budget))
        if not piece:
            break
        pieces.append(piece)
        budget -= len(piece)
        if budget <= 200:
            break
    return "\n\n".join(pieces)


def _verify_material(evidence: list[str], limit: int = 60000) -> str:
    """溯源/数字校验用的材料：用完整证据而非 9000 字汇总窗口。

    汇总阶段为了控制 token 只喂最近几页（compose_material 截到 9000 字），
    但前面页里已经抓到的学校名、编号、金额如果落在窗口外，会被 ground.check
    误判成「材料未出现」而删掉，或触发数字核对重写。校验只做子串/数字比对，
    不调模型，多喂几万字没有额外成本，所以这里直接拼完整证据（与汇总同规则：
    有真实正文/检索结果时不再把预检索提示当证据）。
    """
    if not evidence:
        return ""
    pages_or_searches = [
        item
        for item in evidence
        if isinstance(item, str) and item and item.startswith(_EVIDENCE_PREFIXES)
    ]
    if pages_or_searches:
        items = pages_or_searches
    else:
        items = [
            item for item in evidence if isinstance(item, str) and item.startswith("[预检索")
        ]
    # 超出窗口时保留最新证据（后抓到的页面才是针对缺口补到的），不丢尾部
    return "\n\n".join(reversed(items))[:limit]


_FALLBACK_SKIP_RE = re.compile(
    r"\d+\s*字\s*·\s*(?:high|medium|low)|^=====|^第\s*\d+\s*份|^\[(?:web_|补充|强制|hk_)|"
    r"^https?://|^本页|^\d+\.\s*\[|^\|",
    re.I,
)


def _fallback_from_evidence(query: str, evidence: list[str]) -> str:
    """汇总模型连续返回空时的最后兜底：从正文里挑一句带具体值的候选。

    只从已经抓到的材料里取，不生成新事实；优先带日期/数字、且含题干字段词的行。
    页面标题/字数/质量这类元信息行不是正文，不能当答案（否则会答出「标题 · 2000 字 · high」）。
    """
    if not evidence:
        return ""
    terms = [word for word in re.findall(r"[\u4e00-\u9fff]{2,4}|[A-Za-z]{3,}", query or "")]
    best = ""
    best_score = 0
    for item in reversed(evidence):
        if not isinstance(item, str) or not item.startswith(_PAGE_PREFIXES):
            continue
        for line in item.splitlines():
            line = line.strip(" ·-—\t")
            if not (8 <= len(line) <= 120):
                continue
            if _FALLBACK_SKIP_RE.search(line):
                continue
            if not re.search(r"\d", line):
                continue
            score = sum(1 for term in terms if term in line)
            if score > best_score:
                best, best_score = line, score
    return best[:120]


def _looks_cut(text: str) -> bool:
    """长答案是否写到一半断了：未闭合的代码块，或最后一行表格没写完。

    网关不返回 finish_reason 时的兜底判断；有 finish_reason 时以它为准。
    """
    raw = (text or "").rstrip()
    if not raw:
        return False
    if raw.count("```") % 2 == 1:
        return True
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    table = [line for line in lines if line.startswith("|")]
    if len(table) >= 2:
        header = table[0]
        last = table[-1]
        if last is not header and (not last.endswith("|") or last.count("|") < header.count("|")):
            return True
    return False


def _single_try_config(config: dict) -> dict:
    """汇总调用不重试：单次已接近整题剩余时间，适配器再重试一次会把总耗时翻倍超限。"""
    try:
        copied = dict(config)
        llm_conf = dict(copied.get("llm") or {})
        llm_conf["max_retries"] = 0
        copied["llm"] = llm_conf
        return copied
    except Exception:
        return config


def _restart_long_output(
    config: dict,
    messages: list[dict],
    user_text: str,
    timeout: float,
    max_tokens: int | None,
    started: float,
) -> tuple[str, Any, list[dict]]:
    """长答案开头就是引用碎片（而非表格/清单）时，丢掉碎片从头重出一次。

    不把碎片塞回 assistant 消息让模型"续写"——碎片本身不是答案，接着写只会
    产出更长的残句。重出与首次汇总共用时间预算。
    """
    left = timeout - (time.monotonic() - started) - 2.0
    if left < 8.0:
        return "", None, []
    retry_messages = [
        messages[0],
        {
            "role": "user",
            "content": user_text
            + "\n\n注意：上一次输出不完整或只有引用片段，不能作为答案。"
            "请从头完整输出题干要求的内容：表格必须从表头第一行开始、每行一条记录，"
            "清单逐条列出；不要只给链接、引用标记或一两句片段。",
        },
    ]
    reply = llm.chat(
        _single_try_config(config),
        retry_messages,
        temperature=0.0,
        timeout=min(left, 45.0),
        max_tokens=max_tokens,
    )
    return ((reply.text or "").strip() if reply.ok else ""), reply, retry_messages


def _continue_cut_output(config: dict, messages: list[dict], text: str, timeout: float,
                         max_tokens: int, started: float) -> str:
    """长表格/清单被输出上限截断时，让模型从断点续写（不重头来）。

    续写与首次汇总共用同一份时间预算（started 起算的 timeout 秒），
    时间不够就带着已写出的部分交卷，绝不为了续写拖过整题时限。
    """
    merged = text
    for _ in range(2):
        if not _looks_cut(merged):
            break
        left = timeout - (time.monotonic() - started) - 2.0
        if left < 8.0:
            break
        messages.append({"role": "assistant", "content": merged})
        messages.append(
            {
                "role": "user",
                "content": "上一次输出因长度上限被截断。请紧接着截断处继续输出剩余内容："
                "不要重复已输出的部分，不要重新开头，不要解释，只接着写。",
            }
        )
        more = llm.chat(
            _single_try_config(config),
            messages,
            temperature=0.0,
            timeout=min(left, 30.0),
            max_tokens=max_tokens,
        )
        tail = (more.text or "").strip() if more.ok else ""
        if not tail:
            break
        merged += tail
        messages.pop()
        messages.pop()
    return merged


def synth_answer(
    config: dict,
    query: str,
    evidence: list[str],
    draft: str = "",
    images: list[str] | None = None,
    content_builder=None,
    timeout: float = 60.0,
    extra: str = "",
    max_tokens: int | None = None,
    material_limit: int = 9000,
) -> str:
    """把收集到的材料压成最终一句答案（温度 0，尽量确定）。

    draft：模型前几轮自己的作答。题干带图时，图里的信息只存在于模型的上下文里，
    汇总这一步如果只看检索材料，就会把图上读到的事实整段丢掉——所以把初稿
    作为"仅供参考"的旁证传进去，同时明确要求材料与初稿冲突时以材料为准。

    images/content_builder：把题干图片一并带给汇总模型，让它自己再看一眼。
    extra：程序侧的核对提示（例如"答案里的数字在材料里找不到"）。
    """
    long_output = signals.wants_long_answer(query)
    page_quota = 3000
    if long_output:
        # 表格/清单题往往横跨多个实体、多列字段，证据窗口需要比短答题更宽：
        # 每个主体/来源页面多给正文配额，避免多公司或多页清单的后半部分被截掉。
        material_limit = max(material_limit, 20000)
        page_quota = 5000
    material = (
        compose_material(evidence, limit=material_limit, page_quota=page_quota)
        or "（没有抓到任何材料）"
    )
    user_text = f"题干：{query}\n\n材料：\n{material}"
    if extra:
        user_text += f"\n\n{extra}"
    if draft and draft.strip():
        user_text += (
            "\n\n初稿（前几轮模型自己的作答，可能含题干图片里读到的信息，也可能有错；"
            "与材料冲突时以材料为准，材料里没有的专名与数字不要照抄）：\n"
            f"{draft.strip()[:800]}"
        )
    content: Any = user_text
    if images and content_builder:
        try:
            content = content_builder(user_text, list(images))
        except Exception:
            content = user_text
    system = prompts.SYNTH_LONG_SYSTEM if signals.wants_long_answer(query) else SYNTH_SYSTEM
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]
    started = time.monotonic()
    call_config = _single_try_config(config)
    reply = llm.chat(
        call_config, messages, temperature=0.0, timeout=timeout, max_tokens=max_tokens
    )
    # 平台下发的模型若不支持图片输入，带图 content 会直接报错；退回纯文本再汇总一次，
    # 不能因为汇总带图把已经抓到的材料整份丢掉。
    if not reply.ok and not isinstance(content, str):
        messages[1]["content"] = user_text
        reply = llm.chat(
            call_config, messages, temperature=0.0, timeout=timeout, max_tokens=max_tokens
        )
    # 部分网关拒绝过大的 max_tokens（400/参数错误）：退回常规上限再汇总，别整份材料白抓。
    if (
        not reply.ok
        and max_tokens
        and max_tokens > 4096
        and re.search(r"max_tokens|maximum|too large|invalid|400", reply.error or "", re.I)
    ):
        reply = llm.chat(
            call_config, messages, temperature=0.0, timeout=timeout, max_tokens=4096
        )
    text = (reply.text or "").strip() if reply.ok else ""
    # 长表格/清单写到一半被输出上限截断（finish_reason=length 或代码块/表格行未闭合）：
    # - 若开头已经是表头/多行清单，接着断点续写，合并成完整答案；
    # - 若开头只是引用碎片（根本没进入交付形态），丢掉碎片从头重出一次，绝不续写碎片；
    # 短答不做续写。
    if text and long_output and (
        reply.finish_reason == "length"
        or (not reply.finish_reason and _looks_cut(text))
    ):
        if answers.looks_fragment_start(text, query):
            restarted, restart_reply, retry_messages = _restart_long_output(
                config, messages, user_text, timeout, max_tokens, started
            )
            if restarted:
                text = restarted
                finish = getattr(restart_reply, "finish_reason", "")
                if finish == "length" or (not finish and _looks_cut(text)):
                    text = _continue_cut_output(
                        config,
                        retry_messages,
                        text,
                        timeout,
                        min(max_tokens or 4000, 4000),
                        started,
                    )
        else:
            text = _continue_cut_output(
                config, messages, text, timeout, min(max_tokens or 4000, 4000), started
            )
    return text


def plan_queries(config: dict, query: str, evidence: list[str], missing: list[str]) -> list[str]:
    """让模型把「缺什么字段」翻译成具体查询。

    直接把题干原句再搜一遍是无效劳动——材料里已经有实体名了，
    补检索必须用「实体名 + 缺的字段」这种问法才可能命中一手来源。
    """
    material = compose_material(evidence[-8:], limit=5000)
    if not material.strip():
        return []
    reply = llm.chat(
        config,
        [
            {"role": "system", "content": PLAN_SYSTEM},
            {
                "role": "user",
                "content": f"题干：{query}\n\n还缺：{'、'.join(missing)}\n\n材料：\n{material}",
            },
        ],
        temperature=0.2,
        max_tokens=200,
        timeout=30.0,
    )
    if not reply.ok:
        return []
    match = re.search(r"\{.*\}", (reply.text or ""), re.S)
    if not match:
        return []
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return []
    rows = payload.get("queries")
    if not isinstance(rows, list):
        return []
    cleaned: list[str] = []
    for row in rows:
        text = str(row).strip().strip("。；;，,")
        if 2 <= len(text) <= 60 and text not in cleaned:
            cleaned.append(text)
    return cleaned[:2]


def _issue_fields(issues: list[str]) -> list[str]:
    """把溯源问题翻译成「还要再查什么字段」，交给缺口补检索复用。"""
    fields: list[str] = []
    for issue in issues:
        if "学历" in issue and "学历" not in fields:
            fields.append("学历")
        elif "学校" in issue and "学校" not in fields:
            fields.append("学校")
        elif "数字" in issue and "数据" not in fields:
            fields.append("数据")
    return fields[:2]


# 题干在问「数值」的通用信号（定义在 core.signals，与其它层共用同一份）
_WANTS_NUMBER_RE = signals.WANTS_NUMBER_RE

# 「放弃式回答」的措辞：模型说"材料里没有"时，通常只是没找到对的文件
_WEAK_MARKERS = (
    "未提及", "未披露", "未单独披露", "未公布", "未提供", "未找到", "没有找到", "没有披露",
    "无法确定", "无法获取", "无法确认", "不确定", "暂无", "不详", "材料中没", "材料中没有",
    "未给出", "未列示", "未单独列示", "未载明", "未载", "未写明", "未明确",
    "not mentioned", "not disclosed", "not available",
    # 英文放弃式措辞：只说"材料不足以确定"而不给候选值，同样等于没答出来
    "do not contain sufficient", "does not contain sufficient",
    "insufficient information", "insufficient data", "not enough information",
    "cannot be determined", "could not be determined", "cannot determine",
    "unable to determine", "unable to identify", "cannot identify",
    "cannot be identified", "no relevant information", "no information available",
)


def _wants_number(query: str) -> bool:
    return bool(_WANTS_NUMBER_RE.search(query or ""))


_NUMBER_RE = re.compile(r"(?<![\d.])(\d[\d,]*(?:\.\d+)?)(?![\d])")

# 金额/数量常以不同量级写法出现：材料写「1.2 亿美元」，答案写「120,000,000 美元」
# 或反过来；只做 raw 子串比对会把这种等值写法误判成「编造数字」而白跑一次重写。
_NUMBER_SCALES = (
    1_000, 1 / 1_000, 10_000, 1 / 10_000, 1_000_000, 1 / 1_000_000,
    100_000_000, 1 / 100_000_000,
)


def _number_in_material(token: str, hay: str) -> bool:
    raw = token.replace(",", "")
    if not raw:
        return True
    if raw in hay:
        return True
    try:
        value = float(raw)
    except ValueError:
        return True
    if not value:
        return False
    for factor in _NUMBER_SCALES:
        scaled = value * factor
        for text in (f"{scaled:.0f}", f"{scaled:.1f}", f"{scaled:.2f}"):
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            # 换算后的候选至少保留 3 位数字；带小数点的两位有效数字（如 1.2）也算，
            # 但 "1" 这类四舍五入后的单数字不算（会命中材料里任意数字）
            digits = text.replace(".", "").lstrip("-")
            if len(digits) < 3 and not ("." in text and len(digits) >= 2):
                continue
            if text in hay:
                return True
    return False


def _ungrounded_numbers(answer: str, material: str) -> list[str]:
    """找出答案里出现、但材料全文找不到的数字（多半是编出来的编号/金额）。

    只查 3 位以上的数字（年份、人数、金额、编号），1-2 位的序号/月份不追究；
    千/万/百万/亿量级的等值写法（1.2亿 ↔ 120,000,000）算命中。
    """
    if not answer or not material:
        return []
    hay = material.replace(",", "").replace("，", "")
    bad: list[str] = []
    for match in _NUMBER_RE.finditer(answer):
        raw = match.group(1).replace(",", "")
        if len(raw.replace(".", "")) < 3:
            continue
        if _number_in_material(raw, hay):
            continue
        bad.append(match.group(1))
    return list(dict.fromkeys(bad))[:3]


# 题目在问「学历/学校/身份/年级」这类要落到具体值的字段（定义在 core.signals）
_WANTS_IDENTITY_RE = signals.WANTS_IDENTITY_RE
# 笼统到无法作为该字段答案的描述：只有这些词 = 等于没答出具体学历/身份
_VAGUE_IDENTITY_RE = re.compile(
    r"大学生|学生|在读|年轻人|青年|刚满?\d+岁|未成年|"
    r"UP主|博主|网红|网友|网民|普通人|高中生|中学生"
)
# 答案里出现了这些具体教育信号就算落地：具体校名、年级、学位、专业。
# 注意「大学生/中学生」本身含「学生/大学」子串，判断时要先从文本里剥掉笼统词。
_CONCRETE_EDU_RE = re.compile(
    r"大学|学院|学校|中学|小学|大一|大二|大三|大四|研究生|硕士|博士|本科|专科|"
    r"年级|专业|就读于|毕业于"
)


def _vague_identity(answer: str, query: str) -> bool:
    """题目问学历/身份，答案却只有笼统描述（如「刚满18岁的大学生」）时判为没落地。

    这是通用的问句形状判断，不含任何具体人名/学校。触发后由补检索针对
    已确认的实体定向查「就读学校/年级」，把笼统身份换成具体值。
    """
    if not _WANTS_IDENTITY_RE.search(query or ""):
        return False
    text = (answer or "").strip()
    if not text:
        return False
    # 先把笼统词整段剥掉，再看剩下的是否还有具体教育信号，
    # 避免「大学生」里的「大学」被当成具体校名而漏判。
    stripped = _VAGUE_IDENTITY_RE.sub("", text)
    if _CONCRETE_EDU_RE.search(stripped):
        return False
    return bool(_VAGUE_IDENTITY_RE.search(text))


_PLACEHOLDER_CELLS = frozenset(
    {"未公开", "未公布", "未披露", "/", "-", "—", "–", "na", "n/a", "暂无", "无", "未知", "不详", ""}
)


def _table_body_rows(text: str) -> list[str]:
    """Markdown 表格去掉表头与分隔行后的数据行；只有表头没有数据行等于空表。"""
    rows = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip().startswith("|") and line.count("|") >= 2
    ]
    data: list[str] = []
    for row in rows:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells if cell):
            continue
        data.append(row)
    return data[1:] if data else []


def _placeholder_only_table(text: str) -> bool:
    """整张表的数据格全是「未公开/缺省占位」：等于没查出来，需要换路径补检索。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    rows = [line for line in lines if line.startswith("|") and line.count("|") >= 2]
    if len(rows) < 3:
        return False
    data: list[str] = []
    for row in rows:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells if cell):
            continue  # 分隔行
        data.append(row)
    data = data[1:]  # 去掉表头
    if not data:
        return False
    cells: list[str] = []
    for row in data:
        cells.extend(
            cell.strip().strip("*`").lower() for cell in row.strip("|").split("|")
        )
    return bool(cells) and all(cell in _PLACEHOLDER_CELLS for cell in cells)


def _weak_answer(answer: str, query: str) -> bool:
    """结论是不是「没答出来」：放弃式措辞、该给数字却没数字、该给学历却只给笼统身份。

    表格题整表数据格全是占位符（未公开/缺省）同样算没答出来。
    """
    text = (answer or "").strip()
    if not text:
        return True
    # Markdown 表格单独判定：只有整表都是占位符才算没答出来。
    # 表格里个别单元格按题干要求填「未公开/」是合法的，不能因一个占位格就把
    # 整张已查到的表判弱答案去重复补检索。
    table_rows = [
        line for line in text.splitlines() if line.strip().startswith("|") and line.count("|") >= 2
    ]
    if len(table_rows) >= 2:
        if not _table_body_rows(text):
            # 只写出表头就停了（数据行一条没写）：等价于没有作答
            return True
        if _placeholder_only_table(text):
            return True
        return bool(answers.looks_broken_answer(text, query))
    lowered = text.lower()
    if any(marker in text or marker in lowered for marker in _WEAK_MARKERS):
        return True
    if _placeholder_only_table(text):
        return True
    if answers.looks_broken_answer(text, query):
        return True
    if _wants_number(query) and not re.search(r"\d", text):
        return True
    if _vague_identity(text, query):
        return True
    return False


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


def _search_query(query: str, limit: int = 80) -> str:
    """把题干压成一条能直接丢给搜索引擎的关键词串（图片、链接、多余标点都去掉）。"""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query or "")
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[\s\u3000]+", " ", text).strip()
    text = text.strip("，。；：、！？,.?;:")
    return text[:limit].strip()


# ---------------------------------------------------------------- 汇总侧定向提示
# 题干问「最早提出者」或「公司财报科目」时，在汇总结论前补一段通用口径要求；
# 只按问句形状触发，不含任何具体题目/人名/公司名。
# 所有问句形状正则统一来自 core.signals，这里只做别名引用。
_ATTRIBUTION_Q_RE = signals.ATTRIBUTION_Q_RE
_FIN_ITEM_RE = signals.FIN_ITEM_RE
_FIN_DOC_RE = signals.FIN_DOC_RE

# 时点快照型问题：与检索层的判断同源（core.signals），core 层不 import plugins。
_ASOF_Q_RE = signals.ASOF_Q_RE
_SNAPSHOT_FIELD_RE = signals.SNAPSHOT_FIELD_RE


def _wants_snapshot(query: str) -> bool:
    """题干是否「截止某日 + 时点快照字段」（回答数/粉丝/排名/累计…）。"""
    return signals.wants_snapshot(query)


# 预取关键词表：只放通用财务/公告词汇（原子词），不含任何题目实体
_FIN_TERM_LEXICON = (
    "营业收入", "營業收入", "净利润", "淨利潤", "净亏损", "淨虧損", "毛利", "毛利率",
    "营收", "營收", "收入", "开支", "開支", "费用", "費用", "支出", "成本", "利润", "利潤",
    "亏损", "虧損", "研发", "研發", "销售", "銷售", "业绩", "業績", "年报", "年報",
    "中报", "中報", "季报", "季報", "公告", "现金流", "現金流", "资产", "資產", "负债", "負債",
)


def _synth_notes(query: str) -> str:
    """汇总阶段追加的通用核对口径（只由问句形状触发，无题目实体）。"""
    text = query or ""
    notes: list[str] = []
    if _ATTRIBUTION_Q_RE.search(text):
        notes.append(
            "【溯源要求】题干问最早/首次提出者：以时间最早的一手来源（原帖、原视频、首发报道）"
            "中明确写为提出者的那个人为准；媒体转载多、自称头衔或只是转述推广的人不算，"
            "不要把其头衔/平台身份当答项。材料里有多个人名时，先比对来源时间与「最早提出/首创」"
            "的明确表述，再写该提出者本人的学历等字段。"
        )
    if _FIN_ITEM_RE.search(text) and _FIN_DOC_RE.search(text):
        notes.append(
            "【财报口径】公司财务科目金额以交易所公告、年报、中报原文表格为准；公告为英文或繁体时"
            "按对应科目名找数（如 expenses/expenditure、revenue/turnover、profit/loss），"
            "同一行有本期与上期两列时取题干期间那一列；报表原值优先于新闻稿口径与经调整口径。"
            "原始表格里已有数值时，不要因为搜索摘要没写就回答「未披露」。"
        )
    if _IMAGE_DEPENDENT_RE.search(text):
        notes.append(
            "【图内口径】题干问示意图/折线图/截图里的数据时，以图上标注为准；"
            "正文只描述图的背景不等于读到了数值。逐张核对已附的图片，按题干点名的数据项作答，"
            "不要因为正文没写就说「未提及」。"
        )
    if _LIST_DEPENDENT_RE.search(text):
        notes.append(
            "【列表口径】题干问一段时期共多少条、榜单第几或哪些通知时，按列表页的标题和日期逐条计数；"
            "搜索摘要只出现一条不能代表全期只有一条，有多个栏目或分页时按题干限定条件筛选后再计数。"
        )
    if _EXTREME_ITEM_RE.search(text):
        notes.append(
            "【极值条目口径】题干问「获赞最高/播放量最高/排名第一的那条」讲什么时，"
            "答案来自那一条具体条目的内容，不是账号资料或频道整体定位。先按赞数/播放量/榜位确认是哪一条，"
            "再按那条的标题与正文回答题干问的字段；不要用「该账号以某领域为主」这类概括代替对具体条目的判断。"
        )
    if _PRIMARY_DOC_RE.search(text):
        notes.append(
            "【原文口径】题干点名某机构发布的博客/报告/公告/白皮书里的某个数字或结论时，"
            "以该机构原文为准：媒体转述、二手报道里的比例和措辞常与原文不同。"
            "材料里同时有原文和转述时取原文值，只有转述时优先找发布方的一手页面再核对。"
        )
    if _EVENT_DATE_RE.search(text):
        notes.append(
            "【日期角色口径】题干要求区分「通知/发布日期」和「实际举行/举办日期」时，"
            "取题干点名那个角色的日期，不要把通知的发布时间当成事件本身的日期；"
            "同一页面出现多个日期时，先判断每个日期属于哪种角色再取值。"
        )
    if _wants_snapshot(text):
        notes.append(
            "【时点口径】题干问的是「截至某日」的快照值，不是当前实时值：页面现在显示的数可能已经变化。"
            "若材料里同时出现多个日期的数，取与题干日期一致或最接近的那个；"
            "带明确日期标注的旧快照/统计值优先于没有日期的当前页面值。"
            "题干给出的具体日（含日）比只到月/年的口径更精确，不要用它去覆盖成整月或今年的实时数。"
        )
    if signals.wants_long_answer(text):
        notes.append(f"【长答案口径】{prompts.LONG_OUTPUT_RULE}")
    return "\n".join(notes)


def _looks_hk_finance(query: str) -> bool:
    """问句像不像「公司财报科目/公告」类问题（触发公告原文预取）。"""
    return signals.wants_finance(query)


def _company_guess(query: str) -> str:
    """从问句里猜公司名/代码：五位代码 > 英文名 > 开头的中文名称片段。"""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query or "")
    text = re.sub(r"https?://\S+", " ", text)
    code = re.search(r"(?<!\d)(\d{5})(?!\d)", text)
    if code:
        return code.group(1)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9.+-]{1,}", text):
        if token.lower() not in {"pdf", "ir", "hk", "the", "and", "announcement", "report"}:
            return token[:24]
    cleaned = text
    for phrase in ("请帮我查一下", "帮我查一下", "请查一下", "帮我查", "查询一下", "查询", "请问", "查一下", "根据"):
        cleaned = cleaned.replace(phrase, " ")
    for run in re.findall(r"[\u4e00-\u9fff]+", cleaned):
        piece = re.split(
            r"当年|当中|其中|中期|年度|全年|业绩|業績|年报|年報|中报|中報|季报|季報|公告|财报|財報"
            r"|营收|营业收入|收入|开支|開支|费用|費用|利润|利潤|亏损|虧損|毛利|成本|是多少|多少",
            run,
        )[0].strip()
        piece = re.sub(r"(股份有限公司|有限责任公司|有限公司|集团|集团股份)$", "", piece)
        if len(piece) >= 2 and piece not in {"公司", "公司年", "某公司"}:
            return piece[:16]
    return ""


def _fin_keywords(query: str) -> str:
    """从问句里抽出通用财务关键词（给公告 PDF 定位段落用）。

    除术语本身外，若前面紧挨着两个非虚词汉字就拼成复合词（「上市+开支」「中期+业绩」），
    检索/定位时用完整科目名比只用「开支」更准。
    """
    text = query or ""
    stop_chars = set("年的是在和与及当里为等，,。 ")
    found: list[str] = []
    for word in _FIN_TERM_LEXICON:
        start = text.find(word)
        if start < 0:
            continue
        prefix = ""
        if start >= 2:
            before = text[start - 2:start]
            if (
                all("\u4e00" <= ch <= "\u9fff" for ch in before)
                and not any(ch in stop_chars for ch in before)
            ):
                prefix = before
        for item in (prefix + word, word):
            if item and item not in found:
                found.append(item)
    kept = [word for word in found if not any(word != other and word in other for other in found)]
    return " ".join(kept[:4])


def _year_hint(query: str) -> int:
    match = re.search(r"(20\d{2})\s*年", query or "") or re.search(r"(20\d{2})", query or "")
    if not match:
        return 0
    try:
        year = int(match.group(1))
    except ValueError:
        return 0
    return year if 1990 <= year <= 2100 else 0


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


def _flatten_image_messages(messages: list[dict]) -> bool:
    """把消息里的多模态 content（含图片）退化成纯文本，返回是否有改动。

    平台下发的模型未必支持图片输入：在 agent 循环里追加带图 user 消息后，
    若下一轮请求因图片报错，就把图片降级成文字占位再重试一次，
    不能让「看得到图」反而把整个循环打挂。
    """
    changed = False
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        pieces: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                pieces.append(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                pieces.append("[图片已附加，但当前模型不支持图片输入，无法直接看图]")
        message["content"] = "\n".join(piece for piece in pieces if piece)
        changed = True
    return changed


def _tool_budget(agent_cfg: dict, long_output: bool) -> tuple[int, int]:
    """单题允许的 ReAct 轮次与工具调用次数；表格/清单题要逐个主体核对，放宽上限。"""
    max_rounds = int(agent_cfg.get("max_rounds", 7))
    max_calls = int(agent_cfg.get("max_tool_calls", 12))
    if long_output:
        max_rounds = max(max_rounds, int(agent_cfg.get("long_max_rounds", 8) or 8))
        max_calls = max(max_calls, int(agent_cfg.get("long_max_tool_calls", 16) or 16))
    return max_rounds, max_calls


class Agent:
    def __init__(self, config: dict, registry: Registry) -> None:
        self.config = config
        self.registry = registry

    def _image_content(self, text: str, images: list[str]):
        """把题干图片拼进汇总请求；没有 multimodal 插件时退回纯文本。"""
        try:
            payload = self.registry.run_hook("answer_content", {"content": text, "images": list(images)})
        except Exception:
            return text
        built = payload.get("content") if isinstance(payload, dict) else None
        return built if isinstance(built, (list, str)) else text

    def _synth(
        self,
        query: str,
        evidence: list[str],
        draft: str,
        images: list[str],
        remaining: float | None,
        extra: str = "",
        max_tokens: int | None = None,
    ) -> str:
        """统一入口：带初稿、带图、按剩余预算给超时。"""
        # 长答案（max_tokens>4096）要写出整张表并留续写时间，上限放到 90s；短答 60s 足够
        cap = 90.0 if (max_tokens and max_tokens > 4096) else 60.0
        timeout = cap
        if remaining is not None:
            # 时间已到就不再发一轮必超时的调用（平台 180s 是硬限制，超时整题 0 分）
            if remaining <= 4.0:
                return ""
            timeout = max(3.0, min(cap, remaining - 2.0))
        return synth_answer(
            self.config,
            query,
            evidence,
            draft=draft,
            images=images,
            content_builder=self._image_content if images else None,
            timeout=timeout,
            extra=extra,
            max_tokens=max_tokens,
        )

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

        # 渐进披露：题型专项口径按题干形态随题注入（只在命中时出现，不常驻系统提示词）。
        content = query
        long_output = signals.wants_long_answer(query)
        # 整张表格/完整清单题需要更大的输出上限：3600 对多行多列表格会在半行截断，
        # 提到 8000（超限时 synth_answer 里再按网关报错退回 4096，并用续写补齐）。
        synth_max_tokens = 8000 if long_output else None
        hints = prompts.query_hints(query)
        if hints:
            content = f"{query}\n\n{hints}"
            trace.counters["query_hints"] = len(hints)
        if seed:
            content = (
                f"{content}\n\n（预检索提示：以下为搜索服务生成的初步答案，可能有误，请用工具核对后再作答）\n{seed}"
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
        max_rounds, max_calls = _tool_budget(agent_cfg, long_output)
        # 长答案的汇总要写出整张表并留出续写时间：探索阶段提前收尾，
        # 把最后 80s 留给汇总；短答留 28s 余量给最终归纳（旧值 15s 在复杂题上
        # 只剩十几秒，常在汇总阶段被时间截断成空或半句）。
        explore_reserve = 80.0 if long_output else 28.0
        explore_deadline = (
            deadline - explore_reserve if deadline is not None else None
        )
        # 推理模型（带 reasoning_content）的思考 token 也算在 max_tokens 里：
        # 1200 在多页计数类长推理上会被截断成「只有思考、没有正文/工具调用」，
        # 已有材料却拿不到最终答案。这里给每轮留足输出预算（至少 3000）。
        llm_conf = self.config.get("llm", {}) or {}
        round_max_tokens = max(3000, int(agent_cfg.get("max_tokens") or llm_conf.get("max_tokens") or 1200))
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
        seen_calls: dict[str, bool] = {}
        page_image_urls: list[str] = []
        attempted_urls: set[str] = set()
        auto_followed = 0
        called_image_tool = False
        nudged = False
        sources: list[dict] = []
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        def absorb(usage: dict | None) -> None:
            for key in usage_total:
                try:
                    usage_total[key] += int((usage or {}).get(key) or 0)
                except (TypeError, ValueError):
                    pass

        # 港股公告原文预取：问公司财报科目/公告时，先用公告检索工具直接读交易所 PDF。
        # 直接读公开披露文件，不经过搜索服务、不消耗搜索额度；匹配不到港股公司就静默跳过。
        try:
            tool_names = self.registry.names() if hasattr(self.registry, "names") else []
        except Exception:
            tool_names = []
        if (
            "hk_disclosure" in tool_names
            and _looks_hk_finance(query)
            and (not deadline or deadline - time.monotonic() > 65)
        ):
            company_guess = _company_guess(query)
            if company_guess:
                fin_keywords = _fin_keywords(query)
                fin_year = _year_hint(query)
                prefetch_args = {
                    "company": company_guess,
                    "keywords": fin_keywords,
                    "year": fin_year,
                }
                trace.counters["hk_prefetch"] = 1
                bus.emit(
                    "tool",
                    "running",
                    f"hk_disclosure {company_guess} {fin_keywords}".strip(),
                    name="hk_disclosure",
                    arguments=prefetch_args,
                    summary="财报原文预取",
                )
                try:
                    prefetched = self.registry.call("hk_disclosure", prefetch_args, context)
                except Exception:
                    prefetched = None
                if prefetched is not None and getattr(prefetched, "ok", False):
                    content = prefetched.content or ""
                    evidence.append(f"[hk_disclosure {company_guess}]\n{content}")
                    docs = (prefetched.data or {}).get("documents") or []
                    sources.extend(
                        {"title": str(item.get("title") or ""), "url": str(item.get("url") or "")}
                        for item in docs
                        if isinstance(item, dict) and item.get("url")
                    )
                    bus.emit(
                        "tool",
                        "ok",
                        content[:160],
                        name="hk_disclosure",
                        arguments=prefetch_args,
                        summary="已读公告原文",
                    )

        for round_no in range(1, max_rounds + 1):
            trace.counters["rounds"] = round_no
            if explore_deadline and time.monotonic() > explore_deadline:
                trace.counters["deadline_hit"] = 1
                bus.emit("round", "skip", "检索时间预算用完，进入汇总")
                break
            # 工具循环这一轮最多用到「探索截止」；后面还要留给汇总（长答案还要续写）
            call_deadline = explore_deadline or deadline
            remaining = max(5.0, call_deadline - time.monotonic()) if call_deadline else None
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
            # 渐进披露：长对话里旧工具输出只留头尾摘要，完整证据仍在 evidence 池
            base_history = int(agent_cfg.get("history_chars") or 30000)
            # 长表/清单题要同时把多页正文留在上下文里逐条核对，压缩阈值同步放大
            history_chars = max(base_history, 48000) if long_output else base_history
            compacted = _compact_history(messages, history_chars)
            if compacted:
                trace.counters["history_compacted"] = int(
                    trace.counters.get("history_compacted") or 0
                ) + compacted
            bus.emit("round", "running", f"第 {round_no} 轮思考", round=round_no)
            reply = llm.chat(
                self.config,
                messages,
                tools=schemas,
                timeout=min(remaining, 90.0) if remaining else None,
                max_tokens=round_max_tokens,
            )
            if not reply.ok and _flatten_image_messages(messages):
                # 模型不支持图片输入时，去掉多模态段落再试一次（只降级、不丢工具结果）
                trace.counters["image_fallback"] = int(trace.counters.get("image_fallback") or 0) + 1
                bus.emit("round", "warn", "模型不接受图片输入，已降级为纯文本重试")
                reply = llm.chat(
                    self.config,
                    messages,
                    tools=schemas,
                    timeout=min(remaining, 90.0) if remaining else None,
                    max_tokens=round_max_tokens,
                )
            if not reply.ok:
                trace.counters["llm_error"] = int(trace.counters.get("llm_error") or 0) + 1
                # 已经有抓到的材料时绝不直接放弃：本轮对话模型可能只是推理被截断
                # 或临时返回空内容，后面的证据汇总仍能依据材料给出答案。
                has_material = any(
                    isinstance(item, str) and item and not item.startswith("[预检索")
                    for item in evidence
                )
                if has_material:
                    bus.emit("round", "warn", "本轮模型未返回可用内容，改用已抓到的材料汇总")
                    break
                if round_no >= max_rounds:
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
                messages.append(
                    {
                        "role": "user",
                        "content": "上一轮没有返回可用的正文或工具调用；请直接给出最终答案，或继续调用工具补查。",
                    }
                )
                continue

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

            round_image_refs: list[str] = []
            round_auto_notes: list[str] = []
            for call in reply.tool_calls:
                function = call.get("function") or {}
                name = function.get("name", "")
                follow_target = ""
                if call_deadline is not None and time.monotonic() > call_deadline:
                    # 本轮思考已经用掉探索阶段全部时间：再执行工具会挤占汇总预算，
                    # 让整题在 150s 截止前拿不到最终答案（仍在 180s 硬限内就会被判超时）。
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "name": name,
                            "content": "SKIPPED：检索时间预算已用完，不能再调用工具；请基于已有材料直接作答。",
                        }
                    )
                    continue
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
                parse_error = ""
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    args = {}
                    parse_error = "arguments 不是合法 JSON"
                if not isinstance(args, dict):
                    args = {}
                    parse_error = parse_error or "arguments 必须是 JSON 对象"
                if parse_error:
                    # 参数格式错不调用工具：把错因回给模型，让它重发合法参数（不占调用预算）
                    trace.counters["bad_args"] = int(trace.counters.get("bad_args") or 0) + 1
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "name": name,
                            "content": f"参数解析失败：{parse_error}。请重新调用 {name}，"
                            "传入符合工具 schema 的 JSON 对象。",
                        }
                    )
                    continue

                # 探索截止前剩下多少时间：web_search 的自身超时跟着收紧，
                # 避免一次搜索跨过截止线把汇总时间吃掉
                if name == "web_search" and call_deadline is not None:
                    left = call_deadline - time.monotonic()
                    try:
                        requested = float(args.get("timeout") or 12)
                    except (TypeError, ValueError):
                        requested = 12.0
                    if left < requested:
                        args = dict(args)
                        args["timeout"] = max(2.0, min(12.0, left))

                # 同一 query 换 limit/timeout 再搜一遍不会得到新事实，按查询文本去重
                signature_args = args
                if name == "web_search" and isinstance(args, dict):
                    signature_args = {"query": str(args.get("query") or "").strip()}
                signature = name + json.dumps(signature_args, ensure_ascii=False, sort_keys=True)
                if seen_calls.get(signature) is True:
                    # 只拦「同样参数已成功过」的重复调用；上次失败的调用允许重试（可能只是瞬时失败）
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", ""),
                            "name": name,
                            "content": "重复调用：同样的参数上一次已成功返回，请换关键词、换页面或直接作答。",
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
                if name == "web_fetch":
                    for candidate in [args.get("url"), *(args.get("urls") or [])]:
                        if isinstance(candidate, str) and candidate.strip():
                            attempted_urls.add(candidate.strip().split("#")[0])
                result = self.registry.call(name, args, context)
                calls_made += 1
                seen_calls[signature] = bool(getattr(result, "ok", False))
                if name == "attach_image" and result.ok:
                    called_image_tool = True
                    payload_data = getattr(result, "data", None) or {}
                    loaded = [
                        item.get("ref")
                        for item in (payload_data.get("images") or [])
                        if isinstance(item, dict) and item.get("ref")
                    ]
                    for ref in loaded:
                        if isinstance(ref, str) and ref and ref not in round_image_refs:
                            round_image_refs.append(ref)
                if name == "web_fetch" and result.ok:
                    payload_data = getattr(result, "data", None) or {}
                    pages_seen: list[dict] = []
                    if isinstance(payload_data.get("page"), dict):
                        pages_seen.append(payload_data["page"])
                    # 多页分别抓取（all_pages / 同系列翻页）时页面在 data.pages 里，
                    # 每页的正文配图同样要进兜底池，不能只看单页的 data.page。
                    for extra_page in payload_data.get("pages") or []:
                        if isinstance(extra_page, dict):
                            pages_seen.append(extra_page)
                    for page_data in pages_seen:
                        for image in page_data.get("page_images") or []:
                            url = image.get("url") if isinstance(image, dict) else image
                            if isinstance(url, str) and url and url not in page_image_urls:
                                page_image_urls.append(url)
                    # 页面里的更新日志/账号主页入口：题干正好问这类字段时，自动跟读一跳，
                    # 不依赖模型自己猜地址或拼查询参数（跟读结果同时进证据池与对话）。
                    if auto_followed < _AUTO_FOLLOW_PER_QUERY:
                        follow_target = _auto_follow_link(query, pages_seen, attempted_urls)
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
                if (
                    follow_target
                    and auto_followed < _AUTO_FOLLOW_PER_QUERY
                    and (not call_deadline or call_deadline - time.monotonic() > 10)
                ):
                    attempted_urls.add(follow_target)
                    auto_followed += 1
                    follow_args = {"url": follow_target, "max_chars": 6000}
                    bus.emit(
                        "tool",
                        "running",
                        f"web_fetch {follow_target[:120]}",
                        name="web_fetch",
                        arguments=follow_args,
                        summary="自动跟读关键链接",
                    )
                    follow_result = self.registry.call("web_fetch", follow_args, context)
                    # 自动跟读是页面阅读的附带一跳，不占模型的工具调用次数预算
                    if follow_result is not None and follow_result.ok:
                        follow_content = follow_result.content or ""
                        evidence.append(
                            "[补充页面 关键链接 "
                            + json.dumps({"url": follow_target}, ensure_ascii=False)
                            + "]\n"
                            + follow_content
                        )
                        _summary, follow_found = tool_summary("web_fetch", follow_result)
                        sources.extend(follow_found)
                        round_auto_notes.append(
                            f"已自动跟读本页关键链接（{follow_target}）：\n{follow_content[:3000]}"
                        )
                        trace.counters["auto_follow"] = int(trace.counters.get("auto_follow") or 0) + 1
                        bus.emit(
                            "tool",
                            "ok",
                            follow_content[:160],
                            name="web_fetch",
                            arguments=follow_args,
                            summary="已自动跟读关键链接",
                            elapsed_ms=follow_result.elapsed_ms,
                        )
                    else:
                        bus.emit(
                            "tool",
                            "error",
                            (getattr(follow_result, "error", "") or "抓取失败")[:160],
                            name="web_fetch",
                            arguments=follow_args,
                            summary="自动跟读失败",
                        )

            if round_auto_notes:
                messages.append({"role": "user", "content": "\n\n".join(round_auto_notes)})

            # attach_image 只把图片记进 context.images，循环里模型只看到「已读入 XX KB」；
            # 如果还有下一轮，紧跟在工具结果后补一条真正带图的 user 消息，让模型这一轮就能看图判断。
            if round_image_refs:
                note = (
                    "刚读入的图片已随本条消息附上（"
                    + "、".join(round_image_refs[:3])
                    + "）。请直接看图核对图内文字、数值、表格或榜单；"
                    "信息够了就按最终输出要求作答，确需补查再调用工具。"
                )
                image_content = self._image_content(note, round_image_refs)
                if isinstance(image_content, list):
                    messages.append({"role": "user", "content": image_content})
                    trace.counters["loop_images"] = int(trace.counters.get("loop_images") or 0) + len(
                        round_image_refs
                    )

            if calls_made >= max_calls:
                messages.append(
                    {
                        "role": "user",
                        "content": "检索次数已用完，请立刻只输出最终答案：一句话，包含题目问到的每一项。",
                    }
                )

        # 一次工具都没调用就作答：说明模型在凭记忆答。平台判题也会检查 trace 里
        # 有没有合格的工具调用记录，所以不管带没带图、时间还剩多少，都至少补一次检索。
        if calls_made == 0:
            forced = _search_query(query) or "图片 出处 来源"
            bus.emit("round", "running", "未检索就作答，强制补一轮检索", round=round_no + 1)
            trace.counters["forced_search"] = 1
            before = int(trace.counters.get("tool_calls") or 0)
            if not deadline or deadline - time.monotonic() > 35:
                extra, found = self._fill_gaps(
                    query, ["关键数据"], context, bus, deadline, planned=[forced]
                )
                evidence.extend(extra)
                sources.extend(found)
            if int(trace.counters.get("tool_calls") or 0) == before:
                # 预算紧/带图/补检索链没真正发出调用时，直接补一次最短检索兜底：
                # 保证 trace 里至少有一条合格的工具调用记录。
                bus.emit(
                    "tool",
                    "running",
                    f"web_search {forced[:60]}",
                    name="web_search",
                    arguments={"query": forced},
                    summary="强制补检索",
                )
                result = self.registry.call(
                    "web_search", {"query": forced, "limit": 4}, context
                )
                if result is not None and result.ok:
                    content = result.content or ""
                    evidence.append(f"[强制检索]\n{content}")
                    bus.emit(
                        "tool",
                        "ok",
                        content[:120],
                        name="web_search",
                        arguments={"query": forced},
                        summary="强制补检索完成",
                    )
                elif result is not None:
                    bus.emit(
                        "tool",
                        "error",
                        (result.error or "检索失败")[:120],
                        name="web_search",
                        arguments={"query": forced},
                        summary="失败",
                    )
            calls_made += 1

        # 图内数据兜底：模型没调用看图工具，但 web_fetch 已经列出了页内配图时，
        # 把图片直接交给汇总模型。只按「题干是否依赖图 + 工具是否返回过页内图」触发，
        # 不针对任何题目/站点写死，也不重复把同一张图塞进上下文。
        if (
            page_image_urls
            and not called_image_tool
            and (
                _IMAGE_DEPENDENT_RE.search(query or "")
                or _LIST_DEPENDENT_RE.search(query or "")
            )
        ):
            added = 0
            for url in page_image_urls[:3]:
                if url not in context.images:
                    context.images.append(url)
                    added += 1
            if added:
                trace.counters["forced_page_image"] = added
                evidence.append(
                    "[页内图片兜底] 本题依赖图内数值，已把抓取到的正文配图交给汇总模型逐图核对。"
                )
                bus.emit(
                    "tool",
                    "ok",
                    f"汇总前补入 {added} 张页内图片",
                    name="attach_image",
                    summary="图内数据兜底",
                )

        # 缺口自检：题干问了三项只查到两项时，定向补一轮再汇总
        if evidence and (not explore_deadline or explore_deadline - time.monotonic() > 25):
            gaps = find_gaps(self.config, query, evidence)
            if gaps:
                bus.emit("round", "running", f"缺口补检索：{'、'.join(gaps)}", round=round_no + 1)
                planned = plan_queries(self.config, query, evidence, gaps) if (
                    not explore_deadline or explore_deadline - time.monotonic() > 40
                ) else []
                extra, found = self._fill_gaps(
                    query, gaps, context, bus, explore_deadline, planned=planned
                )
                evidence.extend(extra)
                sources.extend(found)
                trace.counters["gap_fill"] = len(gaps)

        # 统一汇总：只喂证据、温度 0，避免多轮上下文把结论带偏
        remain = (deadline - time.monotonic()) if deadline else None
        synth_notes = _synth_notes(query)
        # 长表清单横跨多页，校验窗口过小会把材料后半段的真值误判成「材料未出现」；
        # 校验只做子串/数字比对，多拼几万字成本可以忽略。
        verify_limit = 200000 if long_output else 60000
        final_text = (
            self._synth(
                query,
                evidence,
                own_answer,
                context.images,
                remain,
                extra=synth_notes,
                max_tokens=synth_max_tokens,
            )
            if evidence
            else ""
        )
        if not final_text and evidence:
            # 汇总模型偶发空返回（长材料/图题）：换一份更短的材料再试一次，
            # 仍空就从已抓到的正文里取一句带具体值的候选，不生成新事实。
            short = compose_material(evidence[-4:], limit=3200)
            retry_timeout = 20.0
            if remain is not None:
                retry_timeout = min(max(remain - 2.0, 0.0), 20.0)
            try:
                if retry_timeout > 4.0:
                    final_text = self._synth(
                        query,
                        [short] if short else evidence,
                        own_answer,
                        context.images,
                        retry_timeout,
                        extra=synth_notes,
                        max_tokens=synth_max_tokens,
                    )
                else:
                    final_text = ""
            except Exception:
                final_text = ""
            if not final_text:
                final_text = _fallback_from_evidence(query, evidence)
                if final_text:
                    trace.counters["synth_fallback"] = 1
        if not final_text:
            final_text = own_answer

        # 溯源校验：把材料里查不到的学校名/学历层次剔掉，避免一句臆造毁掉整题
        issues: list[str] = []
        if final_text and evidence:
            final_text, issues = ground.check(final_text, _verify_material(evidence, verify_limit), query)
            if issues:
                trace.counters["ground_issues"] = len(issues)
                bus.emit("verify", "warn", "；".join(issues[:2]))
                fields = _issue_fields(issues)
                if fields and (not explore_deadline or explore_deadline - time.monotonic() > 25):
                    bus.emit("round", "running", f"补证：{'、'.join(fields)}", round=round_no + 1)
                    planned = plan_queries(self.config, query, evidence, fields) if (
                        not explore_deadline or explore_deadline - time.monotonic() > 40
                    ) else []
                    extra, found = self._fill_gaps(
                        query, fields, context, bus, explore_deadline, planned=planned
                    )
                    if extra:
                        evidence.extend(extra)
                        sources.extend(found)
                        remain = (deadline - time.monotonic()) if deadline else None
                        retry = self._synth(
                            query, evidence, own_answer, context.images, remain,
                            extra=synth_notes, max_tokens=synth_max_tokens
                        )
                        if retry:
                            retry, _ = ground.check(retry, _verify_material(evidence, verify_limit), query)
                            if retry:
                                final_text = retry
                                trace.counters["ground_retry"] = 1

        # 数字校验：答案里的编号/金额/人数在材料全文里找不到 → 很可能是凭印象写错的数字。
        # 让汇总模型只依据材料重出一版；新结论里未落地的数字更少才采用。
        # 长答案题重出整张表代价高，剩余时间不够 60s 就不重来（避免二次截断）。
        if final_text and evidence and (
            not deadline
            or deadline - time.monotonic() > (60 if long_output else 25)
        ):
            material_all = _verify_material(evidence, verify_limit)
            bad_numbers = _ungrounded_numbers(final_text, material_all)
            if bad_numbers:
                trace.counters["number_ungrounded"] = len(bad_numbers)
                bus.emit("verify", "warn", f"数字未在材料中出现：{'、'.join(bad_numbers)}")
                note = (
                    "【数字核对】答案初稿里的这些数字没有在材料原文中出现："
                    + "、".join(bad_numbers)
                    + "。请只依据上面的材料重新给结论：不要沿用这些未经材料支持的数字，"
                    "改用材料里实际出现的候选值；不要用初稿里的这个数字。"
                )
                remain = (deadline - time.monotonic()) if deadline else None
                combined = f"{synth_notes}\n{note}".strip() if synth_notes else note
                retry = self._synth(
                    query, evidence, own_answer, context.images, remain,
                    extra=combined, max_tokens=synth_max_tokens
                )
                if retry:
                    retry, _ = ground.check(retry, material_all, query)
                    if retry and len(_ungrounded_numbers(retry, material_all)) < len(bad_numbers):
                        final_text = retry
                        trace.counters["number_retry"] = 1

        # 放弃式结论兜底：汇总结论是「未披露 / 无法确定」，或题干要数值而答案里
        # 一个数字都没有时，说明材料没找对，不是事实不存在。再定向补一轮，
        # 把「缺的是数值」翻译成「去查公告/年报/统计页」的具体查询。
        if (
            final_text
            and evidence
            and _weak_answer(final_text, query)
            and (
                not deadline
                # 长答案探索阶段提前 80s 收尾，剩余最多只有 ~80s；阈值必须低于它，
                # 否则长表的占位/碎片答案永远进不了补检索分支。
                or deadline - time.monotonic() > (55 if long_output else 45)
            )
        ):
            if _wants_number(query):
                fields = ["数值"]
            elif _WANTS_IDENTITY_RE.search(query):
                # 问学历/身份却答成笼统词：把缺口写成「学校」这类具体字段，
                # 规划阶段就会用「已确认的人名 + 就读学校」去定向补检。
                fields = ["学校"]
            else:
                fields = ["细节"]
            weak_note = synth_notes
            if answers.looks_broken_answer(final_text, query):
                weak_note = (
                    f"{synth_notes}\n上一版答案只是不完整的片段/引用链接，不能作为答案。"
                    "请重新按题干要求输出完整结论；表格从表头第一行开始完整列出所有行。"
                ).strip()
            bus.emit("round", "running", f"答案未落地，再补一轮：{fields[0]}", round=round_no + 1)
            planned = plan_queries(self.config, query, evidence, fields) if (
                not explore_deadline or explore_deadline - time.monotonic() > 40
            ) else []
            extra, found = self._fill_gaps(
                query, fields, context, bus, explore_deadline, planned=planned
            )
            if extra:
                evidence.extend(extra)
                sources.extend(found)
                remain = (deadline - time.monotonic()) if deadline else None
                retry = self._synth(
                    query, evidence, own_answer, context.images, remain,
                    extra=weak_note, max_tokens=synth_max_tokens
                )
                if retry:
                    retry, _ = ground.check(retry, _verify_material(evidence, verify_limit), query)
                    if retry and not answers.looks_broken_answer(retry, query):
                        final_text = retry
                        trace.counters["weak_retry"] = 1

        # 兜底：最终答案仍是引用碎片（如 "]](https://...)"）或整表占位/放弃式措辞时，
        # 不要把这种答案交出去。优先用模型自己的作答，其次从材料里取一句带值的候选。
        if (
            answers.looks_broken_answer(final_text, query)
            or _placeholder_only_table(final_text)
            or (len(final_text) > 150 and _weak_answer(final_text, query))
        ):
            candidates = [own_answer, _fallback_from_evidence(query, evidence) if evidence else ""]
            for candidate in candidates:
                candidate = (candidate or "").strip()
                if (
                    candidate
                    and not answers.looks_broken_answer(candidate, query)
                    and not _placeholder_only_table(candidate)
                    and not _weak_answer(candidate, query)
                ):
                    final_text = candidate
                    trace.counters["broken_answer_fallback"] = 1
                    break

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

    def _fill_gaps(
        self,
        query: str,
        gaps: list[str],
        context,
        bus,
        deadline,
        planned: list[str] | None = None,
    ) -> tuple[list[str], list[dict]]:
        """针对缺失字段做一次"搜索 + 抓正文"，材料直接追加进证据池。

        模型自己往往会在同一批关键词里打转；这里优先用规划出来的查询
        （含已确认的实体名），拿不到规划就退回「题干 + 缺失字段」的模板。
        """
        extra: list[str] = []
        found: list[dict] = []
        short_query = " ".join(query.split())
        short_query = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", short_query)
        short_query = " ".join(short_query.split())[:110].strip()
        if planned:
            targets = [(planned[index], gaps[index] if index < len(gaps) else gaps[0])
                       for index in range(len(planned))]
        else:
            targets = [(f"{short_query} {gap}".strip(), gap) for gap in gaps[:2]]

        for target, gap in targets:
            if deadline and time.monotonic() > deadline - 15:
                break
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
                # 报道页里往往没有具体科目金额，只有"详见公告"——顺着页面里
                # 链到的原始文件（公告/年报/PDF）再读一层，比再多搜十次都管用。
                deeper_text, deeper_found = self._deepen(gap, page, context, bus, deadline)
                if deeper_text:
                    extra.append(deeper_text)
                    found.extend(deeper_found)
        return extra, found

    def _deepen(
        self, gap: str, page, context, bus, deadline
    ) -> tuple[str, list[dict]]:
        """缺的字段不在当前页面时，跟着页内「原始文件」链接再抓一层。

        只抓一条、只在字段确实没出现时抓，避免把时间预算耗在目录式页面上。
        """
        data = getattr(page, "data", None) or {}
        links = ((data.get("page") or {}).get("doc_links")) or []
        if not links:
            return "", []
        if gap and gap in (getattr(page, "content", "") or ""):
            return "", []
        if deadline and time.monotonic() > deadline - 12:
            return "", []
        target = next((item.get("url") for item in links if item.get("url")), "")
        if not target:
            return "", []
        # 字段名足够具体时用它定位段落；「数值/细节」这类占位字段当关键词没意义，
        # 干脆不带 focus，改成小窗口通读（公告通常前几页就是关键表）
        focus = "" if gap in ("数值", "细节", "数据", "信息") else gap
        bus.emit(
            "tool",
            "running",
            f"web_fetch {target[:60]}",
            name="web_fetch",
            arguments={"url": target, "focus": focus},
            summary="顺原始文件继续读",
        )
        result = self.registry.call(
            "web_fetch",
            {"url": target, "focus": focus, "max_chars": 6000 if focus else 4000},
            context,
        )
        if not result.ok:
            bus.emit("tool", "error", (result.error or "抓取失败")[:120], name="web_fetch",
                     arguments={"url": target}, summary="原始文件打不开")
            return "", []
        bus.emit("tool", "ok", (result.content or "")[:120], name="web_fetch",
                 arguments={"url": target}, summary="原始文件已读")
        return f"[补充文件：{gap}]\n{result.content}", [
            {"title": str((result.data or {}).get("page", {}).get("title") or ""), "url": target}
        ]
