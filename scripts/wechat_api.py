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
import os
import re
import subprocess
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


# 微信的限频回码。撞上它必须退避，**不能重试硬打**——公众平台的
# appmsg 接口对短时间高频拉取很敏感，硬打的下场是账号被风控，
# 而这个号是用户自己的身份注册的，赔不起。
FREQ = "freq control"


def is_freq_limited(err: str) -> bool:
    return "200013" in (err or "") or FREQ in (err or "").lower()


def health() -> tuple[bool, str]:
    """(服务在不在, 说明)。区分三种状态，因为处置完全不同：
    没起来 → 起服务；起来了没登录 → 提醒扫码；都好 → 干活。

    探活用 `/api/login/info` 而不是 searchbiz：前者只读本地 .env，
    **不花微信配额**；后者每次都要真打一次微信接口，四个号一轮下来
    白扔掉大半预算，正是这些请求把 freq control 招来的。
    """
    h = _call("/api/health", timeout=8)
    if not h:
        return False, "服务没起来（127.0.0.1:5000 连不上）"
    info = _call("/api/login/info", timeout=10)
    if not info or not info.get("success"):
        err = (info or {}).get("error") or "未登录"
        return False, f"服务在跑但未登录：{err}"
    d = info.get("data") or {}
    nick = d.get("nickname") or "?"
    exp = d.get("expire_time")
    tail = ""
    if exp:
        try:
            left = (int(exp) / 1000) - time.time()
            tail = f"，凭证还有 {left / 3600:.0f} 小时到期"
            if left < 12 * 3600:
                tail += "（快过期了，记得重新扫码）"
        except (TypeError, ValueError):
            pass
    return True, f"已登录（{nick}）{tail}"


def fakeid(account: str, conn=None) -> tuple[str, str] | None:
    """(fakeid, 实际昵称)。按昵称精确匹配，拿不准就不猜。

    结果缓存在 meta 表里。fakeid 是账号的永久标识，不会变，而每次
    searchbiz 都要花掉一次微信配额——四个号就是四次，占了本轮预算的一大半，
    正是这些白打的请求把 `ret=200013 freq control` 招来的。
    """
    if conn is not None:
        hit = conn.execute("SELECT value FROM meta WHERE key=?",
                           (f"wechat_fakeid:{account}",)).fetchone()
        if hit and hit[0]:
            fid, _, nick = (hit[0] or "").partition("|")
            if fid:
                return fid, (nick or account)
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
    fid, nick = pick.get("fakeid"), (pick.get("nickname") or account)
    if conn is not None and fid:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                     (f"wechat_fakeid:{account}", f"{fid}|{nick}"))
        conn.commit()
    return fid, nick


def articles(fid: str, *, count: int = 20) -> tuple[list[dict], str]:
    """(文章列表, 错误说明)。错误单独回传，好让调用方区分
    「这个号今天没发」和「被限频了根本没问到」——两者处置完全不同。"""
    r = _call(f"/api/public/articles?fakeid={urllib.parse.quote(fid)}"
              f"&begin=0&count={count}", timeout=60)
    if not r:
        return [], "服务无响应"
    if not r.get("success"):
        return [], r.get("error") or "未知错误"
    d = r.get("data") or {}
    return (d.get("articles") or d.get("list") or []), ""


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


# ---------------------------------------------------------------------------
# 兜底：wechat-reader（真实浏览器会话）
# ---------------------------------------------------------------------------

READER_DIR = os.path.join(os.path.expanduser("~"), "tools", "wechat-reader")
# 挂到常驻 Chrome 的调试端口。**不是 9222**——本机的 Tabbit Browser 已经占了
# 9222（占的还不是 DevTools，探 /json/version 会回 404，很容易误判成"CDP 坏了"）。
READER_CDP = os.environ.get("PMRADAR_CDP", "http://127.0.0.1:9333")
# 连着读会被微信弹验证。实测 3 秒间隔 8 篇里成 4 篇，25 秒间隔剩下 4 篇里成 3 篇。
# 这一维只能靠慢，快不了——每天要补的本来也就一两篇。
READER_GAP_SEC = 25


