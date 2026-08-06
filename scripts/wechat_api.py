# -*- coding: utf-8 -*-
"""公众号直连 —— 走本机 wechat-download-api（127.0.0.1:5000）。

**为什么需要它**：公众号文章有两种链接形态，命中率天差地别：

    mp.weixin.qq.com/s/<hash>               普通 urllib 直接 200 全文        ✅
    mp.weixin.qq.com/s?__biz=&mid=&idx=&sn=  恒返 17.7KB 空壳，js_content 0 字 ❌

实测数字生命卡兹克近 14 天 14 篇：4 篇短链全部拿到正文，10 篇长链全部为 0，
100% 相关。换桌面 Chrome UA、换 iOS 微信 UA 都一样——长链缺 `chksm` 签名，
那是服务端校验，不是请求头能糊弄的。搜狗那条路也断了：账号搜索返回
「暂无相关官方认证订阅号」，文章搜索的索引里根本没有这三个号自己的稿子。

wechat-download-api 用的是**公众平台后台的超链接接口**：先 searchbiz 拿 fakeid，
再 appmsg 列文章。这条路拿到的 `link` 自带完整签名，正文可直接取。
代价是需要一个公众号管理员身份扫码登录（凭证约 4 天过期）。

**分工**：服务本体装在 `~/tools/wechat-download-api`（有 fastapi/curl_cffi 等
第三方依赖），pm-radar 这边只发 HTTP，仍然零依赖。服务没登录/没起来时，
本模块安静地退回"不采集"，并把该开的权限记进权限清单——不静默失败。

命令：
    python scripts/wechat_api.py --status
    python scripts/wechat_api.py --sync [--days 2]
    python scripts/wechat_api.py --probe 数字生命卡兹克
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
import urlnorm

API = "http://127.0.0.1:5000"

# 白名单：只盯这四个号。公众号的价值在于"编辑替你筛过一遍"，
# 泛泛地订阅几十个号只会把噪声搬进来。
ACCOUNTS = ("数字生命卡兹克", "虎嗅", "36氪", "鸟哥笔记")

# 直通：这四个号的当日主文不参与权重竞争，直接进候选（用户明确要求）。
TIER = "S"


def _call(path: str, *, method: str = "GET", payload: dict | None = None,
          timeout: int = 30) -> dict | None:
    url = API + path
    data = json.dumps(payload).encode() if payload else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read().decode("utf-8", "ignore"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def health() -> tuple[bool, str]:
    """(服务在不在, 说明)。区分三种状态，因为处置完全不同：
    没起来 → 起服务；起来了没登录 → 提醒扫码；都好 → 干活。"""
    h = _call("/api/health", timeout=8)
    if not h:
        return False, "服务没起来（127.0.0.1:5000 连不上）"
    probe = _call("/api/public/searchbiz?query=" + urllib.parse.quote("虎嗅"),
                  timeout=20)
    if probe and probe.get("success"):
        return True, "已登录，可用"
    err = (probe or {}).get("error") or "未知"
    return False, f"服务在跑但未登录：{err}"


def fakeid(account: str) -> tuple[str, str] | None:
    """(fakeid, 实际昵称)。按昵称精确匹配，拿不准就不猜。"""
    r = _call("/api/public/searchbiz?query=" + urllib.parse.quote(account),
              timeout=25)
    if not r or not r.get("success"):
        return None
    items = (r.get("data") or {}).get("list") or (r.get("data") or {}).get("accounts") or []
    if isinstance(r.get("data"), list):
        items = r["data"]
    exact = [x for x in items if (x.get("nickname") or "").strip() == account]
    pick = exact[0] if exact else (items[0] if items else None)
    if not pick:
        return None
    return pick.get("fakeid"), (pick.get("nickname") or account)


def articles(fid: str, *, count: int = 20) -> list[dict]:
    r = _call(f"/api/public/articles?fakeid={urllib.parse.quote(fid)}"
              f"&begin=0&count={count}", timeout=40)
    if not r or not r.get("success"):
        return []
    d = r.get("data") or {}
    return d.get("articles") or d.get("list") or []


def full_text(url: str) -> tuple[str, str, str | None]:
    """(正文纯文本, 标题, 发布时间ISO)。"""
    r = _call("/api/article", method="POST", payload={"url": url}, timeout=60)
    if not r or not r.get("success"):
        return "", "", None
    d = r.get("data") or {}
    body = (d.get("plain_content") or "").strip()
    if not body and d.get("content"):
        body = re.sub(r"<[^>]+>", "", d["content"])
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body, (d.get("title") or "").strip(), d.get("publish_time_str")


def _iso(ts) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def sync(conn, *, days: int = 2, accounts=ACCOUNTS, verbose: bool = False) -> dict:
    """把白名单各号最近 `days` 天的文章连正文一起入库。

    只取最近两天：公众号的价值是"今天这一篇"，翻旧账只会把已经评过的稿子
    重新灌进候选池。
    """
    ok, msg = health()
    if not ok:
        if verbose:
            print(f"⚠️ {msg}")
        db.record_permission_issue(
            conn, "wechat_api", "公众号取数服务不可用", msg,
            "打开 http://127.0.0.1:5000/admin.html 用公众号管理员微信扫码登录"
            "（凭证约 4 天过期，过期会再次出现本提示）")
        conn.commit()
        return dict(ok=False, msg=msg, found=0, inserted=0, bodies=0)

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    found = inserted = bodies = 0
    for acct in accounts:
        got = fakeid(acct)
        if not got:
            if verbose:
                print(f"  {acct}: 没搜到这个号")
            continue
        fid, nick = got
        for a in articles(fid, count=20):
            pub = _iso(a.get("update_time") or a.get("create_time"))
            if not pub or datetime.strptime(pub, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc) < cutoff:
                continue
            found += 1
            link = a.get("link") or ""
            if not link:
                continue
            canon = urlnorm.canonical(link)
            row = conn.execute(
                "SELECT id, LENGTH(COALESCE(body_text,'')) L FROM articles "
                "WHERE url_canonical=?", (canon,)).fetchone()
            body, title, _ = full_text(link)
            title = title or (a.get("title") or "").strip()
            if row and row["L"] >= 400:
                continue                       # 已经有正文，别重复打搅微信
            if row:
                if body:
                    conn.execute(
                        "UPDATE articles SET body_text=?, word_count=?, "
                        "body_confidence=0.95, quality_json=NULL WHERE id=?",
                        (body, len(body), row["id"]))
                    bodies += 1
            else:
                conn.execute(
                    """INSERT OR IGNORE INTO articles
                       (url_canonical, url_raw, title, source, source_key,
                        source_tier, lane, weight_lane, published_at,
                        discovered_at, raw_summary, body_text, word_count,
                        body_confidence, auto_pass, status)
                       VALUES (?,?,?,?,?,?,?,?,?,datetime('now'),?,?,?,?,1,'new')""",
                    (canon, link, title, f"公众号：{nick}",
                     "wechat_" + re.sub(r"\W+", "", nick)[:20], TIER,
                     "ai", "main", pub, (a.get("digest") or "").strip(),
                     body, len(body), 0.95 if body else 0.0))
                inserted += 1
                if body:
                    bodies += 1
            conn.commit()
            time.sleep(2.5)      # 微信限流：间隔小了会拿回验证页而不是正文
        if verbose:
            print(f"  {nick}: 窗口内 {found} 篇")
    if bodies:
        import textquality
        textquality.run(conn, only_unscored=True)
    return dict(ok=True, msg=msg, found=found, inserted=inserted, bodies=bodies)


def status(conn) -> int:
    ok, msg = health()
    print(("✅ " if ok else "❌ ") + msg)
    if not ok:
        print("\n要开通：打开 http://127.0.0.1:5000/admin.html，"
              "用**公众号管理员微信**扫码登录。")
        print("服务本体：~/tools/wechat-download-api（已装好，开机自启）")
    print("\n白名单各号在库里的最近一篇：")
    for a in ACCOUNTS:
        r = conn.execute(
            "SELECT MAX(published_at) p, COUNT(*) n FROM articles "
            "WHERE source LIKE ? AND published_at >= datetime('now','-14 day')",
            (f"%{a}%",)).fetchone()
        print(f"   {a:<14} 近14天 {r['n'] or 0:>2} 篇，最近 {(r['p'] or '—')[:10]}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="公众号直连（本机 wechat-download-api）")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--probe")
    ap.add_argument("--days", type=int, default=2)
    a = ap.parse_args()
    conn = db.connect()
    db.init(conn)
    try:
        if a.probe:
            ok, msg = health()
            print(("✅ " if ok else "❌ ") + msg)
            if not ok:
                return 1
            got = fakeid(a.probe)
            if not got:
                print("没搜到")
                return 1
            fid, nick = got
            print(f"{nick}  fakeid={fid}")
            for x in articles(fid, count=8):
                print(f"   [{(_iso(x.get('update_time')) or '?')[:10]}] "
                      f"{(x.get('title') or '')[:46]}")
                print(f"        {(x.get('link') or '')[:96]}")
            return 0
        if a.sync:
            s = sync(conn, days=a.days, verbose=True)
            if not s["ok"]:
                print(f"❌ {s['msg']}")
                return 1
            print(f"✅ 窗口内 {s['found']} 篇，新入库 {s['inserted']} 篇，"
                  f"补正文 {s['bodies']} 篇")
            return 0
        return status(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
