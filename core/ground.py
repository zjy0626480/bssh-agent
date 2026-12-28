"""core.ground：答案溯源校验（只依赖标准库）。

模型在被追问「学历」「最早提出者是谁」这类字段时，很容易把「大一学生」脑补成
「本科在读」、把「留美八年」脑补成一所具体大学。判分只认一句结论，编出来一个
学校名字就等于整题作废，所以汇总之后再做一次确定性的核对：

1. 学历层次词（本科/专科/硕士/博士）必须在材料里出现过，否则降级成「在读」；
2. 答案里出现的学校名必须在材料里出现过，否则整块剔除；
3. 三位以上的数字要能在材料里找到（含单位换算后的等值写法），找不到只记问题、不改写，
   因为「1,234 千美元 → 1,234,000 美元」属于合法推导。

这里不做语义判断，也不调用模型——错了就是错了，改法固定可预期。
"""

from __future__ import annotations

import re

# 学历层次：材料没写就不能自己填
DEGREE_WORDS = ("本科", "专科", "硕士", "博士", "研究生", "学士", "大专")

# 学校/机构名：这类专有名词最容易被模型凭空生成
SCHOOL_RE = re.compile(
    r"[\u4e00-\u9fff]{2,12}(?:大学|学院|职业技术学院|职业学院|高级中学|中学|小学|学校)"
)

# 数字：带千分位或小数点的一律核对
NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

_PUNCT = re.compile(r"[\s\u3000，。；：、！？（）()\[\]【】「」『』“”\"'’,.;:!?/\\|—-]+")


# 学校名前面常粘着谓语动词，匹配出来要去掉，否则「就读于XX大学」会被当成一个校名
SCHOOL_PREFIXES = ("就读于", "毕业于", "就读", "毕业", "考入", "求学于", "来自", "任职于")


def _strip_prefix(name: str) -> str:
    for prefix in SCHOOL_PREFIXES:
        if prefix in name:
            return name.split(prefix)[-1]
    return name


def _norm(text: str) -> str:
    """去掉空白与标点，便于做「原文里有没有出现过」的子串判断。"""
    return _PUNCT.sub("", (text or "").lower())


def _number_present(token: str, blob: str) -> bool:
    """数字在材料里是否出现：容忍千分位、尾随零与万分位换算。"""
    digits = token.replace(",", "")
    if not digits:
        return True
    if digits in blob:
        return True
    try:
        value = float(digits)
    except ValueError:
        return True  # 解析不了的不做判断，避免误删
    for factor in (1, 1000, 1 / 1000, 10000, 1 / 10000, 1000000, 1 / 1000000, 100000000, 1 / 100000000):
        scaled = value * factor
        # 整数形态与保留一位小数的形态都试一遍
        for candidate in (f"{scaled:.0f}", f"{scaled:.1f}", f"{scaled:.2f}"):
            text = candidate
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            digits = text.replace(".", "").lstrip("-")
            # 单数字候选（四舍五入到 "1"/"0"）会命中任意材料，不算等值证据
            if len(digits) < 3 and not ("." in text and len(digits) >= 2):
                continue
            if text and text in blob:
                return True
    return False


def _drop_clause(text: str, needle: str) -> str:
    """把含 needle 的那个分句/括号整段删掉，保留其余部分。"""
    if needle not in text:
        return text
    # 先试着删括号里整段
    for pattern in (rf"[（(][^（()）]*{re.escape(needle)}[^（()）]*[)）]",):
        text = re.sub(pattern, "", text)
    if needle in text:
        parts = re.split(r"([；;，,。])", text)
        kept: list[str] = []
        for part in parts:
            if needle in part:
                continue
            kept.append(part)
        text = "".join(kept)
    return text


def _looks_structured(text: str) -> bool:
    """Markdown 表格/代码块/多行清单：只记录问题，不改写原文结构。"""
    raw = text or ""
    if "```" in raw:
        return True
    rows = sum(
        1 for line in raw.splitlines() if line.strip().startswith("|") and line.count("|") >= 2
    )
    return rows >= 2


def check(answer: str, material: str, query: str = "") -> tuple[str, list[str]]:
    """返回 (校验后的答案, 发现的问题列表)。没有问题的时候答案原样返回。"""
    issues: list[str] = []
    text = (answer or "").strip()
    if not text or not material:
        return text, issues

    structured = _looks_structured(text)
    blob = _norm(material)
    query_blob = _norm(query)

    # 1) 学历层次：材料没写的层次词，降级为「在读」而不是换一个层次
    for word in DEGREE_WORDS:
        if word in text and word not in blob and word not in query_blob:
            issues.append(f"学历层次「{word}」材料未出现，已降级")
            if structured:
                continue
            text = text.replace(f"{word}在读", "在读").replace(f"{word}学历", "在读学历")
            if word in text:
                text = text.replace(word, "")

    # 2) 学校名：材料里没有的整块剔除，宁缺毋滥
    for raw_name in SCHOOL_RE.findall(text):
        name = _strip_prefix(raw_name)
        if len(name) < 4 or name in query_blob:
            continue
        if _norm(name) in blob:
            continue
        if structured:
            issues.append(f"学校名「{name}」材料未出现")
            continue
        cleaned = _drop_clause(text, name)
        if cleaned.strip():
            text = cleaned
            issues.append(f"学校名「{name}」材料未出现，已剔除")

    # 3) 数字：只记录不改写（单位换算是合法推导）
    for token in NUMBER_RE.findall(text):
        if len(token.replace(",", "").split(".")[0]) < 3:
            continue
        if not _number_present(token, blob):
            issues.append(f"数字 {token} 材料未出现")

    text = re.sub(r"[；;]\s*([；;。])", r"\1", text)
    text = re.sub(r"[，,]\s*([。；;])", r"\1", text)
    if structured:
        # 保留换行与表格行结构，只清掉行尾空白
        lines = [line.rstrip() for line in text.splitlines()]
        text = "\n".join(lines).strip()
    else:
        text = " ".join(text.split()).strip(" ；;，,")
    return text, issues
