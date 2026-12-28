"""web_fetch：抓取网页并提取可读正文（虚拟机版）。

特性：
- 流式下载，最多读取 2 MB，避免大文件占内存
- 并行试抓多个候选 URL，第一个正文够用的直接返回（比串行快数倍）
- 也支持多页分别抓取（fetch_many），每页各返回一份结果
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
from urllib.parse import parse_qs, quote, urljoin, urlparse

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
# 少数站点对普通浏览器 UA 返回 403，却允许搜索引擎/命令行客户端访问；
# 浏览器 UA 与移动端 UA 都被 401/403/429 拒绝时，再退一步用这个通用抓取 UA 试一次。
PLAIN_FETCH_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"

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


_MD_IMAGE_RE = re.compile(r"!\[([^\]\n]{0,40})\]\([^\n]*?\)")
# 纯链接行（短锚文本、可由多个链接用 - | 拼接）：r.jina.ai / 渲染代理返回的导航菜单长这样。
_MD_LINK_ONLY_RE = re.compile(
    r"^(?:[-*+]\s*)?\[[^\]\n]{1,24}\]\([^()\n]+\)"
    r"(?:\s*(?:[-|·•/]\s*|\s+)\[[^\]\n]{1,24}\]\([^()\n]+\))*\s*$"
)


def _md_image_alt(match: re.Match) -> str:
    alt = (match.group(1) or "").strip()
    if 1 <= len(alt) <= 30 and "Base64-Image" not in alt and alt.lower() != "image":
        return alt
    return ""


_MD_IMAGE_URL_RE = re.compile(r"!\[([^\]\n]*)\]\(\s*(https?://[^)\s]+)(?:\s+[^)]*)?\)")
_MD_IMAGE_NOISE = (
    "face.t.sinajs.cn",
    "appstyle/expression",
    "emoticon",
    "smiley",
    "avatar",
    "logo",
    "icon",
    "sprite",
    "qrcode",
    "placeholder",
    "spacer",
    "tracking",
    "1x1",
)


def _markdown_images(markdown: str, limit: int = 8) -> list[dict]:
    """从渲染/代理返回的 markdown 里捡回正文配图地址。

    `_clean_markdown_noise` 会把 `![](图片)` 这类空 alt 图片标记清掉避免挤占正文，
    但图片地址本身可能正是题目要读的榜单/图表；在清理前先把它收进 page_images，
    交给 web_fetch 的「本页正文图片」提示与 attach_image 使用。
    """
    if not markdown or "![" not in markdown:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for match in _MD_IMAGE_URL_RE.finditer(markdown):
        url = (match.group(2) or "").strip()
        if not url or url in seen:
            continue
        low = url.lower()
        if any(word in low for word in _MD_IMAGE_NOISE):
            continue
        if urlparse(url).path.lower().endswith(".svg"):
            continue
        seen.add(url)
        alt = (match.group(1) or "").strip()[:60] or "正文配图"
        out.append({"url": url, "alt": alt})
        if len(out) >= limit:
            break
    return out


def _clean_markdown_noise(text: str) -> str:
    """去掉渲染/代理返回 markdown 里的图片噪声与整段导航链接行。

    很多站点经文本提取代理后正文前面是几十行 `- [栏目](url)` 导航和成片的
    `![](图片)` 空行，一页几千字里真正事实被挤出窗口；这里是纯格式清理，
    不删正文句子。只有连续 >=4 行纯短链接才当导航整段去掉，普通正文里的链接保留。
    """
    if not text:
        return ""
    lines: list[str] = []
    for raw in text.split("\n"):
        line = _MD_IMAGE_RE.sub(_md_image_alt, raw) if "![" in raw else raw
        line = line.replace("**", "") if "**" in line else line
        lines.append(line)

    out: list[str] = []
    run: list[str] = []

    def flush() -> None:
        if run:
            if len(run) < 4:
                out.extend(run)
            run.clear()

    for line in lines:
        stripped = line.strip()
        if stripped and _MD_LINK_ONLY_RE.match(stripped):
            run.append(line)
            continue
        flush()
        out.append(line)
    flush()
    joined = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def _clean_lines(text: str) -> str:
    """去掉噪声行和重复段落（转载站经常整段重复）。"""
    text = _clean_markdown_noise(text)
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


def _squash_len(node) -> int:
    """去掉所有空白后的可见字数。

    很多站点导航模板缩进极重（几千个换行/空格），用原始 text_content().strip()
    计长会把只有几十个链接的导航块算成「大容器」，导致 _pick_container 挑中
    页头菜单而不是正文，覆盖率判断也跟着失真。
    """
    return len("".join(node.text_content().split()))


def _pick_container(tree):
    """按「文本量 × 非链接密度」挑最像正文的容器。

    直接取 body 会把导航、侧栏、评论区一起带上；这里对候选容器打分，
    链接密度高的（导航/列表页）自然被压下去。长度与链接长度都按去空白后的
    可见字数算，避免被缩进空白骗到。
    """
    best = None
    best_score = 0.0
    for node in tree.iter():
        if not isinstance(node.tag, str) or node.tag not in CONTAINER_TAGS:
            continue
        content = node.text_content()
        length = len("".join(content.split()))
        if length < 200:
            continue
        link_len = sum(
            len("".join(anchor.text_content().split())) for anchor in node.iter("a")
        )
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
    bodies = tree.xpath("//body")
    root = bodies[0] if bodies else tree
    # 有些站点用自定义元素包正文（如 <d-article>），它不在 CONTAINER_TAGS 里：
    # _pick_container 只能挑到作者列表/侧栏小 div，正文整块丢失，随后还会误触发
    # Firecrawl 兜底（白花额度且返回大量噪声）。挑到的容器覆盖全文不足 35% 时退回 body。
    if body is not None and bodies:
        picked_len = _squash_len(body)
        root_len = _squash_len(root)
        if root_len and picked_len < root_len * 0.35:
            body = root
    if body is None:
        body = root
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


# ---------------------------------------------------------------- 关键入口链接
# 页面里的「更新日志 / 历史记录 / 账号主页 / 完整列表」入口常常是多跳题的第二跳：
# 正文只显示最近几条，完整记录在独立页面；或视频页只展示视频、账号资料在作者主页。
# 这里按链接文本/路径结构提取这些入口，交给 web_fetch 展示并供 agent 自动跟读，
# 不依赖任何站点名或题目实体。
_KEY_LINK_RULES = (
    (
        re.compile(
            r"updates?|changelog|change\s*log|revisions?|history|public\s+log|(?<![a-z])logs?(?![a-z])|"
            r"更新|变更|修订|修改记录|历史记录|更新日志|更新记录|变更记录|历史版本",
            re.I,
        ),
        3,
        "更新/历史/日志",
    ),
    (
        re.compile(r"账号主页|个人主页|作者主页|博主主页|主页入口|主页", re.I),
        3,
        "账号/个人主页",
    ),
    (
        re.compile(
            r"查看全部|查看完整|查看详情|完整列表|全部记录|完整记录|全部内容|"
            r"see\s+all|view\s+all|see\s+full|full\s+list|load\s+more|more\s+details",
            re.I,
        ),
        2,
        "完整列表/详情",
    ),
)
_PROFILE_PATH_RE = re.compile(
    r"/(?:user|users|u|profile|people|member|channel|account|space)/[A-Za-z0-9_.@%~-]{4,}",
    re.I,
)


def _classify_key_link(label: str, url: str, base_url: str) -> tuple[int, str] | None:
    parsed = urlparse(url)
    path = parsed.path or ""
    query = parsed.query or ""
    text = f"{label} {path} ?{query}"
    best_score, best_kind = 0, ""
    for pattern, score, kind in _KEY_LINK_RULES:
        if pattern.search(text) and score > best_score:
            best_score, best_kind = score, kind
    # 社交/视频/问答页的「@昵称」或 /user/<id>、/people/<id> 链接视为账号主页入口
    if _PROFILE_PATH_RE.search(path):
        has_at = label.strip().startswith("@") or "@" in label
        if has_at or "主页" in label or "profile" in path.lower() or "people" in path.lower():
            if best_score < 4 and has_at:
                best_score, best_kind = 4, "账号/个人主页"
            elif best_score < 3:
                best_score, best_kind = 3, "账号/个人主页"
    if not best_kind:
        return None
    base_host = (urlparse(base_url).netloc or "").lower()
    host = (parsed.netloc or "").lower()
    if base_host and (host == base_host or host.endswith("." + base_host)):
        best_score += 1
    return best_score, best_kind


def _key_links(text: str, base_url: str, limit: int = 6) -> list[dict]:
    """从 HTML 里提取更新日志/历史记录/账号主页/完整列表等入口链接。"""
    if not text or "<a" not in text.lower():
        return []
    try:
        tree = LH.fromstring(text)
    except Exception:
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    base = (base_url or "").split("#")[0]
    for node in tree.xpath("//a[@href]"):
        href = (node.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if not url.lower().startswith("http") or url == base or url in seen:
            continue
        label = _collapse(node.text_content() or "").strip()
        if len(label) > 80:
            continue
        judged = _classify_key_link(label, url, base_url)
        if not judged:
            continue
        score, kind = judged
        seen.add(url)
        rows.append(
            {
                "url": url,
                "text": (label or url.rsplit("/", 1)[-1])[:80],
                "kind": kind,
                "score": score,
            }
        )
    rows.sort(key=lambda item: -int(item.get("score") or 0))
    return rows[:limit]


_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,80})\]\(\s*(https?://[^)\s]+)(?:\s+[^)]*)?\)")


def _markdown_key_links(markdown: str, base_url: str, limit: int = 6) -> list[dict]:
    """从渲染/代理返回的 markdown 正文里提取同样的关键入口链接。"""
    if not markdown:
        return []
    rows: list[dict] = []
    seen: set[str] = set()
    base = (base_url or "").split("#")[0]
    for label, url in _MD_LINK_RE.findall(markdown):
        url = (url or "").split("#")[0].rstrip(").,，。；;")
        if not url.lower().startswith("http") or url == base or url in seen:
            continue
        label = _collapse(label or "").strip()
        judged = _classify_key_link(label, url, base_url)
        if not judged:
            continue
        score, kind = judged
        seen.add(url)
        rows.append(
            {
                "url": url,
                "text": (label or url.rsplit("/", 1)[-1])[:80],
                "kind": kind,
                "score": score,
            }
        )
    rows.sort(key=lambda item: -int(item.get("score") or 0))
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


# 表格型长文本（CSV/TSV）：命中行整行保留并带表头，避免字符窗口把一行字段切碎。
def _table_focus(text: str, keys: list[str], max_chars: int) -> str:
    lines = (text or "").split("\n")
    if len(lines) < 20:
        return ""
    header_line = lines[0].lstrip("\ufeff")
    if header_line.count(",") < 2 and header_line.count("\t") < 2:
        return ""
    wanted = [key for key in keys if len(key) >= 2]
    if not wanted:
        return ""
    header = [ln.strip() for ln in lines[:3] if ln.strip()][:1]
    hits: list[str] = []
    for line in lines[1:]:
        low = _to_simplified(line).lower()
        if any(key in low for key in wanted):
            hits.append(line.strip())
            if len(hits) >= 16:
                break
    if not hits:
        return ""
    joined = "\n".join(header + hits)
    if len(joined) > max_chars:
        joined = joined[:max_chars]
    return joined


_DATE_LABEL_RE = re.compile(
    r"(发布(?:时间|日期)|更新(?:时间|日期)|报告时间|活动时间|讲座时间|举行时间|"
    r"会议时间|培训时间|时间|日期)\s*[：:]\s*([^\n]{0,90})"
)
_DATE_VALUE_RE = re.compile(
    r"(?:19|20)\d{2}\s*[-年/. ]\s*\d{1,2}\s*[-月/. ]\s*\d{1,2}\s*[日号]?"
    r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号]"
)
_DATE_VALUE_STOP_RE = re.compile(r"(?:浏览|点击|阅读|来源|文章来源|作者|编辑|责任编辑|发布者|分享|打印)")


def _key_date_lines(text: str) -> str:
    """把页面里「标签：日期」的字段提到正文最前面，区分发布日/活动日等角色。

    通知/活动页的正文常被压成一行（「报告人：张三时间：2017年6月30日14:30地点：…」），
    发布时间则在另一行页头；按行首匹配会漏掉正文里真正举行的时间，所以逐处扫描
    「标签：值」并截取该片段。
    """
    lines: list[str] = []
    seen: set[str] = set()
    for line in (text or "").split("\n"):
        flat = " ".join(line.split())
        if not flat:
            continue
        for match in _DATE_LABEL_RE.finditer(flat):
            label = match.group(1)
            value = match.group(2).strip()
            if not _DATE_VALUE_RE.search(value):
                continue
            stop = _DATE_VALUE_STOP_RE.search(value)
            if stop:
                value = value[: stop.start()]
            value = value.strip(" ，,；;。")
            if not value:
                continue
            snippet = f"{label}：{value[:56]}".rstrip(" ，,；;")
            key = snippet[:40]
            if key in seen:
                continue
            seen.add(key)
            lines.append(snippet)
            if len(lines) >= 8:
                break
        if len(lines) >= 8:
            break
    if not lines:
        return ""
    return "【页面日期/时间字段（区分发布日与活动/报告日，以正文实际时间字段为准）】\n" + "\n".join(lines)


_MD_YT_TITLE_RE = re.compile(r"^#{1,4}\s+\[([^\]\n]+)\]\((https?://(?:www\.|m\.)?youtube\.com/watch\?[^)\s]+)\)")
_MD_YT_VIEW_RE = re.compile(
    r"^([\d.,]+\s*[KkMmBb万萬亿億]?)\s*(?:\d+(?:\s*(?:mo|[hdwmy]))?\s*ago|\d+\s*(?:天|年|個月|个月|週|周|小時|小时)(?:前)?)",
    re.I,
)
_UNIT_MULT = {
    "k": 1_000, "千": 1_000, "m": 1_000_000, "百万": 1_000_000, "百萬": 1_000_000,
    "b": 1_000_000_000, "万": 10_000, "萬": 10_000, "亿": 100_000_000, "億": 100_000_000,
}


def _parse_view_count(raw: str) -> int | None:
    token = (raw or "").strip().replace(",", "").replace(" ", "")
    match = re.match(r"([\d.]+)\s*(.*)$", token)
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    unit = match.group(2).lower()
    if unit in ("", "次"):
        return int(number)
    if unit in _UNIT_MULT:
        return int(number * _UNIT_MULT[unit])
    if unit in ("k", "m", "b"):
        return int(number * _UNIT_MULT[unit])
    return None


def _rank_youtube_markdown(text: str) -> str:
    """从视频频道/列表页文本中抽取视频与播放量，按播放量从高到低排好给模型。"""
    lines = (text or "").split("\n")
    best: dict[str, tuple[int, str, str]] = {}
    for index, line in enumerate(lines):
        title_match = _MD_YT_TITLE_RE.match(line.strip())
        if not title_match:
            continue
        views = None
        for probe in lines[index + 1 : index + 4]:
            probe = probe.strip()
            if not probe:
                continue
            view_match = _MD_YT_VIEW_RE.match(probe)
            if view_match:
                views = _parse_view_count(view_match.group(1))
                break
        if views is None:
            continue
        title = title_match.group(1).strip()
        url = title_match.group(2).strip()
        # 同一视频可能在页面的多个栏目/多次抓取里重复出现：按视频 id 去重取最大播放量
        vid = re.search(r"[?&]v=([\w-]+)", url)
        key = vid.group(1) if vid else url
        previous = best.get(key)
        if previous is None or views > previous[0]:
            best[key] = (views, title, url)
    items = list(best.values())
    if len(items) < 3:
        return ""
    items.sort(key=lambda item: -item[0])
    rows = [
        f"{position}. {title} — {views:,} 次播放 — {url}"
        for position, (views, title, url) in enumerate(items[:12], 1)
    ]
    return (
        "【视频列表（按播放量从高到低排序，仅含本页抓到的条目）】\n" + "\n".join(rows)
    )


_SOCIAL_FIELD_RE = re.compile(
    r"^(?:#\s*)?(?P<label>抖音号|IP属地|所在地|年龄|性别|简介|个人简介|小红书号|快手号|"
    r"微博昵称|微信号|公众号|认证信息|生日|星座)\s*[：:]?\s*(?P<value>.*)$"
)
# 主页字段很多时候跟统计数字挤在同一行、且相邻字段无空格（如「抖音号：abcIP属地：四川36岁」），
# 所以除了行首匹配，还要在整段文本里按字段标签找。
_SOCIAL_ID_RE = re.compile(
    r"(抖音号|小红书号|快手号|微博昵称|微信号|抖音ID)\s*[：:]\s*"
    r"([A-Za-z0-9_.\-]{2,40}?)"
    r"(?=\s*(?:IP属地|抖音号|小红书号|快手号|微博昵称|微信号|所在地|年龄|关注|粉丝|获赞|\d{1,3}\s*岁|$|\s))"
)
_SOCIAL_IP_RE = re.compile(
    r"IP属地\s*[：:]?\s*"
    r"(北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|"
    r"河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|台湾|内蒙古|广西|西藏|"
    r"宁夏|新疆|香港|澳门|中国香港|中国台湾|中国澳门|未知)"
)
_SOCIAL_AGE_RE = re.compile(r"(?<![0-9])(\d{1,3})\s*岁")


def _social_profile_block(text: str) -> str:
    """从个人主页正文里摘出公开资料字段（昵称/抖音号/IP属地/年龄/简介等）放最前面。"""
    joined = text or ""
    markers = sum(
        1
        for marker in ("抖音号", "IP属地", "小红书号", "快手号", "个人简介", "微博昵称")
        if marker in joined
    )
    if markers < 2:
        return ""
    picked: list[str] = []
    seen: set[str] = set()

    def add(label: str, value: str) -> None:
        value = " ".join(str(value or "").split())[:80]
        if not value:
            return
        row = f"{label}：{value}"
        if row not in seen:
            seen.add(row)
            picked.append(row)

    for match in _SOCIAL_ID_RE.finditer(joined):
        add(match.group(1), match.group(2))
    for match in _SOCIAL_IP_RE.finditer(joined):
        add("IP属地", match.group(1))

    after_profile = False
    for line in joined.split("\n"):
        stripped = line.strip()
        if not stripped:
            after_profile = False
            continue
        is_profile_line = any(
            marker in stripped for marker in ("抖音号", "IP属地", "小红书号", "快手号")
        )
        # 年龄只在含主页字段/关注-粉丝统计的同一行里找，避免把评论区路人的岁数当主页资料
        if is_profile_line or ("关注" in stripped and "粉丝" in stripped):
            age = _SOCIAL_AGE_RE.search(stripped)
            if age:
                add("年龄", f"{age.group(1)}岁")
        match = _SOCIAL_FIELD_RE.match(stripped) if len(stripped) <= 160 else None
        if match and match.group("value").strip():
            label = match.group("label")
            value = match.group("value").strip()
            if label == "IP属地":
                known = _SOCIAL_IP_RE.search(value)
                value = known.group(1) if known else value
            elif label in ("抖音号", "小红书号", "快手号", "微博昵称"):
                ident = _SOCIAL_ID_RE.search(stripped)
                if ident:
                    value = ident.group(2)
            add(label, value[:60])
            after_profile = True
            continue
        # 简介只取紧跟在资料行后面的那一行自然文本，避免把标题/统计/结果列表当简介
        if (
            after_profile
            and 3 <= len(stripped) <= 60
            and "http" not in stripped
            and not re.match(r"^\d+\.\s", stripped)
            and not stripped.startswith(("#", "!", "["))
        ):
            add("简介", stripped)
        after_profile = is_profile_line and after_profile
    # 主页只有「IP属地」没有单列「所在地」时，把所在地按 IP 属地问答出来，
    # 避免汇总把「所在地」当成未公开。
    ip_rows = [row for row in picked if row.startswith("IP属地：")]
    if ip_rows and not any(row.startswith("所在地") for row in picked):
        ip_value = ip_rows[0].split("：", 1)[1].strip()
        if ip_value:
            picked.append(f"所在地（按IP属地）：{ip_value}")
    if len(picked) < 2:
        return ""
    return "【个人主页公开资料字段】\n" + "\n".join(picked[:9])


# ---------------------------------------------------------------- 结构化页面块
# 设计原则：能从页面结构里直接读到的字段，由工具抽成【…】块交给模型，
# 不靠问句侧写更多正则去猜（领域题尤其容易把「交通事故」当领域）。
# 下面的块都只读页面原文标注或原文行，不生成新事实、不映射站点。
_TOPIC_META_KEYS = ("article:section", "article:tag", "section", "category")
_TOPIC_LABEL_RE = re.compile(
    r"(?:所属)?(?:分类|栏目|频道|话题|标签|领域|行业|学科)\s*[：:]\s*([^\n]{2,48})"
)
_TOPIC_STOP_RE = re.compile(
    r"https?://|首页|登录|注册|更多|全部|网站地图|备案|版权|无障碍|English", re.I
)


def _clean_topic(raw: str) -> str:
    value = re.sub(r"\s+", " ", str(raw or "")).strip(" -|·,，;；。>»")
    if not (2 <= len(value) <= 24):
        return ""
    if _TOPIC_STOP_RE.search(value) or re.search(r"[<>\"'{}]", value):
        return ""
    return value


def _page_topics(markup: str = "", text: str = "") -> list[str]:
    """从页面自身标注里抽「主题/栏目/分类」字段，给领域题一个结构化参考。

    只读明确标注（meta article:section/tag、JSON-LD articleSection、
    正文「分类：」这类标签），不猜主题、不映射站点；拿不到就返回空列表。
    """
    found: list[str] = []

    def add(raw: str) -> None:
        value = _clean_topic(raw)
        if value and value not in found:
            found.append(value)

    if markup:
        for tag in re.findall(r"<meta\b[^>]*>", markup, re.I):
            key_match = re.search(r"(?:property|name)\s*=\s*[\"']([^\"']+)[\"']", tag, re.I)
            if not key_match or key_match.group(1).strip().lower() not in _TOPIC_META_KEYS:
                continue
            content = re.search(r"content\s*=\s*[\"']([^\"']+)[\"']", tag, re.I)
            if not content:
                continue
            for piece in re.split(r"[,，、|]+", content.group(1)):
                add(piece)
        for value in re.findall(r"\"articleSection\"\s*:\s*\"([^\"]{2,40})\"", markup):
            add(value)
    for match in _TOPIC_LABEL_RE.finditer(text or ""):
        add(match.group(1)[:30])
    return found[:4]


def _topic_block(topics: list[str]) -> str:
    if not topics:
        return ""
    return (
        "【页面主题/分类（原站标注，仅供领域题参考：问「涉及什么领域」时取更上位的学科/行业大类，"
        "不要照搬具体事件或地名）】\n" + " / ".join(topics)
    )


def _focus_hit_block(text: str, focus: str, limit: int = 6) -> str:
    """把包含 focus 关键词的原文行逐行列出，作为结构化「命中行」清单。

    长 PDF/公告里科目和数字挤在同一行，纯字符窗口可能把关键列截掉；
    先给命中行清单，模型核对时不必自己在整页里重新定位。
    """
    keys = [key for key in expand_focus_terms(focus) if len(key) >= 2]
    if not keys or not text:
        return ""
    hits: list[str] = []
    seen: set[str] = set()
    for line in text.split("\n"):
        flat = " ".join(line.split())
        if not (4 <= len(flat) <= 240):
            continue
        low = _to_simplified(flat).lower()
        if not any(key in low for key in keys):
            continue
        marker = flat[:80]
        if marker in seen:
            continue
        seen.add(marker)
        hits.append(flat[:240])
        if len(hits) >= limit:
            break
    if not hits:
        return ""
    return (
        f"【focus 命中行（关键词：{' / '.join(keys[:4])}；逐行摘录原文，核对数字请对照上下文列）】\n"
        + "\n".join(f"- {row}" for row in hits)
    )


# 反爬/安全拦截页（HTTP 200 但正文是提示页）与错误页（404/缺 Key）的通用特征。
# 这类页面字数不少，会骗过长度质量分级；必须显式告诉模型「这不是正文，换源」。
_BLOCKED_PAGE_RE = re.compile(
    r"security precaution|deliberately taken offline|checking your browser|"
    r"verify (?:you are|that you are) (?:a )?human|just a moment\.\.\.|attention required|"
    r"request (?:was )?blocked|access to this page has been denied|unusual traffic|"
    r"enable javascript and cookies|please enable cookies|cf-chl|"
    r"安全验证|人机验证|访问受限|访问过于频繁|请开启\s*javascript|拒绝访问",
    re.I,
)
_ERROR_PAGE_RE = re.compile(
    r"missing key|invalid api key|not found|page not found|404 not found|"
    r"页面不存在|找不到页面|内容不存在|链接已失效",
    re.I,
)


def _blocked_page_block(text: str) -> str:
    """短页面命中反爬/错误特征时返回提示块；正常长文不触发。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    head = raw[:1500]
    if len(raw) <= 4000 and _BLOCKED_PAGE_RE.search(head):
        return (
            "【⚠ 本页疑似反爬/安全拦截页（或维护提示页），不是目标正文：请改用该站的具体数据页/"
            "公开接口/下载文件，或用 web_archive 取历史快照；不要根据本页作答。】"
        )
    if len(raw) < 1200 and _ERROR_PAGE_RE.search(head):
        return (
            "【⚠ 本页是错误/无效页（404、缺参数或缺 Key 等），没有题目要的数据：请换一个来源或"
            "该站正确的数据接口/下载地址，不要根据本页作答。】"
        )
    return ""


