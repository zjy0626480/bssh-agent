"""core.registry：插件动态加载 + 工具注册表。

插件契约（每个 plugins/<name>.py 提供）：

    NAME = "web_search"                 # 必须与配置里的名字一致
    def setup(settings: dict) -> None   # 可选，注入配置
    def tools() -> list[ToolSpec]       # 必须，返回本插件提供的工具
    HOOKS = {"before_answer": fn}       # 可选，生命周期钩子

加载完全由 `.bssh/config.json` 的 plugins.enabled 决定，
命令行入口不 import 任何具体插件，因此可以热插拔。
"""

from __future__ import annotations

import importlib
import time
from typing import Any

from .types import ToolContext, ToolResult, ToolSpec


class PluginError(RuntimeError):
    pass


class Registry:
    def __init__(self, config: dict) -> None:
        self.config = config
        self.tools: dict[str, ToolSpec] = {}
        self.loaded: list[str] = []
        self.failed: dict[str, str] = {}
        self.hooks: dict[str, list[tuple[str, Any]]] = {}

    # ---------- 加载 ----------
    def load_plugins(self) -> "Registry":
        plugin_cfg = self.config.get("plugins", {}) or {}
        enabled = plugin_cfg.get("enabled", []) or []
        package = plugin_cfg.get("dir", "plugins").replace("/", ".").strip(".")

        for name in enabled:
            try:
                module = importlib.import_module(f"{package}.{name}")
            except Exception as exc:
                # 插件缺失不应让整个 Agent 起不来，记下来继续
                self.failed[name] = f"{type(exc).__name__}: {exc}"
                continue
            self._register(name, module)
        return self

    def _register(self, name: str, module: Any) -> None:
        settings = (self.config.get("tools", {}) or {}).get(name, {})
        setup = getattr(module, "setup", None)
        if callable(setup):
            try:
                setup(settings)
            except Exception as exc:
                self.failed[name] = f"setup 失败 {type(exc).__name__}: {exc}"
                return

        factory = getattr(module, "tools", None)
        if not callable(factory):
            self.failed[name] = "缺少 tools() 函数"
            return

        for spec in factory() or []:
            if not isinstance(spec, ToolSpec):
                self.failed[name] = "tools() 必须返回 ToolSpec 列表"
                return
            spec.plugin = name
            if spec.name in self.tools:
                # 同名工具后注册的覆盖先注册的，便于用插件替换内置实现
                spec.plugin = f"{name}(override)"
            self.tools[spec.name] = spec

        for hook_name, hook in (getattr(module, "HOOKS", {}) or {}).items():
            self.hooks.setdefault(hook_name, []).append((name, hook))
        self.loaded.append(name)

    # ---------- 对外 ----------
    def schemas(self) -> list[dict]:
        return [spec.schema() for spec in self.tools.values()]

    def names(self) -> list[str]:
        return list(self.tools)

    def call(self, name: str, args: dict, ctx: ToolContext) -> ToolResult:
        started = time.perf_counter()
        spec = self.tools.get(name)
        if spec is None:
            return ToolResult(
                ok=False,
                error=f"没有名为 {name} 的工具，可用：{', '.join(self.names())}",
            )
        try:
            result = spec.handler(args or {}, ctx)
        except Exception as exc:  # 插件炸了也只影响这一次调用
            result = ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        if not isinstance(result, ToolResult):
            result = ToolResult(ok=bool(result), content=str(result))
        result.elapsed_ms = int((time.perf_counter() - started) * 1000)
        if ctx.trace is not None:
            ctx.trace.tool(name, args or {}, result, result.elapsed_ms)
        return result

    def run_hook(self, hook_name: str, payload: dict) -> dict:
        """钩子可以就地修改 payload；单个钩子异常不影响其他钩子。"""
        for plugin_name, hook in self.hooks.get(hook_name, []):
            try:
                out = hook(payload)
                if isinstance(out, dict):
                    payload = out
            except Exception as exc:
                payload.setdefault("hook_errors", []).append(f"{plugin_name}: {exc}")
        return payload

    def report(self) -> str:
        parts = [f"已加载插件：{', '.join(self.loaded) or '无'}"]
        if self.failed:
            parts.append(
                "加载失败：" + "；".join(f"{k}({v})" for k, v in self.failed.items())
            )
        parts.append(f"工具：{', '.join(self.names()) or '无'}")
        return " | ".join(parts)
