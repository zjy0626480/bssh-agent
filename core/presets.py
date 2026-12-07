"""core.presets：配置化 preset（替换原来写在 ~/.lab4 下的硬编码版本）。

preset 是一个 JSON：{"name": "default", "tool_module": "web_search", "config": {...}}
存放位置由配置 paths 决定，默认 `.bssh/presets/`，不再写到用户家目录的绝对路径。
"""

from __future__ import annotations

import json
from pathlib import Path

from . import config as cfg


class Preset:
    def __init__(self, name: str, tool_module: str = "web_search", data: dict | None = None) -> None:
        self.name = name
        self.tool_module = tool_module
        self.config = data or {}


class PresetManager:
    def __init__(self, directory: str | Path | None = None) -> None:
        self.directory = Path(directory) if directory else (cfg.ROOT / cfg.CONFIG_DIR_NAME / "presets")
        self.directory.mkdir(parents=True, exist_ok=True)
        self._registry: dict[str, Preset] = {}

    def path_for(self, name: str) -> Path:
        return self.directory / f"{name}.json"

    def save_preset(self, preset: Preset) -> Path:
        path = self.path_for(preset.name)
        path.write_text(
            json.dumps(
                {"name": preset.name, "tool_module": preset.tool_module, "config": preset.config},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return path

    def load_and_register(self, name: str) -> Preset:
        path = self.path_for(name)
        if not path.exists():
            raise FileNotFoundError(f"preset {name} 不存在：{path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        preset = Preset(data.get("name", name), data.get("tool_module", "web_search"), data.get("config") or {})
        self._registry[name] = preset
        (self.directory.parent / "active_preset.json").write_text(
            json.dumps({"active": name}, ensure_ascii=False), encoding="utf-8"
        )
        return preset

    def get_active(self) -> Preset | None:
        marker = self.directory.parent / "active_preset.json"
        if not marker.exists():
            return None
        try:
            name = json.loads(marker.read_text(encoding="utf-8")).get("active", "")
        except json.JSONDecodeError:
            return None
        return self._registry.get(name)

    def list_registered(self) -> list[str]:
        return sorted(self._registry)


def from_config(config: dict) -> Preset:
    """没有 preset 文件时，用主配置生成一个默认 preset。"""
    search = cfg.get(config, "tools.web_search", {}) or {}
    fetch = cfg.get(config, "tools.web_fetch", {}) or {}
    return Preset(
        name=config.get("preset") or "default",
        tool_module="web_search",
        data={
            "backends": list(search.get("backends") or []),
            "limit": int(search.get("limit", 5)),
            "max_chars": int(fetch.get("max_chars", 3000)),
        },
    )
