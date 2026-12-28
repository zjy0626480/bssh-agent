"""web_fetch 插件：抓取网页正文（并行多候选 + 文本密度提正文）。

解析逻辑在 fetch_impl.py，这里只负责参数归一化和结果封装。
"""

from __future__ import annotations

import re

from urllib.parse import parse_qsl, urlparse

from core import signals
from core.types import ToolResult, ToolSpec

from . import fetch_impl

NAME = "web_fetch"
_SETTINGS: dict = {}
# 单次抓取回填给模型的正文上限（字符）；原生正文仍完整保存在 data.page.text
CONTENT_LIMIT = 3000
# 表格/完整清单题需要整页多行数据（一张表常超过 3000 字，硬截会把后半张表丢掉），
# 回填/抓取上限与多页总预算按题型放宽；证据池与汇总窗口同比例放大。
LONG_CONTENT_LIMIT = 5000
LONG_MULTI_BUDGET = 18000

# 题干形态信号统一来自 core.signals（与 agent 层共用同一份判断）
_IMAGE_Q_RE = signals.IMAGE_DEPENDENT_RE
_LIST_Q_RE = signals.LIST_DEPENDENT_RE
_EXTREME_RE = signals.EXTREME_ITEM_RE
_DATE_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})")


def _wants_extreme(query: str) -> bool:
    return signals.wants_extreme(query)


def _wants_image(query: str) -> bool:
    return signals.wants_image(query)


def _wants_list(query: str) -> bool:
    return signals.wants_list(query)


def _is_long_query(query: str) -> bool:
    return signals.wants_long_answer(query or "") or _wants_list(query or "")


def _content_limit(query: str) -> int:
    return LONG_CONTENT_LIMIT if _is_long_query(query) else CONTENT_LIMIT


def _looks_like_list_page(page: dict) -> bool:
    if len(page.get("list_entries") or []) >= 2:
        return True
    text = page.get("text") or ""
    url = page.get("url") or ""
    if len(_DATE_RE.findall(text)) >= 2:
        return True
    if "/list" in url.lower() or "下一页" in text or "尾页" in text:
        return True
    return False


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})


def _clip_text(text: str, limit: int) -> str:
    """长正文保留首尾：更新日志/表格/脚注常在页尾，硬截前 N 字会把它们丢掉。"""
    text = text or ""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    marker = "\n……（中间内容省略）……\n"
    head = max(200, int(limit * 0.65))
    tail = limit - head - len(marker)
    if tail <= 0:
        return text[:limit]
    return text[:head] + marker + text[-tail:]


def _extreme_hint(query: str) -> str:
    """极值定位题的提示；问题问「领域」时补一句领域口径。"""
    hint = (
        "极值定位钩子：本题问的是「最高赞/最高播放/排名第一」那一条的内容，"
        "不要用账号简介或频道定位去猜领域。先按赞数/播放量/榜位找到那一条具体条目，"
        "打开它读正文，再回答题干问的字段；本页若只列条目，请抓其中排第一的那一条详情。"
    )
    if signals.wants_domain(query or ""):
        hint += (
            "\n领域口径：答案写上位学科/行业大类（2-6 字、简体），按该条目的主题/所属问题分类判断"
            "（如法院判决、侵权责任类内容→法律），不要按条目里的地点或场景词"
            "（如人行横道、台风现场）归类。"
        )
    return hint


def _key_link_rows(page: dict, limit: int = 4) -> str:
    links = page.get("key_links") or []
    if not links:
        return ""
    rows = "\n".join(
        f"{number}. [{item.get('kind') or '关键链接'}] {item.get('text') or ''} → {item.get('url')}"
        for number, item in enumerate(links[:limit], 1)
    )
    return (
        "本页关键链接（页面里的更新日志/历史记录/账号主页/完整列表入口；"
        "题干问到这些信息时直接 web_fetch 以下地址，不要自己猜路径或查询参数）：\n" + rows
    )


