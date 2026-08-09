# -*- coding: utf-8 -*-
"""每日写稿的三个可重复动作，做成命令，免得每天现想。

这个文件存在的理由：2026-08-09 用户指出 routine 每天耗时偏长。查下来，慢的
不是写字本身（那是 token 决定的，省不掉），而是**每天重新发明一遍同一套动作**——
翻库找正文、给每篇现写一段 UPDATE 片段、把锚点抽取的四行代码重敲一次。
这些是纯机械动作，写成命令一次跑完，Claude 只需要产出真正要它判断的内容。

    python scripts/brief.py --pack            # ① 一次取齐所有待写条目 + 正文
    python scripts/brief.py --write d.json    # ② 批量写回（摘抄按锚点抽）
    python scripts/brief.py --status          # 还差多少条
    python scripts/brief.py --finish          # 渲染 + 学习 + 权限 + 验收

--write 是这里最要紧的一个。摘抄**不接受手敲的引文**，只接受锚点：

    {"id": 6538, "headline": "...", "verdict": "...",
     "quotes": [["2026 年拉美电商", "全球平均的 1.5 倍"], ...]}

给起止锚点，工具用 `body.find()` 把中间那段从库里的正文**原样切出来**。
这样「引文与原文不一致」在结构上就不可能发生 —— 手敲全角引号 “”、
非断行连字符 ‑ 几乎必然对不上，2026-08-07 之前每期都要为此返工。
整段照抄也行（写成一个字符串），但工具会核对它确实出现在正文里，对不上就拒绝。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PACK = os.path.join(ROOT, "data", "brief-pack.json")

# 正文给多少字。够写摘抄即可，全量塞进去只是浪费上下文：
# 实测 12000 字之后基本是评论区、相关阅读和页脚。
BODY_CHARS = 12000


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _rows(conn, date: str):
    return conn.execute(
        """SELECT d.article_id, d.module, d.tier, d.position, d.headline,
                  d.verdict, d.excerpt, d.is_explore, d.must_include,
                  a.title, a.source, a.source_key, a.url_canonical, a.lane,
                  a.published_at, a.paywalled, a.paywall_resolution,
                  a.raw_summary, a.body_text
             FROM digests d JOIN articles a ON a.id = d.article_id
            WHERE d.date = ?
            ORDER BY CASE d.module WHEN 'insight' THEN 0 ELSE 1 END,
                     d.tier, d.position""", (date,)).fetchall()


# ---------------------------------------------------------------------------
# ① pack
# ---------------------------------------------------------------------------

def pack(conn, date: str, out: str, *, todo_only: bool = True) -> dict:
    rows = _rows(conn, date)
    if not rows:
        print(f"{date} 还没有定版条目。先跑 python scripts/daily.py --resume")
        return {"n": 0}

    from config import settings
    q = settings()["quota"]
    items, done, todo = [], 0, 0
    for r in rows:
        insight = r["module"] == "insight"
        need = (not r["headline"] or not r["verdict"]
                or (insight and not r["excerpt"]))
        if need:
            todo += 1
        else:
            done += 1
            if todo_only:
                continue
        body = r["body_text"] or ""
        items.append({
            "id": r["article_id"], "module": r["module"], "tier": r["tier"],
            "lane": r["lane"], "title": r["title"], "source": r["source"],
            "url": r["url_canonical"], "published_at": r["published_at"],
            "must_include": r["must_include"],
            "paywalled": bool(r["paywalled"]),
            "paywall_resolution": r["paywall_resolution"],
            # 需要几条摘抄，按档位现算，别让写稿的人再去记规则
            "quotes_needed": (0 if not insight else
                              6 if r["tier"] == 1 else 4 if r["tier"] == 2 else 3),
            "have": {"headline": bool(r["headline"]), "verdict": bool(r["verdict"]),
                     "excerpt": bool(r["excerpt"])},
            "body_chars": len(body),
            "body": body[:BODY_CHARS],
            # 正文短得写不出摘抄时，把公开摘要一并给出，免得再查一次库
            "raw_summary": (r["raw_summary"] or "")[:1200] if len(body) < 400 else "",
        })

    os.makedirs(os.path.dirname(out), exist_ok=True)
    payload = {"date": date, "generated_at": db.utcnow(),
               "quota": {"insight": q["insight_total"], "news": q["news_total"]},
               "total_staged": len(rows), "already_written": done,
               "todo": todo, "exported": len(items), "items": items}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    n_ins = sum(1 for i in items if i["module"] == "insight")
    print(f"{date} 定版 {len(rows)} 条 · 已写 {done} · 待写 {todo}"
          f" · 本次导出 {len(items)}（洞见 {n_ins} / 新闻 {len(items) - n_ins}）")
    print(f"→ {out}")
    if items:
        nobody = [i["id"] for i in items if i["body_chars"] < 400]
        if nobody:
            print(f"   其中 {len(nobody)} 条正文不足 400 字，已附公开摘要："
                  f"{nobody[:8]}{' …' if len(nobody) > 8 else ''}")
    return payload


# ---------------------------------------------------------------------------
# ② write
# ---------------------------------------------------------------------------

def _cut(body: str, spec) -> tuple[str | None, str]:
    """把一条摘抄规格变成原文子串。返回 (文本, 错因)。

    spec 是 [起锚, 止锚] 或整段原文字符串。两种都**必须**能在正文里定位到，
    定位不到就返回 None —— 宁可这条空着被验收抓出来，也不许写进去一句
    原文里没有的话。
    """
    if isinstance(spec, str):
        return (spec, "") if spec and spec in body else (
            None, f"整段照抄但正文里找不到：{spec[:28]}…")
    if not isinstance(spec, (list, tuple)):
        return None, f"格式不认识：{type(spec).__name__}"
    if len(spec) == 1:                       # 单元素当整段照抄，别当锚点对
        return _cut(body, spec[0])
    if len(spec) != 2:
        return None, f"锚点应为 2 个，给了 {len(spec)}"
    start, end = spec
    i = body.find(start)
    if i < 0:
        return None, f"起锚未命中：{start[:28]}…"
    j = body.find(end, i)
    if j < 0:
        return None, f"止锚未命中（在起锚之后）：{end[:28]}…"
    return body[i:j + len(end)], ""


def write(conn, path: str, date: str, *, dry: bool = False) -> int:
    with open(path, encoding="utf-8") as f:
        drafts = json.load(f)
    if isinstance(drafts, dict):
        drafts = drafts.get("items") or drafts.get("drafts") or []

    bodies = {r["article_id"]: (r["body_text"] or "", r["module"])
              for r in _rows(conn, date)}
    ok = bad = 0
    problems: list[str] = []
    for d in drafts:
        aid = d.get("id")
        if aid not in bodies:
            problems.append(f"#{aid} 不在 {date} 的定版名单里，跳过")
            bad += 1
            continue
        body, module = bodies[aid]
        quotes, errs = [], []
        for spec in (d.get("quotes") or []):
            text, err = _cut(body, spec)
            if text:
                quotes.append(text)
            else:
                errs.append(err)
        if errs:
            problems.append(f"#{aid} 摘抄 {len(errs)} 条抽取失败："
                            + "；".join(e[:60] for e in errs[:3]))
        if module == "insight" and (d.get("quotes") and not quotes):
            bad += 1
            problems.append(f"#{aid} 全部摘抄都没抽出来，本条不写库")
            continue
        if dry:
            ok += 1
            continue
        sets, args = [], []
        for col in ("headline", "verdict"):
            if d.get(col):
                sets.append(f"{col}=?")
                args.append(d[col])
        if quotes:
            sets.append("excerpt=?")
            args.append(json.dumps(quotes, ensure_ascii=False))
        if not sets:
            continue
        args += [date, aid]
        conn.execute(f"UPDATE digests SET {', '.join(sets)} "
                     f"WHERE date=? AND article_id=?", args)
        ok += 1
    if not dry:
        conn.commit()

    print(f"{'（试运行）' if dry else ''}写回 {ok} 条，失败 {bad} 条")
    for p in problems:
        print(f"   ⚠️ {p}")
    return 0 if bad == 0 else 1


# ---------------------------------------------------------------------------
# ③ status / finish
# ---------------------------------------------------------------------------

def status(conn, date: str) -> int:
    rows = _rows(conn, date)
    if not rows:
        print(f"{date}：还没有定版条目")
        return 1
    ins = [r for r in rows if r["module"] == "insight"]
    news = [r for r in rows if r["module"] == "news"]
    def n(rs, col):
        return sum(1 for r in rs if r[col])
    print(f"{date}  定版 洞见 {len(ins)} · 新闻 {len(news)}")
    print(f"  洞见 标题 {n(ins,'headline')}/{len(ins)}"
          f" · 概括 {n(ins,'verdict')}/{len(ins)}"
          f" · 摘抄 {n(ins,'excerpt')}/{len(ins)}")
    print(f"  新闻 标题 {n(news,'headline')}/{len(news)}"
          f" · 概括 {n(news,'verdict')}/{len(news)}")
    left = [r["article_id"] for r in rows
            if not r["headline"] or not r["verdict"]
            or (r["module"] == "insight" and not r["excerpt"])]
    print(f"  待写 {len(left)} 条" + (f"：{left[:12]}" if left else " —— 全部写完"))
    return 0


def finish(date: str) -> int:
    """渲染 + 学习 + 权限 + 验收。四条命令的顺序每天一样，没必要每天回忆。"""
    steps = [
        ("渲染", [sys.executable, "scripts/render.py", date]),
        ("偏好学习", [sys.executable, "scripts/learn.py", "--run"]),
        ("权限自检", [sys.executable, "scripts/permissions.py", "--check"]),
        ("权限清单", [sys.executable, "scripts/permissions.py", "--list"]),
        ("验收", [sys.executable, "scripts/qa_digest.py", "--check-all"]),
    ]
    rc = 0
    for name, cmd in steps:
        print(f"\n──── {name} ────")
        r = subprocess.run(cmd, cwd=ROOT)
        if r.returncode != 0:
            rc = r.returncode
            print(f"   （{name} 退出码 {r.returncode}）")
    print("\n网页版： http://127.0.0.1:8765"
          "\n（没在跑就起：python scripts/server.py，**不要加 --open**）")
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 每日写稿的机械动作")
    ap.add_argument("--date", default=None)
    ap.add_argument("--pack", action="store_true", help="导出待写条目 + 正文")
    ap.add_argument("--all", action="store_true", help="--pack 时连已写的一起导出")
    ap.add_argument("--out", default=DEFAULT_PACK)
    ap.add_argument("--write", metavar="JSON", help="批量写回草稿")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--finish", action="store_true")
    a = ap.parse_args()
    date = a.date or today_bj()

    if a.finish:
        return finish(date)

    conn = db.connect()
    db.init(conn)
    try:
        if a.pack:
            pack(conn, date, a.out, todo_only=not a.all)
            return 0
        if a.write:
            return write(conn, a.write, date, dry=a.dry_run)
        if a.status:
            return status(conn, date)
        ap.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
