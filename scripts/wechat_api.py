# -*- coding: utf-8 -*-
"""公众号读取 —— 标准工作流（走本机 wechat-download-api，127.0.0.1:5000）。

**要解决的到底是什么**：公众号文章有两种链接形态，命中率天差地别：

    mp.weixin.qq.com/s/<hash>               普通 urllib 直接 200 全文        ✅
    mp.weixin.qq.com/s?__biz=&mid=&idx=&sn=  恒返 17.7KB 空壳，js_content 0 字 ❌

实测数字生命卡兹克近 14 天 14 篇：4 篇短链全部拿到正文，10 篇长链全部为 0，
100% 相关。换桌面 Chrome UA、换 iOS 微信 UA 都一样——长链缺 `chksm` 签名，
那是服务端校验，不是请求头能糊弄的。搜狗那条路也断了：账号搜索返回
「暂无相关官方认证订阅号」，文章搜索的索引里根本没有这三个号自己的稿子。


标准工作流：发现三级 + 取正文四级
=================================

**A · 订阅对账**（0 次微信请求）
    GET  /api/rss/subscriptions       白名单缺谁补谁，幂等
    POST /api/rss/subscribe           用缓存的 fakeid，不重新搜

**B · 发现「今天这个号发了什么」**——从零成本的那级开始，够了就停

    B1  本地缓存  GET /api/feed/articles.json      **0 次微信请求**
        服务自带的后台轮询器每 30 分钟替我们跟微信打一次交道，
        结果落在它自己的 SQLite 里。pm-radar 读缓存，不自己去打。
    B2  库内已有  articles 表里的 mp.weixin 条目
        aihot 本来就会带公众号链接进来（卡兹克近 14 天 11 篇全部经此入库）。
    B3  直连补漏  GET /api/public/articles（appmsg）
        只在 B1+B2 都没给出该号当日文章时才打，**且每号每天最多 1 次**。

    为什么把直连压到最后：appmsg / appmsgpublish 两个列表接口都对短时高频
    极其敏感，撞上 `ret=200013 freq control` 后是**账号级**惩罚，实测跨 24 小时
    未解——而这个号是用户本人身份注册的，赔不起。每号每日 1 次的预算记在
    meta 表里，跨进程、跨重启都算数。

**C · 取正文**——同样是先便宜的

    C1  短链         urllib 直取
    C2  长链         POST /api/article（服务端 curl_cffi，带 Chrome TLS 指纹）
    C3  长链兜底     wechat-reader 挂 CDP 的真实已登录 Chrome，间隔 25 秒
    C4  标题配镜像   wechat_resolve.py 去公开网络找整篇转载

**分工**：服务本体装在 `~/tools/wechat-download-api`（有 fastapi/curl_cffi 等
第三方依赖），pm-radar 这边只发 HTTP，仍然零依赖。服务没登录/没起来时，
本模块安静地退回"不采集"，并把该开的权限记进权限清单——不静默失败。

命令：
    python scripts/wechat_api.py --status          体检：服务/登录/订阅/各号最近一篇
    python scripts/wechat_api.py --sync [--days 2] 走一遍完整工作流
    python scripts/wechat_api.py --fill-bodies     只补正文（C 阶梯），不碰发现
    python scripts/wechat_api.py --probe 虎嗅      单号直连诊断（会花配额）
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


SERVICE_TASK = "PMRadar-WeChatAPI"


def wake_service(*, wait_sec: int = 25) -> bool:
    """服务掉了就地拉起来，别干等 30 分钟的自愈触发器。

    实测这个进程会不定期以 `-1073741510`（STATUS_CONTROL_C_EXIT）退出，
    原因还没查到。计划任务的 30 分钟重复触发器最终会把它拉回来，但 07:40 的
    daily 跑到 wechat 阶段时如果正好在窗口里，这一天的公众号就白丢了——
    而重启的代价只有几秒。`schtasks /Run` 起的进程脱离当前会话，
    用 Start-Process 起的会跟着会话一起死（这个坑踩过）。
    """
    try:
        subprocess.run(["schtasks", "/Run", "/TN", SERVICE_TASK],
                       capture_output=True, timeout=20,
                       **_bootstrap.no_window())
    except (OSError, subprocess.TimeoutExpired):
        return False
    for _ in range(wait_sec):
        time.sleep(1)
        if _call("/api/health", timeout=3):
            return True
    return False


def health(*, autostart: bool = True) -> tuple[bool, str]:
    """(服务在不在, 说明)。区分三种状态，因为处置完全不同：
    没起来 → 起服务；起来了没登录 → 提醒扫码；都好 → 干活。

    探活用 `/api/login/info` 而不是 searchbiz：前者只读本地 .env，
    **不花微信配额**；后者每次都要真打一次微信接口，四个号一轮下来
    白扔掉大半预算，正是这些请求把 freq control 招来的。
    """
    h = _call("/api/health", timeout=8)
    if not h and autostart:
        h = _call("/api/health", timeout=8) if wake_service() else None
    if not h:
        return False, "服务没起来（127.0.0.1:5000 连不上，自动拉起也没成功）"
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
    """B3 · 直连 appmsg。(文章列表, 错误说明)。

    错误单独回传，好让调用方区分「这个号今天没发」和「被限频了根本没问到」——
    两者处置完全不同：前者是正常的，后者要退避并告诉用户。
    """
    r = _call(f"/api/public/articles?fakeid={urllib.parse.quote(fid)}"
              f"&begin=0&count={count}", timeout=60)
    if not r:
        return [], "服务无响应"
    if not r.get("success"):
        return [], r.get("error") or "未知错误"
    d = r.get("data") or {}
    return (d.get("articles") or d.get("list") or []), ""


# ---------------------------------------------------------------------------
# A · 订阅对账（0 次微信请求）
# ---------------------------------------------------------------------------

def subscriptions() -> list[dict]:
    r = _call("/api/rss/subscriptions", timeout=15)
    return (r or {}).get("data") or []


def ensure_subscribed(conn, accounts=None) -> dict:
    """把白名单补齐到服务的订阅列表里。已订阅的**一次微信请求都不花**。

    订阅之后，服务自带的后台轮询器（RSS_POLL_INTERVAL，本机 1800 秒）会替
    我们定时拉列表并缓存正文。这是整套流程里唯一该跟微信高频打交道的地方——
    它有自己的退避和黑名单，比 pm-radar 每天现打要稳。
    """
    accounts = accounts or ACCOUNTS
    have = {(s.get("nickname") or "") for s in subscriptions()}
    added, missing = [], []
    for a in accounts:
        # 昵称不一定字字相等：虎嗅的号叫「虎嗅APP」，36氪就叫「36氪」。
        if any(a in n or n in a for n in have if n):
            continue
        got = fakeid(a, conn)          # 命中 meta 缓存时同样是 0 次微信请求
        if not got:
            missing.append(a)
            continue
        fid, nick = got
        r = _call("/api/rss/subscribe", method="POST", timeout=20,
                  payload={"fakeid": fid, "nickname": nick})
        (added if (r or {}).get("success") else missing).append(nick)
    return {"added": added, "missing": missing, "total": len(have) + len(added)}


# ---------------------------------------------------------------------------
# B1 · 本地缓存（0 次微信请求）
# ---------------------------------------------------------------------------

def feed(*, since: int = 0, fid: str | None = None, limit: int = 200) -> list[dict]:
    """服务已抓好、落在它自己 SQLite 里的文章元数据。**不打微信**。

    每条带 `content_fetched`：轮询器开了 RSS_FETCH_FULL_CONTENT 时正文也一并
    存了，取正文时就不必再走 C 阶梯。
    """
    q = f"/api/feed/articles.json?since={int(since)}&limit={int(limit)}"
    if fid:
        q += "&fakeid=" + urllib.parse.quote(fid)
    r = _call(q, timeout=30)
    return (r or {}).get("articles") or []


# ---------------------------------------------------------------------------
# B3 的预算闸：每号每天最多 1 次直连
# ---------------------------------------------------------------------------

def _budget_take(conn, account: str, *, per_day: int = 1) -> bool:
    """今天这个号还能不能再直连一次。记在 meta 表，跨进程跨重启都算数。

    没有这道闸的话，一次失败的 daily 重跑就会把四个号各再打一遍，而限频
    恰恰是这么攒出来的——单次请求无辜，累计频率不无辜。
    """
    day = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    key = f"wechat_budget:{day}:{account}"
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    used = int((row[0] if row else "0") or 0)
    if used >= per_day:
        return False
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                 (key, str(used + 1)))
    conn.commit()
    return True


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
            **_bootstrap.no_window())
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


def _acct_of(nick: str) -> str:
    """服务给的昵称 → 白名单里的名字（虎嗅的号叫「虎嗅APP」）。"""
    for a in ACCOUNTS:
        if a in (nick or "") or (nick or "") in a:
            return a
    return nick or ""


def _upsert(conn, *, link: str, title: str, digest: str, pub: str, nick: str,
            body: str = "") -> tuple[int | None, bool]:
    """(article_id, 是否新入库)。已有正文的不覆盖。"""
    canon = urlnorm.canonical(link)
    row = conn.execute(
        "SELECT id, LENGTH(COALESCE(body_text,'')) L FROM articles "
        "WHERE url_canonical=?", (canon,)).fetchone()
    if row:
        if body and (row["L"] or 0) < len(body):
            conn.execute(
                "UPDATE articles SET body_text=?, word_count=?, "
                "body_confidence=0.95, quality_json=NULL WHERE id=?",
                (body, len(body), row["id"]))
            conn.commit()
        return row["id"], False
    conn.execute(
        """INSERT OR IGNORE INTO articles
           (url_canonical, url_raw, title, source, source_key,
            source_tier, lane, weight_lane, published_at,
            discovered_at, raw_summary, body_text, word_count,
            body_confidence, auto_pass, status)
           VALUES (?,?,?,?,?,?,?,?,?,datetime('now'),?,?,?,?,1,'new')""",
        (canon, link, title, f"公众号：{nick}",
         "wechat_" + re.sub(r"\W+", "", nick)[:20], TIER,
         "ai", "main", pub, digest, body, len(body), 0.95 if body else 0.0))
    conn.commit()
    got = conn.execute("SELECT id FROM articles WHERE url_canonical=?",
                       (canon,)).fetchone()
    return (got["id"] if got else None), True


def discover(conn, *, days: int = 2, accounts=ACCOUNTS,
             verbose: bool = False) -> dict:
    """B 阶梯：搞清楚白名单各号最近 `days` 天发了什么。

    返回 {account: [item…]}，item 用统一形状 {link,title,digest,pub,nick,body}。
    只取最近两天：公众号的价值是"今天这一篇"，翻旧账只会把已经评过的稿子
    重新灌进候选池。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    since = int(cutoff.timestamp())
    out: dict[str, list[dict]] = {a: [] for a in accounts}
    freq_hit = False

    # --- B1 本地缓存：0 次微信请求 -----------------------------------------
    for it in feed(since=since, limit=200):
        acct = _acct_of(it.get("nickname") or "")
        if acct not in out or not it.get("link"):
            continue
        out[acct].append({
            "link": it["link"], "title": (it.get("title") or "").strip(),
            "digest": (it.get("digest") or "").strip(),
            "pub": _iso(it.get("publish_time")) or "",
            "nick": it.get("nickname") or acct, "body": ""})
    n_b1 = sum(len(v) for v in out.values())
    if verbose:
        print(f"  B1 本地缓存：{n_b1} 篇（0 次微信请求）")

    # --- B2 库内已有：aihot 早就把公众号链接带进来了 ------------------------
    # 判据必须盯 mp.weixin 的链接，不能只看 source 里有没有这个名字——
    # 虎嗅官网的稿子 source 也含"虎嗅"，拿它当"公众号已覆盖"会把 B3 永久关掉。
    iso_cut = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    covered = {}
    for acct in accounts:
        covered[acct] = conn.execute(
            "SELECT COUNT(*) c FROM articles "
            " WHERE url_canonical LIKE '%mp.weixin.qq.com%'"
            "   AND source LIKE ? AND published_at >= ?",
            (f"%{acct}%", iso_cut)).fetchone()["c"]
    if verbose:
        print("  B2 库内已有：" + " · ".join(
            f"{a} {covered[a]}" for a in accounts))

    # --- B3 直连补漏：只给「B1/B2 都空」的号，且每号每天 1 次 ---------------
    for acct in accounts:
        if out.get(acct) or covered.get(acct):
            continue
        if not _budget_take(conn, acct):
            if verbose:
                print(f"  B3 {acct}：今日直连预算已用完，跳过")
            continue
        got = fakeid(acct, conn)
        if not got:
            if verbose:
                print(f"  B3 {acct}：没搜到这个号")
            continue
        fid, nick = got
        lst, err = articles(fid, count=10)
        if err:
            if is_freq_limited(err):
                # 撞限频就整轮收工，不是跳过这个号继续打下一个——
                # 限频是账号级的，接着打只会让惩罚更久。
                freq_hit = True
                if verbose:
                    print(f"  B3 {nick}：微信限频，直连这一级到此为止（{err}）")
                break
            if verbose:
                print(f"  B3 {nick}：取列表失败 {err}")
            continue
        for a in lst:
            pub = _iso(a.get("update_time") or a.get("create_time"))
            if not pub or datetime.strptime(pub, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc) < cutoff or not a.get("link"):
                continue
            out[acct].append({
                "link": a["link"], "title": (a.get("title") or "").strip(),
                "digest": (a.get("digest") or "").strip(), "pub": pub,
                "nick": nick, "body": ""})
        if verbose:
            print(f"  B3 {nick}：直连取到 {len(out[acct])} 篇")
    return {"items": out, "freq": freq_hit}


