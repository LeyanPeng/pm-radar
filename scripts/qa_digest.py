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


BODY_MIN = 400
WECHAT_MIN, AIHOT_MIN = 40, 60


def check_bodies(conn, _date: str) -> tuple[bool, list[str]]:
    """Do the 精品 sources actually hold the ORIGINAL article, or a summary?

    This is the root cause of the whole selection bias: a row storing aihot's
    60-150 character summary scores near zero on `depth` and loses every
    ranking to a full-text article, so 公众号 pieces never reached the digest.
    """
    groups = [
        ("公众号", "source LIKE '公众号：%'", WECHAT_MIN),
        ("aihot 精选(7天内)",
         "source_key='aihot_selected' AND published_at >= datetime('now','-7 days')",
         AIHOT_MIN),
    ]
    out, ok = [], True
    for label, where, floor in groups:
        total = conn.execute(
            f"SELECT COUNT(*) c FROM articles WHERE {where}").fetchone()["c"]
        withb = conn.execute(
            f"SELECT COUNT(*) c FROM articles WHERE {where} "
            f"AND LENGTH(body_text) > {BODY_MIN}").fetchone()["c"]
        good = withb >= floor
        ok = ok and good
        out.append(f"   {OK if good else BAD} {label}_有正文={withb}/{total} "
                   f"（要求 ≥{floor}）")
        for r in conn.execute(
            f"SELECT url_canonical, LENGTH(body_text) bl, substr(title,1,32) t "
            f"FROM articles WHERE {where} AND "
            f"(body_text IS NULL OR LENGTH(body_text) <= {BODY_MIN}) "
            f"ORDER BY published_at DESC LIMIT 8"
        ):
            out.append(f"       缺正文({r['bl'] or 0}字) {r['t']}  {r['url_canonical'][:56]}")

    # X/Twitter cannot be fetched from this environment at all — call it out so
    # a shortfall is never mistaken for a broken extractor.
    nx = conn.execute(
        "SELECT COUNT(*) c FROM articles WHERE source_key='aihot_selected' "
        "AND published_at >= datetime('now','-7 days') "
        "AND (url_canonical LIKE '%//x.com/%' OR url_canonical LIKE '%//twitter.com/%')"
    ).fetchone()["c"]
    out.append(f"   其中 x.com/twitter {nx} 条：需要登录态，静态层取不到正文")
    return ok, out


def check_mustinclude(conn, date: str) -> tuple[bool, list[str]]:
    """精品直通：公众号主文与当日新增 aihot 精选必须进得去。

    合法的落选理由只有两个——命中广告，或与已选条目重复。其余都算失败。
    """
    import score

    rows = conn.execute(
        """SELECT id, source, source_key, title, is_ad, published_at, cluster_id,
                  LENGTH(body_text) bl
             FROM articles
            WHERE published_at >= datetime('now','-7 days')
              AND (source LIKE '公众号：%' OR source_key='aihot_selected')"""
    ).fetchall()
    in_digest = {r["article_id"] for r in conn.execute(
        "SELECT article_id FROM digests WHERE date=?", (date,))}
    ever = {r["article_id"] for r in conn.execute(
        "SELECT article_id FROM published")}

    # 一天只有 12+20 个位置，aihot 精选池却是 7 天窗口上百条 —— 排队是设计，
    # 不是漏掉。所以只判两件事：
    #   ① 公众号当日主文必须 100% 进（硬指标，它一天只有一篇）
    #   ② 简报里不许出现「非直通条目占着位子、同 lane 的直通条目还在排队」
    lanes = {r["id"]: r["lane"] for r in conn.execute("SELECT id, lane FROM articles")}
    dig = list(conn.execute(
        """SELECT g.module, a.id, a.lane, a.source, a.source_key, a.title
             FROM digests g JOIN articles a ON a.id=g.article_id
            WHERE g.date=?""", (date,)))
    is_must = lambda r: bool(score.wechat_account({"source": r["source"]})) or \
        r["source_key"] == "aihot_selected"

    wechat_missed, queued, excused = [], [], []
    seen_acct = set()
    for r in sorted(rows, key=lambda x: (x["published_at"] or ""), reverse=True):
        acct = score.wechat_account({"source": r["source"]})
        if acct:
            if acct in seen_acct:
                continue                       # 一个号只认一篇当日主文
            # 已进过的直接算满足；否则这篇就是该号今天的代表，必须有交代。
            # 不能只看「最新一篇」——它可能昨天就用过了，那样下面这段永远走不到。
            if r["id"] in in_digest or r["id"] in ever:
                seen_acct.add(acct)
                continue
            seen_acct.add(acct)
            (excused if r["is_ad"] else wechat_missed).append(
                (f"{acct} 公众号主文", r["title"],
                 "广告" if r["is_ad"] else f"未进（正文 {r['bl'] or 0} 字）"))
        elif r["id"] not in in_digest and r["id"] not in ever:
            if r["is_ad"]:
                excused.append(("aihot 精选", r["title"], "广告"))
            else:
                queued.append((lanes.get(r["id"], "ai"), r["title"]))

    # 两种让位都算失败：
    #   ① 位置给了非直通条目，而同 lane 的直通还在排队
    #   ② 位置干脆空着，而同 lane 的直通还在排队
    q = settings()["quota"]
    cap = {("insight", "ai"): q["insight_ai"], ("insight", "biz"): q["insight_biz"],
           ("news", "ai"): q["news_ai"], ("news", "biz"): q["news_biz"]}
    yielded = []
    for mod in ("insight", "news"):
        for ln in ("ai", "biz"):
            waiting = [x for x in queued if x[0] == ln]
            if not waiting:
                continue
            here = [r for r in dig if r["module"] == mod and r["lane"] == ln]
            filler = [r for r in here if not is_must(r)]
            if filler:
                yielded.append((mod, ln, len(waiting), f"给了 {len(filler)} 个"
                                f"非直通位，例如「{(filler[0]['title'] or '')[:28]}」"))
            short = cap[(mod, ln)] - len(here)
            if short > 0:
                yielded.append((mod, ln, len(waiting),
                                f"还空着 {short} 个位子（{len(here)}/{cap[(mod, ln)]}）"))

    ok = not wechat_missed and not yielded
    out = [f"   公众号主文漏掉={len(wechat_missed)} · aihot 排队中={len(queued)}"
           f" · 广告免除={len(excused)} · 让位给非直通={len(yielded)}"]
    for label, t, why in wechat_missed[:6]:
        out.append(f"   {BAD} {label}｜{(t or '')[:38]} — {why}")
    for mod, ln, nw, detail in yielded[:6]:
        out.append(f"   {BAD} {mod}/{ln}: 还有 {nw} 条直通在排队，却{detail}")
    for label, t, why in excused[:4]:
        out.append(f"   {WARN}{label}｜{(t or '')[:38]} — {why}（合法）")
    if queued:
        out.append(f"   排队中的前 3 条（次日仍算新增，直到进过一次）：")
        for _ln, t in queued[:3]:
            out.append(f"       {(t or '')[:52]}")
    return ok, out


