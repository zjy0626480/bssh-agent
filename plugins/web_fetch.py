"""web_fetch 插件：抓取网页正文（并行多候选 + 文本密度提正文）。

解析逻辑在 fetch_impl.py，这里只负责参数归一化和结果封装。
"""

from __future__ import annotations

from core.types import ToolResult, ToolSpec

from . import fetch_impl

NAME = "web_fetch"
_SETTINGS: dict = {}
# 单次抓取回填给模型的正文上限（字符）；原生正文仍完整保存在 data.page.text
CONTENT_LIMIT = 2000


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
    single = len(urls) == 1

    if single:
        page = fetch_impl.fetch(urls[0], max_chars=max_chars, timeout=timeout)
    else:
        page = fetch_impl.fetch_best(urls, max_chars=max_chars, timeout=timeout, tries=tries)

    if not page.get("ok"):
        return ToolResult(
            ok=False,
            error=page.get("error", "抓取失败"),
            data={"page": page},
        )
    header = f"{page.get('title') or '(无标题)'} · {page.get('chars')} 字 · {page.get('quality')}"
    # 回填给模型的正文留够事实即可：整页塞进上下文会让多轮对话的 token 成倍膨胀
    body = (page.get("text") or "")[:CONTENT_LIMIT]
    return ToolResult(ok=True, content=f"{header}\n{page.get('url')}\n\n{body}", data={"page": page})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="web_fetch",
            description="抓取网页正文并按文本密度提取可读内容。给多个 URL 时会并行试抓、自动回退。",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "单个网页地址"},
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "多个候选地址，按顺序尝试",
                    },
                    "max_chars": {"type": "integer", "description": "正文字数上限，默认 3000"},
                },
                "required": [],
            },
            handler=_handle,
        )
    ]