def _prepend_blocks(text: str, topics: list[str] | None = None) -> str:
    """在 focus 截取后的正文前补上结构化字段块（主题分类 / 日期字段 / 主页资料 / 视频排序）。"""
    blocked_block = _blocked_page_block(text)
    if blocked_block and "【⚠ 本页" not in text:
        text = blocked_block + "\n" + text
    topic_block = _topic_block(topics if topics is not None else _page_topics("", text))
    if topic_block and "【页面主题/分类" not in text:
        text = topic_block + "\n" + text
    date_block = _key_date_lines(text)
    if date_block:
        # 只要还有某条日期字段没出现在正文最前面，就把整块补到开头（避免只有
        # 页头的「发布时间」在开头、而正文里的「活动/报告时间」被埋在长文里时被跳过）
        rows = [row for row in date_block.split("\n")[1:] if row]
        if any(row[:40] not in text[:600] for row in rows):
            text = date_block + "\n" + text
    social_block = _social_profile_block(text)
    if social_block and "【个人主页公开资料字段】" not in text:
        text = social_block + "\n" + text
    youtube_block = _rank_youtube_markdown(text)
    if youtube_block:
        text = youtube_block + "\n" + text
    return text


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
    tabular = _table_focus(text, keys, max_chars)
    if tabular:
        return tabular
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


