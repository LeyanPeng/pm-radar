# -*- coding: utf-8 -*-
"""HTML / Markdown rendering. Shared by server.py (live) and daily export.

No template engine, no CDN, no build step — the page must open from disk with
the network off.
"""
from __future__ import annotations

import html
import json
import os
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
from config import settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "out")

TIER_LABEL = {1: "第一档 · 必读", 2: "第二档 · 值得读", 3: "第三档 · 可扫读"}
TIER_HINT = {
    1: "摘抄可代替读全文",
    2: "先看概括，判断要不要点开",
    3: "扫标题与一句话即可",
}

# 时间板块。空板块要显示「今日无新增」而不是隐藏 —— 隐藏会让人以为
# 系统漏抓了，显示空态才说明「确实没有」。
BUCKET_SECTIONS = [
    ("d1", "昨日新增", "过去 24 小时"),
    ("d3", "近三日", "24–72 小时"),
    ("d7", "本周", "3–7 天"),
    ("evergreen", "长青", "一周以上，仍然值得读"),
]
BUCKET_EMPTY = {"d1": "今日无新增", "d3": "近三日无新增",
                "d7": "本周其余时间无新增", "evergreen": "本次没有长青回捞"}


def bucket_of(published_at: str | None, weight_lane: str | None) -> str | None:
    """Which time section an item belongs to. Mirrors score.time_bucket, but
    computed at render time so the page can never show a stale bucket."""
    if weight_lane == "evergreen":
        return "evergreen"
    try:
        import score
        from config import settings as _s
        dt = score.parse_dt(published_at)
        if not dt:
            return None
        age = (datetime.now(timezone.utc) - dt).total_seconds() / 86400
        return score.time_bucket(age, _s())[0]
    except Exception:
        return None


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def to_bj(iso: str | None) -> str:
    """UTC ISO -> a human Beijing-time string. Never show raw ISO to the user."""
    if not iso:
        return ""
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    bj = dt + timedelta(hours=8)
    now = datetime.now(timezone.utc) + timedelta(hours=8)
    delta = now - bj
    if delta.total_seconds() < 3600:
        return f"{int(delta.total_seconds() // 60)} 分钟前"
    if delta.total_seconds() < 86400:
        return f"{int(delta.total_seconds() // 3600)} 小时前"
    if delta.days == 1:
        return f"昨天 {bj:%H:%M}"
    if delta.days < 8:
        return f"{delta.days} 天前"
    return f"{bj:%Y-%m-%d}"


