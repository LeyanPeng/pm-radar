# -*- coding: utf-8 -*-
"""Nine-dimension scoring, three weight lanes, quota allocation, MMR selection.

Weight lanes (each normalised to 1.0 in settings.json):
    main       daily AI / business insights
    news       short items — recency and corroboration dominate, depth is 0
    evergreen  1 week .. 10 months — recency is 0, evergreen value is 0.28

Every fresh article is scored under BOTH `main` and `news`, because whether a
piece belongs in the insight tiers or the news module is a property of the
piece, not of when it arrived. Evergreen items are scored only as evergreen.

Selection is MMR, not top-N: picking purely by score fills the page with five
takes on the same story. See `mmr_select`.

Run:
    python scripts/score.py --run
    python scripts/score.py --explain --lane all --top 20
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone

import _bootstrap  # noqa: F401

import db
from config import lexicon, settings, sources
from dedupe import hamming
from textquality import _clamp01, _norm

DIMS = ["pm_relevance", "placement", "source_authority", "depth", "popularity",
        "recency", "corroboration", "novelty", "evergreen"]

SLOT_SCORE = {"hero": 1.0, "kingkong": 0.9, "headline": 0.8, "pinned": 0.75,
              "editor": 0.6, "normal": 0.3, "": 0.3}


# ---------------------------------------------------------------------------
# feature extraction
# ---------------------------------------------------------------------------

def pm_relevance(title: str, summary: str, body: str) -> float:
    """Weighted PM-lexicon coverage. Title hits count double — a term in the
    title means the piece is *about* it."""
    t = (title or "").lower()
    rest = f"{summary} {body[:3000]}".lower()
    total = got = 0.0
    for _group, (w, terms) in lexicon.PM_LEXICON.items():
        total += w
        hit_title = any(term in t for term in terms)
        hit_body = any(term in rest for term in terms)
        if hit_title:
            got += w * 1.0
        elif hit_body:
            got += w * 0.45
    return _clamp01(got / total * lexicon.PM_TITLE_BOOST) if total else 0.0


def placement(row) -> float:
    """Editorial prominence. `placement` was raised to 0.15 at the user's
    request — where an editor put a story is a strong quality proxy."""
    slot = SLOT_SCORE.get(row["placement_slot"] or "", 0.3)
    rank = row["placement_rank"]
    rank_score = 1.0 if rank is None else _clamp01(1.0 - (rank / 30.0))
    return _clamp01(max(slot, 0.45 * slot + 0.55 * rank_score))


def source_authority(row, tier_scores: dict) -> float:
    if row["is_ad"]:
        return 0.0          # 有广告则权重为 0
    return tier_scores.get(row["source_tier"] or "C", 0.2)


def depth_of(row) -> float:
    q = row["quality_json"]
    if not q:
        return 0.0
    try:
        return float(json.loads(q).get("depth", 0.0))
    except Exception:
        return 0.0


def popularity(row, norms: dict) -> float:
    """Views / points / comments / aihot score, normalised WITHIN each source.

    Cross-source absolutes are meaningless: 虎嗅's viewCount runs to six
    figures while a Hacker News item peaks in the hundreds.
    """
    key = row["source_key"] or ""
    parts = []
    for col, bucket in (("view_count", "view"), ("point_count", "point"),
                        ("comment_count", "comment")):
        v = row[col]
        if v is None:
            continue
        hi = norms.get((key, bucket))
        if hi and hi > 0:
            parts.append(_clamp01(math.log1p(v) / math.log1p(hi)))
    if row["aihot_score"] is not None:
        parts.append(_clamp01(row["aihot_score"] / 100.0))
    if not parts:
        return 0.35          # unknown, not zero — absence of data is not absence of interest
    return max(parts)


def corroboration(row) -> float:
    sc = row["aihot_source_count"]
    sig = row["aihot_signal_count"]
    if not sc:
        return 0.0
    base = math.log1p(sc) / math.log(21)
    if sig:
        base *= (0.75 + 0.25 * _clamp01(sig / 10.0))
    return _clamp01(base)


def recency(published_at: str | None, now: datetime, tau_hours: float) -> float:
    if not published_at or tau_hours <= 0:
        return 0.0
    try:
        dt = datetime.strptime(published_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    hours = max(0.0, (now - dt).total_seconds() / 3600.0)
    return math.exp(-hours / tau_hours)


def evergreen_value(row, age_days: float | None) -> float:
    """Methodology / framework language, still-high traffic despite age, and an
    absence of hard time anchors."""
    blob = f"{row['title']} {row['raw_summary'] or ''}".lower()
    method = sum(1 for t in lexicon.EVERGREEN_TERMS if t in blob)
    method_score = _norm(method, 0, 5)

    anchors = sum(1 for t in lexicon.TIMELINESS_ANCHORS if t in blob)
    timeless = 1.0 - _clamp01(anchors / 3.0)

    persistence = 0.0
    if age_days and age_days > 7 and row["view_count"]:
        # Still being read months later is the strongest evergreen evidence.
        persistence = _clamp01(math.log1p(row["view_count"]) /
                               math.log1p(200000) * min(2.0, age_days / 30.0))

    return _clamp01(0.45 * method_score + 0.30 * timeless + 0.25 * persistence)


def novelty(row, published_hashes: list[int]) -> float:
    if not published_hashes or row["simhash"] is None:
        return 1.0
    best = min(hamming(row["simhash"], h) for h in published_hashes)
    return _clamp01(best / 24.0)


def clickbait_penalty(title: str) -> float:
    import re
    for pat in lexicon.CLICKBAIT_PATTERNS:
        if re.search(pat, title or "", re.I):
            return settings()["penalties"]["clickbait_mult"]
    return 1.0


# ---------------------------------------------------------------------------
# affinity (learned preferences)
# ---------------------------------------------------------------------------

def load_affinity(conn) -> dict:
    out = {}
    for r in conn.execute("SELECT kind, key, alpha, beta FROM affinity"):
        mean = r["alpha"] / (r["alpha"] + r["beta"])
        out[(r["kind"], r["key"])] = 2.0 * mean - 1.0
    return out


def article_affinity(row, aff: dict, cfg: dict) -> float:
    a = cfg["affinity"]
    s = aff.get(("source", row["source_key"] or ""), 0.0)
    c = aff.get(("category", row["category"] or ""), 0.0)
    tags = [t for t in (row["tags"] or "").split(",") if t]
    t = max((aff.get(("tag", x), 0.0) for x in tags), default=0.0)
    return _clamp01((a["source_w"] * s + a["tag_w"] * t + a["category_w"] * c
                     + 1.0) / 2.0) * 2.0 - 1.0


def coldstart_beta(conn, cfg: dict) -> float:
    a = cfg["affinity"]
    n = conn.execute("SELECT COUNT(DISTINCT digest_date) c FROM events").fetchone()["c"]
    return a["beta"] if n >= a["coldstart_days"] else a["beta_coldstart"]


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------

def active_weights(conn, lane: str, cfg: dict) -> dict:
    row = conn.execute(
        "SELECT json FROM weights WHERE lane=? AND active=1 "
        "ORDER BY version DESC LIMIT 1", (lane,)).fetchone()
    if row:
        try:
            return json.loads(row["json"])
        except Exception:
            pass
    return dict(cfg["weights_base"][lane])


def source_norms(conn) -> dict:
    """Per-source maxima used to normalise popularity."""
    out = {}
    for col, bucket in (("view_count", "view"), ("point_count", "point"),
                        ("comment_count", "comment")):
        for r in conn.execute(
            f"SELECT source_key k, MAX({col}) m FROM articles "
            f"WHERE {col} IS NOT NULL GROUP BY source_key"
        ):
            out[(r["k"], bucket)] = r["m"]
    return out


def score_rows(conn, *, verbose: bool = False) -> list[dict]:
    cfg = settings()
    now = datetime.now(timezone.utc)
    tier_scores = cfg["source_tier_scores"]
    norms = source_norms(conn)
    aff = load_affinity(conn)
    beta = coldstart_beta(conn, cfg)
    weights = {ln: active_weights(conn, ln, cfg)
               for ln in ("main", "news", "evergreen")}
    taus = cfg["recency_tau_hours"]

    pub_hashes = [r["simhash"] for r in conn.execute(
        "SELECT simhash FROM published WHERE simhash IS NOT NULL") if r["simhash"]]

    # 'scored' is included so re-running the stage is idempotent: an
    # interrupted run that already scored some rows must not empty the pool on
    # resume. 'suppressed' and 'published' stay out — those are final verdicts.
    rows = conn.execute(
        "SELECT * FROM articles WHERE status IN ('new','scored') ORDER BY id"
    ).fetchall()

    scored = []
    for row in rows:
        age = None
        if row["published_at"]:
            try:
                dt = datetime.strptime(row["published_at"], "%Y-%m-%dT%H:%M:%SZ")
                age = (now - dt.replace(tzinfo=timezone.utc)).total_seconds() / 86400
            except ValueError:
                pass

        f = {
            "pm_relevance": pm_relevance(row["title"], row["raw_summary"] or "",
                                         row["body_text"] or ""),
            "placement": placement(row),
            "source_authority": source_authority(row, tier_scores),
            "depth": depth_of(row),
            "popularity": popularity(row, norms),
            "corroboration": corroboration(row),
            "novelty": novelty(row, pub_hashes),
            "evergreen": evergreen_value(row, age),
        }

        lane_scores = {}
        wl = row["weight_lane"] or "main"
        lanes = ["evergreen"] if wl == "evergreen" else ["main", "news"]
        for ln in lanes:
            f_ln = dict(f)
            f_ln["recency"] = recency(row["published_at"], now, taus[ln])
            base = sum(weights[ln][d] * f_ln.get(d, 0.0) for d in DIMS)
            base *= clickbait_penalty(row["title"])
            if row["is_ad"]:
                base = 0.0
            a = article_affinity(row, aff, cfg)
            lane_scores[ln] = {
                "base": round(base, 5),
                "final": round(base * (1.0 + beta * a), 5),
                "affinity": round(a, 4),
                "features": {k: round(v, 4) for k, v in f_ln.items()},
            }

        best_lane = max(lane_scores, key=lambda k: lane_scores[k]["final"])
        rec = {
            "id": row["id"], "title": row["title"], "source": row["source"],
            "source_key": row["source_key"], "source_tier": row["source_tier"],
            "lane": row["lane"], "weight_lane": wl, "url": row["url_canonical"],
            "simhash": row["simhash"], "cluster_id": row["cluster_id"],
            "auto_pass": row["auto_pass"], "is_ad": row["is_ad"],
            "paywalled": row["paywalled"],
            "paywall_resolution": row["paywall_resolution"],
            "published_at": row["published_at"], "age_days": age,
            "tags": row["tags"], "category": row["category"],
            "word_count": row["word_count"],
            "lanes": lane_scores, "best_lane": best_lane,
        }
        scored.append(rec)

        conn.execute(
            "UPDATE articles SET features_json=?, base_score=?, final_score=?, "
            "status='scored' WHERE id=?",
            (json.dumps(lane_scores, ensure_ascii=False),
             lane_scores[best_lane]["base"], lane_scores[best_lane]["final"],
             row["id"]))
    conn.commit()
    return scored


# ---------------------------------------------------------------------------
# MMR selection
# ---------------------------------------------------------------------------

def mmr_select(cands: list[dict], k: int, lane: str, lam: float,
               *, seen: list[int] | None = None) -> list[dict]:
    """Maximal Marginal Relevance.

    pick = argmax [ lam * score(d) - (1-lam) * max_sim(d, already_selected) ]

    This is the anti-homogeneity gate: two strong takes on Agent pricing should
    not both make the page just because both score well.
    """
    pool = sorted(cands, key=lambda c: -c["lanes"][lane]["final"])
    chosen: list[dict] = []
    chosen_hashes: list[int] = list(seen or [])
    used_clusters: set[str] = set()

    while pool and len(chosen) < k:
        best, best_val = None, -1e9
        for c in pool:
            if c["cluster_id"] and c["cluster_id"] in used_clusters:
                continue        # one article per event
            sim = 0.0
            if chosen_hashes and c["simhash"] is not None:
                closest = min(hamming(c["simhash"], h) for h in chosen_hashes)
                sim = max(0.0, 1.0 - closest / 24.0)
            val = lam * c["lanes"][lane]["final"] - (1 - lam) * sim
            if val > best_val:
                best, best_val = c, val
        if best is None:
            break
        chosen.append(best)
        if best["simhash"] is not None:
            chosen_hashes.append(best["simhash"])
        if best["cluster_id"]:
            used_clusters.add(best["cluster_id"])
        pool.remove(best)
    return chosen


# ---------------------------------------------------------------------------
# quota allocation
# ---------------------------------------------------------------------------

def allocate(conn, scored: list[dict], *, verbose: bool = False) -> dict:
    cfg = settings()
    q = cfg["quota"]
    lam = cfg["dedupe"]["mmr_lambda"]

    live = [s for s in scored if not s["is_ad"]]
    fresh = [s for s in live if s["weight_lane"] != "evergreen"]
    evergreen = [s for s in live if s["weight_lane"] == "evergreen"]

    # --- evergreen lane -----------------------------------------------------
    ever_pick = mmr_select(evergreen, q["evergreen_max"], "evergreen", lam)

    # --- insights: AI 8 / biz 4, a hard 2:1 quota --------------------------
    ai_pool = [s for s in fresh if s["lane"] == "ai"]
    biz_pool = [s for s in fresh if s["lane"] == "biz"]
    n_ever = len(ever_pick)
    ai_n = max(0, q["insight_ai"] - sum(1 for e in ever_pick if e["lane"] == "ai"))
    biz_n = max(0, q["insight_biz"] - sum(1 for e in ever_pick if e["lane"] == "biz"))

    seen_hashes = [e["simhash"] for e in ever_pick if e["simhash"] is not None]
    ai_pick = mmr_select(ai_pool, ai_n, "main", lam, seen=seen_hashes)
    seen_hashes += [c["simhash"] for c in ai_pick if c["simhash"] is not None]
    biz_pick = mmr_select(biz_pool, biz_n, "main", lam, seen=seen_hashes)

    insights = ever_pick + ai_pick + biz_pick
    insights.sort(key=lambda c: -c["lanes"][c["best_lane"]]["final"])

    # --- exploration slots: anti-filter-bubble ------------------------------
    chosen_ids = {c["id"] for c in insights}
    explore_cands = [
        s for s in fresh
        if s["id"] not in chosen_ids
        and s["lanes"]["main"]["affinity"] < 0
        and s["lanes"]["main"]["base"] > 0
    ]
    explore_cands.sort(key=lambda c: -c["lanes"]["main"]["base"])
    explore = explore_cands[: q["explore_slots"]]
    for e in explore:
        e["is_explore"] = True
    if explore:
        # Explore slots replace the weakest picks, they are not extra volume.
        insights = insights[: max(0, len(insights) - len(explore))] + explore

    # --- tiering ------------------------------------------------------------
    # Paywalled items with no open substitute cannot hold tier 1, which promises
    # 摘抄可代替读全文 — a teaser cannot keep that promise.
    tiers = q["insight_tiers"]
    ranked = sorted(insights, key=lambda c: -c["lanes"][c["best_lane"]]["final"])
    assigned, idx = [], 0
    for tier_no, size in enumerate(tiers, start=1):
        for _ in range(size):
            if idx >= len(ranked):
                break
            c = ranked[idx]
            t = tier_no
            if t == 1 and (c.get("paywall_resolution") or "").startswith("summary_only"):
                t = 2
            c["tier"] = t
            assigned.append(c)
            idx += 1

    # --- news: AI 10 / biz 10, an even split -------------------------------
    used = {c["id"] for c in assigned}
    news_ai = [s for s in fresh if s["lane"] == "ai" and s["id"] not in used]
    news_biz = [s for s in fresh if s["lane"] == "biz" and s["id"] not in used]
    n_ai = mmr_select(news_ai, q["news_ai"], "news", lam)
    n_biz = mmr_select(news_biz, q["news_biz"], "news", lam,
                       seen=[c["simhash"] for c in n_ai if c["simhash"] is not None])
    news = n_ai + n_biz
    news.sort(key=lambda c: -c["lanes"]["news"]["final"])

    return {"insights": assigned, "news": news, "explore": explore,
            "evergreen": ever_pick,
            "pool": {"fresh": len(fresh), "evergreen": len(evergreen),
                     "ai": len(ai_pool), "biz": len(biz_pool)}}


def write_shortlist(conn, sel: dict, path: str) -> None:
    payload = {
        "generated_at": db.utcnow(),
        "pool": sel["pool"],
        "insights": [
            {k: c.get(k) for k in
             ("id", "tier", "title", "source", "source_tier", "url", "lane",
              "weight_lane", "best_lane", "tags", "category", "published_at",
              "age_days", "word_count", "auto_pass", "paywalled",
              "paywall_resolution", "is_explore")}
            | {"score": c["lanes"][c["best_lane"]]["final"],
               "features": c["lanes"][c["best_lane"]]["features"]}
            for c in sel["insights"]
        ],
        "news": [
            {k: c.get(k) for k in
             ("id", "title", "source", "url", "lane", "published_at")}
            | {"score": c["lanes"]["news"]["final"]}
            for c in sel["news"]
        ],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _explain(c: dict) -> None:
    ln = c["best_lane"]
    s = c["lanes"][ln]
    tag = []
    if c.get("is_explore"):
        tag.append("🎲探索位")
    if c["auto_pass"]:
        tag.append("公众号直通")
    if c["paywalled"]:
        tag.append("付费墙")
    print(f"\n  [{c.get('tier','-')}] {s['final']:.4f} ({ln}) "
          f"{c['title'][:52]} — {c['source'][:20]} {' '.join(tag)}")
    feats = s["features"]
    parts = [f"{d[:4]}={feats.get(d,0):.2f}" for d in DIMS if feats.get(d, 0) > 0]
    print(f"        {' '.join(parts)}  affinity={s['affinity']:+.2f}")


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 九维打分与配额分配")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--lane", default="all")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    scored = score_rows(conn)
    print(f"打分 {len(scored)} 篇候选")

    sel = allocate(conn, scored)
    p = sel["pool"]
    print(f"候选池: 新鲜 {p['fresh']}（AI {p['ai']} / 商业 {p['biz']}）· "
          f"长青 {p['evergreen']}")
    print(f"选出: 洞见 {len(sel['insights'])} 篇"
          f"（AI {sum(1 for c in sel['insights'] if c['lane']=='ai')} / "
          f"商业 {sum(1 for c in sel['insights'] if c['lane']=='biz')} / "
          f"长青 {len(sel['evergreen'])} / 探索位 {len(sel['explore'])}）"
          f" · 新闻 {len(sel['news'])} 条"
          f"（AI {sum(1 for c in sel['news'] if c['lane']=='ai')} / "
          f"商业 {sum(1 for c in sel['news'] if c['lane']=='biz')}）")

    if a.explain:
        print("\n=== 行业洞见 ===")
        for c in sel["insights"]:
            _explain(c)
        print("\n=== 新闻（前 8）===")
        for c in sel["news"][:8]:
            _explain(c)

    out = a.out or "data/shortlist.json"
    write_shortlist(conn, sel, out)
    print(f"\n已写出 {out}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
