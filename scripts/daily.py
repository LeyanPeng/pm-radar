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

# `bodies` 必须排在 `quality` 之前。深度分是拿 body_text 算的，而公众号和 aihot
# 的条目入库时只有 60-150 字的二手摘要——顺序反了的话，精品的深度分永远是用摘要
# 算出来的近零值，后面所有筛选都建立在错的分上。2026-08-03 卡兹克发的两篇正是
# 这么被埋掉的。
# `entities` / `cluster` 排在 `dedupe` 之后、`score` 之前。
# corroboration（几家在报道）现在读的是事件表的独立信源数，事件没算出来的话
# 这一维就退回旧口径——7 天 2315 篇里只有 17 篇有值，等于最强的重要度信号
# 99% 的时间是 0。顺序错了不报错，只是静默地把分算错。
STAGES = ("collect", "wechat", "bodies", "quality", "ads", "paywall", "dedupe",
          "entities", "cluster", "score", "stage_digest")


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
    # must_include 要落库：页面上那枚徽章过去是拿 source_tier=='S' 推的，
    # 于是虎嗅镜像的普通稿也被标成「公众号直通」——而它既不是公众号，也不是直通。
    # 直通的**理由**只有分配器知道，不存下来就只能靠猜。
    for pos, c in enumerate(sel["insights"]):
        conn.execute(
            """INSERT OR REPLACE INTO digests
               (date, article_id, module, tier, headline, verdict, excerpt,
                is_explore, must_include, position)
               VALUES (?,?,'insight',?,?,NULL,NULL,?,?,?)""",
            (date, c["id"], c.get("tier", 3), c["title"],
             1 if c.get("is_explore") else 0, c.get("must_include"), pos))
    for pos, c in enumerate(sel["news"]):
        conn.execute(
            """INSERT OR REPLACE INTO digests
               (date, article_id, module, tier, headline, verdict, excerpt,
                is_explore, must_include, position)
               VALUES (?,?,'news',NULL,?,NULL,NULL,0,?,?)""",
            (date, c["id"], c["title"], c.get("must_include"), pos))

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


