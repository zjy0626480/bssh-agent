"""index：Agent 的唯一对外接口。

上层（TUI / CLI / bench / 老师写的评测包装）只允许 import 这里，
不直接碰 core.* 或 plugins.*，这样内部怎么重构都不影响外部调用。

常用：
    import index
    report = index.run_research("Python 3.13 是什么时候发布的？")
    print(report["answer"]["text"])

    agent = index.Agent(index.load_config())
    print(agent.ask("今天 AI 有什么新闻")["answer"])
"""

from __future__ import annotations

import re
import time
from typing import Any

from core import answers
from core import config as _config
from core import signals
from core.agent import Agent
from core.pipeline import build_answer, build_digest, collect_sources, extract_short_answer, run_research
from core.registry import Registry
from core.trace import Trace

__all__ = [
    "Agent",
    "Registry",
    "Trace",
    "available",
    "build_answer",
    "build_digest",
    "build_registry",
    "collect_sources",
    "describe_backends",
    "describe_config",
    "extract_images",
    "extract_short_answer",
    "feedback",
    "fetch_best",
    "get_time",
    "load_config",
    "model_name",
    "recall",
    "run_agent",
    "run_research",
    "search",
    "version",
]

version = "2.0.0"


def load_config(path: str | None = None) -> dict:
    """读取 .bssh/config.json（环境变量优先）。"""
    return _config.load(path)


def describe_config(config: dict | None = None) -> str:
    return _config.describe(config or load_config())


def model_name(config: dict | None = None) -> str:
    return str(_config.get(config or load_config(), "llm.model", ""))


def available(config: dict | None = None) -> bool:
    """是否配置了模型 Key；没配也能跑，只是退回本地摘要。"""
    return bool(_config.api_key(config or load_config()))


def build_registry(config: dict | None = None) -> Registry:
    """按配置动态加载插件；UI 和 bench 都从这里拿注册表。"""
    return Registry(config or load_config()).load_plugins()


# ---------- 工具级 API（保持与旧版签名兼容） ----------
# 插件在这里才 import：index 本身只依赖 core，缺第三方包时仍能加载配置/看架构。

def get_time(timezone_name: str = "Asia/Shanghai", fmt: str | None = None) -> dict:
    from plugins.time_tool import get_time as impl

    return impl(timezone_name, fmt)


def extract_images(text: str, limit: int | None = None) -> list[str]:
    from plugins import multimodal

    return multimodal.extract_images(text, limit)


def search(
    query: str,
    limit: int = 5,
    backends: Any = None,
    timeout: float = 12.0,
    config: dict | None = None,
) -> dict:
    from plugins import search_impl

    if backends is None:
        backends = _config.get(config or load_config(), "tools.web_search.backends")
    return search_impl.search(query, limit=limit, backends=backends, timeout=timeout)


def describe_backends(report: dict) -> str:
    from plugins import search_impl

    return search_impl.describe_backends(report)


def fetch_best(
    urls: list[str],
    max_chars: int = 3000,
    timeout: float = 18.0,
    tries: int = 3,
) -> dict:
    from plugins import fetch_impl

    return fetch_impl.fetch_best(urls, max_chars=max_chars, timeout=timeout, tries=tries)


def _degenerate(answer: str) -> bool:
    """搜索结果服务偶尔会输出 "listing listing listing" 这类退化文本。"""
    words = (answer or "").split()
    run = best = 1
    for position in range(1, len(words)):
        run = run + 1 if words[position] == words[position - 1] else 1
        best = max(best, run)
    return best >= 3


def _weak(answer: str) -> bool:
    """明确表示"材料里没有"的答案，值得换一组关键词再问一次。"""
    lowered = (answer or "").lower()
    markers = (
        "not provided",
        "not mention",
        "do not provide",
        "does not provide",
        "cannot determine",
        "未提及",
        "未提供",
    )
    return any(marker in lowered for marker in markers)


def _rewrite_query(config: dict, question: str, timeout: float = 12.0) -> str:
    """让模型把中文问句压成一条检索关键词（专有名词保留，字段译成英文）。"""
    from core import llm

    reply = llm.chat(
        config,
        [
            {
                "role": "system",
                "content": "把用户的问题改写成一条检索关键词串：保留人名/机构/产品/数字，"
                "把关键字段翻译成英文用词，不超过 20 个词，只输出关键词，不要问句、不要解释。",
            },
            {"role": "user", "content": question[:400]},
        ],
        temperature=0.0,
        max_tokens=60,
        timeout=max(2.0, timeout),
    )
    return (reply.text or "").strip().strip('"').replace("\n", " ")[:120] if reply.ok else ""


