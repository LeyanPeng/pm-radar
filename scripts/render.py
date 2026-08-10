# -*- coding: utf-8 -*-
"""HTML / Markdown rendering. Shared by server.py (live) and daily export.

No template engine, no CDN, no build step — the page must open from disk with
the network off. That constraint drives the type choices too: the display face
is Sitka (ships with Windows) over Noto Serif SC (installed locally), so the
editorial look survives being opened as a file:// URL on a plane.

Layout contract
  顶栏 topbar  常驻吸顶：品牌标志 + 日期 + 页面导航 + 权限角标 + 搜索
  左栏 rail    只放「本页目录」（板块跳转）
  右栏 read    内容。**阅读区里不放吸顶元素** —— 正文不许被 UI 遮挡。

两级导航分开放是有意的：顶栏是「去哪一页」，左栏是「这一页跳到哪一段」。
挤在同一根柱子里时两者互相稀释，谁都不显眼。
锚点跳转要留出顶栏高度 —— 所有板块标题都带
`scroll-margin-top:calc(var(--top) + 16px)`，少了它跳过去标题会被顶栏吃掉。

目录是服务端生成的：`digest_body` 在每个板块标题上写下
`id / data-nav / data-navlv / data-navn` 四个属性，`_toc()` 扫出来建目录。
不用 JS 现扫 DOM，导出的静态 HTML 才能在没有脚本时也带目录。
"""
from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from itertools import groupby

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

WEEKDAY = "一二三四五六日"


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
    # `str(s or "")` looked equivalent and was not: it silently turned the
    # integer 0 into an empty string, so an empty 时间板块 rendered its count
    # as blank instead of「0 篇」—— the one case where the number matters most.
    return html.escape("" if s is None else str(s), quote=True)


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


# 品牌标志：一圈雷达扫描。手绘 SVG，不引外部资源，深浅色跟着 currentColor 走。
# 原点在左下，三道同心弧 + 一条扫描线 + 一个回波点（用强调色）。
BRAND_SVG = """<svg class="mk" viewBox="0 0 22 22" aria-hidden="true">
<g fill="none" stroke="currentColor" stroke-linecap="round">
<path d="M8 18.5A4.5 4.5 0 0 0 3.5 14" stroke-width="1.3" opacity=".95"/>
<path d="M12.5 18.5A9 9 0 0 0 3.5 9.5" stroke-width="1.15" opacity=".62"/>
<path d="M17 18.5A13.5 13.5 0 0 0 3.5 5" stroke-width="1" opacity=".34"/>
<path d="M3.5 18.5 11.8 7.9" stroke-width="1.15" opacity=".8"/>
</g><circle cx="11.3" cy="14" r="1.75" fill="var(--c1)"/></svg>"""

# 搜索按钮的图标。用户要求把「搜」字换成 icon —— 手绘，不引图标字体。
SEARCH_SVG = ('<svg viewBox="0 0 16 16" width="15" height="15" fill="none" '
              'stroke="currentColor" stroke-width="1.8" aria-hidden="true">'
              '<circle cx="6.9" cy="6.9" r="4.6"/>'
              '<path d="M10.4 10.4 14 14" stroke-linecap="round"/></svg>')


