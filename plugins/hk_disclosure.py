"""hk_disclosure 插件：港股上市公司公告/财报原文检索（公开披露数据源）。

通用数据源工具，对所有港股发行人一视同仁，不针对任何题目：
  公司名/股票代码 → 交易所公开的证券代码查询 → 公告列表（按期间）
  → 按文档类型与关键词排序 → 直接抓公告 PDF 正文并按科目词定位段落。

为什么需要它：普通网页搜索几乎索引不到交易所的 PDF 原文，而「某科目金额」
这类数字只写在业绩公告/年报的表格里。这里直接读原始披露文件，也不消耗
搜索服务的调用额度。工具只负责把原文段落取回来，结论仍由模型依据原文判断。
"""

from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urljoin

import requests

from core.types import ToolResult, ToolSpec

from . import fetch_impl

NAME = "hk_disclosure"
_SETTINGS: dict = {}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
PREFIX_URL = "https://www1.hkexnews.hk/search/prefix.do"
SEARCH_URL = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
DOC_BASE = "https://www1.hkexnews.hk"
REFERER = "https://www1.hkexnews.hk/search/titlesearch.xhtml"

DEFAULT_TIMEOUT = 22.0
PDF_MAX_DOCS = 2
PDF_MAX_CHARS = 3200
EXCERPT_MAX_CHARS = 1500

# 衍生品（窝轮/牛熊证/界内证）的名称也带公司名，必须排除，只保留正股
_WARRANT_MARKS = (
    "購", "沽", "牛", "熊", "認購", "認沽", "窩輪", "輪證", "WARRANT", "CBBC", "DBX",
)

# 文档类型优先级：业绩公告/年报/中报才可能列具体科目金额
_DOC_PRIORITY = (
    ("interim results", 8.0),
    ("annual results", 8.0),
    ("quarterly results", 7.0),
    ("results announcement", 7.0),
    ("中期業績", 8.0),
    ("年度業績", 8.0),
    ("季度業績", 7.0),
    ("業績公告", 7.0),
    ("interim report", 5.0),
    ("annual report", 5.0),
    ("中期報告", 5.0),
    ("年報", 5.0),
    ("prospectus", 3.0),
    ("circular", 2.0),
    ("announcement", 2.0),
    ("公告", 2.0),
)
_NOISE_TITLES = (
    "monthly return", "next day disclosure", "form of proxy", "notice of",
    "poll results", "list of directors", "grant of", "月報表", "翌日披露",
    "代表委任", "股東周年大會", "董事名單",
)
# 中文关键词切分：空格/标点，以及「当中/是多少」这类问句脚手架
_TERM_SPLIT_RE = re.compile(
    r"[\s,，。；;、|/？?！!（）()]+|当中|其中|是多少|多少|是什么|什么|请问|截至|截止到|的|和|及|与"
)
_YEAR_ONLY_RE = re.compile(r"^(?:19|20)\d{2}$")


def _to_traditional(text: str) -> str:
    try:
        from zhconv import convert

        return convert(text or "", "zh-hant")
    except Exception:
        return text or ""


def parse_jsonp(text: str) -> dict:
    """解析 JSONP（callback({...})）或纯 JSON 响应。"""
    body = (text or "").strip()
    if not body:
        return {}
    match = re.search(r"^[A-Za-z_$][\w$]*\((.*)\)\s*;?\s*$", body, re.S)
    raw = match.group(1) if match else body
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def pick_company(stock_info: list[dict], name: str) -> dict | None:
    """从交易所前缀检索结果里挑出正股。

    结果里常混着大量窝轮/牛熊证（名称含「購/沽/牛/熊」等），先剔除；
    再按「名称精确 > 名称前缀/包含 > 五位 0 开头主板代码」打分取最优。
    """
    query = _to_traditional((name or "").strip()).lower()
    query_plain = re.sub(r"[\s\-－]", "", query)
    best: dict | None = None
    best_score = -1e9
    for row in stock_info or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        stock_id = row.get("stockId")
        cname = str(row.get("name") or "").strip()
        if not code or not stock_id or not cname:
            continue
        upper = cname.upper()
        if any(mark in cname or mark in upper for mark in _WARRANT_MARKS):
            continue
        lowered = cname.lower()
        plain = re.sub(r"[\s\-－]", "", lowered)
        score = 0.0
        if query_plain:
            if plain == query_plain:
                score += 6.0
            elif plain.startswith(query_plain) or query_plain in plain:
                score += 3.0
        if code.isdigit() and len(code) == 5 and code.startswith("0"):
            score += 1.0
        score -= max(0, len(cname) - 10) * 0.1
        if score > best_score:
            best_score = score
            best = {"code": code, "name": cname, "stockId": str(stock_id)}
    return best


def extract_terms(keywords: str, limit: int = 5) -> list[str]:
    """把关键词串切成检索词：去问句脚手架，纯年份不参与关键词匹配。"""
    parts = [
        part.strip()
        for part in _TERM_SPLIT_RE.split(keywords or "")
        if part and len(part.strip()) >= 2
    ]
    parts = [part for part in parts if not _YEAR_ONLY_RE.match(part)]
    return list(dict.fromkeys(parts))[:limit]