CSS = """
:root{--bg:#fbfaf8;--fg:#1c1b19;--mut:#6b6862;--line:#e6e2db;--card:#fff;
--acc:#b5501f;--acc2:#1f5f6b;--ok:#2f6b3f;--warn:#8a5a00;--chip:#f0ece5;}
@media(prefers-color-scheme:dark){:root{--bg:#16151a;--fg:#eceae6;--mut:#9b968e;
--line:#2c2a31;--card:#1e1d23;--acc:#e8834f;--acc2:#6fc0cf;--ok:#7fc08f;
--warn:#d9a441;--chip:#2a2830;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.68 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}
a{color:inherit}
.wrap{max-width:900px;margin:0 auto;padding:20px 18px 80px}
header.top{position:sticky;top:0;z-index:20;background:var(--bg);
border-bottom:1px solid var(--line);padding:12px 0;margin-bottom:18px}
.brand{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.brand h1{font-size:19px;margin:0;letter-spacing:.02em}
.brand .date{color:var(--mut);font-size:13px}
nav.tabs{display:flex;gap:14px;margin-top:8px;font-size:13px;flex-wrap:wrap}
nav.tabs a{color:var(--mut);text-decoration:none;padding-bottom:3px}
nav.tabs a.on{color:var(--acc);border-bottom:2px solid var(--acc)}
form.search{margin-top:10px;display:flex;gap:8px}
form.search input{flex:1;padding:8px 11px;border:1px solid var(--line);
border-radius:7px;background:var(--card);color:var(--fg);font-size:14px}
form.search button{padding:8px 15px;border:1px solid var(--line);border-radius:7px;
background:var(--card);color:var(--fg);cursor:pointer;font-size:14px}
.perm{border:1px solid var(--warn);background:color-mix(in srgb,var(--warn) 9%,transparent);
border-radius:9px;padding:11px 14px;margin-bottom:18px;font-size:13.5px}
.perm h3{margin:0 0 6px;font-size:14px;color:var(--warn)}
.perm li{margin:4px 0}
h2.sec{font-size:15px;margin:30px 0 6px;letter-spacing:.06em;color:var(--acc2);
text-transform:uppercase}
.tierhead{display:flex;align-items:baseline;gap:10px;margin:22px 0 8px;
padding-bottom:5px;border-bottom:1px solid var(--line)}
.tierhead b{font-size:15px}
.tierhead span{font-size:12px;color:var(--mut)}
article.card{background:var(--card);border:1px solid var(--line);border-radius:11px;
padding:15px 17px;margin-bottom:13px}
article.card h3{margin:0 0 3px;font-size:17px;line-height:1.42}
article.card h3 a{text-decoration:none}
article.card h3 a:hover{color:var(--acc)}
.meta{font-size:12.5px;color:var(--mut);display:flex;gap:9px;flex-wrap:wrap;
align-items:center;margin-bottom:9px}
.chip{background:var(--chip);border-radius:20px;padding:1px 9px;font-size:11.5px}
.chip.ai{color:var(--acc2)}.chip.biz{color:var(--warn)}
.chip.mp{color:#fff;background:var(--acc)}
.chip.ex{background:transparent;border:1px dashed var(--acc)}
.verdict{margin:0 0 10px;font-size:14.5px}
.excerpt{border-left:3px solid var(--line);padding:2px 0 2px 13px;margin:10px 0 0;
font-size:14px;color:var(--fg)}
.excerpt li{margin:6px 0}
.excerpt blockquote{margin:6px 0;padding:0;font-style:normal}
.acts{display:flex;gap:8px;margin-top:12px;font-size:12.5px}
.acts button{border:1px solid var(--line);background:transparent;color:var(--mut);
border-radius:6px;padding:4px 11px;cursor:pointer;font-size:12.5px}
.acts button:hover{border-color:var(--acc);color:var(--acc)}
.acts button.on{background:var(--acc);color:#fff;border-color:var(--acc)}
ol.news{list-style:none;padding:0;margin:0;counter-reset:n}
ol.news li{counter-increment:n;padding:9px 0 9px 30px;border-bottom:1px solid var(--line);
position:relative;font-size:14.5px}
ol.news li::before{content:counter(n);position:absolute;left:0;top:9px;
color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}
ol.news li a{text-decoration:none}
ol.news li a:hover{color:var(--acc)}
ol.news .src{color:var(--mut);font-size:12px;margin-left:6px}
.empty{color:var(--mut);padding:30px 0;text-align:center}
.bucket{display:flex;align-items:baseline;gap:10px;margin:34px 0 4px;
padding:7px 0 6px;border-top:2px solid var(--acc)}
.bucket b{font-size:16px;color:var(--acc)}
.bucket span{font-size:12px;color:var(--mut)}
.bucket .n{margin-left:auto;font-variant-numeric:tabular-nums}
.noitem{color:var(--mut);font-size:13.5px;padding:10px 0 4px;font-style:italic}
.missing{color:var(--warn);font-size:13px;margin:8px 0 0}
ol.news li .nv{display:block;color:var(--fg);font-size:14px;margin-top:4px}
ol.pool{list-style:none;padding:0;margin:0}
ol.pool li{display:flex;align-items:center;gap:9px;flex-wrap:wrap;
padding:8px 0;border-bottom:1px solid var(--line);font-size:14px}
ol.pool li a{text-decoration:none;flex:1 1 300px;min-width:0}
ol.pool li a:hover{color:var(--acc)}
ol.pool .sc{font-variant-numeric:tabular-nums;color:var(--mut);font-size:12px;
min-width:44px}
ol.pool .src{color:var(--mut);font-size:12px}
ol.pool .acts{margin:0;gap:6px}
ol.pool .acts button{padding:2px 8px;font-size:12px}
table.w{width:100%;border-collapse:collapse;font-size:13.5px}
table.w td,table.w th{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left}
.bar{height:9px;background:var(--acc);border-radius:5px;display:inline-block;
vertical-align:middle}
.bar.up{background:var(--ok)}.bar.down{background:var(--warn)}
.afwrap{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));
gap:18px;margin-top:10px}
.afwrap table{overflow-x:auto;display:block}
footer{margin-top:50px;padding-top:16px;border-top:1px solid var(--line);
color:var(--mut);font-size:12px}
"""

