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
from urllib.parse import urlparse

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


def _extract_html(text: str) -> tuple[str, str]:
    tree = LH.fromstring(text)
    title = ""
    titles = tree.xpath("//title/text()")
    if titles:
        title = " ".join(titles[0].split())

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


def _focus_window(text: str, focus: str, max_chars: int) -> str:
    """长文（PDF / 公告）里只留命中关键词的段落。

    财报一页几十行数字，整篇塞进上下文会把关键那行挤出窗口；
    围绕每个命中点取上下文再拼起来，既省 token 又不丢原文表述。
    香港/台湾文档多用繁体（「開支」），比词前先统一成简体再定位。
    """
    keys = [part.strip() for part in re.split(r"[\s,，、;；|]+", focus or "") if len(part.strip()) >= 2]
    if not keys or not text:
        return text[:max_chars]
    haystack = _to_simplified(text)
    # 整词没命中时逐级缩短（「上市开支」→「上市」），避免简繁/用词差异导致定位失效
    attempts: list[str] = []
    for key in keys[:6]:
        plain = _to_simplified(key)
        for size in (len(plain), 4, 3, 2):
            piece = plain[:size]
            if len(piece) >= 2 and piece not in attempts:
                attempts.append(piece)
    spans: list[tuple[int, int]] = []
    for key in attempts:
        start = 0
        while True:
            hit = haystack.find(key, start)
            if hit < 0:
                break
            spans.append((max(0, hit - 260), min(len(text), hit + 460)))
            start = hit + len(key)
            if len(spans) >= 8:
                break
        if len(spans) >= 4:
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

    财报、政府公告、BIPM 决议基本都是 PDF，之前直接按"不支持的内容类型"拒掉，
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


def _proxy_text(url: str, timeout: float = 15.0) -> dict | None:
    """最后一道兜底：让公开的文本提取代理去读被反爬挡住的页面。

    只对站点的公开页面做一次额外尝试，拿到的同样是页面原文，
    与搜索引擎摘要一样属于"第三方抓取"，不涉及模型调用。
    """
    try:
        response = requests.get(
            f"https://r.jina.ai/{url}",
            headers={"User-Agent": USER_AGENT, "Accept": "text/plain"},
            timeout=(6, timeout),
        )
        response.raise_for_status()
        text = _clean_lines(_collapse(response.text))
    except requests.RequestException:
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


def _json_fallback(url: str, timeout: float):
    """反爬站点回退：页面被 403 挡掉时，改调它自己的公开 JSON 接口。

    目前覆盖知乎个人主页（页面必 403，api/v4/members 公开可读）。
    只换数据通道，不做任何答案加工。
    """
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path
    target = ""
    if host.endswith("zhihu.com") and path.startswith("/people/"):
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2:
            target = (
                "https://www.zhihu.com/api/v4/members/"
                f"{parts[1]}?include=answer_count,articles_count,follower_count"
            )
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
    只保留标量字段、按层展开，让"回答数 / 编号 / 日期"这类值一眼可见。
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
    # 知乎这类站点只对移动端 UA 放行（桌面 UA 必 403），按域名切换
    agent_ua = ANTI_BOT_UA if parsed.netloc.lower().endswith("zhihu.com") else USER_AGENT

    def _get(ua: str):
        response = requests.get(
            url,
            headers={
                "User-Agent": ua,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            },
            timeout=(6, timeout),
            stream=True,
            allow_redirects=True,
        )
        response.raise_for_status()
        return response

    response = None
    error_text = ""
    try:
        response = _get(agent_ua)
    except requests.RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", 0) or 0
        error_text = f"{type(exc).__name__}: {exc}"
        # 只有"被挡住"才值得换身份重试；404 再试也是白花时间
        if status in (401, 403, 429) and agent_ua != ANTI_BOT_UA:
            try:
                response = _get(ANTI_BOT_UA)
            except requests.RequestException as second:
                error_text = f"{type(second).__name__}: {second}"
        if response is None:
            response = _json_fallback(url, timeout)
        if response is None:
            # 站点级反爬（UNESCO、百科、政务站常见）：交给文本代理读一次
            proxied = _proxy_text(url, timeout)
            if proxied is not None:
                focused = _focus_window(proxied["text"], focus, max(max_chars, 6000))
                proxied["chars"] = len(proxied["text"])
                proxied["text"] = focused[:max_chars]
                proxied["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
                return proxied
            return {
                "ok": False,
                "url": url,
                "error": error_text,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }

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
    try:
        if "json" in content_type:
            data = json.loads(_decode(raw, response.encoding))
            flat = _flatten_json(data)
            text = "\n".join(flat) if flat else json.dumps(data, ensure_ascii=False)
        elif "html" in content_type or "xml" in content_type or looks_html:
            title, text = _extract_html(_decode_html(raw, response.encoding))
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

    # 知乎个人主页是 JS 渲染，抓下来只有骨架；改取该用户的公开资料接口补上计数
    if (
        parsed.netloc.lower().endswith("zhihu.com")
        and parsed.path.startswith("/people/")
        and len(text) < 1500
    ):
        extra = _json_fallback(url, timeout)
        if extra is not None:
            try:
                payload = json.loads(_decode(extra.content, extra.encoding))
                flat = _flatten_json(payload)
                if flat:
                    text = "（个人主页为 JS 渲染，以下取自该用户公开资料接口）\n" + "\n".join(flat)
                    title = payload.get("name") or title
            except Exception:
                pass

    total_chars = len(text)
    paragraphs = text.count("\n") + 1 if text else 0
    truncated = total_chars > max_chars or download_truncated
    visible = text[:max_chars]

    return {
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
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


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
