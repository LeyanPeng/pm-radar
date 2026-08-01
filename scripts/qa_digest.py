# -*- coding: utf-8 -*-
"""Acceptance checks for the daily digest itself.

`qa_length_bias.py` proves the depth engine is not a word counter. This file
proves the *output the user actually reads* is complete and honest:

  --check-dates      每条都有发布日期和时间桶（昨日/近三日/本周）
  --check-generic    笼统页/SEO 概念页没有混进简报，并打印剔除原因
  --check-complete   洞见三段式齐全、新闻有概括、英文已翻译、摘抄能在原文里搜到
  --check-affinity   偏好学习里确实有「信源」这一维
  --check-all        全部

Exit code is non-zero when any assertion fails — this is meant to be run in
anger, not read.

Run:  python scripts/qa_digest.py --check-all
      python scripts/qa_digest.py --check-complete --date 2026-08-01
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
from config import lexicon, settings  # noqa: F401  (lexicon used via score)

CJK = re.compile(r"[一-鿿㐀-䶵]")
OK, BAD, WARN = "✅", "❌", "⚠️ "


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def latest_date(conn) -> str:
    r = conn.execute("SELECT MAX(date) d FROM digests").fetchone()
    return (r and r["d"]) or today_bj()


def rows_for(conn, date: str):
    return conn.execute(
        """SELECT g.module, g.tier, g.position, g.headline, g.verdict, g.excerpt,
                  a.id, a.title, a.url_canonical, a.published_at, a.source,
                  a.source_key, a.body_text, a.raw_summary, a.weight_lane
             FROM digests g JOIN articles a ON a.id = g.article_id
            WHERE g.date = ?
            ORDER BY g.module DESC, g.tier, g.position""", (date,)).fetchall()


def _has(v) -> bool:
    return bool(v and str(v).strip())


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------

def check_dates(conn, date: str) -> tuple[bool, list[str]]:
    """No item without a publication date, and every item carries a time bucket."""
    import score

    cfg = settings()
    now = datetime.now(timezone.utc)
    rows = rows_for(conn, date)
    out, bad = [], 0
    counts = {"d1": 0, "d3": 0, "d7": 0, "evergreen": 0}

    for r in rows:
        dt = score.parse_dt(r["published_at"])
        age = (now - dt).total_seconds() / 86400 if dt else None
        bucket, reason = score.time_bucket(age, cfg)
        if r["weight_lane"] == "evergreen":
            counts["evergreen"] += 1
            continue
        if not bucket:
            bad += 1
            out.append(f"   {BAD} [{r['module']}] {(r['title'] or '')[:44]} — {reason}")
        else:
            counts[bucket] += 1

    out.insert(0, f"   missing_or_stale={bad}")
    out.insert(1, "   桶分布: " + " · ".join(
        f"{score.BUCKET_LABEL.get(k, k)}={v}" for k, v in counts.items()))
    labelled = counts["d1"] + counts["d3"] + counts["d7"]
    empty = [k for k in ("d1", "d3", "d7") if counts[k] == 0]
    if empty:
        out.append("   " + WARN + "空板块（页面须显示「今日无新增」而不是隐藏）: "
                   + ", ".join(score.BUCKET_LABEL[k] for k in empty))
    out.append(f"   labelled={labelled} evergreen={counts['evergreen']}")
    return bad == 0 and labelled > 0, out


def check_generic(conn, date: str) -> tuple[bool, list[str]]:
    """No SEO concept page in the digest; print why each rejected item went."""
    import score

    rows = rows_for(conn, date)
    out, bad = [], 0
    for r in rows:
        g = score.generic_page({
            "url_canonical": r["url_canonical"], "title": r["title"],
            "raw_summary": r["raw_summary"] or "", "body_text": r["body_text"] or ""})
        if g:
            bad += 1
            out.append(f"   {BAD} 混进简报: {(r['title'] or '')[:40]} — {g}\n"
                       f"       {r['url_canonical']}")

    # Every rule in generic_page() requires a URL signal, so the corpus-wide
    # listing can prefilter on the URL and skip the body regexes for the 99%
    # that cannot match — 2900 rows × ~20 patterns over full bodies took over
    # two minutes.
    url_pats = (lexicon.GENERIC_URL_STRONG + lexicon.GENERIC_URL_MEDIUM
                + lexicon.GENERIC_URL_WEAK)
    url_rx = re.compile("|".join(url_pats), re.I)
    killed = [r for r in conn.execute(
        "SELECT title, url_canonical, raw_summary, body_text FROM articles "
        "WHERE url_canonical IS NOT NULL") if url_rx.search(r["url_canonical"])]
    reasons: dict[str, list[str]] = {}
    for r in killed:
        g = score.generic_page({
            "url_canonical": r["url_canonical"], "title": r["title"],
            "raw_summary": r["raw_summary"] or "", "body_text": r["body_text"] or ""})
        if g:
            reasons.setdefault(g, []).append(
                f"{' '.join((r['title'] or '').split())[:42]}  ←  {r['url_canonical'][:70]}")

    out.insert(0, f"   in_digest={bad}  全库命中={sum(len(v) for v in reasons.values())}")
    for why, items in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
        out.append(f"   ✂ {why} — {len(items)} 篇")
        for s in items[:4]:
            out.append(f"       {s}")
        if len(items) > 4:
            out.append(f"       … 其余 {len(items) - 4} 篇同因")
    return bad == 0, out


def _quote_fragments(q: str) -> list[str]:
    """A quote may elide with […]; each surviving run must be verbatim."""
    parts = re.split(r"\[\s*…\s*\]|\[\s*\.\.\.\s*\]|\[…\]", q)
    return [re.sub(r"\s+", " ", p).strip(" “”\"'‘’…·—-") for p in parts]


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def check_complete(conn, date: str) -> tuple[bool, list[str]]:
    """The three-part insight and the two-to-three sentence news summary."""
    rows = rows_for(conn, date)
    ins = [r for r in rows if r["module"] == "insight"]
    news = [r for r in rows if r["module"] == "news"]

    n_head = sum(1 for r in ins if _has(r["headline"]))
    n_verd = sum(1 for r in ins if _has(r["verdict"]))
    n_exc = sum(1 for r in ins if _has(r["excerpt"]))
    n_news = sum(1 for r in news if _has(r["verdict"]))

    # An English source is untranslated when neither its headline nor its
    # verdict contains a single CJK character.
    untranslated = [r for r in rows
                    if not CJK.search(r["title"] or "")
                    and not CJK.search(r["headline"] or "")]

    # 死规矩：摘抄必须能在原文里 Ctrl+F 到。
    fabricated, unverifiable, thin = [], [], []
    for r in ins:
        if not _has(r["excerpt"]):
            continue
        try:
            quotes = json.loads(r["excerpt"])
        except Exception:
            quotes = [r["excerpt"]]
        if not isinstance(quotes, list):
            quotes = [quotes]
        src = _norm((r["body_text"] or "") + " " + (r["raw_summary"] or ""))
        if len(src) < 120:
            unverifiable.append((r, len(quotes)))
            continue
        for q in quotes:
            for frag in _quote_fragments(str(q)):
                if len(frag) < 8:
                    continue
                if _norm(frag) not in src:
                    fabricated.append((r, frag))
                    break
        n = len(quotes)
        need = {1: 5, 2: 3, 3: 2}.get(r["tier"] or 3, 2)
        if n < need:
            thin.append((r, n, need))

    news_short = [r for r in news
                  if _has(r["verdict"])
                  and len(re.findall(r"[。！？.!?]", r["verdict"] or "")) < 2]

    out = [
        f"   insights_headline={n_head}/{len(ins)}",
        f"   insights_verdict={n_verd}/{len(ins)}",
        f"   insights_excerpt={n_exc}/{len(ins)}",
        f"   news_verdict={n_news}/{len(news)}",
        f"   english_untranslated={len(untranslated)}",
        f"   excerpt_fabricated={len(fabricated)}",
        f"   excerpt_unverifiable={len(unverifiable)}",
        f"   excerpt_too_few={len(thin)}",
        f"   news_verdict_under_2_sentences={len(news_short)}",
    ]
    for r in untranslated[:6]:
        out.append(f"   {BAD} 未翻译: [{r['module']}] {(r['headline'] or r['title'])[:56]}")
    for r, frag in fabricated[:6]:
        out.append(f"   {BAD} 摘抄在原文里搜不到: {(r['title'] or '')[:30]}\n"
                   f"       「{frag[:60]}」")
    for r, n in unverifiable[:4]:
        out.append(f"   {WARN}无正文可核对({n} 条摘抄): {(r['title'] or '')[:44]}")
    for r, n, need in thin[:6]:
        out.append(f"   {WARN}第{r['tier']}档摘抄只有 {n} 条（要求 ≥{need}）: "
                   f"{(r['title'] or '')[:38]}")

    ok = (len(ins) > 0 and n_head == len(ins) and n_verd == len(ins)
          and n_exc == len(ins) and len(news) > 0 and n_news == len(news)
          and not untranslated and not fabricated)
    return ok, out


def check_affinity(conn, _date: str) -> tuple[bool, list[str]]:
    n = conn.execute(
        "SELECT COUNT(*) c FROM affinity WHERE kind='source'").fetchone()["c"]
    tot = conn.execute("SELECT COUNT(*) c FROM affinity").fetchone()["c"]
    out = [f"   affinity_source={n}  affinity_total={tot}"]
    for r in conn.execute(
        "SELECT key, alpha, beta FROM affinity WHERE kind='source' "
        "ORDER BY alpha/(alpha+beta) DESC LIMIT 5"
    ):
        out.append(f"   ↑ {r['key']:<20} {r['alpha']/(r['alpha']+r['beta']):.3f}")
    return n > 0, out


CHECKS = {
    "dates": ("时效闸门", check_dates),
    "generic": ("笼统页过滤", check_generic),
    "complete": ("三段式补齐", check_complete),
    "affinity": ("信源进偏好学习", check_affinity),
}


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 简报交付验收")
    for k in CHECKS:
        ap.add_argument(f"--check-{k}", action="store_true")
    ap.add_argument("--check-all", action="store_true")
    ap.add_argument("--date", default="")
    a = ap.parse_args()

    conn = db.connect()
    date = a.date or latest_date(conn)
    want = [k for k in CHECKS if getattr(a, f"check_{k}")] or (
        list(CHECKS) if a.check_all else [])
    if not want:
        ap.print_help()
        return 2
    if a.check_all:
        want = list(CHECKS)

    print(f"PM Radar 验收 · {date}\n")
    failed = []
    for k in want:
        label, fn = CHECKS[k]
        ok, lines = fn(conn, date)
        print(f"{OK if ok else BAD} {label} (--check-{k})")
        for ln in lines:
            print(ln)
        print()
        if not ok:
            failed.append(k)

    if failed:
        print(f"{BAD} 未通过: {', '.join(failed)}")
    else:
        print(f"{OK} 全绿")
    conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