def _seed_answer(config: dict, question: str, timeout: float = 12.0) -> str:
    """预检索：直接向搜索服务要一个带引用的初步答案。

    中文问句常把服务问出退化文本，所以答案不可用时改写关键词再问一次；
    两轮都拿不到就返回空串，让 agent 正常检索。整个预检索受 timeout 约束：
    它发生在 agent 计时之外，不设上限就会把整题时间预算悄悄吃掉。
    """
    from plugins import search_impl

    deadline = time.monotonic() + max(3.0, float(timeout))

    def left(cap: float) -> float:
        return max(1.5, min(cap, deadline - time.monotonic()))

    first = search_impl.quick_answer(question, timeout=left(6.0))
    answer = (first.get("answer") or "").strip()
    if answer and not _degenerate(answer) and not _weak(answer):
        return answer[:1200]

    if time.monotonic() >= deadline - 1.5:
        return answer[:1200] if answer and not _degenerate(answer) else ""
    rewritten = _rewrite_query(config, question, timeout=left(5.0))
    if rewritten and time.monotonic() < deadline - 1.0:
        second = search_impl.quick_answer(rewritten, timeout=left(5.0))
        better = (second.get("answer") or "").strip()
        if better and not _degenerate(better):
            return better[:1200]
    return answer[:1200] if answer and not _degenerate(answer) else ""


def _equivalent_present(value: float, text: str) -> bool:
    """答案里是否已经用别的量级写法给过这个数（680,985 百万 / 6809.85 亿 / 6,809.85亿）。

    判分只看一句话，同一笔钱写三遍既占字数又容易让比对逻辑挑错值，
    所以补全值之前先确认它没被等价写法覆盖。
    """
    for match in re.finditer(r"\d[\d,]*(?:\.\d+)?", text or ""):
        digits = match.group(0).replace(",", "")
        try:
            number = float(digits)
        except ValueError:
            continue
        if not number:
            continue
        for factor in (1, 1_000, 1e-3, 10_000, 1e-4, 1e6, 1e-6, 1e8, 1e-8):
            if abs(number * factor - value) <= max(1e-6, abs(value) * 1e-6):
                return True
    return False


def _normalize_units(query: str, text: str) -> str:
    """题干问基础单位、答案却用「千/万 + 单位」时，补上换算后的全值。

    判分只认一句结论，单位不换算就等于答了个数量级错误。
    只在题干明确出现币种时动手，避免误改无单位要求的题目。
    """
    if not text:
        return text
    currency = ""
    for name in ("美元", "港元", "人民币", "欧元", "日元"):
        if name in query:
            currency = name
            break
    if not currency:
        return text
    scale = {"十亿": 1_000_000_000, "百万": 1_000_000, "千": 1_000, "万": 10_000, "亿": 100_000_000}
    pattern = re.compile(r"([\d,]+(?:\.\d+)?)\s*(十亿|百万|千|万|亿)\s*" + currency)

    def _replace(match: re.Match) -> str:
        try:
            value = float(match.group(1).replace(",", "")) * scale[match.group(2)]
        except (ValueError, KeyError):
            return match.group(0)
        # 模型自己已经换算过（匹配段之外出现等价数值）就不再重复标注
        rest = text[: match.start()] + text[match.end() :]
        if _equivalent_present(value, rest):
            return match.group(0)
        return f"{match.group(0)}（即 {value:,.0f} {currency}）"

    return pattern.sub(_replace, text, count=1)


