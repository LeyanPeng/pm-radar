# -*- coding: utf-8 -*-
"""公众号长链正文回捞 —— 拿标题去公开网络找转载全文。

**要解决的到底是什么**（先说清楚，免得又去修错的东西）：

公众号文章有两种链接形态，命中率天差地别：

    mp.weixin.qq.com/s/<hash>              普通 urllib 直接 200 全文   ✅
    mp.weixin.qq.com/s?__biz=&mid=&idx=&sn= 恒返 17.7KB 空壳，js_content 0 字  ❌

实测数字生命卡兹克近 14 天 14 篇：4 篇 `/s/hash` 全部拿到正文，10 篇 `/s?__biz=`
全部为 0 —— 100% 相关。换桌面 Chrome UA、换 iOS 微信 UA 都一样，因为长链缺
`chksm` 签名，这是服务端校验，不是请求头的事。

**发现不是瓶颈**：这 14 篇本来就已经在库里（aihot 带的 mp 链接）。虎嗅、36氪
更不需要公众号——它们官网 14 天分别有 221、198 篇，早就在抓。缺的只有正文。

**为什么走转载而不是浏览器**：内置浏览器策略上禁止 mp.weixin.qq.com；
真实浏览器方案（wechat-reader / playwright-mcp）要装 Playwright，违反零依赖硬约束，
而且有账号风险。而这些文章的转载覆盖很好——实测《开源「活人感写作.skill」》
在网易、虎嗅、知乎、53AI、腾讯云社区都有全文。用户也明确许可过
「可以在公众号中或得到标题后从外部网站获取」。

**防张冠李戴**：转载站的标题会被改（加前缀、换标点、截断）。所以取回正文前
先算标题相似度，低于阈值一律不要——宁可没有正文，也不能把别人的文章
当成卡兹克的存进去。正文来源同时记进 `paywall_resolution`，页面上能看出
这段字是转载来的而不是公众号原文。

命令：
    python scripts/wechat_resolve.py --run [--limit 20] [--account 数字生命卡兹克]
    python scripts/wechat_resolve.py --try <article_id>
    python scripts/wechat_resolve.py --status
"""
from __future__ import annotations

import argparse
import gzip
import html as _html
import re
import sys
import time
import urllib.parse
import urllib.request

import _bootstrap  # noqa: F401

import db
from adapters.html_site import extract_body

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 转载站白名单。只收**整篇转载**的站：这些站转公众号长文时是全文照搬，
# 正文可直接用。刻意不收聚合摘要站（今日头条推荐流、各种 AI 日报），
# 那些给的是二手概括——用户明令「原文有的优先原文而非 AI 味总结」。
MIRRORS = (
    "163.com", "huxiu.com", "36kr.com", "sohu.com", "zhihu.com",
    "53ai.com", "cloud.tencent.com", "developer.cloud.tencent.com",
    "csdn.net", "jianshu.com", "infoq.cn", "woshipm.com", "tmtpost.com",
    "geekpark.net", "leiphone.com", "qbitai.com", "jiqizhixin.com",
    "thepaper.cn", "ifanr.com", "pingwest.com", "chinaz.com", "oschina.net",
    "segmentfault.com", "juejin.cn", "baijiahao.baidu.com", "toutiao.com",
)

LONG_FORM = "url_canonical LIKE '%mp.weixin.qq.com/s?%'"
MIN_BODY = 400


