"""web_fetch 插件：抓取网页正文（并行多候选 + 文本密度提正文）。

解析逻辑在 fetch_impl.py，这里只负责参数归一化和结果封装。
"""

from __future__ import annotations

from core.types import ToolResult, ToolSpec

from . import fetch_impl

NAME = "web_fetch"
_SETTINGS: dict = {}
# 单次抓取回填给模型的正文上限（字符）；原生正文仍完整保存在 data.page.text
CONTENT_LIMIT = 3000


def setup(settings: dict) -> None:
    _SETTINGS.update(settings or {})


def _handle(args: dict, ctx) -> ToolResult:
    urls: list[str] = []
    if isinstance(args.get("urls"), list):
        urls = [u for u in args["urls"] if isinstance(u, str) and u.strip()]
    if args.get("url"):
        urls.insert(0, str(args["url"]).strip())
    urls = list(dict.fromkeys(urls))[:5]
    if not urls:
        return ToolResult(ok=False, error="需要 url 或 urls")

    max_chars = int(args.get("max_chars") or _SETTINGS.get("max_chars") or 3000)
    timeout = float(args.get("timeout") or _SETTINGS.get("timeout") or 18)
    tries = int(args.get("tries") or _SETTINGS.get("tries") or 3)
    # 长文档（PDF 财报、公告）按关键词定位，避免关键那行被挤到窗口外
    focus = str(args.get("focus") or "").strip()[:80]
    single = len(urls) == 1

    if single:
        page = fetch_impl.fetch(urls[0], max_chars=max_chars, timeout=timeout, focus=focus)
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
        return ToolResult(
            ok=False,
            error=f"正文过少（{page.get('chars')} 字），页面可能被反爬拦截，请换来源",
            data={"page": page},
        )
    header = f"{page.get('title') or '(无标题)'} · {page.get('chars')} 字 · {page.get('quality')}"
    # 回填给模型的正文留够事实即可：整页塞进上下文会让多轮对话的 token 成倍膨胀
    body = (page.get("text") or "")[:CONTENT_LIMIT]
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
        rows = "\n".join(
            f"{index}. {item.get('alt') or '正文配图'} → {item.get('url')}"
            for index, item in enumerate(images[:4], 1)
        )
        body = f"{body}\n\n本页正文图片（问题问到图里内容时用 attach_image 读这些地址再回答）：\n{rows}"
    return ToolResult(ok=True, content=f"{header}\n{page.get('url')}\n\n{body}", data={"page": page})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="web_fetch",
            description=(
                "抓取网页正文并按文本密度提取可读内容，支持 HTML / JSON / PDF。"
                "给多个 URL 时会并行试抓、自动回退；403 等反爬会自动换移动端 UA 与文本代理。"
                "结果末尾会列出该页链到的公告/年报/PDF，需要原始数字时继续抓这些地址；"
                "也会列出正文配图地址，题目问图里内容时用 attach_image 读图再答。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "单个网页地址"},
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "多个候选地址，按顺序尝试",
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