def _parse_date(raw: str) -> str:
    text = (raw or "").strip()
    found = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if found:
        day, month, year = found.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    found = re.search(r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})", text)
    if found:
        year, month, day = found.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    return ""


def rank_docs(
    rows: list, keywords: str = "", year: int = 0, limit: int = 4
) -> list[dict]:
    """按文档类型、关键词与年份给公告排序，返回 [{title, date, url}]。"""
    terms = extract_terms(keywords)
    scored: list[tuple[float, str, dict]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_title = re.sub(r"<[^>]+>", " ", str(row.get("TITLE") or ""))
        title = " ".join(html.unescape(raw_title).split())
        link = str(row.get("FILE_LINK") or "").strip()
        if not title or not link.lower().split("?")[0].endswith(".pdf"):
            continue
        url = urljoin(DOC_BASE, link)
        low = title.lower()
        low_s = fetch_impl._to_simplified(title).lower()
        score = 0.0
        for phrase, weight in _DOC_PRIORITY:
            if phrase in low or phrase in low_s:
                score = max(score, weight)
        if any(mark in low or mark in low_s for mark in _NOISE_TITLES):
            score -= 6.0
        for term in terms:
            plain = fetch_impl._to_simplified(term).lower()
            if plain and (plain in low or plain in low_s):
                score += 3.0
        date = _parse_date(str(row.get("DATE_TIME") or ""))
        if year and date:
            doc_year = int(date[:4])
            if doc_year == year:
                score += 1.5
            elif doc_year == year - 1:
                score += 0.5
        scored.append((score, date, {"title": title, "date": date, "url": url}))
    # 同分取较新的公告：先按日期倒序，再稳定地按分数倒序
    scored.sort(key=lambda item: item[1], reverse=True)
    scored.sort(key=lambda item: item[0], reverse=True)
    picked: list[dict] = []
    seen: set[str] = set()
    for _score, _date, doc in scored:
        if doc["url"] in seen:
            continue
        seen.add(doc["url"])
        picked.append(doc)
        if len(picked) >= limit:
            break
    return picked


def _contains_any(text: str, terms: list[str]) -> bool:
    haystack = fetch_impl._to_simplified(text or "")
    needles: list[str] = []
    for term in terms or []:
        needles.append(term)
        # 中文科目词也能命中英文/繁体公告（如「上市开支」→「listing expenses」）
        needles.extend(fetch_impl.expand_focus_terms(term))
    for term in needles:
        needle = fetch_impl._to_simplified(term)
        if len(needle) >= 2 and re.search(re.escape(needle), haystack, re.IGNORECASE):
            return True
    return False


def _lookup_company(name: str, timeout: float) -> dict | None:
    text = (name or "").strip()
    if not text:
        return None
    if re.search(r"[\u4e00-\u9fff]", text):
        variants: list[str] = []
        for value in (text, _to_traditional(text)):
            if value and value not in variants:
                variants.append(value)
        trials = [(value, "ZH") for value in variants]
    else:
        trials = [(text, "EN"), (text, "ZH")]
    for query, lang in trials:
        try:
            response = requests.get(
                PREFIX_URL,
                params={
                    "callback": "cb",
                    "lang": lang,
                    "type": "A",
                    "name": query,
                    "market": "SEHK",
                },
                headers=HEADERS,
                timeout=(5, min(10.0, timeout)),
            )
            response.raise_for_status()
            data = parse_jsonp(response.text)
        except requests.RequestException:
            continue
        picked = pick_company(data.get("stockInfo") or [], text)
        if picked:
            return picked
    return None


def _list_announcements(
    stock_id: str, from_date: str, to_date: str, timeout: float
) -> list[dict]:
    params = {
        "sortDir": "0",
        "sortByOptions": "DateTime",
        "category": "0",
        "market": "SEHK",
        "stockId": str(stock_id),
        "documentType": "",
        "fromDate": from_date,
        "toDate": to_date,
        "title": "",
        "searchType": "",
        "t1code": "",
        "t2Gcode": "",
        "t2code": "",
        "rowRange": "100",
        "lang": "EN",
    }
    response = requests.get(
        SEARCH_URL,
        params=params,
        headers={**HEADERS, "Referer": REFERER},
        timeout=(5, timeout),
    )
    response.raise_for_status()
    data = response.json()
    raw = data.get("result")
    if isinstance(raw, str):
        try:
            rows = json.loads(raw)
        except json.JSONDecodeError:
            rows = []
    elif isinstance(raw, list):
        rows = raw
    else:
        rows = []
    return rows if isinstance(rows, list) else []


def _fetch_pdf(url: str, keywords: str, timeout: float) -> tuple[str, str]:
    response = requests.get(url, headers={"User-Agent": UA}, timeout=(5, timeout))
    response.raise_for_status()
    raw = response.content
    if raw[:5] != b"%PDF-":
        return "", ""
    return fetch_impl._pdf_text(raw, focus=keywords, max_chars=PDF_MAX_CHARS)


def _handle(args: dict, ctx) -> ToolResult:
    company = str(args.get("company") or args.get("code") or "").strip()
    if not company:
        return ToolResult(ok=False, error="需要 company：公司名称（中文/英文）或五位股票代码")
    keywords = str(args.get("keywords") or "").strip()[:120]
    try:
        year = int(str(args.get("year") or "0").strip()[:4] or 0)
    except ValueError:
        year = 0
    if year < 1990 or year > 2100:
        year = 0
    timeout = float(_SETTINGS.get("timeout") or DEFAULT_TIMEOUT)
    started = time.perf_counter()

    try:
        matched = _lookup_company(company, timeout)
    except Exception as exc:  # noqa: BLE001
        return ToolResult(
            ok=False, error=f"公司代码查询失败：{type(exc).__name__}: {exc}"
        )
    if not matched:
        return ToolResult(
            ok=False,
            error=f"未在港股正股中匹配到「{company}」（可换英文简称或五位代码再试）",
            data={"company": company},
        )

    now = datetime.now()
    if year:
        from_date = f"{year - 1}0601"
        to_date = f"{year}1231"
        if to_date > now.strftime("%Y%m%d"):
            to_date = now.strftime("%Y%m%d")
    else:
        from_date = (now - timedelta(days=730)).strftime("%Y%m%d")
        to_date = now.strftime("%Y%m%d")

    try:
        rows = _list_announcements(matched["stockId"], from_date, to_date, timeout)
    except Exception as exc:  # noqa: BLE001
        return ToolResult(
            ok=False, error=f"公告列表检索失败：{type(exc).__name__}: {exc}"
        )
    docs = rank_docs(rows, keywords=keywords, year=year, limit=4)
    if not docs:
        return ToolResult(
            ok=False,
            error=(
                f"{matched['name']}（{matched['code']}）在 {from_date[:4]}-{to_date[:4]} "
                "没有找到匹配的公告 PDF"
            ),
            data={"company": matched},
        )

    terms = extract_terms(keywords)
    focus_terms = fetch_impl.expand_focus_terms(keywords)
    check_terms = terms + [term for term in focus_terms if term not in terms]

    read_docs: list[dict] = []
    for doc in docs[: max(1, min(int(args.get("read") or PDF_MAX_DOCS), 3))]:
        remaining = timeout - (time.perf_counter() - started)
        if remaining < 4:
            break
        try:
            full, focused = _fetch_pdf(doc["url"], keywords, min(remaining, 25.0))
        except Exception as exc:  # noqa: BLE001
            doc = {**doc, "error": f"{type(exc).__name__}: {exc}"}
            read_docs.append(doc)
            continue
        if not full:
            read_docs.append({**doc, "error": "PDF 无法解析（可能是扫描件或下载失败）"})
            continue
        hit = _contains_any(full, check_terms) if check_terms else False
        read_docs.append(
            {**doc, "hit": hit, "excerpt": (focused or full)[:EXCERPT_MAX_CHARS]}
        )
        if hit:
            # 已有一份原文命中关键词，够引用，不再多抓省时间
            break

    lines = [
        f"港股公告检索：{matched['name']}（{matched['code']}）· 期间 {from_date[:4]}–{to_date[:4]}"
        + (f" · 关键词 {'、'.join(terms)}" if terms else "")
    ]
    for index, doc in enumerate(read_docs, 1):
        lines.append(
            f"{index}. {doc.get('date') or '日期未知'} 《{doc['title'][:100]}》\n   {doc['url']}"
        )
        if doc.get("excerpt"):
            label = "命中段落" if doc.get("hit") else "开头节选（未直接命中关键词）"
            lines.append(f"   [{label}]\n{doc['excerpt']}")
        elif doc.get("error"):
            lines.append(f"   （读取失败：{doc['error']}）")
    content = "\n".join(lines)[:3600]
    data_docs = [
        {key: value for key, value in doc.items() if key != "excerpt"}
        for doc in read_docs
    ]
    return ToolResult(
        ok=True,
        content=content,
        data={"company": matched, "documents": data_docs},
    )


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="hk_disclosure",
            description=(
                "港股上市公司公告/财报原文检索：输入公司名称或五位股票代码、关键词与年份，"
                "检索交易所公开披露的业绩公告、年报、中报等 PDF，返回日期、标题、下载地址，"
                "并直接读取 PDF 中命中关键词的段落。查港股公司财务科目金额、公告原文、"
                "业绩数字时优先用它（不消耗网页搜索额度）；需要完整表格时再按返回的链接 web_fetch。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "company": {
                        "type": "string",
                        "description": "公司名称（中文/英文）或五位股票代码",
                    },
                    "keywords": {
                        "type": "string",
                        "description": "要查的科目或主题词，空格分隔（如 开支 收入 中期业绩）；同时用于在 PDF 里定位段落",
                    },
                    "year": {
                        "type": "integer",
                        "description": "公告所属年份（如 2026）；不填则查最近两年",
                    },
                },
                "required": ["company"],
            },
            handler=_handle,
        )
    ]
