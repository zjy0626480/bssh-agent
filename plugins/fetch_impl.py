"""web_fetch：抓取网页并提取可读正文（虚拟机版）。

特性：
- 流式下载，最多读取 2 MB，避免大文件占内存
- 并行试抓多个候选 URL，第一个正文够用的直接返回（比串行快数倍）
- 自动识别 HTML / JSON / 纯文本，二进制类型直接拒绝
- HTML 用「文本密度」挑正文容器，而不是简单取 body
- 过滤导航/版权/推荐位等噪声行，并去掉重复段落
- 返回正文质量分级（high/medium/low），便于上层决定要不要换候选

用法：
    from web_fetch import fetch, fetch_best
    page = fetch("https://www.python.org/downloads/", max_chars=3000)
    best = fetch_best(["https://a.com/x", "https://b.com/y"], tries=3)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from lxml import html as LH

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 dsh-tui-agent/0.3"
)
MAX_BYTES = 2_000_000
# 手机 UA：反爬站点的 JSON 接口只认移动端标识
ANTI_BOT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)

DROP_TAGS = (
    "script",
    "style",
    "noscript",
    "svg",
    "nav",
    "footer",
    "header",
    "form",
    "iframe",
    "aside",
    "template",
)

# 可能承载正文的容器标签
CONTAINER_TAGS = ("article", "main", "section", "div", "td")

# 明确的二进制类型，直接拒绝而不是硬解码成乱码
BINARY_TYPES = (
    "application/pdf",
    "application/zip",
    "application/octet-stream",
    "image/",
    "video/",
    "audio/",
)

# 导航、版权、推荐位一类的行，长度短且命中的直接丢掉
NOISE_MARKERS = (
    "责任编辑",
    "版权所有",
    "免责声明",
    "扫一扫",
    "扫码",
    "关注我们",
    "点击查看",
    "点击展开",
    "分享到",
    "相关阅读",
    "相关推荐",
    "热门推荐",
    "猜你喜欢",
    "上一篇",
    "下一篇",
    "ICP备",
    "京公网安备",
    "登录后",
    "注册登录",
)

# 反爬/合规弹窗、Cookie 同意条、订阅引导：正文抽取常把它们排在文章前面，
# 一页 2600 字的窗口里能占掉小半，属于纯噪声。长句也要按句式滤掉。
BOILERPLATE_PATTERNS = (
    re.compile(r"manage (your )?(consent|preferences|cookies)", re.I),
    re.compile(r"we use (technologies like )?cookies", re.I),
    re.compile(r"this (web)?site uses cookies", re.I),
    re.compile(r"accept (all )?(cookies|the use of cookies)", re.I),
    re.compile(r"(privacy|terms of (service|use)) (policy|notice)", re.I),
    re.compile(r"all rights reserved", re.I),
    re.compile(r"skip to (main )?content", re.I),
    re.compile(r"enable javascript|javascript is (disabled|required)", re.I),
    re.compile(r"subscribe (to )?(our|the) newsletter", re.I),
    re.compile(r"sign in to (continue|your account)", re.I),
    re.compile(r"advertisement\s*$", re.I),
)


def _collapse(text: str) -> str:
    text = (text or "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [" ".join(line.split()) for line in text.split("\n")]
    text = "\n".join(line for line in lines if line)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _clean_lines(text: str) -> str:
    """去掉噪声行和重复段落（转载站经常整段重复）。"""
    kept: list[str] = []
    seen: set[str] = set()
    for raw in text.split("\n"):
        line = raw.strip()
        if len(line) < 4:
            continue
        if len(line) < 45 and any(marker in line for marker in NOISE_MARKERS):
            continue
        # 弹窗/同意条：句式识别，不看长度
        if len(line) < 220 and any(pattern.search(line) for pattern in BOILERPLATE_PATTERNS):
            continue
        key = line[:60]
        if key in seen:
            continue
        seen.add(key)
        kept.append(line)
    return "\n".join(kept)


def _decode_html(raw: bytes, header_encoding: str | None) -> str:
    """显式解码，避免 lxml 直接解析 bytes 时按 Latin-1 误判导致中文乱码。"""
    candidates = []
    if header_encoding and header_encoding.lower() not in (
        "iso-8859-1",
        "latin-1",
        "ascii",
    ):
        candidates.append(header_encoding)
    candidates.append("utf-8")
    for encoding in candidates:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    match = re.search(rb'charset=["\']?([A-Za-z0-9_-]+)', raw[:4096])
    if match:
        try:
            return raw.decode(match.group(1).decode("ascii", "ignore"))
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("gb18030", errors="replace")


def _pick_container(tree):
    """按「文本量 × 非链接密度」挑最像正文的容器。

    直接取 body 会把导航、侧栏、评论区一起带上；这里对候选容器打分，
    链接密度高的（导航/列表页）自然被压下去。
    """
    best = None
    best_score = 0.0
    for node in tree.iter():
        if not isinstance(node.tag, str) or node.tag not in CONTAINER_TAGS:
            continue
        content = node.text_content()
        length = len(content.strip())
        if length < 200:
            continue
        link_len = sum(len(anchor.text_content()) for anchor in node.iter("a"))
        density = 1.0 - min(1.0, link_len / max(length, 1))
        if density < 0.15:
            continue
        score = length * (density**1.5)
        if score > best_score:
            best_score = score
            best = node
    return best


def _flatten_tables(tree) -> None:
    """把表格按行拍平成「单元格 | 单元格」的文本块。

    财报、名录、赛程这类页面，关键数字全在表格里。直接 text_content() 会把
    所有单元格粘成一串，行与行、列与列的关系丢失，模型读不出「字段 → 数值」的对应，
    于是答成别的数字。这里先按行序列化，再删掉原表格节点。
    """
    for table in list(tree.xpath("//table")):
        try:
            rows: list[str] = []
            for tr in table.xpath(".//tr"):
                cells = [
                    " ".join(cell.text_content().split())
                    for cell in tr.xpath("./th|./td")
                ]
                cells = [cell for cell in cells if cell]
                if len(cells) >= 2:
                    rows.append(" | ".join(cells))
            if len(rows) < 2:
                continue
            block = LH.Element("p")
            block.text = "\n".join(rows)
            table.addprevious(block)
            parent = table.getparent()
            if parent is not None:
                parent.remove(table)
        except Exception:  # 畸形表格跳过即可，不能因为一个表格让整页抓取失败
            continue


def _extract_html(text: str) -> tuple[str, str]:
    tree = LH.fromstring(text)
    title = ""
    titles = tree.xpath("//title/text()")
    if titles:
        title = " ".join(titles[0].split())

    _flatten_tables(tree)

    for node in tree.xpath("//" + "|//".join(DROP_TAGS)):
        parent = node.getparent()
        if parent is not None:
            parent.remove(node)

    body = _pick_container(tree)
    if body is None:
        bodies = tree.xpath("//body")
        body = bodies[0] if bodies else tree
    return title, _collapse(body.text_content())


def _decode(raw: bytes, encoding: str | None) -> str:
    if not encoding or encoding.lower() in ("iso-8859-1", "latin-1", "ascii"):
        encoding = "utf-8"
    return raw.decode(encoding, errors="replace")


# ---------------- 页面内的「原始文件」链接 ----------------
# 报道页只写大盘数字，具体科目金额、条款原文、完整名单往往在它链到的
# 公告/年报/白皮书 PDF 里。这里只按结构特征（扩展名、锚文本、URL 路径）识别，
# 不认任何具体站点——换任何行业、任何语种都成立。

DOC_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv")
DOC_WORDS = (
    "公告", "年报", "年度报告", "中期报告", "中报", "季报", "财报", "业绩", "招股",
    "章程", "披露", "白皮书", "蓝皮书", "报告全文", "全文", "下载",
    "annual report", "interim report", "financial statement", "announcement",
    "filing", "prospectus", "white paper", "full report", "results",
)
DOC_LINK_LIMIT = 6


def _doc_links(text: str, base_url: str, focus: str = "", limit: int = DOC_LINK_LIMIT) -> list[dict]:
    """从 HTML 里挑出可能是「原始文件」的链接，按可能性排序返回。

    返回 [{"url": 绝对地址, "text": 锚文本}]。判定只看结构：
    扩展名像文档 +3、锚文本/路径含文档词 +2、命中 focus 关键词 +1，
    总分 >= 2 才收（导航栏里大量 "关于我们" 这类链接会被滤掉）。
    """
    if not text or "<a" not in text.lower():
        return []
    try:
        tree = LH.fromstring(text)
    except Exception:
        return []

    focus_terms = [w for w in re.split(r"[\s，。、,;；:：]+", focus or "") if len(w) >= 2]
    scored: list[tuple[int, dict]] = []
    seen: set[str] = set()

    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if not url.lower().startswith("http"):
            continue
        label = _collapse(node.text_content() or "")
        if len(label) > 80:
            continue
        path = urlparse(url).path.lower()
        haystack = f"{label} {path}".lower()

        score = 0
        if path.endswith(DOC_EXT):
            score += 3
        if any(word in haystack for word in DOC_WORDS):
            score += 2
        if focus_terms and any(term.lower() in haystack for term in focus_terms):
            score += 1
        if score < 2 or url in seen:
            continue
        seen.add(url)
        scored.append((score, {"url": url, "text": label[:80] or url.rsplit("/", 1)[-1][:60]}))

    scored.sort(key=lambda item: -item[0])
    return [item for _score, item in scored[:limit]]


_LIST_PAGE_WORDS = re.compile(r"下一页|下页|末页|尾页|更多|page|pager|分页", re.I)
_LIST_DATE_LABEL = re.compile(r"20\d{2}[-/年.]\d{1,2}")


def _list_links(text: str, base_url: str, limit: int = 8) -> list[dict]:
    """从列表/归档页挑出「条目」和「分页」链接，供逐条核对和继续翻页。

    只看链接结构：锚文本带日期或路径带年月目录的是条目，锚文本/参数带
    下一页/page 的是分页。不依赖任何站点名或题目实体，列表页通用。
    """
    if not text or "<a" not in text.lower():
        return []
    try:
        tree = LH.fromstring(text)
    except Exception:
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if not url.lower().startswith("http"):
            continue
        label = _collapse(node.text_content() or "")
        parsed = urlparse(url)
        path = (parsed.path or "").lower()
        query = (parsed.query or "").lower()
        if _LIST_PAGE_WORDS.search(label) or "page=" in query or re.search(r"/page/\d+", path):
            kind = "分页"
        elif _LIST_DATE_LABEL.search(label) or re.search(r"/20\d{2}[/-]?\d{2}/", path):
            kind = "条目"
        else:
            continue
        if url in seen:
            continue
        seen.add(url)
        rows.append(
            {"url": url, "text": label[:60] or url.rsplit("/", 1)[-1][:50], "kind": kind}
        )
    return rows[:limit]


# ---------------------------------------------------------------- 列表/归档页条目
# 列表页（通知公告、归档、榜单）的条目全是链接，文本密度很低，
# _pick_container 会把它整块跳过、只留下导航栏——模型看不到任何日期和标题。
# 这里单独从结构里抽「日期 + 标题 + 链接」条目，补回正文，供按区间计数/筛选。

_ENTRY_DATE_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?")
_LIST_ENTRY_LIMIT = 25
_ENTRY_BLOCK_TAGS = {"li", "tr", "dd", "dt", "td", "p", "div"}
_ENTRY_STOP_TAGS = {"body", "html", "ul", "ol", "table", "tbody", "section", "main", "article"}
_PAGER_MAX_RE = re.compile(r"(?:list|index|page|pager)[^0-9]{0,4}(\d{1,4})", re.I)


def _norm_entry_date(year: str, month: str, day: str) -> str:
    try:
        y, m, d = int(year), int(month), int(day)
    except (TypeError, ValueError):
        return ""
    if not (2000 <= y <= 2100 and 1 <= m <= 12 and 1 <= d <= 31):
        return ""
    return f"{y:04d}-{m:02d}-{d:02d}"


def _list_entries(text: str, base_url: str, limit: int = _LIST_ENTRY_LIMIT) -> list[dict]:
    """从列表/归档页 HTML 抽出「日期 + 标题 + 链接」条目。

    只看结构：锚点本身或最近 4 层小块容器（li/tr/dd/div/td）里要有完整年月日；
    导航、分页、栏目入口这类没有日期的链接不算条目。不依赖任何站点名。
    """
    if not text or "<a" not in text.lower():
        return []
    try:
        tree = LH.fromstring(text)
    except Exception:
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if not url.lower().startswith("http"):
            continue
        label = _collapse(node.text_content() or "").strip()
        if not label or len(label) > 140:
            continue
        found = _ENTRY_DATE_RE.search(label)
        if not found:
            cur = node
            for _ in range(5):
                parent = cur.getparent()
                if parent is None:
                    break
                tag = parent.tag if isinstance(parent.tag, str) else ""
                if tag in _ENTRY_STOP_TAGS:
                    break
                cur = parent
                if tag not in _ENTRY_BLOCK_TAGS:
                    continue
                snippet = _collapse(cur.text_content() or "")
                if len(snippet) > 260:
                    break
                hit = _ENTRY_DATE_RE.search(snippet)
                if hit:
                    found = hit
                    break
        if not found:
            continue
        date = _norm_entry_date(*found.groups())
        if not date or url in seen:
            continue
        seen.add(url)
        rows.append({"date": date, "title": label[:120], "url": url})
    rows.sort(key=lambda item: item["date"], reverse=True)
    return rows[:limit]


def _list_page_block(entries: list[dict]) -> str:
    lines = "\n".join(
        f"{item['date']} | {item['title']} | {item['url']}"
        for item in entries[: _LIST_ENTRY_LIMIT]
    )
    return (
        f"【本页列表条目（{len(entries)} 条，日期 | 标题 | 链接）】\n"
        f"{lines}\n\n"
    )


def _pager_meta(url: str, list_links: list[dict]) -> dict:
    """当前页与栏目总页数（从列表页自身的页码链接推断，供上层提示直达目标页）。"""
    pages: list[int] = []
    for item in list_links or []:
        match = _PAGER_MAX_RE.search(item.get("url", ""))
        if match:
            try:
                pages.append(int(match.group(1)))
            except ValueError:
                pass
    current = 0
    match = _PAGER_MAX_RE.search(url or "")
    if match:
        try:
            current = int(match.group(1))
        except ValueError:
            current = 0
    total = max(pages) if pages else 0
    if total and current:
        total = max(total, current)
    return {"current": current, "total": total}


# 页面内容图：按 URL 路径/alt 的结构特征打分，不依赖任何站点词表或题目实体。
# 图标、头像、banner、追踪像素、分享按钮这类装饰图一律排除，只留可能承载信息的内容图。
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".svg")
IMAGE_NOISE_WORDS = (
    "logo", "icon", "avatar", "sprite", "banner", "bg-", "/bg", "background",
    "placeholder", "spacer", "pixel", "tracking", "beacon", "blank", "loading",
    "gradient", "arrow", "/btn", "button", "emoticon", "qrcode", "qr_code",
    "qr-", "share", "wechat", "weibo", "facebook", "twitter", "gift", "ad-",
)
PAGE_IMAGE_LIMIT = 6


def _image_url(src: str, base_url: str) -> str:
    """把 img 的各种延迟加载属性里的地址规范成绝对 http(s) URL。"""
    src = (src or "").strip()
    if not src or src.startswith(("data:", "blob:", "javascript:", "#")):
        return ""
    # srcset 可能是 "a.png 1x, b.png 2x"，取最后一个（通常是最大尺寸）
    if "," in src and " " in src:
        src = src.rsplit(",", 1)[-1].strip().split(" ")[0]
    url = urljoin(base_url, src).split("#")[0]
    return url if url.lower().startswith("http") else ""


def _page_images(
    text: str, base_url: str, focus: str = "", limit: int = PAGE_IMAGE_LIMIT
) -> list[dict]:
    """从 HTML 里挑出可能是「正文配图」的图片，按可能性排序。

    判定只看结构：og:image +4、img 有足够宽高 +2、alt 有描述 +1、
    位于 article/main 容器内 +1、命中 focus 关键词 +2；路径/alt 含装饰词直接排除。
    """
    if not text or "<img" not in text.lower() and "og:image" not in text.lower():
        return []
    try:
        tree = LH.fromstring(text)
    except Exception:
        return []

    focus_terms = [w for w in re.split(r"[\s，。、,;；:：]+", focus or "") if len(w) >= 2]
    scored: list[tuple[int, dict]] = []
    seen: set[str] = set()

    # 先挖 head 里的社交分享图：这类图是发布方指定的正文主图
    for meta in tree.xpath('//meta[@property="og:image" or @name="twitter:image"]'):
        url = _image_url(meta.get("content") or "", base_url)
        if url and url not in seen:
            seen.add(url)
            scored.append((4, {"url": url, "alt": "页面主图"}))

    # 删掉导航/页脚/侧栏再取 img：这些区域的图几乎全是 logo 和广告
    for node in tree.xpath("//" + "|//".join(DROP_TAGS)):
        parent = node.getparent()
        if parent is not None:
            parent.remove(node)

    for node in tree.xpath("//img"):
        src = (
            node.get("src")
            or node.get("data-src")
            or node.get("data-original")
            or node.get("data-lazy-src")
            or node.get("data-echo")
            or ""
        )
        url = _image_url(src, base_url)
        if not url or url in seen:
            continue
        path = urlparse(url).path.lower()
        alt = _collapse(node.text_content() or "")
        # 无扩展名又不像图片路径的，多半是占位符或接口，不收
        if not path.endswith(IMAGE_EXT) and "image" not in path and "img" not in path:
            continue
        haystack = f"{path} {alt}".lower()
        if any(word in haystack for word in IMAGE_NOISE_WORDS):
            continue
        width = node.get("width") or ""
        height = node.get("height") or ""
        try:
            width_n, height_n = int(re.sub(r"\D", "", width) or 0), int(re.sub(r"\D", "", height) or 0)
        except ValueError:
            width_n = height_n = 0
        # 明确标成小尺寸的是图标，不是内容图
        if (0 < width_n < 60) or (0 < height_n < 60):
            continue
        score = 1
        if width_n >= 200 or height_n >= 200:
            score += 2
        if len(alt) >= 4:
            score += 1
        if any(ancestor.tag in ("article", "main", "figure") for ancestor in node.iterancestors()):
            score += 1
        if focus_terms and any(term.lower() in haystack for term in focus_terms):
            score += 2
        seen.add(url)
        scored.append((score, {"url": url, "alt": alt[:60]}))

    scored.sort(key=lambda item: -item[0])
    return [item for _score, item in scored[:limit]]


def _quality(chars: int, paragraphs: int) -> str:
    if chars >= 1200 and paragraphs >= 5:
        return "high"
    if chars >= 400:
        return "medium"
    return "low"


def _to_simplified(text: str) -> str:
    """繁转简，只在长度不变时使用（逐字替换，索引可一一对应）。"""
    try:
        from zhconv import convert

        converted = convert(text, "zh-cn")
        return converted if len(converted) == len(text) else text
    except Exception:
        return text


# 中英/简繁常用财务术语对照：题干用中文问，原始公告/财报往往是英文或繁体，
# 只按中文字面定位会整篇失配。只做通用术语映射，不含任何题目实体。
FOCUS_GLOSSARY = (
    ("上市", "listing"),
    ("招股", "ipo"),
    ("中期", "interim"),
    ("年度", "annual"),
    ("全年", "annual"),
    ("業績", "results"),
    ("业绩", "results"),
    ("報告", "report"),
    ("报告", "report"),
    ("年報", "annual report"),
    ("年报", "annual report"),
    ("中報", "interim report"),
    ("中报", "interim report"),
    ("開支", "expenses"),
    ("开支", "expenses"),
    ("費用", "expenses"),
    ("费用", "expenses"),
    ("支出", "expenses"),
    ("營業收入", "revenue"),
    ("营业收入", "revenue"),
    ("營收", "revenue"),
    ("营收", "revenue"),
    ("收入", "revenue"),
    ("淨利潤", "net profit"),
    ("净利润", "net profit"),
    ("利潤", "profit"),
    ("利润", "profit"),
    ("毛利", "gross profit"),
    ("虧損", "loss"),
    ("亏损", "loss"),
    ("成本", "cost"),
    ("研發", "research and development"),
    ("研发", "research and development"),
    ("銷售", "sales"),
    ("销售", "sales"),
    ("資產", "assets"),
    ("资产", "assets"),
    ("負債", "liabilities"),
    ("负债", "liabilities"),
)


def expand_focus_terms(focus: str) -> list[str]:
    """把 focus 拆成定位词，并补上通用财务术语的英文/繁体写法。

    例如「上市开支」→ 原词 + listing + expenses + 「listing expenses」：
    英文公告里只有连续短语「Listing expenses」这一行才定位得到，
    逐词拆开反而会命中一堆无关段落。
    """
    raw_keys = [
        part.strip()
        for part in re.split(r"[\s,，、;；|/]+", focus or "")
        if len(part.strip()) >= 2
    ]
    keys: list[str] = []
    for key in raw_keys:
        lowered = key.lower()
        if lowered not in keys:
            keys.append(lowered)
        hits: list[tuple[int, str]] = []
        for zh, en in FOCUS_GLOSSARY:
            start = key.find(zh)
            if start >= 0:
                hits.append((start, en))
        hits.sort(key=lambda item: item[0])
        words: list[str] = []
        for _pos, en in hits:
            if not words or words[-1] != en:
                words.append(en)
        for word in words:
            if word not in keys:
                keys.append(word)
        if len(words) >= 2:
            phrase = " ".join(words)
            if phrase not in keys:
                keys.append(phrase)
    return keys


def _focus_window(text: str, focus: str, max_chars: int) -> str:
    """长文（PDF / 公告）里只留命中关键词的段落。

    财报一页几十行数字，整篇塞进上下文会把关键那行挤出窗口；
    围绕每个命中点取上下文再拼起来，既省 token 又不丢原文表述。
    香港/台湾文档多用繁体或英文（「開支」「Listing expenses」），
    匹配前统一成简体、忽略大小写，中文术语再展开成英文对应词。
    """
    keys = expand_focus_terms(focus)
    if not keys or not text:
        return text[:max_chars]
    haystack = _to_simplified(text)
    # 先找完整术语/短语，找不到再逐级缩短：英文公告里 expenses 这种短词会反复出现，
    # 优先用「listing expenses」「interim results」整条短语定位，才不会被无关段落带偏。
    ordered = sorted(keys, key=len, reverse=True)
    attempts: list[str] = []
    for key in ordered:
        plain = _to_simplified(key).lower()
        if len(plain) >= 2 and plain not in attempts:
            attempts.append(plain)
    for key in ordered:
        plain = _to_simplified(key).lower()
        for size in (4, 3, 2):
            piece = plain[:size]
            if 2 <= len(piece) < len(plain) and piece not in attempts:
                attempts.append(piece)
    spans: list[tuple[int, int]] = []
    matched_keys = 0
    for key in attempts:
        pattern = re.compile(re.escape(key), re.IGNORECASE)
        fresh: list[tuple[int, int]] = []
        for found in pattern.finditer(haystack):
            hit = found.start()
            fresh.append((max(0, hit - 260), min(len(text), hit + 460)))
            if len(spans) + len(fresh) >= 8 or len(fresh) >= 4:
                break
        if fresh:
            spans.extend(fresh)
            matched_keys += 1
            if matched_keys >= 2 or len(spans) >= 4:
                break
    if not spans:
        return text[:max_chars]
    spans.sort()
    merged: list[list[int]] = []
    for begin, end in spans:
        if merged and begin <= merged[-1][1] + 80:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([begin, end])
    pieces = [text[begin:end] for begin, end in merged]
    joined = "\n…\n".join(pieces)
    return joined[:max_chars] if len(joined) > max_chars else joined


def _pdf_text(raw: bytes, focus: str = "", max_chars: int = 6000) -> tuple[str, str]:
    """用 pdftotext 抽 PDF 文本。

    财报、政府公告、标准与决议文本基本都是 PDF，之前直接按"不支持的内容类型"拒掉，
    等于把最权威的一手材料挡在门外。系统自带 poppler 时走本地解析，零依赖。
    """
    if not shutil.which("pdftotext"):
        return "", ""
    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
            handle.write(raw)
            path = handle.name
        completed = subprocess.run(
            ["pdftotext", "-layout", "-f", "1", "-l", "80", path, "-"],
            capture_output=True,
            timeout=45,
        )
        text = completed.stdout.decode("utf-8", "ignore")
    except (OSError, subprocess.SubprocessError):
        return "", ""
    finally:
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    text = _collapse(text)
    if not text:
        return "", ""
    return text, _focus_window(text, focus, max_chars)


# ---------------------------------------------------------------- 本轮熔断
# 一个进程通常只处理一道题。同一域名连续打不开（DNS 不可达、403、超时）时，
# 再试只是把时间预算烧在同一个坑里；代理服务本身不可达时同理。
# 这些状态按进程存活，不跨题复用，也不写盘。
_HOST_FAILS: dict[str, dict] = {}
HOST_FAIL_LIMIT = 2
HOST_FAIL_TTL = 180.0

_PROXY_STATE = {"fails": 0, "ts": 0.0}
PROXY_FAIL_LIMIT = 1


def _host_state(host: str) -> dict | None:
    state = _HOST_FAILS.get(host)
    if not state:
        return None
    if time.time() - state.get("ts", 0) > HOST_FAIL_TTL:
        _HOST_FAILS.pop(host, None)
        return None
    return state


def _note_host_fail(host: str, reason: str, hard: bool = False) -> None:
    """记一次域名失败。hard=True 表示连接层不可达，一次即熔断。"""
    state = _HOST_FAILS.setdefault(host, {"count": 0, "ts": 0.0, "reason": ""})
    state["count"] += HOST_FAIL_LIMIT if hard else 1
    state["ts"] = time.time()
    state["reason"] = reason[:60]


def _proxy_text(url: str, timeout: float = 15.0) -> dict | None:
    """最后一道兜底：让公开的文本提取代理去读被反爬挡住的页面。

    只对站点的公开页面做一次额外尝试，拿到的同样是页面原文，
    与搜索引擎摘要一样属于"第三方抓取"，不涉及模型调用。
    代理自身不可达时熔断，避免每次抓取都白等一个连接超时。
    """
    if _PROXY_STATE["fails"] >= PROXY_FAIL_LIMIT:
        return None
    try:
        response = requests.get(
            f"https://r.jina.ai/{url}",
            headers={"User-Agent": USER_AGENT, "Accept": "text/plain"},
            # 连接 2.5s 就够判断代理是否可达：代理只在"站点被反爬挡住"时才用，
            # 预算有限，不能在这里白等一个 10s 连接超时。
            timeout=(2.5, min(8.0, timeout)),
        )
        response.raise_for_status()
        text = _clean_lines(_collapse(response.text))
    except requests.RequestException:
        # 连接层失败说明代理本身够不着，连续两次就整轮不再尝试
        _PROXY_STATE["fails"] += 1
        _PROXY_STATE["ts"] = time.time()
        return None
    if len(text) < 200:
        return None
    return {
        "ok": True,
        "url": url,
        "status": response.status_code,
        "content_type": "text/plain",
        "title": "",
        "chars": len(text),
        "paragraphs": text.count("\n") + 1,
        "quality": _quality(len(text), text.count("\n") + 1),
        "truncated": False,
        "text": text,
        "via": "proxy",
    }


# ---------------------------------------------------------------- Firecrawl 渲染降级
# 反爬 403/429、JS 渲染空壳（抖音/微博长文/SPA）站点，requests 拿不到正文时，
# 用 Firecrawl v2 scrape 渲染一次（1 credit/页）。只在快失败场景触发并带熔断，
# 不会给正常页面增加 credit 消耗，也不拖慢能直接抓通的页面。
FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v2/scrape"
_FC_SCRAPE_STATE = {"dead_until": 0.0, "reason": "", "key": ""}
_FC_SCRAPE_CACHE: dict[str, tuple[float, dict | None]] = {}
FC_SCRAPE_TTL = 300.0
FC_SCRAPE_DEAD_CODES = (401, 402, 403, 429, 432, 433)


def _firecrawl_key() -> str:
    key = (os.environ.get("FIRECRAWL_API_KEY") or "").strip()
    if key:
        return key
    try:
        from core.config import load_env_file

        load_env_file()
        key = (os.environ.get("FIRECRAWL_API_KEY") or "").strip()
        if key:
            return key
    except Exception:
        pass
    # 兜底直接读项目根 .env（插件单测/离线运行没有 core 时）
    env_file = Path(__file__).resolve().parent.parent / ".env"
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("FIRECRAWL_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _note_fc_scrape_dead(status: int, message: str = "") -> None:
    if status in FC_SCRAPE_DEAD_CODES:
        _FC_SCRAPE_STATE["dead_until"] = time.time() + 1800
        _FC_SCRAPE_STATE["reason"] = (message or f"HTTP {status}")[:60]


def _firecrawl_scrape(url: str, timeout: float = 8.0) -> dict | None:
    """用 Firecrawl 渲染抓取页面正文（markdown），任何失败都返回 None 不影响主链路。"""
    key = _firecrawl_key()
    if not key:
        return None
    if _FC_SCRAPE_STATE["key"] and _FC_SCRAPE_STATE["key"] != key:
        _FC_SCRAPE_STATE.update({"dead_until": 0.0, "reason": ""})
    _FC_SCRAPE_STATE["key"] = key
    if _FC_SCRAPE_STATE["dead_until"] > time.time():
        return None
    cached = _FC_SCRAPE_CACHE.get(url)
    if cached and time.time() - cached[0] < FC_SCRAPE_TTL:
        return dict(cached[1]) if cached[1] else None
    payload = {
        "url": url,
        "formats": ["markdown"],
        "onlyMainContent": True,
        "waitFor": 1800,
        "timeout": int(max(5000, min(float(timeout), 25.0) * 1000)),
        "blockAds": True,
        "removeBase64Images": True,
    }
    try:
        response = requests.post(
            FIRECRAWL_SCRAPE_URL,
            json=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=max(5.0, min(float(timeout), 20.0)),
        )
        status = int(response.status_code)
        body = response.json() if response.content else {}
        if status >= 400 or (isinstance(body, dict) and body.get("success") is False):
            message = ""
            if isinstance(body, dict):
                message = str(body.get("error") or body.get("message") or "")
            _note_fc_scrape_dead(status, message)
            _FC_SCRAPE_CACHE[url] = (time.time(), None)
            return None
    except Exception:
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, list):
        data = data[0] if data and isinstance(data[0], dict) else {}
    if not isinstance(data, dict):
        return None
    markdown = (data.get("markdown") or data.get("content") or "").strip()
    if len(markdown) < 120:
        _FC_SCRAPE_CACHE[url] = (time.time(), None)
        return None
    text = _clean_lines(_collapse(markdown))
    if len(text) < 60:
        _FC_SCRAPE_CACHE[url] = (time.time(), None)
        return None
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    page = {
        "ok": True,
        "url": url,
        "status": 200,
        "content_type": "text/markdown",
        "title": str(metadata.get("title") or "").strip(),
        "chars": len(text),
        "paragraphs": text.count("\n") + 1,
        "quality": _quality(len(text), text.count("\n") + 1),
        "truncated": False,
        "text": text,
        "via": "firecrawl",
    }
    _FC_SCRAPE_CACHE[url] = (time.time(), page)
    return dict(page)


# ---------------------------------------------------------------- 站点适配表
# JS 渲染 / 强反爬的站点，正文抓下来只有骨架或直接 403，改走它自己的公开 JSON 接口。
#
# 这是「能力表」而不是「题目表」：只描述"哪类页面该换哪个数据通道"，
# 与具体题干无关；新增站点加一条数据即可，判断逻辑不需要改。
# 未登记的站点走通用兜底：移动端 UA → 文本代理 → 正文/PDF 抽取。
SITE_ADAPTERS: tuple[dict, ...] = (
    {
        "host": "zhihu.com",
        "path_prefix": "/people/",
        "token_re": r"^/people/([^/?#]+)",
        "api": "https://www.zhihu.com/api/v4/members/{token}",
        "query": "include=answer_count,articles_count,follower_count,voteup_count",
        "label": "个人主页",
    },
    {
        "host": "zhihu.com",
        "path_prefix": "/question/",
        "token_re": r"^/question/(\d+)",
        "api": "https://www.zhihu.com/api/v4/questions/{token}",
        "query": "include=answer_count,follower_count,visit_count",
        "label": "问题页",
    },
    {
        "host": "zhihu.com",
        "path_prefix": "/answer/",
        "token_re": r"^/answer/(\d+)",
        "api": "https://www.zhihu.com/api/v4/answers/{token}",
        "query": "include=voteup_count,comment_count,thanks_count",
        "label": "回答页",
    },
)

# 只对移动端 UA 放行的站点（桌面 UA 直接 403）。同样是域名级规则，与题目无关。
MOBILE_UA_HOSTS = (
    "zhihu.com",
    "weibo.com",
    "weibo.cn",
    "xiaohongshu.com",
    "douban.com",
    "tieba.baidu.com",
    "douyin.com",
    "iesdouyin.com",
)

# 正文短于这个长度时，认为抓到的是 JS 骨架而非正文，值得走一次接口兜底
SKELETON_CHARS = 1500


def _match_adapter(url: str) -> tuple[dict | None, str]:
    """按站点适配表把页面 URL 映射到该站的公开 JSON 接口。"""
    parsed = urlparse(url or "")
    host = (parsed.netloc or "").lower()
    path = parsed.path or "/"
    for spec in SITE_ADAPTERS:
        if not host.endswith(spec["host"]):
            continue
        if not path.startswith(spec["path_prefix"]):
            continue
        found = re.search(spec["token_re"], path)
        if not found:
            continue
        target = spec["api"].format(token=found.group(1))
        if spec.get("query"):
            target = f"{target}?{spec['query']}"
        return spec, target
    return None, ""


def _wants_mobile_ua(url: str) -> bool:
    host = (urlparse(url or "").netloc or "").lower()
    return any(host == item or host.endswith("." + item) for item in MOBILE_UA_HOSTS)


def _json_fallback(url: str, timeout: float):
    """反爬/JS 渲染站点的通用回退：改调该站公开 JSON 接口。

    只换数据通道，不做任何答案加工。
    """
    _spec, target = _match_adapter(url)
    if not target:
        return None
    try:
        response = requests.get(
            target,
            headers={"User-Agent": ANTI_BOT_UA, "Accept": "application/json"},
            timeout=(5, timeout),
        )
        response.raise_for_status()
        return response
    except requests.RequestException:
        return None


def _flatten_json(data, prefix: str = "", depth: int = 0) -> list[str]:
    """把 JSON 压成 key: value 的清单。

    接口返回的字段顺序经常把关键数字埋在里面，缩进打印后又占满上下文；
    只保留标量字段、按层展开，让编号、日期、金额这类值一眼可见。
    """
    lines: list[str] = []
    if depth > 2:
        return lines
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, dict):
                lines.extend(_flatten_json(value, f"{prefix}{key}.", depth + 1))
            elif isinstance(value, list):
                for position, item in enumerate(value[:5], 1):
                    lines.extend(_flatten_json(item, f"{prefix}{key}[{position}].", depth + 1))
            else:
                text = str(value).strip()
                if not text or text.lower() in ("none", "null", "false", "0"):
                    continue
                if len(text) > 160:
                    text = text[:160] + "…"
                lines.append(f"{prefix}{key}: {text}")
    elif isinstance(data, list):
        for position, item in enumerate(data[:5], 1):
            lines.extend(_flatten_json(item, f"{prefix}[{position}].", depth + 1))
    return lines


def fetch(url: str, max_chars: int = 4000, timeout: float = 20.0, focus: str = "") -> dict:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "ok": False,
            "url": url,
            "error": "URL 无效：只接受 http:// 或 https:// 开头的绝对地址",
        }

    max_chars = max(500, min(int(max_chars or 4000), 20000))
    started = time.perf_counter()
    host = (parsed.netloc or "").lower()
    # 同一域名本轮已连续失败：直接回一条可执行的提示，让模型换来源，
    # 而不是把时间预算反复耗在同一个打不开的站点上。
    state = _host_state(host)
    if state and state["count"] >= HOST_FAIL_LIMIT:
        return {
            "ok": False,
            "url": url,
            "error": (
                f"{host} 本轮已连续 {state['count']} 次打不开（{state['reason']}）。"
                "不要再抓这个域名，换一个来源继续核对。"
            ),
            "dead_host": True,
            "elapsed_ms": 0,
        }
    # 部分站点只对移动端 UA 放行（桌面 UA 必 403），按域名级规则切换
    agent_ua = ANTI_BOT_UA if _wants_mobile_ua(url) else USER_AGENT

    def _get(ua: str):
        response = requests.get(
            url,
            headers={
                "User-Agent": ua,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
            timeout=(4, timeout),
            stream=True,
            allow_redirects=True,
        )
        response.raise_for_status()
        return response

    response = None
    error_text = ""
    hard_fail = False
    try:
        response = _get(agent_ua)
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
        error_text = f"{type(exc).__name__}: {exc}"
        # 连接层失败（DNS 解析不了、端口不通）在本机是持续性的，一次就够判定
        hard_fail = isinstance(exc, requests.ConnectionError)
        # 只有"被挡住"才值得换身份重试；404 再试也是白花时间
        if status in (401, 403, 429) and agent_ua != ANTI_BOT_UA:
            try:
                response = _get(ANTI_BOT_UA)
            except requests.RequestException as second:
                error_text = f"{type(second).__name__}: {second}"
                hard_fail = hard_fail or isinstance(second, requests.ConnectionError)
        if response is None:
            response = _json_fallback(url, timeout)
        if response is None:
            # 站点级反爬（政务站、百科、强反爬站点常见）：交给文本代理读一次
            proxied = _proxy_text(url, timeout)
            if proxied is not None:
                focused = _focus_window(proxied["text"], focus, max(max_chars, 6000))
                proxied["chars"] = len(proxied["text"])
                proxied["text"] = focused[:max_chars]
                proxied["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
                return proxied
            # 反爬 403/429/429 限流/超时：再用 Firecrawl 渲染抓一次（1 credit，带熔断）
            scraped = _firecrawl_scrape(url, timeout=min(8.0, max(4.0, timeout * 0.6)))
            if scraped is not None:
                _HOST_FAILS.pop(host, None)
                scraped["text"] = _focus_window(
                    scraped["text"], focus, max(max_chars, 6000)
                )[:max_chars]
                scraped["chars"] = len(scraped["text"])
                scraped["paragraphs"] = scraped["text"].count("\n") + 1
                scraped["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
                return scraped
            _note_host_fail(host, error_text, hard=hard_fail or status in (401, 403, 429))
            return {
                "ok": False,
                "url": url,
                "error": f"{error_text}（换一个来源继续核对，不要重复该域名）",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }

    _HOST_FAILS.pop(host, None)  # 这次能读通，清掉该域名的失败计数
    content_type = (response.headers.get("Content-Type") or "").lower()
    is_pdf = (
        "application/pdf" in content_type
        or parsed.path.lower().endswith(".pdf")
        or "pdf" in content_type
    )
    chunks: list[bytes] = []
    total = 0
    download_truncated = False
    pdf_cap = 12_000_000 if is_pdf else MAX_BYTES
    try:
        for chunk in response.iter_content(64 * 1024):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= pdf_cap:
                download_truncated = True
                break
    finally:
        response.close()
    raw = b"".join(chunks)

    # PDF 先接住：财报/公告/决议多半只有 PDF，拒掉等于丢掉一手材料
    if is_pdf or raw[:5] == b"%PDF-":
        pdf_text, focused = _pdf_text(raw, focus=focus, max_chars=max(max_chars, 6000))
        if pdf_text:
            name = parsed.path.rsplit("/", 1)[-1] or "document.pdf"
            return {
                "ok": True,
                "url": response.url,
                "status": response.status_code,
                "content_type": "application/pdf",
                "title": name,
                "chars": len(focused or pdf_text),
                "paragraphs": (focused or pdf_text).count("\n") + 1,
                "quality": _quality(len(focused or pdf_text), (focused or pdf_text).count("\n") + 1),
                "truncated": True,
                "text": (focused or pdf_text)[:max_chars],
                "pdf_pages_text": len(pdf_text),
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        return {
            "ok": False,
            "url": response.url,
            "status": response.status_code,
            "error": "PDF 文本抽取失败（可能是扫描件）",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    looks_html = b"<html" in raw[:2000].lower() or b"<!doctype" in raw[:2000].lower()
    if not looks_html and any(
        content_type.startswith(binary) for binary in BINARY_TYPES
    ):
        return {
            "ok": False,
            "url": response.url,
            "status": response.status_code,
            "error": f"不支持的内容类型：{content_type.split(';')[0] or 'unknown'}",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    title = ""
    doc_links: list[dict] = []
    page_images: list[dict] = []
    list_links: list[dict] = []
    list_entries: list[dict] = []
    via = ""
    try:
        if "json" in content_type:
            data = json.loads(_decode(raw, response.encoding))
            flat = _flatten_json(data)
            text = "\n".join(flat) if flat else json.dumps(data, ensure_ascii=False)
        elif "html" in content_type or "xml" in content_type or looks_html:
            markup = _decode_html(raw, response.encoding)
            title, text = _extract_html(markup)
            doc_links = _doc_links(markup, response.url, focus)
            page_images = _page_images(markup, response.url, focus)
            list_links = _list_links(markup, response.url)
            list_entries = _list_entries(markup, response.url)
        else:
            text = _collapse(_decode(raw, response.encoding))
    except Exception as exc:
        return {
            "ok": False,
            "url": response.url,
            "status": response.status_code,
            "error": f"解析失败：{type(exc).__name__}: {exc}",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    text = _clean_lines(_collapse(text))

    # 列表/归档页的条目都是链接，正文提取会只留导航栏：把条目块补回正文开头。
    if len(list_entries) >= 3:
        in_text = sum(1 for item in list_entries if item["date"] in text)
        if len(text) < 1500 or in_text < len(list_entries) / 2:
            text = _list_page_block(list_entries) + text

    # 页面正文过短 = 抓到的是 JS 骨架而非内容；若该站点在适配表里，改取其公开 JSON 接口
    if len(text) < SKELETON_CHARS:
        spec, _api = _match_adapter(url)
        if spec:
            extra = _json_fallback(url, timeout)
            if extra is not None:
                try:
                    payload = json.loads(_decode(extra.content, extra.encoding))
                    flat = _flatten_json(payload)
                    if flat:
                        label = spec.get("label") or "该页面"
                        text = f"（{label}为 JS 渲染，以下取自公开 JSON 接口）\n" + "\n".join(flat)
                        title = payload.get("name") or title
                        via = "json"
                except Exception:
                    pass
        # 仍是空壳（抖音/微博/SPA 等）：用 Firecrawl 渲染抓一次
        if len(text) < 600:
            scraped = _firecrawl_scrape(url, timeout=min(8.0, max(4.0, timeout * 0.6)))
            if scraped and len(scraped.get("text") or "") > len(text):
                text = scraped["text"]
                title = scraped.get("title") or title
                via = "firecrawl"

    total_chars = len(text)
    paragraphs = text.count("\n") + 1 if text else 0
    truncated = total_chars > max_chars or download_truncated
    visible = text[:max_chars]

    result = {
        "ok": True,
        "url": response.url,
        "status": response.status_code,
        "content_type": content_type.split(";")[0] or "unknown",
        "title": title,
        "chars": total_chars,
        "paragraphs": paragraphs,
        "quality": _quality(total_chars, paragraphs),
        "truncated": truncated,
        "text": visible,
        "doc_links": doc_links,
        "page_images": page_images,
        "list_links": list_links,
        "list_entries": list_entries,
        "list_meta": _pager_meta(response.url, list_links),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
    if via:
        result["via"] = via
    return result


def fetch_best(
    urls: list[str],
    max_chars: int = 3000,
    timeout: float = 18.0,
    tries: int = 3,
    min_chars: int = 200,
    on_attempt=None,
    parallel: bool = True,
    focus: str = "",
) -> dict:
    """并行试抓多个候选，按原始顺序返回第一个正文可用的页面。

    搜索首条经常是聚合站/已删除页面（404/403）或 JS 空壳（200 但没正文），
    单抓首条会让整条链断在最后一步。并发抓取后再按顺序挑合格者：
    既保留“优先用排名靠前的结果”，又不会为一条超时等满整轮。
    """
    candidates = [url for url in (urls or []) if (url or "").strip()][: max(1, tries)]
    if not candidates:
        return {
            "ok": False,
            "error": "没有可抓取的 URL",
            "attempts": [],
            "tried": 0,
        }

    pages: list[dict | None] = [None] * len(candidates)
    if parallel and len(candidates) > 1:
        # 同样不用 with：慢站点会拖住整个抓取阶段，超时后让它自己在后台收尾。
        # 关键点：一旦拿到一份合格正文，只再给 1.5s 宽限就收工，
        # 不为了"万一排名第一的更好"死等到 timeout（实测白等 20s）。
        pool = ThreadPoolExecutor(max_workers=len(candidates))
        try:
            futures = {
                pool.submit(fetch, url, max_chars, timeout, focus): position
                for position, url in enumerate(candidates)
            }
            pending = set(futures)
            deadline = time.monotonic() + timeout + 3
            got_usable = False
            while pending:
                slice_timeout = 1.5 if got_usable else max(0.2, deadline - time.monotonic())
                done, pending = wait(pending, timeout=slice_timeout, return_when=FIRST_COMPLETED)
                if not done:
                    break
                for future in done:
                    position = futures[future]
                    try:
                        pages[position] = future.result()
                    except Exception as exc:
                        pages[position] = {
                            "ok": False,
                            "url": candidates[position],
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    page = pages[position] or {}
                    if page.get("ok") and page.get("chars", 0) >= min_chars:
                        got_usable = True
                if time.monotonic() >= deadline:
                    break
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    else:
        for position, url in enumerate(candidates):
            pages[position] = fetch(url, max_chars=max_chars, timeout=timeout, focus=focus)

    attempts: list[dict] = []
    chosen: dict | None = None
    chosen_index = 0
    best_fallback: dict | None = None

    for index, page in enumerate(pages):
        if page is None:
            page = {"ok": False, "url": candidates[index], "error": "抓取失败"}
        usable = bool(page.get("ok")) and page.get("chars", 0) >= min_chars
        if page.get("ok") and page.get("chars", 0) > (best_fallback or {}).get("chars", 0):
            best_fallback = page
        attempt = {
            "url": page.get("url") or candidates[index],
            "ok": usable,
            "status": page.get("status"),
            "chars": page.get("chars", 0),
            "quality": page.get("quality", ""),
            "elapsed_ms": page.get("elapsed_ms", 0),
            "error": page.get("error", ""),
        }
        attempts.append(attempt)
        if on_attempt is not None:
            try:
                on_attempt(attempt)
            except Exception:
                pass
        if usable and chosen is None:
            chosen = page
            chosen_index = index

    if chosen is not None:
        result = dict(chosen)
        result["attempts"] = attempts
        result["tried"] = chosen_index + 1
        for index, attempt in enumerate(attempts):
            attempt["picked"] = index == chosen_index
        return result

    # 全部没达到 min_chars：如果有一条抓到了少量正文，降级返回，别让上层彻底没料
    if best_fallback is not None and best_fallback.get("chars", 0) >= 80:
        result = dict(best_fallback)
        result["ok"] = True
        result["quality"] = "low"
        result["attempts"] = attempts
        result["tried"] = len(attempts)
        result["degraded"] = True
        for attempt in attempts:
            attempt["picked"] = attempt["chars"] == best_fallback.get("chars", 0)
        return result

    last = pages[-1] if pages else {}
    result = dict(last or {})
    result["ok"] = False
    result["attempts"] = attempts
    result["tried"] = len(attempts)
    if not result.get("error"):
        result["error"] = f"前 {len(attempts)} 条结果都没有可用正文"
    return result


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else "https://www.python.org/downloads/"
    page = fetch(target)
    if page["ok"]:
        print(f"标题：{page['title']}")
        print(
            f"URL：{page['url']}  状态：{page['status']}  "
            f"字数：{page['chars']}  质量：{page.get('quality')}"
        )
        print(page["text"][:800])
    else:
        print("抓取失败：", page["error"])
