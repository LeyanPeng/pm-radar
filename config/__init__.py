# -*- coding: utf-8 -*-
"""PM Radar 配置包。

对外只暴露 settings() —— 其余模块直接 `from config import sources, lexicon`。
"""
from __future__ import annotations

import json
import os
from functools import lru_cache

CONFIG_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(CONFIG_DIR)
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.json")


def _strip_comments(node):
    """Drop `_`-prefixed documentation keys recursively.

    settings.json keeps inline `_comment` notes for whoever reads the file, but
    callers do things like sum(weights.values()) — a stray string in there is a
    TypeError. Strip at load time so the file stays self-documenting and the
    loaded dict stays purely numeric/structural.
    """
    if isinstance(node, dict):
        return {k: _strip_comments(v) for k, v in node.items() if not k.startswith("_")}
    if isinstance(node, list):
        return [_strip_comments(v) for v in node]
    return node


@lru_cache(maxsize=1)
def settings() -> dict:
    with open(SETTINGS_PATH, encoding="utf-8") as f:
        return _strip_comments(json.load(f))


def reload_settings() -> dict:
    settings.cache_clear()
    return settings()


def update_setting(dotted_key: str, value) -> None:
    """Set one value in settings.json, e.g. update_setting("notion.database_id", "...").

    Reads the RAW file (comments intact), mutates one leaf, writes it back —
    so persisting a setting never strips the `_comment` documentation.
    """
    with open(SETTINGS_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    node = raw
    parts = dotted_key.split(".")
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
        f.write("\n")
    settings.cache_clear()