def check_genre(conn, date: str) -> tuple[bool, list[str]]:
    """体裁按内容判，不按篇幅。聚合稿/快讯不许进洞见，深度讨论不许当新闻。"""
    import score

    rows = rows_for(conn, date)
    out, bad = [], []
    for r in rows:
        rec = {"title": r["title"], "url_canonical": r["url_canonical"],
               "raw_summary": r["raw_summary"] or "", "body_text": r["body_text"] or ""}
        g, why = score.genre_of(rec)
        mod = "洞见" if r["module"] == "insight" else "新闻"
        want = "essay" if r["module"] == "insight" else "news"
        flag = OK if g == want else BAD
        if g != want:
            bad.append((mod, r["title"], g, why))
        out.append(f"   {flag} [{mod}] {(r['title'] or '')[:34]} → {g}｜{why[:44]}")

    hard = [b for b in bad if b[0] == "洞见"]
    out.insert(0, f"   洞见里体裁不符={len(hard)}（新闻里出现深度长文只记不判）")
    return not hard, out


def check_topics(conn, date: str) -> tuple[bool, list[str]]:
    """非 AI 只留互联网/科技/快消/电商/内容娱乐/商业方法论；金融投资生活房价 0 条。"""
    import score

    cfg = settings()["quota"]
    rows = rows_for(conn, date)
    ins = [r for r in rows if r["module"] == "insight"]
    news = [r for r in rows if r["module"] == "news"]
    lanes = {r["id"]: r["lane"] for r in conn.execute("SELECT id, lane FROM articles")}

    def as_rec(r):
        # source_key matters: biz_topic admits 窄口径科技媒体 on the strength of
        # the outlet alone. Dropping it here would make the check disagree with
        # the gate it is supposed to be checking.
        return {"title": r["title"], "raw_summary": r["raw_summary"] or "",
                "body_text": r["body_text"] or "", "source_key": r["source_key"]}

    def split(items):
        a = sum(1 for r in items if lanes.get(r["id"]) == "ai")
        return a, len(items) - a

    ia, ib = split(ins)
    na, nb = split(news)
    deny = []
    for r in rows:
        if lanes.get(r["id"]) == "ai":
            continue
        ok, why = score.biz_topic(as_rec(r))
        if not ok:
            deny.append((r["module"], r["title"], why))

    tgt_a, tgt_b = cfg["insight_ai"], cfg["insight_biz"]
    ratio_ok = abs(ia - tgt_a) <= 1 and abs(ib - tgt_b) <= 1
    news_ok = abs(na - cfg["news_ai"]) <= 2 and abs(nb - cfg["news_biz"]) <= 2
    out = [
        f"   {OK if ratio_ok else BAD} 洞见 AI:非AI = {ia}:{ib}（目标 {tgt_a}:{tgt_b}±1）",
        f"   {OK if news_ok else BAD} 新闻 AI:非AI = {na}:{nb}（目标 "
        f"{cfg['news_ai']}:{cfg['news_biz']}±2）",
        f"   {OK if not deny else BAD} 简报里命中禁区的非 AI 条目={len(deny)}",
    ]
    for m, t, why in deny[:8]:
        out.append(f"   {BAD} [{'洞见' if m == 'insight' else '新闻'}] "
                   f"{(t or '')[:34]} — {why}")
    for r in rows:
        if lanes.get(r["id"]) == "ai":
            continue
        ok, why = score.biz_topic(as_rec(r))
        if ok:
            out.append(f"   · 非AI [{(r['title'] or '')[:30]}] → {why[:52]}")
    return ratio_ok and news_ok and not deny, out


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
    "bodies": ("精品有没有原文", check_bodies),
    "mustinclude": ("精品直通", check_mustinclude),
    "genre": ("体裁按内容分", check_genre),
    "topics": ("配额与题材", check_topics),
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
