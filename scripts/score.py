# -*- coding: utf-8 -*-
"""Nine-dimension scoring, three weight lanes, quota allocation, MMR selection.

Weight lanes (each normalised to 1.0 in settings.json):
    main       daily AI / business insights
    news       short items — recency and corroboration dominate, depth is 0
    evergreen  1 week .. 10 months — recency is 0, evergreen value is 0.28

Every fresh article is scored under BOTH `main` and `news`, because whether a
piece belongs in the insight tiers or the news module is a property of the
piece, not of when it arrived. Evergreen items are scored only as evergreen.

Selection is MMR, not top-N: picking purely by score fills the page with five
takes on the same story. See `mmr_select`.

Run:
    python scripts/score.py --run
    python scripts/score.py --explain --lane all --top 20
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timezone

import _bootstrap  # noqa: F401

import db
from config import lexicon, settings, sources
from dedupe import hamming
from textquality import _clamp01, _norm

DIMS = ["pm_relevance", "placement", "source_authority", "depth", "popularity",
        "recency", "corroboration", "novelty", "evergreen"]

SLOT_SCORE = {"hero": 1.0, "kingkong": 0.9, "headline": 0.8, "pinned": 0.75,
              "editor": 0.6, "normal": 0.3, "": 0.3}

BUCKET_LABEL = {"d1": "昨日新增", "d3": "近三日", "d7": "本周"}
BUCKET_ORDER = ["d1", "d3", "d7"]

# A feed date more than this far in the future is a parsing error, not news.
# HBR IdeaCast has shipped rows dated two months out; letting one through puts
# a "0 分钟前" item at the top of 必读 forever.
FUTURE_TOLERANCE_DAYS = 1.0


def parse_dt(published_at: str | None) -> datetime | None:
    if not published_at:
        return None
    try:
        return datetime.strptime(published_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


def time_bucket(age_days: float | None, cfg: dict) -> tuple[str | None, str]:
    """Map an age in days onto 昨日新增 / 近三日 / 本周.

    Returns (bucket, reason). `bucket is None` means the item may not appear in
    the fresh digest at all — the reason string is what `--explain` prints, so
    a rejection is always legible rather than a silent disappearance.
    """
    w = cfg["windows"]
    if age_days is None:
        return None, "无发布日期"
    if age_days < -FUTURE_TOLERANCE_DAYS:
        return None, f"日期在未来 {-age_days:.1f} 天（源数据错误）"
    if age_days < w["fresh_hours"] / 24.0:
        return "d1", ""
    if age_days < w["recent_days"]:
        return "d3", ""
    if age_days < w["week_days"]:
        return "d7", ""
    return None, f"超出一周（{age_days:.1f} 天前）"


# ---------------------------------------------------------------------------
# feature extraction
# ---------------------------------------------------------------------------

def pm_relevance(title: str, summary: str, body: str) -> float:
    """Weighted PM-lexicon coverage. Title hits count double — a term in the
    title means the piece is *about* it."""
    t = (title or "").lower()
    rest = f"{summary} {body[:3000]}".lower()
    total = got = 0.0
    for _group, (w, terms) in lexicon.PM_LEXICON.items():
        total += w
        hit_title = any(term in t for term in terms)
        hit_body = any(term in rest for term in terms)
        if hit_title:
            got += w * 1.0
        elif hit_body:
            got += w * 0.45
    return _clamp01(got / total * lexicon.PM_TITLE_BOOST) if total else 0.0


def placement(row) -> float:
    """Editorial prominence. `placement` was raised to 0.15 at the user's
    request — where an editor put a story is a strong quality proxy."""
    slot = SLOT_SCORE.get(row["placement_slot"] or "", 0.3)
    rank = row["placement_rank"]
    rank_score = 1.0 if rank is None else _clamp01(1.0 - (rank / 30.0))
    return _clamp01(max(slot, 0.45 * slot + 0.55 * rank_score))


def source_authority(row, tier_scores: dict) -> float:
    if row["is_ad"]:
        return 0.0          # 有广告则权重为 0
    return tier_scores.get(row["source_tier"] or "C", 0.2)


def depth_of(row) -> float:
    q = row["quality_json"]
    if not q:
        return 0.0
    try:
        return float(json.loads(q).get("depth", 0.0))
    except Exception:
        return 0.0


def popularity(row, norms: dict) -> float:
    """Views / points / comments / aihot score, normalised WITHIN each source.

    Cross-source absolutes are meaningless: 虎嗅's viewCount runs to six
    figures while a Hacker News item peaks in the hundreds.
    """
    key = row["source_key"] or ""
    parts = []
    for col, bucket in (("view_count", "view"), ("point_count", "point"),
                        ("comment_count", "comment")):
        v = row[col]
        if v is None:
            continue
        hi = norms.get((key, bucket))
        if hi and hi > 0:
            parts.append(_clamp01(math.log1p(v) / math.log1p(hi)))
    if row["aihot_score"] is not None:
        parts.append(_clamp01(row["aihot_score"] / 100.0))
    if not parts:
        return 0.35          # unknown, not zero — absence of data is not absence of interest
    return max(parts)


def event_sources(conn) -> dict[int, int]:
    """{article_id: 这篇所属事件的独立信源数}。

    改造前 corroboration 只认 aihot 自带的 `aihot_source_count`，7 天 2315 篇里
    只有 17 篇有值——覆盖率 0.7%，等于「几家在报道」这条最强的重要度信号
    99% 的时间返回 0。现在从事件表来，全量覆盖。
    """
    import json
    out: dict[int, int] = {}
    try:
        rows = conn.execute("SELECT member_ids, n_sources FROM story_events")
    except Exception:
        return out                      # 事件阶段还没跑过，退回旧口径
    for r in rows:
        try:
            ids = json.loads(r["member_ids"] or "[]")
        except (TypeError, ValueError):
            continue
        n = r["n_sources"] or 1
        for aid in ids:
            out[aid] = n
    return out


def corroboration(row, ev_sources: dict[int, int] | None = None) -> float:
    """几家独立信源在讲这件事。

    取事件级独立信源数与 aihot 自报数的较大值：前者是我们自己按 URL 域名
    （x.com 细到 @handle）数出来的，覆盖全量；后者只有极少数条目有，但它数的是
    aihot 上游的更大盘子，有值时通常更高。两者都不是对方的子集，取大不取新。
    """
    sc = row["aihot_source_count"] or 0
    if ev_sources:
        sc = max(sc, ev_sources.get(row["id"], 0))
    sig = row["aihot_signal_count"]
    if not sc:
        return 0.0
    base = math.log1p(sc) / math.log(21)
    if sig:
        base *= (0.75 + 0.25 * _clamp01(sig / 10.0))
    return _clamp01(base)


def recency(published_at: str | None, now: datetime, tau_hours: float) -> float:
    if not published_at or tau_hours <= 0:
        return 0.0
    try:
        dt = datetime.strptime(published_at, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return 0.0
    hours = max(0.0, (now - dt).total_seconds() / 3600.0)
    return math.exp(-hours / tau_hours)


def evergreen_value(row, age_days: float | None) -> float:
    """Methodology / framework language, still-high traffic despite age, and an
    absence of hard time anchors."""
    blob = f"{row['title']} {row['raw_summary'] or ''}".lower()
    method = sum(1 for t in lexicon.EVERGREEN_TERMS if t in blob)
    method_score = _norm(method, 0, 5)

    anchors = sum(1 for t in lexicon.TIMELINESS_ANCHORS if t in blob)
    timeless = 1.0 - _clamp01(anchors / 3.0)

    persistence = 0.0
    if age_days and age_days > 7 and row["view_count"]:
        # Still being read months later is the strongest evergreen evidence.
        persistence = _clamp01(math.log1p(row["view_count"]) /
                               math.log1p(200000) * min(2.0, age_days / 30.0))

    return _clamp01(0.45 * method_score + 0.30 * timeless + 0.25 * persistence)


def novelty(row, published_hashes: list[int]) -> float:
    if not published_hashes or row["simhash"] is None:
        return 1.0
    best = min(hamming(row["simhash"], h) for h in published_hashes)
    return _clamp01(best / 24.0)


def clickbait_penalty(title: str) -> float:
    for pat in lexicon.CLICKBAIT_PATTERNS:
        if re.search(pat, title or "", re.I):
            return settings()["penalties"]["clickbait_mult"]
    return 1.0


def bare_category_title(title: str) -> bool:
    """Is the title just a category label — "product management", "AI
    fundamentals" — rather than a claim about something?

    Airtable's SEO pages carry exactly this shape. An article title almost
    always contains a verb, a number, a colon or a question mark; a category
    label contains none of them.
    """
    t = title.strip()
    if not t or re.search(r"[:：?？!！—|]|\d", t):
        return False
    cjk = len(re.findall(r"[一-鿿]", t))
    if cjk:
        return cjk <= 10
    return 1 <= len(t.split()) <= 4


MUST_ACCOUNTS = ("数字生命卡兹克", "虎嗅", "36氪")


def wechat_account(rec: dict) -> str:
    """Which must-include 公众号 this row is, if any.

    Only the three the user named. Match on the aihot `source` field, which
    reads 「公众号：数字生命卡兹克」, not on the article title.
    """
    src = rec.get("source") or ""
    if "公众号" not in src:
        return ""
    for a in MUST_ACCOUNTS:
        if a in src:
            return a
    return ""


# 同一家媒体的官网/镜像渠道。用 source_key 而不是 source 里搜名字：
# 「公众号：虎嗅」和「虎嗅」两个 source 都含"虎嗅"，靠子串分不开渠道。
SITE_KEYS = {
    "huxiu": "虎嗅", "huxiu_mirror": "虎嗅",
    "36kr": "36氪", "36kr_hot": "36氪",
}


def site_account(rec: dict) -> str:
    """这一篇是不是某个必收号的**官网**稿子。"""
    return SITE_KEYS.get(rec.get("source_key") or "", "")


def editorial_key(acct: str, rec: dict) -> tuple:
    """媒体**自己**的编辑/热度信号，越靠前越大。用于排序，不参与打分。

    公众号列表读不到时，退回「我们自己算的最高分」是最差的一档——那是我们猜的，
    而用户要的恰恰是「公众号帮助筛选文章」，即别人的编辑判断。
    好在这两家自己的信号库里早就有，而且一次额外请求都不用花：

        虎嗅  → view_count，近 2 天 97/97 篇全有，六位数量级，是真实读者票选
        36氪 → 36kr_hot 是它自己的热榜，带 placement_rank 位次

    所以顺位是：公众号真选的 > 媒体自己的榜 > 我们猜的分。
    """
    if acct == "虎嗅":
        return (rec.get("view_count") or 0,)
    if acct == "36氪":
        on_list = 1 if (rec.get("source_key") == "36kr_hot") else 0
        rank = rec.get("placement_rank") or 0
        # 上了热榜的优先，榜内位次越小越靠前（没位次的排在有位次的后面）
        return (on_list, -(rank or 999))
    return (0,)


def has_editorial_signal(acct: str, rec: dict) -> bool:
    """这一篇身上到底有没有媒体自己的信号——没有就别假装按榜选的。"""
    if acct == "虎嗅":
        return bool(rec.get("view_count"))
    if acct == "36氪":
        return rec.get("source_key") == "36kr_hot"
    return False


# 只写长文的号：它们的每一篇都按长文处理，不再过体裁闸。
# 数字生命卡兹克是用户 2026-08-09 点名的 ——「全部文章都应该在长文」。
# 这不是走后门：这几个号确实不发快讯，一篇都没有，闸门对它们只会误伤。
GENRE_ESSAY_ONLY = ("数字生命卡兹克",)

# 体裁闸的三条线，都是量出来定的，别拍脑袋改。样本见 §「标定」注释。
GENRE_MIN_CHARS = 600      # 正例正文长度 10 分位 920，取 600 留足余量
GENRE_LONG_CHARS = 1500    # 正例中位 1975
GENRE_NEWS_RATE = 2.5      # 每千字公告词。正例 90 分位 1.49，负例中位 3.02


def genre_of(rec: dict) -> tuple[str, str]:
    """essay (深度长文) or news (只报事实)?

    判据是「作者在论证，还是在报事实」。长度**本身**不是判据，但长度是
    分母 —— 这是 2026-08-09 修的那个坑：

      原规则 `if news_hits >= 2: return news` 数的是公告词的**绝对个数**，
      不除以篇幅。中文深度稿几乎不可能通篇不出现「发布/推出/宣布」，于是
      6583 字的《高温火热的行业里，空调是最不赚钱的那个》因为散落 4 个公告词
      被判成新闻，6512 字的《被黄色烂梗吞噬的10后小学生》同理。
      实测标注集（卡兹克 + 虎嗅板块头条 43 条为正例）里，**37% 被误判成 news**。

      原始计数根本不可分：正例 news_hits 90 分位 = 3，负例 90 分位 = 2，
      两个分布几乎完全重叠。换成**每千字密度**立刻分开：
          正例 nrate 中位 0.46 / 90 分位 1.49
          负例 nrate 中位 3.02 / 90 分位 8.81
      阈值 2.5 落在两者之间，保住 ~95% 的正例。

    原来那句「never by length」是过度矫正。它针对的是《氪星晚报》2061 词却是
    聚合稿 —— 但聚合稿有标题标记、快讯有 URL 特征，前两条硬闸已经拦住了。
    过了硬闸之后，篇幅就是**合法证据**：通稿不会写到 1500 字。
    （注意这与 qa_length_bias 管的是两件事：那条护栏管的是**质量分**不许随字数
    水涨船高，这里判的是**体裁**。两者不冲突。）
    """
    title = " ".join((rec.get("title") or "").split())
    url = (rec.get("url_canonical") or rec.get("url") or "").lower()
    body = (rec.get("body_text") or "")[:12000]
    blob = f"{title}\n{rec.get('raw_summary', '')}\n{body}".lower()
    n_body = len(rec.get("body_text") or "")

    # ① 硬闸：聚合稿与快讯，不看别的
    for t in (*lexicon.GENRE_ROUNDUP_TITLE, *lexicon.GENRE_ROUNDUP_WEEK):
        if t.lower() in title.lower():
            return "news", f"标题含聚合稿标记「{t}」"
    for p in lexicon.GENRE_NEWS_URL:
        if re.search(p, url):
            return "news", "快讯型 URL"

    # ② 只写长文的号，直接放行
    src = rec.get("source") or ""
    for a in GENRE_ESSAY_ONLY:
        if a in src:
            return "essay", f"{a} 是只发长文的号，全部按长文"

    # ③ 短得不可能是长文
    if n_body < GENRE_MIN_CHARS:
        return "news", f"正文仅 {n_body} 字（长文下限 {GENRE_MIN_CHARS}）"

    buckets = {k: sum(1 for t in v if t.lower() in blob)
               for k, v in lexicon.GENRE_ESSAY_SIGNALS.items()}
    covered = sum(1 for v in buckets.values() if v)
    hits = sum(buckets.values())
    news_hits = sum(1 for t in lexicon.GENRE_NEWS_SIGNALS if t.lower() in blob)
    kb = max(len(blob) / 1000.0, 0.001)
    nrate = news_hits / kb

    # ④ 成规模的论证信号 —— 两种不同类型，或一种但够多
    if covered >= 2 and hits >= 4:
        top = ",".join(f"{k}×{v}" for k, v in buckets.items() if v)
        return "essay", f"论证信号 {top}"

    # ⑤ 公告词**密集**才算通稿。密度不够只说明文里提到了发布，不说明它是通稿。
    if news_hits >= 3 and nrate >= GENRE_NEWS_RATE:
        return "news", (f"公告句式密度 {nrate:.1f}/千字（×{news_hits}）"
                        f"，达通稿线 {GENRE_NEWS_RATE}")

    # ⑥ 过了以上所有闸的长稿，按长文
    if n_body >= GENRE_LONG_CHARS:
        return "essay", (f"正文 {n_body} 字且非聚合非快讯，"
                         f"公告密度仅 {nrate:.1f}/千字")

    return ("essay", f"论证信号弱({hits})但也无公告句式，按长文") if hits else \
           ("news", f"正文 {n_body} 字，既无论证也无明确公告句式，按新闻")


def biz_topic(rec: dict) -> tuple[bool, str]:
    """For lane='biz' only: is this 互联网/科技/快消, or is it 金融/房价/生活?

    DENY beats ALLOW. 2026-08-01 的非 AI 新闻 10 条全是 A 股公告，就是因为
    biz 池只有 182 条而 36氪快讯占 60 条，谁都没拦。
    """
    title = " ".join((rec.get("title") or "").split())
    body = rec.get("body_text") or ""
    summary = rec.get("raw_summary", "")

    def _hits(text: str):
        low = text.lower()
        h = [(k, t) for k, terms in lexicon.BIZ_ALLOW.items()
             for t in terms if t.lower() in low]
        h += [("科技", t.upper()) for t in lexicon.BIZ_ALLOW_TOKENS
              if re.search(rf"(?<![a-z0-9]){t}(?![a-z0-9])", low)]
        return h

    def _ok(h):
        return True, (f"{'/'.join(sorted({k for k, _ in h}))}"
                      f"（{'、'.join(t for _, t in h[:3])}）")

    # 判据是「这篇文章是关于什么」，不是「它提到过什么」——标题说了算。
    # 之前按正文前 2500 字扫黑名单，结果《光刻机简史：一束光如何走了六十九年》
    # 因为文中顺带提了一句「股价」被毙，《奈飞拟斥资2亿美元获得女足世界杯
    # 转播权》也一样。中文商业报道几乎不可能通篇不出现一个财经词。
    title_deny = [t for t in lexicon.BIZ_DENY if t in title]
    if title_deny:
        return False, f"标题即财经/民生题材「{'、'.join(title_deny[:3])}」"

    th = _hits(title)
    if th:
        return _ok(th)

    # 标题没表态时才看正文，且要求黑名单词成规模（≥3 个不同词），
    # 顺带提一两次不算。
    body_deny = {t for t in lexicon.BIZ_DENY if t in f"{summary} {body[:2500]}"}
    if len(body_deny) >= 3:
        return False, (f"正文密集出现财经/民生词「{'、'.join(sorted(body_deny)[:3])}」"
                       f"等 {len(body_deny)} 个")

    bh = _hits(f"{summary} {body[:800]}")
    if bh:
        return _ok(bh)
    if body_deny:
        return False, f"命中禁区「{'、'.join(sorted(body_deny))}」且无任何题材归属"
    # 出处放行要求它确实是篇文章。Stratechery 的《Vacation: Week of July 27》
    # 是一条请假通知，靠出处也不该进。
    if (rec.get("source_key") or "") in lexicon.BIZ_TECH_SOURCES and len(body) > 800:
        return True, f"窄口径科技媒体出品（{rec.get('source_key')}），出处即领域"
    return False, "不属于互联网/科技/快消/电商/内容娱乐/商业方法论任何一类"


def generic_page(rec: dict) -> str:
    """Is this an evergreen SEO landing page rather than an article?

    Returns a reason string (truthy) to reject, "" to keep.

    Two signals must agree. A URL hit alone convicts Simon Willison's
    《An opinionated guide to using AI》 and Aakash Gupta's PM design guide —
    both genuinely good. So the URL is only the *suspicion*; conviction needs
    either a title that is purely a category noun, or a body that contains
    neither a time reference nor a single concrete number.
    """
    url = (rec.get("url_canonical") or rec.get("url") or "").lower()
    title = " ".join((rec.get("title") or "").split())
    if any(re.search(p, url, re.I) for p in lexicon.GENERIC_URL_STRONG):
        return "笼统页：词条/价目/关于页 URL"

    weak = any(re.search(p, url, re.I) for p in lexicon.GENERIC_URL_WEAK)
    medium = any(re.search(p, url, re.I) for p in lexicon.GENERIC_URL_MEDIUM)
    explicit = any(re.search(p, title, re.I)
                   for p in lexicon.GENERIC_TITLE_PATTERNS)

    # A URL signal is required in every rule below. `bare_category_title` on its
    # own convicted 《Luma Agents 上线 Layers 图层提取功能》 and Ethan Mollick's
    # 《Choosing to Stay Human》 — short titles are not evidence of a glossary.
    if medium and (explicit or bare_category_title(title)):
        return "笼统页：/what-is 型 URL＋标题只有定义没有主张"

    # Hollow = neither a time reference nor one concrete number in the opening
    # 2000 chars. Scanning the whole body defeats the test: any long page picks
    # up a stray year in a footnote.
    text = f"{title} {rec.get('raw_summary', '')} {rec.get('body_text', '')[:2000]}"
    hollow = (not any(re.search(p, text, re.I)
                      for p in lexicon.CONCRETE_NUMBER_PATTERNS)
              and not any(t in text.lower() for t in lexicon.TIMELINESS_ANCHORS))

    if weak and (explicit or hollow):
        return f"笼统页：指南型 URL＋{'标题是纯品类词' if explicit else '无时间指代无具体数字'}"
    return ""


# ---------------------------------------------------------------------------
# affinity (learned preferences)
# ---------------------------------------------------------------------------

def load_affinity(conn) -> dict:
    out = {}
    for r in conn.execute("SELECT kind, key, alpha, beta FROM affinity"):
        mean = r["alpha"] / (r["alpha"] + r["beta"])
        out[(r["kind"], r["key"])] = 2.0 * mean - 1.0
    return out


def article_affinity(row, aff: dict, cfg: dict) -> float:
    a = cfg["affinity"]
    s = aff.get(("source", row["source_key"] or ""), 0.0)
    c = aff.get(("category", row["category"] or ""), 0.0)
    tags = [t for t in (row["tags"] or "").split(",") if t]
    t = max((aff.get(("tag", x), 0.0) for x in tags), default=0.0)
    return _clamp01((a["source_w"] * s + a["tag_w"] * t + a["category_w"] * c
                     + 1.0) / 2.0) * 2.0 - 1.0


def coldstart_beta(conn, cfg: dict) -> float:
    a = cfg["affinity"]
    n = conn.execute("SELECT COUNT(DISTINCT digest_date) c FROM events").fetchone()["c"]
    return a["beta"] if n >= a["coldstart_days"] else a["beta_coldstart"]


# ---------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------

def active_weights(conn, lane: str, cfg: dict) -> dict:
    row = conn.execute(
        "SELECT json FROM weights WHERE lane=? AND active=1 "
        "ORDER BY version DESC LIMIT 1", (lane,)).fetchone()
    if row:
        try:
            return json.loads(row["json"])
        except Exception:
            pass
    return dict(cfg["weights_base"][lane])


def source_norms(conn) -> dict:
    """Per-source maxima used to normalise popularity."""
    out = {}
    for col, bucket in (("view_count", "view"), ("point_count", "point"),
                        ("comment_count", "comment")):
        for r in conn.execute(
            f"SELECT source_key k, MAX({col}) m FROM articles "
            f"WHERE {col} IS NOT NULL GROUP BY source_key"
        ):
            out[(r["k"], bucket)] = r["m"]
    return out


def score_rows(conn, *, verbose: bool = False) -> list[dict]:
    cfg = settings()
    now = datetime.now(timezone.utc)
    tier_scores = cfg["source_tier_scores"]
    norms = source_norms(conn)
    aff = load_affinity(conn)
    ev_src = event_sources(conn)
    beta = coldstart_beta(conn, cfg)
    weights = {ln: active_weights(conn, ln, cfg)
               for ln in ("main", "news", "evergreen")}
    taus = cfg["recency_tau_hours"]

    pub_hashes = [r["simhash"] for r in conn.execute(
        "SELECT simhash FROM published WHERE simhash IS NOT NULL") if r["simhash"]]

    # 'scored' is included so re-running the stage is idempotent: an
    # interrupted run that already scored some rows must not empty the pool on
    # resume. 'suppressed' and 'published' stay out — those are final verdicts.
    rows = conn.execute(
        "SELECT * FROM articles WHERE status IN ('new','scored') ORDER BY id"
    ).fetchall()

    scored = []
    for row in rows:
        dt = parse_dt(row["published_at"])
        age = (now - dt).total_seconds() / 86400 if dt else None
        bucket, bucket_reason = time_bucket(age, cfg)

        f = {
            "pm_relevance": pm_relevance(row["title"], row["raw_summary"] or "",
                                         row["body_text"] or ""),
            "placement": placement(row),
            "source_authority": source_authority(row, tier_scores),
            "depth": depth_of(row),
            "popularity": popularity(row, norms),
            "corroboration": corroboration(row, ev_src),
            "novelty": novelty(row, pub_hashes),
            "evergreen": evergreen_value(row, age),
        }

        lane_scores = {}
        wl = row["weight_lane"] or "main"
        lanes = ["evergreen"] if wl == "evergreen" else ["main", "news"]
        for ln in lanes:
            f_ln = dict(f)
            f_ln["recency"] = recency(row["published_at"], now, taus[ln])
            base = sum(weights[ln][d] * f_ln.get(d, 0.0) for d in DIMS)
            base *= clickbait_penalty(row["title"])
            if row["is_ad"]:
                base = 0.0
            a = article_affinity(row, aff, cfg)
            lane_scores[ln] = {
                "base": round(base, 5),
                "final": round(base * (1.0 + beta * a), 5),
                "affinity": round(a, 4),
                "features": {k: round(v, 4) for k, v in f_ln.items()},
            }

        best_lane = max(lane_scores, key=lambda k: lane_scores[k]["final"])
        rec = {
            "id": row["id"], "title": row["title"], "source": row["source"],
            "source_key": row["source_key"], "source_tier": row["source_tier"],
            "lane": row["lane"], "weight_lane": wl, "url": row["url_canonical"],
            "simhash": row["simhash"], "cluster_id": row["cluster_id"],
            "auto_pass": row["auto_pass"], "is_ad": row["is_ad"],
            "paywalled": row["paywalled"],
            "paywall_resolution": row["paywall_resolution"],
            "published_at": row["published_at"], "age_days": age,
            "time_bucket": bucket, "bucket_reason": bucket_reason,
            "tags": row["tags"], "category": row["category"],
            # 媒体自己的编辑/热度信号，供 editorial_key 挑当日主文用。
            # 不参与九维打分——它们是「别人怎么排」，不是「我们怎么评」。
            "view_count": row["view_count"], "placement_rank": row["placement_rank"],
            "word_count": row["word_count"], "url_canonical": row["url_canonical"],
            "body_text": row["body_text"] or "", "raw_summary": row["raw_summary"] or "",
            "lanes": lane_scores, "best_lane": best_lane,
        }
        scored.append(rec)

        conn.execute(
            "UPDATE articles SET features_json=?, base_score=?, final_score=?, "
            "status='scored' WHERE id=?",
            (json.dumps(lane_scores, ensure_ascii=False),
             lane_scores[best_lane]["base"], lane_scores[best_lane]["final"],
             row["id"]))
    conn.commit()
    return scored


# ---------------------------------------------------------------------------
# MMR selection
# ---------------------------------------------------------------------------

def mmr_select(cands: list[dict], k: int, lane: str, lam: float,
               *, seen: list[int] | None = None) -> list[dict]:
    """Maximal Marginal Relevance.

    pick = argmax [ lam * score(d) - (1-lam) * max_sim(d, already_selected) ]

    This is the anti-homogeneity gate: two strong takes on Agent pricing should
    not both make the page just because both score well.
    """
    pool = sorted(cands, key=lambda c: -c["lanes"][lane]["final"])
    chosen: list[dict] = []
    chosen_hashes: list[int] = list(seen or [])
    used_clusters: set[str] = set()

    while pool and len(chosen) < k:
        best, best_val = None, -1e9
        for c in pool:
            if c["cluster_id"] and c["cluster_id"] in used_clusters:
                continue        # one article per event
            sim = 0.0
            if chosen_hashes and c["simhash"] is not None:
                closest = min(hamming(c["simhash"], h) for h in chosen_hashes)
                sim = max(0.0, 1.0 - closest / 24.0)
            val = lam * c["lanes"][lane]["final"] - (1 - lam) * sim
            if val > best_val:
                best, best_val = c, val
        if best is None:
            break
        chosen.append(best)
        if best["simhash"] is not None:
            chosen_hashes.append(best["simhash"])
        if best["cluster_id"]:
            used_clusters.add(best["cluster_id"])
        pool.remove(best)
    return chosen


# ---------------------------------------------------------------------------
# quota allocation
# ---------------------------------------------------------------------------

def allocate(conn, scored: list[dict], *, verbose: bool = False) -> dict:
    cfg = settings()
    q = cfg["quota"]
    lam = cfg["dedupe"]["mmr_lambda"]

    live = [s for s in scored if not s["is_ad"]]

    # --- hard gates ---------------------------------------------------------
    # Rejections are collected with a reason rather than silently filtered:
    # `--explain` prints them, and qa_digest.py asserts on them. The evergreen
    # lane is exempt from the date gate by design — a 6-month-old framework
    # piece is the whole point of that lane.
    rejected: list[dict] = []
    fresh, evergreen = [], []
    for s in live:
        s["genre"], s["genre_reason"] = genre_of(s)
        if s["lane"] == "biz":
            ok, why = biz_topic(s)
            s["topic_reason"] = why
            if not ok:
                s["reject_reason"] = f"非AI题材：{why}"
                rejected.append(s)
                continue
        g = generic_page(s)
        if g:
            s["reject_reason"] = g
            rejected.append(s)
            continue
        if s["weight_lane"] == "evergreen":
            evergreen.append(s)
            continue
        if not s["time_bucket"]:
            s["reject_reason"] = f"时效闸门：{s['bucket_reason']}"
            rejected.append(s)
            continue
        fresh.append(s)

    # --- 精品直通：不参与九维排序 ------------------------------------------
    # 用户原话：卡兹克/虎嗅/36氪公众号的主文章和 aihot 精选「不需要计算权重，
    # 直接纳入」。它们仍然要过广告判定（is_ad 已在 live 里滤掉）与去重。
    # 抓不到原文的直通条目只能进新闻——第一档承诺「摘抄可代替读全文」，
    # 一份二手摘要兑现不了。
    must, must_ids = [], set()
    seen_account = set()
    for s in sorted(fresh, key=lambda c: (c["age_days"] if c["age_days"] is not None else 1e9)):
        acct = wechat_account(s)
        if acct and acct not in seen_account:
            seen_account.add(acct)                 # 一天一篇主文
            why = f"{acct} 公众号当日主文"
        elif s["source_key"] == "aihot_selected":
            why = "aihot 精选（当日新增）"
        else:
            continue
        if s["id"] in must_ids:
            continue
        s["must_include"] = why
        s["must_account"] = acct
        s["has_body"] = len(s.get("body_text") or "") > 400
        must.append(s)
        must_ids.add(s["id"])

    # 虎嗅移动版板块头条：每个板块排在最前、版面最大的那篇固定纳入。
    # 用户 2026-08-08 定的口径 —— 公众号那条路已放弃，虎嗅改从 m.huxiu.com
    # 的板块结构读，板块头条本来就是编辑排出来的头条，比我们自己猜更可信。
    try:
        import huxiu_sections
        for cid, (aid, why) in huxiu_sections.picks(conn).items():
            if aid in must_ids:
                continue
            hit = [s for s in fresh if s["id"] == aid]
            if not hit:
                continue
            s = hit[0]
            s["must_include"] = why
            s["must_account"] = "虎嗅"
            s["has_body"] = len(s.get("body_text") or "") > 400
            must.append(s)
            must_ids.add(aid)
            seen_account.add("虎嗅")
    except Exception:                                       # noqa: BLE001
        pass          # 采集模块不在或没跑过就当没有板块头条，不影响其余分配

    # 公众号渠道读不到时的替补：用同一家媒体**官网**当日最高分长文顶上。
    #
    # 为什么需要：虎嗅和 36氪 的公众号列表接口撞在微信的账号级限频上
    # （`ret=200013 freq control`，实测跨 24 小时未解），而它们的内容本身
    # 一点不缺——近 14 天官网分别有 291、231 篇，正文齐全。丢掉的只是
    # 「公众号今天选了哪篇」这个编辑信号，那就用官网当日最高分顶上，
    # 而不是让这两个号的席位整天空着。
    #
    # 标注写明「官网渠道」，页面上一眼能看出这不是公众号选的——
    # 宁可说清楚是替补，也不假装成公众号主文。
    for acct in MUST_ACCOUNTS:
        if acct in seen_account:
            continue
        cands = [s for s in fresh
                 if site_account(s) == acct and s["genre"] == "essay"
                 and len(s.get("body_text") or "") > 400
                 and s["id"] not in must_ids]
        if not cands:
            continue
        # 公众号列表读得到时，用它真正选的那一篇；读不到才退回官网当日最高分。
        # 两者的差别正是用户要的那个「公众号帮助筛选文章」——最高分是我们猜的，
        # 公众号选的是编辑挑的，能拿到就不该用猜的。
        pick, why = None, ""
        try:
            import wechat_api
            pid, pwhy = wechat_api.get_pick(conn, acct)
            if pid:
                hit = [s for s in cands if s["id"] == pid]
                if hit:
                    pick, why = hit[0], pwhy or f"{acct} 公众号当日主文"
        except Exception:                                   # noqa: BLE001
            pass          # 取数服务不在就当没有编辑信号，绝不因此丢掉这个席位
        if pick is None:
            # 退到媒体自己的榜。仍然是「别人的编辑判断」，只是换了个出处——
            # 比拿我们自己的九维分去猜近得多。
            #
            # **必须先按新鲜度收口再比热度**：阅读量是随时间累积的，直接在整个
            # 一周窗口里取最大值，选出来的永远是窗口里最老的那篇
            # （实测选中了三天前的稿子，而这是「当日主文」的位子）。
            # 所以先只看昨日新增，没有才放宽到近三日。
            for bucket in ("d1", "d3"):
                withsig = [c for c in cands if has_editorial_signal(acct, c)
                           and c["time_bucket"] == bucket]
                if withsig:
                    pick = max(withsig, key=lambda c: editorial_key(acct, c))
                    why = (f"{acct} 当日阅读量最高（官网渠道·公众号读不到）"
                           if acct == "虎嗅" else
                           f"{acct} 当日自家热榜最靠前（官网渠道·公众号读不到）")
                    break
        if pick is None:
            pick = max(cands, key=lambda c: c["lanes"][c["best_lane"]]["final"])
            why = f"{acct} 当日主文（官网渠道·无编辑信号，按本站评分选）"
        seen_account.add(acct)
        pick["must_include"] = why
        pick["must_account"] = acct
        pick["has_body"] = True
        must.append(pick)
        must_ids.add(pick["id"])
    # 三个固定号的当日主文，体裁一律按长文算。
    #
    # 用户 2026-08-08 定的口径就是「这三个来源的主文固定纳入**长文**」——
    # 板块头条是虎嗅编辑自己排的头条、36氪热榜是它自家榜首，编辑信号比我们的
    # 词表判据强。而 `must_wechat` 那一步要求 genre=='essay'，判成 news 就会
    # 从长文位掉进新闻位，等于把用户指定的必入长文源架空。
    # 实测虎嗅板块头条有 8 条卡在这里（正文 878–1281 字、论证词稀疏）。
    #
    # 只提升**过了硬闸**的：聚合稿和快讯 URL 仍然按新闻，那两条不放行。
    # 影响面每天最多三篇（一号一篇），且仍要过广告、去重、题材闸。
    for s in must:
        if not s.get("must_account") or s["genre"] == "essay":
            continue
        if "聚合稿标记" in s["genre_reason"] or "快讯型 URL" in s["genre_reason"]:
            continue
        s["genre"] = "essay"
        s["genre_reason"] = (f"{s['must_account']} 固定长文源的当日主文"
                             f"（原判：{s['genre_reason']}）")

    # 直通不是无限量。aihot 精选池是 7 天窗口、首轮可能积压近百条，一天塞不下；
    # 没进的留在 status='scored'，次日仍算「新增」，直到进过一次为止。
    must.sort(key=lambda s: (0 if s.get("must_account") else 1,
                             s["age_days"] if s["age_days"] is not None else 1e9))
    # 三个必收号的主文拿洞见的保底席（每号一篇）。aihot 精选整体是纯 AI 题材，
    # 若也占满洞见，AI:非AI 就永远做不到 6:6 —— 所以它保证「进简报」，
    # 优先补洞见的 AI 名额，装不下的转新闻，再装不下的留到次日。
    must_wechat = [s for s in must if s.get("must_account") and s["genre"] == "essay"
                   and s["has_body"]]
    must_aihot = [s for s in must if s not in must_wechat]
    room_ai = max(0, q["insight_ai"] - sum(1 for s in must_wechat if s["lane"] == "ai"))
    aihot_essay = [s for s in must_aihot
                   if s["genre"] == "essay" and s["has_body"]][:room_ai]
    must_essay = must_wechat + aihot_essay
    must_ids_essay = {s["id"] for s in must_essay}
    must_news = [s for s in must if s["id"] not in must_ids_essay
                 ][: q["news_total"]]

    # --- evergreen lane -----------------------------------------------------
    # 长青也要过体裁闸：《AI互联网日报》这种聚合稿曾经从这条道绕进洞见。
    ever_pick = mmr_select([s for s in evergreen if s["genre"] == "essay"],
                           q["evergreen_max"], "evergreen", lam)

    # --- insights: AI 6 / biz 6 --------------------------------------------
    # 只有 essay 体裁进洞见：《氪星晚报》2061 词也是聚合稿，不是长文。
    ai_pool = [s for s in fresh if s["lane"] == "ai" and s["genre"] == "essay"
               and s["id"] not in must_ids]
    biz_pool = [s for s in fresh if s["lane"] == "biz" and s["genre"] == "essay"
                and s["id"] not in must_ids]
    ai_n = max(0, q["insight_ai"] - sum(1 for e in ever_pick + must_essay
                                        if e["lane"] == "ai"))
    biz_n = max(0, q["insight_biz"] - sum(1 for e in ever_pick + must_essay
                                          if e["lane"] == "biz"))

    seen_hashes = [e["simhash"] for e in ever_pick + must_essay
                   if e["simhash"] is not None]
    ai_pick = mmr_select(ai_pool, ai_n, "main", lam, seen=seen_hashes)
    seen_hashes += [c["simhash"] for c in ai_pick if c["simhash"] is not None]
    biz_pick = mmr_select(biz_pool, biz_n, "main", lam, seen=seen_hashes)

    # 按配额装配，不是先合并再按分数截断。截断会把商业挤光：直通全是 AI，
    # 排在最前，AI 的分又普遍高于商业，2026-08-03 实测因此得到 10:2。
    def _fill(cands, cap):
        out, ids = [], set()
        for c in cands:
            if len(out) >= cap:
                break
            if c["id"] in ids:
                continue
            out.append(c)
            ids.add(c["id"])
        return out

    pool_ai = must_essay + [e for e in ever_pick if e["lane"] == "ai"] + ai_pick
    pool_biz = [e for e in ever_pick if e["lane"] != "ai"] + biz_pick
    insights = (_fill([c for c in pool_ai if c["lane"] == "ai"], q["insight_ai"])
                + _fill([c for c in pool_ai if c["lane"] != "ai"]
                        + pool_biz, q["insight_biz"]))
    insights.sort(key=lambda c: (0 if c.get("must_include") else 1,
                                 -c["lanes"][c["best_lane"]]["final"]))

    # --- exploration slots: anti-filter-bubble ------------------------------
    # 探索位必须同 lane 替换，且同样只收 essay。此前它不过滤，
    # 于是拿两条 AI 换掉两条商业，配额从 6:6 变成 8:4。
    chosen_ids = {c["id"] for c in insights}
    explore = []
    for want_lane in ("ai", "biz"):
        if len(explore) >= q["explore_slots"]:
            break
        cands = sorted(
            (s for s in fresh
             if s["id"] not in chosen_ids and s["genre"] == "essay"
             and s["lane"] == want_lane
             and s["lanes"]["main"]["affinity"] < 0
             and s["lanes"]["main"]["base"] > 0),
            key=lambda c: -c["lanes"]["main"]["base"])
        droppable = [c for c in insights
                     if c["lane"] == want_lane and not c.get("must_include")]
        for e in cands[: min(1, len(droppable))]:
            e["is_explore"] = True
            insights.remove(droppable[-1])
            droppable.pop()
            insights.append(e)
            explore.append(e)

    # --- tiering ------------------------------------------------------------
    # Paywalled items with no open substitute cannot hold tier 1, which promises
    # 摘抄可代替读全文 — a teaser cannot keep that promise.
    tiers = q["insight_tiers"]
    # 直通位排在最前：它们「不需要计算权重」，所以不能拿分数跟别人比。
    ranked = sorted(insights, key=lambda c: (
        0 if c.get("must_include") else 1, -c["lanes"][c["best_lane"]]["final"]))
    assigned, idx = [], 0
    for tier_no, size in enumerate(tiers, start=1):
        for _ in range(size):
            if idx >= len(ranked):
                break
            c = ranked[idx]
            t = tier_no
            if t == 1 and (c.get("paywall_resolution") or "").startswith("summary_only"):
                t = 2
            c["tier"] = t
            assigned.append(c)
            idx += 1

    # --- news: AI 10 / biz 10, an even split -------------------------------
    used = {c["id"] for c in assigned}
    # 直通同样不能吃掉新闻的 10:10。aihot 精选清一色 AI，不设上限就会
    # 把 20 席全占成 AI（2026-08-03 实测 20:0）。装不下的留到次日。
    forced_all = [s for s in must_news if s["id"] not in used]
    forced = (_fill([s for s in forced_all if s["lane"] == "ai"], q["news_ai"])
              + _fill([s for s in forced_all if s["lane"] != "ai"], q["news_biz"]))
    used |= {s["id"] for s in forced}
    # **新闻位只收 genre=='news'。** 洞见那边一直有体裁闸，新闻这边一条都没有，
    # 于是装不进 24 个洞见名额的长文全都有资格来抢新闻位 —— 而深度稿分本来就高，
    # 抢得过快讯。2026-08-08 的结果就是 6583 字的《空调是最不赚钱的那个》、
    # 6512 字的《被黄色烂梗吞噬的10后小学生》躺在新闻列表里。
    # 长文没排上就等明天，不该降级成新闻：那是两个不同的产品面。
    news_ai = [s for s in fresh if s["lane"] == "ai" and s["id"] not in used
               and s["genre"] == "news"]
    news_biz = [s for s in fresh if s["lane"] == "biz" and s["id"] not in used
                and s["genre"] == "news"]
    f_ai = sum(1 for s in forced if s["lane"] == "ai")
    f_biz = len(forced) - f_ai
    n_ai = mmr_select(news_ai, max(0, q["news_ai"] - f_ai), "news", lam)
    n_biz = mmr_select(news_biz, max(0, q["news_biz"] - f_biz), "news", lam,
                       seen=[c["simhash"] for c in n_ai if c["simhash"] is not None])
    # 直通挤占的是名额而不是额外体量：总量恒为 news_total。
    news = (forced + n_ai + n_biz)[: q["news_total"]]
    news.sort(key=lambda c: (0 if c.get("must_include") else 1,
                             -c["lanes"]["news"]["final"]))

    buckets = Counter(c["time_bucket"] for c in assigned + news if c["time_bucket"])
    return {"insights": assigned, "news": news, "explore": explore,
            "evergreen": ever_pick, "rejected": rejected, "must": must,
            "pool": {"fresh": len(fresh), "evergreen": len(evergreen),
                     "ai": len(ai_pool), "biz": len(biz_pool),
                     "rejected": len(rejected)},
            "buckets": {b: buckets.get(b, 0) for b in BUCKET_ORDER}}


def write_shortlist(conn, sel: dict, path: str) -> None:
    payload = {
        "generated_at": db.utcnow(),
        "pool": sel["pool"],
        "buckets": sel.get("buckets", {}),
        "insights": [
            {k: c.get(k) for k in
             ("id", "tier", "title", "source", "source_tier", "url", "lane",
              "weight_lane", "best_lane", "tags", "category", "published_at",
              "age_days", "time_bucket", "word_count", "auto_pass", "paywalled",
              "paywall_resolution", "is_explore", "genre", "genre_reason",
              "topic_reason", "must_include")}
            | {"score": c["lanes"][c["best_lane"]]["final"],
               "features": c["lanes"][c["best_lane"]]["features"]}
            for c in sel["insights"]
        ],
        "news": [
            {k: c.get(k) for k in
             ("id", "title", "source", "url", "lane", "published_at",
              "time_bucket", "genre", "must_include")}
            | {"score": c["lanes"]["news"]["final"]}
            for c in sel["news"]
        ],
        "rejected_sample": [
            {"id": c["id"], "title": c["title"][:60], "url": c.get("url"),
             "reason": c.get("reject_reason", "")}
            for c in sel.get("rejected", [])[:40]
        ],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _explain(c: dict) -> None:
    ln = c["best_lane"]
    s = c["lanes"][ln]
    tag = []
    if c.get("is_explore"):
        tag.append("🎲探索位")
    if c["auto_pass"]:
        tag.append("公众号直通")
    if c["paywalled"]:
        tag.append("付费墙")
    if c.get("must_include"):
        tag.append(f"⭐直通:{c['must_include']}")
    bucket = (f"长青" if c["weight_lane"] == "evergreen"
              else BUCKET_LABEL.get(c.get("time_bucket") or "", "❓无桶"))
    print(f"\n  [{c.get('tier','-')}] {s['final']:.4f} ({ln}) 〔{bucket}〕"
          f"{c['title'][:52]} — {c['source'][:20]} {' '.join(tag)}")
    print(f"        体裁={c.get('genre','?')}｜{c.get('genre_reason','')[:52]}"
          + (f"  题材={c.get('topic_reason','')[:40]}" if c.get("topic_reason") else ""))
    feats = s["features"]
    parts = [f"{d[:4]}={feats.get(d,0):.2f}" for d in DIMS if feats.get(d, 0) > 0]
    print(f"        {' '.join(parts)}  affinity={s['affinity']:+.2f}")


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 九维打分与配额分配")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--lane", default="all")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    scored = score_rows(conn)
    print(f"打分 {len(scored)} 篇候选")

    sel = allocate(conn, scored)
    p = sel["pool"]
    print(f"候选池: 新鲜 {p['fresh']}（AI {p['ai']} / 商业 {p['biz']}）· "
          f"长青 {p['evergreen']} · 硬剔除 {p['rejected']}")
    rc = Counter(r["reject_reason"].split("：")[0] for r in sel["rejected"])
    for k, v in rc.most_common():
        print(f"   ✂ {k}: {v} 篇")
    b = sel["buckets"]
    print("时间桶: " + " · ".join(
        f"{BUCKET_LABEL[k]} {b.get(k, 0)}" for k in BUCKET_ORDER))
    mi = sel.get("must", [])
    print(f"精品直通: {len(mi)} 条候选 → 洞见 "
          f"{sum(1 for c in sel['insights'] if c.get('must_include'))} · 新闻 "
          f"{sum(1 for c in sel['news'] if c.get('must_include'))}")
    gc = Counter(c.get("genre") for c in sel["insights"])
    print(f"洞见体裁: {dict(gc)}（应全为 essay）")
    print(f"选出: 洞见 {len(sel['insights'])} 篇"
          f"（AI {sum(1 for c in sel['insights'] if c['lane']=='ai')} / "
          f"商业 {sum(1 for c in sel['insights'] if c['lane']=='biz')} / "
          f"长青 {len(sel['evergreen'])} / 探索位 {len(sel['explore'])}）"
          f" · 新闻 {len(sel['news'])} 条"
          f"（AI {sum(1 for c in sel['news'] if c['lane']=='ai')} / "
          f"商业 {sum(1 for c in sel['news'] if c['lane']=='biz')}）")

    if a.explain:
        print("\n=== 行业洞见 ===")
        for c in sel["insights"]:
            _explain(c)
        print("\n=== 新闻（前 8）===")
        for c in sel["news"][:8]:
            _explain(c)
        print(f"\n=== 被硬剔除的（前 {a.top}）===")
        for c in sorted(sel["rejected"],
                        key=lambda x: -x["lanes"][x["best_lane"]]["final"])[:a.top]:
            print(f"  ✂ {c['reject_reason']}\n     {c['title'][:56]} — "
                  f"{(c.get('url_canonical') or '')[:78]}")

    out = a.out or "data/shortlist.json"
    write_shortlist(conn, sel, out)
    print(f"\n已写出 {out}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
