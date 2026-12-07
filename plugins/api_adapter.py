"""api_adapter 插件：模型协议适配层。

对应老师要求的三种格式：
  openai      OpenAI 兼容 /chat/completions（DeepSeek、vLLM、多数中转站）
  topic       Topic 格式：只发 {question}、回 {answer} 的自建网关
  anthropic   Claude Messages API

还能在配置里声明任意"别名厂商"，例如换一家 OpenAI 兼容的服务：
    "tools": {"api_adapter": {"custom": [
        {"name": "moonshot", "type": "openai",
         "base_url": "https://api.moonshot.cn/v1", "model": "moonshot-v1-8k"}
    ]}}

插件只往 core.llm 注册适配器，不改 core.agent。
"""

from __future__ import annotations

import copy

from core import config as cfg
from core import llm as core_llm
from core.types import ToolResult, ToolSpec

NAME = "api_adapter"
_SETTINGS: dict = {}


def _make_custom(entry: dict):
    """把一条别名配置包装成一个适配器工厂。"""
    base_type = (entry.get("type") or "openai").lower()

    def factory(config: dict):
        merged = copy.deepcopy(config)
        merged.setdefault("llm", {})
        for key, value in entry.items():
            if key == "name":
                continue
            merged["llm"][key] = value
        merged["llm"]["adapter"] = base_type
        if base_type == "openai":
            return core_llm.OpenAIAdapter(merged)
        if base_type == "anthropic":
            return core_llm.AnthropicAdapter(merged)
        if base_type == "topic":
            return core_llm.TopicAdapter(merged)
        raise ValueError(f"不支持的协议类型：{base_type}")

    return factory


def setup(settings: dict) -> None:
    if settings:
        _SETTINGS.update(settings)
    for entry in _SETTINGS.get("custom") or []:
        name = (entry.get("name") or "").strip().lower()
        if not name:
            continue
        core_llm.register_adapter(name, _make_custom(entry))


def _handle(args: dict, ctx) -> ToolResult:
    config = ctx.settings if isinstance(ctx.settings, dict) and "llm" in ctx.settings else None
    current = core_llm.adapter_name(config) if config else core_llm.adapter_name(cfg.load())
    lines = [f"当前适配器：{current}", "可用协议："]
    for name in core_llm.adapters():
        lines.append(f"- {name}")
    custom = [entry.get("name") for entry in (_SETTINGS.get("custom") or []) if entry.get("name")]
    if custom:
        lines.append("自定义厂商：" + "、".join(custom))
    return ToolResult(ok=True, content="\n".join(lines), data={"adapters": core_llm.adapters(), "current": current})


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="llm_adapters",
            description="列出当前可用的模型协议适配器及其配置状态。",
            parameters={"type": "object", "properties": {}, "required": []},
            handler=_handle,
        )
    ]
