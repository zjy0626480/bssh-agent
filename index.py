"""index：Agent 的唯一对外接口。

上层（TUI / CLI / bench / 老师写的评测包装）只允许 import 这里，
不直接碰 core.* 或 plugins.*，这样内部怎么重构都不影响外部调用。

常用：
    import index
    report = index.run_research("Python 3.13 是什么时候发布的？")
    print(report["answer"]["text"])

    agent = index.Agent(index.load_config())
    print(agent.ask("今天 AI 有什么新闻")["answer"])
"""

from __future__ import annotations

from typing import Any

from core import config as _config
from core.agent import Agent
from core.pipeline import build_answer, build_digest, collect_sources, extract_short_answer, run_research
from core.registry import Registry
from core.trace import Trace

__all__ = [
    "Agent",
    "Registry",
    "Trace",
    "available",
    "build_answer",
    "build_digest",
    "build_registry",
    "collect_sources",
    "describe_backends",
    "describe_config",
    "extract_images",
    "extract_short_answer",
    "feedback",
    "fetch_best",
    "get_time",
    "load_config",
    "model_name",
    "recall",
    "run_research",
    "search",
    "version",
]

version = "2.0.0"


def load_config(path: str | None = None) -> dict:
    """读取 .bssh/config.json（环境变量优先）。"""
    return _config.load(path)


def describe_config(config: dict | None = None) -> str:
    return _config.describe(config or load_config())


def model_name(config: dict | None = None) -> str:
    return str(_config.get(config or load_config(), "llm.model", ""))


def available(config: dict | None = None) -> bool:
    """是否配置了模型 Key；没配也能跑，只是退回本地摘要。"""
    return bool(_config.api_key(config or load_config()))


def build_registry(config: dict | None = None) -> Registry:
    """按配置动态加载插件；UI 和 bench 都从这里拿注册表。"""
    return Registry(config or load_config()).load_plugins()


# ---------- 工具级 API（保持与旧版签名兼容） ----------
# 插件在这里才 import：index 本身只依赖 core，缺第三方包时仍能加载配置/看架构。

def get_time(timezone_name: str = "Asia/Shanghai", fmt: str | None = None) -> dict:
    from plugins.time_tool import get_time as impl

    return impl(timezone_name, fmt)


def extract_images(text: str, limit: int | None = None) -> list[str]:
    from plugins import multimodal

    return multimodal.extract_images(text, limit)


def search(
    query: str,
    limit: int = 5,
    backends: Any = None,
    timeout: float = 12.0,
    config: dict | None = None,
) -> dict:
    from plugins import search_impl

    if backends is None:
        backends = _config.get(config or load_config(), "tools.web_search.backends")
    return search_impl.search(query, limit=limit, backends=backends, timeout=timeout)


def describe_backends(report: dict) -> str:
    from plugins import search_impl

    return search_impl.describe_backends(report)


def fetch_best(
    urls: list[str],
    max_chars: int = 3000,
    timeout: float = 18.0,
    tries: int = 3,
) -> dict:
    from plugins import fetch_impl

    return fetch_impl.fetch_best(urls, max_chars=max_chars, timeout=timeout, tries=tries)


def feedback(query: str, verdict: str, note: str = "") -> dict:
    """记录 Yes/No 反馈（TUI、CLI 共用一条写入口）。"""
    from plugins import memory

    return memory.feedback(query, verdict, note)


def recall(query: str, k: int | None = None) -> list[str]:
    from plugins import memory

    return memory.recall(query, k)
