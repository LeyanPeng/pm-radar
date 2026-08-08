# -*- coding: utf-8 -*-
"""Preference learning — the part that makes this yours rather than generic.

Two learners run side by side, on purpose:

  A. Dimension weights (logistic regression, online SGD, per lane)
     Answers "which *kind* of signal predicts that you'll read something" —
     e.g. if you keep opening long argued pieces and ignoring hot news, `depth`
     rises and `recency` falls. Three guard rails keep it from running away:
       * every weight clamped to [0.5x, 2.0x] its baseline
       * renormalised to sum 1.0 after each update
       * every version stored with a plain-language note and one-click rollback

  B. Entity affinity (Beta-Bernoulli posterior)
     Answers "which specific sources / tags / categories you like". A Beta
     prior handles cold start honestly: a brand-new source is not condemned for
     having no data, it simply sits at neutral until evidence arrives.

Labels come from events: favorite +1.0, click +0.5, expand +0.4 (opened the
「精华摘抄」 disclosure), dwell +0.2, dismiss -0.5, and an impression with none
of those is the negative class. Learning only runs once there is enough evidence
(settings.learning.min_events_to_update); before that the baseline weights
stand, which is a design choice, not a gap.

**「没读完的那几天」不许算数** —— 曝光转负证据的两道闸
  Both learners treat "shown and not acted on" as the negative class. On a
  60-item digest that is a lie by default: 2026-08-08 recorded 297 impressions
  and 0 clicks, so every source on the page took 297 units of negative evidence
  for the crime of being scrolled past. It showed: `aihot_selected` sat at
  α=1.0 / β=42.0 — posterior 0.023 — making the source we show MOST the one the
  model liked LEAST. `seed_from_digests` already had the guard; the live paths
  did not. Now they all share it:
    * only days with a real interaction (click/favorite/expand/dismiss) may
      contribute negative evidence — a day with no interaction is a day we
      cannot read, not a day of rejection;
    * even then an unread impression counts `impression_negative_weight`
      (0.25), not 1.0. Not clicking item #47 of 60 is weak evidence, not proof.
  And dimension weights are refit at most every `weight_update_interval_days`
  (7) rather than on every daily run, so a single unrepresentative day cannot
  move them. Affinity still refreshes daily: it is a posterior, accumulating is
  what it is for.

Run:
    python scripts/learn.py --run
    python scripts/learn.py --simulate --days 14      # convergence check
    python scripts/learn.py --rollback 7
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone

import _bootstrap  # noqa: F401

import db
from config import settings
from score import DIMS

LANE_ZH = {"main": "洞见", "news": "新闻", "evergreen": "长青"}
DIMS_ZH = {
    "pm_relevance": "PM 相关性", "placement": "版面重要", "depth": "深度",
    "source_authority": "信源权威", "popularity": "热度", "recency": "时效",
    "corroboration": "多源印证", "novelty": "独特性", "evergreen": "跨时价值",
}


def sigmoid(z: float) -> float:
    if z < -30:
        return 0.0
    if z > 30:
        return 1.0
    return 1.0 / (1.0 + math.exp(-z))


# ---------------------------------------------------------------------------
# training data
# ---------------------------------------------------------------------------

ACTED = ("click", "favorite", "dismiss", "expand")


def engaged_days(conn) -> set[str]:
    """Digest dates on which the user did something deliberate.

    A day with impressions but no action is not a day of rejection — it is a
    day we cannot read. See the module docstring for the 297-impression case
    that made this necessary.
    """
    q = ",".join("?" * len(ACTED))
    return {r["digest_date"] for r in conn.execute(
        f"""SELECT DISTINCT digest_date FROM events
             WHERE type IN ({q}) AND digest_date IS NOT NULL""", ACTED)}


def gather(conn, lookback_days: int) -> list[dict]:
    """One training row per (article, lane) that was actually shown."""
    L = settings()["learning"]
    rows = conn.execute(
        """SELECT e.article_id, e.type, e.value, e.ts, e.digest_date,
                  a.features_json, a.weight_lane
             FROM events e JOIN articles a ON a.id = e.article_id
            WHERE e.ts >= datetime('now', ?)
              AND a.features_json IS NOT NULL AND a.features_json != ''""",
        (f"-{lookback_days} days",),
    ).fetchall()
    ok_days = engaged_days(conn)

    by_article: dict[int, dict] = {}
    for r in rows:
        rec = by_article.setdefault(r["article_id"], {
            "features_json": r["features_json"],
            "weight_lane": r["weight_lane"] or "main",
            "types": defaultdict(float),
            "shown_days": set(),
        })
        rec["types"][r["type"]] = max(rec["types"][r["type"]], r["value"] or 1.0)
        if r["type"] == "impression" and r["digest_date"]:
            rec["shown_days"].add(r["digest_date"])

    out = []
    for aid, rec in by_article.items():
        t = rec["types"]
        acted = bool(t.keys() & set(ACTED))
        if "impression" not in t and not acted:
            continue                       # never shown, no signal to learn from
        # 曝光过、但那天没有任何互动 —— 拿它当负样本就是在教模型
        # 「我那天没读完 = 我不喜欢这些」。丢掉，不训练。
        if not acted and not (rec["shown_days"] & ok_days):
            continue
        label = 0.0
        if t.get("favorite"):
            label = max(label, L["label_favorite"])
        if t.get("click"):
            label = max(label, L["label_click"])
        if t.get("expand"):
            label = max(label, L["label_expand"])
        if t.get("dwell", 0) >= L["dwell_threshold_sec"]:
            label = max(label, L["label_dwell"])
        if t.get("dismiss"):
            label = min(label, L["label_dismiss"])
        label = max(0.0, min(1.0, (label + 1.0) / 2.0)) if label < 0 else label

        try:
            lanes = json.loads(rec["features_json"])
        except Exception:
            continue
        for lane, payload in lanes.items():
            out.append({"id": aid, "lane": lane, "y": label,
                        "x": payload.get("features", {})})
    return out


# ---------------------------------------------------------------------------
# A. dimension weights
# ---------------------------------------------------------------------------

def fit_lane(base: dict, current: dict, samples: list[dict], L: dict) -> dict:
    """One SGD epoch with guard rails. Returns the new weight vector."""
    w = dict(current)
    eta = L["eta"]
    lo_m, hi_m = L["guard_low_mult"], L["guard_high_mult"]

    rows = list(samples)
    random.shuffle(rows)
    for s in rows:
        x = s["x"]
        z = sum(w.get(d, 0.0) * x.get(d, 0.0) for d in DIMS)
        # Scale into logit range: raw scores live in [0,1], which barely moves
        # a sigmoid; without this the model would never learn anything.
        p = sigmoid((z - 0.5) * 8.0)
        err = s["y"] - p
        for d in DIMS:
            w[d] = w.get(d, 0.0) + eta * err * x.get(d, 0.0)

    # Guards. Clamping and renormalising fight each other — a single
    # clamp-then-normalise pass leaves weights outside the band again (the
    # 14-day simulation caught `recency` at 0.0459 against a 0.05 floor). So
    # project onto both constraints alternately until they agree, which they
    # always can: the lower bounds sum to 0.5 and the upper bounds to 2.0, so
    # a total of 1.0 is always reachable.
    def clamp(v: dict) -> dict:
        out = {}
        for d in DIMS:
            b = base.get(d, 0.0)
            # A dimension switched off in this lane stays off — `depth` must
            # never creep into the news lane by gradient pressure.
            out[d] = 0.0 if b == 0 else max(b * lo_m, min(b * hi_m, v.get(d, b)))
        return out

    for _ in range(60):
        w = clamp(w)
        tot = sum(w.values())
        if tot <= 0:
            return clamp(dict(base))
        if abs(tot - 1.0) < 1e-9:
            break
        # Redistribute the excess/deficit only across weights that still have
        # room to move, so clamped ones are not immediately pushed out again.
        w = {d: v / tot for d, v in w.items()}
    w = clamp(w)
    tot = sum(w.values())
    if tot > 0 and abs(tot - 1.0) > 1e-9:
        # Final tiny correction distributed over dimensions with slack.
        slack = {d: (base[d] * hi_m - w[d]) if tot < 1 else (w[d] - base[d] * lo_m)
                 for d in DIMS if base.get(d, 0) > 0}
        pool = sum(v for v in slack.values() if v > 0)
        if pool > 0:
            diff = 1.0 - tot
            for d, s in slack.items():
                if s > 0:
                    w[d] += diff * (s / pool)
    return w


def describe(base: dict, old: dict, new: dict, n: int) -> str:
    """Plain-language note — the user must be able to read why it moved."""
    deltas = sorted(((new[d] - old.get(d, base.get(d, 0))), d) for d in new)
    ups = [(d, v) for v, d in reversed(deltas) if v > 0.004][:2]
    downs = [(d, v) for v, d in deltas if v < -0.004][:2]
    bits = []
    for d, v in ups:
        bits.append(f"{DIMS_ZH.get(d, d)} {old.get(d, 0):.3f}→{new[d]:.3f}")
    for d, v in downs:
        bits.append(f"{DIMS_ZH.get(d, d)} {old.get(d, 0):.3f}→{new[d]:.3f}")
    if not bits:
        return f"基于 {n} 条行为，权重基本未变"
    return f"基于 {n} 条行为：" + "；".join(bits)


def save_weights(conn, lane: str, w: dict, note: str) -> int:
    conn.execute("UPDATE weights SET active=0 WHERE lane=?", (lane,))
    cur = conn.execute(
        "INSERT INTO weights(ts, lane, json, note, active) VALUES (?,?,?,?,1)",
        (db.utcnow(), lane, json.dumps(w, ensure_ascii=False), note))
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------------------
# B. entity affinity
# ---------------------------------------------------------------------------

def update_affinity(conn, lookback_days: int, *, verbose: bool = False) -> int:
    """Full recompute of the Beta posteriors over the lookback window.

    Note this REPLACES alpha/beta rather than accumulating (see the ON CONFLICT
    below) — which is what lets the two guards below actually undo the damage
    already recorded, instead of only stopping new damage.
    """
    L = settings()["learning"]
    w_neg = L.get("impression_negative_weight", 0.25)
    rows = conn.execute(
        """SELECT e.article_id, e.type, e.value, e.digest_date,
                  a.source_key, a.category, a.tags
             FROM events e JOIN articles a ON a.id = e.article_id
            WHERE e.ts >= datetime('now', ?)""",
        (f"-{lookback_days} days",),
    ).fetchall()
    ok_days = engaged_days(conn)

    per: dict[int, dict] = {}
    meta: dict[int, tuple] = {}
    shown: dict[int, set] = {}
    for r in rows:
        per.setdefault(r["article_id"], defaultdict(float))
        per[r["article_id"]][r["type"]] = max(
            per[r["article_id"]][r["type"]], r["value"] or 1.0)
        meta[r["article_id"]] = (r["source_key"], r["category"], r["tags"])
        if r["type"] == "impression" and r["digest_date"]:
            shown.setdefault(r["article_id"], set()).add(r["digest_date"])

    stats: dict[tuple, list] = defaultdict(lambda: [1.0, 1.0])   # Beta(1,1) prior
    n_muted = 0
    for aid, t in per.items():
        src, cat, tags = meta[aid]
        pos = ((2.0 if t.get("favorite") else 0.0)
               + (1.0 if t.get("click") else 0.0)
               + (0.5 if t.get("expand") else 0.0))
        if t.get("dismiss"):
            pos -= 1.0
        # 只有「那天确实读过点什么」的日期，其曝光才算负证据；折算后再入账。
        readable = bool(shown.get(aid, set()) & ok_days)
        if t.get("impression") and pos <= 0 and not readable:
            n_muted += 1
        neg = w_neg if (t.get("impression") and pos <= 0 and readable) else 0.0
        keys = [("source", src or ""), ("category", cat or "")]
        keys += [("tag", x) for x in (tags or "").split(",") if x]
        for k in keys:
            if not k[1]:
                continue
            stats[k][0] += max(0.0, pos)
            stats[k][1] += neg + max(0.0, -pos)

    for (kind, key), (a, b) in stats.items():
        conn.execute(
            """INSERT INTO affinity(kind,key,alpha,beta,updated) VALUES (?,?,?,?,?)
               ON CONFLICT(kind,key) DO UPDATE SET alpha=excluded.alpha,
                   beta=excluded.beta, updated=excluded.updated""",
            (kind, key, a, b, db.utcnow()))
    conn.commit()
    if verbose and n_muted:
        print(f"   忽略 {n_muted} 条「曝光了但那天没有任何互动」的负证据"
              f"（有互动的日期：{len(ok_days)} 天）")
    return len(stats)


# Synthetic impressions are worth a quarter of a real one. A digest row proves
# the item was PUT in front of the user, not that they looked at it — impression
# tracking (IntersectionObserver) only started later. Weighting them at 1.0
# would let backfilled history outvote every real click for weeks.
# Same number, same reason as `learning.impression_negative_weight`, which the
# live path now uses; read from settings so the two can never drift apart.
SEED_IMPRESSION_WEIGHT = settings()["learning"].get(
    "impression_negative_weight", 0.25)


def seed_from_digests(conn, *, verbose: bool = False) -> dict:
    """Cold-start the affinity table from what has actually been published.

    Without this the source dimension is dead weight: `score.py:article_affinity`
    already reads `('source', key)` with source_w=0.5, but an empty affinity
    table makes that term identically zero, so 信源 contributes nothing to
    preference learning until enough clicks accumulate — which for a
    once-a-day product is weeks.

    Seeding uses the two things we genuinely know for every past digest row:
    it was shown (weak negative evidence), and whether it drew a click,
    favourite or dismissal (strong signal, from `events`).
    """
    rows = conn.execute(
        """SELECT g.article_id, g.date, a.source_key, a.category, a.tags
             FROM digests g JOIN articles a ON a.id = g.article_id""").fetchall()
    ev = defaultdict(dict)
    for r in conn.execute(
        "SELECT article_id, type, value FROM events "
        "WHERE type IN ('click','favorite','dismiss','dwell')"
    ):
        ev[r["article_id"]][r["type"]] = r["value"] or 1.0

    # A day the user never engaged with is a day we cannot read. Counting its
    # rows as "shown and ignored" is what dragged 虎嗅 to 0.038 on the first
    # attempt — the source we show MOST became the one the model liked LEAST,
    # purely because no click had ever been recorded anywhere. Only days with
    # at least one real interaction contribute negative evidence.
    observed = {r["date"] for r in conn.execute(
        """SELECT DISTINCT g.date FROM digests g
             JOIN events e ON e.article_id = g.article_id
            WHERE e.type IN ('click','favorite','dismiss','dwell')""")}

    stats: dict[tuple, list] = defaultdict(lambda: [1.0, 1.0])
    n_shown = n_pos = 0
    for r in rows:
        if r["date"] not in observed:
            continue
        t = ev.get(r["article_id"], {})
        pos = (2.0 if t.get("favorite") else 0.0) + (1.0 if t.get("click") else 0.0)
        if t.get("dismiss"):
            pos -= 1.0
        n_shown += 1
        n_pos += 1 if pos > 0 else 0
        keys = [("source", r["source_key"] or ""),
                ("category", r["category"] or "")]
        keys += [("tag", x) for x in (r["tags"] or "").split(",") if x]
        for k in keys:
            if not k[1]:
                continue
            if pos > 0:
                stats[k][0] += pos
            else:
                stats[k][1] += SEED_IMPRESSION_WEIGHT

    # Merge, never clobber: real events recorded by update_affinity outrank a
    # backfill, so seeded evidence is added to whatever is already there.
    for (kind, key), (a, b) in stats.items():
        conn.execute(
            """INSERT INTO affinity(kind,key,alpha,beta,updated) VALUES (?,?,?,?,?)
               ON CONFLICT(kind,key) DO UPDATE SET
                   alpha = affinity.alpha + excluded.alpha - 1.0,
                   beta  = affinity.beta  + excluded.beta  - 1.0,
                   updated = excluded.updated""",
            (kind, key, a, b, db.utcnow()))
    conn.commit()

    n_src = sum(1 for k in stats if k[0] == "source")
    n_skipped = len(rows) - n_shown
    if verbose:
        for (kind, key), (a, b) in sorted(
                stats.items(), key=lambda kv: -kv[1][0] / (kv[1][0] + kv[1][1])):
            if kind == "source":
                print(f"    {key:<22} α={a:.2f} β={b:.2f} "
                      f"mean={a / (a + b):.3f}")
    return {"digest_rows": n_shown, "with_signal": n_pos, "sources": n_src,
            "keys": len(stats), "skipped_unobserved": n_skipped,
            "observed_days": len(observed)}


def source_affinity(conn, limit: int = 5) -> dict:
    """Top / bottom sources by posterior mean, for the /weights panel."""
    rows = [{"key": r["key"], "alpha": r["alpha"], "beta": r["beta"],
             "mean": r["alpha"] / (r["alpha"] + r["beta"]),
             "n": r["alpha"] + r["beta"] - 2.0}
            for r in conn.execute(
                "SELECT key, alpha, beta FROM affinity WHERE kind='source'")]
    rows.sort(key=lambda x: -x["mean"])
    return {"total": len(rows), "top": rows[:limit], "bottom": rows[-limit:][::-1]}


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

def days_since_last_fit(conn) -> float | None:
    """How long ago the dimension weights were last refit. None = never."""
    row = conn.execute("SELECT MAX(ts) t FROM weights").fetchone()
    raw = row["t"] if row else None
    if not raw:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            ts = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0
    return None


def run(conn, *, verbose: bool = False, force: bool = False) -> int:
    cfg = settings()
    L = cfg["learning"]
    samples = gather(conn, L["lookback_days"])
    # 亲和度每天刷新：它是后验，累积正是它的用途，而且是全量重算，
    # 所以上面两道闸一上线就能把已经记歪的账重新算对。
    n_aff = update_affinity(conn, L["lookback_days"], verbose=True)

    n_signal = conn.execute(
        "SELECT COUNT(*) c FROM events WHERE type IN ('click','favorite','expand')"
    ).fetchone()["c"]

    if n_signal < L["min_events_to_update"] and not force:
        print(f"点开原文/收藏/展开摘抄共 {n_signal} 次，"
              f"未达 {L['min_events_to_update']} 次门槛："
              f"继续使用基线权重（亲和度已更新 {n_aff} 项）")
        return 0

    # 维度权重不天天重拟。少数几天的行为不足以代表偏好，天天重拟等于让
    # 「今天没心情读」直接改写排序规则。--force 可以越过它。
    interval = L.get("weight_update_interval_days", 7)
    since = days_since_last_fit(conn)
    if since is not None and since < interval and not force:
        print(f"距上次重拟维度权重 {since:.1f} 天，未到 {interval} 天周期："
              f"沿用现有权重（亲和度已更新 {n_aff} 项）。"
              f"要立即重拟加 --force。")
        return 0

    updated = 0
    for lane in ("main", "news", "evergreen"):
        rows = [s for s in samples if s["lane"] == lane]
        if len(rows) < 10:
            continue
        base = cfg["weights_base"][lane]
        cur = conn.execute(
            "SELECT json FROM weights WHERE lane=? AND active=1 "
            "ORDER BY version DESC LIMIT 1", (lane,)).fetchone()
        old = json.loads(cur["json"]) if cur else dict(base)
        new = fit_lane(base, old, rows, L)
        note = describe(base, old, new, len(rows))
        v = save_weights(conn, lane, new, note)
        updated += 1
        print(f"  {LANE_ZH[lane]} lane → v{v}：{note}")
    print(f"权重更新 {updated} 个 lane · 亲和度 {n_aff} 项")
    return updated


def rollback(conn, version: int) -> int:
    row = conn.execute("SELECT lane, note FROM weights WHERE version=?",
                       (version,)).fetchone()
    if not row:
        print(f"没有版本 v{version}")
        return 1
    conn.execute("UPDATE weights SET active=0 WHERE lane=?", (row["lane"],))
    conn.execute("UPDATE weights SET active=1 WHERE version=?", (version,))
    conn.commit()
    print(f"已回滚 {LANE_ZH.get(row['lane'], row['lane'])} lane 到 v{version}"
          f"：{row['note']}")
    return 0


# ---------------------------------------------------------------------------
# simulation — the pre-flight convergence check the plan requires
# ---------------------------------------------------------------------------

def simulate(days: int = 14, seed: int = 7) -> int:
    """Synthetic user with a fixed hidden taste; check the learner converges
    toward it, stays inside the guard rails, and never lets one dimension eat
    the whole vector."""
    rnd = random.Random(seed)
    cfg = settings()
    L = cfg["learning"]
    base = cfg["weights_base"]["main"]
    # Hidden preference: this user loves depth and PM relevance, ignores recency.
    truth = {d: 0.0 for d in DIMS}
    truth.update({"depth": 0.45, "pm_relevance": 0.35, "source_authority": 0.20})

    w = dict(base)
    print(f"模拟 {days} 天 · 隐藏偏好：深度 0.45 / PM相关 0.35 / 信源 0.20")
    print(f"{'天':>3} {'depth':>7} {'pm_rel':>7} {'recency':>8} {'popul':>7} "
          f"{'Σw':>6} {'越界':>5}")

    history = []
    for day in range(1, days + 1):
        samples = []
        for _ in range(32):
            x = {d: rnd.random() for d in DIMS}
            p = sum(truth[d] * x[d] for d in DIMS)
            y = 1.0 if rnd.random() < p else 0.0
            samples.append({"x": x, "y": y, "lane": "main", "id": 0})
        w = fit_lane(base, w, samples, L)
        history.append(dict(w))
        out_of_band = sum(
            1 for d in DIMS
            if base[d] > 0 and not (base[d] * L["guard_low_mult"] - 1e-9 <= w[d]
                                    <= base[d] * L["guard_high_mult"] + 1e-9))
        print(f"{day:>3} {w['depth']:>7.4f} {w['pm_relevance']:>7.4f} "
              f"{w['recency']:>8.4f} {w['popularity']:>7.4f} "
              f"{sum(w.values()):>6.3f} {out_of_band:>5}")

    print("\n验收：")
    ok_sum = abs(sum(w.values()) - 1.0) < 1e-6
    print(f"  {'✅' if ok_sum else '❌'} 权重和恒为 1.0（{sum(w.values()):.6f}）")
    ok_band = all(base[d] * L["guard_low_mult"] - 1e-9 <= w[d]
                  <= base[d] * L["guard_high_mult"] + 1e-9
                  for d in DIMS if base[d] > 0)
    print(f"  {'✅' if ok_band else '❌'} 全部维度始终落在 [0.5x, 2.0x] 护栏内")
    top = max(w, key=w.get)
    print(f"  {'✅' if w[top] < 0.5 else '❌'} 无单维吞噬（最大维 {DIMS_ZH.get(top,top)}"
          f" = {w[top]:.3f} < 0.5）")
    # Compare the *group* the synthetic user cares about against the rest.
    # Checking one dimension's absolute value is meaningless once another hits
    # its ceiling, because renormalisation then shuffles the remainder.
    liked = [d for d in DIMS if truth[d] > 0]
    other = [d for d in DIMS if truth[d] == 0 and base.get(d, 0) > 0]
    liked_growth = sum(w[d] / base[d] for d in liked) / len(liked)
    other_growth = (sum(w[d] / base[d] for d in other) / len(other)) if other else 1.0
    moved_right = liked_growth > other_growth * 1.2
    print(f"  {'✅' if moved_right else '❌'} 偏好维度相对增长 "
          f"{liked_growth:.2f}x vs 非偏好 {other_growth:.2f}x"
          f"（深度 {base['depth']:.3f}→{w['depth']:.3f}"
          f"{'（已达 2.0x 上限）' if abs(w['depth'] - base['depth']*2) < 1e-6 else ''}）")
    drift = sum(abs(history[-1][d] - history[-2][d]) for d in DIMS)
    print(f"  {'✅' if drift < 0.02 else '🟡'} 末日变化量 {drift:.4f}（趋于收敛）")
    return 0 if (ok_sum and ok_band and moved_right) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 偏好学习")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略最小事件数门槛")
    ap.add_argument("--simulate", action="store_true")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--rollback", type=int)
    ap.add_argument("--seed-from-digests", action="store_true",
                    help="用历史简报曝光冷启动亲和度（信源/领域/标签）")
    ap.add_argument("--show-sources", action="store_true",
                    help="打印信源亲和度 Top5 / Bottom5")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    if a.simulate:
        return simulate(a.days)

    conn = db.connect()
    db.init(conn)
    if a.rollback:
        return rollback(conn, a.rollback)
    if a.seed_from_digests:
        s = seed_from_digests(conn, verbose=a.verbose)
        print(f"冷启动亲和度：{s['observed_days']} 个有互动的日期 · "
              f"读入 {s['digest_rows']} 条简报（其中 {s['with_signal']} 条被点击/收藏）"
              f"→ 信源 {s['sources']} 个 · 全部维度 {s['keys']} 项")
        if s["skipped_unobserved"]:
            print(f"   跳过 {s['skipped_unobserved']} 条：所在日期没有任何互动记录，"
                  f"「展示了没点」在那种日子里不构成负证据")
    if a.show_sources:
        d = source_affinity(conn)
        print(f"信源亲和度（共 {d['total']} 个）")
        print("  ↑ Top5")
        for r in d["top"]:
            print(f"    {r['key']:<22} {r['mean']:.3f}  (证据 {r['n']:.1f})")
        print("  ↓ Bottom5")
        for r in d["bottom"]:
            print(f"    {r['key']:<22} {r['mean']:.3f}  (证据 {r['n']:.1f})")
    if a.run:
        run(conn, verbose=a.verbose, force=a.force)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
