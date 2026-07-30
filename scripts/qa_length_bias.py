# -*- coding: utf-8 -*-
"""Acceptance test: is `depth` decided by word count?

The user's requirement was explicit — surface length must not be what decides
depth. This reports:
  * Pearson r between log(word_count) and quality across the corpus
  * mean quality per length bucket (a flat profile is the goal)
  * the strongest within-bucket separations, i.e. proof the metric still
    discriminates when length is held roughly constant

Run:  python scripts/qa_length_bias.py
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict

import _bootstrap  # noqa: F401

import db

BUCKETS = [(0, 600, "<600"), (600, 1200, "600-1.2k"), (1200, 2500, "1.2-2.5k"),
           (2500, 5000, "2.5-5k"), (5000, 10 ** 9, ">5k")]


def bucket_of(w: int) -> str:
    for lo, hi, name in BUCKETS:
        if lo <= w < hi:
            return name
    return ">5k"


def main() -> int:
    conn = db.connect()
    rows = conn.execute(
        """SELECT id, title, source, word_count wc, quality_json q
             FROM articles
            WHERE quality_json IS NOT NULL AND quality_json != ''
              AND word_count > 150"""
    ).fetchall()
    if len(rows) < 30:
        print("语料不足，先跑 collect.py 与 textquality.py --run")
        return 1

    data = []
    for r in rows:
        d = json.loads(r["q"])
        data.append((r["wc"], d["quality"], r["title"], r["source"]))

    xs = [math.log(w) for w, _q, _t, _s in data]
    ys = [q for _w, q, _t, _s in data]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    vy = math.sqrt(sum((y - my) ** 2 for y in ys))
    r = cov / (vx * vy) if vx and vy else 0.0

    print(f"样本 {n} 篇")
    print(f"\nPearson r(log 字数, quality) = {r:+.4f}")
    verdict = ("✅ 字数几乎不决定深度" if abs(r) < 0.30 else
               "🟡 仍有中等长度依赖（部分是真实的：短文确实展不开论证）"
               if abs(r) < 0.50 else "❌ 长度依赖过强，需要继续调子权重")
    print(f"   {verdict}")

    print("\n按长度分桶的平均质量（越平坦越好）:")
    per = defaultdict(list)
    for w, q, _t, _s in data:
        per[bucket_of(w)].append(q)
    for _lo, _hi, name in BUCKETS:
        v = per.get(name)
        if v:
            print(f"  {name:>10}  n={len(v):>4}  均值 {sum(v)/len(v):.4f}  "
                  f"范围 {min(v):.3f}~{max(v):.3f}")

    print("\n同长度桶内的区分度（证明长度不变时仍能分出高低）:")
    for _lo, _hi, name in BUCKETS:
        v = [(q, t, s) for w, q, t, s in data if bucket_of(w) == name]
        if len(v) < 6:
            continue
        v.sort(reverse=True)
        spread = v[0][0] - v[-1][0]
        print(f"  {name:>10}  跨度 {spread:.3f}")
        print(f"      最高 {v[0][0]:.3f}  {v[0][1][:46]} — {v[0][2][:20]}")
        print(f"      最低 {v[-1][0]:.3f}  {v[-1][1][:46]} — {v[-1][2][:20]}")

    print("\n关键反例检查（短而深 应当 > 长而浅）:")
    long_shallow = sorted([d for d in data if d[0] > 4000], key=lambda x: x[1])[:1]
    short_deep = sorted([d for d in data if d[0] < 2500],
                        key=lambda x: -x[1])[:1]
    if long_shallow and short_deep:
        lw, lq, lt, ls = long_shallow[0]
        sw, sq, st, ss = short_deep[0]
        ok = sq > lq
        print(f"  短而深: {sq:.3f} [{sw}词] {st[:44]} — {ss[:18]}")
        print(f"  长而浅: {lq:.3f} [{lw}词] {lt[:44]} — {ls[:18]}")
        print(f"  {'✅ 通过' if ok else '❌ 失败'}：短文以 {sw/lw:.2f}x 的字数拿到 "
              f"{sq/lq:.2f}x 的质量分")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
