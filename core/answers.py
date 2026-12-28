"""core.answers：最终答案的文本清理与坏答案判定（纯规则、只用标准库）。

两类与具体题目无关的问题会直接毁掉一整题：
1. 提交的答案带着 Markdown 代码块围栏 / 引用链接碎片（如 "[标题](https://...)" 或
   只剩 "]](https://...#cite_note-20)"），机器判分拿到的是残缺串，等于没答；
2. 模型在长表格输出时耗尽输出 token，只吐出一截引用碎片；这种碎片不能当答案续写，
   必须判为坏答案，交给上层重新汇总或触发补检索。

这里只做确定性文本处理，不判断事实对错，也不依赖任何具体题目/站点/人名。
"""

from __future__ import annotations

import re

from . import signals

# 整段被一个代码块包住（可带 markdown 等语言标签）
_FENCE_FULL_RE = re.compile(
    r"^\s*```[ \t]*([A-Za-z0-9_+-]*)[ \t]*\r?\n(.*?)\r?\n```\s*$", re.S
)
_FENCE_OPEN_RE = re.compile(r"^\s*```[ \t]*(?:markdown|md)?[ \t]*\r?\n", re.I)
# 旧链路抽取前会留下「markdown | 列1 | ...」这种围栏标签前缀
_FENCE_TAG_LINE_RE = re.compile(r"^(?:markdown|md)\s*\n?(?=\|)", re.I)
_FENCE_TAG_INLINE_RE = re.compile(r"^(?:markdown|md)[ \t]+(?=\|)", re.I)

_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,200})\]\(\s*(https?://[^)\s]+)\s*\)")
_SOLE_LINK_RE = re.compile(r"^\[([^\]\n]{1,200})\]\((https?://[^)\s]+)\)$")
# 引用/脚注碎片：\]](url)、]](url)、](
_DANGLING_MD_RE = re.compile(r"\\?\]\]?\(\s*https?://[^)\s]*\)?")
_DANGLING_TAIL_RE = re.compile(r"\]\(\s*$")
_URL_RE = re.compile(r"https?://\S+")
# 题干在问网址/官网/链接时，纯 URL 答案合法，不能当碎片
_URL_QUERY_RE = re.compile(
    r"官网|官方网站|网址|网页地址|链接|website|web\s*site|official\s+(?:web)?site|"
    r"official\s+page|\burl\b|\blink\b|homepage",
    re.I,
)


_FENCE_LANGS = {"", "markdown", "md", "text", "plaintext", "txt", "csv"}


def unwrap_code_fence(text: str) -> str:
    """答案整段是 Markdown 代码块时剥掉围栏与语言标签（表格答案常见）。

    模型输出并不总是规范的「围栏独占一行」：常见变体是
    ```markdown | 列1 | 列2 |   （语言标签与表头挤在同一行），或闭合围栏粘在末行。
    这里把开头的三个反引号、语言标签（同行或下一行）以及末尾闭合围栏都去掉，
    只保留表头/正文本身。
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw.startswith("```"):
        lines = raw.splitlines()
        first = lines[0]
        body_first = first[3:].lstrip()  # 去掉开头的 ```
        # 语言标签与内容可能在同一行：```markdown | A | B |
        label, sep, same_line = body_first.partition(" ")
        if label.lower() in _FENCE_LANGS:
            head_content = same_line.strip() if sep else ""
        else:
            # 没有语言标签、内容直接接在反引号后（少见）：整行都当归内容
            head_content = body_first.strip()
        kept = [
            line
            for line in lines[1:]
            if line.strip().lower() not in ("```", "```markdown", "```md")
        ]
        body = "\n".join(kept)
        if head_content:
            body = head_content + ("\n" + body if body else "")
        raw = body.strip()
        # 闭合围栏与最后一行内容粘在一起：... | ``` 或 ... | ```markdown
        raw = re.sub(r"\s*```(?:markdown|md)?\s*$", "", raw, flags=re.I).strip()
    raw = _FENCE_TAG_LINE_RE.sub("", raw)
    raw = _FENCE_TAG_INLINE_RE.sub("", raw)
    return raw.strip()


def clean_answer_text(text: str, query: str = "") -> str:
    """提交前清理：去代码围栏、去引用链接包装与残留碎片，不改事实与换行结构。"""
    raw = unwrap_code_fence(text)
    if not raw:
        return ""
    sole = _SOLE_LINK_RE.match(raw)
    if sole:
        label = (sole.group(1) or "").strip()
        url = sole.group(2)
        # 问官网/网址时交出裸 URL；其它题把链接标签文本留下（链接仅作出处）
        if _URL_QUERY_RE.search(query or ""):
            return url
        return label or url
    raw = _MD_LINK_RE.sub(
        lambda m: (m.group(1) or "").strip() or m.group(2), raw
    )
    before = raw
    raw = _DANGLING_MD_RE.sub("", raw)
    raw = _DANGLING_TAIL_RE.sub("", raw)
    # 整段都是引用碎片（如 "0\]](url)" 清完只剩 "0"）：不要留下伪答案
    if (
        raw != before
        and len(raw.strip()) <= 3
        and not re.search(r"[A-Za-z\u4e00-\u9fff]", raw)
    ):
        return ""
    return raw.strip()


def looks_broken_answer(text: str, query: str = "") -> bool:
    """答案是不是「不是答案的碎片」：空、纯引用链接、半截 Markdown 链接、
    表格题却没有任何表格行等。只用于触发重试/兜底，不判断事实对错。"""
    raw = (text or "").strip()
    if not raw:
        return True
    probe = unwrap_code_fence(raw).strip()
    if not probe:
        return True
    if _DANGLING_MD_RE.search(probe) and len(probe) < 200:
        return True
    if _DANGLING_TAIL_RE.search(probe) and len(probe) < 120:
        return True
    if _SOLE_LINK_RE.match(probe) and not _URL_QUERY_RE.search(query or ""):
        return True
    stripped = _URL_RE.sub("", probe)
    has_meaning = bool(re.search(r"[A-Za-z\u4e00-\u9fff]", stripped))
    if not has_meaning:
        if not stripped.strip():
            # 只有 URL 或空括号：非网址题不认；纯标点也不算答案
            if _URL_RE.search(probe):
                if not _URL_QUERY_RE.search(query or ""):
                    return True
            elif not re.search(r"\d", probe):
                return True
        elif re.search(r"[\]\)\\\(]", stripped) and not re.fullmatch(
            r"[-+]?\d[\d.,%]*", stripped
        ):
            return True
    if signals.wants_table(query or "") and "|" not in probe and len(probe) < 200:
        return True
    return False


def looks_fragment_start(text: str, query: str = "") -> bool:
    """长答案被截断时，开头是不是「根本没进入交付形态」的碎片。

    表格题应以表头/表格行开头，清单题应已有多行；只有一小段引用碎片时
    不能从断点续写，必须丢掉并从头重出。
    """
    raw = (text or "").strip()
    if not raw:
        return True
    if len(raw) < 180 and "|" not in raw and "\n" not in raw:
        return True
    if signals.wants_table(query or "") and "|" not in raw and len(raw) < 400:
        return True
    return False