CSS = """
/* 拉丁字号按脚本单独放大。汉字在同一 px 下视觉比拉丁大一截，混排时英文看着
   总是偏小 —— 这不是错觉，是两种字体的 em 占比不同。size-adjust + unicode-range
   只放大拉丁区段，汉字不受影响。实测本机 Chrome 支持（请求 130% 量到 130%）；
   万一不支持，@font-face 整条失效、退回原字号，不会坏。 */
@font-face{font-family:"LatB";src:local("Segoe UI Variable Text"),local("Segoe UI");
size-adjust:109%;unicode-range:U+0000-024F,U+2000-206F,U+20A0-20CF,U+2190-21FF}
@font-face{font-family:"LatD";src:local("Sitka Heading");
size-adjust:105%;unicode-range:U+0000-024F,U+2000-206F,U+20A0-20CF}

:root{
/* 两个主题色，互为冷暖：朱砂（主）＋ 黛青（次）。
   各配一支「阴影深色」e 做功能色（悬停、按下、边框），一支淡底 w 做底色块。
   深色主题里 e 反过来是提亮 —— 悬停要的是对比度变大，不是变暗。 */
--c1:#b0431a;--c1e:#87300f;--c1w:#f7ebe4;
--c2:#1c5b67;--c2e:#0e3a44;--c2w:#e6eff1;
--paper:#faf8f4;--paper2:#f4f0e9;--sunk:#eee9df;
/* --ink3 是 12px 元信息的颜色，不能只挑「好看的浅灰」：量过对比度才定的。
   #8b857a 在这张纸上只有 3.45:1，12px 正文达不到 AA。 */
--ink:#1a1917;--ink2:#544f47;--ink3:#6f6a61;
--rule:#e5e0d6;--rule2:#d2cbbd;
--ok:#2f6b3f;--warn:#8a5a00;
--grain:.05;--shadow:0 1px 2px rgba(60,48,32,.06),0 8px 24px rgba(60,48,32,.07);
--fd:"LatD","Sitka Heading","Noto Serif SC",Georgia,serif;
--fb:"LatB","Segoe UI Variable Text","Segoe UI","Noto Sans SC","Microsoft YaHei UI",sans-serif;
/* 数字统一走无衬线的等宽衬线数字（lining + tabular）。
   原先用 Sitka Small，它默认是 oldstyle figures —— 3/4/5/7/9 沉到基线以下、
   6/8 冒头，一串数字上下错开。实测 default 与 oldstyle 宽度完全一致（149.8），
   与 lining（152.8）不同，确认默认就是老式数字。 */
--fn:"Segoe UI Variable Small","Segoe UI","Noto Sans SC",sans-serif;
--rail:242px;--read:730px;--top:56px;
}
@media(prefers-color-scheme:dark){:root{
--c1:#e08551;--c1e:#f3ac80;--c1w:#2b1d15;
--c2:#6fbecd;--c2e:#9dd9e5;--c2w:#13262b;
--paper:#131211;--paper2:#1a1917;--sunk:#221f1c;
--ink:#ece7dd;--ink2:#aaa398;--ink3:#8a8377;
--rule:#2a2825;--rule2:#3c3833;
--ok:#7fc08f;--warn:#d9a441;
--grain:.11;--shadow:0 1px 2px rgba(0,0,0,.5),0 8px 24px rgba(0,0,0,.45);
}}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--fb);
font-size:16px;line-height:1.75;-webkit-font-smoothing:antialiased;
text-rendering:optimizeLegibility}
/* 纸纹。一层 fixed 覆盖，pointer-events:none，不参与命中测试。 */
body::after{content:"";position:fixed;inset:0;pointer-events:none;z-index:99;
opacity:var(--grain);background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='150' height='150'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='3'/%3E%3C/filter%3E%3Crect width='150' height='150' filter='url(%23n)'/%3E%3C/svg%3E")}
a{color:inherit;text-decoration:none}
::selection{background:var(--c1w)}

/* ── 顶栏（常驻） ─────────────────────────────────────────── */
/* 全局导航搬到顶栏、且一直可见；左栏因此只剩「本页目录」一件事，
   两级导航各就各位，不再挤在一根柱子里。 */
.topbar{position:sticky;top:0;z-index:40;height:var(--top);
background:var(--paper2);border-bottom:1px solid var(--rule2)}
.tin{max-width:1180px;margin:0 auto;height:100%;padding:0 24px;position:relative;
display:flex;align-items:center;gap:20px}
.brand{display:flex;align-items:center;gap:9px;flex:none}
.mk{width:23px;height:23px;flex:none;color:var(--c2)}
.wm{font-family:var(--fd);font-size:15.5px;font-weight:700;letter-spacing:.15em;
text-transform:uppercase;line-height:1}
.tdate{font-family:var(--fn);font-size:12.5px;color:var(--ink3);flex:none;
letter-spacing:.03em;font-variant-numeric:lining-nums tabular-nums;
padding-left:20px;border-left:1px solid var(--rule2)}
.pages{display:flex;gap:3px;margin-left:auto}
.pages a{font-size:14px;font-weight:500;color:var(--ink2);padding:6px 13px;
border-radius:7px;white-space:nowrap;transition:background .14s,color .14s}
.pages a:hover{background:var(--sunk);color:var(--c1e)}
.pages a.on{background:var(--c1);color:#fff;font-weight:600}
/* 深色主题下这些实心色块要翻成深色字，规则统一放在样式表末尾 ——
   写在这里的话 .chip.mp 后面那条 color:#fff 同优先级、位置更靠后，会把它盖掉。 */
.tools{display:flex;align-items:center;gap:8px;flex:none}

/* 权限提示：从正文顶部搬进顶栏，收成一枚常驻角标，点开才展开。
   **不能删** —— 用户定的规矩是「提醒我需要开启的权限，不许默默放弃」，
   所以它换位置、不换存在。 */
.perm{position:relative}
.perm>.permtag{display:block;cursor:default;font-size:12px;font-weight:600;
color:var(--warn);border:1px solid var(--warn);border-radius:20px;padding:3px 10px;
white-space:nowrap}
.perm:hover>.permtag,.perm:focus-within>.permtag{
background:color-mix(in srgb,var(--warn) 12%,transparent)}
/* 悬停即展开、移开即收起（用户 2026-08-09 要求）。
   用 :hover/:focus-within 而不是 <details>，因为 details 只认点击。

   收起用 display:none，**不用 opacity 过渡**。理由和入场动画那条一样：
   transition 一旦没推进（页面未合成、动画被暂停），元素就永久停在
   opacity:0 —— 面板"显示"了却什么都看不见，移开后又卡在 visible。
   本地实测两种症状都复现过。display 切换不依赖任何帧推进。
   展开用 keyframes 补一个位移，动画卡住最多是不位移，看得见就行。

   padding-top 是**悬停桥**：它把角标到面板之间那 9px 空隙纳入命中区，
   不然指针往下走的半路上 hover 就断了，面板会在够到之前消失。 */
.permpop{display:none;position:absolute;right:0;top:100%;padding-top:9px;
width:340px;z-index:50}
.perm:hover>.permpop,.perm:focus-within>.permpop{
display:block;animation:unfold .16s ease-out}
.permin{background:var(--paper);border:1px solid var(--rule2);
border-left:3px solid var(--warn);border-radius:9px;padding:13px 15px;
box-shadow:var(--shadow);font-size:13px;line-height:1.62}
.permpop h4{margin:0 0 7px;font-size:12.5px;color:var(--warn);letter-spacing:.02em}
.permpop ul{margin:0;padding-left:17px}.permpop li{margin:5px 0}

form.search{display:flex;gap:0;align-items:center}
form.search input{width:150px;padding:6px 10px;border:1px solid var(--rule2);
border-right:none;border-radius:7px 0 0 7px;background:var(--paper);color:var(--ink);
font:inherit;font-size:13px;transition:width .2s,border-color .14s}
form.search input:focus{outline:none;width:210px;border-color:var(--c2)}
form.search button{display:flex;align-items:center;justify-content:center;
width:34px;height:31px;border:1px solid var(--rule2);border-radius:0 7px 7px 0;
background:var(--sunk);color:var(--ink2);cursor:pointer}
form.search button:hover{background:var(--c2);border-color:var(--c2);color:#fff}
form.search:focus-within button{border-color:var(--c2)}

/* ── 骨架 ────────────────────────────────────────────────── */
.shell{display:grid;grid-template-columns:var(--rail) minmax(0,1fr);
max-width:1180px;margin:0 auto;gap:0}
.rail{position:sticky;top:var(--top);align-self:start;
height:calc(100vh - var(--top));overflow-y:auto;
padding:26px 20px 30px 24px;border-right:1px solid var(--rule);scrollbar-width:thin}
.read{padding:30px 34px 90px;max-width:calc(var(--read) + 68px);
animation:rise .4s ease-out backwards}

/* ── 本页目录 ─────────────────────────────────────────────── */
.railh{font-size:11px;font-weight:700;letter-spacing:.18em;color:var(--ink3);
text-transform:uppercase;margin:0 0 12px;display:flex;align-items:center;gap:8px}
.railh::after{content:"";flex:1;height:1px;background:var(--rule)}
.toc{display:flex;flex-direction:column;gap:2px}
.toc a{position:relative;font-size:14.5px;font-weight:600;color:var(--ink2);
padding:7px 10px 7px 13px;display:flex;gap:8px;align-items:baseline;line-height:1.35;
border-left:3px solid var(--rule);border-radius:0 7px 7px 0;
transition:background .14s,color .14s,border-color .14s}
.toc a:hover{background:var(--sunk);color:var(--ink);border-left-color:var(--rule2)}
.toc a.lv2{padding-left:24px;font-size:13.5px;font-weight:500;color:var(--ink3)}
/* lv3 = 档位（第一档必读 等）。critique 2026-08-10 point (iv)：以前档位
   不在目录里，「跳到第一档必读」做不到。缩得比 lv2 更进一步、字号更小，
   视觉上明确是 lv2（时间分组）之下的孙级。 */
.toc a.lv3{padding-left:34px;font-size:12px;font-weight:500;color:var(--ink3)}
.toc a.on{background:var(--c1w);color:var(--c1e);border-left-color:var(--c1)}
.toc a.lv2.on,.toc a.lv3.on{color:var(--c1e);font-weight:600}
.toc .tn{margin-left:auto;font-family:var(--fn);font-size:12px;color:var(--ink3);
font-variant-numeric:lining-nums tabular-nums;font-weight:500}
.toc a.on .tn{color:var(--c1)}

/* ── 板块标题：三级，字号顺序改成真的跟结构顺序一致 ───────────── */
/* impeccable critique 2026-08-10 的 P1：改版前 h2.sec 18px(一级) <
   .bucket b 22px(二级)、也 < .item h3 20.5px(四级)——章节标题比它自己
   嵌套着的时间分组标题还小，结构上是倒挂的。
   现在：h2.sec 是唯一真正的「标题」，字号最大；.bucket 降格成排版意义上的
   眉题/kicker（小号、加宽字距、细边框）——报刊惯例里分组标签本来就该比
   正文标题安静，不是拿大字号跟标题抢；.tierhead 从 11.5 提到 13px，
   同时进 TOC 当第三级（见 digest_body 里对 _anchor 的调用）。
   字号顺序：h2.sec 21 > .item h3（基准 20.5，见上面档位分级）
             > .bucket 15（眉题）> .tierhead 13（小标签）。
   不是严格按嵌套深度递减——那样会把文章标题做成全页最小字，
   对一个要"扫标题"的产品是反的。这里选的是编辑部惯例：内容标题最显眼，
   结构性的分组/标签退到背景当坐标，不当竞争对手。 */
h2.sec{font-family:var(--fd);font-size:21px;font-weight:700;letter-spacing:.04em;
color:var(--c1e);margin:0 0 24px;padding:10px 16px;display:flex;align-items:baseline;
gap:10px;background:var(--c1w);border-left:5px solid var(--c1);
border-radius:0 8px 8px 0;scroll-margin-top:calc(var(--top) + 16px)}
h2.sec .n{margin-left:auto;font-family:var(--fn);font-size:13px;font-weight:600;
letter-spacing:.02em;color:var(--c1);font-variant-numeric:lining-nums tabular-nums}
.bucket{display:flex;align-items:baseline;gap:11px;margin:58px 0 4px;
padding:4px 0 6px 12px;border-left:3px solid var(--c2);
scroll-margin-top:calc(var(--top) + 16px)}
.bucket b{font-family:var(--fb);font-size:15px;font-weight:700;letter-spacing:.05em;
color:var(--c2e)}
.bucket span{font-size:12px;color:var(--ink3);letter-spacing:.03em}
.bucket .n{margin-left:auto;font-family:var(--fn);font-size:13px;font-weight:600;
color:var(--c2);font-variant-numeric:lining-nums tabular-nums}
.tierhead{display:flex;align-items:center;gap:9px;margin:38px 0 4px;
scroll-margin-top:calc(var(--top) + 16px)}
.tierhead b{font-size:13px;letter-spacing:.13em;color:var(--c1e);font-weight:700;
background:var(--c1w);padding:2.5px 10px;border-radius:4px}
.tierhead span{font-size:11.5px;color:var(--ink3)}

/* ── 长文条目 ─────────────────────────────────────────────── */
/* 不用卡片。24 个方框会把版面切碎，读起来比内容本身还吵。
   靠留白 + 一道发丝线分隔，序号退到左侧沟槽里。 */
.item{padding:16px 0 14px;border-bottom:1px solid var(--rule);
animation:rise .42s ease-out backwards;animation-delay:calc(min(var(--i,0),7) * 34ms)}
.item:last-child{border-bottom:none}
.ihead{display:flex;gap:14px}
.rank{font-family:var(--fn);font-size:13.5px;font-weight:600;color:var(--ink3);flex:none;width:22px;
text-align:right;padding-top:5px;font-variant-numeric:lining-nums tabular-nums}
.ibody{min-width:0;flex:1}
.item h3{font-family:var(--fd);margin:0 0 6px;font-size:20.5px;line-height:1.44;
font-weight:600;letter-spacing:.005em}
.item h3 a{background-image:linear-gradient(var(--c1),var(--c1));
background-size:0 1.5px;background-repeat:no-repeat;background-position:0 100%;
transition:background-size .22s}
.item h3 a:hover{color:var(--c1e);background-size:100% 1.5px}
/* :visited 之前被 a{color:inherit} 全局抹掉了。用户 2C：全天断续读，
   同一份简报会开合好几次——:visited 是浏览器免费给的续读信号，
   不用碰任何 JS/数据就能回答"这条我读过了吗"，critique 把它列为
   "两行 CSS 解决一半问题、离线也生效"的那类现成修法。只用在
   标题链接（真正代表"点开读过原文"的那个动作），不影响摘抄内的引文链接
   （本来也没有）或页面导航。 */
.item h3 a:visited{color:var(--ink3)}
.item h3 a:visited:hover{color:var(--c1e)}
.meta{font-size:12px;color:var(--ink3);display:flex;gap:7px;flex-wrap:wrap;
align-items:center;margin-bottom:10px}
.meta .src{color:var(--ink2)}
.verdict{margin:0;font-size:16px;line-height:1.82;color:var(--ink)}
.verdict b,.verdict strong{font-weight:600;
box-shadow:inset 0 -.42em 0 var(--c1w)}

/* ── 档位轻重：全天头条 > 第一档 > 第二档 > 第三档 ─────────────── */
/* impeccable critique 2026-08-10 的 P3：24 条目高 306-394px（σ<25）、
   每条概括都是 5 行、AI/商业 标签出现在 60/60 条——页面上没有任何东西
   曾经更大、更短、或被省略，这种均匀本身就是"机器做的"读法。
   这里不改一个字，只让版式按档位分出轻重：
     lead（全天唯一，第一档第一条）  标题放大、摘抄默认展开
     t1（第一档其余）                基准大小
     t2（第二档）                    收紧一档
     t3（第三档，"扫标题即可"）      再收紧，meta 单行、摘抄按钮更矮
   `.item` 的通用规则仍是默认值，三个 t 类只覆盖差异，不必每条都重复声明。 */
.item.lead h3{font-size:25px;line-height:1.36}
.item.lead .verdict{font-size:17px;line-height:1.78}
.item.lead .verdict::first-line{font-weight:600}
.item.t2 h3{font-size:18.5px}
.item.t2 .verdict{font-size:15px}
.item.t3{padding:14px 0 12px}
.item.t3 h3{font-size:16.5px;margin-bottom:4px}
.item.t3 .verdict{font-size:13.5px;line-height:1.68;color:var(--ink2)}
.item.t3 .meta{margin-bottom:6px}
.item.t3 details.ex summary{padding:2px 7px 2px 6px;font-size:11px}
.item.t3 .acts{margin-top:8px}

/* 档位标题上的「全部AI/全部商业」提示，替代逐条重复的小标签
   （见 digest_body：只在同档 ≥3 条且 lane 一致时才印这一处）。 */
.tierlane{margin-left:6px;font-size:10.5px;letter-spacing:.04em;color:var(--ink3);
font-weight:500;text-transform:none;background:none;padding:0}
.tierlane.ai{color:var(--c2e)}
.tierlane.biz{color:var(--warn)}

/* 标签 */
.chip{font-size:10.5px;letter-spacing:.05em;padding:1.5px 7px;border-radius:3px;
background:var(--sunk);color:var(--ink2);white-space:nowrap}
.chip.ai{color:var(--c2e);background:transparent;border:1px solid currentColor;
padding:.5px 6px}
.chip.biz{color:var(--warn);background:transparent;border:1px solid currentColor;
padding:.5px 6px}
.chip.mp{background:var(--c1);color:#fff;font-weight:600}
.chip.ex{background:transparent;border:1px dashed var(--rule2);color:var(--ink3)}

/* ── 精华摘抄（默认收起） ──────────────────────────────────── */
/* 收起是有意的：首页只留标题 + 概括，一屏能装下更多判断依据。
   展开这个动作本身进 events 表（/api/expand），是最干净的兴趣信号——
   点开摘抄意味着「这条我要细看」，比划过屏幕的 impression 强得多。 */
details.ex{margin:12px 0 0}
details.ex summary{display:inline-flex;align-items:center;gap:7px;cursor:pointer;
font-size:12px;color:var(--ink3);letter-spacing:.04em;padding:3px 9px 3px 8px;
border:1px solid var(--rule);border-radius:20px;list-style:none;user-select:none;
transition:border-color .15s,color .15s}
details.ex summary::-webkit-details-marker{display:none}
details.ex summary::before{content:"";width:5px;height:5px;border:solid currentColor;
border-width:0 1.4px 1.4px 0;transform:rotate(-45deg) translate(-1px,-1px);
transition:transform .2s}
details.ex[open] summary::before{transform:rotate(45deg) translate(-1px,-1px)}
details.ex summary:hover{border-color:var(--c2);color:var(--c2e);background:var(--c2w)}
details.ex[open] summary{color:var(--c2e);border-color:var(--c2);background:var(--c2w)}
details.ex .exn{font-family:var(--fn);font-variant-numeric:lining-nums tabular-nums}
.quotes{list-style:none;padding:0;margin:13px 0 2px 2px;border-left:2px solid var(--rule2);
animation:unfold .26s ease-out}
.quotes li{margin:0;padding:7px 0 7px 15px;font-size:15.5px;line-height:1.8;
color:var(--ink2)}
.quotes li::before{content:"「";color:var(--rule2);font-family:var(--fd)}
.quotes li::after{content:"」";color:var(--rule2);font-family:var(--fd)}

/* ── 动作条 ───────────────────────────────────────────────── */
/* 平时压到 80% 不抢视线，指针悬停或键盘聚焦时才亮到 100%。
   impeccable critique 2026-08-10 的 P2：改版前压到 .55、文字色又是
   --ink3，两个「调暗」的动作叠在一起，实测有效对比度只有 2.18:1（浅色）
   / 2.34:1（深色），比 AA 门槛低了一半——这两个按钮正是偏好学习最缺的
   反馈入口（还差 19 次点击才启动权重学习），看不清就没人点，
   等于自己把样本量掐死了。现在只留一层调暗（.8），文字色也从 --ink3
   换成对比度更高的 --ink2，边框用 color-mix 提到能过 3:1
   （WCAG 1.4.11 对控件边界的要求；原来的 --rule 本来就是给分隔线用的
   发丝线，不是设计给边框用的颜色）。
   触屏没有 hover，那里一直是全亮的，且 44px 触屏底线只加给日常阅读区
   （.item / 新闻列表）——候选池 /pool 一天要扫几百条，是刻意做成
   密集单行的反馈面，44px 高的按钮会把它拖回原来"一天只有几十条反馈"
   的窄样本问题，不适用同一条规则。 */
.acts{display:flex;gap:7px;margin-top:12px;opacity:.85;transition:opacity .18s}
.item:hover .acts,.acts:focus-within,li:hover>.acts,li:hover .acts{opacity:1}
@media(hover:none){.acts{opacity:1}}
/* 边框用 --ink3、文字用 --ink2，都是「未调暗时已经达标」的颜色
   （--ink3 对纸色 5.06:1，--ink2 对纸色 7.65:1）——上面 .acts 的 .85
   只是再压一点，不是唯一的达标手段。第一版把边框配成
   color-mix(--ink3 55%, --rule) 想营造更淡的线，结果混出来的颜色
   未调暗前就只有 2.48:1，叠上 .8 透明度更只剩 2.01:1，比 3:1 还差一截——
   量出来才发现"淡一点"和"合规"是两个方向相反的目标，不能既要好看
   又拿达标线之下的颜色去调。 */
.acts button{border:1px solid var(--ink3);
background:transparent;color:var(--ink2);
border-radius:5px;padding:2.5px 10px;cursor:pointer;font:inherit;font-size:11.5px}
.acts button:hover{border-color:var(--c1);color:var(--c1e);background:var(--c1w)}
.acts button.on{background:var(--c1);color:#fff;border-color:var(--c1e)}
.item .acts button,ol.news .acts button{min-height:32px}
@media(hover:none){
 .item .acts button,ol.news .acts button{min-height:44px;padding:2.5px 14px}
}

/* 「✕没用」之后：以前整条压到 opacity:.3，11.5-16px 的正文文字在这个
   透明度下只剩 1.93:1，等于"存在但读不出来"，还继续占着 306-394px 的
   完整卡片高度。改成收成一行——标题保留、可辨认（.5 透明度足够表达
   "已处理"），概括/摘抄/元信息/动作条一律收起，不再需要用不透明度
   假装"读不到"。 */
.item.gone,ol.news li.gone{opacity:1;padding-top:8px;padding-bottom:8px}
.item.gone .meta,.item.gone .verdict,.item.gone details.ex,.item.gone .acts,
ol.news li.gone .nmeta,ol.news li.gone .nv,ol.news li.gone .acts{display:none}
.item.gone h3,ol.news li.gone .ntitle{opacity:.5;font-size:15px}
.item.gone .ihead{gap:10px}
ol.pool li.gone{opacity:.5}

/* ── 新闻 ─────────────────────────────────────────────────── */
/* 标题独占一行、上字号、用标题体 —— 之前它和概括挤在同一行同一号，
   36 条下来分不出哪句是标题。 */
ol.news{list-style:none;padding:0;margin:0;counter-reset:n}
ol.news>li{counter-increment:n;display:grid;grid-template-columns:32px minmax(0,1fr);
gap:0 14px;padding:16px 0 15px;border-bottom:1px solid var(--rule)}
ol.news>li:last-child{border-bottom:none}
ol.news>li::before{content:counter(n,decimal-leading-zero);font-family:var(--fn);
font-size:13.5px;font-weight:600;color:var(--c2);grid-row:1/3;text-align:right;padding-top:4px;
font-variant-numeric:lining-nums tabular-nums}
.ntitle{font-family:var(--fd);font-size:17.5px;font-weight:600;line-height:1.46;
display:block;margin-bottom:3px}
.ntitle:hover{color:var(--c1e)}
.ntitle:visited{color:var(--ink3)}
.ntitle:visited:hover{color:var(--c1e)}
.nmeta{font-size:11.5px;color:var(--ink3);margin-bottom:6px;display:flex;gap:7px;
flex-wrap:wrap;align-items:center}
.nv{font-size:15px;line-height:1.76;color:var(--ink2);margin:0}
ol.news>li>.acts{margin-top:9px}
/* 搜索 / 收藏夹 / 历史 复用同一个列表，但它们只有标题 */
ol.news>li.plain{padding:9px 0}
ol.news>li.plain .ntitle{font-size:15.5px;margin-bottom:1px}
ol.news.nonum{counter-reset:none}
ol.news.nonum>li{grid-template-columns:minmax(0,1fr)}
ol.news.nonum>li::before{content:none}

/* ── 候选池 ───────────────────────────────────────────────── */
ol.pool{list-style:none;padding:0;margin:0}
ol.pool li{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
padding:7px 0;border-bottom:1px solid var(--rule);font-size:14px}
ol.pool li a{flex:1 1 320px;min-width:0}
ol.pool li a:hover{color:var(--c1e)}
ol.pool .sc{font-family:var(--fn);font-variant-numeric:lining-nums tabular-nums;
color:var(--ink3);font-size:12px;min-width:42px}
ol.pool .src{color:var(--ink3);font-size:11.5px}
ol.pool .acts{margin:0;gap:5px}

/* ── 提示 / 空态 / 表格 ────────────────────────────────────── */
/* 这里原本还有一整块 `.perm` —— 正文顶部那条权限横幅的样式。横幅在
   2026-08-09 搬进顶栏改成角标后，这块没跟着删；而角标的选择器又正好也叫
   `.perm`，两条同优先级、这条更靠后，于是它赢了。
   后果实测（注入真实角标）：角标变成 116.4×55px、top=-13px，从 56px 高的
   顶栏里翻出去 13px，`.tools` 被撑到 81px。
   平时看不见只因为权限项恰好都 resolved —— 也就是说，它只在「今天真有东西
   没拿到」的那天现形，正是页面最需要可信的那天。已删。 */
.note{color:var(--ink3);font-size:13px;line-height:1.7;margin:10px 0 0;
padding:10px 13px;background:var(--paper2);border-radius:6px}
.noitem{color:var(--ink3);font-size:13px;padding:12px 0 2px;font-style:italic}
.missing{color:var(--warn);font-size:13px;margin:8px 0 0}
.empty{color:var(--ink3);padding:60px 0;text-align:center;font-size:14px}
table.w{width:100%;border-collapse:collapse;font-size:13.5px;margin:6px 0 18px}
table.w td,table.w th{padding:6px 9px;border-bottom:1px solid var(--rule);text-align:left}
table.w th{font-size:11px;letter-spacing:.1em;color:var(--ink3);text-transform:uppercase;
font-weight:600}
table.w td{font-variant-numeric:lining-nums tabular-nums}
.bar{height:8px;background:var(--c2);border-radius:4px;display:inline-block;
vertical-align:middle;opacity:.75}
.bar.up{background:var(--ok)}.bar.down{background:var(--warn)}
.afwrap{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:18px}
footer{margin-top:56px;padding-top:16px;border-top:1px solid var(--rule);
color:var(--ink3);font-size:12px;line-height:1.7}
footer a{color:var(--c1e)}
code{font-family:ui-monospace,"Cascadia Mono",Consolas,monospace;font-size:.9em;
background:var(--sunk);padding:1px 5px;border-radius:4px}

/* 入场动画**只动 transform，绝不从 opacity:0 起步**。
   带 `both` 填充的 opacity:0 意味着：只要动画因任何原因没推进（页面未合成、
   动画被暂停），整篇简报就永久停在全透明——白屏。实测本地无头环境里就是
   这样，.item 与 .read 的 opacity 卡在 0。位移卡住最多是低 8px，看不出来；
   透明度卡住是内容全没了。阅读工具不接受这种失败模式。 */
@keyframes rise{from{transform:translateY(8px)}}
@keyframes unfold{from{transform:translateY(-5px)}}

/* ── 窄屏 ─────────────────────────────────────────────────── */
@media(max-width:1000px){
 :root{--top:auto}
 .topbar{position:static}
 .tin{flex-wrap:wrap;gap:10px 14px;padding:12px 18px;height:auto}
 .tdate{padding-left:0;border-left:none}
 .pages{order:3;width:100%;margin-left:0;overflow-x:auto;
  scrollbar-width:none;padding-bottom:2px}
 .pages::-webkit-scrollbar{display:none}
 .tools{margin-left:auto}
 form.search input{width:120px}
 form.search input:focus{width:150px}
 /* 窄屏上角标本身不在最右（它左边还有搜索框），弹层再按 right:0 贴着它算，
    340px 宽会整块甩到屏幕外（实测 left=-175）。改成脱开角标、贴住顶栏两侧。 */
 .perm{position:static}
 .permpop{left:18px;right:18px;width:auto;top:100%}
 .shell{grid-template-columns:1fr}
 .rail{position:static;height:auto;border-right:none;
  border-bottom:1px solid var(--rule);padding:10px 18px}
 .read{padding:22px 18px 70px;max-width:none}
 h2.sec,.bucket,.tierhead{scroll-margin-top:12px}
 /* 手机首屏的真正病灶：改版前左栏目录整块垂直排开要 270px，
    加上 typeset 那一步给档位（第一档必读等）也进了目录之后涨到 496px——
    实测第一条真正的文章标题被顶到 y=1075（132% 屏高，超过一整屏）。
    目录本身没有错，错的是在窄屏上还按桌面那套竖排。收成横向一行药丸，
    跟 .pages 页签一个做法：可横向划、不占垂直空间。 */
 .railh{display:none}
 .toc{flex-direction:row;overflow-x:auto;gap:6px;padding-bottom:1px;
  scrollbar-width:none}
 .toc::-webkit-scrollbar{display:none}
 .toc a{border-left:none;border:1px solid var(--rule2);border-radius:20px;
  padding:5px 12px;white-space:nowrap;font-size:12.5px}
 .toc a.lv2{padding-left:12px;font-size:11.5px;border-style:dashed}
 .toc a.lv3{padding-left:12px;font-size:10.5px;color:var(--ink3);opacity:.85}
 .toc a.on{border-color:var(--c1)}
 .toc .tn{margin-left:4px}
 /* 上面这条不再需要旧的固定字号覆写——20.5(t1)/18.5(t2)/16.5(t3)/25(头条)
    这套字号梯度在手机上同样成立，硬按一个尺寸拉平反而把 bolder 那一步
    做出来的轻重又抹掉了。.bucket b 同理，桌面的 15px 眉题在手机上不用再改。 */
}
@media(prefers-reduced-motion:reduce){
 html{scroll-behavior:auto}
 *{animation:none !important;transition:none !important}
}
/* ── 深色主题的实心色块 ───────────────────────────────────── */
/* 必须放在所有组件规则之后：这些选择器与各组件自己的 color 同优先级，
   靠后才压得住。深色下 --c1 是提亮过的橙，白字压上去只有 2.75:1，
   底变亮了字就得变暗，不能照抄浅色主题那套。 */
@media(prefers-color-scheme:dark){
 .pages a.on,.chip.mp,.acts button.on,form.search button:hover{color:#17120e}
}

@media print{
 .rail,.acts,form.search,.topbar{display:none}
 .shell{display:block}.read{padding:0;max-width:none}
 body::after{display:none}
 details.ex[open] summary{display:none}
 details.ex{margin-top:6px}
}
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
   var host=b.closest('[data-aid]');if(!host)return;
   var id=+host.dataset.aid, act=b.dataset.act;
   post('/api/'+act,{id:id});
   if(act==='fav'){b.classList.toggle('on');
     b.textContent=b.classList.contains('on')?'\\u2605 \\u5df2\\u6536\\u85cf':'\\u2606 \\u6536\\u85cf';}
   if(act==='dismiss'){host.classList.add('gone');
     b.textContent='\\u5df2\\u6807\\u8bb0\\u6ca1\\u7528';}
 });

 // 展开「精华摘抄」= 一次明确的兴趣表态，进 events 表喂 learn.py。
 // 每篇每次浏览只报一次，反复开合不刷量。
 var opened={};
 document.querySelectorAll('details.ex').forEach(function(d){
   d.addEventListener('toggle',function(){
     if(!d.open)return;
     var host=d.closest('[data-aid]');if(!host)return;
     var id=+host.dataset.aid;
     if(opened[id])return;opened[id]=1;
     post('/api/expand',{id:id});
   });
 });

 // 目录高亮：取已经越过视口上沿、且离上沿最近的那个板块标题。
 // 用 scroll 事件而不是 IntersectionObserver —— IO 的回调绑在渲染帧上，
 // 页面在后台标签页、或导出的 HTML 尚未合成时一次都不回调，高亮会永远停在
 // 错的位置。实测这个环境里 6 个 target 观察 500ms，回调 0 次。
 var links={},order=[],mark=0;
 document.querySelectorAll('.toc a[data-toc]').forEach(function(a){
   links[a.dataset.toc]=a;order.push(a.dataset.toc);});
 function spy(){
   var cur=order[0];
   for(var i=0;i<order.length;i++){
     var el=document.getElementById(order[i]);
     if(el&&el.getBoundingClientRect().top<=140)cur=order[i];
   }
   for(var k in links)links[k].classList.toggle('on',k===cur);
 }
 if(order.length){
   addEventListener('scroll',function(){
     var t=Date.now();if(t-mark<80)return;mark=t;spy();},{passive:true});
   addEventListener('resize',spy,{passive:true});
   // 点目录先立刻高亮，不等滚动落定
   document.querySelectorAll('.toc a[data-toc]').forEach(function(a){
     a.addEventListener('click',function(){
       for(var k in links)links[k].classList.toggle('on',k===a.dataset.toc);
       mark=Date.now()+400;});});
   spy();
 }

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


# ---------------------------------------------------------------------------
# 目录
# ---------------------------------------------------------------------------

# 属性顺序是固定写死的，正则才敢这么严。所有目录锚点都由 `_anchor()` 生成，
# 手写 <h2> 不会进目录 —— 这是刻意的：目录只列真板块。
_TOC_RE = re.compile(
    r'id="(?P<id>[^"]+)" data-nav="(?P<label>[^"]*)"'
    r' data-navlv="(?P<lv>\d)" data-navn="(?P<n>[^"]*)"')


def _anchor(aid: str, label: str, level: int, n) -> str:
    """The four attributes `_toc` scans for. Emit order matters — see _TOC_RE."""
    return (f'id="{esc(aid)}" data-nav="{esc(label)}" data-navlv="{level}" '
            f'data-navn="{esc(n) if n not in (None, "") else ""}"')


def _toc(body: str) -> str:
    items = [(m.group("id"), m.group("label"), int(m.group("lv")), m.group("n"))
             for m in _TOC_RE.finditer(body)]
    if len(items) < 2:
        return ""            # 单板块的页面不需要目录，给它反而是噪音
    links = "".join(
        f'<a href="#{esc(i)}" data-toc="{esc(i)}" class="lv{lv}">'
        f'<span class="tl">{esc(lab)}</span>'
        + (f'<span class="tn">{esc(n)}</span>' if n else "")
        + "</a>" for i, lab, lv, n in items)
    return f'<div class="railh">本页目录</div><nav class="toc">{links}</nav>'


# ---------------------------------------------------------------------------
# 组件
# ---------------------------------------------------------------------------

def _perm_chip(conn) -> str:
    """权限提示：顶栏上的一枚常驻角标，点开才展开明细。

    以前它是正文顶端一整块横幅，天天顶着简报的第一屏。用户 2026-08-08 要求
    去掉那块 —— 但「提醒我需要开启的权限，不许因为权限问题默默放弃」是他定的
    死规矩，所以这里换的是位置，不是存在：角标常驻顶栏，一眼看得见还差几项，
    想知道细节点一下。Markdown 导出里那一段原样保留，不受影响。
    """
    rows = conn.execute(
        "SELECT key,title,impact,howto FROM permission_issues WHERE resolved=0"
    ).fetchall()
    if not rows:
        return ""
    items = "".join(
        f"<li><b>{esc(r['title'])}</b><br>缺什么：{esc(r['impact'])}"
        f"<br>怎么开：{esc(r['howto'])}</li>" for r in rows
    )
    return (f'<div class="perm" tabindex="0" role="group" '
            f'aria-label="{len(rows)} 项能力因权限未开启而缺失">'
            f'<span class="permtag">⚠ {len(rows)} 项权限</span>'
            f'<div class="permpop"><div class="permin">'
            f'<h4>{len(rows)} 项能力因权限未开启而缺失</h4>'
            f'<p style="margin:0 0 8px;color:var(--ink3);font-size:12.5px">'
            f'不是没有内容，是没权限拿。</p><ul>{items}</ul></div></div></div>')


def _chips(r, *, show_lane: bool = True) -> str:
    # show_lane=False：本档整组都是同一个 lane 时，调用方已经在档位标题上
    # 印过一次「全部AI/全部商业」，逐条再重复同一个标签就是纯噪音——
    # 实测 2026-08-08 那期 AI/商业 标签出现在 60/60 条，信息量为零。
    out = (['<span class="chip ai">AI</span>' if r["lane"] == "ai"
            else '<span class="chip biz">商业</span>'] if show_lane else [])
    # 徽章说的是**直通的理由**，不是信源层级。以前拿 source_tier=='S' 推，
    # 结果虎嗅镜像的普通稿也顶着「公众号直通」——既不是公众号，也不是直通。
    # 现在照 allocate 写下的原文显示：公众号读得到就写公众号，读不到走官网替补
    # 就写官网渠道，让人一眼看出这篇是替补而不是编辑选的。
    why = r["must_include"] if "must_include" in r.keys() else None
    if why:
        out.append(f'<span class="chip mp">⭐ {esc(why)}</span>')
    if r["weight_lane"] == "evergreen":
        out.append('<span class="chip">长青</span>')
    if "is_explore" in r.keys() and r["is_explore"]:
        out.append('<span class="chip ex">🎲 探索位</span>')
    if r["paywalled"]:
        note = ((r["paywall_resolution"] or "").startswith("summary_only")
                and "仅公开摘要" or "开放渠道替代")
        out.append(f'<span class="chip">付费墙 · {note}</span>')
    return "".join(out)


def _acts(aid: int, favs: set[int]) -> str:
    on = " on" if aid in favs else ""
    txt = "★ 已收藏" if aid in favs else "☆ 收藏"
    return (f'<div class="acts"><button data-act="fav" class="{on.strip()}">{txt}'
            f'</button><button data-act="dismiss">✕ 没用</button></div>')


def _insight(r, favs: set[int], n: int, i: int, tier: int, *,
             is_lead: bool = False, show_lane: bool = True) -> str:
    """一条长文。默认态只有标题 + 概括，摘抄折在 <details> 里。

    tier（1/2/3）与 is_lead 只用于挑 CSS 类，不改变任何数据或筛选结果——
    见 render.py 顶部 Layout contract 与 impeccable critique 2026-08-10 的
    P3：24 条目高 306-394px、每条概括都是 5 行，均匀到没有一处大小差异，
    这正是"AI 味"的来源。给全天唯一的头条（第一档第一条）放大字号、
    摘抄默认展开；三档依次收紧，制造出真正的轻重，而不是改写任何文字。
    """
    aid = r["article_id"] if "article_id" in r.keys() else r["id"]

    excerpt = ""
    raw = r["excerpt"] if "excerpt" in r.keys() else ""
    if raw:
        try:
            quotes = json.loads(raw)
        except Exception:
            quotes = [raw]
        if isinstance(quotes, list) and quotes:
            lis = "".join(f"<li>{esc(q)}</li>" for q in quotes)
            open_attr = " open" if is_lead else ""
            excerpt = (f'<details class="ex"{open_attr}><summary>精华摘抄'
                       f'<span class="exn">{len(quotes)} 段</span></summary>'
                       f'<ul class="quotes">{lis}</ul></details>')
    if not excerpt:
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

    title = (r["headline"] if "headline" in r.keys() and r["headline"]
             else r["title"])
    cls = f"item t{tier}" + (" lead" if is_lead else "")
    return f"""<article class="{cls}" data-aid="{aid}" style="--i:{i}">
