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


FRESH_BODY_FLOOR = 0.80


def check_fresh_bodies(conn, _date: str) -> tuple[bool, list[str]]:
    """前一日新采的条目，在打分之前有没有拿到原文。

    这条比 --check-bodies 更能防回归：后者看的是历史存量（我手工补过），
    前者看的是「昨天新来的东西今天有没有被 bodies 阶段处理到」。
    bodies 阶段一旦掉出流水线或跑到 quality 后面，这里立刻变红。
    """
    rows = conn.execute(
        """SELECT source_key, url_canonical, LENGTH(body_text) bl,
                  substr(title,1,34) t
             FROM articles
            WHERE published_at >= datetime('now','-2 days')
              AND published_at IS NOT NULL""").fetchall()
    # 三类不计入分母——它们不是流水线漏抓，是本来就没有正文可抓：
    #   x.com   静态层需要登录态，只回外壳
    #   微信长链 /s?__biz= 普通 HTTP 只回 17KB 空壳，要浏览器
    #   快讯类   36氪 newsflashes / 鸟哥笔记 bulletindetail 原文就是一两句话
    x = [r for r in rows if "//x.com/" in (r["url_canonical"] or "")
         or "//twitter.com/" in (r["url_canonical"] or "")]
    wx = [r for r in rows if "mp.weixin.qq.com/s?" in (r["url_canonical"] or "")]
    flash = [r for r in rows if "/newsflashes/" in (r["url_canonical"] or "")
             or "/bulletindetail/" in (r["url_canonical"] or "")]
    skip = {id(r) for r in x} | {id(r) for r in wx} | {id(r) for r in flash}
    core = [r for r in rows if id(r) not in skip]
    withb = sum(1 for r in core if (r["bl"] or 0) > BODY_MIN)
    rate = withb / len(core) if core else 1.0
    ok = rate >= FRESH_BODY_FLOOR

    out = [f"   {OK if ok else BAD} 前一日新采条目有原文={withb}/{len(core)} "
           f"({rate:.0%}，要求 ≥{FRESH_BODY_FLOOR:.0%})",
           f"   另计（本就无正文可抓）：x.com {len(x)} 条 · 微信长链 {len(wx)} 条"
           f"（见 wechat_inbox.py --list-cdp）· 快讯 {len(flash)} 条"]
    if not ok:
        from collections import Counter
        miss = Counter(r["source_key"] for r in core if (r["bl"] or 0) <= BODY_MIN)
        out.append("   缺正文最多的源：")
        for k, v in miss.most_common(6):
            out.append(f"       {k}: {v} 条")
        out.append("   ⚠️  最可能的原因：daily.py 的 bodies 阶段没跑，"
                   "或者被排到了 quality 后面")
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
        elif r["source_key"] != "aihot_selected":
            # 非白名单公众号（火山引擎、百度智能云…）只是普通候选，不是直通位。
            # 用户点名的直通只有卡兹克/虎嗅/36氪/鸟哥笔记 + aihot 精选。
            continue
        elif r["id"] not in in_digest and r["id"] not in ever:
            if r["is_ad"]:
                excused.append(("aihot 精选", r["title"], "广告"))
            else:
                # 判据必须和 score.allocate 里的 must_essay 完全一致：
                # 洞见位要求「essay 体裁 + 有原文」。排队里绝大多数是 x.com 的
                # 无正文条目或发布公告体，它们只能进新闻——算成"在等洞见位"
                # 会误报让位（实测误报 18 条）。
                # 时效闸门也要用同一套判据：SQL 的 datetime('now','-7 days') 和
                # score.time_bucket 在第 7 天边界上会给出不同答案，导致检查以为
                # 有条目在排队、分配器却早就把它当"超出一周"剔掉了。
                dt = score.parse_dt(r["published_at"])
                age = ((datetime.now(timezone.utc) - dt).total_seconds() / 86400
                       if dt else None)
                if not score.time_bucket(age, settings())[0]:
                    continue
                full = conn.execute(
                    "SELECT title, url_canonical, raw_summary, body_text, source_key, "
                    "       lane FROM articles WHERE id=?", (r["id"],)).fetchone()
                # 题材闸也要照抄 allocate。直通只是免掉九维排序，**不免硬门**：
                # 《宇树科技科创板发行价定为 150.8 元/股》是 aihot 精选没错，
                # 但 biz_topic 判它是财经题材，分配器根本没让它进候选池。
                # 检查这边不跟着判，就会把它算成"在排队"，然后指控分配器让位——
                # 一条本来就该被剔掉的条目，逼着人去修一个不存在的 bug。
                if full["lane"] == "biz" and not score.biz_topic(dict(full))[0]:
                    continue
                if score.generic_page(dict(full)):
                    continue
                g, _ = score.genre_of(dict(full))
                elig = ("insight" if (r["bl"] or 0) > BODY_MIN and g == "essay"
                        else "news")
                queued.append((lanes.get(r["id"], "ai"), r["title"], elig))

    # 三个必收号里，公众号渠道没给出主文的（微信限频时是常态），
    # 官网渠道的替补必须顶上。判据跟 score.allocate 的替补分支一致：
    # 只要当天有该号的官网长文可选，简报里就必须出现它的一篇。
    dig_accts = {score.wechat_account(dict(r)) or score.site_account(dict(r))
                 for r in dig}
    for acct in score.MUST_ACCOUNTS:
        if acct in seen_acct or acct in dig_accts:
            continue
        keys = [k for k, v in score.SITE_KEYS.items() if v == acct]
        if not keys:
            continue          # 卡兹克只有公众号一条渠道，没有官网替补可言
        avail = conn.execute(
            "SELECT COUNT(*) c FROM articles WHERE source_key IN (%s) "
            "  AND LENGTH(COALESCE(body_text,'')) > ? "
            "  AND published_at >= datetime('now','-2 days')"
            % ",".join("?" * len(keys)), (*keys, BODY_MIN)).fetchone()["c"]
        if avail:
            wechat_missed.append(
                (f"{acct} 当日主文", f"（官网渠道当天有 {avail} 篇可选）",
                 "公众号和官网两条渠道都没进简报"))

    # 两种让位都算失败：
    #   ① 位置给了非直通条目，而同 lane 的直通还在排队
    #   ② 位置干脆空着，而同 lane 的直通还在排队
    q = settings()["quota"]
    cap = {("insight", "ai"): q["insight_ai"], ("insight", "biz"): q["insight_biz"],
           ("news", "ai"): q["news_ai"], ("news", "biz"): q["news_biz"]}
    yielded = []
    for mod in ("insight", "news"):
        for ln in ("ai", "biz"):
            # 只有「进得了这个模块」的排队条目才构成让位
            waiting = [x for x in queued if x[0] == ln
                       and (mod == "news" or x[2] == "insight")]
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
        for _ln, t, _e in queued[:3]:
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

    # 配额没填满有两种原因，只有一种算失败：
    #   逻辑错  —— 池子里还有合格候选却没选进来
    #   供给不足 —— 池子真的空了（题材白名单收紧后商业长文一天只有个位数）
    # 拍板定的是宁缺勿滥，所以后者只报不判；但必须证明确实一条不剩，
    # 否则"填不满"就成了掩盖 bug 的万能借口。
    import score as _s

    def _left(lane_want: str) -> int:
        used = {r["id"] for r in rows}
        n = 0
        for r in conn.execute(
            "SELECT id, title, url_canonical, raw_summary, body_text, source_key,"
            "       lane, published_at, is_ad, status FROM articles "
            " WHERE status IN ('new','scored') AND lane=? AND is_ad=0", (lane_want,)
        ):
            if r["id"] in used:
                continue
            dt = _s.parse_dt(r["published_at"])
            age = ((datetime.now(timezone.utc) - dt).total_seconds() / 86400
                   if dt else None)
            if not _s.time_bucket(age, settings())[0]:
                continue
            if _s.generic_page(dict(r)):
                continue
            if lane_want == "biz" and not _s.biz_topic(dict(r))[0]:
                continue
            n += 1
        return n

    tgt_a, tgt_b = cfg["insight_ai"], cfg["insight_biz"]
    left_biz = _left("biz") if (ib < tgt_a or nb < cfg["news_biz"]) else 0
    ratio_ok = (abs(ia - tgt_a) <= 1
                and (abs(ib - tgt_b) <= 1 or left_biz == 0))
    news_ok = (abs(na - cfg["news_ai"]) <= 2
               and (abs(nb - cfg["news_biz"]) <= 2 or left_biz == 0))
    out = [
        f"   {OK if ratio_ok else BAD} 洞见 AI:非AI = {ia}:{ib}（目标 {tgt_a}:{tgt_b}±1）"
        + (f"　—— 非AI 差 {tgt_b - ib} 篇，池子里已无合格候选，按拍板留空"
           if ib < tgt_b - 1 and left_biz == 0 else ""),
        f"   {OK if news_ok else BAD} 新闻 AI:非AI = {na}:{nb}（目标 "
        f"{cfg['news_ai']}:{cfg['news_biz']}±2）"
        + (f"　—— 非AI 差 {cfg['news_biz'] - nb} 条，池子里已无合格候选"
           if nb < cfg["news_biz"] - 2 and left_biz == 0 else ""),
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


def check_cluster(conn, _date: str) -> tuple[bool, list[str]]:
    """事件聚类有没有真的接上打分。

    只有一条是硬指标：**corroboration 非零覆盖率 ≥90%**。
    改造前是 17/2315 = 0.7%——「几家在报道」这条最强的重要度信号 99% 的时间
    返回 0，所有排序都建立在一个常数 0 上。这条掉下去，说明 cluster 阶段
    没跑、或者被排到了 score 之后。

    另外两条只报数不判定，留给人看聚类是不是过度合并了：
    最大事件的篇数、跨天数。一个 300 篇跨 26 天的事件一定是错的。
    """
    import json
    out: list[str] = []
    tot = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE published_at >= "
        "datetime('now','-7 day')").fetchone()[0]
    if not tot:
        return True, ["  近 7 天无文章，跳过"]

    src = {}
    for r in conn.execute("SELECT member_ids, n_sources FROM story_events"):
        try:
            for aid in json.loads(r["member_ids"] or "[]"):
                src[aid] = r["n_sources"] or 1
        except (TypeError, ValueError):
            continue
    have = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE published_at >= datetime('now','-7 day')"
        "  AND (id IN (SELECT value FROM json_each(?)) "
        "       OR (aihot_source_count IS NOT NULL AND aihot_source_count > 0))",
        (json.dumps(list(src)),)).fetchone()[0]
    cov = have / tot
    out.append(f"  corroboration 非零覆盖 {have}/{tot} = {cov:.1%}"
               f"（门槛 ≥90%，改造前 0.7%）")
    ok = cov >= 0.90
    if not ok:
        out.append("  ⚠️ 最可能的原因：daily.py 的 cluster 阶段没跑，"
                   "或者被排到了 score 之后")

    # 过度合并的守卫。只看覆盖率是防不住它的——把两件事焊成一件，覆盖率反而
    # 更好看，而 n_sources 会被灌水，那是新公式里权重最高的一维。
    # 判据是结构性的而不是拍个篇数上限：**一个事件的成员应当共享同一个具体对象**。
    # 把强键退化成只用主体做反向验证时，出现过一个 136 篇、跨 7 天的
    # 「OpenAI 什么都算」巨簇，成员里 Kimi、DeepSeek、微软语音混在一起，
    # 没有任何一个具体实体能覆盖多数成员——这条就是拿来抓它的。
    incoherent = []
    for r in conn.execute(
            "SELECT key, n_articles, member_ids, title FROM story_events "
            "WHERE n_articles >= 10"):
        try:
            ids = json.loads(r["member_ids"] or "[]")
        except (TypeError, ValueError):
            continue
        if not ids:
            continue
        q = ",".join("?" * len(ids))
        hits = conn.execute(
            f"SELECT entity_id, COUNT(*) c FROM article_entities "
            f"WHERE article_id IN ({q}) AND in_title=1 AND kind != 'tech' "
            f"GROUP BY entity_id ORDER BY c DESC LIMIT 1", ids).fetchone()
        share = (hits["c"] / len(ids)) if hits else 0.0
        if share < 0.60:
            incoherent.append((r["key"], r["n_articles"], share,
                               (r["title"] or "")[:38]))
    out.append(f"  大事件（≥10 篇）主题一致：不合格 {len(incoherent)} 个"
               f"（门槛：最常见实体要覆盖 ≥60% 成员）")
    for k, n, sh, t in incoherent[:5]:
        out.append(f"     ❌ {k} {n} 篇，最常见实体只覆盖 {sh:.0%} — {t}")
    ok = ok and not incoherent

    big = conn.execute(
        "SELECT key, n_articles, n_sources, first_seen, last_seen, title "
        "FROM story_events ORDER BY n_articles DESC LIMIT 3").fetchall()
    for r in big:
        span = (r["last_seen"] or "")[:10] + "→" + (r["first_seen"] or "")[:10]
        out.append(f"  最大事件 {r['n_articles']} 篇 / {r['n_sources']} 源 "
                   f"[{span}] {(r['title'] or '')[:40]}")
    single = conn.execute(
        "SELECT COUNT(*) FROM story_events WHERE n_articles=1").fetchone()[0]
    nev = conn.execute("SELECT COUNT(*) FROM story_events").fetchone()[0]
    if nev:
        out.append(f"  单篇事件占比 {single}/{nev} = {single / nev:.1%}"
                   f"（改造前 99.7%；参考值，不判定，理由见 BLOCKED.md）")
    return ok, out


CHECKS = {
    "cluster": ("事件聚类接进打分", check_cluster),
    "bodies": ("精品有没有原文", check_bodies),
    "fresh-bodies": ("前一日新采的有没有原文", check_fresh_bodies),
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
    want = [k for k in CHECKS if getattr(a, "check_" + k.replace("-", "_"))] or (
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
