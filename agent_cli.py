"""agent_cli：终端里直接看答案的研究助手（图 2 那种样式）。

默认只显示：问题 → 答案（Markdown 渲染）→ 来源 → 底部状态行。
加 --trace 才展开 get_time / web_search / web_fetch 的工具细节。

示例：
    .venv/bin/python agent_cli.py "牛来票房"
    .venv/bin/python agent_cli.py "Python 3.13 是什么时候发布的？" --trace
    .venv/bin/python agent_cli.py "今天 AI 有什么新闻" --json > report.json
"""

from __future__ import annotations

import argparse
import json
import sys

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule

import index
from index import run_research

console = Console()


def _backend_line(report: dict) -> str:
    parts = []
    for name, info in report.get("backends", {}).items():
        if info.get("ok"):
            parts.append(f"{name} OK {info['count']}条/{info['ms']}ms")
        else:
            parts.append(f"{name} FAIL/{info['ms']}ms")
    return " · ".join(parts)


def _print_trace(report: dict) -> None:
    """工具链细节，答辩/排障时用。"""
    time_info = report["time"]
    if time_info.get("ok"):
        console.print(f"[green]① get_time[/green]    {time_info['text']}")
    else:
        console.print(f"[red]① get_time    失败：{time_info.get('error')}[/red]")

    search_report = report["search"]
    if search_report.get("ok"):
        console.print(
            f"[green]② web_search[/green]  融合 {len(search_report['results'])} 条 / "
            f"{search_report['elapsed_ms']} ms"
        )
        console.print(f"[dim]   {_backend_line(search_report)}[/dim]")
        for position, item in enumerate(search_report["results"], 1):
            console.print(
                f"[dim]   {position}. {item['title'][:60]}  "
                f"[{'/'.join(item.get('sources', []))}][/dim]"
            )
    else:
        console.print(
            f"[red]② web_search   失败：{'；'.join(search_report.get('errors') or [])}[/red]"
        )

    page = report.get("page")
    for attempt in (page or {}).get("attempts", []):
        line = f"③ web_fetch   {attempt['url'][:70] if not attempt.get('picked') else attempt['url']}"
        if attempt.get("picked"):
            console.print(f"[green]{line}[/green] · {attempt['chars']} 字 [bold]命中[/bold]")
        elif attempt.get("ok"):
            console.print(f"[dim]{line} · {attempt['chars']} 字 备用[/dim]")
        else:
            console.print(
                f"[yellow]{line} 跳过 ({attempt.get('status') or attempt.get('error', '')})[/yellow]"
            )
    if page and page.get("ok"):
        console.print(
            f"[dim]   正文 {page['chars']} 字 / {page['elapsed_ms']} ms · "
            f"第 {page.get('tried', 1)} 条采用[/dim]"
        )
    elif page:
        console.print(f"[red]③ web_fetch    全部失败：{page.get('error')}[/red]")
    console.print()


def _print_sources(sources: list[dict]) -> None:
    if not sources:
        return
    console.print(Rule("来源", style="dim", align="left"))
    for position, source in enumerate(sources, 1):
        title = (source.get("title") or "").strip() or "(无标题)"
        console.print(f"[dim]{position}.[/dim] {title}")
        console.print(f"   [blue]{source.get('url', '')}[/blue]")


def _status_line(report: dict) -> str:
    answer = report.get("answer") or {}
    configured = index.model_name()
    if answer.get("ok"):
        model = configured
        state = "完成"
    elif not index.available():
        model = "本地摘要"
        state = "未配置模型"
    else:
        model = configured
        state = "模型不可用"
    seconds = report["elapsed_ms"] / 1000
    return f"{model} · {state} · {seconds:.1f}s"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="联网搜索 + 抓取 + 大模型总结的终端助手"
    )
    parser.add_argument("query", nargs="*", help="要研究的问题")
    parser.add_argument("--limit", type=int, default=5, help="融合后保留的结果数")
    parser.add_argument("--max-chars", type=int, default=3000, help="正文最多字符数")
    parser.add_argument("--timezone", default="Asia/Shanghai", help="IANA 时区")
    parser.add_argument("--trace", action="store_true", help="显示工具链细节")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    args = parser.parse_args()

    query = " ".join(args.query).strip()
    if not query:
        parser.print_help()
        return 2

    with console.status("[dim]检索中…[/dim]", spinner="dots"):
        report = run_research(
            query,
            limit=args.limit,
            max_chars=args.max_chars,
            timezone_name=args.timezone,
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    console.print()
    console.print(f"[bold cyan]问题：[/bold cyan]{query}")

    if args.trace:
        console.print()
        _print_trace(report)

    answer = report.get("answer") or {}
    if answer.get("ok"):
        console.print()
        console.print(Markdown(answer["text"]))
    elif report.get("digest"):
        console.print()
        console.print(
            Panel(
                "\n".join(f"· {line}" for line in report["digest"]),
                title="[yellow]本地摘要（大模型未启用）[/yellow]",
                border_style="yellow",
                padding=(0, 1),
            )
        )
        if answer.get("error"):
            console.print(f"[dim]{answer['error']}[/dim]")

    console.print()
    _print_sources(report.get("sources") or [])
    console.print()
    console.print(f"[dim]{_status_line(report)}[/dim]")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