def unstage(conn, date: str) -> int:
    """把今天的定版回滚，好重新选一次。

    为什么需要：`stage_digest` 一旦跑过，被选中的文章就进了「永不重复」台账
    （status='published'），下次打分直接看不到它们。所以想拿新的分配规则重选
    今天，必须先把今天这一笔从台账里撤掉——否则重选出来的是"今天剩下的"，
    而不是"今天最好的"。

    只撤 first_date 等于今天的行：更早定版过的文章本来就不该回到候选池。
    Claude 已经写好的摘要会一起丢掉，所以有摘要时要先问过。
    """
    ids = [r["article_id"] for r in conn.execute(
        "SELECT article_id FROM digests WHERE date=?", (date,))]
    conn.execute("DELETE FROM published WHERE first_date=?", (date,))
    conn.execute("DELETE FROM digests WHERE date=?", (date,))
    for i in ids:
        conn.execute("UPDATE articles SET status='scored' "
                     "WHERE id=? AND status='published'", (i,))
    conn.execute("DELETE FROM checkpoints WHERE run_date=? AND stage='daily' "
                 "AND key='stage_digest'", (date,))
    conn.commit()
    return len(ids)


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
    # 干活用的 Chrome 跑完就送走，不留常驻进程。用户 2026-08-09 反馈
    # 「chrome 也经常自己启动，但我不知道是什么内容」—— 现在它只在流水线
    # 需要浏览器的那几分钟里存在，用完即关。只关我们这一个实例（走调试端口
    # 发 Browser.close），用户自己的 Chrome 碰都不碰。
    try:
        import cdp
        if cdp.sleep_off():
            print("  已关闭取数用的后台浏览器")
    except Exception:                                        # noqa: BLE001
        pass          # 关不掉不影响简报，别为了收尾把整轮标成失败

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

    if st == "wechat":
        # 三个必收号的来源已经固定下来（用户 2026-08-08 定）：
        #   数字生命卡兹克 → 知乎专栏全量（公众号的完整镜像，逐日一一对应）
        #   虎嗅          → m.huxiu.com 板块，每个板块头条固定纳入
        #   36氪          → 它自己的热榜（36kr_hot，collect 阶段已抓）
        # 微信公众号那条路**已放弃**：文章列表接口撞账号级限频，
        # 拿全新凭证复验仍被限，免登录替代逐条试过全废
        # （调查过程见 docs/HANDOFF.md §7.8；相关模块已于 2026-08-09 删除）。
        n = 0
        try:
            import zhihu_mirror
            z = zhihu_mirror.sync(conn, verbose=verbose)
            if z["ok"]:
                print(f"     卡兹克·知乎全量 {z['found']} 篇 · 新入库 "
                      f"{z['inserted']} · 补正文 {z['bodies']}")
                n += z["inserted"] + z["bodies"]
            else:
                print(f"     ⚠️ 知乎镜像不可用：{z['msg']}（已记入权限清单）")
        except Exception as e:                               # noqa: BLE001
            print(f"     ⚠️ 知乎镜像出错：{e}")
        try:
            import huxiu_sections
            h = huxiu_sections.sync(conn, verbose=verbose)
            if h["ok"]:
                print(f"     虎嗅·板块 头条 {h['mains']} 篇 · 候选 "
                      f"{h['others']} 篇 · 补正文 {h['bodies']}")
                n += h["mains"] + h["others"]
            else:
                print(f"     ⚠️ 虎嗅板块不可用：{h['msg']}（已记入权限清单）")
        except Exception as e:                               # noqa: BLE001
            print(f"     ⚠️ 虎嗅板块出错：{e}")
        return n

    if st == "bodies":
        import collect
        from config import settings
        cfg = settings()
        f = cfg["fetch"]
        s = collect.backfill_bodies(
            conn, cfg,
            dict(user_agent=f["user_agent"], timeout=f["timeout_sec"],
                 retries=f["max_retries"], polite_delay_ms=f["polite_delay_ms"]),
            limit=600, only="daily", verbose=verbose)
        print(f"     补正文 {s['filled']}/{s['tried']}"
              f"（页面无正文 {s['empty']} · 抓取失败 {s['failed']}）")
        return s["filled"]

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

    if st == "entities":
        import entities
        entities.build(conn)
        s = entities.run(conn, days=30, verbose=verbose)
        m = entities.mine(conn, days=30)
        print(f"     实体 {s['links']} 条链接 · 命中 {s['with_entity']}/{s['articles']} 篇"
              f" · 新转正 {m['promoted']} 个")
        return s["links"]

    if st == "cluster":
        import events
        s = events.run(conn, days=7, verbose=verbose)
        print(f"     {s['docs']} 篇 -> {s['events']} 个事件"
              f"（多篇 {s['multi']} 个，压下复述 {s['suppressed']} 篇）")
        return s["events"]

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
    # `--resume` 是默认行为，本来没有这个开关。但 README、SKILL、routine 里到处
    # 写着 `daily.py --resume`，argparse 见到不认识的参数直接 exit 2 ——
    # 于是那条命令每天都在静默失败。与其改四处文档，不如让工具接受它自己文档里
    # 写的写法；显式声明也比「多余参数被忽略」清楚。
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑（默认行为，写出来只为可读性）")
    ap.add_argument("--skip-guard", action="store_true",
                    help="忽略睡眠/息屏门禁（调试用）")
    ap.add_argument("--only", default="", help="逗号分隔的阶段名")
    ap.add_argument("--restage", action="store_true",
                    help="回滚今天的定版并重新选一次（会丢弃已写的摘要）")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()
    if a.restage:
        conn = db.connect()
        db.init(conn)
        date = today_bj()
        n_v = conn.execute(
            "SELECT COUNT(*) c FROM digests WHERE date=? AND verdict IS NOT NULL",
            (date,)).fetchone()["c"]
        if n_v:
            print(f"⚠️ 今天已有 {n_v} 条写好的摘要，重选会丢掉它们。"
                  f"确认要重选就先手动清空 verdict，或换一天再说。")
            return 1
        n = unstage(conn, date)
        print(f"已回滚今天的定版（{n} 条），重新分配中 …")
        r = stage_digest(conn, date)
        db.checkpoint_set(conn, date, "daily", "stage_digest", True,
                          r["insights"] + r["news"])
        print(f"✅ 洞见 {r['insights']} 篇 · 新闻 {r['news']} 条")
        conn.close()
        return 0
    try:
        return run(resume=not a.no_resume, skip_guard=a.skip_guard,
                   only=[s for s in a.only.split(",") if s] or None,
                   verbose=a.verbose)
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
