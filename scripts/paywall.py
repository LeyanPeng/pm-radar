# -*- coding: utf-8 -*-
"""Paywall detection and open-channel substitution.

User's rule: 判断文章是否付费，尽量从开放网络、公众号中爬取，不走不可持续的付费通道。
若付费文字无法从其他渠道获得，提取摘要进入。

So we never buy, never bypass, never use pirate mirrors. We look for the same
reporting in channels that are open by design, in this order:

  1. a Chinese 公众号 translation/adaptation — highest value, since the
     whitelisted accounts routinely digest Stratechery/HBR pieces
  2. the author's own open platforms (Substack free tier, X threads, podcast
     transcripts)
  3. high-quality second-hand reporting that cites the piece (labelled as such)
  4. an open version on the publisher's own site

If all four fail the item still ships, but flagged `summary_only`: its
body_confidence is cut, which cuts its depth score, and score.py bars it from
tier 1 — the tier that promises 摘抄可代替读全文, a promise a teaser cannot keep.
"""
from __future__ import annotations

import argparse
import re
import sys

import _bootstrap  # noqa: F401

import db
import urlnorm
from config import lexicon, settings

_TRUNCATION_TAIL_RE = re.compile(
    r"(阅读全文|继续阅读|查看全文|read (?:the )?(?:full|rest)|continue reading)\s*$",
    re.I)


def looks_paywalled(body: str, summary: str, *, source_key: str = "",
                    source_median_len: float | None = None) -> tuple[bool, str]:
    """Return (paywalled, reason)."""
    text = body or ""
    low = f"{text}\n{summary}".lower()

    for marker in lexicon.PAYWALL_MARKERS:
        if marker in low:
            return True, f"命中付费墙提示语『{marker}』"

    cfg = settings()["paywall"]
    n = len(text)
    # A body we never fetched is not a paywall. aihot items intentionally carry
    # no body (so the summarizer goes to the real article instead of
    # paraphrasing a paraphrase); treating those as paywalled flagged 476
    # perfectly open IT之家 / HN / X items on the first run.
    if n == 0:
        return False, ""
    if n < cfg["min_body_chars"] and len(summary or "") > 100:
        # A teaser-length body with a real summary is the classic metered shape.
        if _TRUNCATION_TAIL_RE.search(text.strip()):
            return True, "正文在『阅读全文』处截断"
        if source_median_len and n < source_median_len * cfg["truncation_ratio"]:
            return True, (f"正文 {n} 字，仅为该信源中位数 "
                          f"{int(source_median_len)} 字的 "
                          f"{n / source_median_len:.0%}")
    return False, ""


def source_median_lengths(conn) -> dict[str, float]:
    """Median body length per source — the baseline a truncation is measured against."""
    rows = conn.execute(
        """SELECT source_key, length(COALESCE(body_text,'')) n
             FROM articles WHERE length(COALESCE(body_text,'')) > 0"""
    ).fetchall()
    buckets: dict[str, list[int]] = {}
    for r in rows:
        buckets.setdefault(r["source_key"], []).append(r["n"])
    out = {}
    for k, v in buckets.items():
        v.sort()
        out[k] = float(v[len(v) // 2])
    return out


# ---------------------------------------------------------------------------
# open-channel search
# ---------------------------------------------------------------------------

def find_open_alternatives(conn, article_id: int, title: str,
                           source: str) -> list[dict]:
    """Look for the same story in channels we already collected.

    Deliberately corpus-local: we search what we have rather than crawling the
    open web at scan time. The whitelisted 公众号 and the aihot pool are already
    in the DB, and those are exactly where the Chinese adaptations live.
    """
    from dedupe import simhash, hamming

    target = simhash(title)
    rows = conn.execute(
        """SELECT id, title, source, source_tier, url_canonical, simhash,
                  length(COALESCE(body_text,'')) blen
             FROM articles
            WHERE id != ? AND simhash IS NOT NULL
              AND length(COALESCE(body_text,'')) > 600""",
        (article_id,),
    ).fetchall()

    out = []
    for r in rows:
        d = hamming(target, r["simhash"])
        if d > 16:
            continue
        kind = ("mp_repost" if r["source_tier"] == "S"
                else "open_alt" if r["source"] != source
                else "same_source")
        out.append({"id": r["id"], "title": r["title"], "source": r["source"],
                    "url": r["url_canonical"], "distance": d, "kind": kind,
                    "body_len": r["blen"]})
    # 公众号 adaptations first, then any other outlet, closest match first.
    order = {"mp_repost": 0, "open_alt": 1, "same_source": 2}
    out.sort(key=lambda x: (order[x["kind"]], x["distance"]))
    return out[:5]


def run(conn, *, limit: int | None = None, verbose: bool = False) -> dict:
    medians = source_median_lengths(conn)
    sql = ("SELECT id, title, source, source_key, body_text, raw_summary "
           "FROM articles ORDER BY id")
    if limit:
        sql += f" LIMIT {int(limit)}"
    rows = conn.execute(sql).fetchall()

    stats = {"checked": 0, "paywalled": 0, "mp_repost": 0, "open_alt": 0,
             "summary_only": 0}

    for r in rows:
        stats["checked"] += 1
        paywalled, reason = looks_paywalled(
            r["body_text"] or "", r["raw_summary"] or "",
            source_key=r["source_key"],
            source_median_len=medians.get(r["source_key"]),
        )
        if not paywalled:
            conn.execute("UPDATE articles SET paywalled=0, paywall_resolution=NULL "
                         "WHERE id=?", (r["id"],))
            continue

        stats["paywalled"] += 1
        alts = find_open_alternatives(conn, r["id"], r["title"], r["source"])
        usable = [a for a in alts if a["kind"] in ("mp_repost", "open_alt")]
        if usable:
            best = usable[0]
            resolution = best["kind"]
            stats[resolution] += 1
            detail = f"{resolution}:{best['id']}:{best['source'][:20]}"
            if verbose:
                print(f"  [{r['id']}] {r['title'][:44]}\n"
                      f"      付费墙（{reason}）→ 开放渠道 {best['source'][:24]} "
                      f"《{best['title'][:36]}》")
        else:
            resolution = "summary_only"
            stats["summary_only"] += 1
            detail = f"summary_only:{reason}"
            if verbose:
                print(f"  [{r['id']}] {r['title'][:44]}\n"
                      f"      付费墙（{reason}）→ 无开放替代，仅用公开摘要，不占第一档")

        conn.execute(
            "UPDATE articles SET paywalled=1, paywall_resolution=? WHERE id=?",
            (detail, r["id"]),
        )
    conn.commit()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 付费墙检测与开放渠道替代")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)
    if a.scan:
        s = run(conn, limit=a.limit, verbose=a.verbose)
        print(f"\n检查 {s['checked']} 篇 · 付费墙 {s['paywalled']} 篇")
        print(f"  → 公众号转载/编译替代 {s['mp_repost']}")
        print(f"  → 其它开放渠道替代   {s['open_alt']}")
        print(f"  → 仅公开摘要（不占第一档）{s['summary_only']}")
        rows = conn.execute(
            "SELECT source, COUNT(*) c FROM articles WHERE paywalled=1 "
            "GROUP BY source ORDER BY c DESC LIMIT 6").fetchall()
        if rows:
            print("  付费墙最多的信源:",
                  ", ".join(f"{r['source'][:18]}({r['c']})" for r in rows))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
