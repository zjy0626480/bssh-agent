"""tests/test_selfhost_chain.py —— 自建冷门页面的完整抓取链路自测（离线）。

按「自己搭一个冷门站点，挑某段落提问，考定位 URL → 进入网站 → 提取正文 →
交给模型分析」的思路，这里把链路里不花钱的部分自动化：

1. 本地起一个只对本机开放的测试站点（随机端口，不访问外网）；
2. web_fetch 抓到页面后：标题、正文、focus 定位段落都要正确；
3. 页内的原始文件链接（公告/PDF）要能从正文链接里被识别出来；
4. 同名关键词在页面里只出现一次，focus 能把它所在段落优先取出来。

用法： python tests/test_selfhost_chain.py
"""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from plugins import fetch_impl  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


TOKEN = "登记号 ZX-87241-K"
FACT = "本项目 2026 年度核定预算为 4820 万元，承担单位为滨海测绘所。"

PAGE = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>冷门测试页 · 项目公示</title>
<meta property="og:image" content="/images/hero-budget-chart.png">
</head>
<body>
<nav><img src="/static/logo.png" width="120" height="40"><a href="/about">关于我们</a> <a href="/login">登录</a></nav>
<article>
  <h1>项目公示</h1>
  <p>本页为离线自测用的冷门页面，正文只出现一次关键信息。</p>
  <p>{FACT}</p>
  <p>经费构成见下图：<img src="/images/budget-breakdown.png" width="640" height="480" alt="经费构成图"></p>
  <p>项目编号：{TOKEN}，其余细节见附件。<img data-src="/images/approval-seal.jpg" alt="审批盖章"></p>
  <p><a href="/files/2026-budget-disclosure.pdf">2026 年度预算披露公告 (PDF)</a></p>
</article>
<footer><img src="/static/qrcode.png" width="80" height="80">版权所有</footer>
</body></html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/page"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *_args):  # 静音
        pass


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/page.html"
        page = fetch_impl.fetch_best([url], max_chars=3000, timeout=8.0, focus="登记号")
        check("本地页面抓取成功", bool(page.get("ok")), str(page.get("error")))
        text = page.get("text") or ""
        check("标题被正确提取", "项目公示" in (page.get("title") or ""), page.get("title", ""))
        check("正文包含关键事实", FACT in text, text[:100])
        check("focus 关键词所在段落被保留", TOKEN in text, "")
        check("focus 定位时其它无关段落让位", "关于我们" not in text or len(text) < 400, text[:120])
        links = page.get("doc_links") or []
        check(
            "页内 PDF 附件链接被识别",
            any(str(item.get("url", "")).endswith("2026-budget-disclosure.pdf") for item in links),
            str(links),
        )
        # 图片链路：正文配图要被提取，导航栏 logo / 页脚二维码等装饰图要滤掉
        images = page.get("page_images") or []
        img_urls = [str(item.get("url", "")) for item in images]
        check("og:image 页面主图被提取", any(u.endswith("hero-budget-chart.png") for u in img_urls), str(img_urls))
        check("正文内容图被提取", any(u.endswith("budget-breakdown.png") for u in img_urls), str(img_urls))
        check("延迟加载的内容图被提取", any(u.endswith("approval-seal.jpg") for u in img_urls), str(img_urls))
        check("导航 logo 被滤掉", all("logo" not in u for u in img_urls), str(img_urls))
        check("页脚二维码被滤掉", all("qrcode" not in u for u in img_urls), str(img_urls))
        check("图片地址补成绝对 URL", all(u.startswith("http") for u in img_urls), str(img_urls))

        # 从题干只给网址的问句里，multimodal 不应凭空造图；图应来自页面抓取结果
        from plugins import multimodal  # noqa: E402

        text_only_images = multimodal.extract_images(f"这个页面讲了什么：{url}")
        check("题干无图片链接时不臆造图片", text_only_images == [], str(text_only_images))
    finally:
        server.shutdown()
        server.server_close()

    passed = sum(1 for _n, ok, _d in results if ok)
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