# ---------------------------------------------------------------------------
# 虎嗅 / 36氪：公众号只用来回答「今天选了哪篇」，正文去库里配官网的稿子
# ---------------------------------------------------------------------------

# 只有官网也在抓的号才有得配。卡兹克只发公众号，配不了，正文得走 C 阶梯。
SITE_KEYS = {"虎嗅": ("huxiu", "huxiu_mirror"), "36氪": ("36kr", "36kr_hot")}
_MATCH_MIN = 0.62      # 与 wechat_resolve 同一条线，见那里的说明


def match_site_copy(conn, acct: str, title: str, *, days: int = 3) -> tuple:
    """公众号标题 → 库里同一家官网的那篇稿子。(article_id, 相似度, 标题)。

    **这是整套方案里最省的一环：0 次网络请求。**
    虎嗅和 36氪 的公众号推的就是自家官网发过的稿，而官网那份我们早就抓了全文
    （近 14 天各 291、231 篇）。所以微信那边只需要回答「今天选了哪篇」这一个问题，
    正文根本不用再去网上取——既不碰文章页（那是风控的来源），也不占配额。

    标题要过相似度闸：公众号标题和官网标题经常不完全一致（加前缀、换标点、
    截断），但也不能只看关键词——宁可配不上留空，也不能张冠李戴。
    """
    keys = SITE_KEYS.get(acct)
    if not keys or not title:
        return None, 0.0, ""
    import wechat_resolve
    rows = conn.execute(
        "SELECT id, title FROM articles WHERE source_key IN (%s) "
        "  AND published_at >= datetime('now', ?)"
        % ",".join("?" * len(keys)), (*keys, f"-{days} day")).fetchall()
    best, score, btitle = None, 0.0, ""
    for r in rows:
        s = wechat_resolve.title_match(title, r["title"] or "")
        if s > score:
            best, score, btitle = r["id"], s, r["title"]
    return (best, score, btitle) if score >= _MATCH_MIN else (None, score, btitle)