JS = """
(function(){
 function post(u,b){try{fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(b),keepalive:true});}catch(e){}}
 // impressions: one per article per pageview
 var seen={};
 var io=new IntersectionObserver(function(es){es.forEach(function(e){
   if(e.isIntersecting){var id=e.target.dataset.aid;
     if(id&&!seen[id]){seen[id]=1;post('/api/impression',{id:+id});}}});},{threshold:.4});
 document.querySelectorAll('[data-aid]').forEach(function(el){io.observe(el);});

 document.addEventListener('click',function(ev){
   var b=ev.target.closest('button[data-act]');if(!b)return;
   var id=+b.closest('[data-aid]').dataset.aid, act=b.dataset.act;
   post('/api/'+act,{id:id});
   if(act==='fav'){b.classList.toggle('on');b.textContent=b.classList.contains('on')?'★ 已收藏':'☆ 收藏';}
   if(act==='dismiss'){var c=b.closest('article');c.style.opacity=.35;b.textContent='已标记没用';}
 });

 // dwell: report seconds spent with the page visible
 var start=Date.now(),acc=0;
 document.addEventListener('visibilitychange',function(){
   if(document.hidden){acc+=Date.now()-start;}else{start=Date.now();}});
 window.addEventListener('pagehide',function(){
   if(!document.hidden)acc+=Date.now()-start;
   var s=Math.round(acc/1000);
   if(s>=DWELL_MIN)post('/api/dwell',{seconds:s,date:DIGEST_DATE});
 });
})();
"""


def _perm_block(conn) -> str:
    rows = conn.execute(
        "SELECT key,title,impact,howto FROM permission_issues WHERE resolved=0"
    ).fetchall()
    if not rows:
        return ""
    items = "".join(
        f"<li><b>{esc(r['title'])}</b><br>缺什么：{esc(r['impact'])}"
        f"<br>怎么开：{esc(r['howto'])}</li>" for r in rows
    )
    return (f'<div class="perm"><h3>⚠️ {len(rows)} 项能力因权限未开启而缺失'
            f'（不是没有内容，是没权限拿）</h3><ul>{items}</ul></div>')


