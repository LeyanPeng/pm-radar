# -*- coding: utf-8 -*-
"""虎嗅移动版板块采集 —— 每个板块的主文固定纳入，其余进候选池。

**为什么改从 m.huxiu.com 读**（用户 2026-08-08 定的）

原先虎嗅走 RSS + 官网列表，拿到的是一条按时间倒序的流，看不出编辑怎么排版面。
移动版首页把内容切成了板块，每个板块下**第一篇明显更大**——那就是编辑选的头条。
实测卡片高度：主文 448-492px，其余一律 174px，差异干净利落，不用猜。

这正好补上公众号那条路的缺口：微信限频拿不到「虎嗅今天选了哪篇」，
而板块头条本来就是同一个编辑判断的产物，而且免登录、不限频。

**板块对照**（用户点名的 8 个里，虎嗅实际只有这些）：

    主版      m.huxiu.com 首页          ✅
    商业      channel/103 商业消费       ✅
    科技      channel/105 前沿科技       ✅  AI 内容主要在这里
    出海      channel/114               ✅
    社会文化   channel/106               ✅
    AI        ❌ 没有独立板块，内容在前沿科技里
    互联网     ❌ 没有这个板块
    深度      ❌ 不是板块，是文章上的标签

另外补了三个同量级的：金融财经 115、观点 122、数码 121 —— 观点最接近「深度」。

正文走 CDP：虎嗅 /article/ 对 urllib 返回阿里云 WAF 挑战页，只有真实浏览器过得去
（见 scripts/cdp.py 开头的说明）。

命令：
    python scripts/huxiu_sections.py --status
    python scripts/huxiu_sections.py --sync
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import cdp
import db
import urlnorm
from adapters import html_site

HOME = "https://m.huxiu.com/"
CHANNEL = "https://m.huxiu.com/channel/{cid}.html"

# cid → (板块名, 是否用户点名的核心板块)
# 用户 2026-08-08 明确：头条只要这四个板块。金融财经、观点、3C数码不要 ——
# 我之前自作主张补进来的，用户点名删掉。这四个是他原话里点过名、
# 且虎嗅确实存在的板块。
SECTIONS = {
    "103": ("商业消费", True),
    "105": ("前沿科技", True),      # AI 内容在这里，虎嗅没有独立 AI 板块
    "114": ("出海", True),
    "106": ("社会文化", True),
}

# 主文与普通条目的卡片高度差得很开（448-492 vs 174），门槛放在中间，
# 不必卡死某个具体值 —— 虎嗅改版微调高度也不会立刻失效。
MAIN_MIN_PX = 300
MAX_PER_CHANNEL = 12
GAP_SEC = 1.5


def _pick_js() -> str:
    """在首页里按板块块切分，回 [{cid, label, items:[{url,title,px}]}]。"""
    return r"""
    JSON.stringify([...document.querySelectorAll('a[href*="/channel/"]')].map(a=>{
      let box = a.closest('div');
      for (let i=0;i<5 && box && box.querySelectorAll('a[href*="/article/"]').length<2;i++)
        box = box.parentElement;
      const arts = box ? [...box.querySelectorAll('a[href*="/article/"]')] : [];
      const seen = new Set();
      return {
        cid: (a.getAttribute('href')||'').match(/channel\/(\d+)/)?.[1] || '',
        label: (a.parentElement?.innerText||'').split('\n')[0].slice(0,12),
        items: arts.map(x=>({
          url: x.getAttribute('href'),
          title: (x.innerText||'').split('\n')[0].replace(/^原创\s*/,'').slice(0,120),
          px: Math.round(x.getBoundingClientRect().height)
        })).filter(x=>{
          if(!x.url || !x.title || seen.has(x.url)) return false;
          seen.add(x.url); return true;
        })
      };
    }).filter(s=>s.cid && s.items.length))
    """


def home_sections() -> list[dict]:
    tab = cdp.Tab(timeout=60)
    try:
        tab.call("Page.enable")
        tab.call("Page.navigate", {"url": HOME})
        for _ in range(60):
            if tab.evaluate("document.readyState") == "complete":
                break
            time.sleep(0.4)
        time.sleep(4.5)          # 板块是异步渲染的，早取会漏
        return json.loads(tab.evaluate(_pick_js()) or "[]")
    except (ConnectionError, RuntimeError, OSError, ValueError):
        return []
    finally:
        tab.close()


def channel_items(cid: str) -> list[dict]:
    """板块页的候选。这里没有版面大小之分，全部按普通候选处理。"""
    tab = cdp.Tab(timeout=60)
    try:
        tab.call("Page.enable")
        tab.call("Page.navigate", {"url": CHANNEL.format(cid=cid)})
        for _ in range(60):
            if tab.evaluate("document.readyState") == "complete":
                break
            time.sleep(0.4)
        time.sleep(3.5)
        raw = tab.evaluate(r"""
          JSON.stringify((()=>{const s=new Set();return [...document.querySelectorAll(
            'a[href*="/article/"]')].map(x=>({url:x.getAttribute('href'),
            title:(x.innerText||'').split('\n')[0].replace(/^原创\s*/,'').slice(0,120)}))
            .filter(x=>{if(!x.url||!x.title||s.has(x.url))return false;s.add(x.url);return true;})
            .slice(0,%d);})())""" % MAX_PER_CHANNEL) or "[]"
        return json.loads(raw)
    except (ConnectionError, RuntimeError, OSError, ValueError):
        return []
    finally:
        tab.close()


def _abs(u: str) -> str:
    if u.startswith("http"):
        return u
    return "https://www.huxiu.com" + (u if u.startswith("/") else "/" + u)


def _upsert(conn, *, url: str, title: str, cid: str, label: str,
            is_main: bool, fetch_body: bool = True) -> tuple[int | None, bool, int]:
    canon = urlnorm.canonicalize(_abs(url))
    row = conn.execute(
        "SELECT id, LENGTH(COALESCE(body_text,'')) L FROM articles "
        "WHERE url_canonical=?", (canon,)).fetchone()
    if row and (row["L"] or 0) >= 400:
        return row["id"], False, 0
    body = pub = ""
    if fetch_body:
        page, st = cdp.fetch(_abs(url), timeout=45, settle=2.0)
        if st == "ok" and page:
            body, _s, pub = html_site.extract_body(page)
        time.sleep(GAP_SEC)
    if row:
        if body:
            conn.execute(
                "UPDATE articles SET body_text=?, word_count=?, "
                "body_confidence=0.95, quality_json=NULL WHERE id=?",
                (body, len(body), row["id"]))
            return row["id"], False, 1
        return row["id"], False, 0
    conn.execute(
        """INSERT OR IGNORE INTO articles
           (url_canonical, url_raw, title, source, source_key, source_tier,
            lane, weight_lane, published_at, discovered_at, raw_summary,
            body_text, word_count, body_confidence, auto_pass, status)
           VALUES (?,?,?,?,?,?,?,?,?,datetime('now'),'',?,?,?,?, 'new')""",
        (canon, _abs(url), title, f"虎嗅·{label}",
         f"huxiu_ch{cid}", "S" if is_main else "A",
         "biz", "main", pub or db.utcnow(), body, len(body),
         0.95 if body else 0.0, 1 if is_main else 0))
    got = conn.execute("SELECT id FROM articles WHERE url_canonical=?",
                       (canon,)).fetchone()
    return (got["id"] if got else None), True, (1 if body else 0)


def sync(conn, *, verbose: bool = False, with_channels: bool = True) -> dict:
    ok, why = cdp.health()
    if not ok and not cdp.wake():
        db.record_permission_issue(
            conn, "huxiu_cdp", "虎嗅板块采集需要常驻浏览器",
            f"虎嗅移动版板块读不到（{why}）。虎嗅 /article/ 对静态抓取返回"
            "阿里云 WAF 挑战页，只有真实浏览器过得去",
            "跑 schtasks /Run /TN PMRadar-Chrome 把常驻浏览器拉起来。")
        conn.commit()
        return dict(ok=False, msg=why, mains=0, others=0, bodies=0)
    db.clear_permission_issue(conn, "huxiu_cdp")

    day = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    secs = home_sections()
    mains = others = bodies = 0
    seen_urls: set[str] = set()

    for s in secs:
        cid, label = s["cid"], s["label"]
        if cid not in SECTIONS:
            continue
        items = s["items"]
        if not items:
            continue
        # 主文＝这一块里卡片最大的那篇（实测 448-492px vs 其余 174px）。
        # 并列时取最靠前的 —— 版面顺序本身就是编辑排的。
        top = max(items, key=lambda x: x.get("px") or 0)
        is_main_available = (top.get("px") or 0) >= MAIN_MIN_PX
        for it in items:
            u = it["url"]
            if u in seen_urls:
                continue
            seen_urls.add(u)
            main = is_main_available and it is top
            aid, new, nb = _upsert(conn, url=u, title=it["title"], cid=cid,
                                   label=label, is_main=main)
            bodies += nb
            if main and aid:
                # 板块主文＝编辑选的头条，落进当日直通位（与公众号主文同一机制）
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                    (f"huxiu_main:{day}:{cid}",
                     f"{aid}|虎嗅·{label} 板块头条"))
                mains += 1
                if verbose:
                    print(f"  ★ [{label}] {it['title'][:40]}  ({it.get('px')}px)")
            else:
                others += 1
        conn.commit()

    if with_channels:
        for cid, (label, core) in SECTIONS.items():
            if not core:
                continue
            for it in channel_items(cid):
                if it["url"] in seen_urls:
                    continue
                seen_urls.add(it["url"])
                _, _, nb = _upsert(conn, url=it["url"], title=it["title"],
                                   cid=cid, label=label, is_main=False)
                others += 1
                bodies += nb
            conn.commit()

    if bodies:
        import textquality
        textquality.run(conn, only_unscored=True)
    return dict(ok=True, msg="ok", mains=mains, others=others, bodies=bodies)


def picks(conn, day: str | None = None) -> dict[str, tuple[int, str]]:
    """当天各板块的头条 {cid: (article_id, 说明)}。score.allocate 读它。"""
    day = day or (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    out = {}
    for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE ?",
                          (f"huxiu_main:{day}:%",)):
        cid = r["key"].rsplit(":", 1)[-1]
        aid, _, why = (r["value"] or "").partition("|")
        if aid.isdigit():
            out[cid] = (int(aid), why)
    return out


def status(conn) -> int:
    ok, why = cdp.health()
    print(("✅ " if ok else "❌ ") + f"常驻浏览器：{why}")
    p = picks(conn)
    print(f"\n今日板块头条 {len(p)} 篇：")
    for cid, (aid, why) in sorted(p.items()):
        r = conn.execute("SELECT title, LENGTH(COALESCE(body_text,'')) L "
                         "FROM articles WHERE id=?", (aid,)).fetchone()
        print(f"   [{cid}] {why:<20} {r['L'] if r else 0:>5}字  "
              f"{(r['title'] if r else '?')[:40]}")
    print("\n各板块库存（近 2 天）：")
    for cid, (label, core) in SECTIONS.items():
        n = conn.execute(
            "SELECT COUNT(*) c FROM articles WHERE source_key=? "
            "AND discovered_at >= datetime('now','-2 day')",
            (f"huxiu_ch{cid}",)).fetchone()["c"]
        print(f"   {label:<8}{'（核心）' if core else '        '} {n:>3} 篇")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="虎嗅移动版板块采集")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--no-channels", action="store_true",
                    help="只读首页板块块，不翻各板块页")
    a = ap.parse_args()
    conn = db.connect()
    db.init(conn)
    try:
        if a.sync:
            s = sync(conn, verbose=True, with_channels=not a.no_channels)
            if not s["ok"]:
                print(f"❌ {s['msg']}")
                return 1
            print(f"\n✅ 板块头条 {s['mains']} 篇 · 其余候选 {s['others']} 篇 · "
                  f"补正文 {s['bodies']}")
            return 0
        return status(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
