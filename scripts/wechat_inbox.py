# -*- coding: utf-8 -*-
"""微信公众号入库：把「今天这个号发了什么」变成库里的文章。

分工要说清楚，否则很容易以为整件事都需要 CDP：

  正文  ——  **不需要 CDP**。mp.weixin.qq.com/s/* 对普通 urllib 直接返回 200 全文，
            正文在 <div id="js_content">、发布时间在 var ct（见
            adapters/html_site.wechat_body，实测 42/47 篇拿到全文）。
  列表  ——  **需要 CDP**。「数字生命卡兹克今天发了哪几篇」这份清单只有登录态的
            浏览器能看到。RSSHub 的 /wechat/* 路由实测全部 503，没有第二条路。

所以本脚本只负责第二步之后的一切：Claude 在 08:00 用 web-access skill 读出订阅号
列表，写成 JSON 交给 `--import`，剩下的抓正文、判日期、入库、标 S 层全在这里做，
不碰浏览器。这样即使某天 CDP 抓不到列表，已经发现过的文章照样能补正文。

用法：
    python scripts/wechat_inbox.py --import data/wechat_inbox.json
    python scripts/wechat_inbox.py --import-url "<url>" --account 数字生命卡兹克
    python scripts/wechat_inbox.py --status
    python scripts/wechat_inbox.py --template        # 打印 Claude 该产出的 JSON 格式
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
import urlnorm
from config import settings, sources

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_INBOX = os.path.join(ROOT, "data", "wechat_inbox.json")

TEMPLATE = [
    {"account": "数字生命卡兹克",
     "title": "文章标题（可留空，会从页面取）",
     "url": "https://mp.weixin.qq.com/s/xxxxxxxxxxxx",
     "published_at": "2026-08-04T08:30:00Z"},
]


def _http_kw() -> dict:
    f = settings()["fetch"]
    return dict(user_agent=f["user_agent"], timeout=f["timeout_sec"],
                retries=f["max_retries"],
                # 微信限流：250ms 会拿回验证页，那是 200 且正文为空，
                # 看起来跟「这篇本来就没正文」一模一样。
                polite_delay_ms=2500)


def ingest(conn, entries: list[dict], *, verbose: bool = False) -> dict:
    from adapters.html_site import extract_body
    from adapters.http import fetch

    import collect as collect_mod

    cfg = settings()
    now = datetime.now(timezone.utc)
    kw = _http_kw()
    stat = {"seen": 0, "new": 0, "updated": 0, "no_body": 0, "failed": 0,
            "by_account": {}}

    for e in entries:
        url = (e.get("url") or "").strip()
        acct = (e.get("account") or "").strip()
        if not url or "mp.weixin.qq.com" not in url:
            stat["failed"] += 1
            continue
        stat["seen"] += 1
        res = fetch(url, accept="text/html,*/*", **kw)
        if not res.ok:
            stat["failed"] += 1
            print(f"  ❌ 抓取失败 {res.error or res.status}  {url[:64]}")
            continue
        body, summary, pub = extract_body(res.text, url)
        if len(body) < 400:
            # 纯图片推广在公众号里很常见（实测 47 篇里有 5 篇），不是抓取失败。
            stat["no_body"] += 1
            print(f"  ⚠️  页面无正文（{len(body)} 字，多为纯图片推广）  {url[:64]}")
            continue

        item = {
            "url": url,
            "title": e.get("title") or body[:40],
            "source": f"公众号：{acct}" if acct else "公众号",
            "source_key": f"mp_{acct}" if acct else "mp_unknown",
            "published_at": pub or e.get("published_at"),
            "raw_summary": summary or body[:300],
            "body_text": body,
            "placement_rank": 0,
            "placement_slot": "hero",   # 公众号一天一篇主文，本来就是头条位
        }
        src = sources.BY_KEY.get("mp_khazix")   # 仅用于拿 S 层默认字段
        row = collect_mod._row_from_item(item, src, now, cfg) if src else None
        if row is None:
            stat["failed"] += 1
            continue
        # 白名单公众号一律 S 层直通，不管 sources.py 里那条 cdp 源是不是 enabled。
        row["source"] = item["source"]
        row["source_key"] = item["source_key"]
        row["source_tier"] = "S"
        row["auto_pass"] = 1
        what = collect_mod.upsert(conn, row)
        stat["new" if what == "new" else "updated"] += 1
        stat["by_account"][acct] = stat["by_account"].get(acct, 0) + 1
        if verbose:
            print(f"  ✅ {len(body):>6}字 [{acct}] {item['title'][:40]}")
    conn.commit()
    return stat


# 实测 2026-08-04，两种链接形态命中率差到不能忽略：
#   /s/<hash>            59 条 · 52 条拿到全文（88%）——普通 urllib 就行
#   /s?__biz=…&mid=…&sn= 25 条 ·  0 条拿到全文（ 0%）——只回 17KB 的空壳
# 长链缺 chksm 签名（aihot 给的就是这个形态），换 MicroMessenger / Android 微信
# UA 也一样是空壳。这批只能走真实浏览器。
LONG_FORM = "url_canonical LIKE '%mp.weixin.qq.com/s?%'"


def needs_cdp(conn, limit: int = 200) -> list[dict]:
    """列出普通 HTTP 拿不到正文、必须由浏览器补的公众号文章。"""
    return [dict(r) for r in conn.execute(
        f"SELECT id, url_raw, url_canonical, source, substr(title,1,50) title "
        f"  FROM articles WHERE {LONG_FORM} "
        f"   AND (body_text IS NULL OR LENGTH(body_text) < 400) "
        f" ORDER BY published_at DESC LIMIT ?", (limit,))]


def status(conn) -> int:
    """四个白名单号各自最近一次成功入库的日期——缺哪天一目了然。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    print(f"公众号入库状态（近 14 天，白名单 {len(sources.WECHAT_WHITELIST)} 个号）\n")
    missing = 0
    for acct in sources.WECHAT_WHITELIST:
        rows = conn.execute(
            "SELECT substr(published_at,1,10) d, COUNT(*) n, "
            "       SUM(CASE WHEN LENGTH(body_text)>400 THEN 1 ELSE 0 END) b "
            "  FROM articles WHERE source LIKE ? AND published_at >= ? "
            " GROUP BY d ORDER BY d DESC", (f"%公众号：{acct}%", cutoff)).fetchall()
        total = sum(r["n"] for r in rows)
        withb = sum(r["b"] or 0 for r in rows)
        last = rows[0]["d"] if rows else "—"
        flag = "✅" if rows else "❌"
        if not rows:
            missing += 1
        print(f"  {flag} {acct:<12} 最近 {last} · 近14天 {total} 篇 · 有正文 {withb} 篇")
        if rows:
            print("       " + " ".join(f"{r['d'][5:]}×{r['n']}" for r in rows[:8]))
    cdp = settings()["wechat"].get("cdp_enabled")
    print(f"\n  wechat.cdp_enabled = {cdp}"
          + ("" if cdp else "  ← 关着，订阅号列表不会被读取"))
    if missing:
        print(f"  ⚠️  {missing} 个号近 14 天一条都没有。正文抓取不需要 CDP，"
              f"但『这个号今天发了什么』需要——那一步在 08:00 的 Claude 任务里。")
    pend = needs_cdp(conn)
    if pend:
        print(f"\n  待浏览器补正文的长链 {len(pend)} 条"
              f"（/s?__biz= 形态，普通 HTTP 只回空壳）：")
        for r in pend[:5]:
            print(f"       {r['title']}")
        if len(pend) > 5:
            print(f"       … 其余 {len(pend) - 5} 条，用 --list-cdp 看全部")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 微信公众号入库")
    ap.add_argument("--import", dest="imp", nargs="?", const=DEFAULT_INBOX,
                    help="从 JSON 文件导入（默认 data/wechat_inbox.json）")
    ap.add_argument("--import-url", default="", help="单条 URL 直接导入")
    ap.add_argument("--account", default="", help="配合 --import-url 指定号名")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--list-cdp", action="store_true",
                    help="输出必须由浏览器补正文的文章清单（JSON，给 08:00 任务用）")
    ap.add_argument("--set-body", nargs=2, metavar=("ID", "FILE"),
                    help="把浏览器取到的正文写回某条（配合 --list-cdp）")
    ap.add_argument("--template", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    if a.template:
        print(json.dumps(TEMPLATE, ensure_ascii=False, indent=2))
        return 0

    conn = db.connect()
    db.init(conn)

    if a.list_cdp:
        print(json.dumps(needs_cdp(conn), ensure_ascii=False, indent=2))
        conn.close()
        return 0

    if a.set_body:
        aid, path = int(a.set_body[0]), a.set_body[1]
        with open(path, encoding="utf-8") as f:
            body = f.read().strip()
        if len(body) < 400:
            print(f"❌ 正文只有 {len(body)} 字，低于 400 字下限，拒绝写入")
            conn.close()
            return 1
        conn.execute("UPDATE articles SET body_text=?, quality_json=NULL "
                     "WHERE id=?", (body, aid))
        conn.commit()
        print(f"✅ id={aid} 写入 {len(body)} 字；下一轮 quality 阶段会重算深度分")
        conn.close()
        return 0
    if a.status or not (a.imp or a.import_url):
        rc = status(conn)
        conn.close()
        return rc

    if a.import_url:
        entries = [{"url": a.import_url, "account": a.account}]
    else:
        if not os.path.exists(a.imp):
            print(f"❌ 找不到 {a.imp}。先跑 --template 看格式。")
            conn.close()
            return 1
        with open(a.imp, encoding="utf-8") as f:
            entries = json.load(f)
        if isinstance(entries, dict):
            entries = entries.get("items") or []

    s = ingest(conn, entries, verbose=a.verbose)
    print(f"\n导入 {s['seen']} 条 · 新增 {s['new']} · 更新 {s['updated']} · "
          f"页面无正文 {s['no_body']} · 失败 {s['failed']}")
    for k, v in sorted(s["by_account"].items(), key=lambda kv: -kv[1]):
        print(f"   {k}: {v}")
    conn.close()
    return 0 if (s["new"] + s["updated"]) or not entries else 1


if __name__ == "__main__":
    sys.exit(main())