def _get(url: str, *, timeout: int = 25, ref: str | None = None) -> tuple[int, str]:
    h = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9",
         "Accept-Encoding": "gzip",
         "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    if ref:
        h["Referer"] = ref
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as f:
        raw = f.read()
        if f.headers.get("Content-Encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return f.status, raw.decode("utf-8", "ignore")


# ---------------------------------------------------------------------------
# 标题相似度 —— 防张冠李戴的唯一闸门
# ---------------------------------------------------------------------------

_PUNCT = re.compile(r"[\s　！!？?。，,、；;：:（）()「」『』《》\"'“”‘’\-—…·|【】\[\]]+")


def _norm_title(t: str) -> str:
    return _PUNCT.sub("", (t or "").lower())


def title_match(a: str, b: str) -> float:
    """字符二元组的 Dice 系数。

    转载站爱改标题：加「重磅」前缀、把书名号换成引号、末尾截断。
    所以不能要求完全相等，但也不能只看关键词——用二元组重合度，
    既容忍改写又不容忍换文章。
    """
    x, y = _norm_title(a), _norm_title(b)
    if not x or not y:
        return 0.0
    if x in y or y in x:
        return 1.0
    gx = {x[i:i + 2] for i in range(len(x) - 1)} or {x}
    gy = {y[i:i + 2] for i in range(len(y) - 1)} or {y}
    return 2 * len(gx & gy) / (len(gx) + len(gy))


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------

_BAIDU_LINK = re.compile(r'<a[^>]+href="(https?://www\.baidu\.com/link\?url=[^"]+)"')
_MU = re.compile(r'mu="(https?://[^"]+)"')


def search(title: str, *, limit: int = 12) -> list[str]:
    """拿标题去百度搜，返回候选 URL。

    只用百度：Bing 的结果块结构常变，实测正则取不到；百度的 `mu=` 属性
    直接带真实落地页 URL，不用跟 302。
    """
    q = urllib.parse.quote(title[:60])
    try:
        _st, body = _get("https://www.baidu.com/s?wd=" + q,
                         ref="https://www.baidu.com/")
    except Exception:
        return []
    urls, seen = [], set()
    for u in _MU.findall(body):
        u = _html.unescape(u)
        host = urllib.parse.urlparse(u).netloc.lower()
        if not any(host == m or host.endswith("." + m) for m in MIRRORS):
            continue
        if u in seen:
            continue
        seen.add(u)
        urls.append(u)
        if len(urls) >= limit:
            break
    return urls


# ---------------------------------------------------------------------------
# 回捞
# ---------------------------------------------------------------------------

def resolve_one(title: str, *, verbose: bool = False,
                min_sim: float = 0.62) -> tuple[str, str, float] | None:
    """返回 (正文, 来源URL, 标题相似度)，找不到返回 None。"""
    for u in search(title):
        try:
            _st, page = _get(u, timeout=25)
        except Exception as e:
            if verbose:
                print(f"      · 取不到 {u[:56]} {e!r}"[:110])
            continue
        try:
            body, got_title, _pub = extract_body(page, u)
        except Exception:
            continue
        sim = title_match(title, got_title or "")
        if verbose:
            print(f"      · {urllib.parse.urlparse(u).netloc:<24} "
                  f"正文 {len(body or ''):>5} 字  标题相似 {sim:.2f}")
        if body and len(body) >= MIN_BODY and sim >= min_sim:
            return body, u, sim
        time.sleep(0.6)
    return None


def run(conn, *, limit: int = 20, account: str | None = None,
        verbose: bool = False) -> dict:
    where = (f"{LONG_FORM} AND LENGTH(COALESCE(body_text,'')) < {MIN_BODY}")
    args: list = []
    if account:
        where += " AND source LIKE ?"
        args.append(f"%{account}%")
    rows = conn.execute(
        f"SELECT id, title, source, url_canonical FROM articles WHERE {where} "
        f"ORDER BY published_at DESC LIMIT {int(limit)}", args).fetchall()

    filled = failed = 0
    for r in rows:
        if verbose:
            print(f"  #{r['id']} {(r['title'] or '')[:44]}")
        got = resolve_one(r["title"] or "", verbose=verbose)
        if not got:
            failed += 1
            if verbose:
                print("      ✗ 没找到可信转载")
            continue
        body, src, sim = got
        conn.execute(
            "UPDATE articles SET body_text=?, word_count=?, body_confidence=?, "
            "paywall_resolution='mp_repost', quality_json=NULL WHERE id=?",
            (body, len(body), round(min(0.9, sim), 3), r["id"]))
        conn.commit()
        filled += 1
        if verbose:
            print(f"      ✓ {len(body)} 字，来自 {urllib.parse.urlparse(src).netloc}"
                  f"（标题相似 {sim:.2f}）")
        time.sleep(1.2)      # 对搜索引擎客气点，别把自己搞进验证码

    if filled:
        import textquality
        textquality.run(conn, only_unscored=True)
    return dict(tried=len(rows), filled=filled, failed=failed)


def from_url(conn, aid: int, url: str, *, min_sim: float = 0.62,
             verbose: bool = True) -> int:
    """把指定 URL 的正文装进指定文章 —— Claude 侧搜到转载后调这个。

    仍然过标题相似度闸。人（或 Claude）递过来的 URL 也可能是错的，
    而"把别人的文章当成卡兹克的存进去"是这套东西最不能犯的错。
    """
    r = conn.execute("SELECT title FROM articles WHERE id=?", (aid,)).fetchone()
    if not r:
        print(f"❌ 没有文章 #{aid}")
        return 1
    try:
        _st, page = _get(url, timeout=30)
    except Exception as e:
        print(f"❌ 取不到 {url}: {e!r}")
        return 1
    body, got_title, _pub = extract_body(page, url)
    sim = title_match(r["title"] or "", got_title or "")
    if verbose:
        print(f"   源标题: {(got_title or '')[:56]!r}")
        print(f"   正文 {len(body or '')} 字，标题相似 {sim:.2f}")
    if not body or len(body) < MIN_BODY:
        print(f"❌ 正文只有 {len(body or '')} 字（下限 {MIN_BODY}），不入库")
        return 1
    if sim < min_sim:
        print(f"❌ 标题相似 {sim:.2f} < {min_sim} —— 疑似另一篇文章，不入库")
        return 1
    conn.execute(
        "UPDATE articles SET body_text=?, word_count=?, body_confidence=?, "
        "paywall_resolution='mp_repost', quality_json=NULL WHERE id=?",
        (body, len(body), round(min(0.9, sim), 3), aid))
    conn.commit()
    import textquality
    textquality.run(conn, only_unscored=True)
    print(f"✅ #{aid} 入库 {len(body)} 字（转载来源 "
          f"{urllib.parse.urlparse(url).netloc}）")
    return 0


def list_pending(conn, limit: int = 30, account: str | None = None) -> int:
    """列出还缺正文的长链文章，给 Claude 去搜转载。"""
    where = f"{LONG_FORM} AND LENGTH(COALESCE(body_text,'')) < {MIN_BODY}"
    args: list = []
    if account:
        where += " AND source LIKE ?"
        args.append(f"%{account}%")
    rows = conn.execute(
        f"SELECT id, source, published_at, title FROM articles WHERE {where} "
        f"ORDER BY published_at DESC LIMIT {int(limit)}", args).fetchall()
    if not rows:
        print("没有待补正文的长链文章")
        return 0
    print(f"待补正文 {len(rows)} 篇（拿标题去搜转载全文，再用 --from-url 写回）：\n")
    for r in rows:
        print(f"  #{r['id']}  [{(r['published_at'] or '')[:10]}] "
              f"{(r['source'] or '')[:16]}")
        print(f"      {r['title']}")
    return 0


def status(conn) -> int:
    tot = conn.execute(
        f"SELECT COUNT(*) FROM articles WHERE {LONG_FORM}").fetchone()[0]
    got = conn.execute(
        f"SELECT COUNT(*) FROM articles WHERE {LONG_FORM} "
        f"AND LENGTH(COALESCE(body_text,'')) >= {MIN_BODY}").fetchone()[0]
    print(f"公众号长链（/s?__biz=）共 {tot} 篇，已有正文 {got} 篇 "
          f"({got / tot * 100:.0f}%)" if tot else "无长链条目")
    print("\n按账号：")
    for r in conn.execute(
            f"SELECT source, COUNT(*) n, "
            f"SUM(CASE WHEN LENGTH(COALESCE(body_text,'')) >= {MIN_BODY} "
            f"THEN 1 ELSE 0 END) g FROM articles WHERE {LONG_FORM} "
            f"GROUP BY 1 ORDER BY n DESC LIMIT 12"):
        print(f"   {(r['source'] or '?')[:30]:<30} {r['n']:>3} 篇 / 有正文 {r['g'] or 0}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="公众号长链正文回捞（走公开转载）")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--try", dest="try_id", type=int)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--account")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--from-url", dest="from_url")
    ap.add_argument("--id", type=int)
    a = ap.parse_args()
    conn = db.connect()
    db.init(conn)
    try:
        if a.status:
            return status(conn)
        if a.list:
            return list_pending(conn, a.limit, a.account)
        if a.from_url:
            if not a.id:
                print("要配 --id <article_id>")
                return 2
            return from_url(conn, a.id, a.from_url)
        if a.try_id:
            r = conn.execute("SELECT title FROM articles WHERE id=?",
                             (a.try_id,)).fetchone()
            if not r:
                print("没有这篇")
                return 1
            print("标题:", r["title"])
            got = resolve_one(r["title"], verbose=True)
            print("结果:", f"{len(got[0])} 字 来自 {got[1][:70]}" if got else "没找到")
            return 0 if got else 1
        if a.run:
            s = run(conn, limit=a.limit, account=a.account, verbose=True)
            print(f"\n✅ 尝试 {s['tried']} 篇，回捞到正文 {s['filled']} 篇，"
                  f"没找到 {s['failed']} 篇")
            return 0
        ap.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
