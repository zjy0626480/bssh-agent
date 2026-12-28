"""multimodal 插件：把"文字 + 图片"变成模型能吃的输入。

对应老师的答疑：不做上传页面，而是从命令行/题干里抽出图片链接，
下载后拼到消息里，让模型"看见"图。兼容无图的情况。

钩子：
  extract_images   从题干里找图片（http 链接、markdown 图片、本地路径）
  answer_content   把检索材料和图片拼成 OpenAI 多模态 content
  user_message     agent loop 里的用户消息同样支持带图
"""

from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path
from urllib.parse import urlparse

from core.types import ToolResult, ToolSpec

NAME = "multimodal"
_SETTINGS: dict = {"max_images": 3, "inline": True, "max_bytes": 4_000_000}

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
# 同一题内已下载成功的图片 data URI（按地址缓存，失败不缓存以便重试）
_DATA_URI_CACHE: dict[str, tuple[str, str]] = {}
# 图床防盗链：部分图片 CDN 只接受来自自家站点的 Referer（否则 403/空响应）。
# 这是域名级抓取能力规则，不涉及任何题目。
IMAGE_REFERERS = (
    ("sinaimg.cn", "https://weibo.com/"),
    ("weibo.cn", "https://weibo.com/"),
    ("hdslb.com", "https://www.bilibili.com/"),
    ("zhimg.com", "https://www.zhihu.com/"),
    ("douyinpic.com", "https://www.douyin.com/"),
    ("byteimg.com", "https://www.douyin.com/"),
    ("xhscdn.com", "https://www.xiaohongshu.com/"),
    ("qpic.cn", "https://mp.weixin.qq.com/"),
)
URL_RE = re.compile(r"https?://[^\s<>\"'）)\]，。]+", re.IGNORECASE)
MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
# 本地路径：/abs、~/、./、以及 Windows 盘符 C:\ 或 C:/
PATH_RE = re.compile(
    r"(?:^|[\s\"'(])((?:[/~.]|[A-Za-z]:[\\/])[^\s\"'()]*\.(?:png|jpe?g|webp|gif|bmp))",
    re.IGNORECASE,
)


def setup(settings: dict) -> None:
    if settings:
        _SETTINGS.update(settings)


def _looks_like_image(url: str) -> bool:
    try:
        path = urlparse(url).path.lower()
    except ValueError:
        return False
    return path.endswith(IMAGE_EXT)


def extract_images(text: str, limit: int | None = None) -> list[str]:
    """从一段文字里找图片引用，按出现顺序去重。"""
    limit = int(limit or _SETTINGS.get("max_images", 3))
    found: list[str] = []

    for match in MARKDOWN_IMAGE_RE.findall(text or ""):
        found.append(match.strip())
    # file:// 链接单独认：路径分隔符会和普通路径规则打架
    for match in re.findall(r"file://[^\s<>\"'）)\]，。]+", text or "", re.IGNORECASE):
        found.append(match.strip())
    for url in URL_RE.findall(text or ""):
        if _looks_like_image(url):
            found.append(url)
    for path in PATH_RE.findall(text or ""):
        candidate = Path(path).expanduser()
        if candidate.exists() and candidate.suffix.lower() in IMAGE_EXT:
            found.append(str(candidate))

    unique: list[str] = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique[:limit]