def _env_api_key(name: str) -> str:
    """从环境变量 / 项目 .env 读第三方抓取服务的 key（没有则返回空串）。"""
    key = (os.environ.get(name) or "").strip()
    if key:
        return key
    try:
        from core.config import load_env_file

        load_env_file()
        key = (os.environ.get(name) or "").strip()
        if key:
            return key
    except Exception:
        pass
    # 兜底直接读项目根 .env（插件单测/离线运行没有 core 时）
    env_file = Path(__file__).resolve().parent.parent / ".env"
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _firecrawl_key() -> str:
    return _env_api_key("FIRECRAWL_API_KEY")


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
    page_images = _markdown_images(markdown)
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
        "page_images": page_images,
        "key_links": _markdown_key_links(markdown, url),
        "via": "firecrawl",
    }
    _FC_SCRAPE_CACHE[url] = (time.time(), page)
    return dict(page)


# ---------------------------------------------------------------- Tavily Extract 渲染降级
# Firecrawl 额度用尽/未配置/被拒时，换 Tavily 的 Extract 接口兜底渲染（同一个
# TAVILY_API_KEY 也用于搜索，但两者计费桶独立：实测搜索 432 时 extract 仍 200）。
# 默认 basic 档（更省额度）；需要更强渲染可设环境变量 TAVILY_EXTRACT_DEPTH=advanced。
# 同样只在快失败场景触发并带熔断 + 短缓存，不给正常页面增加消耗。
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
_TV_EXTRACT_STATE = {"dead_until": 0.0, "reason": "", "key": ""}
_TV_EXTRACT_CACHE: dict[str, tuple[float, dict | None]] = {}
TV_EXTRACT_TTL = 300.0
TV_EXTRACT_DEAD_CODES = (401, 402, 403, 429, 432, 433)


