# -*- coding: utf-8 -*-
"""公众号的知乎镜像 —— 绕开微信限频拿到「今天这个号发了什么」。

**这是怎么找到的**（值得写下来，因为它推翻了我自己的一个结论）

微信公众平台的文章列表接口撞在 `ret=200013 freq control` 上，跨两天未解。
拿全新凭证（96 小时有效期）再试仍然被限 —— 说明限频**不是 token 级**的，
是账号或 IP 级的，重新扫码没用。免登录的替代逐条试过全废：

    freewechat.com   存档陈旧，卡兹克最新 mid 落后上万个
    搜狗·公众号搜索    三个号全空结果
    搜狗·文章搜索      只索引到别人提及这些号的文章，最新 2026-03
    RSSHub /wechat/* 公共实例 503 / 官方 403
    Wechat2RSS       免费列表里没有这三个号
    微信读书          接口可达，但搜的是书；私有接口体格式没摸出来

然后才想到一件本该早想到的事：**这些作者自己就在别处同步发。**
卡兹克把每篇公众号文章同步到知乎专栏，**逐日一一对应**，实测近 20 篇：

    知乎 2026-08-07 一周以后，我想我终于可以来聊聊Seedance 2.5了。
    公众号 2026-08-07 Seedance 2.5 API正式上线：从短视频思维转向电影标准

标题措辞不同（知乎那边更口语），但是同一天、同一篇。连 07-30 那篇一直卡在
微信验证码、正文取不到的 WorkBuddy 都在。

所以「公众号更新了哪些文章」这个问题，答案不一定要从微信拿。

**为什么它比公众号那条路还好**：`api/v4/members/<handle>/articles` 免限频、
正文在 `zhuanlan.zhihu.com/p/<id>` 一取就有（实测 3611 / 3082 字），
而公众号长链要挂 CDP 浏览器、间隔 25 秒、还可能撞验证码。

**代价**：要在常驻 Chrome（端口 9333）里登录一次知乎（`z_c0` cookie）。
登录态持久，掉了 `--status` 会说。

命令：
    python scripts/zhihu_mirror.py --status
    python scripts/zhihu_mirror.py --sync [--days 3]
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

# 知乎 handle → 它镜像的哪个公众号。只放**确认逐篇同步**的号：
# 猜一个「大概会同步」的号，会把不相干的内容当成公众号主文塞进直通位。
MIRRORS = {
    "Khazix": "数字生命卡兹克",
}

API = ("https://www.zhihu.com/api/v4/members/{handle}/articles"
       "?limit=20&offset=0&include=title,created,updated,url,excerpt")
ART = "https://zhuanlan.zhihu.com/p/{id}"
TIER = "S"                      # 与公众号同级：这就是同一篇文章
GAP_SEC = 3                     # 知乎没有微信那种验证码，间隔可以短


def logged_in() -> tuple[bool, str]:
    names = cdp.cookies_for("https://www.zhihu.com/", timeout=40)
    if not names:
        return False, "常驻浏览器没起来，或知乎页面打不开"
    # z_c0 是登录令牌，且是 HttpOnly —— 必须走 CDP 的 cookie 接口读，
    # 用 document.cookie 读不到，会误判成没登录（这个坑踩过）。
    return ("z_c0" in names), ("已登录" if "z_c0" in names else
                               f"未登录（有 {len(names)} 个 cookie 但没有 z_c0）")


def articles(handle: str) -> list[dict]:
    """(标题, 时间, 知乎文章 id)。不发微信请求，不占任何微信配额。"""
    html, st = cdp.fetch(API.format(handle=handle), timeout=45, settle=1.5)
    if st != "ok" or not html:
        return []
    m = re.search(r'\{".*\}', html, re.S)
    if not m:
        return []
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return []
    out = []
    for it in (d.get("data") or []):
        ts = it.get("created") or it.get("updated") or 0
        if not it.get("id") or not ts:
            continue
        out.append({"id": str(it["id"]), "title": (it.get("title") or "").strip(),
                    "excerpt": (it.get("excerpt") or "").strip(),
                    "ts": int(ts),
                    "pub": datetime.fromtimestamp(int(ts), timezone.utc)
                                   .strftime("%Y-%m-%dT%H:%M:%SZ")})
    return out


def body_of(zid: str) -> str:
    page, st = cdp.fetch(ART.format(id=zid), timeout=50, settle=3.0)
    if st != "ok" or not page:
        return ""
    body, _, _ = html_site.extract_body(page)
    return body


def sync(conn, *, days: int = 0, verbose: bool = False) -> dict:
    """`days=0` 表示不设窗口，把接口返回的全部文章都收进来。

    用户 2026-08-08 定：卡兹克**所有**知乎文章都要。他的知乎专栏就是公众号的
    完整镜像，逐日一一对应，收全等于把这个号的历史补齐；而时效闸门在
    score.py 那一侧照常生效，老文章不会挤进当日简报。"""
    ok, why = logged_in()
    if not ok:
        if verbose:
            print(f"⚠️ 知乎 {why}")
        db.record_permission_issue(
            conn, "zhihu_login", "知乎镜像需要登录态",
            f"公众号文章的知乎镜像读不到（{why}）。这是绕开微信限频的主路，"
            "缺它就只能靠 aihot 兜底发现",
            "跑 python scripts/cdp.py --show https://www.zhihu.com 把常驻浏览器"
            "唤到屏幕内，登录一次，再跑 python scripts/cdp.py --hide 送回去。"
            "注意必须在**那个**浏览器里登录——它的 cookie 跟日常浏览器是隔离的。")
        conn.commit()
        return dict(ok=False, msg=why, found=0, inserted=0, bodies=0)
    db.clear_permission_issue(conn, "zhihu_login")

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)) if days else None
    found = inserted = bodies = 0
    for handle, account in MIRRORS.items():
        for it in articles(handle):
            if cutoff and datetime.strptime(it["pub"], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc) < cutoff:
                continue
            found += 1
            url = ART.format(id=it["id"])
            canon = urlnorm.canonicalize(url)
            row = conn.execute(
                "SELECT id, LENGTH(COALESCE(body_text,'')) L FROM articles "
                "WHERE url_canonical=?", (canon,)).fetchone()
            if row and (row["L"] or 0) >= 400:
                continue
            body = body_of(it["id"])
            time.sleep(GAP_SEC)
            if row:
                if body:
                    conn.execute(
                        "UPDATE articles SET body_text=?, word_count=?, "
                        "body_confidence=0.95, quality_json=NULL WHERE id=?",
                        (body, len(body), row["id"]))
                    bodies += 1
            else:
                # source 里同时写明是哪个公众号、以及内容实际来自哪 —— 直通位靠
                # `公众号` 三个字和账号名匹配（见 score.wechat_account），
                # 而「知乎同步」几个字让人一眼看出取自镜像而非微信。
                conn.execute(
                    """INSERT OR IGNORE INTO articles
                       (url_canonical, url_raw, title, source, source_key,
                        source_tier, lane, weight_lane, published_at,
                        discovered_at, raw_summary, body_text, word_count,
                        body_confidence, auto_pass, status)
                       VALUES (?,?,?,?,?,?,?,?,?,datetime('now'),?,?,?,?,1,'new')""",
                    (canon, url, it["title"], f"公众号：{account}（知乎同步）",
                     "zhihu_" + handle.lower(), TIER, "ai", "main", it["pub"],
                     it["excerpt"], body, len(body), 0.95 if body else 0.0))
                inserted += 1
                if body:
                    bodies += 1
            conn.commit()
            if verbose:
                print(f"  [{it['pub'][:10]}] {len(body):>5}字  {it['title'][:42]}")
    if bodies:
        import textquality
        textquality.run(conn, only_unscored=True)
    return dict(ok=True, msg="ok", found=found, inserted=inserted, bodies=bodies)


def status(conn) -> int:
    ok, why = logged_in()
    print(("✅ " if ok else "❌ ") + f"知乎登录态：{why}")
    if not ok:
        print("\n要开通（必须在常驻浏览器里登录，它的 cookie 与日常浏览器隔离）：")
        print("  python scripts/cdp.py --show https://www.zhihu.com")
        print("  # 登录完")
        print("  python scripts/cdp.py --hide")
        return 1
    for handle, account in MIRRORS.items():
        arts = articles(handle)
        print(f"\n{account}（知乎 @{handle}）线上 {len(arts)} 篇：")
        for it in arts[:6]:
            print(f"   [{it['pub'][:10]}] {it['title'][:46]}")
        n = conn.execute(
            "SELECT COUNT(*) c FROM articles WHERE source_key=? "
            "AND published_at >= datetime('now','-14 day')",
            ("zhihu_" + handle.lower(),)).fetchone()["c"]
        print(f"   库里近 14 天：{n} 篇")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="公众号的知乎镜像（绕开微信限频）")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--days", type=int, default=0,
                    help="只收最近 N 天；0（默认）= 全收")
    a = ap.parse_args()
    conn = db.connect()
    db.init(conn)
    try:
        if a.sync:
            s = sync(conn, days=a.days, verbose=True)
            if not s["ok"]:
                print(f"❌ {s['msg']}")
                return 1
            print(f"\n✅ 窗口内 {s['found']} 篇 · 新入库 {s['inserted']} · "
                  f"补正文 {s['bodies']}")
            return 0
        return status(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
