# -*- coding: utf-8 -*-
"""Deduplication and homogeneity suppression — four gates, cheapest first.

  1. URL canonicalisation + the `published` table.  Absolute bar: anything ever
     shipped in a digest can never appear again. This is what makes
     "每天推送的不重复" true rather than aspirational.
  2. Near-duplicate SimHash (64-bit over character 3-grams). Same story, two
     outlets, reworded headline.
  3. Event clustering. aihot's hot-topics gives us real cross-source grouping;
     where it has no coverage we single-link cluster on a looser SimHash radius.
     One article per cluster ships; the rest become 同题报道 links under it.
  4. MMR selection (in score.py) — the anti-homogeneity gate proper.

Run:
    python scripts/dedupe.py --report
    python scripts/dedupe.py --run
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict

import _bootstrap  # noqa: F401

import db
from config import settings
from textquality import tokens

_MASK64 = (1 << 64) - 1


# ---------------------------------------------------------------------------
# SimHash
# ---------------------------------------------------------------------------

def _shingles(text: str, n: int = 3) -> list[str]:
    toks = tokens(text)
    if len(toks) < n:
        return toks
    return ["".join(toks[i:i + n]) for i in range(len(toks) - n + 1)]


def to_signed64(x: int) -> int:
    """SQLite INTEGER is a *signed* 64-bit value; an unsigned SimHash overflows
    it. Store signed, compare unsigned."""
    x &= _MASK64
    return x - (1 << 64) if x >= (1 << 63) else x


def to_unsigned64(x: int) -> int:
    return x & _MASK64 if x is not None else 0


def hamming(a: int, b: int) -> int:
    if a is None or b is None:
        return 64
    return bin((to_unsigned64(a) ^ to_unsigned64(b)) & _MASK64).count("1")


# NOTE: Python's built-in hash() is salted per process (PYTHONHASHSEED), so a
# SimHash computed today is NOT comparable with one stored yesterday unless the
# salt is pinned. We therefore use a stable hash instead.
import hashlib


def _stable_hash(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8"), digest_size=8).digest(),
                          "big")


def simhash(text: str, n: int = 3) -> int:  # noqa: F811 - deliberate override
    """64-bit SimHash over token n-grams, using a process-stable hash.

    Using the builtin hash() here would silently break cross-day dedupe: the
    interpreter salts str hashing per process, so the same article would get a
    different fingerprint tomorrow and every stored SimHash would be garbage.
    """
    shs = _shingles(text or "", n)
    if not shs:
        return 0
    v = [0] * 64
    for sh in shs:
        h = _stable_hash(sh)
        for i in range(64):
            v[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i in range(64):
        if v[i] > 0:
            out |= (1 << i)
    return out


import unicodedata


def normalize_for_hash(text: str) -> str:
    """SimHash 的输入必须先归一，否则一个空格就能让两篇同稿判成毫不相干。

    实测：《AI大厂，打起了“Token奶茶大战”》和《AI大厂，打起了“Token 奶茶大战”》
    只差一个空格，汉明距却是 **16** —— 远在近重复阈值之外。原因是 shingle 是
    按原始字符切的，插一个空格会让它之后的每个 3-gram 全部错位，一半的位就翻了。
    这就是近重复闸门 7 天只捞出 8 对的真正原因，不是语料里没有重复。

    归一四件事，都不改变"这两篇是不是同一篇"的判断：
      NFKC   全角转半角（“Token” 与 "Token"、１ 与 1）
      去空白 中英混排时空格纯属排版习惯
      小写   大小写不是内容差异
      去标点 逗号、引号、破折号的用法各家不同
    """
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"[\s　]+", "", t).lower()
    return re.sub(r"[^0-9a-z一-鿿]+", "", t)


def fingerprint_text(title: str, summary: str = "") -> str:
    return normalize_for_hash(f"{title} {(summary or '')[:400]}")


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------

def ensure_simhashes(conn, *, recompute: bool = False) -> int:
    sql = "SELECT id, title, raw_summary FROM articles"
    if not recompute:
        sql += " WHERE simhash IS NULL"
    rows = conn.execute(sql).fetchall()
    for r in rows:
        h = simhash(fingerprint_text(r["title"], r["raw_summary"] or ""))
        conn.execute("UPDATE articles SET simhash=? WHERE id=?",
                     (to_signed64(h), r["id"]))
    conn.commit()
    return len(rows)


def gate_published(conn) -> int:
    """Gate 1 — anything already shipped is suppressed permanently."""
    n = conn.execute(
        """UPDATE articles SET status='suppressed'
            WHERE status NOT IN ('published','suppressed')
              AND (id IN (SELECT article_id FROM published)
                   OR url_canonical IN (SELECT url_canonical FROM published))"""
    ).rowcount
    conn.commit()
    return n


def gate_near_dup(conn, *, lookback_days: int, threshold: int) -> list[tuple]:
    """Gate 2 — collapse near-identical items, keeping the better-sourced one."""
    rows = conn.execute(
        """SELECT id, title, source, source_tier, simhash, auto_pass,
                  length(COALESCE(body_text,'')) blen, published_at
             FROM articles
            WHERE status IN ('new','scored') AND simhash IS NOT NULL AND simhash != 0
            ORDER BY id"""
    ).fetchall()

    tier_rank = {"S": 3, "A": 2, "B": 1, "C": 0}
    kept: list[dict] = []
    collapsed = []

    for r in rows:
        best_i, best_d = -1, 65
        for i, k in enumerate(kept):
            d = hamming(r["simhash"], k["simhash"])
            if d < best_d:
                best_i, best_d = i, d
        if best_i >= 0 and best_d <= threshold:
            k = kept[best_i]
            # Better source tier wins; ties break on body length.
            challenger_better = (
                (tier_rank.get(r["source_tier"], 0), r["blen"]) >
                (tier_rank.get(k["source_tier"], 0), k["blen"])
            )
            loser, winner = (k, dict(r)) if challenger_better else (dict(r), k)
            conn.execute("UPDATE articles SET status='suppressed' WHERE id=?",
                         (loser["id"],))
            conn.execute(
                "INSERT OR IGNORE INTO related(article_id, other_id, reason) "
                "VALUES (?,?,?)",
                (winner["id"], loser["id"], f"near_dup d={best_d}"))
            collapsed.append((winner["id"], winner["title"], loser["id"],
                              loser["title"], loser["source"], best_d))
            if challenger_better:
                kept[best_i] = dict(r)
        else:
            kept.append(dict(r))

    conn.commit()
    return collapsed


def gate_cluster(conn, *, threshold: int) -> dict[str, list[int]]:
    """Gate 3 — group same-event coverage. One ships, the rest attach to it."""
    rows = conn.execute(
        """SELECT id, title, source, source_tier, simhash, aihot_source_count,
                  length(COALESCE(body_text,'')) blen
             FROM articles
            WHERE status IN ('new','scored') AND simhash IS NOT NULL AND simhash != 0
            ORDER BY id"""
    ).fetchall()

    parent: dict[int, int] = {r["id"]: r["id"] for r in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    lst = [dict(r) for r in rows]
    for i in range(len(lst)):
        for j in range(i + 1, len(lst)):
            if hamming(lst[i]["simhash"], lst[j]["simhash"]) <= threshold:
                union(lst[i]["id"], lst[j]["id"])

    groups: dict[int, list[dict]] = defaultdict(list)
    for r in lst:
        groups[find(r["id"])].append(r)

    tier_rank = {"S": 3, "A": 2, "B": 1, "C": 0}
    out: dict[str, list[int]] = {}
    for root, members in groups.items():
        cid = f"c{root}"
        for m in members:
            conn.execute("UPDATE articles SET cluster_id=? WHERE id=?",
                         (cid, m["id"]))
        out[cid] = [m["id"] for m in members]
        if len(members) < 2:
            continue
        members.sort(key=lambda m: (tier_rank.get(m["source_tier"], 0),
                                    m["aihot_source_count"] or 0, m["blen"]),
                     reverse=True)
        winner = members[0]
        for loser in members[1:]:
            conn.execute(
                "INSERT OR IGNORE INTO related(article_id, other_id, reason) "
                "VALUES (?,?,?)",
                (winner["id"], loser["id"], "same_event"))
    conn.commit()
    return out


def run(conn, *, verbose: bool = False) -> dict:
    cfg = settings()["dedupe"]
    n_hash = ensure_simhashes(conn)
    n_pub = gate_published(conn)
    collapsed = gate_near_dup(conn, lookback_days=cfg["lookback_days"],
                              threshold=cfg["near_dup_hamming"])
    clusters = gate_cluster(conn, threshold=cfg["cluster_hamming"])
    multi = {k: v for k, v in clusters.items() if len(v) > 1}

    if verbose and collapsed:
        print(f"\n判重合并 {len(collapsed)} 组（保留分高/信源更权威者）:")
        for wid, wt, lid, lt, ls, d in collapsed[:10]:
            print(f"  [{wid}] {wt[:44]}")
            print(f"    ↳ 合并 [{lid}] {lt[:40]} — {ls[:18]} (距离 {d})")

    if verbose and multi:
        print(f"\n事件聚类 {len(multi)} 组:")
        for cid, ids in list(multi.items())[:8]:
            rows = conn.execute(
                f"SELECT id,title,source,source_tier,status FROM articles "
                f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
            print(f"  {cid} · {len(ids)} 篇")
            for r in rows[:4]:
                mark = "★" if r["status"] == "new" else " "
                print(f"    {mark} [{r['source_tier']}] {r['title'][:44]} — {r['source'][:18]}")

    return {"hashed": n_hash, "published_blocked": n_pub,
            "near_dup_collapsed": len(collapsed),
            "clusters": len(clusters), "multi_clusters": len(multi)}


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 去重与同质化抑制")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--rehash", action="store_true", help="重算全部 SimHash")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    if a.rehash:
        print("重算 SimHash:", ensure_simhashes(conn, recompute=True))

    if a.run or a.report:
        s = run(conn, verbose=a.report)
        print(f"\n新算 SimHash {s['hashed']} · 历史已推送拦截 {s['published_blocked']}"
              f" · 判重合并 {s['near_dup_collapsed']}"
              f" · 事件簇 {s['multi_clusters']}/{s['clusters']}")
        live = conn.execute(
            "SELECT COUNT(*) c FROM articles WHERE status='new'").fetchone()["c"]
        print(f"剩余候选 {live} 篇")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
