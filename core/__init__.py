"""core：Agent 内核（只依赖标准库，不 import 任何插件或第三方包）。

对外只暴露 index.py 里的 API，其他模块不要直接从这里 import 具体实现。
"""

from . import config, llm, presets
from .agent import Agent, system_prompt
from .pipeline import run_research
from .registry import Registry
from .trace import Trace
from .types import EventBus, ToolContext, ToolResult, ToolSpec

__all__ = [
    "Agent",
    "EventBus",
    "Registry",
    "ToolContext",
    "ToolResult",
    "ToolSpec",
    "Trace",
    "config",
    "llm",
    "presets",
    "run_research",
    "system_prompt",
]