# 题干限定输出格式的两种最常见写法：只返回日期 / 只填数字
_ONLY_DATE_RE = re.compile(r"只(?:返回|输出|填写|填|写|给出)[^，。；？]{0,10}(?:日期|时间|年份|哪年)")
_ONLY_NUMBER_RE = re.compile(r"只(?:返回|输出|填写|填|写|给出)[^，。；？]{0,10}(?:数字|数值|数量|金额|价格|号码)")
_DATE_VALUE_RE = re.compile(
    r"(?:19|20)\d{2}\s*[年\-/]\s*\d{1,2}\s*(?:[月\-/]\s*\d{1,2}\s*日?)?|(?:19|20)\d{2}"
)
_PCT_QUERY_RE = re.compile(r"多少比例|比例[^，。？?]{0,6}多少|百分之多少|多少百分比|占比(?:是)?多少|占比")
_PCT_VALUE_RE = re.compile(r"\d+(?:\.\d+)?\s*%")
_EXPLANATORY_PAREN_RE = re.compile(r"[（(]([^（）()]*)[)）]")
_LABEL_COLON_RE = re.compile(r"^([^：:]{1,24})[：:]\s*(.+)$")
# 题干形态信号统一来自 core.signals（与 agent / 工具层同一份判断）
_DOMAIN_QUERY_RE = signals.DOMAIN_QUERY_RE

# 领域答案统一简体（题库用简体提问，源页面常是繁体/港台媒体）。
# 优先用 zhconv；缺失时用常用繁体字兜底表，不影响未登记字符。
_TRAD_DOMAIN_FALLBACK = str.maketrans(
    {ord(a): ord(b) for a, b in [
        ("軍", "军"), ("氣", "气"), ("颱", "台"), ("風", "风"), ("與", "与"), ("災", "灾"),
        ("電", "电"), ("環", "环"), ("議", "议"), ("題", "题"), ("紀", "纪"), ("錄", "录"),
        ("體", "体"), ("藝", "艺"), ("娛", "娱"), ("樂", "乐"), ("會", "会"), ("業", "业"),
        ("歷", "历"), ("學", "学"), ("術", "术"), ("語", "语"), ("詞", "词"), ("類", "类"),
        ("發", "发"), ("經", "经"), ("濟", "济"), ("醫", "医"), ("療", "疗"), ("衛", "卫"),
        ("傳", "传"), ("報", "报"), ("運", "运"), ("動", "动"), ("員", "员"), ("訓", "训"),
        ("練", "练"), ("隊", "队"), ("戰", "战"), ("爭", "争"), ("貿", "贸"), ("製", "制"),
        ("網", "网"), ("際", "际"), ("財", "财"), ("農", "农"), ("產", "产"), ("遊", "游"),
        ("覽", "览"), ("飲", "饮"), ("視", "视"), ("車", "车"), ("遊", "游"),
    ]}
)


def _to_simplified(text: str) -> str:
    if not text:
        return text
    try:
        from zhconv import convert

        return convert(text, "zh-cn")
    except Exception:
        return text.translate(_TRAD_DOMAIN_FALLBACK)


def _tighten_domain(text: str) -> str:
    """领域题收敛成一个核心领域词，降低「并列多个领域 / 带例子 / 带领域后缀」造成的错配。"""
    raw = _to_simplified((text or "").strip(" ，,。；;"))
    if not raw:
        return ""
    body = re.sub(r"^(?:该|其|这个|这|主要|属于|涉及|是|为)+", "", raw).strip()
    body = re.sub(r"(?:领域|領域)$", "", body).strip(" ，,。；;")
    # 「台风与水灾等气象灾害」这类「例子 + 等 + 类别」只取等后面的类别词
    if "等" in body:
        after = body.rsplit("等", 1)[1].strip(" ，,。；;")
        if 2 <= len(after) <= 16:
            body = after
    # 并列多个领域只保留最核心的第一项（「零售商业、超市经营与企业经营管理」→「零售商业」）
    first = re.split(r"[、，,；;]|或者|以及|和|与|及", body, maxsplit=1)[0].strip(" ，,。；;")
    if first:
        body = first
    return body


def _looks_structured_output(text: str) -> bool:
    """答案已经是 Markdown 表格/代码块/多行清单：保持原样，不做分号化收敛。"""
    raw = (text or "").strip()
    if "```" in raw:
        return True
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    table_rows = sum(
        1 for line in lines if line.startswith("|") and line.count("|") >= 2
    )
    if table_rows >= 2:
        return True
    bullets = sum(1 for line in lines if re.match(r"^(?:[-*+]|\d+[.)、])\s+", line))
    return len(lines) >= 4 and bullets >= 3


