# -*- coding: utf-8 -*-
"""Build the Notion payload for pending digests and new favourites.

This script does NOT talk to Notion. It has no network code and no API key,
because the workspace is reached through Claude's Notion connector, not through
a token this repo would have to store. So the division of labour is:

    notion_sync.py   → 读库、拼 payload、写 data/notion_payload.json
    Claude (skill)   → 拿这个文件去调 notion-create-pages，成功后跑
                        --mark-synced 把这批标记掉

两个真实 bug，2026-08-10 修（用户反馈"最近更新的文章都没有导入notion"）：

  ① `--build` 以前默认只建**今天**这一天的 payload。routine 里从来没有一步
     真正调用它 + notion-create-pages（只在 agent/SKILL-claude-code.md 那份
     运维参考文档里写着"该怎么做"，没有被抄进每日 routine 的执行清单），
     于是每天都在悄悄跳过。查库发现 08-08/08-09/08-10 三天、170 篇文章
     从未生成过 payload，`data/notion_payload.json` 停在 08-07。
     现在 `--build` 默认扫全部**未同步**的日期，不只是今天——backlog 补得回来。

  ② `build_favorite_rows` 以前不分新旧，每次都把**全部收藏历史**打包。
     哪天真的接上连接器重新跑，会把所有收藏在 Notion 里重复建一遍页面。
     现在只带新收藏的（不在 `data/notion_synced.json` 记录里的）。

同步状态记在 `data/notion_synced.json`（不进 db.py 的 schema，这个文件自身
就是状态源）：`{"dates": [...], "favorite_ids": [...]}`。`--build` 只读它来
过滤，真正标记同步靠 `--mark-synced`——写的时机是 Claude **确认**
notion-create-pages 调用成功之后，不是 build 完就自动算数（build 失败、
连接器不可用时，数据只是留在磁盘上，跟以前的设计一致，不会丢）。

Run:
    python scripts/notion_sync.py --build              # 打包全部待同步的
    python scripts/notion_sync.py --build --date 2026-08-01   # 强制单天重建
    python scripts/notion_sync.py --mark-synced        # 标记刚 --build 出的那批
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
STATE_PATH = os.path.join(ROOT, "data", "notion_synced.json")

BUCKET_NAME = {"d1": "昨日新增", "d3": "近三日", "d7": "本周",
               "evergreen": "长青"}
TIER_NAME = {1: "1 必读", 2: "2 值得读", 3: "3 可扫读"}


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {"dates": [], "favorite_ids": []}
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("dates", [])
        d.setdefault("favorite_ids", [])
        return d
    except Exception:
        return {"dates": [], "favorite_ids": []}


def _save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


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


def pending_dates(conn, state: dict) -> list[str]:
    """全部有简报、但还没标记同步过的日期，按时间正序（先补旧的）。"""
    synced = set(state["dates"])
    rows = conn.execute("SELECT DISTINCT date FROM digests ORDER BY date")
    return [r[0] for r in rows if r[0] not in synced]


def build_digest_rows(conn, dates: list[str]) -> list[dict]:
    if not dates:
        return []
    q = ",".join("?" * len(dates))
    rows = conn.execute(
        f"""SELECT d.date, d.module, d.tier, d.position, d.headline, d.verdict,
                   d.excerpt, a.title, a.source, a.url_canonical, a.published_at,
                   a.lane, a.weight_lane, a.final_score
              FROM digests d JOIN articles a ON a.id = d.article_id
             WHERE d.date IN ({q})
             ORDER BY d.date, d.module DESC, d.tier, d.position""", dates).fetchall()

    out = []
    for r in rows:
        bucket = render.bucket_of(r["published_at"], r["weight_lane"])
        out.append({
            "标题": r["headline"] or r["title"],
            "日期": r["date"],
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


def build_favorite_rows(conn, exclude_ids: set[int]) -> tuple[list[dict], list[int]]:
    """只带新收藏的（不在 exclude_ids 里的），返回 (rows, article_ids)。

    以前不分新旧、每次全量打包——真跑起来会在 Notion 里把全部收藏历史
    重复建一遍页面。收藏这个动作本身不会"过期"，所以判据很简单：
    这篇文章的 favorite 事件是否已经在上一次成功同步时带过。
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
    fresh = [r for r in rows if r["article_id"] not in exclude_ids]
    return ([{
        "标题": r["headline"] or r["title"],
        "收藏时间": (r["ts"] or "")[:10],
        "信源": r["source"] or "",
        "我的笔记": "",
        "关联简报": r["headline"] or r["title"],
        "原文链接": r["url_canonical"] or "",
    } for r in fresh], [r["article_id"] for r in fresh])