def full_text_via_reader(url: str, *, timeout: int = 90) -> tuple[str, str, str]:
    """(正文, 标题, 状态)。状态原样透出，便于区分"读到了"和"要你去验证"。

    为什么需要这条兜底：wechat-download-api 的 `/api/article` 对长链会撞
    「触发微信安全验证」——那道验证只有真实浏览器能过。wechat-reader 挂到
    你已登录、已验证的 Chrome 上读，返回结构化状态（ok / captcha_required /
    rate_limited），而不是静默给一段空白。

    用 attach 策略而不是 launch：launch 会另起一个干净实例，那个实例没过验证，
    等于白跑。attach 挂的是常驻的那个已验证会话。
    实测同一条长链，urllib 拿回 17.7KB 空壳，这条路拿回全文（status=ok，
    作者字段都对得上）。

    要求 Chrome 开着调试端口。没开时它返回 browser_not_ready，
    调用方据此记权限清单，不静默失败。
    """
    if not os.path.isdir(READER_DIR):
        return "", "", "not_installed"
    try:
        proc = subprocess.run(
            ["uv", "run", "wechat-reader", "read", url, "--json",
             "--strategy", "attach", "--cdp-url", READER_CDP,
             "--timeout", str(timeout)],
            cwd=READER_DIR, capture_output=True, text=True,
            encoding="utf-8", errors="ignore", timeout=timeout + 60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return "", "", "reader_failed"
    try:
        d = json.loads(proc.stdout or "{}")
    except ValueError:
        return "", "", "reader_bad_output"
    return ((d.get("content") or "").strip(), (d.get("title") or "").strip(),
            d.get("status") or "unknown")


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

    # 服务已好就把旧的告警销掉。权限清单留着过期条目比没有还糟——
    # 它会让人以为还有事没办，下次真出问题时反而不看了。
    db.clear_permission_issue(conn, "wechat_api")
    # 老的 CDP 方案已被本模块取代（那条写的是"订阅列表未接入"）
    db.clear_permission_issue(conn, "wechat_cdp")

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    found = inserted = bodies = 0
    for acct in accounts:
        got = fakeid(acct, conn)
        if not got:
            if verbose:
                print(f"  {acct}: 没搜到这个号")
            continue
        fid, nick = got
        lst, err = articles(fid, count=20)
        if not err:
            db.clear_permission_issue(conn, "wechat_freq")
        if err:
            if is_freq_limited(err):
                # 撞限频就整轮收工，不是跳过这个号继续打下一个——
                # 限频是账号级的，接着打只会让惩罚更久。
                if verbose:
                    print(f"  {nick}: 微信限频，本轮到此为止（{err}）")
                db.record_permission_issue(
                    conn, "wechat_freq", "公众号接口被微信限频",
                    "本轮没取到新文章；已有的不受影响",
                    "等 30-60 分钟自然解除。频繁触发的话，在 "
                    "~/tools/wechat-download-api/.env 配 PROXY_URLS 代理池，"
                    "或把 RSS_POLL_INTERVAL 调大")
                conn.commit()
                return dict(ok=True, msg="被限频，已退避", found=found,
                            inserted=inserted, bodies=bodies, freq=True)
            if verbose:
                print(f"  {nick}: 取列表失败 {err}")
            continue
        for a in lst:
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
            if row and row["L"] >= 400:
                continue     # 已有正文，直接跳过——**先判断再取**。
                             # 反过来写会对每篇已完成的文章白打一次微信请求，
                             # 而限频正是这么撞上的。
            body, title, _ = full_text(link)
            if not body:
                # API 撞安全验证时转真实浏览器。两个工具是互补的：
                # 前者负责"发现"（searchbiz/appmsg），后者负责"过验证拿正文"。
                time.sleep(READER_GAP_SEC)
                body, t2, st = full_text_via_reader(link)
                title = title or t2
                if body:
                    db.clear_permission_issue(conn, "wechat_reader")
                if not body and st in ("captcha_required", "browser_not_ready",
                                       "not_installed"):
                    db.record_permission_issue(
                        conn, "wechat_reader",
                        "公众号正文需要真实浏览器过一次微信验证",
                        f"长链正文取不到（{st}）；短链不受影响",
                        "开一个带调试端口的 Chrome，在里面手动打开任意一篇公众号"
                        "文章完成一次微信验证，之后本机自动复用该会话。命令："
                        'chrome.exe --remote-debugging-port=9222 '
                        '--user-data-dir="%USERPROFILE%\\.wechat-reader'
                        '\\profiles\\default"')
                    conn.commit()
            title = title or (a.get("title") or "").strip()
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
            got = fakeid(a.probe, conn)
            if not got:
                print("没搜到")
                return 1
            fid, nick = got
            print(f"{nick}  fakeid={fid}")
            lst, err = articles(fid, count=8)
            if err:
                print("  取列表失败:", err)
                if is_freq_limited(err):
                    print("  → 微信限频，等 30-60 分钟再试；别连着重试，"
                          "会让惩罚更久")
                return 1
            for x in lst:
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