def _tighten_answer(query: str, text: str) -> str:
    """把已生成结论收敛成「只含字段值」的短答，降低机器判分的格式损失。

    只做格式收敛，不改事实、不新增字段：
    - 问「多少比例」且答案里只有一个百分数 → 只留百分数；
    - 去掉不含数字的说明性括注（如「法律领域（……）」→「法律领域」）；
    - 去掉「第一作者：」「所在地：」这类字段标签前缀；
    - 「112 和 96」→「112、96」，「1 号和 3 号」→「1号和3号」。
    表格/代码块/多行清单本身是输出格式的一部分，直接原样保留。
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    if _looks_structured_output(raw):
        return raw
    raw = raw.replace("**", "")
    if _PCT_QUERY_RE.search(query or ""):
        pcts = _PCT_VALUE_RE.findall(raw)
        all_numbers = re.findall(r"\d+(?:\.\d+)?", raw)
        if len(pcts) == 1 and len(all_numbers) == 1:
            return re.sub(r"\s+", "", pcts[0])

    def _drop(match: re.Match) -> str:
        inner = (match.group(1) or "").strip()
        if re.search(r"\d", inner):
            return match.group(0)
        # 纯拉丁字母/缩写括注（如标题里的「(PADO)」「(ABC)」）是原文专名的一部分，不能删；
        # 只删中文解释性括注（如「（法律领域）」）。
        if inner and not re.search(r"[\u4e00-\u9fff]", inner) and re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9&./'’\- ]{1,24}", inner
        ):
            return match.group(0)
        return ""

    tightened = _EXPLANATORY_PAREN_RE.sub(_drop, raw)
    if len(tightened.strip(" ，,。；;")) >= 2:
        raw = tightened

    parts = [
        part.strip(" ，,。；;")
        for part in re.split(r"[；;\n]+", raw)
        if part.strip(" ，,。；;")
    ]
    cleaned: list[str] = []
    for part in parts:
        match = _LABEL_COLON_RE.match(part)
        if match:
            head, tail = match.group(1), match.group(2).strip()
            if (
                head
                and tail
                and len(head) <= 24
                and not re.search(r"\d", head)
                and "http" not in head.lower()
            ):
                part = tail
        # 无冒号的栏目名前缀，如「Layout 代码 2.X1」→「2.X1」（值以数字/字母/中文开头）
        label = re.match(
            r"^[^\d：:；;]{1,16}?(?:代码|编号|型号|版本|名称)[：:\s]+([0-9A-Za-z\u4e00-\u9fff].*)$",
            part,
        )
        if label and not part.startswith("《"):
            part = label.group(1)
        # 「年龄主页未公开标注」这类说明句收敛成「未公开」
        if (
            "未公开" in part
            and not re.search(r"\d", part)
            and re.fullmatch(r"[^，,。；;]{0,12}?未公开(?:标注|显示|填写|公开)?", part)
        ):
            part = "未公开"
        # 并列的裸数值「112 和 96」→「112、96」；带量词/编号后缀的「1 号和 3 号」保持原样
        part = re.sub(
            r"(?<![\d.])(\d+(?:\.\d+)?)\s*[和与及]\s*(\d+(?:\.\d+)?)"
            r"(?![\d.]|\s*[号岁年天日月个条件次座台名位只本场部集页万千百元%])",
            r"\1、\2",
            part,
        )
        part = re.sub(
            r"(?<=\d)\s+(?=[号岁年天日月个条件次座台名位只本场部集页万千米元%])", "", part
        )
        part = re.sub(
            r"(?<=[\u4e00-\u9fff])\s+(?=\d+(?:\.\d+)?\s*[号岁年天日月个条件次座台名位只本场部集页万千米元%])",
            "",
            part,
        )
        if len(parts) == 1 and signals.wants_domain(query or ""):
            part = _tighten_domain(part)
        part = part.strip(" ，,。；;")
        if part:
            cleaned.append(part)
    return "；".join(cleaned) if cleaned else raw.strip(" ，,。；;")


def _format_compliance(query: str, text: str) -> str:
    """题干限定「只返回日期 / 只填数字」时，把答案收敛成那一个值。

    机器判分是字符串比对，多写的解释性文字会让正确答案也算错；
    这里只做格式收敛，不改数值本身，也不猜测缺失内容。
    """
    if not text:
        return ""
    if _ONLY_DATE_RE.search(query or ""):
        found = _DATE_VALUE_RE.search(text)
        return found.group(0).replace(" ", "") if found else ""
    if _ONLY_NUMBER_RE.search(query or ""):
        found = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", text)
        return found.group(0) if found else ""
    return ""


def _is_english_query(query: str) -> bool:
    """题干是否以英文为主（问句几乎不含汉字、拉丁字母占多数）。"""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query or "")
    text = re.sub(r"https?://\S+", " ", text)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    return cjk == 0 and latin >= 20


def _localize_list_answer(query: str, short: str, long_output: bool) -> str:
    """英文题的并列答案用英文逗号，不用中文顿号（判分按英文列表切分时顿号不算分隔符）。

    长答案里的 Markdown 表格保持原样（单元格内可能本来就有顿号）；只有非表格的
    英文长清单才把顿号换成英文逗号。
    """
    if short and _is_english_query(query):
        if not long_output or (
            "|" not in short and signals.LIST_OUTPUT_RE.search(query or "")
        ):
            return short.replace("、", ", ")
    return short


def run_agent(
    query: str,
    config: dict | None = None,
    deadline_s: float | None = None,
    system_prompt: str | None = None,
    on_event=None,
) -> dict:
    """模型自主多轮检索（agent loop），返回结构与 run_research 对齐。

    与 run_research 的区别：不预设链路，由模型决定调几次 web_search / web_fetch，
    适合"先看图定位目标 → 再打开权威页面核对字段"这类多跳题。
    """
    config = config or load_config()
    if system_prompt:
        config.setdefault("agent", {})["system_prompt"] = system_prompt
    started = time.monotonic()
    registry = Registry(config).load_plugins()
    images = extract_images(query)
    long_output = signals.wants_long_answer(query)
    seed = ""
    if config.get("agent", {}).get("use_quick_answer", True) and not long_output:
        # 预检索只在短答题上有意义：它是单段摘要，给不出整张表格/完整清单，
        # 跑在 agent 计时之外还会悄悄吃掉 10-30s（平台 180s 硬限）。
        text_query = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query)
        text_query = re.sub(r"https?://\S+", " ", text_query).strip()
        seed_budget = 12.0
        if deadline_s:
            seed_budget = min(seed_budget, deadline_s * 0.12)
        if seed_budget >= 4.0:
            seed = _seed_answer(config, text_query, timeout=seed_budget)
    # 预检索耗时计入整题预算，避免「预检索 20s + agent 150s」把平台 180s 吃满
    agent_deadline = None
    if deadline_s:
        agent_deadline = max(3.0, deadline_s - (time.monotonic() - started))
    raw = Agent(config, registry).ask(
        query, images=images, on_event=on_event, deadline_s=agent_deadline, seed=seed
    )
    text = (raw.get("answer") or "").strip()
    degraded = False
    # 模型网关不可用时不空手而归：预检索（第三方搜索服务）已经拿到一份答案，
    # 直接用它兜底，避免整题交白卷。不额外发起任何模型调用。
    if not text and seed:
        text = seed.strip()
        degraded = True
    text = answers.clean_answer_text(text, query)
    text = _normalize_units(query, text)
    if not long_output and not _looks_structured_output(text):
        text = _tighten_answer(query, text)
    short = text if long_output else extract_short_answer(text)
    short = _localize_list_answer(query, short, long_output)
    strict = _format_compliance(query, short or text)
    if strict:
        short = strict
    trace = raw.get("trace") or {}
    return {
        "ok": bool(raw.get("ok")),
        "query": query,
        "answer": {
            "ok": bool(raw.get("ok")),
            "text": text,
            "model": raw.get("model", ""),
            "usage": raw.get("usage") or {},
            "elapsed_ms": trace.get("elapsed_ms", 0),
            "error": raw.get("error", ""),
        },
        "short_answer": short,
        "degraded": degraded,
        "sources": raw.get("sources") or [],
        "images": images,
        "rounds": raw.get("rounds", 0),
        "events": raw.get("events") or [],
        "trace": trace,
        "elapsed_ms": trace.get("elapsed_ms", 0),
    }


def feedback(query: str, verdict: str, note: str = "") -> dict:
    """记录 Yes/No 反馈（TUI、CLI 共用一条写入口）。"""
    from plugins import memory

    return memory.feedback(query, verdict, note)


def recall(query: str, k: int | None = None) -> list[str]:
    from plugins import memory

    return memory.recall(query, k)