<div class="ihead"><span class="rank">{n:02d}</span><div class="ibody">
<h3><a href="/go/{aid}" target="_blank" rel="noopener">{esc(title)}</a></h3>
<div class="meta">{_chips(r, show_lane=show_lane)}<span class="src">{esc(r['source'])}</span>
<span>{esc(to_bj(r['published_at']))}</span></div>
<p class="verdict">{verdict}</p>
{excerpt}
{_acts(aid, favs)}
</div></div></article>"""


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
    head = (f'<h2 class="sec" {_anchor("sec-aff", "信源亲和度", 1, "")}>信源亲和度</h2>')
    if not d["total"]:
        return (head + '<p class="noitem">还没有数据。跑 '
                '<code>python scripts/learn.py --seed-from-digests</code> '
                '用历史曝光冷启动，或先在简报里点几篇文章。</p>')

    def rows(items, cls):
        return "".join(
            f'<tr><td>{esc(r["key"])}</td>'
            f'<td><span class="bar {cls}" style="width:{max(4, r["mean"] * 120):.0f}px">'
            f'</span> {r["mean"]:.3f}</td>'
            f'<td>{r["n"]:.1f}</td></tr>' for r in items)

    return f"""{head}
<p class="note">从点击 / 收藏 / 展开摘抄 / 标记没用学到的信源偏好（Beta-Bernoulli
后验均值）。它以 <code>affinity.source_w</code> 的权重进入每篇文章的最终分。
共 {d['total']} 个信源有证据；「证据」列是累计的正负样本量，数字小说明还不可靠。</p>
<div class="afwrap">
<table class="w"><thead><tr><th>更想看的 Top5</th><th>后验均值</th><th>证据</th></tr></thead>
<tbody>{rows(d['top'], 'up')}</tbody></table>
<table class="w"><thead><tr><th>更少看的 Bottom5</th><th>后验均值</th><th>证据</th></tr></thead>
<tbody>{rows(d['bottom'], 'down')}</tbody></table>
</div>"""


def pool_body(conn, date: str, favs: set[int], limit: int = 400) -> str:
    """当日全部候选，按分数降序，每条一行带收藏/没用。

    简报一天只有 60 条，偏好学习能拿到的反馈样本太少。候选池把可反馈的样本量
    提到几百条——Beta-Bernoulli 后验和逻辑回归 SGD 的收敛速度是数量级的差别，
    这是「越用越准」的前提。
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

    out = [f'<h2 class="sec" {_anchor("sec-pool", "候选池", 1, len(rows))}>候选池'
           f'<span class="n">{len(rows)} 条</span></h2>',
           '<p class="note">当日全部候选，按九维总分降序。'
           '<b>点这里的「☆收藏」和「✕没用」是训练偏好算法最快的方式</b>——'
           '简报一天只有几十条，这里有几百条。已进简报的标了「已入选」。</p>',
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
        dim = " gone" if r["id"] in dismissed else ""
        out.append(
            f'<li data-aid="{r["id"]}" class="{dim.strip()}">'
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
    try:
        wd = "周" + WEEKDAY[datetime.strptime(date, "%Y-%m-%d").weekday()]
    except ValueError:
        wd = ""
    toc = _toc(body)
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<header class="topbar"><div class="tin">
<a class="brand" href="/" title="PM Radar · 面向 AI 产品经理的每日筛选">
{BRAND_SVG}<span class="wm">PM Radar</span></a>
<span class="tdate">{esc(date)} · {wd}</span>
<nav class="pages">{nav}</nav>
<div class="tools">{_perm_chip(conn)}
<form class="search" action="/search" method="get">
<input name="q" placeholder="搜索全部历史" autocomplete="off" aria-label="搜索全部历史文章">
<button type="submit" aria-label="搜索" title="搜索">{SEARCH_SVG}</button></form>
</div></div></header>
<div class="shell">
<aside class="rail">{toc or ''}</aside>
<main class="read">
{body}
<footer>PM Radar · 内容第一 · 点击、收藏与展开摘抄都会持续调整推荐权重
（<a href="/weights">看它学到了什么</a>）</footer>
</main></div>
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
        return ('<p class="empty">今天还没有生成简报。<br>'
                '抓取与打分由计划任务在 07:40 完成，摘要由 Claude 在 08:00 写。</p>')

    # 权限提示不再占正文第一屏 —— 它在顶栏的常驻角标里（见 `_perm_chip`）。
    out: list[str] = []
    if ins:
        out.append(f'<h2 class="sec" {_anchor("sec-insight", "行业洞见", 1, len(ins))}>'
                   f'行业洞见<span class="n">{len(ins)} 篇</span></h2>')
        # 配额凑不满就留空位说明白，不许放宽题材去凑数。
        cfg_q = settings()["quota"]
        n_biz = sum(1 for r in ins if r["lane"] != "ai")
        if n_biz < cfg_q["insight_biz"]:
            out.append(
                f'<p class="note">非 AI 长文 {n_biz}/{cfg_q["insight_biz"]} 篇'
                f'{"　—— 今日无合格非 AI 长文" if n_biz == 0 else ""}。'
                f'题材只收互联网/科技/快消/电商/内容娱乐/商业方法论，'
                f'金融投资与生活类一律不进，宁缺勿滥。</p>')
        grouped: dict[str, list] = {}
        for r in ins:
            grouped.setdefault(
                bucket_of(r["published_at"], r["weight_lane"]) or "d7", []).append(r)
        n = 0
        empty_labels: list[str] = []
        for key, label, hint in BUCKET_SECTIONS:
            items = grouped.get(key, [])
            if not items:
                # 空板块不再各自占一整块标题+提示——2026-08-08 那期「昨日新增」
                # 0 篇，仍然按完整规格渲染标题栏，手机上把第一条真正的文章
                # 顶到了 y=1075（132% 屏高，超过一整屏）。critique 2026-08-10
                # P1 原话：「不许隐藏——隐藏会让人以为系统漏抓了」，这条约束
                # 没变，只是不再让每个空板块单独抢一屏的位置：全部合并成
                # 一行，放到本节最后（在真正有内容的板块之后），信息还在，
                # 只是不再挡在最前面。
                empty_labels.append(label)
                continue
            out.append(f'<div class="bucket" {_anchor("b-" + key, label, 2, len(items))}>'
                       f'<b>{label}</b><span>{hint}</span>'
                       f'<span class="n">{len(items)} 篇</span></div>')
            ordered = sorted(items, key=lambda x: (x["tier"] or 3, x["position"]))
            for tier, grp in groupby(ordered, key=lambda x: x["tier"] or 3):
                group = list(grp)
                lanes = {g["lane"] for g in group}
                # 三条以上且全是同一个 lane 时，在档位标题上说一次「全部AI」，
                # 逐条的 AI/商业 标签就不用再重复——量出来的：60/60 条贴同一个
                # 标签等于零信息量。样本小（1-2 条）时保留逐条标签，
                # 一句「全部AI」反而比两个小徽章更啰嗦。
                uniform = (lanes.pop() if len(lanes) == 1 and len(group) >= 3
                          else None)
                badge = (f'<span class="tierlane {uniform}">全部'
                         f'{"AI" if uniform == "ai" else "商业"}</span>'
                         if uniform else "")
                out.append(
                    f'<div class="tierhead" '
                    f'{_anchor(f"t-{key}-{tier}", TIER_LABEL.get(tier, ""), 3, "")}>'
                    f'<b>{TIER_LABEL.get(tier, "")}</b>'
                    f'<span>{TIER_HINT.get(tier, "")}</span>{badge}</div>')
                for i, r in enumerate(group):
                    n += 1
                    out.append(_insight(r, favs, n, i, tier,
                                        is_lead=(n == 1),
                                        show_lane=uniform is None))
        if empty_labels:
            out.append(f'<p class="noitem">{"、".join(empty_labels)}：本次无新增。'
                       f'不是漏抓，是这段时间确实没有新条目。</p>')
    if news:
        out.append(f'<h2 class="sec" {_anchor("sec-news", "新闻", 1, len(news))} '
                   f'style="margin-top:52px">新闻'
                   f'<span class="n">{len(news)} 条</span></h2><ol class="news">')
        for r in news:                    # 序号由 CSS counter 出，不需要 enumerate
            title = r["headline"] or r["title"]
            body = (esc(r["verdict"]) if r["verdict"] else
                    '<span class="missing">概括缺失 —— 只有标题，'
                    '尚未写「发生了什么 + 背景 + 对 AI PM 的意义」</span>')
            chip = ('<span class="chip ai">AI</span>' if r["lane"] == "ai"
                    else '<span class="chip biz">商业</span>')
            out.append(
                f'<li data-aid="{r["article_id"]}">'
                f'<div><a class="ntitle" href="/go/{r["article_id"]}" target="_blank" '
                f'rel="noopener">{esc(title)}</a>'
                f'<div class="nmeta">{chip}<span>{esc(r["source"])}</span>'
                f'<span>{esc(to_bj(r["published_at"]))}</span></div>'
                f'<p class="nv">{body}</p>{_acts(r["article_id"], favs)}</div></li>')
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
