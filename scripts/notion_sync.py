# -*- coding: utf-8 -*-
"""Build the Notion payload for a day's digest and for the favourites library.

This script does NOT talk to Notion. It has no network code and no API key,
because the workspace is reached through Claude's Notion connector, not through
a token this repo would have to store. So the division of labour is:

    notion_sync.py   → 读库、拼 payload、写 data/notion_payload.json
    Claude (skill)   → 拿这个文件去调 notion-create-pages

Keeping it this way means the payload is inspectable and diffable before
anything lands in the user's workspace, and a failed sync never loses data —
the JSON is still on disk.

两个库（id 在 config/settings.json 的 notion.* 下）：
    PM Radar 每日简报  标题/日期/时间桶/模块/档位/领域/信源/概括/摘抄/原文链接/评分
    PM Radar 收藏库    标题/收藏时间/信源/我的笔记/关联简报(relation)/原文链接

Run:
    python scripts/notion_sync.py --build                # 今天
    python scripts/notion_sync.py --build --date 2026-08-01
    python scripts/notion_sync.py --status
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
import render
from config import settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_PATH = os.path.join(ROOT, "data", "notion_payload.json")

BUCKET_NAME = {"d1": "昨日新增", "d3": "近三日", "d7": "本周",
               "evergreen": "长青"}
TIER_NAME = {1: "1 必读", 2: "2 值得读", 3: "3 可扫读"}


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _excerpt_text(raw) -> str:
    if not raw:
        return ""
    try:
        quotes = json.loads(raw)
    except Exception:
        return str(raw)
    if not isinstance(quotes, list):
        quotes = [quotes]
    return "\n".join(f"· {q}" for q in quotes)


def build_digest_rows(conn, date: str) -> list[dict]:
    rows = conn.execute(
        """SELECT d.module, d.tier, d.position, d.headline, d.verdict, d.excerpt,
                  a.title, a.source, a.url_canonical, a.published_at, a.lane,
                  a.weight_lane, a.final_score
             FROM digests d JOIN articles a ON a.id = d.article_id
            WHERE d.date = ?
            ORDER BY d.module DESC, d.tier, d.position""", (date,)).fetchall()

    out = []
    for r in rows:
        bucket = render.bucket_of(r["published_at"], r["weight_lane"])
        out.append({
            "标题": r["headline"] or r["title"],
            "日期": date,
            "时间桶": BUCKET_NAME.get(bucket or "", ""),
            "模块": "洞见" if r["module"] == "insight" else "新闻",
            "档位": TIER_NAME.get(r["tier"] or 0, ""),
            "领域": "AI" if r["lane"] == "ai" else "商业",
            "信源": r["source"] or "",
            "概括": r["verdict"] or "",
            "摘抄": _excerpt_text(r["excerpt"]),
            "原文链接": r["url_canonical"] or "",
            "评分": round(r["final_score"] or 0.0, 4),
        })
    return out


def build_favorite_rows(conn) -> list[dict]:
    """Every article the user has ever starred, newest first.

    关联简报 is left as the article's headline: the connector resolves a
    relation by page title, and the digest row for the same article carries
    that exact title.
    """
    rows = conn.execute(
        """SELECT e.article_id, MAX(e.ts) ts, a.title, a.source, a.url_canonical,
                  (SELECT g.headline FROM digests g
                    WHERE g.article_id = e.article_id AND g.headline IS NOT NULL
                    ORDER BY g.date DESC LIMIT 1) headline
             FROM events e JOIN articles a ON a.id = e.article_id
            WHERE e.type = 'favorite'
            GROUP BY e.article_id
            ORDER BY ts DESC""").fetchall()
    return [{
        "标题": r["headline"] or r["title"],
        "收藏时间": (r["ts"] or "")[:10],
        "信源": r["source"] or "",
        "我的笔记": "",
        "关联简报": r["headline"] or r["title"],
        "原文链接": r["url_canonical"] or "",
    } for r in rows]


def build(conn, date: str) -> dict:
    cfg = settings()["notion"]
    missing = [k for k in ("database_id", "favorites_database_id")
               if not cfg.get(k)]
    payload = {
        "generated_at": db.utcnow(),
        "date": date,
        "digest": {
            "database_id": cfg.get("database_id", ""),
            "data_source_id": cfg.get("data_source_id", ""),
            "url": cfg.get("digest_url", ""),
            "rows": build_digest_rows(conn, date),
        },
        "favorites": {
            "database_id": cfg.get("favorites_database_id", ""),
            "data_source_id": cfg.get("favorites_data_source_id", ""),
            "url": cfg.get("favorites_url", ""),
            "rows": build_favorite_rows(conn),
        },
        "missing_config": missing,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def status() -> int:
    cfg = settings()["notion"]
    keys = [("database_id", "每日简报库"), ("data_source_id", "每日简报 data source"),
            ("favorites_database_id", "收藏库"),
            ("favorites_data_source_id", "收藏库 data source")]
    bad = 0
    print("Notion 配置：")
    for k, label in keys:
        v = cfg.get(k, "")
        print(f"  {'✅' if v else '❌'} {label:<22} {v or '（未配置）'}")
        bad += 0 if v else 1
    if cfg.get("digest_url"):
        print(f"\n  简报库  {cfg['digest_url']}")
    if cfg.get("favorites_url"):
        print(f"  收藏库  {cfg['favorites_url']}")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — Notion 双库 payload")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--date", default="")
    a = ap.parse_args()

    if a.status or not a.build:
        return status()

    conn = db.connect()
    date = a.date or today_bj()
    p = build(conn, date)
    print(f"简报 {len(p['digest']['rows'])} 条 · 收藏 {len(p['favorites']['rows'])} 条"
          f" → {OUT_PATH}")
    if p["missing_config"]:
        print(f"⚠️  settings.json 缺 notion.{'、notion.'.join(p['missing_config'])}")
        conn.close()
        return 1
    print("下一步：Claude 用 notion-create-pages 把 rows 写进对应 data source")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
