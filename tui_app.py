"""tui_app：在终端里演示 dsh 最小 agent 的完整工具链。

界面流程：
    输入问题 → ① get_time → ② web_search（多后端并行 + RRF 融合）
             → ③ web_fetch（抓取首条结果正文）→ 本地摘要

保留实验四的 preset 机制：默认 preset 决定后端列表、结果条数和正文字数。
退出：Esc / Ctrl+X / 界面上的“退出”按钮（Ctrl+Q 在部分终端会被拦截）。
"""

from __future__ import annotations

import asyncio
import time

from rich.markdown import Markdown
from rich.markup import escape
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Footer, Input, RichLog, Static

import index
from core.presets import Preset as ToolPreset, PresetManager as ToolPresetManager
from index import (
    build_answer,
    build_digest,
    collect_sources,
    extract_images,
    fetch_best,
    get_time,
    search,
)

DEFAULT_CONFIG = {
    "backends": ["bing", "bing-global", "tavily"],
    "limit": 5,
    "max_chars": 3000,
}


class ResearchTUI(App):
    TITLE = "DSH 最小 Agent · TUI"
    SUB_TITLE = "get_time → web_search（多后端融合）→ web_fetch（多候选回退）→ 大模型答案"

    BINDINGS = [
        ("escape", "quit", "退出"),
        ("ctrl+x", "quit", "退出"),
        ("ctrl+t", "toggle_detail", "详情"),
        ("ctrl+l", "clear_log", "清屏"),
    ]

    CSS = """
    Screen { background: $surface; }
    #main { width: 96%; height: 98%; margin: 0 2; }
    #input-row { height: 3; margin: 1 0; }
    #query { width: 1fr; }
    #run-btn { min-width: 10; margin-left: 1; }
    #sample-btn { min-width: 8; margin-left: 1; }
    #quit-btn { min-width: 8; margin-left: 1; }
    #steps { height: 3; margin-bottom: 1; }
    .step { width: 1fr; height: 3; border: round $primary; padding: 0 1; }
    RichLog { height: 1fr; border: round $accent; padding: 1 2; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.busy = False
        # False = 简洁模式（只留答案和来源），Ctrl+T 切到详细模式看工具链细节
        self.show_detail = False
        self.preset_mgr, self.preset = self._load_preset()
        config = self.preset.config or {}
        self.backends = config.get("backends", DEFAULT_CONFIG["backends"])
        self.limit = int(config.get("limit", DEFAULT_CONFIG["limit"]))
        self.max_chars = int(config.get("max_chars", DEFAULT_CONFIG["max_chars"]))
        # 题干里若有图片链接，多模态插件会把它拼进模型输入
        self.pending_images: list[str] = []
        # 上一条问题，:yes / :no 反馈要用它定位记忆
        self.last_query = ""

    # ---------- preset ----------
    def _load_preset(self) -> tuple[ToolPresetManager, ToolPreset]:
        manager = ToolPresetManager()
        try:
            preset = manager.load_and_register("default")
        except FileNotFoundError:
            preset = ToolPreset("default", "web_search", dict(DEFAULT_CONFIG))
            manager.save_preset(preset)
            preset = manager.load_and_register("default")

        config = preset.config or {}
        if preset.tool_module != "web_search" or "backends" not in config:
            preset = ToolPreset("default", "web_search", dict(DEFAULT_CONFIG))
            manager.save_preset(preset)
            preset = manager.load_and_register("default")
        return manager, preset

    # ---------- UI ----------
    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            with Horizontal(id="input-row"):
                yield Input(placeholder="输入问题，例如：Python 3.13 是什么时候发布的？", id="query")
                yield Button("研究", id="run-btn", variant="primary")
                yield Button("示例", id="sample-btn")
                yield Button("退出", id="quit-btn", variant="error")
            with Horizontal(id="steps"):
                yield Static("① 时间\n待运行", id="step-time", classes="step")
                yield Static("② 搜索\n待运行", id="step-search", classes="step")
                yield Static("③ 抓取\n待运行", id="step-fetch", classes="step")
                yield Static("④ 答案\n待运行", id="step-answer", classes="step")
            yield RichLog(id="results", markup=True, highlight=True, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        log = self.query_one("#results", RichLog)
        log.write(
            "[dim]输入问题后回车。:yes 认可 / :no 原因 写进记忆 · Esc 退出 · Ctrl+T 工具详情 · Ctrl+L 清屏[/dim]"
        )
        self.query_one("#query", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "run-btn":
            self.run_worker(self._do_research(), exclusive=True)
        elif event.button.id == "sample-btn":
            self.query_one("#query", Input).value = "Python 3.13 是什么时候发布的？"
            self.query_one("#query", Input).focus()
        elif event.button.id == "quit-btn":
            self.exit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        value = (event.value or "").strip()
        # :yes / :no 是反馈命令，不触发新一轮研究
        if value.startswith(":yes") or value.startswith(":no"):
            self._record_feedback(value)
            self.query_one("#query", Input).value = ""
            return
        self.run_worker(self._do_research(), exclusive=True)

    def _record_feedback(self, raw: str) -> None:
        log = self.query_one("#results", RichLog)
        if not self.last_query:
            log.write("[yellow]还没有可反馈的问题，先问一个。[/yellow]")
            return
        verdict = "yes" if raw.startswith(":yes") else "no"
        note = raw[len(verdict) + 1 :].strip()
        try:
            index.feedback(self.last_query, verdict, note or ("答案被认可" if verdict == "yes" else "答案被否定"))
        except Exception as exc:  # 记忆写失败不能影响主流程
            log.write(f"[red]记忆写入失败：{escape(str(exc))}[/red]")
            return
        mark = "[green]认可[/green]" if verdict == "yes" else "[red]否定[/red]"
        log.write(f"[dim]已回写记忆：{mark} · {escape(self.last_query[:30])}[/dim]")

    def action_clear_log(self) -> None:
        self.query_one("#results", RichLog).clear()

    def action_toggle_detail(self) -> None:
        self.show_detail = not self.show_detail
        self.notify(
            "详细模式：显示后端耗时与候选抓取" if self.show_detail else "简洁模式：只显示答案与来源",
            timeout=2,
        )

    # ---------- 状态 ----------
    def _set_step(self, key: str, state: str, detail: str = "") -> None:
        labels = {
            "time": "① 时间",
            "search": "② 搜索",
            "fetch": "③ 抓取",
            "answer": "④ 答案",
        }
        marks = {
            "idle": "[dim]待运行[/dim]",
            "run": "[yellow]运行中…[/yellow]",
            "ok": "[green]完成[/green]",
            "fail": "[red]失败[/red]",
            "skip": "[dim]跳过[/dim]",
        }
        text = f"{labels[key]}\n{marks.get(state, state)}"
        if detail:
            text += f" [dim]{escape(detail)[:22]}[/dim]"
        self.query_one(f"#step-{key}", Static).update(text)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.query_one("#query", Input).disabled = busy
        self.query_one("#run-btn", Button).disabled = busy
        self.query_one("#sample-btn", Button).disabled = busy

    # ---------- 主流程 ----------
    async def _do_research(self) -> None:
        if self.busy:
            return
        inp = self.query_one("#query", Input)
        query = inp.value.strip()
        if not query:
            self.query_one("#results", RichLog).write("[yellow]请先输入一个问题。[/yellow]")
            return

        self._set_busy(True)
        self.last_query = query
        log = self.query_one("#results", RichLog)
        log.clear()
        log.write(f"[bold cyan]问题：{escape(query)}[/bold cyan]")
        self.pending_images = extract_images(query)
        if self.pending_images:
            log.write(
                f"[cyan]题目含 {len(self.pending_images)} 张图片："
                f"{escape(self.pending_images[0][:70])}[/cyan]"
            )
        if self.show_detail:
            log.write(f"[dim]preset={self.preset.name} · 后端={', '.join(self.backends)}[/dim]")
        log.write("")

        started = time.perf_counter()
        try:
            time_info = await self._step_time(log)
            report = await self._step_search(log, query)
            page = None
            if report.get("ok"):
                page = await self._step_fetch(log, report)
            answer = await self._step_answer(log, query, time_info, report, page)

            model = (answer or {}).get("model") or "本地摘要"
            log.write(
                f"\n[dim]{escape(model)} · 总耗时 {int((time.perf_counter() - started) * 1000)} ms[/dim]"
            )
        except Exception as exc:  # 保证界面不因单个异常崩溃
            log.write(f"[red]执行出错：{type(exc).__name__}: {escape(str(exc))}[/red]")
        finally:
            self._set_busy(False)
            self.query_one("#query", Input).focus()

    async def _step_time(self, log: RichLog) -> dict:
        self._set_step("time", "run")
        begin = time.perf_counter()
        info = await asyncio.to_thread(get_time, "Asia/Shanghai")
        cost = int((time.perf_counter() - begin) * 1000)
        if not info.get("ok"):
            self._set_step("time", "fail")
            log.write(f"[red]① get_time 失败：{escape(info.get('error', ''))}[/red]")
            return info
        self._set_step("time", "ok", info["time"])
        if self.show_detail:
            log.write(
                f"[green]① get_time[/green]  {escape(info['text'])}  [dim]{cost} ms[/dim]"
            )
        return info

    async def _step_search(self, log: RichLog, query: str) -> dict:
        self._set_step("search", "run")
        report = await asyncio.to_thread(
            search, query, self.limit, self.backends, 12.0
        )
        if not report.get("ok"):
            self._set_step("search", "fail")
            log.write("[red]② web_search 失败[/red]")
            for error in report.get("errors", []):
                log.write(f"   [red]{escape(error)}[/red]")
            log.write("")
            return report

        ok_backends = sum(1 for info in report["backends"].values() if info.get("ok"))
        total_backends = len(report["backends"]) or 1
        cached = "  [cyan]缓存[/cyan]" if report.get("cached") else ""
        self._set_step("search", "ok", f"{len(report['results'])} 条")
        log.write(
            f"[green]② web_search[/green]  {ok_backends}/{total_backends} 后端 · "
            f"{len(report['results'])} 条 / {report['elapsed_ms']} ms{cached}"
        )

        if self.show_detail:
            for name, info in report["backends"].items():
                if info.get("ok"):
                    log.write(
                        f"   [green]OK  [/green] {name:<12} {info['count']} 条  "
                        f"[dim]{info['ms']} ms[/dim]"
                    )
                else:
                    reason = escape((info.get("error") or "无结果")[:48])
                    log.write(
                        f"   [red]FAIL[/red] {name:<12} [dim]{reason} · {info['ms']} ms[/dim]"
                    )
            if len(report.get("queries") or []) > 1:
                log.write(f"   [dim]扩展查询：{' | '.join(report['queries'])}[/dim]")
            log.write("")
            for seq, item in enumerate(report["results"], 1):
                sources = "/".join(item.get("sources", []))
                log.write(
                    f"  [bold]{seq}.[/bold] {escape(item['title'])}  "
                    f"[dim][{escape(sources)}][/dim]"
                )
                log.write(f"     [blue]{escape(item['url'])}[/blue]")
        log.write("")
        return report

    async def _step_fetch(self, log: RichLog, report: dict) -> dict:
        urls = [item["url"] for item in report["results"][:3]]
        self._set_step("fetch", "run", f"{len(urls)} 候选")
        page = await asyncio.to_thread(fetch_best, urls, self.max_chars, 18.0, 3)

        if self.show_detail:
            log.write(f"[green]③ web_fetch[/green]  并行试抓 {len(urls)} 条候选")
            for attempt in page.get("attempts", []):
                if attempt.get("picked"):
                    tag = "[green]命中[/green]"
                elif attempt.get("ok"):
                    tag = "[dim]备用[/dim]"
                else:
                    tag = "[yellow]跳过[/yellow]"
                detail = (
                    f"{attempt['chars']} 字"
                    if attempt.get("ok")
                    else escape(str(attempt.get("status") or attempt.get("error", "")))[:38]
                )
                log.write(f"   {tag} {escape(attempt['url'][:64])} [dim]({detail})[/dim]")

        if not page.get("ok"):
            self._set_step("fetch", "fail", "全部失败")
            log.write(f"[red]③ web_fetch 全部失败：{escape(page.get('error', ''))}[/red]\n")
            return page

        self._set_step("fetch", "ok", f"{page['chars']} 字")
        log.write(
            f"[green]③ web_fetch[/green]  {page['chars']} 字 / {page['elapsed_ms']} ms · "
            f"第 {page.get('tried', 1)} 条"
            + (f"  [yellow]{page.get('quality')}[/yellow]" if page.get("degraded") else "")
        )
        if self.show_detail:
            log.write(f"   {escape(page.get('title') or '(无标题)')}")
            log.write(f"   [dim]{escape(page['url'])}[/dim]")
        log.write("")
        return page

    async def _step_answer(
        self,
        log: RichLog,
        query: str,
        time_info: dict,
        report: dict,
        page: dict | None,
    ) -> dict:
        self._set_step("answer", "run")
        log.write("[bold]答案[/bold]")
        answer = await asyncio.to_thread(
            build_answer, query, time_info, report, page, self.pending_images
        )

        if answer.get("ok"):
            try:  # 只影响状态栏的小字，不能因为显示模型名把整段答案弄丢
                model = index.model_name()
            except Exception:
                model = "模型"
            self._set_step("answer", "ok", model)
            log.write(Markdown(answer["text"]))
        else:
            self._set_step("answer", "fail", "本地摘要")
            log.write(f"[yellow]{escape(answer.get('error', '大模型不可用'))}[/yellow]")
            for line in build_digest(time_info, report, page, query):
                log.write(f"  [cyan]·[/cyan] {escape(line)}")

        sources = collect_sources(report, page)
        if sources:
            log.write("\n[bold]来源[/bold]")
            for seq, source in enumerate(sources, 1):
                log.write(
                    f"  [dim]{seq}.[/dim] {escape(source.get('title') or '(无标题)')}"
                )
                log.write(f"     [blue]{escape(source.get('url', ''))}[/blue]")
        return answer



if __name__ == "__main__":
    ResearchTUI().run()