def _card(r, favs: set[int]) -> str:
    aid = r["article_id"] if "article_id" in r.keys() else r["id"]
    chips = []
    if r["lane"] == "ai":
        chips.append('<span class="chip ai">AI</span>')
    else:
        chips.append('<span class="chip biz">商业</span>')
    # 徽章说的是**直通的理由**，不是信源层级。以前拿 source_tier=='S' 推，
    # 结果虎嗅镜像的普通稿也顶着「公众号直通」——既不是公众号，也不是直通。
    # 现在照 allocate 写下的原文显示：公众号读得到就写公众号，读不到走官网替补
    # 就写官网渠道，让人一眼看出这篇是替补而不是编辑选的。
    why = r["must_include"] if "must_include" in r.keys() else None
    if why:
        chips.append(f'<span class="chip mp">⭐ {esc(why)}</span>')
    if r["weight_lane"] == "evergreen":
        chips.append('<span class="chip">长青</span>')
    if "is_explore" in r.keys() and r["is_explore"]:
        chips.append('<span class="chip ex">🎲 探索位</span>')
    if r["paywalled"]:
        note = ((r["paywall_resolution"] or "").startswith("summary_only")
                and "仅公开摘要" or "开放渠道替代")
        chips.append(f'<span class="chip">付费墙 · {note}</span>')

    excerpt = ""
    raw = r["excerpt"] if "excerpt" in r.keys() else ""
    if raw:
        try:
            quotes = json.loads(raw)
        except Exception:
            quotes = [raw]
        if isinstance(quotes, list) and quotes:
            lis = "".join(f"<li>{esc(q)}</li>" for q in quotes)
            excerpt = f'<ul class="excerpt">{lis}</ul>'
    else:
        # Missing content is shown, never papered over: a card that silently
        # falls back to the RSS blurb reads as finished work and the gap never
        # gets fixed.
        excerpt = ('<p class="missing">摘抄缺失 —— 本条尚未生成「重要内容摘抄」，'
                   '请跑 <code>python scripts/qa_digest.py --check-complete</code></p>')

    verdict = r["verdict"] if "verdict" in r.keys() else ""
    if not verdict:
        verdict = ('<span class="missing">概括缺失 —— 下面是原文摘要，不是本产品的判断：</span> '
                   + esc((r["raw_summary"] or "")[:180]))
    else:
        verdict = esc(verdict)

    fav_on = " on" if aid in favs else ""
    fav_txt = "★ 已收藏" if aid in favs else "☆ 收藏"
    title = (r["headline"] if "headline" in r.keys() and r["headline"]
             else r["title"])

    return f"""<article class="card" data-aid="{aid}">
<h3><a href="/go/{aid}" target="_blank" rel="noopener">{esc(title)}</a></h3>
<div class="meta">{''.join(chips)}<span>{esc(r['source'])}</span>
<span>{esc(to_bj(r['published_at']))}</span></div>
<p class="verdict">{verdict}</p>
{excerpt}
<div class="acts">
<button data-act="fav" class="{fav_on.strip()}">{fav_txt}</button>
<button data-act="dismiss">✕ 没用</button>
</div></article>"""


def affinity_panel(conn) -> str:
    """信源亲和度 Top5 / Bottom5 for the /weights page.

    This lives in render.py rather than server.py because server.py hands its
    assembled body to `page()`; injecting here is the only seam that does not
    require touching the server.
    """
    try:
        import learn
        d = learn.source_affinity(conn)
    except Exception:
        return ""
    if not d["total"]:
        return ('<h2 class="sec">信源亲和度</h2>'
                '<p class="noitem">还没有数据。跑 '
                '<code>python scripts/learn.py --seed-from-digests</code> '
                '用历史曝光冷启动，或先在简报里点几篇文章。</p>')

    def rows(items, cls):
        return "".join(
            f'<tr><td>{esc(r["key"])}</td>'
            f'<td><span class="bar {cls}" style="width:{max(4, r["mean"] * 120):.0f}px">'
            f'</span> {r["mean"]:.3f}</td>'
            f'<td>{r["n"]:.1f}</td></tr>' for r in items)

    return f"""<h2 class="sec">信源亲和度</h2>
<p class="noitem">从点击 / 收藏 / 标记没用学到的信源偏好（Beta-Bernoulli 后验均值）。
它以 <code>affinity.source_w</code> 的权重进入每篇文章的最终分。
共 {d['total']} 个信源有证据；「证据」列是累计的正负样本量，数字小说明还不可靠。</p>
<div class="afwrap">
<table class="w"><thead><tr><th>更想看的 Top5</th><th>后验均值</th><th>证据</th></tr></thead>
<tbody>{rows(d['top'], 'up')}</tbody></table>
<table class="w"><thead><tr><th>更少看的 Bottom5</th><th>后验均值</th><th>证据</th></tr></thead>
<tbody>{rows(d['bottom'], 'down')}</tbody></table>
</div>"""