def _format_multi(pages: list[dict], query: str = "") -> ToolResult:
    """多页分别抓取的结果拼接：每页都给标题/字数/正文，失败的页也列清楚。"""
    ok_pages = [
        page
        for page in pages
        if page.get("ok") and int(page.get("chars") or 0) >= 150
    ]
    if not ok_pages:
        detail = "；".join(
            f"{page.get('url')}（{page.get('error') or '正文过少/抓取失败'}）" for page in pages
        )
        return ToolResult(
            ok=False,
            error=f"多页抓取全部失败：{detail}",
            data={"pages": pages},
        )
    # 每页正文上限按成功页数均分总预算，页数多时不至于把某一页整段挤掉
    per_limit = min(
        _content_limit(query),
        max(1600, (LONG_MULTI_BUDGET if _is_long_query(query) else 9000) // len(ok_pages)),
    )
    blocks: list[str] = []
    wants_visual = _wants_image(query) or _wants_list(query)
    for index, page in enumerate(ok_pages, 1):
        body = _clip_text(page.get("text") or "", per_limit)
        # 多页结果同样要回传页面链到的原始文件与正文配图：
        # 单页分支有这两段提示，多页分支若丢掉，模型既看不到图也没法顺着 PDF 继续查。
        links = page.get("doc_links") or []
        if links:
            rows = "\n".join(
                f"{number}. {item.get('text') or ''} → {item.get('url')}"
                for number, item in enumerate(links[:3], 1)
            )
            body = f"{body}\n\n本页链到的原始文件：\n{rows}"
        images = page.get("page_images") or []
        if images:
            rows = "\n".join(
                f"{number}. {item.get('alt') or '正文配图'} → {item.get('url')}"
                for number, item in enumerate(images[: 6 if wants_visual else 3], 1)
            )
            body = f"{body}\n\n本页正文图片：\n{rows}"
        key_rows = _key_link_rows(page, limit=3)
        if key_rows:
            body = f"{body}\n\n{key_rows}"
        blocks.append(
            f"===== 第 {index} 份 / 共传入 {len(pages)} 个地址 · "
            f"{page.get('title') or '(无标题)'} · {page.get('chars')} 字 · {page.get('quality')}\n"
            f"{page.get('url')}\n\n{body}"
        )
    header = (
        f"多页抓取结果（成功 {len(ok_pages)}/{len(pages)} 页，按传入顺序逐页列出；"
        "这是分别抓取的多份独立页面，不是候选镜像，请把每页内容都纳入核对）"
    )
    content = f"{header}\n\n" + "\n\n".join(blocks)
    missing = [
        page
        for page in pages
        if not (page.get("ok") and int(page.get("chars") or 0) >= 150)
    ]
    if missing:
        rows = "；".join(
            f"{page.get('url')}（{page.get('error') or '正文过少/抓取失败'}）"
            for page in missing
        )
        content += f"\n\n未成功抓取的页（共 {len(missing)} 个）：{rows}"
    if len(ok_pages) >= 2 and _wants_list(query):
        content += (
            "\n\n多页核对钩子：以上多页请逐页按题干日期区间/栏目条件核对后再汇总计数或条目，"
            "不要只凭其中一页作答，也不要把每页条数乘页数。"
        )
    return ToolResult(ok=True, content=content, data={"pages": pages})


_PAGING_PARAMS = (
    "page", "p", "pn", "pageno", "page_no", "pagenum", "page_num",
    "index", "idx", "start", "offset", "pageindex",
)


def _series_key(url: str) -> tuple:
    """把翻页/同栏目页 URL 归一成可比较的骨架：数字段和分页参数视为同一系列。"""
    parsed = urlparse((url or "").strip())
    host = parsed.netloc.lower()
    path = re.sub(r"\d+", "#", parsed.path)
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        lower = key.lower()
        query.append((lower, "#" if lower in _PAGING_PARAMS else value))
    return host, path, tuple(query)


def _is_page_series(urls: list[str]) -> bool:
    """多个 URL 是否像同一系列的相邻页（翻页列表/同栏目明细）。

    模型给了多个同系列地址但忘了加 all_pages 时，按逐页抓取处理，
    避免只回第一页或整段丢失；不同域名/不同栏目的候选镜像仍走择优。
    """
    if len(urls) < 2:
        return False
    keys = {_series_key(url) for url in urls}
    if len(keys) != 1:
        return False
    _, path, query = next(iter(keys))
    return "#" in path or any(value == "#" for _, value in query)


def _url_key(url: str) -> tuple:
    """同一地址的归一化键：忽略协议、默认端口、末尾斜杠与 #锚点。"""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and port not in (80, 443):
        host = f"{host}:{port}"
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query = tuple(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return host, path, query


def _handle(args: dict, ctx) -> ToolResult:
    urls: list[str] = []
    if isinstance(args.get("urls"), list):
        urls = [u for u in args["urls"] if isinstance(u, str) and u.strip()]
    if args.get("url"):
        urls.insert(0, str(args["url"]).strip())
    urls = list(dict.fromkeys(urls))
    if not urls:
        return ToolResult(ok=False, error="需要 url 或 urls")

    # 参数夹紧：模型偶尔会把上限写成很大的数，正文/重试次数必须有硬顶，避免上下文爆炸
    max_chars = max(500, min(int(args.get("max_chars") or _SETTINGS.get("max_chars") or 3000), 8000))
    timeout = float(args.get("timeout") or _SETTINGS.get("timeout") or 18)
    timeout = max(3.0, min(timeout, 40.0))
    tries = max(1, min(int(args.get("tries") or _SETTINGS.get("tries") or 3), 4))
    # 长文档（PDF 财报、公告）按关键词定位，避免关键那行被挤到窗口外
    focus = str(args.get("focus") or "").strip()[:80]
    query = getattr(ctx, "query", "") or ""
    content_limit = _content_limit(query)
    if _is_long_query(query):
        # 长表/完整清单题：抓取层也多给正文，避免后半张表在抓取阶段就被截掉
        max_chars = max(max_chars, content_limit)
    # 明确要把多个地址都读一遍（翻页/多页列表核对）时用 all_pages；
    # 同一系列翻页/同栏目明细地址自动按多页处理；其余多 url 仍按候选镜像择优。
    all_pages = bool(args.get("all_pages") or args.get("multi_page")) or _is_page_series(urls)
    urls = urls[: 8 if all_pages else 5]
    single = len(urls) == 1

    # 同一上下文里重复抓同一地址（尤其反爬拦截页）不产生新证据，还白烧工具次数与 token：
    # 拦截页直接拒绝并提示换来源；已成功的同一地址+同一 focus 直接回指上文结果。
    seen: dict | None = None
    if ctx is not None and isinstance(getattr(ctx, "extra", None), dict):
        seen = ctx.extra.setdefault("web_fetch_seen", {})
    key = _url_key(urls[0]) if single else ()
    if seen is not None and single:
        prev = seen.get(key)
        if isinstance(prev, dict):
            if prev.get("blocked"):
                return ToolResult(
                    ok=False,
                    error="该地址已抓取过且是反爬拦截/错误页，重复抓取不会得到正文：请改用该站"
                    "具体数据页、公开接口、下载文件或 web_archive 历史快照，不要再次抓同一地址",
                    data={"page": {"ok": False, "url": urls[0], "blocked": True}},
                )
            if prev.get("focus") == focus:
                snippet = (prev.get("snippet") or "").strip()
                content = (
                    f"【重复抓取】该地址已在上文抓取过（{prev.get('title') or '无标题'} · "
                    f"{prev.get('chars') or 0} 字 · {prev.get('quality') or ''}），"
                    "重复抓取不会得到新内容；请直接使用上文结果，或换其他来源/地址。"
                )
                if snippet:
                    # 历史被压缩时旧工具输出可能已不在上下文里：带上开头摘要兜底
                    content += f"\n该页开头摘要：{snippet[:600]}"
                return ToolResult(
                    ok=True,
                    content=content,
                    data={"page": {"ok": True, "url": urls[0], "title": prev.get("title") or "",
                                   "chars": prev.get("chars") or 0, "quality": prev.get("quality") or "",
                                   "text": ""}},
                )

    if single:
        page = fetch_impl.fetch(urls[0], max_chars=max_chars, timeout=timeout, focus=focus)
    elif all_pages:
        pages = fetch_impl.fetch_many(
            urls, max_chars=max_chars, timeout=timeout, focus=focus, limit=len(urls)
        )
        return _format_multi(pages, query)
    else:
        page = fetch_impl.fetch_best(
            urls, max_chars=max_chars, timeout=timeout, tries=tries, focus=focus
        )

    if not page.get("ok"):
        return ToolResult(
            ok=False,
            error=page.get("error", "抓取失败"),
            data={"page": page},
        )
    # 反爬拦截页（"Security Verification"、验证码壳）只有几十字，
    # 当成功返回会污染证据，明确标成失败让模型换来源
    if int(page.get("chars") or 0) < 150:
        if seen is not None and single:
            seen[key] = {"blocked": True, "focus": focus, "title": page.get("title") or "",
                         "chars": int(page.get("chars") or 0), "quality": page.get("quality") or ""}
        return ToolResult(
            ok=False,
            error=f"正文过少（{page.get('chars')} 字），页面可能被反爬拦截，请换来源",
            data={"page": page},
        )
    if seen is not None and single:
        page_text = page.get("text") or ""
        blocked = "【⚠" in page_text or bool(fetch_impl._blocked_page_block(page_text))
        seen[key] = {
            "blocked": blocked,
            "focus": focus,
            "title": page.get("title") or "",
            "chars": int(page.get("chars") or 0),
            "quality": page.get("quality") or "",
            "snippet": page_text[:600],
        }
    header = f"{page.get('title') or '(无标题)'} · {page.get('chars')} 字 · {page.get('quality')}"
    # 回填给模型的正文留够事实即可：整页塞进上下文会让多轮对话的 token 成倍膨胀
    body = _clip_text(page.get("text") or "", content_limit)
    # 页面里链到的公告/年报/白皮书 PDF 往往才是原始数据所在：把链接交回去，
    # 模型可以再抓一次直接读那份文件，不用指望搜索引擎能直接索引到它。
    links = page.get("doc_links") or []
    if links:
        rows = "\n".join(
            f"{index}. {item.get('text') or ''} → {item.get('url')}"
            for index, item in enumerate(links[:4], 1)
        )
        body = f"{body}\n\n本页链到的原始文件（要具体数字/条款就直接 web_fetch 这些地址）：\n{rows}"
    # 题干只给网址、要问「这张图讲了什么」时，图在页面里而不在题干里。
    # 把正文配图地址回填给模型，模型再用 attach_image 读图就能走通完整链路。
    images = page.get("page_images") or []
    if images:
        image_limit = 8 if _wants_image(query) else 4
        rows = "\n".join(
            f"{index}. {item.get('alt') or '正文配图'} → {item.get('url')}"
            for index, item in enumerate(images[:image_limit], 1)
        )
        if _wants_image(query) or _wants_list(query):
            hint = (
                "本页正文图片（榜单名次/昵称、主页字段或图内数值常只出现在配图里，"
                "必须先用 attach_image 读这些图片再作答；只读正文不算核过图）："
            )
        else:
            hint = "本页正文图片（问题问到图里内容时用 attach_image 读这些地址再回答）："
        body = f"{body}\n\n{hint}\n{rows}"

    key_rows = _key_link_rows(page, limit=4)
    if key_rows:
        body = f"{body}\n\n{key_rows}"

    if _wants_extreme(query):
        body = f"{body}\n\n{_extreme_hint(query)}"
    if _wants_list(query) and _looks_like_list_page(page):
        hint = (
            "这是列表/归档页钩子：不要只答第一条或凭搜索摘要计数。"
            "按题干日期区间逐条核对标题和日期，有「下一页/页码」就继续抓取后续页，"
            "最后只返回符合区间和栏目条件的条数或条目。"
        )
        meta = page.get("list_meta") or {}
        current, total = int(meta.get("current") or 0), int(meta.get("total") or 0)
        if total:
            hint += f"\n本栏目共 {total} 页" + (f"，当前是第 {current} 页" if current else "") + "。"
            hint += (
                "目标日期比本页更早时，按「栏目总页数」用尾页链接或按日期比例估算页码直接跳到对应页，"
                "不要只翻相邻几页，也不要按每页条数乘一个数估算条数；"
                "翻到目标年月后再逐条核对日期区间。"
            )
        links = [item for item in (page.get("list_links") or []) if item.get("kind") == "分页"]
        if links:
            rows = "\n".join(
                f"{index}. [{item.get('kind') or '链接'}] {item.get('text') or ''} → {item.get('url')}"
                for index, item in enumerate(links[:6], 1)
            )
            hint += "\n本页识别到的分页链接（要翻页就继续 web_fetch 这些地址）：\n" + rows
        body = f"{body}\n\n{hint}"
    return ToolResult(ok=True, content=f"{header}\n{page.get('url')}\n\n{body}", data={"page": page})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="web_fetch",
            description=(
                "抓取网页正文并按文本密度提取可读内容，支持 HTML / JSON / PDF。"
                "给多个 URL 时默认并行试抓、自动回退选一份可用结果；"
                "若要把多个地址（翻页/多页列表）都分别读出，传 urls 并加 all_pages=true。"
                "403 等反爬会自动换移动端 UA 与文本代理。"
                "结果末尾会列出该页链到的公告/年报/PDF，需要原始数字时继续抓这些地址；"
                "也会列出正文配图地址，题目问图里内容时用 attach_image 读图再答；"
                "还会列出页面里的更新日志/历史记录/账号主页/完整列表等关键入口链接，"
                "需要这些信息时直接抓这些地址，不要自己猜路径。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "单个网页地址"},
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "多个网页地址：默认视为同一页的候选镜像只返回一份；加 all_pages=true 时视为多页分别抓取、每页都返回",
                    },
                    "all_pages": {
                        "type": "boolean",
                        "description": "（可选）true 时把 urls 里的每个地址都单独抓取并逐页返回（翻页/多页列表核对用），默认 false",
                    },
                    "focus": {
                        "type": "string",
                        "description": "（可选）要定位的关键词，填题干里的字段词（金额、编号、日期等）。长 PDF/公告只返回命中段落的上下文",
                    },
                    "max_chars": {"type": "integer", "description": "正文字数上限，默认 3000"},
                },
                "required": [],
            },
            handler=_handle,
        )
    ]
