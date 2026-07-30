# -*- coding: utf-8 -*-
"""The unattended half of the daily run — pure Python, no LLM, no network UI.

Windows Task Scheduler calls this at 07:40 and again at every logon. It does
everything that does not require Claude: collect, quality, ads, paywall,
dedupe, score, allocate, and stage the digest rows. Claude's 08:00 task then
fills in the summaries and renders.

Two properties matter for the user's requirement (不在睡眠/息屏时工作，被打断后
下次登录续跑):

  * every stage is gated by powerguard and exits 3 (deferred) rather than
    running while the machine is asleep, locked, or dark;
  * every stage writes a checkpoint, so a run interrupted mid-way resumes at
    the next logon instead of starting over.

Exit codes: 0 done · 3 deferred (not a failure) · 1 error
"""
from __future__ import annotations

import argparse
import sys
import traceback
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
import powerguard

STAGES = ("collect", "quality", "ads", "paywall", "dedupe", "score", "stage_digest")


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def stage_digest(conn, date: str) -> dict:
    """Write today's selection into `digests` with summaries left blank.

    Claude fills verdict/excerpt afterwards. Staging here rather than in the
    Claude task means the day's selection is frozen even if the machine is
    offline all morning — the page shows the picks with raw summaries, and the
    written analysis lands when Claude next runs.
    """
    import score as score_mod

    scored = score_mod.score_rows(conn)
    sel = score_mod.allocate(conn, scored)

    conn.execute("DELETE FROM digests WHERE date=?", (date,))
    for pos, c in enumerate(sel["insights"]):
        conn.execute(
            """INSERT OR REPLACE INTO digests
               (date, article_id, module, tier, headline, verdict, excerpt,
                is_explore, position)
               VALUES (?,?,'insight',?,?,NULL,NULL,?,?)""",
            (date, c["id"], c.get("tier", 3), c["title"],
             1 if c.get("is_explore") else 0, pos))
    for pos, c in enumerate(sel["news"]):
        conn.execute(
            """INSERT OR REPLACE INTO digests
               (date, article_id, module, tier, headline, verdict, excerpt,
                is_explore, position)
               VALUES (?,?,'news',NULL,?,NULL,NULL,0,?)""",
            (date, c["id"], c["title"], pos))

    # The永不重复 ledger: once staged, an article can never be selected again.
    for c in sel["insights"] + sel["news"]:
        conn.execute(
            "INSERT OR IGNORE INTO published(article_id, first_date, "
            "url_canonical, simhash) VALUES (?,?,?,?)",
            (c["id"], date, c["url"], c["simhash"]))
        conn.execute("UPDATE articles SET status='published' WHERE id=?", (c["id"],))
    conn.commit()

    score_mod.write_shortlist(conn, sel, "data/shortlist.json")
    return {"insights": len(sel["insights"]), "news": len(sel["news"]),
            "explore": len(sel["explore"]), "evergreen": len(sel["evergreen"])}


def run(*, resume: bool = True, skip_guard: bool = False,
        only: list[str] | None = None, verbose: bool = False) -> int:
    if not skip_guard:
        act = powerguard.check()
        print(act.as_line())
        if not act.active:
            print("本次跳过。计划任务已配置 StartWhenAvailable + 登录触发器，"
                  "下次登录或下一个触发点会自动续跑（已完成的阶段不会重跑）。")
            return powerguard.EXIT_DEFER

    conn = db.connect()
    db.init(conn)
    date = today_bj()
    stages = [s for s in STAGES if not only or s in only]
    print(f"PM Radar daily · {date} · 阶段 {' → '.join(stages)}")

    for st in stages:
        if resume and db.checkpoint_done(conn, date, "daily", st):
            print(f"  ⏭  {st}: 今日已完成")
            continue
        # Re-check between stages: the machine can go to sleep mid-run.
        if not skip_guard:
            act = powerguard.check()
            if not act.active:
                print(f"  ⏸  {st} 之前检测到 {act.reason} — 就地停下，"
                      f"已完成的阶段已存档，下次登录续跑")
                return powerguard.EXIT_DEFER
        print(f"  ▶  {st} …")
        try:
            n = _run_stage(conn, st, date, verbose)
            db.checkpoint_set(conn, date, "daily", st, True, n)
            print(f"     ✅ {st}: {n}")
        except Exception as e:                       # noqa: BLE001
            db.checkpoint_set(conn, date, "daily", st, False, 0, str(e))
            db.log_run(conn, st, False, traceback.format_exc()[:3000])
            print(f"     ❌ {st} 失败: {e}")
            if verbose:
                traceback.print_exc()
            # Keep going: a broken scraper must not cost you the whole digest.
            continue

    n_ins = conn.execute(
        "SELECT COUNT(*) c FROM digests WHERE date=? AND module='insight'",
        (date,)).fetchone()["c"]
    n_news = conn.execute(
        "SELECT COUNT(*) c FROM digests WHERE date=? AND module='news'",
        (date,)).fetchone()["c"]
    pend = conn.execute(
        "SELECT COUNT(*) c FROM permission_issues WHERE resolved=0").fetchone()["c"]
    print(f"\n今日已就绪：洞见 {n_ins} 篇 · 新闻 {n_news} 条"
          f"{f' · {pend} 项权限待开启' if pend else ''}")
    print("摘要与渲染由 Claude 的 08:00 任务完成（读 data/shortlist.json）")
    db.log_run(conn, "daily", True, f"insights={n_ins} news={n_news}")
    conn.close()
    return 0


def _run_stage(conn, st: str, date: str, verbose: bool) -> int:
    if st == "collect":
        import collect
        collect.run(resume=True, verbose=verbose, skip_guard=True,
                    skip_evergreen=False)
        return conn.execute("SELECT COUNT(*) c FROM articles").fetchone()["c"]

    if st == "quality":
        import textquality
        return textquality.run(conn, only_unscored=True, verbose=verbose)

    if st == "ads":
        import addetect
        n, n_ad = addetect.run(conn, only_unjudged=True)
        return n_ad

    if st == "paywall":
        import paywall
        return paywall.run(conn, verbose=verbose)["paywalled"]

    if st == "dedupe":
        import dedupe
        s = dedupe.run(conn, verbose=verbose)
        return s["near_dup_collapsed"] + s["published_blocked"]

    if st == "score":
        import score
        return len(score.score_rows(conn))

    if st == "stage_digest":
        r = stage_digest(conn, date)
        return r["insights"] + r["news"]

    if st == "learn":
        import learn
        return learn.run(conn, verbose=verbose)

    raise ValueError(f"unknown stage {st}")


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 每日无人值守流水线")
    ap.add_argument("--no-resume", action="store_true")
    ap.add_argument("--skip-guard", action="store_true",
                    help="忽略睡眠/息屏门禁（调试用）")
    ap.add_argument("--only", default="", help="逗号分隔的阶段名")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()
    try:
        return run(resume=not a.no_resume, skip_guard=a.skip_guard,
                   only=[s for s in a.only.split(",") if s] or None,
                   verbose=a.verbose)
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
