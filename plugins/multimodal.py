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
_SETTINGS: dict = {"max_images": 2, "inline": True, "max_bytes": 4_000_000}

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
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
    limit = int(limit or _SETTINGS.get("max_images", 2))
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


def to_data_uri(ref: str, max_bytes: int | None = None) -> tuple[str, str]:
    """把图片引用转成 data URI；返回 (uri, error)。"""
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
        try:
            import requests
        except ImportError:
            return "", "缺少 requests，无法下载图片"
        try:
            response = requests.get(ref, timeout=20, stream=True, headers={"User-Agent": "Mozilla/5.0 dsh-agent"})
            response.raise_for_status()
            chunks, total = [], 0
            for chunk in response.iter_content(65536):
                total += len(chunk)
                if total > limit:
                    return "", f"图片超过 {limit} 字节上限"
                chunks.append(chunk)
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip()
        except Exception as exc:
            return "", f"{type(exc).__name__}: {exc}"
        raw = b"".join(chunks)
    else:
        path = Path(ref).expanduser()
        if not path.exists():
            return "", f"文件不存在：{ref}"
        if path.stat().st_size > limit:
            return "", f"图片超过 {limit} 字节上限"
        raw = path.read_bytes()
        mime = mimetypes.guess_type(str(path))[0] or ""

    if not mime.startswith("image/"):
        head = raw[:12]
        if head.startswith(b"\x89PNG"):
            mime = "image/png"
        elif head.startswith(b"\xff\xd8"):
            mime = "image/jpeg"
        elif head[:4] == b"RIFF":
            mime = "image/webp"
        elif head[:3] == b"GIF":
            mime = "image/gif"
        else:
            mime = "image/png"

    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}", ""


def build_content(text: str, images: list[str]) -> list[dict]:
    """拼成 OpenAI 多模态 content；inline=False 时直接传 URL。"""
    parts: list[dict] = [{"type": "text", "text": text}]
    inline = bool(_SETTINGS.get("inline", True))
    for ref in images[: int(_SETTINGS.get("max_images", 2))]:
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
    refs = [r for r in refs if isinstance(r, str) and r.strip()][: int(_SETTINGS.get("max_images", 2))]
    if not refs:
        return ToolResult(ok=False, error="需要图片链接或本地路径")

    lines, payload = [], []
    for ref in refs:
        uri, error = to_data_uri(ref)
        if error:
            lines.append(f"{ref} 失败：{error}")
            continue
        payload.append({"ref": ref, "chars": len(uri)})
        if ref not in ctx.images:
            ctx.images.append(ref)
        lines.append(f"{ref} 已读入（{len(uri) // 1024} KB）")
    return ToolResult(ok=bool(payload), content="；".join(lines), data={"images": payload, "refs": refs})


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
