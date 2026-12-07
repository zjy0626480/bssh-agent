"""ask：常驻问答循环，终端里像图 2 那样一问一答。

启动后直接输入问题回车，答案和来源会打印在下面，底部留一行状态。
输入 :q / exit / quit 退出，:h 看帮助，:trace 切换工具细节显示。

用法：
    .venv/bin/python ask.py
    .venv/bin/python ask.py --limit 5 --trace
"""

from __future__ import annotations

import argparse
import sys

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule

import index
from index import run_research

console = Console()

HELP = """[bold]可用命令[/bold]
  :q / exit / quit   退出
  :h                 显示本帮助
  :trace             切换是否显示工具链细节
  :yes               这条答案对了（写进记忆）
  :no 原因           这条答案不对（写进记忆，下次会提醒自己）
  :clear             清屏

直接输入问题回车即可开始检索。"""


def ask_once(query: str, args, trace: bool) -> None:
    with console.status("[dim]检索 + 抓取 + 整理中…[/dim]", spinner="dots"):
        report = run_research(
            query,
            limit=args.limit,
            max_chars=args.max_chars,
            timezone_name=args.timezone,
        )

    if trace:
        console.print()
        time_info = report["time"]
        if time_info.get("ok"):
            console.print(f"[green]① get_time[/green]    {time_info['text']}")
        search_report = report["search"]
        if search_report.get("ok"):
            console.print(
                f"[green]② web_search[/green]  融合 {len(search_report['results'])} 条 / "
                f"{search_report['elapsed_ms']} ms"
            )
            details = " · ".join(
                f"{name} {'OK ' + str(info['count']) + '条' if info.get('ok') else 'FAIL'}"
                f"/{info['ms']}ms"
                for name, info in search_report.get("backends", {}).items()
            )
            console.print(f"[dim]   {details}[/dim]")
        page = report.get("page") or {}
        for attempt in page.get("attempts", []):
            if attempt["ok"]:
                console.print(
                    f"[green]③ web_fetch[/green]   命中 {attempt['url'][:70]} · {attempt['chars']} 字"
                )
            else:
                console.print(
                    f"[yellow]③ web_fetch[/yellow]   跳过 {attempt['url'][:70]} "
                    f"({attempt.get('status') or '失败'})"
                )

    answer = report.get("answer") or {}
    console.print()
    console.print(f"[bold cyan]问题：[/bold cyan]{query}")
    console.print()

    if answer.get("ok"):
        console.print(Markdown(answer["text"]))
    elif report.get("digest"):
        console.print(
            Panel(
                "\n".join(f"· {line}" for line in report["digest"]),
                title="[yellow]本地摘要（大模型未启用）[/yellow]",
                border_style="yellow",
                padding=(0, 1),
            )
        )

    sources = report.get("sources") or []
    if sources:
        console.print()
        console.print(Rule("来源", style="dim", align="left"))
        for position, source in enumerate(sources, 1):
            console.print(f"[dim]{position}.[/dim] {(source.get('title') or '(无标题)').strip()}")
            console.print(f"   [blue]{source.get('url', '')}[/blue]")

    model = index.model_name() if answer.get("ok") else "本地摘要"
    state = "完成" if answer.get("ok") else "降级"
    console.print()
    console.print(f"[dim]{model} · {state} · {report['elapsed_ms'] / 1000:.1f}s[/dim]")
    console.print()


def main() -> int:
    parser = argparse.ArgumentParser(description="常驻问答：搜索 + 抓取 + 大模型总结")
    parser.add_argument("--limit", type=int, default=5, help="融合后保留的结果数")
    parser.add_argument("--max-chars", type=int, default=3000, help="正文最多字符数")
    parser.add_argument("--timezone", default="Asia/Shanghai", help="IANA 时区")
    parser.add_argument("--trace", action="store_true", help="默认显示工具链细节")
    args = parser.parse_args()

    trace = args.trace
    config = index.load_config()
    backends = " / ".join(
        (config.get("tools", {}).get("web_search", {}) or {}).get("backends") or []
    )
    console.print(
        Panel(
            f"[bold]联网研究助手[/bold] 已就绪\n"
            f"模型：[cyan]{index.model_name(config)}[/cyan] · "
            f"Key：{'已配置' if index.available(config) else '[red]缺失[/red]'} · "
            f"后端：{backends or '未配置'}\n"
            f"[dim]输入问题回车开始，:h 看帮助，:q 退出。[/dim]",
            border_style="cyan",
            padding=(0, 1),
        )
    )
    console.print()

    last_query = ""
    while True:
        try:
            raw = console.input("[bold cyan]问题> [/bold cyan]").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break

        if not raw:
            continue
        lowered = raw.lower()
        if lowered in (":q", "exit", "quit", ":quit"):
            break
        if lowered in (":h", "help", ":help"):
            console.print(HELP)
            console.print()
            continue
        if lowered in (":clear", "clear"):
            console.clear()
            continue
        if lowered == ":trace":
            trace = not trace
            console.print(f"[dim]工具细节：{'开' if trace else '关'}[/dim]\n")
            continue
        if lowered.startswith(":yes") or lowered.startswith(":no"):
            if not last_query:
                console.print("[yellow]还没有可反馈的问题。[/yellow]\n")
                continue
            verdict = "yes" if lowered.startswith(":yes") else "no"
            note = raw[len(verdict) + 1 :].strip()
            from plugins.memory import feedback as record_feedback

            record_feedback(last_query, verdict, note or ("答案被认可" if verdict == "yes" else "答案被否定"))
            console.print(f"[dim]已回写记忆：{verdict} · {last_query[:30]}[/dim]\n")
            continue

        try:
            ask_once(raw, args, trace)
            last_query = raw
        except Exception as exc:  # 单次失败不影响继续提问
            console.print(f"[red]出错：{type(exc).__name__}: {exc}[/red]\n")

    console.print("[dim]已退出。[/dim]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