def _tavily_extract_key() -> str:
    return _env_api_key("TAVILY_API_KEY")


def _note_tv_extract_dead(status: int, message: str = "") -> None:
    if status in TV_EXTRACT_DEAD_CODES:
        _TV_EXTRACT_STATE["dead_until"] = time.time() + 1800
        _TV_EXTRACT_STATE["reason"] = (message or f"HTTP {status}")[:60]


def _tavily_extract(url: str, timeout: float = 8.0) -> dict | None:
    """用 Tavily Extract 抓取页面正文（markdown/纯文本），失败返回 None 不影响主链路。"""
    key = _tavily_extract_key()
    if not key:
        return None
    if _TV_EXTRACT_STATE["key"] and _TV_EXTRACT_STATE["key"] != key:
        _TV_EXTRACT_STATE.update({"dead_until": 0.0, "reason": ""})
    _TV_EXTRACT_STATE["key"] = key
    if _TV_EXTRACT_STATE["dead_until"] > time.time():
        return None
    cached = _TV_EXTRACT_CACHE.get(url)
    if cached and time.time() - cached[0] < TV_EXTRACT_TTL:
        return dict(cached[1]) if cached[1] else None
    depth = (os.environ.get("TAVILY_EXTRACT_DEPTH") or "basic").strip() or "basic"
    payload = {
        "urls": [url],
        "extract_depth": depth,
        "include_images": False,
    }
    try:
        response = requests.post(
            TAVILY_EXTRACT_URL,
            json=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=(5.0, max(5.0, min(float(timeout), 20.0))),
        )
        status = int(response.status_code)
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if status >= 400:
            message = ""
            if isinstance(body, dict):
                detail = body.get("detail")
                if isinstance(detail, dict):
                    message = str(detail.get("error") or "")
                elif detail:
                    message = str(detail)
                message = message or str(body.get("error") or "")
            _note_tv_extract_dead(status, message)
            _TV_EXTRACT_CACHE[url] = (time.time(), None)
            return None
    except Exception:
        return None
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list) or not results:
        _TV_EXTRACT_CACHE[url] = (time.time(), None)
        return None
    row = next(
        (item for item in results if isinstance(item, dict) and (item.get("raw_content") or "").strip()),
        None,
    )
    if row is None:
        _TV_EXTRACT_CACHE[url] = (time.time(), None)
        return None
    markdown = (row.get("raw_content") or "").strip()
    if len(markdown) < 120:
        _TV_EXTRACT_CACHE[url] = (time.time(), None)
        return None
    page_images = _markdown_images(markdown)
    text = _clean_lines(_collapse(markdown))
    if len(text) < 60:
        _TV_EXTRACT_CACHE[url] = (time.time(), None)
        return None
    page = {
        "ok": True,
        "url": url,
        "status": 200,
        "content_type": "text/markdown",
        "title": str(row.get("title") or "").strip(),
        "chars": len(text),
        "paragraphs": text.count("\n") + 1,
        "quality": _quality(len(text), text.count("\n") + 1),
        "truncated": False,
        "text": text,
        "page_images": page_images,
        "key_links": _markdown_key_links(markdown, url),
        "via": "tavily-extract",
    }
    _TV_EXTRACT_CACHE[url] = (time.time(), page)
    return dict(page)


