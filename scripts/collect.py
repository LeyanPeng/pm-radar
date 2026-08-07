# -*- coding: utf-8 -*-
"""Stage 1 — collect. Pull every source into the articles table.

Guarantees:
  * One dead source never aborts the run (adapters return errors, not raises).
  * Resumable: per-source checkpoints keyed by run date, so an interrupted run
    (sleep / lock / logoff) skips what already succeeded.
  * Nothing is silently dropped for want of a permission — CDP-only sources
    land in permission_issues and are surfaced in the digest.

Usage:
    python scripts/collect.py --dry-run --verbose
    python scripts/collect.py --resume
    python scripts/collect.py --only 36kr,huxiu --verbose
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import adapters
import db
import powerguard
import urlnorm
from config import lexicon, settings, sources

STAGE = "collect"


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------

def _hits(text: str, terms) -> int:
    return sum(1 for t in terms if t in text)


def classify_lane(title: str, summary: str, hint: str = "mixed") -> str:
    """Content domain: 'ai' or 'biz'.

    AI terms are weighted 2x in the title because a title mention means the
    piece is *about* AI, whereas a body mention is often just context. The
    source hint only breaks genuine ties — a 36氪 piece about GPT-5 pricing is
    AI, not biz, regardless of the outlet.
    """
    t = (title or "").lower()
    s = (summary or "")[:1500].lower()
    ai = _hits(t, lexicon.AI_TERMS) * 2 + _hits(s, lexicon.AI_TERMS)
    biz = _hits(t, lexicon.BIZ_TERMS) * 2 + _hits(s, lexicon.BIZ_TERMS)

    if ai > biz:
        return "ai"
    if biz > ai:
        return "biz"
    if hint in ("ai", "biz"):
        return hint
    return "biz" if biz else "ai"


def extract_tags(title: str, summary: str) -> list[str]:
    """PM lexicon group names that this article touches — the unit the affinity
    model learns on ("你最近连点定价相关的文章")."""
    blob = f"{title} {summary}".lower()
    tags = []
    for group, (_w, terms) in lexicon.PM_LEXICON.items():
        if any(term in blob for term in terms):
            tags.append(group)
    return tags


def _age_days(published_at: str | None, now: datetime) -> float | None:
    if not published_at:
        return None
    try:
        dt = datetime.strptime(published_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None
    return (now - dt).total_seconds() / 86400.0


def assign_weight_lane(age_days: float | None, cfg: dict) -> str:
    """Which weight set applies. 'evergreen' is the >1-week backfill lane;
    fresh items start as 'main' and score.py additionally scores them as news."""
    w = cfg["windows"]
    if age_days is None:
        return "main"
    if age_days > w["evergreen_min_days"]:
        return "evergreen"
    return "main"


def in_window(age_days: float | None, cfg: dict) -> bool:
    """Reject anything older than the evergreen horizon.

    Several feeds ship their entire history — OpenAI's RSS returned 1055 items
    and DeepMind's 100 on first run. Without this gate the DB fills with years
    of posts that can never be selected (the evergreen lane caps at 10 months),
    which bloats every downstream IDF/SimHash pass for nothing.

    Items with no date survive: a missing pubDate is common on scraped listings
    and is handled later via body_confidence, not by discarding the article.
    """
    if age_days is None:
        return True
    return age_days <= cfg["windows"]["evergreen_max_days"]


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------

UPSERT_COLS = (
    "url_canonical url_raw title title_orig source source_key source_tier lane "
    "weight_lane published_at discovered_at raw_summary body_text word_count "
    "view_count comment_count point_count aihot_id aihot_score "
    "aihot_source_count aihot_signal_count placement_rank placement_slot "
    "tags category auto_pass status"
).split()


def _row_from_item(item: dict, src, now: datetime, cfg: dict) -> dict | None:
    url_raw = (item.get("url") or "").strip()
    canonical = urlnorm.canonicalize(url_raw)
    if not canonical or not item.get("title"):
        return None

    source_name = item.get("source") or src.name
    tier = sources.tier_of(item.get("source_key") or src.key, source_name)
    auto_pass = 1 if tier == "S" else 0

    title = item["title"]
    summary = item.get("raw_summary") or ""
    body = item.get("body_text") or ""
    lane = classify_lane(title, summary or body[:1500], src.lane_hint)
    age = _age_days(item.get("published_at"), now)
    if not in_window(age, cfg):
        return None

    return {
        "url_canonical": canonical,
        "url_raw": url_raw,
        "title": title,
        "title_orig": item.get("title_orig") or "",
        "source": source_name,
        "source_key": item.get("source_key") or src.key,
        "source_tier": tier,
        "lane": lane,
        "weight_lane": assign_weight_lane(age, cfg),
        "published_at": item.get("published_at"),
        "discovered_at": item.get("discovered_at") or db.utcnow(),
        "raw_summary": summary,
        "body_text": body,
        "word_count": count_words(body or summary),
        "view_count": item.get("view_count"),
        "comment_count": item.get("comment_count"),
        "point_count": item.get("point_count"),
        "aihot_id": item.get("aihot_id") or "",
        "aihot_score": item.get("aihot_score"),
        "aihot_source_count": item.get("aihot_source_count"),
        "aihot_signal_count": item.get("aihot_signal_count"),
        "placement_rank": item.get("placement_rank"),
        "placement_slot": item.get("placement_slot") or "normal",
        "tags": ",".join(extract_tags(title, summary)),
        "category": item.get("category") or "",
        "auto_pass": auto_pass,
        "status": "new",
    }


def count_words(text: str) -> int:
    """CJK chars count 1 each; latin runs count as words. Mixed text is the norm."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    latin = len([w for w in __import__("re").findall(r"[A-Za-z][A-Za-z'\-]+", text)])
    return cjk + latin


def upsert(conn, row: dict) -> str:
    """Insert or enrich. Returns 'new' | 'updated' | 'skipped'.

    Enrichment matters because the same article legitimately arrives twice with
    different richness: aihot gives us corroboration counts but no body, the
    site's RSS gives a body but no cross-source signal. We keep the union
    rather than letting whichever source arrived second win.
    """
    existing = conn.execute(
        "SELECT * FROM articles WHERE url_canonical=?", (row["url_canonical"],)
    ).fetchone()

    if existing is None:
        cols = ",".join(UPSERT_COLS)
        marks = ",".join("?" * len(UPSERT_COLS))
        conn.execute(
            f"INSERT INTO articles({cols}) VALUES({marks})",
            [row[c] for c in UPSERT_COLS],
        )
        return "new"

    updates: dict = {}

    # Longer body / summary wins.
    if len(row["body_text"] or "") > len(existing["body_text"] or ""):
        updates["body_text"] = row["body_text"]
        updates["word_count"] = row["word_count"]
    if len(row["raw_summary"] or "") > len(existing["raw_summary"] or ""):
        updates["raw_summary"] = row["raw_summary"]

    # Fill blanks, never overwrite a known value with NULL.
    for col in ("published_at", "title_orig", "aihot_id", "category",
                "view_count", "comment_count", "point_count",
                "aihot_score", "aihot_source_count", "aihot_signal_count"):
        if not existing[col] and row.get(col):
            updates[col] = row[col]

    # A better tier wins (S beats A beats B): the whitelisted 公众号 version of
    # a story should not be demoted by a later generic pickup.
    order = {"S": 3, "A": 2, "B": 1, "C": 0}
    if order.get(row["source_tier"], 0) > order.get(existing["source_tier"], 0):
        updates["source_tier"] = row["source_tier"]
        updates["source"] = row["source"]
        updates["source_key"] = row["source_key"]
        updates["auto_pass"] = row["auto_pass"]

    # Strongest placement slot wins.
    slot_order = {"hero": 5, "kingkong": 4, "headline": 3, "pinned": 3,
                  "editor": 2, "normal": 1, "": 0}
    if slot_order.get(row["placement_slot"], 0) > slot_order.get(
        existing["placement_slot"] or "", 0
    ):
        updates["placement_slot"] = row["placement_slot"]
    if existing["placement_rank"] is None and row["placement_rank"] is not None:
        updates["placement_rank"] = row["placement_rank"]

    if row["tags"] and row["tags"] != (existing["tags"] or ""):
        merged = sorted(set((existing["tags"] or "").split(",")) |
                        set(row["tags"].split(",")) - {""})
        updates["tags"] = ",".join(t for t in merged if t)

    if not updates:
        return "skipped"

    sets = ",".join(f"{k}=?" for k in updates)
    conn.execute(
        f"UPDATE articles SET {sets} WHERE id=?",
        [*updates.values(), existing["id"]],
    )
    return "updated"


# ---------------------------------------------------------------------------
# hot-topics corroboration merge
# ---------------------------------------------------------------------------

def apply_placement_only(conn, items: list[dict]) -> tuple[int, int]:
    """Apply rank/slot from a placement-only listing onto rows we already have.

    Used for 虎嗅, whose listing page exposes reliable article ORDER but no
    titles. Inserting these as articles would create title-less ghost rows, so
    they only ever update placement on a row some feed already supplied.
    Returns (matched, unmatched).
    """
    matched = unmatched = 0
    slot_order = {"hero": 5, "kingkong": 4, "headline": 3, "pinned": 3,
                  "editor": 2, "normal": 1, "": 0}
    for it in items:
        canonical = urlnorm.canonicalize(it.get("url") or "")
        if not canonical:
            continue
        row = conn.execute(
            "SELECT id, placement_slot, placement_rank FROM articles "
            "WHERE url_canonical=?", (canonical,)
        ).fetchone()
        if row is None:
            unmatched += 1
            continue
        new_slot = it.get("placement_slot") or "normal"
        keep_slot = (row["placement_slot"]
                     if slot_order.get(row["placement_slot"] or "", 0)
                     >= slot_order.get(new_slot, 0) else new_slot)
        conn.execute(
            "UPDATE articles SET placement_slot=?, placement_rank=COALESCE(?, placement_rank) "
            "WHERE id=?",
            (keep_slot, it.get("placement_rank"), row["id"]),
        )
        matched += 1
    conn.commit()
    return matched, unmatched


def merge_corroboration(conn, topics: list[dict], verbose: bool = False) -> int:
    """Push sourceCount/signalCount onto whichever stored row matches, and flag
    stories a whitelisted 公众号 also covered (a real placement signal: it
    passed a second human filter)."""
    n = 0
    for t in topics:
        canonical = urlnorm.canonicalize(t.get("url") or "")
        if not canonical:
            continue
        row = conn.execute(
            "SELECT id, placement_slot FROM articles WHERE url_canonical=?",
            (canonical,),
        ).fetchone()
        if row is None:
            continue
        mp_covered = any(
            sources.is_wechat_whitelist(sn) for sn in (t.get("source_names") or [])
        )
        conn.execute(
            """UPDATE articles
                  SET aihot_source_count=COALESCE(?, aihot_source_count),
                      aihot_signal_count=COALESCE(?, aihot_signal_count),
                      placement_slot=CASE WHEN ? THEN 'hero' ELSE placement_slot END
                WHERE id=?""",
            (t.get("aihot_source_count"), t.get("aihot_signal_count"),
             1 if mp_covered else 0, row["id"]),
        )
        n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# evergreen backfill via the daily archive
# ---------------------------------------------------------------------------

def collect_evergreen_archive(conn, cfg: dict, http_kw: dict, *,
                              dry_run: bool, verbose: bool) -> tuple[int, list[str]]:
    """Walk aihot's daily-report archive backwards.

    The items API is hard-capped at a 7-day window, so the editorial archive is
    the only route to the 1-week..10-month range the evergreen lane needs.
    """
    win = cfg["windows"]
    dates, errs = adapters.aihot_v1.fetch_daily_archive(limit=180, http_kw=http_kw)
    if not dates:
        return 0, errs

    today = datetime.now(timezone.utc).date()
    lo = today - timedelta(days=win["evergreen_max_days"])
    hi = today - timedelta(days=win["evergreen_min_days"])

    # Sample the range rather than fetching 180 reports every morning: weekly
    # strides give broad coverage at ~40 requests, and anything genuinely
    # evergreen stays relevant across a week-wide sampling grid.
    wanted = []
    for d in dates:
        try:
            dd = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if lo <= dd <= hi:
            wanted.append((dd, d))
    wanted.sort(reverse=True)
    picked = [d for i, (_dd, d) in enumerate(wanted) if i % 7 == 0][:40]

    total = 0
    errors = list(errs)
    src = sources.BY_KEY["aihot_daily"]
    now = datetime.now(timezone.utc)

    for d in picked:
        if db.checkpoint_done(conn, d, "evergreen", "aihot_daily"):
            continue
        items, e = adapters.aihot_v1.fetch_daily(d, source_key="aihot_daily",
                                                 http_kw=http_kw)
        errors.extend(e)
        if dry_run:
            total += len(items)
            db.checkpoint_set(conn, d, "evergreen", "aihot_daily", True, len(items))
            continue
        n = 0
        for it in items:
            row = _row_from_item(it, src, now, cfg)
            if row is None:
                continue
            row["weight_lane"] = "evergreen"
            if upsert(conn, row) != "skipped":
                n += 1
        conn.commit()
        db.checkpoint_set(conn, d, "evergreen", "aihot_daily", True, n)
        total += n
        if verbose:
            print(f"    archive {d}: {n} 条")

    return total, errors


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def run(*, only: list[str] | None = None, dry_run: bool = False,
        verbose: bool = False, resume: bool = False, include_cdp: bool = True,
        skip_evergreen: bool = False, skip_guard: bool = False) -> int:
    cfg = settings()
    if not skip_guard:
        powerguard.guard_or_exit()

    conn = db.connect()
    db.init(conn)

    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    http_kw = {
        "user_agent": cfg["fetch"]["user_agent"],
        "timeout": cfg["fetch"]["timeout_sec"],
        "retries": cfg["fetch"]["max_retries"],
        "polite_delay_ms": cfg["fetch"]["polite_delay_ms"],
    }

    srcs = sources.enabled_sources(include_cdp=include_cdp)
    if only:
        wanted = {k.strip() for k in only if k.strip()}
        srcs = [s for s in srcs if s.key in wanted]
        if not srcs:
            print(f"没有匹配的信源：{sorted(wanted)}", file=sys.stderr)
            return 2

    now = datetime.now(timezone.utc)
    totals = {"new": 0, "updated": 0, "skipped": 0}
    all_errors: list[str] = []
    hot_topics: list[dict] = []
    per_source = []

    print(f"PM Radar collect · {run_date} · {len(srcs)} 个信源"
          f"{' · DRY RUN' if dry_run else ''}")
    print("-" * 78)

    for src in srcs:
        if resume and db.checkpoint_done(conn, run_date, STAGE, src.key):
            if verbose:
                print(f"  ⏭  {src.name:<28} 今日已完成，跳过")
            continue

        items, errors = adapters.collect_source(
            src, http_kw=http_kw, want_detail=not dry_run,
            window="7d",
        )
        all_errors.extend(errors)

        if src.key == "aihot_hot_topics":
            hot_topics = items

        counts = {"new": 0, "updated": 0, "skipped": 0}
        placement_items = [i for i in items if i.get("placement_only")]
        content_items = [i for i in items if not i.get("placement_only")]
        dropped_old = 0
        placed = unmatched = 0

        if not dry_run:
            if placement_items:
                placed, unmatched = apply_placement_only(conn, placement_items)
            for it in content_items:
                age = _age_days(it.get("published_at"), now)
                if not in_window(age, cfg):
                    dropped_old += 1
                    continue
                row = _row_from_item(it, src, now, cfg)
                if row is None:
                    continue
                counts[upsert(conn, row)] += 1
            conn.commit()
        else:
            dropped_old = sum(
                1 for it in content_items
                if not in_window(_age_days(it.get("published_at"), now), cfg)
            )
        for k in counts:
            totals[k] += counts[k]
        totals["dropped_old"] = totals.get("dropped_old", 0) + dropped_old

        newest = max((i.get("published_at") or "" for i in items), default="")
        ok = bool(items) or not errors
        db.checkpoint_set(conn, run_date, STAGE, src.key, ok,
                          len(items), "; ".join(errors)[:900])
        per_source.append({
            "key": src.key, "name": src.name, "tier": src.tier,
            "adapter": src.adapter, "n": len(items), "newest": newest,
            "errors": errors, "counts": counts,
        })

        flag = "✅" if items else ("⚠️ " if errors else "  ")
        line = (f"  {flag} {src.name:<28} {src.tier}  {src.adapter:<9} "
                f"{len(items):>4} 条")
        if placement_items:
            line += f"  [版面位] 匹配 {placed} / 未匹配 {unmatched}"
        elif not dry_run:
            line += f"  (+{counts['new']} 新 / {counts['updated']} 补全)"
        if dropped_old:
            line += f"  ⏳{dropped_old} 条超出 10 个月窗口已丢弃"
        if newest:
            line += f"  最新 {newest[:16].replace('T', ' ')}"
        print(line)
        if errors and verbose:
            for e in errors[:3]:
                print(f"       ↳ {e}")

    # Mirror sources are the first of the two 公众号 routes. When a mirror is
    # down the content does not simply vanish from the digest without a word —
    # we say so, name what is missing, and point at the CDP fallback (which
    # stays off until the user accepts the account-ban risk).
    mirror_rows = [p for p in per_source
                   if (sources.BY_KEY.get(p["key"]) or
                       sources.Source("", "", "C", "", "")).needs_permission
                   == "rsshub_mirror"]
    dead = [p for p in mirror_rows if p["n"] == 0]
    if dead and not dry_run:
        accounts = "、".join(
            sources.BY_KEY[p["key"]].extra.get("account", p["name"]) for p in dead)
        db.record_permission_issue(
            conn, "rsshub_mirror",
            f"公众号镜像抓取失败（{len(dead)}/{len(mirror_rows)} 个源）",
            f"缺少：{accounts} 的公众号推荐位文章。"
            f"错误：{'; '.join(e for p in dead for e in p['errors'])[:200]}",
            "镜像通常是临时故障，先重跑 python scripts/collect.py --only "
            + ",".join(p["key"] for p in dead)
            + "。持续失败可开第二路（CDP 真实浏览器），代价是微信账号封禁风险："
              "python scripts/permissions.py --enable-wechat-cdp",
        )
        print(f"  ⚠️  {len(dead)} 个公众号镜像失败，已降级并记入权限清单："
              f"{accounts}")
    elif mirror_rows and not dry_run:
        db.clear_permission_issue(conn, "rsshub_mirror")

    # CDP sources: report as a permission gap, never as silent absence.
    cdp_srcs = [s for s in sources.SOURCES
                if s.adapter == "cdp" and not (include_cdp and s.enabled)]
    # 已经跑起来的 chrome_cdp 源要主动销项。权限清单里挂着一条早已解决的告警，
    # 比没有还糟——它让人以为还有事没办，下次真出问题时反而不看了。
    if not dry_run and any(s.adapter == "cdp" and s.enabled
                           and s.needs_permission == "chrome_cdp"
                           for s in sources.SOURCES) and include_cdp:
        db.clear_permission_issue(conn, "chrome_cdp")
    if cdp_srcs:
        wechat = [s for s in cdp_srcs if s.needs_permission == "wechat_cdp"]
        chrome = [s for s in cdp_srcs if s.needs_permission == "chrome_cdp"]
        if wechat:
            # 2026-08-03 起这条的含义变了：公众号正文本身已经能从公开网页拿到
            # （mp.weixin.qq.com/s/* 直连 200，见 adapters/html_site.wechat_body），
            # 库里 42/47 篇有全文。CDP 现在只解决「订阅号列表」这一件事 ——
            # 发现那些只发公众号、官网和 aihot 都没收录的推文。
            # 这条只在「公众号取数服务整个不可用」时才有意义。服务在跑的话，
            # 订阅列表已经由 scripts/wechat_api.py 走公众平台后台接口拿了，
            # 用不着这条 CDP 老路——它写的「未接入」早就不成立了。
            try:
                import wechat_api
                served = wechat_api.health(autostart=False)[0]
            except Exception:                                # noqa: BLE001
                served = False
            if served:
                db.clear_permission_issue(conn, "wechat_cdp")
                wechat = []
        if wechat:
            db.record_permission_issue(
                conn, "wechat_cdp",
                "公众号「订阅列表」未接入（正文已可取，不影响已发现的文章）",
                "已收录的公众号文章正文抓取正常；缺的是主动发现能力——"
                + "、".join(s.extra.get("account", s.name) for s in wechat)
                + " 如果某天只发公众号、官网和 aihot 都没收录，我们就发现不了它",
                "先确认取数服务在跑：schtasks /Run /TN PMRadar-WeChatAPI，"
                "再看 http://127.0.0.1:5000/admin.html 是否还在登录态"
                "（凭证约 4 天过期）。这条 CDP 老路已被它取代，不必单独开。",
            )
        if chrome:
            # 走到这里说明浏览器**确实**没起来 —— CDP 源本身已经接通了
            # （scripts/cdp.py + PMRadar-Chrome 常驻），不再是"开关是空的"。
            db.record_permission_issue(
                conn, "chrome_cdp",
                "常驻浏览器没在跑",
                "缺少：" + "、".join(s.name for s in chrome)
                + "（这几个站静态抓取被 WAF / 403 拦截，只能用真实浏览器）",
                "跑一句 schtasks /Run /TN PMRadar-Chrome 就好；"
                "它平时由计划任务在登录后 3 分钟拉起、每 30 分钟自愈，"
                "看到这条说明那一轮正好没赶上。",
            )
        zhihu = [s for s in cdp_srcs if s.needs_permission == "zhihu_login"]
        if zhihu:
            db.record_permission_issue(
                conn, "zhihu_login",
                "知乎需要登录态（不是浏览器问题）",
                "缺少：" + "、".join(s.name for s in zhihu)
                + "；实测常驻浏览器能打开页面，但个人主页不登录只回 27KB 空壳",
                "可选。要开的话需要两步：① 在常驻 Chrome（调试端口 9333）里手动登录一次知乎；"
                "② 给知乎写一条 SiteRule（config 里目前没有），否则拿到 HTML 也解析不出条目。"
                "不开只影响这一个信源。",
            )
        # 说清楚是「还关着」而不是「需要浏览器」——浏览器早就通了，
        # 这几个关着各有各的原因（公众号有账号风险、知乎缺登录态和解析规则）。
        n_open = len([s for s in cdp_srcs if s.needs_permission])
        if n_open:
            print(f"  🔒 {n_open} 个浏览器信源仍关着（原因见权限清单，简报页顶部）")

    if hot_topics and not dry_run:
        n = merge_corroboration(conn, hot_topics, verbose)
        print(f"  🔗 多源印证：{n} 条文章合并了 sourceCount/signalCount")

    if not skip_evergreen:
        print("  ⏳ 长青回溯（aihot 日报存档，1 周前 ~ 10 个月）…")
        n_ev, ev_errs = collect_evergreen_archive(
            conn, cfg, http_kw, dry_run=dry_run, verbose=verbose
        )
        all_errors.extend(ev_errs)
        print(f"     长青候选 {n_ev} 条")

    print("-" * 78)
    ok_srcs = sum(1 for p in per_source if p["n"] > 0)
    print(f"信源成功 {ok_srcs}/{len(per_source)} · 抓到 {sum(p['n'] for p in per_source)} 条"
          f" · 入库 +{totals['new']} 新 / {totals['updated']} 补全 / {totals['skipped']} 无变化"
          f" · 超窗丢弃 {totals.get('dropped_old', 0)}")

    if all_errors:
        print(f"\n{len(all_errors)} 个问题：")
        for e in all_errors[:20]:
            print(f"  • {e}")
        if len(all_errors) > 20:
            print(f"  … 另有 {len(all_errors) - 20} 条")

    dead = [p for p in per_source if p["n"] == 0]
    if dead:
        print(f"\n零产出信源 {len(dead)} 个（需要修抓取器）：",
              ", ".join(p["key"] for p in dead))

    db.log_run(conn, STAGE, True, json.dumps(
        {"sources": len(per_source), "ok": ok_srcs, "totals": totals,
         "errors": len(all_errors)}, ensure_ascii=False))
    conn.close()
    return 0


def backfill_dates(conn, cfg: dict, http_kw: dict, *, limit: int = 400,
                   verbose: bool = False) -> dict:
    """Re-fetch date-less articles and dig the publication date out of the page.

    The 时效闸门 drops anything with no date, which is right — but 116 of the
    candidate pool had no date purely because `extract_body` only read date
    meta tags, and six HTML sources publish the date elsewhere (JSON-LD without
    an articleBody, <span class="writeTime3">, a bare "June 11, 2026").
    Losing 鸟哥笔记 entirely to a parser gap is not a content decision.
    """
    from adapters.html_site import find_published
    from adapters.http import fetch

    rows = conn.execute(
        "SELECT id, url_canonical, source_key FROM articles "
        "WHERE (published_at IS NULL OR published_at='') "
        "AND status IN ('new','scored') ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()

    stat = {"tried": 0, "filled": 0, "still_none": 0, "fetch_failed": 0,
            "by_source": Counter()}
    now = datetime.now(timezone.utc)
    for r in rows:
        stat["tried"] += 1
        res = fetch(r["url_canonical"], accept="text/html,*/*", **http_kw)
        if not res.ok:
            stat["fetch_failed"] += 1
            continue
        p = find_published(res.text)
        if not p:
            stat["still_none"] += 1
            continue
        # A recovered date can push an item past the evergreen horizon; recompute
        # the lane rather than leaving a 2020 post sitting in the fresh lane.
        lane = assign_weight_lane(_age_days(p, now), cfg)
        conn.execute("UPDATE articles SET published_at=?, weight_lane=? WHERE id=?",
                     (p, lane, r["id"]))
        stat["filled"] += 1
        stat["by_source"][r["source_key"]] += 1
        if verbose:
            print(f"    +{p[:10]} [{r['source_key']}] {r['url_canonical'][:64]}")
    conn.commit()
    return stat


def backfill_bodies(conn, cfg: dict, http_kw: dict, *, limit: int = 500,
                    only: str = "", verbose: bool = False) -> dict:
    """Fetch the ORIGINAL article for rows that only hold a second-hand summary.

    This is the root fix for the selection bias. 公众号 rows and aihot items were
    stored with aihot's 60-150 character summary as if it were the article, so
    `depth` scored near zero and they lost every ranking to full-text articles —
    8 卡兹克 pieces sat in the DB and never once reached the digest.

    aihot items carry the ORIGINAL url (x.com, IT之家, GitHub …). We follow it.
    Using aihot's own summary as body text is what caused this and is not allowed.

    mp.weixin.qq.com rate-limits: hitting six articles at the 250ms site default
    got three verification pages back, which look like successful 200s with an
    empty body. WeChat therefore gets its own, much slower pace.
    """
    from adapters.html_site import extract_body
    from adapters.http import fetch

    # Must match qa_digest.BODY_MIN. Some aihot rows already hold a 300-character
    # second-hand summary in body_text — non-empty, so an `= ''` test skips them,
    # while the check still counts them as having no article. Same threshold both
    # sides or the backfill silently refuses to fix what the check keeps failing.
    # 明知拿不到的一律不抓，否则每轮白烧几百次请求（还带重试）：
    #   x.com / twitter  静态层需要登录态，只回外壳
    #   快讯类 URL       原文本身就是一两句话，摘要即全文，不存在"正文"
    where = ("(body_text IS NULL OR LENGTH(body_text) < 400)"
             " AND url_canonical NOT LIKE '%//x.com/%'"
             " AND url_canonical NOT LIKE '%//twitter.com/%'"
             " AND url_canonical NOT LIKE '%/newsflashes/%'"
             " AND url_canonical NOT LIKE '%/bulletindetail/%'")
    if only == "wechat":
        where += " AND url_canonical LIKE '%mp.weixin.qq.com%'"
    elif only == "aihot":
        where += " AND source_key LIKE 'aihot%'"
    elif only == "daily":
        # 流水线用的范围：公众号一律全补（一天几篇，且是精品），
        # 其余只补前一日更新的。aihot 七天窗口有 1400 条、每天新增 200-300 条，
        # 全窗口重抓要 30-60 分钟且绝大部分是昨天已经抓过的。
        where += (" AND (url_canonical LIKE '%mp.weixin.qq.com%'"
                  " OR published_at >= datetime('now','-2 days'))")
    rows = conn.execute(
        f"""SELECT id, url_canonical, source, source_key FROM articles
             WHERE {where}
             ORDER BY CASE WHEN source LIKE '公众号：%' THEN 0
                           WHEN source_key='aihot_selected' THEN 1
                           WHEN source_key LIKE 'aihot%' THEN 2 ELSE 3 END,
                      published_at DESC
             LIMIT ?""", (limit,)).fetchall()

    stat = {"tried": 0, "filled": 0, "empty": 0, "wechat_walled": 0, "failed": 0,
            "by_source": Counter(), "reasons": []}
    touched = []
    from adapters.html_site import wechat_wall
    wechat_blocked = 0
    for r in rows:
        u = r["url_canonical"] or ""
        is_wx = "mp.weixin.qq.com" in u
        # 撞过墙就别再打微信了：实测被拦之后同一轮里后续每一篇都会被拦，
        # 继续抓只是白烧配额、还把这些篇目记成"没正文"。留到下一轮再试。
        if is_wx and wechat_blocked:
            stat["wechat_walled"] += 1
            continue
        stat["tried"] += 1
        kw = dict(http_kw)
        if is_wx:
            kw["polite_delay_ms"] = 2500
        res = fetch(u, accept="text/html,*/*", **kw)
        if not res.ok:
            stat["failed"] += 1
            stat["reasons"].append((u, f"抓取失败 {res.error or res.status}"))
            continue
        if is_wx and wechat_wall(getattr(res, "url", "") or "", res.text):
            wechat_blocked += 1
            stat["wechat_walled"] += 1
            stat["reasons"].append((u, "微信验证墙（限流，非封禁）—— 本轮剩余公众号跳过，留待下轮"))
            continue
        body, summary, pub = extract_body(res.text, u)
        if len(body) < 400:
            stat["empty"] += 1
            stat["reasons"].append(
                (u, f"页面里没有正文（提取到 {len(body)} 字，多为纯图片推广）"))
            continue
        conn.execute(
            "UPDATE articles SET body_text=?, published_at=COALESCE(published_at,?), "
            "quality_json=NULL WHERE id=?", (body, pub, r["id"]))
        touched.append(r["id"])
        stat["filled"] += 1
        stat["by_source"][r["source_key"]] += 1
        if verbose:
            print(f"    +{len(body):>6}字 [{r['source_key']}] {u[:62]}")
    conn.commit()

    # quality_json was cleared above, so the standard unscored pass recomputes
    # depth and word_count for exactly the rows we touched — nothing else moves.
    if touched:
        import textquality
        n = textquality.run(conn, only_unscored=True, verbose=False)
        stat["rescored"] = n
    if stat["wechat_walled"]:
        print(f"     ⚠️ 公众号被微信验证墙拦下 {stat['wechat_walled']} 篇"
              f"（限流，非封禁；下轮会重试，不算作没正文）")
    return stat


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 多源抓取")
    ap.add_argument("--dry-run", action="store_true", help="只抓不写库")
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--only", default="", help="逗号分隔的信源 key")
    ap.add_argument("--resume", action="store_true", help="跳过今日已成功的信源")
    ap.add_argument("--no-cdp", dest="include_cdp", action="store_false",
                    help="不跑需要浏览器的信源（默认是跑的；浏览器由 "
                         "PMRadar-Chrome 计划任务常驻）")
    ap.add_argument("--skip-evergreen", action="store_true")
    ap.add_argument("--skip-guard", action="store_true",
                    help="跳过睡眠/息屏门禁（调试用）")
    ap.add_argument("--backfill-dates", action="store_true",
                    help="给库里没有发布日期的文章补日期（重抓详情页）")
    ap.add_argument("--backfill-bodies", action="store_true",
                    help="给只有二手摘要的文章补原文正文（公众号 / aihot 优先）")
    ap.add_argument("--only-kind", default="",
                    choices=["", "wechat", "aihot", "daily"])
    ap.add_argument("--limit", type=int, default=400)
    a = ap.parse_args()

    if a.backfill_bodies:
        cfg = settings()
        conn = db.connect()
        db.init(conn)
        f = cfg["fetch"]
        http_kw = dict(user_agent=f["user_agent"], timeout=f["timeout_sec"],
                       retries=f["max_retries"],
                       polite_delay_ms=f["polite_delay_ms"])
        s = backfill_bodies(conn, cfg, http_kw, limit=a.limit,
                            only=a.only_kind, verbose=a.verbose)
        print(f"补正文：尝试 {s['tried']} · 补上 {s['filled']} · "
              f"页面无正文 {s['empty']} · 抓取失败 {s['failed']}"
              + (f" · 重算质量 {s['rescored']} 篇" if s.get("rescored") else ""))
        for k, v in s["by_source"].most_common():
            print(f"   {k}: +{v}")
        if s["reasons"]:
            print(f"   未补上的 {len(s['reasons'])} 条，原因：")
            for u, why in s["reasons"][:25]:
                print(f"     {why}  {u[:66]}")
        conn.close()
        return 0

    if a.backfill_dates:
        cfg = settings()
        conn = db.connect()
        db.init(conn)
        f = cfg["fetch"]
        http_kw = dict(user_agent=f["user_agent"], timeout=f["timeout_sec"],
                       retries=f["max_retries"],
                       polite_delay_ms=f["polite_delay_ms"])
        s = backfill_dates(conn, cfg, http_kw, limit=a.limit, verbose=a.verbose)
        print(f"补日期：尝试 {s['tried']} · 补上 {s['filled']} · "
              f"页面里确实没有 {s['still_none']} · 抓取失败 {s['fetch_failed']}")
        for k, v in s["by_source"].most_common():
            print(f"   {k}: +{v}")
        conn.close()
        return 0

    return run(
        only=a.only.split(",") if a.only else None,
        dry_run=a.dry_run, verbose=a.verbose, resume=a.resume,
        include_cdp=a.include_cdp, skip_evergreen=a.skip_evergreen,
        skip_guard=a.skip_guard,
    )


if __name__ == "__main__":
    sys.exit(main())