def _sniff_image(raw: bytes, content_type: str = "") -> str:
    """按文件头辨认是不是图片，返回 MIME；不是图片返回空串。

    反爬/防盗链常返回 200 + 一段 HTML 错误页，只看 Content-Type 会把错误页
    当图片塞给模型，所以以 magic byte 为准。
    """
    head = (raw or b"")[:24]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head.startswith(b"BM"):
        return "image/bmp"
    if head[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        return ctype
    return ""


def _referer_for(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    for suffix, referer in IMAGE_REFERERS:
        if host == suffix or host.endswith("." + suffix):
            return referer
    return ""


def _download_image(url: str, limit: int) -> tuple[bytes, str, str]:
    """下载图片并校验确实是图片；返回 (raw, mime, error)。"""
    try:
        import requests
    except ImportError:
        return b"", "", "缺少 requests，无法下载图片"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    referer = _referer_for(url)
    if referer:
        headers["Referer"] = referer
    attempts = [headers]
    if referer:
        plain = {k: v for k, v in headers.items() if k != "Referer"}
        attempts.append(plain)
    last_error = ""
    for attempt_headers in attempts:
        try:
            response = requests.get(url, timeout=20, stream=True, headers=attempt_headers)
            try:
                status = int(getattr(response, "status_code", 0) or 0)
                if status >= 400:
                    last_error = f"HTTP {status}"
                    continue
                chunks, total = [], 0
                for chunk in response.iter_content(65536):
                    total += len(chunk)
                    if total > limit:
                        return b"", "", f"图片超过 {limit} 字节上限"
                    chunks.append(chunk)
                raw = b"".join(chunks)
                mime = _sniff_image(raw, response.headers.get("Content-Type") or "")
                if not mime:
                    last_error = (
                        f"返回的不是图片（{(response.headers.get('Content-Type') or 'unknown').split(';')[0]}）"
                    )
                    continue
                return raw, mime, ""
            finally:
                # 流式响应及时关闭连接，避免多轮读图把连接池占满
                closer = getattr(response, "close", None)
                if callable(closer):
                    try:
                        closer()
                    except Exception:
                        pass
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
    return b"", "", last_error or "下载失败"


def _upscale_small_image(raw: bytes, mime: str, limit: int) -> tuple[bytes, str]:
    """小图（常见于博文里的折线图/表格截图）放大后送模型，提升刻度与细线的可读性。

    只放大最长边不足 900px 的静态图，输出 PNG；没有 Pillow、解码失败或体积超限时
    原样返回，不影响任何既有抓图链路。
    """
    if mime not in ("image/png", "image/jpeg", "image/webp", "image/bmp"):
        return raw, mime
    try:
        from io import BytesIO

        from PIL import Image
    except Exception:
        return raw, mime
    try:
        with Image.open(BytesIO(raw)) as img:
            if getattr(img, "is_animated", False):
                return raw, mime
            width, height = img.size
            longest = max(width, height)
            if longest <= 0 or longest >= 900 or width * height > 700_000:
                return raw, mime
            factor = int(round(1200 / longest))
            factor = max(2, min(3, factor))
            resized = img.convert("RGB").resize(
                (width * factor, height * factor), Image.LANCZOS
            )
            buf = BytesIO()
            resized.save(buf, format="PNG", optimize=True)
            out = buf.getvalue()
            if len(out) > limit:
                return raw, mime
            return out, "image/png"
    except Exception:
        return raw, mime


def to_data_uri(ref: str, max_bytes: int | None = None) -> tuple[str, str]:
    """把图片引用转成 data URI；返回 (uri, error)。

    同一题里题干图片会被用于首轮消息与最终汇总（可能还有多轮看图），
    下载一次后按地址缓存成功的 data URI，避免重复联网下载拖慢整题时间。
    """
    limit = int(max_bytes or _SETTINGS.get("max_bytes", 4_000_000))
    ref = (ref or "").strip().strip("<>\"'")
    if ref.startswith("data:"):
        return ref, ""
    # 题干里可能给的是 file:// 链接，去掉协议头按本地文件读
    if ref.lower().startswith("file://"):
        ref = ref[7:]
        if ref.startswith("/") and re.match(r"^/[A-Za-z]:", ref):
            ref = ref[1:]

    if ref.startswith("http://") or ref.startswith("https://"):
        cached = _DATA_URI_CACHE.get(ref)
        if cached is not None:
            return cached
        raw, mime, error = _download_image(ref, limit)
        if error:
            return "", error
    else:
        path = Path(ref).expanduser()
        if not path.exists():
            return "", f"文件不存在：{ref}"
        if path.stat().st_size > limit:
            return "", f"图片超过 {limit} 字节上限"
        raw = path.read_bytes()
        mime = _sniff_image(raw, mimetypes.guess_type(str(path))[0] or "")
        if not mime:
            return "", "文件不是有效图片"

    raw, mime = _upscale_small_image(raw, mime, limit)
    result = (f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}", "")
    if ref.startswith("http://") or ref.startswith("https://"):
        if len(_DATA_URI_CACHE) >= 8:
            _DATA_URI_CACHE.clear()
        _DATA_URI_CACHE[ref] = result
    return result


def build_content(text: str, images: list[str]) -> list[dict]:
    """拼成 OpenAI 多模态 content；inline=False 时直接传 URL。"""
    parts: list[dict] = [{"type": "text", "text": text}]
    inline = bool(_SETTINGS.get("inline", True))
    for ref in images[: int(_SETTINGS.get("max_images", 3))]:
        url = ref
        if inline:
            uri, error = to_data_uri(ref)
            if error:
                parts.append({"type": "text", "text": f"[图片无法读取：{ref}（{error}）]"})
                continue
            url = uri
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


# ---------- 钩子 ----------

def _hook_extract(payload: dict) -> dict:
    payload["images"] = extract_images(payload.get("query", ""), payload.get("limit"))
    return payload


def _hook_answer_content(payload: dict) -> dict:
    images = payload.get("images") or []
    if not images:
        return payload
    payload["content"] = build_content(payload.get("content", ""), images)
    return payload


def _hook_user_message(payload: dict) -> dict:
    images = payload.get("images") or extract_images(payload.get("query", ""))
    payload["images"] = images
    if images:
        payload["content"] = build_content(payload.get("content", ""), images)
    return payload


HOOKS = {
    "extract_images": _hook_extract,
    "answer_content": _hook_answer_content,
    "user_message": _hook_user_message,
}


# ---------- 工具 ----------

def _handle_attach(args: dict, ctx) -> ToolResult:
    refs = args.get("refs") or ([args["ref"]] if args.get("ref") else [])
    refs = [r for r in refs if isinstance(r, str) and r.strip()][: int(_SETTINGS.get("max_images", 3))]
    if not refs:
        return ToolResult(ok=False, error="需要图片链接或本地路径")

    lines, payload, failures = [], [], []
    for ref in refs:
        uri, error = to_data_uri(ref)
        if error:
            failures.append(f"{ref}：{error}")
            lines.append(f"{ref} 失败：{error}")
            continue
        payload.append({"ref": ref, "chars": len(uri)})
        if ref not in ctx.images:
            ctx.images.append(ref)
        lines.append(f"{ref} 已读入（{len(uri) // 1024} KB）")
    if not payload:
        return ToolResult(
            ok=False,
            error="图片读取失败：" + "；".join(failures)[:300],
            content="\n".join(lines),
            data={"images": payload, "refs": refs, "errors": failures},
        )
    content = "；".join(lines)
    if failures:
        content += "\n（部分图片读取失败：" + "；".join(failures)[:200] + "）"
    return ToolResult(ok=True, content=content, data={"images": payload, "refs": refs, "errors": failures})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="attach_image",
            description="把图片（http 链接或本地路径）读进上下文，让模型能看到图片内容。题干自带图片时无需调用。",
            parameters={
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": "单个图片地址或路径"},
                    "refs": {"type": "array", "items": {"type": "string"}, "description": "多张图片"},
                },
                "required": [],
            },
            handler=_handle_attach,
        )
    ]