def pool_body(conn, date: str, favs: set[int], limit: int = 400) -> str:
    """当日全部候选，按分数降序，每条一行带收藏/没用。

    简报一天只有 50 条，偏好学习能拿到的反馈样本太少（affinity 表至今才 23 条
    记录）。候选池把可反馈的样本量提到几百条——Beta-Bernoulli 后验和逻辑回归
    SGD 的收敛速度是数量级的差别，这是「越用越准」的前提。
    """
    picked = {r["article_id"] for r in conn.execute(
        "SELECT article_id FROM digests WHERE date=?", (date,))}
    dismissed = {r["article_id"] for r in conn.execute(
        "SELECT DISTINCT article_id FROM events WHERE type='dismiss'")}
    rows = conn.execute(
        """SELECT id, title, source, source_key, lane, published_at, final_score,
                  weight_lane, url_canonical, LENGTH(body_text) bl
             FROM articles
            WHERE status IN ('new','scored','published') AND final_score IS NOT NULL
              AND published_at >= datetime('now','-7 days')
            ORDER BY final_score DESC LIMIT ?""", (limit,)).fetchall()
    if not rows:
        return ('<h2 class="sec">候选池</h2><p class="noitem">还没有打过分的候选。'
                '先跑 <code>python scripts/daily.py --skip-guard</code>。</p>')

    out = [f'<h2 class="sec">候选池 · {len(rows)} 条</h2>',
           '<p class="noitem">当日全部候选，按九维总分降序。'
           '<b>点这里的「☆收藏」和「✕没用」是训练偏好算法最快的方式</b>——'
           '简报一天只有 50 条，这里有几百条。已进简报的标了「已入选」。</p>',
           '<ol class="pool">']
    for r in rows:
        chips = ['<span class="chip ai">AI</span>' if r["lane"] == "ai"
                 else '<span class="chip biz">商业</span>']
        if r["id"] in picked:
            chips.append('<span class="chip mp">已入选</span>')
        if r["weight_lane"] == "evergreen":
            chips.append('<span class="chip">长青</span>')
        if (r["bl"] or 0) < 400:
            chips.append('<span class="chip">仅摘要</span>')
        fav_on = " on" if r["id"] in favs else ""
        fav_txt = "★ 已收藏" if r["id"] in favs else "☆ 收藏"
        dim = ' style="opacity:.4"' if r["id"] in dismissed else ""
        out.append(
            f'<li data-aid="{r["id"]}"{dim}>'
            f'<span class="sc">{(r["final_score"] or 0):.3f}</span>'
            f'<a href="/go/{r["id"]}" target="_blank" rel="noopener">'
            f'{esc(r["title"])}</a>'
            f'<span class="src">{esc(r["source"])} · {esc(to_bj(r["published_at"]))}</span>'
            f'{"".join(chips)}'
            f'<span class="acts"><button data-act="fav" class="{fav_on.strip()}">'
            f'{fav_txt}</button><button data-act="dismiss">✕ 没用</button></span></li>')
    out.append("</ol>")
    return "".join(out)


def page(conn, *, title: str, body: str, date: str, active: str = "today") -> str:
    cfg = settings()
    if active == "weights":
        body += affinity_panel(conn)
    tabs = [("today", "/", "今日"), ("pool", "/pool", "候选池"),
            ("fav", "/fav", "收藏夹"),
            ("weights", "/weights", "权重面板"), ("archive", "/archive", "历史")]
    nav = "".join(
        f'<a href="{u}" class="{"on" if k == active else ""}">{t}</a>'
        for k, u, t in tabs)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body><div class="wrap">
