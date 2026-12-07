"""tests/test_arch.py —— 架构自检（不联网也能跑）。

检查的是老师会看的几条硬指标：
1. core/ 不 import 第三方包，也不 import plugins
2. 代码里没有写死的绝对路径
3. 插件完全由配置加载，工具都能注册上
4. 四个新能力的核心逻辑可用（多模态抽图、记忆读写、协议适配、bench 输出）
5. 对外只有 index 一个出口

用法： python tests/test_arch.py
"""

from __future__ import annotations

import ast
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import index  # noqa: E402
from core import config as cfg  # noqa: E402
from core.registry import Registry  # noqa: E402
from bench.entry import build_payload  # noqa: E402

STDLIB_ALLOWED = {
    "__future__", "ast", "base64", "copy", "dataclasses", "datetime", "importlib",
    "json", "mimetypes", "os", "pathlib", "re", "sys", "time", "typing", "urllib",
    "zoneinfo",
}
THIRD_PARTY = {"requests", "lxml", "playwright", "textual", "rich", "yaml", "PIL"}

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))
    print(f"{'PASS' if condition else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))


def test_core_is_closed() -> None:
    offenders: list[str] = []
    for path in (ROOT / "core").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in THIRD_PARTY or root == "plugins":
                        offenders.append(f"{path.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                root = node.module.split(".")[0]
                if root in THIRD_PARTY or root == "plugins":
                    offenders.append(f"{path.name}: from {node.module}")
    check("core 不引用第三方包 / 插件", not offenders, "; ".join(offenders))


def test_no_hardcoded_paths() -> None:
    bad: list[str] = []
    for path in list((ROOT / "core").rglob("*.py")) + list((ROOT / "plugins").glob("*.py")) + [
        ROOT / "index.py",
        ROOT / "bench" / "entry.py",
    ]:
        text = path.read_text(encoding="utf-8")
        for marker in ("/home/hadoop", "C:\\Users", "/Users/"):
            if marker in text:
                bad.append(f"{path.relative_to(ROOT)} 含 {marker}")
    check("代码里没有写死的绝对路径", not bad, "; ".join(bad))


def test_plugins_load_from_config() -> None:
    config = index.load_config()
    enabled = cfg.get(config, "plugins.enabled", [])
    registry = Registry(config).load_plugins()
    check("配置驱动加载插件", not registry.failed, json.dumps(registry.failed, ensure_ascii=False))
    check("插件数量与配置一致", len(registry.loaded) == len(enabled), f"{len(registry.loaded)}/{len(enabled)}")
    expected = {"get_time", "web_search", "web_fetch", "attach_image", "memory_recall"}
    missing = expected - set(registry.names())
    check("核心工具都已注册", not missing, ",".join(sorted(missing)))


def test_multimodal_extract() -> None:
    text = "看这张图 https://example.com/a.png 和 ![x](https://example.com/b.JPEG?w=1) 说是什么"
    images = index.extract_images(text)
    check("多模态：从题干抽图片链接", len(images) == 2, ",".join(images))
    check("多模态：忽略非图片链接", index.extract_images("https://example.com/page") == [], "")


def test_memory_roundtrip() -> None:
    from plugins import memory

    with tempfile.TemporaryDirectory() as tmp:
        memory.setup({"path": str(Path(tmp) / "m.jsonl"), "recall": 3})
        memory.add("note", query="牛来票房", note="票房数据要看猫眼专业版", verdict="yes")
        hits = memory.recall("牛来票房是多少")
        check("记忆：写入后能召回", any("猫眼" in h for h in hits), str(hits)[:80])
        memory.feedback("牛来票房", "no", "要用累计票房")
        records = memory.load_all()
        check("记忆：反馈落盘", len(records) >= 2, f"{len(records)} 条")


def test_api_adapters() -> None:
    from core import llm as core_llm

    names = core_llm.adapters()
    check("协议适配层：三种格式齐备", {"openai", "anthropic", "topic"} <= set(names), ",".join(names))


def test_bench_payload() -> None:
    fake = {
        "ok": True,
        "answer": {"ok": True, "text": "2024-10-07", "model": "deepseek-chat", "usage": {"prompt_tokens": 10}},
        "search": {"results": [{"title": "t", "url": "u"}]},
        "sources": [{"title": "Python 3.13", "url": "https://python.org"}],
        "images": ["https://x/a.png"],
        "elapsed_ms": 3100,
        "trace": {"trace_id": "t1", "steps": []},
    }
    payload = build_payload("q", fake)
    ok = payload["answer"] == "2024-10-07" and payload["sources"][0]["url"].startswith("https://")
    check("bench：JSON 结构可直接提交", ok and payload["id"] == "t1", json.dumps(payload, ensure_ascii=False)[:120])


def test_index_surface() -> None:
    required = [
        "Agent", "Registry", "Trace", "run_research", "search", "fetch_best",
        "get_time", "build_answer", "extract_images", "load_config", "available",
    ]
    missing = [name for name in required if not hasattr(index, name)]
    check("对外接口只有 index", not missing, ",".join(missing))


def main() -> int:
    print(f"== 架构自检 · {ROOT} ==\n")
    test_core_is_closed()
    test_no_hardcoded_paths()
    test_plugins_load_from_config()
    test_multimodal_extract()
    test_memory_roundtrip()
    test_api_adapters()
    test_bench_payload()
    test_index_surface()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过")
    if failed:
        print("失败项：" + "、".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