def build(conn, *, dates: list[str] | None = None) -> dict:
    cfg = settings()["notion"]
    state = _load_state()
    target_dates = dates if dates is not None else pending_dates(conn, state)
    fav_rows, fav_ids = build_favorite_rows(conn, set(state["favorite_ids"]))

    missing = [k for k in ("database_id", "favorites_database_id")
               if not cfg.get(k)]
    payload = {
        "generated_at": db.utcnow(),
        "dates": target_dates,
        "digest": {
            "database_id": cfg.get("database_id", ""),
            "data_source_id": cfg.get("data_source_id", ""),
            "url": cfg.get("digest_url", ""),
            "rows": build_digest_rows(conn, target_dates),
        },
        "favorites": {
            "database_id": cfg.get("favorites_database_id", ""),
            "data_source_id": cfg.get("favorites_data_source_id", ""),
            "url": cfg.get("favorites_url", ""),
            "rows": fav_rows,
            "article_ids": fav_ids,
        },
        "missing_config": missing,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def mark_synced() -> int:
    """把上一次 --build 打出来的那批日期/收藏标记成已同步。

    只读 OUT_PATH（刚 build 出来的 payload），不重新查库——避免"标记的"
    和"实际建过页面的"对不上。Claude 的正确用法：build → 用
    notion-create-pages 真的建完页面 → 确认没报错 → 再跑这条。
    build 失败或没跑过就调用这条，就是自己骗自己"已经同步了"，会漏数据，
    所以严格要求 payload 文件必须存在。
    """
    if not os.path.exists(OUT_PATH):
        print(f"找不到 {OUT_PATH}——先跑 --build，成功建完 Notion 页面之后再标记")
        return 1
    with open(OUT_PATH, encoding="utf-8") as f:
        payload = json.load(f)
    state = _load_state()
    new_dates = payload.get("dates") or []
    new_favs = payload.get("favorites", {}).get("article_ids") or []
    state["dates"] = sorted(set(state["dates"]) | set(new_dates))
    state["favorite_ids"] = sorted(set(state["favorite_ids"]) | set(new_favs))
    _save_state(state)
    print(f"已标记同步：简报 {len(new_dates)} 天（{', '.join(new_dates) or '无'}）"
          f" · 收藏 {len(new_favs)} 篇")
    return 0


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

    conn = db.connect()
    db.init(conn)
    state = _load_state()
    pending = pending_dates(conn, state)
    print(f"\n同步状态：已同步 {len(state['dates'])} 天 · 待同步 {len(pending)} 天"
          f"{'（' + '、'.join(pending) + '）' if pending else ''}")
    conn.close()
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — Notion 双库 payload")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--mark-synced", action="store_true")
    ap.add_argument("--date", default="", help="只强制重建这一天（忽略同步状态）")
    a = ap.parse_args()

    if a.mark_synced:
        return mark_synced()
    if a.status or not a.build:
        return status()

    conn = db.connect()
    db.init(conn)
    dates = [a.date] if a.date else None
    p = build(conn, dates=dates)
    n_days = len(p["dates"])
    print(f"待同步 {n_days} 天（{', '.join(p['dates']) or '无'}）"
          f" · 简报 {len(p['digest']['rows'])} 条 · 新收藏 {len(p['favorites']['rows'])} 条"
          f" → {OUT_PATH}")
    if p["missing_config"]:
        print(f"⚠️  settings.json 缺 notion.{'、notion.'.join(p['missing_config'])}")
        conn.close()
        return 1
    if n_days == 0 and not p["favorites"]["rows"]:
        print("没有待同步的内容。")
        conn.close()
        return 0
    print("下一步：Claude 用 notion-create-pages 把 rows 写进对应 data source，"
          "成功后跑 python scripts/notion_sync.py --mark-synced")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