def _render_scrape(url: str, timeout: float = 8.0) -> dict | None:
    """渲染抓取通道：先 Firecrawl，额度用尽/失败再换 Tavily Extract。"""
    page = _firecrawl_scrape(url, timeout=timeout)
    if page is not None:
        return page
    return _tavily_extract(url, timeout=timeout)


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


# ---------------- 知乎登录态接口（仅当本机配置了 ZHIHU_COOKIE 时启用） ----------------
# 知乎主页/回答列表页直连会返回 403 反爬页，未登录的 v4 接口只回 need_login；
# 带上用户浏览器里的登录 Cookie 调公开接口即可读到回答列表（按赞同数排序）。
# Cookie 只从环境变量 / 项目 .env 读取，不写死进代码、不出现在日志里。

_ZHIHU_PEOPLE_RE = re.compile(r"^/(?:people|api/v4/members)/([^/?#]+)(?:/(answers))?/?$")
_ZHIHU_ANSWER_RE = re.compile(r"^/(?:question/\d+/)?answer/(\d+)")
_ZHIHU_LIST_INCLUDE = "data[*].question,excerpt,content,created_time,updated_time,comment_count"
_ZHIHU_CACHE: dict[str, tuple[float, str, str]] = {}
_ZHIHU_CACHE_TTL = 180.0
_ZHIHU_LAST_CALL = 0.0
_ZHIHU_MIN_GAP = 0.6


