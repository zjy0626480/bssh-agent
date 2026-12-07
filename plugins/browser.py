"""browser 插件：用真实浏览器会话抓取动态页面 / 需要登录的页面。

两个引擎，自动降级：
  playwright  真浏览器（可执行 JS、可截图），需 `pip install playwright`
  requests    requests.Session，支持表单登录 + 带 Cookie 抓取（零额外依赖）

配置（.bssh/config.json -> tools.browser）：
    {"engine": "auto", "timeout": 20, "headless": true,
     "login": {"url": "...", "user_field": "username", "user": "...",
               "pass_field": "password", "pass_env": "SITE_PASS"}}

注意：口令只从环境变量读，不写进配置。
"""

from __future__ import annotations

import os
import re
import time

from core.types import ToolResult, ToolSpec

NAME = "browser"
_SETTINGS: dict = {"engine": "auto", "timeout": 20, "headless": True}


def setup(settings: dict) -> None:
    if settings:
        _SETTINGS.update(settings)


def _playwright_ready() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return False
    return True


def engine() -> str:
    choice = str(_SETTINGS.get("engine", "auto")).lower()
    if choice == "playwright":
        return "playwright" if _playwright_ready() else "requests"
    if choice == "requests":
        return "requests"
    return "playwright" if _playwright_ready() else "requests"


def _clean(text: str) -> str:
    lines = [" ".join(line.split()) for line in (text or "").splitlines()]
    return "\n".join(line for line in lines if line)


def _fetch_requests(url: str, max_chars: int) -> dict:
    """会话式抓取：先登录（可选），再带 Cookie 取页面。"""
    import requests
    from lxml import html as LH

    started = time.perf_counter()
    timeout = float(_SETTINGS.get("timeout", 20))
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}
    session = requests.Session()
    session.headers.update(headers)

    login = _SETTINGS.get("login") or {}
    if login.get("url"):
        password = os.environ.get(login.get("pass_env", ""), "") if login.get("pass_env") else login.get("password", "")
        try:
            session.post(
                login["url"],
                data={
                    login.get("user_field", "username"): login.get("user", ""),
                    login.get("pass_field", "password"): password,
                },
                timeout=timeout,
            )
        except Exception as exc:
            return {"ok": False, "error": f"登录失败：{type(exc).__name__}: {exc}", "engine": "requests"}

    try:
        response = session.get(url, timeout=timeout)
        response.raise_for_status()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "engine": "requests"}

    raw = response.content[:2_000_000]
    try:
        tree = LH.fromstring(raw)
    except Exception:
        return {
            "ok": True,
            "title": "",
            "url": response.url,
            "text": raw.decode("utf-8", "ignore")[:max_chars],
            "chars": min(len(raw), max_chars),
            "engine": "requests",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "quality": "low",
        }

    for node in tree.xpath("//script|//style|//noscript|//nav|//footer|//header|//form|//iframe"):
        node.getparent().remove(node)
    title = (tree.findtext(".//title") or "").strip()
    text = _clean(tree.text_content())[:max_chars]
    return {
        "ok": bool(text),
        "title": title,
        "url": response.url,
        "text": text,
        "chars": len(text),
        "engine": "requests",
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "quality": "high" if len(text) > 1200 else ("medium" if len(text) > 300 else "low"),
    }


def _fetch_playwright(url: str, max_chars: int, wait_selector: str = "", screenshot: str = "") -> dict:
    from playwright.sync_api import sync_playwright

    started = time.perf_counter()
    timeout_ms = int(float(_SETTINGS.get("timeout", 20)) * 1000)
    login = _SETTINGS.get("login") or {}
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=bool(_SETTINGS.get("headless", True)))
            page = browser.new_page(user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36")
            if login.get("url"):
                page.goto(login["url"], timeout=timeout_ms)
                password = os.environ.get(login.get("pass_env", ""), "") if login.get("pass_env") else login.get("password", "")
                if login.get("user_selector"):
                    page.fill(login["user_selector"], login.get("user", ""))
                if login.get("pass_selector"):
                    page.fill(login["pass_selector"], password)
                if login.get("submit_selector"):
                    page.click(login["submit_selector"])
                    page.wait_for_timeout(1500)

            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if wait_selector:
                page.wait_for_selector(wait_selector, timeout=timeout_ms)
                page.wait_for_timeout(800)
            text = _clean(page.inner_text("body"))[:max_chars]
            title = page.title()
            if screenshot:
                page.screenshot(path=screenshot, full_page=True)
            browser.close()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "engine": "playwright"}

    return {
        "ok": bool(text),
        "title": title,
        "url": url,
        "text": text,
        "chars": len(text),
        "engine": "playwright",
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "quality": "high" if len(text) > 1200 else ("medium" if len(text) > 300 else "low"),
    }


def fetch(url: str, max_chars: int = 3000, wait_selector: str = "", screenshot: str = "") -> dict:
    if engine() == "playwright":
        return _fetch_playwright(url, max_chars, wait_selector, screenshot)
    return _fetch_requests(url, max_chars)


def _handle(args: dict, ctx) -> ToolResult:
    url = (args.get("url") or "").strip()
    if not re.match(r"^https?://", url):
        return ToolResult(ok=False, error="需要一个 http(s) 地址")
    page = fetch(
        url,
        max_chars=int(args.get("max_chars") or 3000),
        wait_selector=args.get("wait_selector", ""),
        screenshot=args.get("screenshot", ""),
    )
    if not page.get("ok"):
        return ToolResult(ok=False, error=page.get("error", "抓取失败"), data={"page": page})
    header = f"[{page['engine']}] {page.get('title') or '(无标题)'} · {page['chars']} 字"
    return ToolResult(ok=True, content=f"{header}\n{page['url']}\n\n{page['text']}", data={"page": page})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="browser_fetch",
            description=(
                "用真实浏览器会话抓取页面，能执行 JS、支持登录态，适合抖音/微博这类动态或反爬站点。"
                "普通静态页优先用 web_fetch。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "目标页面地址"},
                    "wait_selector": {"type": "string", "description": "等这个 CSS 选择器出现再取正文"},
                    "max_chars": {"type": "integer", "description": "正文字数上限"},
                    "screenshot": {"type": "string", "description": "可选，截图保存路径"},
                },
                "required": ["url"],
            },
            handler=_handle,
        )
    ]
