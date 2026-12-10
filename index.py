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

import re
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
    "run_agent",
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


def _degenerate(answer: str) -> bool:
    """搜索结果服务偶尔会输出 "listing listing listing" 这类退化文本。"""
    words = (answer or "").split()
    run = best = 1
    for position in range(1, len(words)):
        run = run + 1 if words[position] == words[position - 1] else 1
        best = max(best, run)
    return best >= 3


def _weak(answer: str) -> bool:
    """明确表示"材料里没有"的答案，值得换一组关键词再问一次。"""
    lowered = (answer or "").lower()
    markers = (
        "not provided",
        "not mention",
        "do not provide",
        "does not provide",
        "cannot determine",
        "未提及",
        "未提供",
    )
    return any(marker in lowered for marker in markers)


def _rewrite_query(config: dict, question: str) -> str:
    """让模型把中文问句压成一条检索关键词（专有名词保留，字段译成英文）。"""
    from core import llm

    reply = llm.chat(
        config,
        [
            {
                "role": "system",
                "content": "把用户的问题改写成一条检索关键词串：保留人名/机构/产品/数字，"
                "把关键字段翻译成英文用词，不超过 20 个词，只输出关键词，不要问句、不要解释。",
            },
            {"role": "user", "content": question[:400]},
        ],
        temperature=0.0,
        max_tokens=60,
        timeout=25.0,
    )
    return (reply.text or "").strip().strip('"').replace("\n", " ")[:120] if reply.ok else ""


def _seed_answer(config: dict, question: str) -> str:
    """预检索：直接向搜索服务要一个带引用的初步答案。

    中文问句常把服务问出退化文本，所以答案不可用时改写关键词再问一次；
    两轮都拿不到就返回空串，让 agent 正常检索。
    """
    from plugins import search_impl

    first = search_impl.quick_answer(question)
    answer = (first.get("answer") or "").strip()
    if answer and not _degenerate(answer) and not _weak(answer):
        return answer[:1200]

    rewritten = _rewrite_query(config, question)
    if rewritten:
        second = search_impl.quick_answer(rewritten)
        better = (second.get("answer") or "").strip()
        if better and not _degenerate(better):
            return better[:1200]
    return answer[:1200] if answer and not _degenerate(answer) else ""


def run_agent(
    query: str,
    config: dict | None = None,
    deadline_s: float | None = None,
    system_prompt: str | None = None,
    on_event=None,
) -> dict:
    """模型自主多轮检索（agent loop），返回结构与 run_research 对齐。

    与 run_research 的区别：不预设链路，由模型决定调几次 web_search / web_fetch，
    适合"先看图定位目标 → 再打开权威页面核对字段"这类多跳题。
    """
    config = config or load_config()
    if system_prompt:
        config.setdefault("agent", {})["system_prompt"] = system_prompt
    registry = Registry(config).load_plugins()
    images = extract_images(query)
    seed = ""
    if config.get("agent", {}).get("use_quick_answer", True):
        # 预检索：去掉题干里的图片标记，只留文字问句
        text_query = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", query)
        text_query = re.sub(r"https?://\S+", " ", text_query).strip()
        seed = _seed_answer(config, text_query)
    raw = Agent(config, registry).ask(
        query, images=images, on_event=on_event, deadline_s=deadline_s, seed=seed
    )
    text = (raw.get("answer") or "").strip()
    trace = raw.get("trace") or {}
    return {
        "ok": bool(raw.get("ok")),
        "query": query,
        "answer": {
            "ok": bool(raw.get("ok")),
            "text": text,
            "model": raw.get("model", ""),
            "usage": raw.get("usage") or {},
            "elapsed_ms": trace.get("elapsed_ms", 0),
            "error": raw.get("error", ""),
        },
        "short_answer": extract_short_answer(text),
        "sources": raw.get("sources") or [],
        "images": images,
        "rounds": raw.get("rounds", 0),
        "events": raw.get("events") or [],
        "trace": trace,
        "elapsed_ms": trace.get("elapsed_ms", 0),
    }


def feedback(query: str, verdict: str, note: str = "") -> dict:
    """记录 Yes/No 反馈（TUI、CLI 共用一条写入口）。"""
    from plugins import memory

    return memory.feedback(query, verdict, note)


def recall(query: str, k: int | None = None) -> list[str]:
    from plugins import memory

    return memory.recall(query, k)