def _zhihu_cookie() -> str:
    """读取知乎登录 Cookie：ZHIHU_COOKIE 环境变量（或项目 .env 里的同名项）。

    允许放入浏览器复制的请求 Cookie JSON（{"k":"v",...}）或带 "Cookie:" 前缀的
    整串，统一归一化为请求头需要的 "k=v; k=v" 形式。未配置时返回空串。
    """
    raw = (os.environ.get("ZHIHU_COOKIE") or "").strip()
    if not raw:
        try:
            from core.config import load_env_file

            load_env_file()
        except Exception:
            pass
        raw = (os.environ.get("ZHIHU_COOKIE") or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    if raw.startswith("{"):
        try:
            parsed_json = json.loads(raw)
            if isinstance(parsed_json, dict):
                raw = "; ".join(
                    f"{key}={value}" for key, value in parsed_json.items() if str(value) != ""
                )
        except (ValueError, TypeError):
            pass
    return raw.replace("\r", "").replace("\n", "").strip()


def _zhihu_get_json(target: str, cookie: str, referer: str, timeout: float) -> dict | None:
    """带登录 Cookie 请求知乎 JSON 接口；相邻请求留一点间隔，避免触发风控。"""
    global _ZHIHU_LAST_CALL
    gap = _ZHIHU_MIN_GAP - (time.monotonic() - _ZHIHU_LAST_CALL)
    if gap > 0:
        time.sleep(gap)
    try:
        response = requests.get(
            target,
            headers={
                "User-Agent": USER_AGENT.split(" dsh-tui-agent")[0],
                "Cookie": cookie,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": referer,
            },
            timeout=(4, min(timeout, 12.0)),
        )
        _ZHIHU_LAST_CALL = time.monotonic()
        if response.status_code != 200:
            return None
        payload = response.json()
        return payload if isinstance(payload, dict) else None
    except (requests.RequestException, ValueError):
        _ZHIHU_LAST_CALL = time.monotonic()
        return None


def _plain_fragment(fragment: str) -> str:
    """把回答 content 的 HTML 片段压成单段纯文本。"""
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    for entity, char in (
        ("&nbsp;", " "),
        ("&amp;", "&"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
        ("&#39;", "'"),
    ):
        text = text.replace(entity, char)
    return _collapse(text)


def _zhihu_answer_rows(
    payload: dict, cookie: str, referer: str, timeout: float
) -> tuple[list[dict], int]:
    """把回答列表接口的 data 整理成条目，并给前几条补齐精确赞同数。"""
    data = payload.get("data") or []
    paging = payload.get("paging") or {}
    totals = int(paging.get("totals") or len(data))
    rows: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        question = item.get("question") or {}
        content = _plain_fragment(item.get("content") or "")
        excerpt = _plain_fragment(item.get("excerpt") or "")
        rows.append(
            {
                "id": str(item.get("id") or ""),
                "votes": item.get("voteup_count"),
                "comments": item.get("comment_count"),
                "question": str(question.get("title") or "").strip(),
                "qid": str(question.get("id") or ""),
                "text": content or excerpt,
            }
        )
    # 列表接口不返回 voteup_count，只对前几条单条查询补齐（连续失败就停，避免刷接口）
    failed = 0
    for row in rows[:3]:
        if isinstance(row["votes"], int) or not row["id"]:
            continue
        extra = _zhihu_get_json(
            f"https://www.zhihu.com/api/v4/answers/{row['id']}?include=voteup_count,comment_count",
            cookie,
            referer,
            timeout,
        )
        if not extra:
            failed += 1
            if failed >= 2:
                break
            continue
        if isinstance(extra.get("voteup_count"), int):
            row["votes"] = extra["voteup_count"]
        if isinstance(extra.get("comment_count"), int):
            row["comments"] = extra["comment_count"]
    known = sorted(
        (row for row in rows if isinstance(row["votes"], int)), key=lambda row: -row["votes"]
    )
    unknown = [row for row in rows if not isinstance(row["votes"], int)]
    return known + unknown, totals


def _zhihu_render(rows: list[dict], totals: int) -> str:
    has_unknown = any(not isinstance(row["votes"], int) for row in rows)
    lines = [f"【知乎回答列表（按赞同数从高到低排序；共 {totals} 条回答，取自登录态接口）】"]
    if has_unknown:
        lines.append("（前几条为精确赞同数；接口未逐条给出其余条目的赞同数，顺序已按赞同数排序）")
    for position, row in enumerate(rows[:12], 1):
        if isinstance(row["votes"], int):
            prefix = f"{position}. 赞同 {row['votes']} · "
            if isinstance(row["comments"], int):
                prefix += f"评论 {row['comments']} · "
            lines.append(f"{prefix}问题：{row['question'] or '（无标题）'}")
        else:
            tail = f" · 评论 {row['comments']}" if isinstance(row["comments"], int) else ""
            lines.append(f"{position}. 问题：{row['question'] or '（无标题）'}{tail}")
        body = row["text"] or ""
        if body and position <= 3:
            snippet_len = 500 if position == 1 else 240
            snippet = body[:snippet_len] + ("…" if len(body) > snippet_len else "")
            lines.append(f"   回答正文摘录：{snippet}")
        if row["qid"] and row["id"]:
            lines.append(
                f"   链接：https://www.zhihu.com/question/{row['qid']}/answer/{row['id']}"
            )
        elif row["id"]:
            lines.append(f"   链接：https://www.zhihu.com/answer/{row['id']}")
    if len(rows) > 12:
        lines.append(f"（其余 {len(rows) - 12} 条未列出）")
    return "\n".join(lines)


def _zhihu_cookie_fetch(
    url: str, max_chars: int, timeout: float, focus: str = ""
) -> dict | None:
    """知乎个人主页 / 回答列表 / 单条回答的登录态接口通道。

    只在本机配置了 ZHIHU_COOKIE 且 URL 命中知乎对应页面时生效；接口被拒/限流
    返回 None，交回原有的抓取与兜底流程。
    """
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host not in ("www.zhihu.com", "zhihu.com", "m.zhihu.com"):
        return None
    path = parsed.path or ""
    people = _ZHIHU_PEOPLE_RE.match(path)
    answer_page = _ZHIHU_ANSWER_RE.match(path)
    if not people and not answer_page:
        return None
    cookie = _zhihu_cookie()
    if not cookie:
        return None

    started = time.perf_counter()
    if answer_page:
        answer_id = answer_page.group(1)
        cache_key = f"zhihu:answer:{answer_id}"
        cached = _ZHIHU_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _ZHIHU_CACHE_TTL:
            text, title = cached[1], cached[2]
        else:
            referer = f"https://www.zhihu.com/answer/{answer_id}"
            payload = _zhihu_get_json(
                f"https://www.zhihu.com/api/v4/answers/{answer_id}"
                "?include=content,voteup_count,comment_count,thanks_count,question,author",
                cookie,
                referer,
                timeout,
            )
            if not payload:
                return None
            question = payload.get("question") or {}
            author = payload.get("author") or {}
            title = str(question.get("title") or "知乎回答").strip()
            head = [f"【知乎回答（登录态接口）】问题：{title}"]
            counts = []
            if isinstance(payload.get("voteup_count"), int):
                counts.append(f"赞同 {payload['voteup_count']}")
            if isinstance(payload.get("comment_count"), int):
                counts.append(f"评论 {payload['comment_count']}")
            if isinstance(payload.get("thanks_count"), int):
                counts.append(f"感谢 {payload['thanks_count']}")
            if counts:
                head.append(" · ".join(counts))
            if author.get("name"):
                head.append(f"作者：{author['name']}")
            body = _plain_fragment(payload.get("content") or "")
            text = "\n".join(head) + "\n回答正文：\n" + (body or "（接口未返回正文）")
            _ZHIHU_CACHE[cache_key] = (time.monotonic(), text, title)
    else:
        token = people.group(1)
        wants_answers = bool(people.group(2))
        cache_key = f"zhihu:{token}:{'answers' if wants_answers else 'profile'}"
        cached = _ZHIHU_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < _ZHIHU_CACHE_TTL:
            text, title = cached[1], cached[2]
        else:
            referer = f"https://www.zhihu.com/people/{token}/answers"
            payload = _zhihu_get_json(
                f"https://www.zhihu.com/api/v4/members/{token}/answers?include="
                f"{quote(_ZHIHU_LIST_INCLUDE)}&limit=20&offset=0&sort_by=voteups",
                cookie,
                referer,
                timeout,
            )
            if not payload or "data" not in payload:
                return None
            rows, totals = _zhihu_answer_rows(payload, cookie, referer, timeout)
            text = _zhihu_render(rows, totals)
            title = f"知乎用户 {token} 的回答（按赞同数排序）"
            if not wants_answers:
                # 主页页顺带补上昵称/一句话介绍/简介：问「这个人是什么领域」时以主页字段为准
                profile = _zhihu_get_json(
                    f"https://www.zhihu.com/api/v4/members/{token}"
                    "?include=name,headline,description,answer_count,articles_count,follower_count",
                    cookie,
                    referer,
                    timeout,
                )
                if profile:
                    name = str(profile.get("name") or token)
                    title = f"{name} 的知乎主页"
                    head = [f"【知乎个人主页】昵称：{name}"]
                    for label, key in (("一句话介绍", "headline"), ("简介", "description")):
                        value = str(profile.get(key) or "").strip()
                        if value:
                            head.append(f"{label}：{value[:300]}")
                    for label, key in (
                        ("回答数", "answer_count"),
                        ("文章数", "articles_count"),
                        ("关注者", "follower_count"),
                    ):
                        if isinstance(profile.get(key), int):
                            head.append(f"{label}：{profile[key]}")
                    text = "\n".join(head) + "\n\n" + text
            _ZHIHU_CACHE[cache_key] = (time.monotonic(), text, title)

    if focus and len(text) > max_chars:
        focused = _focus_window(text, focus, max(max_chars, 6000))
        if focused != text:
            text = focused
    total_chars = len(text)
    paragraphs = text.count("\n") + 1 if text else 0
    return {
        "ok": True,
        "url": url,
        "status": 200,
        "content_type": "application/json",
        "title": title,
        "chars": total_chars,
        "paragraphs": paragraphs,
        "quality": _quality(total_chars, paragraphs),
        "truncated": total_chars > max_chars,
        "text": text[:max_chars],
        "doc_links": [],
        "page_images": [],
        "list_links": [],
        "list_entries": [],
        "list_meta": {},
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "via": "zhihu-cookie-api",
    }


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


_WEIBO_STATUS_PATTERNS = (
    re.compile(r"^/detail/([A-Za-z0-9]+)"),
    re.compile(r"^/status/([A-Za-z0-9]+)"),
    re.compile(r"^/\d{5,}/([A-Za-z0-9]{10,})"),
)
_WEIBO_STATUS_CACHE: dict[str, tuple[float, dict]] = {}


def _weibo_page_view(page: dict, max_chars: int) -> dict:
    """按本次调用的 max_chars 返回副本，不动缓存里的完整正文（chars 随之更新）。"""
    view = dict(page)
    full_text = str(page.get("text") or "")
    view["text"] = full_text[:max_chars]
    view["chars"] = len(view["text"])
    view["paragraphs"] = view["text"].count("\n") + 1
    view["quality"] = _quality(view["chars"], view["paragraphs"])
    return view


def _weibo_status_fetch(
    url: str, max_chars: int = 4000, timeout: float = 20.0, focus: str = ""
) -> dict | None:
    """微博单条博文走移动端公开状态接口，拿到正文与配图地址。

    微博网页正文对未登录请求是访客系统/JS 壳，但 `m.weibo.cn/statuses/show?id=` 直接返回
    JSON（含 text 与 pics[].large.url）。榜单/合影类信息常只在博文配图里，这里把
    配图地址收进 page_images，后续由「本页正文图片」提示交给 attach_image 读图。
    """
    parsed = urlparse(url or "")
    host = (parsed.netloc or "").lower()
    if host not in ("m.weibo.cn", "weibo.com", "www.weibo.com"):
        return None
    path = parsed.path or ""
    mid = ""
    for pattern in _WEIBO_STATUS_PATTERNS:
        found = pattern.match(path)
        if found:
            mid = found.group(1)
            break
    if not mid:
        # 也接受接口式地址（/statuses/show?id=…、/detail?mid=…）
        for param in ("id", "mid"):
            value = (parse_qs(parsed.query or "").get(param) or [""])[0].strip()
            if re.fullmatch(r"[A-Za-z0-9]{5,}", value):
                mid = value
                break
    if not mid:
        return None
    cached = _WEIBO_STATUS_CACHE.get(mid)
    if cached and time.time() - cached[0] < 300:
        return _weibo_page_view(cached[1], max_chars)
    try:
        response = requests.get(
            f"https://m.weibo.cn/statuses/show?id={mid}",
            headers={
                "User-Agent": ANTI_BOT_UA,
                "Referer": "https://m.weibo.cn/",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=(4, min(max(timeout, 6.0), 15.0)),
        )
        if int(response.status_code) != 200:
            return None
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict) or not (data.get("text") or data.get("pics")):
        return None
    body = _plain_fragment(str(data.get("text") or ""))
    if data.get("longText") and isinstance(data.get("longText"), dict):
        long_text = _plain_fragment(str(data["longText"].get("content") or ""))
        if len(long_text) > len(body):
            body = long_text
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    author = str(user.get("screen_name") or "").strip()
    created = str(data.get("created_at") or "").strip()
    head = "【微博正文（公开状态接口）】"
    if author or created:
        head += f"作者：{author or '未知'} · 时间：{created or '未知'}"
    text = f"{head}\n{body}".strip()
    images: list[dict] = []
    for index, pic in enumerate(data.get("pics") or [], 1):
        if not isinstance(pic, dict):
            continue
        large = pic.get("large") if isinstance(pic.get("large"), dict) else {}
        image_url = str(large.get("url") or pic.get("url") or "").strip()
        if image_url:
            images.append({"url": image_url, "alt": f"博文配图{index}"})
    paragraphs = text.count("\n") + 1
    page = {
        "ok": True,
        "url": url,
        "status": 200,
        "content_type": "application/json",
        "title": f"{author}的微博" if author else "微博正文",
        "chars": len(text),
        "paragraphs": paragraphs,
        "quality": _quality(len(text), paragraphs),
        "truncated": False,
        "text": text,
        "page_images": images,
        "via": "weibo-status",
    }
    if len(_WEIBO_STATUS_CACHE) > 200:
        _WEIBO_STATUS_CACHE.clear()
    _WEIBO_STATUS_CACHE[mid] = (time.time(), page)
    return _weibo_page_view(page, max_chars)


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
    # 知乎主页/回答页直连会撞 403 反爬；配置了登录 Cookie 时直接走接口拿排序后的回答列表
    zhihu_page = _zhihu_cookie_fetch(url, max_chars=max_chars, timeout=timeout, focus=focus)
    if zhihu_page is not None:
        return zhihu_page
    # 微博单条博文：走移动端公开状态接口，正文与配图地址一起拿回
    weibo_page = _weibo_status_fetch(url, max_chars=max_chars, timeout=timeout, focus=focus)
    if weibo_page is not None:
        return weibo_page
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
    status = 0
    # 只有"被挡住"（401/403/429）才值得换身份重试：桌面 UA → 移动端 UA → 通用抓取 UA；
    # 404/连接失败再换 UA 也是白花时间。
    candidate_uas = [agent_ua]
    for alternative in (ANTI_BOT_UA, PLAIN_FETCH_UA):
        if alternative not in candidate_uas:
            candidate_uas.append(alternative)
    for ua in candidate_uas:
        try:
            response = _get(ua)
            break
        except requests.RequestException as exc:
            failed_response = getattr(exc, "response", None)
            if failed_response is not None and hasattr(failed_response, "close"):
                try:
                    failed_response.close()
                except Exception:
                    pass
            status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
            error_text = f"{type(exc).__name__}: {exc}"
            # 连接层失败（DNS 解析不了、端口不通）在本机是持续性的，一次就够判定
            hard_fail = isinstance(exc, requests.ConnectionError)
            if status not in (401, 403, 429):
                break
    if response is None:
        response = _json_fallback(url, timeout)
        if response is None:
            # 站点级反爬（政务站、百科、强反爬站点常见）：交给文本代理读一次
            proxied = _proxy_text(url, timeout)
            if proxied is not None:
                raw_text = proxied["text"]
                proxied["page_images"] = proxied.get("page_images") or _markdown_images(raw_text)
                proxied["key_links"] = proxied.get("key_links") or _markdown_key_links(
                    raw_text, proxied.get("url") or url
                )
                full_text = raw_text
                if focus:
                    raw_text = _focus_window(raw_text, focus, max(max_chars, 6000))
                raw_text = _prepend_blocks(raw_text)
                if focus:
                    hit_block = _focus_hit_block(full_text, focus)
                    if hit_block and "【focus 命中行" not in raw_text:
                        raw_text = hit_block + "\n" + raw_text
                proxied["chars"] = len(raw_text)
                proxied["paragraphs"] = raw_text.count("\n") + 1
                proxied["quality"] = _quality(len(raw_text), proxied["paragraphs"])
                proxied["text"] = raw_text[:max_chars]
                proxied["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
                return proxied
            # 反爬 403/429 限流/超时：再用渲染通道抓一次（Firecrawl，额度没了换 Tavily Extract，带熔断）
            scraped = _render_scrape(url, timeout=min(8.0, max(4.0, timeout * 0.6)))
            if scraped is not None:
                _HOST_FAILS.pop(host, None)
                scraped_text = scraped["text"]
                full_text = scraped_text
                if focus:
                    scraped_text = _focus_window(scraped_text, focus, max(max_chars, 6000))
                scraped_text = _prepend_blocks(scraped_text)
                if focus:
                    hit_block = _focus_hit_block(full_text, focus)
                    if hit_block and "【focus 命中行" not in scraped_text:
                        scraped_text = hit_block + "\n" + scraped_text
                scraped["chars"] = len(scraped_text)
                scraped["paragraphs"] = scraped_text.count("\n") + 1
                scraped["quality"] = _quality(len(scraped_text), scraped["paragraphs"])
                scraped["text"] = scraped_text[:max_chars]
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
            shown = focused or pdf_text
            hit_block = _focus_hit_block(pdf_text, focus) if focus else ""
            if hit_block:
                shown = hit_block + "\n" + shown
            return {
                "ok": True,
                "url": response.url,
                "status": response.status_code,
                "content_type": "application/pdf",
                "title": name,
                "chars": len(shown),
                "paragraphs": shown.count("\n") + 1,
                "quality": _quality(len(shown), shown.count("\n") + 1),
                "truncated": True,
                "text": shown[:max_chars],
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
    topics: list[str] = []
    doc_links: list[dict] = []
    page_images: list[dict] = []
    key_links: list[dict] = []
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
            topics = _page_topics(markup, text)
            doc_links = _doc_links(markup, response.url, focus)
            page_images = _page_images(markup, response.url, focus)
            key_links = _key_links(markup, response.url)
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

    # 列表/归档页的条目都是链接，正文提取常混着大段导航栏；条目块始终放在最前面，
    # 否则一旦正文超过截断阈值（或经多页/短 max_chars 裁剪）条目会被导航挤出可见区。
    if len(list_entries) >= 3 and not text.startswith("【本页列表条目"):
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
        # 仍是空壳（抖音/微博/SPA 等）：走渲染通道抓一次（Firecrawl → Tavily Extract）
        if len(text) < 600:
            scraped = _render_scrape(url, timeout=min(8.0, max(4.0, timeout * 0.6)))
            if scraped and len(scraped.get("text") or "") > len(text):
                text = scraped["text"]
                title = scraped.get("title") or title
                via = scraped.get("via") or "firecrawl"
                if not page_images:
                    page_images = list(scraped.get("page_images") or [])
                if not key_links:
                    key_links = list(scraped.get("key_links") or [])

    # 长文/大 CSV 的 focus 定位：之前只在代理/渲染兜底分支生效，正常抓到的
    # 116 万字 CSV 用 focus 仍只返回开头。这里统一在截断前按关键词收窄。
    full_text = text
    focused_flag = False
    if focus and len(list_entries) < 3 and len(text) > max_chars:
        focused_text = _focus_window(text, focus, max(max_chars, 6000))
        if focused_text != text:
            text = focused_text
            focused_flag = True

    text = _prepend_blocks(text, topics)
    # focus 命中行：结构化列出含关键词的原文行，长公告里科目与数字同行时尤其有用
    if focus and focused_flag:
        hit_block = _focus_hit_block(full_text, focus)
        if hit_block and "【focus 命中行" not in text:
            text = hit_block + "\n" + text

    total_chars = len(text)
    paragraphs = text.count("\n") + 1 if text else 0
    truncated = total_chars > max_chars or download_truncated or focused_flag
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
        "topics": topics,
        "doc_links": doc_links,
        "page_images": page_images,
        "key_links": key_links,
        "list_links": list_links,
        "list_entries": list_entries,
        "list_meta": _pager_meta(response.url, list_links),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
    if via:
        result["via"] = via
    return result


def fetch_many(
    urls: list[str],
    max_chars: int = 3000,
    timeout: float = 18.0,
    focus: str = "",
    limit: int = 4,
) -> list[dict]:
    """并行分别抓取多个 URL，每个 URL 各返回一份结果（不做候选择优）。

    与 fetch_best 的区别：fetch_best 是「同一页面的多个候选镜像，只要第一份可用」；
    fetch_many 是「确实要这几页的全部内容」（如一次核对多页列表），每页都要返回。
    """
    targets = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()][: max(1, limit)]
    if not targets:
        return []

    def _one(url: str) -> dict:
        try:
            return fetch(url, max_chars=max_chars, timeout=timeout, focus=focus)
        except Exception as exc:
            return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {exc}"}

    results: list[dict | None] = [None] * len(targets)
    pool = ThreadPoolExecutor(max_workers=min(len(targets), 4))
    try:
        futures = {pool.submit(_one, url): index for index, url in enumerate(targets)}
        done, pending = wait(futures, timeout=timeout + 4)
        for future in done:
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:
                results[index] = {
                    "ok": False,
                    "url": targets[index],
                    "error": f"{type(exc).__name__}: {exc}",
                }
        for future in pending:
            index = futures[future]
            results[index] = {
                "ok": False,
                "url": targets[index],
                "error": "等待超时，已跳过",
            }
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [item if item is not None else {"ok": False, "url": targets[i], "error": "抓取失败"} for i, item in enumerate(results)]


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
