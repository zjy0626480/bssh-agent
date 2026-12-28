"""core.llm：模型客户端（只用标准库 urllib，core 不依赖第三方包）。

三种适配器，由配置 llm.adapter 选择：
  openai     OpenAI 兼容 /chat/completions（DeepSeek、vLLM、one-api 等）
  anthropic  Claude Messages API
  topic      "Topic 格式"：把问题 POST 到自建网关，按 json_field 取答案

新增厂商只要写一个适配器并 register_adapter()，不用改 core.agent。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from . import config as cfg


@dataclass
class Reply:
    ok: bool
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    model: str = ""
    usage: dict = field(default_factory=dict)
    error: str = ""
    elapsed_ms: int = 0
    # 网关给的结束原因（"stop" / "length" / "tool_calls" …）：长表格被 max_tokens
    # 截断时只有这里能看出来，调用方据此决定是否续写。
    finish_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "tool_calls": self.tool_calls,
            "model": self.model,
            "usage": self.usage,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
            "finish_reason": self.finish_reason,
        }


# 可重试的瞬时错误：限流、网关/服务端 5xx、网络超时/连接异常
_TRANSIENT_ERROR_RE = re.compile(
    r"HTTP (?:429|5\d\d)\b|网络错误|timed out|超时|Connection|reset", re.I
)


def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> tuple[dict, int]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        request.add_header(key, value)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "ignore")
            elapsed = int((time.perf_counter() - started) * 1000)
            return json.loads(raw), elapsed
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"网络错误: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"响应不是 JSON: {exc}") from exc


class BaseAdapter:
    name = "base"

    def __init__(self, config: dict) -> None:
        self.config = config

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> Reply:
        raise NotImplementedError


class OpenAIAdapter(BaseAdapter):
    name = "openai"

    def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, timeout=None) -> Reply:
        conf = self.config.get("llm", {})
        key = cfg.api_key(self.config)
        if not key:
            return Reply(ok=False, error=f"缺少环境变量 {conf.get('api_key_env')}", model=model or conf.get("model", ""))

        payload: dict[str, Any] = {
            "model": model or conf.get("model"),
            "messages": messages,
            "temperature": conf.get("temperature", 0.3) if temperature is None else temperature,
            "max_tokens": conf.get("max_tokens", 1200) if max_tokens is None else max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = conf.get("base_url", "").rstrip("/") + "/chat/completions"
        # 限流 / 网关 5xx / 网络抖动是瞬时故障，重试一次通常就恢复；
        # 鉴权失败、参数错误重试也没用，直接返回，不浪费单题时间预算。
        try:
            max_retries = max(0, min(int(conf.get("max_retries", 1) or 0), 2))
        except (TypeError, ValueError):
            max_retries = 1
        attempt = 0
        while True:
            try:
                data, elapsed = _post_json(
                    url,
                    payload,
                    {"Authorization": f"Bearer {key}"},
                    float(timeout or conf.get("timeout", 60)),
                )
                break
            except RuntimeError as exc:
                if attempt >= max_retries or not _TRANSIENT_ERROR_RE.search(str(exc)):
                    return Reply(ok=False, error=str(exc), model=payload["model"])
                attempt += 1
                time.sleep(0.6 * attempt)

        try:
            raw_choice = data["choices"][0]
            choice = raw_choice["message"]
        except (KeyError, IndexError, TypeError):
            return Reply(ok=False, error=f"响应结构异常: {str(data)[:200]}", model=payload["model"])

        text = (choice.get("content") or "").strip()
        calls = choice.get("tool_calls") or []
        return Reply(
            ok=bool(text or calls),
            text=text,
            tool_calls=calls,
            model=data.get("model") or payload["model"],
            usage=data.get("usage") or {},
            error="" if (text or calls) else "模型返回空内容",
            elapsed_ms=elapsed,
            finish_reason=str(raw_choice.get("finish_reason") or ""),
        )


class AnthropicAdapter(BaseAdapter):
    name = "anthropic"

    def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, timeout=None) -> Reply:
        conf = self.config.get("llm", {})
        key = cfg.api_key(self.config)
        if not key:
            return Reply(ok=False, error="缺少 API Key")

        system = "\n".join(m["content"] for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str))
        chat_messages = [m for m in messages if m.get("role") != "system"]
        payload = {
            "model": model or conf.get("model"),
            "max_tokens": conf.get("max_tokens", 1200) if max_tokens is None else max_tokens,
            "temperature": conf.get("temperature", 0.3) if temperature is None else temperature,
            "messages": chat_messages,
        }
        if system:
            payload["system"] = system
        if tools:
            # 工具调用协议与 OpenAI 不同，这里只做显式提示，避免静默降级
            return Reply(ok=False, error="anthropic 适配器暂不支持工具调用，请用 openai 适配器")

        url = conf.get("base_url", "https://api.anthropic.com/v1").rstrip("/") + "/messages"
        try:
            data, elapsed = _post_json(
                url,
                payload,
                {"x-api-key": key, "anthropic-version": "2023-06-01"},
                float(timeout or conf.get("timeout", 60)),
            )
        except RuntimeError as exc:
            return Reply(ok=False, error=str(exc))

        blocks = data.get("content") or []
        text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
        stop_reason = str(data.get("stop_reason") or "")
        return Reply(
            ok=bool(text.strip()),
            text=text.strip(),
            model=data.get("model") or payload["model"],
            usage=data.get("usage") or {},
            elapsed_ms=elapsed,
            finish_reason="length" if stop_reason == "max_tokens" else stop_reason,
        )


class TopicAdapter(BaseAdapter):
    """Topic 格式：自建网关只收 {question}、回 {"answer": "..."}。

    请求/响应字段名由配置 llm.topic_request_field / llm.topic_response_field 指定。
    """

    name = "topic"

    def chat(self, messages, tools=None, model=None, temperature=None, max_tokens=None, timeout=None) -> Reply:
        conf = self.config.get("llm", {})
        url = conf.get("base_url", "").rstrip("/")
        if not url:
            return Reply(ok=False, error="topic 适配器需要配置 llm.base_url")

        question = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                question = message.get("content") if isinstance(message.get("content"), str) else json.dumps(message.get("content"), ensure_ascii=False)
                break

        payload = {
            conf.get("topic_request_field", "question"): question,
            "model": model or conf.get("model", ""),
        }
        headers = {}
        key = cfg.api_key(self.config)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            data, elapsed = _post_json(url, payload, headers, float(timeout or conf.get("timeout", 60)))
        except RuntimeError as exc:
            return Reply(ok=False, error=str(exc))

        field = conf.get("topic_response_field", "answer")
        text = data.get(field) if isinstance(data, dict) else ""
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        return Reply(ok=bool(text), text=text, model=payload.get("model", ""), elapsed_ms=elapsed)


_ADAPTERS: dict[str, Callable[[dict], BaseAdapter]] = {
    "openai": OpenAIAdapter,
    "anthropic": AnthropicAdapter,
    "topic": TopicAdapter,
}


def register_adapter(name: str, factory: Callable[[dict], BaseAdapter]) -> None:
    """插件可在这里注册新厂商协议。"""
    _ADAPTERS[name.lower()] = factory


def adapters() -> list[str]:
    return sorted(_ADAPTERS)


def adapter_name(config: dict) -> str:
    return (config.get("llm", {}).get("adapter") or "openai").lower()


def available(config: dict) -> bool:
    return bool(cfg.api_key(config))


def chat(
    config: dict,
    messages: list[dict],
    tools: list[dict] | None = None,
    model: str | None = None,
    **kwargs: Any,
) -> Reply:
    name = adapter_name(config)
    factory = _ADAPTERS.get(name)
    if factory is None:
        return Reply(ok=False, error=f"未知适配器 {name}，可用：{', '.join(adapters())}")
    try:
        adapter = factory(config)
        return adapter.chat(messages, tools=tools, model=model, **kwargs)
    except Exception as exc:  # 适配器内部异常也不能让 Agent 崩
        return Reply(ok=False, error=f"{type(exc).__name__}: {exc}")
