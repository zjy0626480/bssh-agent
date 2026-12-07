"""core.types：全项目共用的数据结构。

只依赖标准库。所有插件、编排、UI 都通过这里的类型对话，
避免各模块之间互相 import 具体实现。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class ToolResult:
    """工具统一返回值。失败也返回对象，不抛异常，避免打断整条链。"""

    ok: bool
    content: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "content": self.content,
            "data": self.data,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass
class ToolSpec:
    """一个可被模型调用的工具：名字 + 描述 + JSON Schema + 处理函数。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], "ToolContext"], ToolResult]
    plugin: str = ""

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
                or {"type": "object", "properties": {}, "required": []},
            },
        }


@dataclass
class ToolContext:
    """一次调用里所有工具共享的上下文（问题、配置、trace、图片、记忆）。"""

    query: str = ""
    settings: dict[str, Any] = field(default_factory=dict)
    trace: Any = None
    memory: Any = None
    images: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Event:
    """给 UI 用的进度事件，字段与旧版 tui_app 保持兼容。"""

    stage: str
    status: str
    message: str
    elapsed_ms: int = 0
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "elapsed_ms": self.elapsed_ms,
            **self.data,
        }


class EventBus:
    """把事件同时分发给 UI 回调和内存列表（bench/trace 要留档）。"""

    def __init__(self, on_event: Callable[[dict], None] | None = None) -> None:
        self.on_event = on_event
        self.events: list[dict] = []
        self.started = time.perf_counter()

    def emit(self, stage: str, status: str, message: str, **data: Any) -> dict:
        event = Event(
            stage=stage,
            status=status,
            message=message,
            elapsed_ms=int((time.perf_counter() - self.started) * 1000),
            data=data,
        ).to_dict()
        self.events.append(event)
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:
                # UI 回调出错不能影响主流程
                pass
        return event
