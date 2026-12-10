"""ask：常驻问答循环，终端里像图 2 那样一问一答。

默认走 agent 多轮循环：模型自己决定调 web_search / web_fetch，
终端实时打印「第 N 轮 → 工具名(参数) → 结果摘要」的调用轨迹。

输入 :q / exit / quit 退出，:h 看帮助，:trace 切换轨迹显示。

用法：
    .venv/bin/python ask.py                 # agent 多轮 + 工具轨迹
    .venv/bin/python ask.py --pipeline      # 固定四步流水线（旧行为）
    .venv/bin/python ask.py --no-trace      # 只看答案，不看过程
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule

import index
from index import run_agent, run_research

console = Console()

HELP = """[bold]可用命令[/bold]
  :q / exit / quit   退出
  :h                 显示本帮助
  :trace             切换是否显示工具调用轨迹
  :yes               这条答案对了（写进记忆）
  :no 原因           这条答案不对（写进记忆，下次会提醒自己）
  :clear             清屏

直接输入问题回车即可开始检索。默认由模型自行决定多轮检索：
每轮的 web_search / web_fetch 调用、参数和结果都会实时打印。"""

TOOL_LABEL = {
    "web_search": "web_search",
    "web_fetch": "web_fetch",
    "browser_fetch": "browser_fetch",
    "get_time": "get_time",
}


def _brief_args(name: str, args: dict) -> str:
    """把工具参数压成一行，终端里不刷屏。"""
    args = args or {}
    if name == "web_search":
        query = str(args.get("query") or "")[:60]
        limit = args.get("limit")
        return f'query="{query}"' + (f" limit={limit}" if limit else "")
    if name in ("web_fetch", "browser_fetch"):
        url = args.get("url") or (args.get("urls") or [""])[0]
        return f'url="{str(url or "")[:90]}"'
    if name == "get_time":
        return f'timezone="{args.get("timezone") or "Asia/Shanghai"}"'
    return json.dumps(args, ensure_ascii=False)[:100]


class TracePrinter:
    """把 agent 事件流打印成「轮次 + 工具调用」的轨迹。"""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.round = 0
        self.tool_calls = 0
        self.calls: dict[str, int] = {}
        self.round_had_tool = True  # 第 1 轮还没开始，先当作有工具，避免多余提示
        self.answered_round = 0

    def __call__(self, event: dict) -> None:
        stage = event.get("stage")
        status = event.get("status")
        # Event.to_dict() 会把 data 里的字段平铺到顶层，直接读 event 即可
        data = event

        # 统计与显示开关无关：--no-trace 时只隐藏过程，最后的调用次数仍然准确
        if stage == "round" and status == "running":
            self.round = data.get("round") or self.round + 1
            self.round_had_tool = False
        if stage == "tool":
            name = data.get("name") or "tool"
            if status == "running":
                self.round_had_tool = True
            else:
                self.tool_calls += 1
                self.calls[name] = self.calls.get(name, 0) + 1

        if not self.enabled:
            return

        if stage == "round" and status == "running":
            if self.round > 1:
                console.print()
            console.print(f"[bold cyan]── 第 {self.round} 轮 ──[/bold cyan]")
            return

        if stage == "tool":
            name = data.get("name") or "tool"
            if status == "running":
                self.round_had_tool = True
                console.print(
                    f"  [magenta]→[/magenta] [bold]{name}[/bold] "
                    f"[dim]{_brief_args(name, data.get('arguments') or {})}[/dim]"
                )
                return
            summary = data.get("summary") or ("失败" if status != "ok" else "完成")
            if status == "ok":
                console.print(
                    f"  [green]←[/green] {summary} "
                    f"[dim]· {int(data.get('elapsed_ms') or 0)} ms[/dim]"
                )
            else:
                detail = " ".join(str(event.get("message") or "失败").split())[:80]
                console.print(f"  [red]×[/red] {summary} [dim]{detail}[/red]")
            return

        if stage == "answer":
            if status == "ok" and self.round != self.answered_round:
                self.answered_round = self.round
                if not self.round_had_tool:
                    console.print("  [dim]（本轮未调用工具，直接作答）[/dim]")
            if status == "error":
                console.print(f"[red]模型不可用：{event.get('message')}[/red]")

    def stats(self) -> str:
        if not self.tool_calls:
            return "本轮未触发工具调用"
        detail = " / ".join(f"{name} ×{count}" for name, count in self.calls.items())
        return f"{self.round} 轮 · {self.tool_calls} 次工具调用（{detail}）"


def _print_sources(sources: list[dict]) -> None:
    if not sources:
        return
    console.print()
    console.print(Rule("来源", style="dim", align="left"))
    for position, source in enumerate(sources, 1):
        console.print(f"[dim]{position}.[/dim] {(source.get('title') or '(无标题)').strip()}")
        console.print(f"   [blue]{source.get('url', '')}[/blue]")


def _save_trace(trace: dict) -> Path | None:
    """把本次轨迹落盘，答辩/排查时可以直接打开看每一步。"""
    if not trace:
        return None
    target = Path("var") / "traces"
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{trace.get('trace_id') or 'trace'}.json"
    path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _print_legacy_trace(report: dict) -> None:
    """--pipeline 模式没有多轮，仍把四步流水线的细节打印出来。"""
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


def ask_once(query: str, args, trace: bool) -> None:
    console.print()
    console.print(f"[bold cyan]问题：[/bold cyan]{query}")

    if args.pipeline:
        with console.status("[dim]检索 + 抓取 + 整理中…[/dim]", spinner="dots"):
            report = run_research(
                query,
                limit=args.limit,
                max_chars=args.max_chars,
                timezone_name=args.timezone,
            )
        if trace:
            _print_legacy_trace(report)
        printer = None
    else:
        config = index.load_config()
        # 关掉预检索：让模型自己走「搜索 → 抓取 → 作答」，轨迹才是真实的多轮调用
        config.setdefault("agent", {})["use_quick_answer"] = False
        deadline = float((config.get("budget") or {}).get("deadline_s") or 120)
        printer = TracePrinter(enabled=trace)
        console.print()
        report = run_agent(
            query,
            config=config,
            deadline_s=deadline,
            on_event=printer,
        )

    answer = report.get("answer") or {}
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
    else:
        console.print(f"[red]没有拿到答案：{answer.get('error') or '模型不可用'}[/red]")

    _print_sources(report.get("sources") or [])

    model = (answer.get("model") or index.model_name()) if answer.get("ok") else "本地摘要"
    state = "完成" if answer.get("ok") else "降级"
    elapsed = float(report.get("elapsed_ms") or 0) / 1000
    console.print()
    console.print(f"[dim]{model} · {state} · {elapsed:.1f}s[/dim]")

    if printer is not None:
        console.print(f"[dim]轨迹：{printer.stats()}[/dim]")
        path = _save_trace(report.get("trace") or {})
        if path is not None:
            console.print(f"[dim]trace 文件：{path}[/dim]")
    console.print()


def main() -> int:
    parser = argparse.ArgumentParser(description="常驻问答：agent 多轮检索 + 工具调用轨迹")
    parser.add_argument("--limit", type=int, default=5, help="融合后保留的结果数")
    parser.add_argument("--max-chars", type=int, default=3000, help="正文最多字符数")
    parser.add_argument("--timezone", default="Asia/Shanghai", help="IANA 时区")
    parser.add_argument("--trace", dest="trace", action="store_true", default=True,
                        help="显示工具调用轨迹（默认开）")
    parser.add_argument("--no-trace", dest="trace", action="store_false",
                        help="关闭工具调用轨迹")
    parser.add_argument("--pipeline", action="store_true",
                        help="改用固定四步流水线，而不是 agent 多轮循环")
    args = parser.parse_args()

    trace = args.trace
    config = index.load_config()
    backends = " / ".join(
        (config.get("tools", {}).get("web_search", {}) or {}).get("backends") or []
    )
    mode = "流水线" if args.pipeline else "agent 多轮"
    console.print(
        Panel(
            f"[bold]联网研究助手[/bold] 已就绪（{mode}）\n"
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
            console.print(f"[dim]工具轨迹：{'开' if trace else '关'}[/dim]\n")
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
