# -*- coding: utf-8 -*-
"""Local web app — localhost only, stdlib http.server + sqlite3.

This is the half of the product that makes the algorithm personal: without
recorded clicks and favourites there is nothing for learn.py to fit. Every
outbound link goes through /go/{id} so a click is observed before the redirect.

Routes
  /                today's digest
  /d/{date}        a past day
  /archive         list of days
  /search?q=       FTS5 over every article we ever stored
  /fav             favourites
  /weights         what the model has learned + one-click rollback
  /go/{id}         record click -> 302 to the original article
  /api/impression|fav|dismiss|dwell|expand   POST beacons

Bound to 127.0.0.1 only. No auth, because it is not reachable off this machine.
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _bootstrap  # noqa: F401

import db
import render
from config import settings
from render import esc, page, to_bj
from render import _anchor as anchor
from render import pool_body as render_pool

DIMS_ZH = {
    "pm_relevance": "PM 相关性", "placement": "版面重要", "depth": "深度",
    "source_authority": "信源权威", "popularity": "热度", "recency": "时效",
    "corroboration": "多源印证", "novelty": "独特性", "evergreen": "跨时价值",
}
LANE_ZH = {"main": "洞见", "news": "新闻", "evergreen": "长青"}


def today_bj() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def favourites(conn) -> set[int]:
    return {r["article_id"] for r in conn.execute(
        "SELECT DISTINCT article_id FROM events WHERE type='favorite'")}


class Handler(BaseHTTPRequestHandler):
    server_version = "PMRadar"

    # ---- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):
        pass                                    # keep the console for the pipeline

    def _send(self, body: str, code: int = 200, ctype="text/html; charset=utf-8"):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, ensure_ascii=False), code,
                   "application/json; charset=utf-8")

    def _conn(self):
        conn = db.connect()
        db.init(conn)
        return conn

    # ---- GET --------------------------------------------------------------
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        p, qs = u.path, urllib.parse.parse_qs(u.query)
        conn = self._conn()
        try:
            if p == "/":
                return self._digest(conn, today_bj())
            m = re.fullmatch(r"/d/(\d{4}-\d{2}-\d{2})", p)
            if m:
                return self._digest(conn, m.group(1), active="archive")
            m = re.fullmatch(r"/go/(\d+)", p)
            if m:
                return self._go(conn, int(m.group(1)))
            if p == "/search":
                return self._search(conn, (qs.get("q") or [""])[0])
            if p == "/pool":
                return self._pool(conn)
            if p == "/fav":
                return self._favs(conn)
            if p == "/weights":
                return self._weights(conn)
            if p == "/archive":
                return self._archive(conn)
            self._send("<p>404</p>", 404)
        finally:
            conn.close()

    # ---- POST -------------------------------------------------------------
    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        conn = self._conn()
        try:
            kind = self.path.rsplit("/", 1)[-1]
            # `expand` = 在简报里点开了「精华摘抄」。它比 impression 强得多
            # （划过屏幕不代表看了），比 click 弱一点（click 是真去读原文了），
            # learn.py 里按 label_expand 折算。
            mapping = {"impression": "impression", "fav": "favorite",
                       "dismiss": "dismiss", "dwell": "dwell",
                       "expand": "expand"}
            if kind not in mapping:
                return self._json({"ok": False}, 404)

            if kind == "dwell":
                # Dwell is page-level; attribute it to everything shown that day
                # so learn.py can treat a long read session as weak positive
                # evidence for the items on screen.
                secs = float(body.get("seconds") or 0)
                date = body.get("date") or today_bj()
                thresh = settings()["learning"]["dwell_threshold_sec"]
                if secs >= thresh:
                    ids = [r["article_id"] for r in conn.execute(
                        "SELECT article_id FROM digests WHERE date=?", (date,))]
                    for aid in ids:
                        conn.execute(
                            "INSERT INTO events(ts,article_id,type,value,digest_date)"
                            " VALUES(?,?,?,?,?)",
                            (db.utcnow(), aid, "dwell", secs, date))
                    conn.commit()
                return self._json({"ok": True, "n": secs})

            aid = int(body.get("id") or 0)
            if not aid:
                return self._json({"ok": False}, 400)
            ev = mapping[kind]
            if ev == "favorite":
                # toggle
                exists = conn.execute(
                    "SELECT id FROM events WHERE article_id=? AND type='favorite'",
                    (aid,)).fetchone()
                if exists:
                    conn.execute("DELETE FROM events WHERE article_id=? AND "
                                 "type='favorite'", (aid,))
                    conn.commit()
                    return self._json({"ok": True, "state": "off"})
            conn.execute(
                "INSERT INTO events(ts,article_id,type,value,digest_date) "
                "VALUES(?,?,?,1.0,?)", (db.utcnow(), aid, ev, today_bj()))
            conn.commit()
            return self._json({"ok": True})
        finally:
            conn.close()

    # ---- pages ------------------------------------------------------------
    def _digest(self, conn, date, active="today"):
        body = render.digest_body(conn, date, favourites(conn))
        self._send(page(conn, title=f"PM Radar · {date}", body=body,
                        date=date, active=active))

    def _go(self, conn, aid):
        r = conn.execute("SELECT url_canonical, url_raw FROM articles WHERE id=?",
                         (aid,)).fetchone()
        if not r:
            return self._send("<p>404</p>", 404)
        conn.execute("INSERT INTO events(ts,article_id,type,value,digest_date) "
                     "VALUES(?,?, 'click',1.0,?)", (db.utcnow(), aid, today_bj()))
        conn.commit()
        self.send_response(302)
        self.send_header("Location", r["url_raw"] or r["url_canonical"])
        self.end_headers()

    def _search(self, conn, q):
        q = (q or "").strip()
        if not q:
            return self._send(page(conn, title="搜索", date=today_bj(),
                                   active="today",
                                   body='<p class="empty">输入关键词搜索全部历史文章</p>'))
        try:
            rows = conn.execute(
                """SELECT a.id,a.title,a.source,a.lane,a.published_at,a.raw_summary,
                          a.source_tier
                     FROM articles_fts f JOIN articles a ON a.id=f.rowid
                    WHERE articles_fts MATCH ?
                    ORDER BY rank LIMIT 80""", (q,)).fetchall()
        except Exception:
            like = f"%{q}%"
            rows = conn.execute(
                """SELECT id,title,source,lane,published_at,raw_summary,source_tier
                     FROM articles
                    WHERE title LIKE ? OR raw_summary LIKE ? OR source LIKE ?
                    ORDER BY published_at DESC LIMIT 80""",
                (like, like, like)).fetchall()

        items = "".join(
            f'<li class="plain" data-aid="{r["id"]}"><div>'
            f'<a class="ntitle" href="/go/{r["id"]}" target="_blank" '
            f'rel="noopener">{esc(r["title"])}</a>'
            f'<div class="nmeta"><span>{esc(r["source"])}</span>'
            f'<span>{esc(to_bj(r["published_at"]))}</span></div></div></li>'
            for r in rows)
        body = (f'<h2 class="sec">搜索「{esc(q)}」<span class="n">{len(rows)} 条</span></h2>'
                f'<ol class="news">{items}</ol>'
                if rows else f'<p class="empty">没有匹配「{esc(q)}」的文章</p>')
        self._send(page(conn, title=f"搜索 {q}", body=body, date=today_bj()))

    def _pool(self, conn):
        """当日全部候选。收藏/没用按钮复用 /api/fav 与 /api/dismiss，
        点击直接进 events 表，learn.py 下次跑就吃得到。"""
        favs = {r["article_id"] for r in conn.execute(
            "SELECT DISTINCT article_id FROM events WHERE type='favorite'")}
        self._send(page(conn, title="候选池",
                        body=render_pool(conn, today_bj(), favs),
                        date=today_bj(), active="pool"))

    def _favs(self, conn):
        rows = conn.execute(
            """SELECT DISTINCT a.id,a.title,a.source,a.lane,a.published_at
                 FROM events e JOIN articles a ON a.id=e.article_id
                WHERE e.type='favorite' ORDER BY e.ts DESC""").fetchall()
        items = "".join(
            f'<li class="plain" data-aid="{r["id"]}"><div>'
            f'<a class="ntitle" href="/go/{r["id"]}" target="_blank" '
            f'rel="noopener">{esc(r["title"])}</a>'
            f'<div class="nmeta"><span>{esc(r["source"])}</span>'
            f'<span>{esc(to_bj(r["published_at"]))}</span></div></div></li>'
            for r in rows)
        body = (f'<h2 class="sec">收藏夹<span class="n">{len(rows)} 篇</span></h2>'
                f'<ol class="news">{items}</ol>' if rows
                else '<p class="empty">还没有收藏。收藏会让同类内容的权重上升。</p>')
        self._send(page(conn, title="收藏夹", body=body, date=today_bj(),
                        active="fav"))

    def _archive(self, conn):
        rows = conn.execute(
            """SELECT date, COUNT(*) n FROM digests GROUP BY date
                ORDER BY date DESC LIMIT 90""").fetchall()
        items = "".join(f'<li class="plain"><div>'
                        f'<a class="ntitle" href="/d/{r["date"]}">{r["date"]}</a>'
                        f'<div class="nmeta"><span>{r["n"]} 条</span></div></div></li>'
                        for r in rows)
        body = (f'<h2 class="sec">历史简报<span class="n">{len(rows)} 天</span></h2>'
                f'<ol class="news nonum">{items}</ol>'
                if rows else '<p class="empty">还没有历史简报</p>')
        self._send(page(conn, title="历史", body=body, date=today_bj(),
                        active="archive"))

    def _weights(self, conn):
        cfg = settings()
        L = cfg["learning"]
        out = [f'<h2 class="sec" {anchor("w-ev", "行为统计", 1, "")}>'
               f'推荐权重 · 它从你的行为里学到了什么</h2>']

        ev = conn.execute(
            "SELECT type, COUNT(*) c FROM events GROUP BY type").fetchall()
        counts = {r["type"]: r["c"] for r in ev}
        ZH = {"impression": "曝光（划过）", "click": "点开原文", "favorite": "收藏",
              "dismiss": "标记没用", "dwell": "停留", "expand": "展开摘抄"}
        out.append('<table class="w"><tr><th>行为</th><th>次数</th></tr>' + "".join(
            f'<tr><td>{esc(ZH.get(k, k))}</td><td>{v}</td></tr>'
            for k, v in counts.items()) + "</table>")
        signal = (counts.get("click", 0) + counts.get("favorite", 0)
                  + counts.get("expand", 0))
        if signal < L["min_events_to_update"]:
            out.append(
                f'<p class="note">点开原文 / 收藏 / 展开摘抄合计 <b>{signal}</b> 次，'
                f'未达 {L["min_events_to_update"]} 次门槛 —— 当前用的是<b>基线权重</b>，'
                f'维度权重一次都还没动过。<br>'
                f'达标之后也不是天天重拟：每 {L["weight_update_interval_days"]} 天'
                f'才重拟一次，取最近 {L["lookback_days"]} 天的行为。'
                f'刻意拉长是为了不被「某几天没读完」这种偶然带偏。'
                f'<br>要快点见效，去<a href="/pool">候选池</a>批量点，'
                f'那里一天有几百条可反馈。</p>')

        for lane in ("main", "news", "evergreen"):
            row = conn.execute(
                "SELECT version, ts, json, note FROM weights WHERE lane=? AND active=1"
                " ORDER BY version DESC LIMIT 1", (lane,)).fetchone()
            w = json.loads(row["json"]) if row else cfg["weights_base"][lane]
            base = cfg["weights_base"][lane]
            out.append(f'<h2 class="sec" {anchor("w-" + lane, LANE_ZH[lane] + " lane", 1, "")}'
                       f' style="margin-top:38px">{LANE_ZH[lane]} lane'
                       f'<span class="n">'
                       f'{"已学习 v" + str(row["version"]) if row else "基线权重"}'
                       f'</span></h2><table class="w">')
            for d, v in sorted(w.items(), key=lambda x: -x[1]):
                delta = v - base.get(d, 0)
                arrow = (f'<span style="color:var(--ok)">▲{delta:+.3f}</span>'
                         if delta > 0.002 else
                         f'<span style="color:var(--acc)">▼{delta:+.3f}</span>'
                         if delta < -0.002 else '')
                out.append(f'<tr><td>{DIMS_ZH.get(d, d)}</td>'
                           f'<td style="width:46%"><span class="bar" '
                           f'style="width:{v*100*2.6:.0f}px"></span> {v:.3f} {arrow}</td></tr>')
            out.append("</table>")
            if row and row["note"]:
                out.append(f'<p style="font-size:13px;color:var(--mut)">'
                           f'{esc(row["note"])}</p>')

        aff = conn.execute(
            """SELECT kind,key,alpha,beta,(alpha/(alpha+beta)) m FROM affinity
                ORDER BY m DESC""").fetchall()
        if aff:
            out.append(f'<h2 class="sec" {anchor("w-aff", "信源 / 标签亲和度", 1, len(aff))}'
                       f' style="margin-top:38px">信源 / 标签亲和度'
                       f'<span class="n">由点击、收藏与展开摘抄推断</span></h2>'
                       f'<table class="w">')
            for r in list(aff)[:10] + list(aff)[-5:]:
                out.append(f'<tr><td>{esc(r["kind"])}·{esc(r["key"])}</td>'
                           f'<td>{2*r["m"]-1:+.2f}</td></tr>')
            out.append("</table>")

        hist = conn.execute(
            "SELECT version, ts, lane, note FROM weights ORDER BY version DESC "
            "LIMIT 20").fetchall()
        if hist:
            out.append(f'<h2 class="sec" {anchor("w-hist", "变更历史", 1, len(hist))}'
                       f' style="margin-top:38px">变更历史'
                       f'<span class="n">可回滚</span></h2><table class="w">')
            for r in hist:
                out.append(
                    f'<tr><td>v{r["version"]} · {LANE_ZH.get(r["lane"], r["lane"])}'
                    f'<br><span style="color:var(--mut);font-size:12px">'
                    f'{esc(to_bj(r["ts"]))} — {esc(r["note"] or "")}</span></td>'
                    f'<td><form method="post" action="/rollback">'
                    f'<input type="hidden" name="v" value="{r["version"]}">'
                    f'</form><a href="/rollback?v={r["version"]}">回滚到这一版</a></td></tr>')
            out.append("</table>")

        self._send(page(conn, title="权重面板", body="".join(out),
                        date=today_bj(), active="weights"))


def serve(port: int | None = None) -> int:
    cfg = settings()["server"]
    ports = [port] if port else [cfg["port"], *cfg["fallback_ports"]]
    for p in ports:
        try:
            httpd = ThreadingHTTPServer((cfg["host"], p), Handler)
        except OSError:
            print(f"端口 {p} 被占用，试下一个…")
            continue
        url = f"http://{cfg['host']}:{p}"
        print(f"PM Radar 网页版已启动：{url}")
        print("按 Ctrl+C 停止。点击与收藏会被记录，用于调整推荐权重。")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止")
        return 0
    print("所有候选端口都被占用", file=sys.stderr)
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 本地网页 App")
    ap.add_argument("--port", type=int)
    ap.add_argument("--open", action="store_true", help="启动后打开浏览器")
    a = ap.parse_args()
    if a.open:
        import threading
        import webbrowser
        cfg = settings()["server"]
        threading.Timer(1.0, lambda: webbrowser.open(
            f"http://{cfg['host']}:{a.port or cfg['port']}")).start()
    return serve(a.port)


if __name__ == "__main__":
    sys.exit(main())
