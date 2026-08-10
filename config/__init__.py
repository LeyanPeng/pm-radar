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
# 本机专属的覆盖值——从不进 git（见 .gitignore）。settings.json 是发布用的
# 模板（配额、词表、算法参数……可以公开），notion.* 这类指向"我本人"工作区
# 的真实 id 不属于模板，写在这里。2026-08-10 上传 GitHub 前把它们从
# settings.json 挪出来正是为了这个：新克隆这个仓库的人，settings.json 里
# notion.* 应该是空的，而不是我的真实数据库 id。
LOCAL_SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.local.json")


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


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
        merged = _strip_comments(json.load(f))
    if os.path.exists(LOCAL_SETTINGS_PATH):
        with open(LOCAL_SETTINGS_PATH, encoding="utf-8") as f:
            merged = _deep_merge(merged, _strip_comments(json.load(f)))
    return merged


def reload_settings() -> dict:
    settings.cache_clear()
    return settings()


def update_setting(dotted_key: str, value) -> None:
    """Set one value, e.g. update_setting("notion.database_id", "...").

    Writes into settings.local.json, never into the tracked settings.json.
    Runtime updates are by definition this-machine facts (a rebuilt Notion
    database's id, a flag flipped by permissions.py) — they don't belong in
    the published template, and writing them there would slowly turn the
    public file back into a copy of one person's private config.
    """
    raw = {}
    if os.path.exists(LOCAL_SETTINGS_PATH):
        with open(LOCAL_SETTINGS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    node = raw
    parts = dotted_key.split(".")
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value
    with open(LOCAL_SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
        f.write("\n")
    settings.cache_clear()