<header class="top"><div class="brand"><h1>PM Radar</h1>
<span class="date">{esc(date)}</span></div>
<nav class="tabs">{nav}</nav>
<form class="search" action="/search" method="get">
<input name="q" placeholder="搜索全部历史文章（标题 / 摘要 / 正文 / 信源）" autocomplete="off">
<button>搜索</button></form></header>
{body}
<footer>PM Radar · 面向 AI 产品经理的每日筛选 · 点击与收藏会持续调整推荐权重
（<a href="/weights">看它学到了什么</a>）</footer>
</div>
<script>const DWELL_MIN={cfg['server']['dwell_report_sec']},DIGEST_DATE="{esc(date)}";
{JS}</script></body></html>"""


def digest_body(conn, date: str, favs: set[int]) -> str:
    ins = conn.execute(
        """SELECT d.article_id, d.tier, d.position, d.headline, d.verdict,
                  d.excerpt, d.is_explore, d.must_include, a.title, a.source,
                  a.source_tier, a.lane, a.weight_lane, a.published_at,
                  a.paywalled, a.paywall_resolution, a.raw_summary
             FROM digests d JOIN articles a ON a.id=d.article_id
            WHERE d.date=? AND d.module='insight'
            ORDER BY d.tier, d.position""", (date,)).fetchall()
    news = conn.execute(
        """SELECT d.article_id, d.headline, d.verdict, a.title, a.source,
                  a.lane, a.published_at
             FROM digests d JOIN articles a ON a.id=d.article_id
            WHERE d.date=? AND d.module='news'
            ORDER BY d.position""", (date,)).fetchall()

    if not ins and not news:
        return (_perm_block(conn) +
                '<p class="empty">今天还没有生成简报。<br>'
                '抓取与打分由计划任务在 07:40 完成，摘要由 Claude 在 08:00 写。</p>')

    out = [_perm_block(conn)]
    if ins:
        out.append('<h2 class="sec">行业洞见</h2>')
        # 配额凑不满就留空位说明白，不许放宽题材去凑数。
        cfg_q = settings()["quota"]
        n_biz = sum(1 for r in ins if r["lane"] != "ai")
        if n_biz < cfg_q["insight_biz"]:
            out.append(
                f'<p class="noitem">非 AI 长文 {n_biz}/{cfg_q["insight_biz"]} 篇'
                f'{"　—— 今日无合格非 AI 长文" if n_biz == 0 else ""}。'
                f'题材只收互联网/科技/快消/电商/内容娱乐/商业方法论，'
                f'金融投资与生活类一律不进，宁缺勿滥。</p>')
        grouped: dict[str, list] = {}
        for r in ins:
            grouped.setdefault(
                bucket_of(r["published_at"], r["weight_lane"]) or "d7", []).append(r)
        for key, label, hint in BUCKET_SECTIONS:
            items = grouped.get(key, [])
            out.append(f'<div class="bucket"><b>{label}</b><span>{hint}</span>'
                       f'<span class="n">{len(items)} 篇</span></div>')
            if not items:
                out.append(f'<p class="noitem">{BUCKET_EMPTY[key]}</p>')
                continue
            cur = None
            for r in sorted(items, key=lambda x: (x["tier"] or 3, x["position"])):
                if r["tier"] != cur:
                    cur = r["tier"]
                    out.append(f'<div class="tierhead"><b>{TIER_LABEL.get(cur, "")}</b>'
                               f'<span>{TIER_HINT.get(cur, "")}</span></div>')
                out.append(_card(r, favs))
    if news:
        out.append('<h2 class="sec">新闻</h2><ol class="news">')
        for r in news:
            title = r["headline"] or r["title"]
            body = (esc(r["verdict"]) if r["verdict"] else
                    '<span class="missing">概括缺失 —— 只有标题，'
                    '尚未写「发生了什么 + 背景 + 对 AI PM 的意义」</span>')
            out.append(f'<li data-aid="{r["article_id"]}">'
                       f'<a href="/go/{r["article_id"]}" target="_blank" '
                       f'rel="noopener">{esc(title)}</a>'
                       f'<span class="src">{esc(r["source"])} · '
                       f'{esc(to_bj(r["published_at"]))}</span>'
                       f'<span class="nv">{body}</span></li>')
        out.append("</ol>")
    return "".join(out)


# ---------------------------------------------------------------------------
# file export
# ---------------------------------------------------------------------------

def markdown(conn, date: str) -> str:
    ins = conn.execute(
        """SELECT d.tier, d.position, d.headline, d.verdict, d.excerpt,
                  d.is_explore, a.title, a.source, a.url_canonical, a.lane,
                  a.weight_lane, a.paywalled, a.paywall_resolution,
                  a.published_at
             FROM digests d JOIN articles a ON a.id=d.article_id
            WHERE d.date=? AND d.module='insight' ORDER BY d.tier, d.position""",
        (date,)).fetchall()
    news = conn.execute(
        """SELECT d.verdict, d.headline, a.title, a.source, a.url_canonical,
                  a.lane, a.published_at
             FROM digests d JOIN articles a ON a.id=d.article_id
            WHERE d.date=? AND d.module='news' ORDER BY d.position""",
        (date,)).fetchall()

    L = [f"# PM Radar · {date}", ""]
    rows = conn.execute(
        "SELECT title, impact, howto FROM permission_issues WHERE resolved=0"
    ).fetchall()
    if rows:
        L += ["> ⚠️ **本次未获取的内容 · 需要你开启权限**"]
        for r in rows:
            L.append(f"> - **{r['title']}** — 缺：{r['impact']}；开启方式：{r['howto']}")
        L.append("")

    if ins:
        L += ["## 行业洞见", ""]
        grouped: dict[str, list] = {}
        for r in ins:
            grouped.setdefault(
                bucket_of(r["published_at"], r["weight_lane"]) or "d7", []).append(r)
        n = 0
        for key, label, hint in BUCKET_SECTIONS:
            items = grouped.get(key, [])
            L += [f"## {label}（{hint}）· {len(items)} 篇", ""]
            if not items:
                L += [f"_{BUCKET_EMPTY[key]}_", ""]
                continue
            cur = None
            for r in sorted(items, key=lambda x: (x["tier"] or 3, x["position"])):
                if r["tier"] != cur:
                    cur = r["tier"]
                    L += [f"### {TIER_LABEL.get(cur,'')} — {TIER_HINT.get(cur,'')}", ""]
                n += 1
                tags = ["AI" if r["lane"] == "ai" else "商业"]
                if r["weight_lane"] == "evergreen":
                    tags.append("长青")
                if r["is_explore"]:
                    tags.append("🎲探索位")
                if r["paywalled"]:
                    tags.append("付费墙"
                                + ("·仅摘要" if (r["paywall_resolution"] or "")
                                   .startswith("summary_only") else "·开放替代"))
                L.append(f"**{n}. {r['headline'] or r['title']}**  "
                         f"`{' / '.join(tags)}` — {r['source']}")
                L.append("")
                L += [r["verdict"] or "> ⚠️ 概括缺失", ""]
                if r["excerpt"]:
                    try:
                        for q in json.loads(r["excerpt"]):
                            L.append(f"> {q}")
                    except Exception:
                        L.append(f"> {r['excerpt']}")
                else:
                    L.append("> ⚠️ 摘抄缺失")
                L.append("")
                L += [f"原文：{r['url_canonical']}", ""]

    if news:
        L += ["## 新闻", ""]
        for i, r in enumerate(news, 1):
            L.append(f"{i}. **{r['headline'] or r['title']}** — {r['source']}")
            L.append(f"   {r['verdict'] or '⚠️ 概括缺失'}")
            L.append(f"   {r['url_canonical']}")
            L.append("")
    return "\n".join(L)


def export(conn, date: str) -> dict:
    os.makedirs(OUT_DIR, exist_ok=True)
    favs = {r["article_id"] for r in conn.execute(
        "SELECT DISTINCT article_id FROM events WHERE type='favorite'")}
    html_path = os.path.join(OUT_DIR, f"{date}.html")
    md_path = os.path.join(OUT_DIR, f"{date}.md")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(page(conn, title=f"PM Radar · {date}",
                     body=digest_body(conn, date, favs), date=date))
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(markdown(conn, date))
    return {"html": html_path, "md": md_path}


if __name__ == "__main__":
    import sys
    d = sys.argv[1] if len(sys.argv) > 1 else (
        datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    c = db.connect()
    db.init(c)
    print(export(c, d))