def record_pick(conn, acct: str, article_id: int, why: str) -> None:
    """记下「今天这个号选的是这篇」。score.allocate 读它来定直通位。

    存在 meta 里按天存：这是当天的编辑信号，不是文章的属性，
    塞进 articles 表会让「哪天被选中的」这件事无处安放。
    """
    day = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)",
                 (f"wechat_pick:{day}:{acct}", f"{article_id}|{why}"))
    conn.commit()


def get_pick(conn, acct: str, day: str | None = None):
    day = day or (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    row = conn.execute("SELECT value FROM meta WHERE key=?",
                       (f"wechat_pick:{day}:{acct}",)).fetchone()
    if not row or not row[0]:
        return None, ""
    aid, _, why = (row[0] or "").partition("|")
    return (int(aid) if aid.isdigit() else None), why


def _fetch_body(conn, link: str, *, verbose: bool = False) -> tuple[str, str]:
    """C 阶梯：拿一篇的正文。(正文, 走的是哪一级)。

    C2 服务端 → C3 真实浏览器。C1（短链 urllib）已经被 C2 覆盖：服务端对短链
    同样是一次直取，没必要在 pm-radar 这边再实现一遍。C4（镜像站）留给
    wechat_resolve.py，那条路要跑搜索引擎，慢且另有限流，不适合放在这里。
    """
    body, _, _ = full_text(link)
    if body:
        return body, "C2/服务端"
    # API 撞安全验证时转真实浏览器。两个工具是互补的：
    # 前者负责"发现"（searchbiz/appmsg），后者负责"过验证拿正文"。
    time.sleep(READER_GAP_SEC)
    body, _, st = full_text_via_reader(link)
    if body:
        db.clear_permission_issue(conn, "wechat_reader")
        return body, "C3/浏览器"
    if st in ("captcha_required", "browser_not_ready", "not_installed"):
        db.record_permission_issue(
            conn, "wechat_reader",
            "公众号正文需要真实浏览器过一次微信验证",
            f"长链正文取不到（{st}）；短链不受影响",
            "确认 PMRadar-Chrome 计划任务在跑（schtasks /Run /TN PMRadar-Chrome），"
            "在那个 Chrome 里手动打开任意一篇公众号文章完成一次微信验证，"
            "之后本机自动复用该会话。调试端口 9333（9222 被 Tabbit 占着）。")
        conn.commit()
    if verbose:
        print(f"     正文取不到（{st}）")
    return "", st


def fill_bodies(conn, *, days: int = 3, limit: int = 12, accounts=ACCOUNTS,
                verbose: bool = False) -> dict:
    """只跑 C 阶梯：把库里缺正文的公众号长链补上。

    单独成命令，是因为它和"发现"的失败模式完全不同——发现受账号级限频，
    正文受单篇验证码。限频时发现全废，正文照样能补。
    """
    like = " OR ".join(["source LIKE ?"] * len(accounts))
    rows = conn.execute(
        f"""SELECT id, url_raw, url_canonical, title FROM articles
             WHERE url_canonical LIKE '%mp.weixin.qq.com%'
               AND LENGTH(COALESCE(body_text,'')) < 400
               AND published_at >= datetime('now', ?)
               AND ({like})
             ORDER BY published_at DESC LIMIT ?""",
        (f"-{days} day", *[f"%{a}%" for a in accounts], limit)).fetchall()
    filled, tried = 0, 0
    for r in rows:
        tried += 1
        body, how = _fetch_body(conn, r["url_raw"] or r["url_canonical"],
                                verbose=verbose)
        if body:
            conn.execute(
                "UPDATE articles SET body_text=?, word_count=?, "
                "body_confidence=0.95, quality_json=NULL WHERE id=?",
                (body, len(body), r["id"]))
            conn.commit()
            filled += 1
            if verbose:
                print(f"     ✅ {len(body):>5} 字 [{how}] {r['title'][:38]}")
    if filled:
        import textquality
        textquality.run(conn, only_unscored=True)
    return {"tried": tried, "filled": filled}


def sync(conn, *, days: int = 2, accounts=ACCOUNTS, verbose: bool = False) -> dict:
    """完整工作流：订阅对账 → 发现（B1→B3）→ 入库 → 取正文（C2→C3）。"""
    ok, msg = health()
    if not ok:
        if verbose:
            print(f"⚠️ {msg}")
        db.record_permission_issue(
            conn, "wechat_api", "公众号取数服务不可用", msg,
            "打开 http://127.0.0.1:5000/admin.html 用公众号管理员微信扫码登录"
            "（凭证约 4 天过期，过期会再次出现本提示）。服务没起来时先跑 "
            "schtasks /Run /TN PMRadar-WeChatAPI")
        conn.commit()
        return dict(ok=False, msg=msg, found=0, inserted=0, bodies=0)

    # 服务已好就把旧的告警销掉。权限清单留着过期条目比没有还糟——
    # 它会让人以为还有事没办，下次真出问题时反而不看了。
    db.clear_permission_issue(conn, "wechat_api")
    db.clear_permission_issue(conn, "wechat_cdp")

    sub = ensure_subscribed(conn, accounts)
    if verbose and sub["added"]:
        print(f"  A 新订阅：{'、'.join(sub['added'])}")

    d = discover(conn, days=days, accounts=accounts, verbose=verbose)
    if d["freq"]:
        db.record_permission_issue(
            conn, "wechat_freq", "公众号列表接口被微信限频",
            "「今天这个号发了什么」这一步暂时问不到；已入库的文章和正文补全"
            "都不受影响",
            "等 30-60 分钟自然解除；跨天仍未解说明惩罚较重，"
            "在 ~/tools/wechat-download-api/.env 配 PROXY_URLS 代理池"
            "（README 建议 2-3 个），或把 RSS_POLL_INTERVAL 调大")
    else:
        db.clear_permission_issue(conn, "wechat_freq")

    found = inserted = picks = 0
    for acct, items in d["items"].items():
        # 虎嗅 / 36氪：不入库、不取正文，只把「今天选了哪篇」配到官网那份稿子上。
        # 它们的公众号推的就是自家官网发过的文章，官网那份我们早有全文；
        # 再把公众号版本单独入一遍库只会制造重复，还得为正文多打一轮微信请求。
        if acct in SITE_KEYS:
            for it in sorted(items, key=lambda x: x["pub"], reverse=True):
                aid, sim, mt = match_site_copy(conn, acct, it["title"])
                if aid:
                    record_pick(conn, acct, aid,
                                f"{acct} 公众号当日主文（正文取自官网同一篇）")
                    picks += 1
                    if verbose:
                        print(f"  {acct}: 公众号选的是《{it['title'][:28]}》"
                              f" → 配上官网《{mt[:28]}》(相似 {sim:.2f})")
                    break
                if verbose:
                    print(f"  {acct}: 《{it['title'][:28]}》在库里配不到官网稿"
                          f"（最高相似 {sim:.2f}，门槛 {_MATCH_MIN}）")
            continue
        for it in items:
            found += 1
            _, new = _upsert(conn, link=it["link"], title=it["title"],
                             digest=it["digest"], pub=it["pub"],
                             nick=it["nick"], body=it.get("body") or "")
            inserted += 1 if new else 0
        if verbose and items:
            print(f"  {acct}: 窗口内 {len(items)} 篇")

    b = fill_bodies(conn, days=max(days, 3), accounts=accounts, verbose=verbose)
    return dict(ok=True, msg=msg, found=found, inserted=inserted,
                bodies=b["filled"], picks=picks, freq=d["freq"],
                subs=sub["total"])


# ---------------------------------------------------------------------------
# 通道诊断：把 2026-08-08 那轮实测固化下来，别再重新试一遍
# ---------------------------------------------------------------------------

# 每一条都实测过。结论写在这里，是为了让下一个人（或下一个 agent）不必重蹈：
# 「找一个不用登录就能知道某公众号今天发了什么的渠道」这件事，目前无解。
CHANNELS = [
    ("公众平台 appmsg", "需公众号扫码",
     "唯一权威来源。当前撞 ret=200013 freq control；searchbiz 正常，只有列表接口被限"),
    ("公众平台 appmsgpublish", "需公众号扫码",
     "服务自带轮询器走这条，同一个限频桶，一起被限"),
    ("freewechat.com", "免登录",
     "❌ 存档陈旧。卡兹克最新 mid 2647674520，而库里 08-07 那篇是 2647685043，落后上万"),
    ("搜狗·公众号搜索", "免登录",
     "❌ 三个号全返回空结果（页面可达，但索引里没有）"),
    ("搜狗·文章搜索", "免登录",
     "❌ 只索引到别人提及这些号的文章，最新 2026-03；该号自己的稿子不在索引里"),
    ("微信读书 wx_search_broker_proxy", "需微信读书扫码",
     "⭕ 接口可达且返回 200，但无 wr_vid cookie 时回 -2010 用户不存在。"
     "**不同服务、不同鉴权、不同限频桶** —— 限频若长期不解，这是首选备胎"),
    ("wechat-article-exporter", "需公众号扫码",
     "❌ 走的还是公众平台扫码，与 appmsg 同一个桶，解决不了限频"),
    ("RSSHub /wechat/*", "免登录",
     "❌ 公共实例 503 / 官方实例 403"),
    ("aihot 聚合", "免登录",
     "✅ 一直在用。卡兹克近 14 天 11 篇全部经此入库 —— 对这个号，发现其实不缺"),
    ("虎嗅/36氪 官网", "免登录",
     "✅ 内容不缺（近 14 天各 328/231 篇）。缺的只是「公众号选了哪篇」这个编辑信号，"
     "已用各家自己的榜（虎嗅阅读量 / 36氪热榜）顶替，标注写明是替补"),
]


def diagnose() -> int:
    ok, msg = health(autostart=False)
    print(("✅ " if ok else "❌ ") + f"取数服务：{msg}\n")
    print(f"{'通道':<34}{'门槛':<16}结论")
    print("-" * 100)
    for name, gate, note in CHANNELS:
        print(f"{name:<34}{gate:<16}{note}")
    print("\n实测时间 2026-08-08。要重测某一条，看 git log 里那次 commit 的做法。")
    print("\n结论：**不存在免登录、且能拿到当日更新的渠道。** 剩下的路都要一次人工登录：")
    print("  A) 重扫公众平台二维码 → http://127.0.0.1:5000/admin.html")
    print("     顺带刷新凭证（约 4 天过期）。若限频是 token 级的，这一下就解了；")
    print("     若是账号/IP 级的，没用 —— 但成本只有扫一次码，值得先试")
    print("  B) 在常驻 Chrome 里登录微信读书 → https://weread.qq.com")
    print("     换一个完全不同的服务和限频桶，会话较持久；代价是要另写一套解析")
    return 0 if ok else 1


def status(conn) -> int:
    ok, msg = health()
    print(("✅ " if ok else "❌ ") + msg)
    if not ok:
        print("\n要开通：先 schtasks /Run /TN PMRadar-WeChatAPI 起服务，"
              "再打开 http://127.0.0.1:5000/admin.html，"
              "用**公众号管理员微信**扫码登录。")
        print("服务本体：~/tools/wechat-download-api（已装好，登录自启）")

    subs = subscriptions()
    poll = _call("/api/rss/status", timeout=10) or {}
    pd = (poll.get("data") or {})
    print(f"\nA 订阅：{len(subs)} 个 · 后台轮询器 "
          f"{'在跑' if pd.get('running') else '没跑'}"
          f"（间隔 {pd.get('poll_interval', '?')} 秒）")
    for s in subs:
        lp = s.get("last_poll")
        when = (datetime.fromtimestamp(int(lp), timezone(timedelta(hours=8)))
                .strftime("%m-%d %H:%M") if lp else "—")
        print(f"   {(s.get('nickname') or '?'):<14} 缓存 "
              f"{s.get('article_count', 0):>3} 篇，最近轮询 {when}")
    miss = [a for a in ACCOUNTS
            if not any(a in (s.get("nickname") or "") or
                       (s.get("nickname") or "") in a for s in subs)]
    if miss:
        print(f"   ⚠️ 未订阅：{'、'.join(miss)}（--sync 会自动补）")

    print("\nB 库里各号的公众号原文（近 14 天，只算 mp.weixin 链接）：")
    for a in ACCOUNTS:
        r = conn.execute(
            "SELECT COUNT(*) n, SUM(LENGTH(COALESCE(body_text,''))>=400) b, "
            "       MAX(published_at) p FROM articles "
            " WHERE url_canonical LIKE '%mp.weixin.qq.com%' AND source LIKE ?"
            "   AND published_at >= datetime('now','-14 day')",
            (f"%{a}%",)).fetchone()
        n = r["n"] or 0
        print(f"   {a:<14} {n:>2} 篇 · 有正文 {r['b'] or 0:>2} · "
              f"最近 {(r['p'] or '—')[:10]}")
        if not n:
            other = conn.execute(
                "SELECT COUNT(*) n FROM articles WHERE source LIKE ? "
                "AND published_at >= datetime('now','-14 day')",
                (f"%{a}%",)).fetchone()["n"]
            if other:
                print(f"      （官网/镜像渠道另有 {other} 篇，内容不缺，"
                      f"缺的是「公众号选了哪篇」这个编辑信号）")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="公众号直连（本机 wechat-download-api）")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--fill-bodies", action="store_true",
                    help="只跑 C 阶梯补正文，不碰发现（限频时照样能用）")
    ap.add_argument("--diagnose", action="store_true",
                    help="列出所有取数通道的实测结论（不发请求）")
    ap.add_argument("--probe")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--limit", type=int, default=12)
    a = ap.parse_args()
    conn = db.connect()
    db.init(conn)
    try:
        if a.diagnose:
            return diagnose()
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
        if a.fill_bodies:
            s = fill_bodies(conn, days=max(a.days, 3), limit=a.limit,
                            verbose=True)
            print(f"✅ 补正文 {s['filled']}/{s['tried']}")
            return 0
        if a.sync:
            s = sync(conn, days=a.days, verbose=True)
            if not s["ok"]:
                print(f"❌ {s['msg']}")
                return 1
            print(f"✅ 窗口内 {s['found']} 篇，新入库 {s['inserted']} 篇，"
                  f"补正文 {s['bodies']} 篇"
                  + ("（列表接口被限频，发现这一级本轮没跑到）" if s.get("freq") else ""))
            return 0
        return status(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
