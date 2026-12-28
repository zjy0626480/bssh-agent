"""core.config：配置外部化。

规则（对应 AGENT.md）：
- 代码里不出现绝对路径、不写死参数、不写死密钥；
- 全部参数来自 `.bssh/config.json`，缺省值只作为兜底写在 DEFAULTS 里；
- 密钥只从环境变量 / `.bssh/.env` 读，配置文件里只存变量名。

优先级：环境变量 > .bssh/config.json > DEFAULTS
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

# 项目根目录：core/ 的上一级，不写死具体部署路径
ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR_NAME = ".bssh"
ENV_FILE_NAME = ".env"

DEFAULTS: dict[str, Any] = {
    "llm": {
        "adapter": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "vision_model": "",
        "api_key_env": "DEEPSEEK_API_KEY",
        "temperature": 0.3,
        "max_tokens": 1200,
        "timeout": 60,
        "max_retries": 1,
    },
    "agent": {
        "max_rounds": 6,
        "max_tool_calls": 12,
        "history_chars": 30000,
        "system_prompt": "",
        "answer_style": "concise",
    },
    "budget": {"deadline_s": 150},
    "plugins": {
        "dir": "plugins",
        "enabled": ["time", "web_search", "web_fetch", "multimodal", "memory"],
    },
    "tools": {
        "web_search": {
            "backends": ["bing", "bing-global", "tavily"],
            "limit": 5,
            "timeout": 12,
            "cache_ttl": 300,
        },
        "web_fetch": {"max_chars": 3000, "timeout": 18, "tries": 3},
        "multimodal": {"max_images": 3, "inline": True, "max_bytes": 4000000},
        "memory": {"path": "var/memory.jsonl", "recall": 3},
        "browser": {"engine": "auto", "timeout": 20, "headless": True},
    },
    "paths": {"var": "var", "traces": "var/traces"},
    "bench": {"dataset_id": "", "answer_field": "answer", "max_chars": 1200},
    "preset": "default",
}

# 环境变量 -> 配置键，只映射需要现场覆盖的几项
ENV_OVERRIDES = {
    "DSH_LLM_MODEL": ("llm", "model"),
    "DSH_LLM_BASE_URL": ("llm", "base_url"),
    "DSH_LLM_ADAPTER": ("llm", "adapter"),
    "DSH_SEARCH_BACKENDS": ("tools", "web_search", "backends"),
    "DSH_SEARCH_CACHE_TTL": ("tools", "web_search", "cache_ttl"),
    "DSH_PRESET": ("preset",),
    "DSH_CONFIG": ("__config_path__",),
}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_env_file(path: Path | None = None) -> None:
    """读取 .env（KEY=VALUE），不覆盖已存在的环境变量。"""
    env_path = path or (ROOT / CONFIG_DIR_NAME / ENV_FILE_NAME)
    if not env_path.exists():
        env_path = ROOT / ENV_FILE_NAME
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def config_path(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    from_env = os.environ.get("DSH_CONFIG")
    if from_env:
        return Path(from_env).expanduser()
    return ROOT / CONFIG_DIR_NAME / "config.json"


def load(explicit: str | None = None) -> dict[str, Any]:
    """读配置：DEFAULTS <- config.json <- 环境变量。"""
    load_env_file()
    path = config_path(explicit)
    file_config: dict[str, Any] = {}
    if path.exists():
        try:
            file_config = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"配置文件不是合法 JSON：{path}（{exc}）")

    merged = _deep_merge(DEFAULTS, file_config)

    for env_name, keys in ENV_OVERRIDES.items():
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        if keys[0] == "__config_path__":
            continue
        cursor = merged
        for key in keys[:-1]:
            cursor = cursor.setdefault(key, {})
        value: Any = raw
        if keys[-1] in ("backends",):
            value = [part.strip() for part in raw.split(",") if part.strip()]
        elif keys[-1] in ("limit", "cache_ttl", "max_rounds", "timeout"):
            try:
                value = int(raw)
            except ValueError:
                continue
        cursor[keys[-1]] = value

    merged["_meta"] = {"root": str(ROOT), "config_path": str(path)}
    return merged


def get(config: dict, dotted: str, default: Any = None) -> Any:
    """按 "tools.web_search.limit" 取嵌套配置。"""
    cursor: Any = config
    for part in dotted.split("."):
        if not isinstance(cursor, dict) or part not in cursor:
            return default
        cursor = cursor[part]
    return cursor


def resolve(path_text: str, root: Path | None = None) -> Path:
    """把配置里的相对路径解析成绝对路径（相对项目根）。"""
    candidate = Path(path_text).expanduser()
    if candidate.is_absolute():
        return candidate
    return (root or ROOT) / candidate


def api_key(config: dict) -> str:
    env_name = get(config, "llm.api_key_env", "DEEPSEEK_API_KEY")
    return (os.environ.get(env_name) or "").strip()


def describe(config: dict) -> str:
    """一行摘要，便于启动时打印，确认配置来源。"""
    meta = config.get("_meta", {})
    backends = ",".join(get(config, "tools.web_search.backends", []) or [])
    return (
        f"config={meta.get('config_path')} "
        f"adapter={get(config, 'llm.adapter')} model={get(config, 'llm.model')} "
        f"plugins={len(get(config, 'plugins.enabled', []))} backends={backends}"
    )
