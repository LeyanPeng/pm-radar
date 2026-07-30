# -*- coding: utf-8 -*-
"""HTML site adapter for the 9 sources that have no usable feed.

Verified 2026-07-30: Mind the Product, Product School, Productboard,
ProductPlan, HBR, DataCamp, Airtable, IGotAnOffer all 404 or return a SPA
shell on every conventional feed path; 鸟哥笔记 serves 200 HTML from
/rss.xml but the body is an app shell.

Rather than hand-maintaining CSS selectors for nine sites (which rot on every
redesign), this is ONE extraction engine with per-site knobs. It tries three
structured routes before falling back to link heuristics:

  1. JSON-LD  (schema.org ItemList / BlogPosting / Article) — survives redesigns
  2. Embedded framework state (__NEXT_DATA__, __NUXT__, self.__next_f) — most
     of these sites are Next.js, and the article list is sitting in the payload
  3. Anchor heuristics filtered by a per-site URL path pattern

Placement matters here: listing order is a real editorial signal, and the first
few cards on a homepage are the 金刚位/焦点图 slots, so rank is recorded.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field

from .http import fetch
from .rss import parse_date, strip_html

# ---------------------------------------------------------------------------
# per-site knobs
# ---------------------------------------------------------------------------


@dataclass
class SiteRule:
    name: str
    listing_urls: list[str]
    # An article URL must match this to be accepted from anchor heuristics.
    path_re: str
    # Anchors whose URL matches these are never articles.
    deny_re: str = r"/(tag|tags|category|categories|author|page|search|about|"\
                   r"contact|privacy|terms|login|signup|feed|rss|sitemap)(/|$|\?)"
    min_title_len: int = 12
    fetch_detail: bool = True
    max_items: int = 25
    # Cards occupying the visual hero/金刚位 area — first N listing positions.
    hero_ranks: int = 3
    # Placement-only sites: the listing exposes reliable article ORDER but not
    # titles (image-only anchors + client-side rendering). We harvest rank and
    # let the site's feed supply the content. Emitted items carry no title and
    # collect.py applies them as placement updates, never as new rows.
    placement_only: bool = False
    extra: dict = field(default_factory=dict)


SITE_RULES: dict[str, SiteRule] = {
    "mindtheproduct": SiteRule(
        name="Mind the Product",
        listing_urls=["https://www.mindtheproduct.com/",
                      "https://www.mindtheproduct.com/blog/"],
        path_re=r"mindtheproduct\.com/[a-z0-9][a-z0-9\-]{10,}/?$",
    ),
    "productschool": SiteRule(
        name="Product School Blog",
        listing_urls=["https://productschool.com/blog"],
        path_re=r"productschool\.com/blog/[a-z0-9][a-z0-9\-/]{5,}",
    ),
    "productboard": SiteRule(
        name="Productboard Blog",
        listing_urls=["https://www.productboard.com/blog/"],
        path_re=r"productboard\.com/blog/[a-z0-9][a-z0-9\-/]{5,}",
    ),
    "productplan": SiteRule(
        name="ProductPlan Blog",
        listing_urls=["https://www.productplan.com/blog/"],
        path_re=r"productplan\.com/(blog|learn)/[a-z0-9][a-z0-9\-/]{4,}",
    ),
    "hbr": SiteRule(
        name="HBR",
        listing_urls=["https://hbr.org/podcasts/ideacast",
                      "https://hbr.org/topic/subject/technology-and-analytics",
                      "https://hbr.org/topic/subject/ai-and-machine-learning"],
        path_re=r"hbr\.org/(podcast/)?20\d\d/\d\d/[a-z0-9\-]{6,}",
        # HBR bodies are behind a metered paywall; paywall.py takes it from here.
        fetch_detail=True,
    ),
    "datacamp": SiteRule(
        name="DataCamp DataFramed",
        listing_urls=["https://www.datacamp.com/podcast",
                      "https://www.datacamp.com/blog"],
        path_re=r"datacamp\.com/(podcast|blog)/[a-z0-9][a-z0-9\-]{5,}",
    ),
    "airtable": SiteRule(
        name="Airtable Articles",
        listing_urls=["https://www.airtable.com/articles/product-management-trends",
                      "https://www.airtable.com/articles"],
        path_re=r"airtable\.com/articles/[a-z0-9][a-z0-9\-]{4,}",
        max_items=12,
    ),
    "igotanoffer": SiteRule(
        name="IGotAnOffer Blog",
        listing_urls=["https://igotanoffer.com/blogs/product-manager"],
        path_re=r"igotanoffer\.com/blogs/[a-z0-9\-]+/[a-z0-9][a-z0-9\-]{5,}",
    ),
    "niaogebiji": SiteRule(
        name="鸟哥笔记",
        listing_urls=["https://www.niaogebiji.com/"],
        # Verified 2026-07-30: long-form articles live at /article-{id}-1.html
        # (58 unique on the homepage). /zchndetail/ is a section index with no
        # id, and /bulletindetail/{id} holds one-line news bulletins — useful
        # for the news module but not for insights, so both are kept out here.
        path_re=r"niaogebiji\.com/article-\d+-\d+\.html",
        min_title_len=6,
        max_items=40,
    ),
    "niaogebiji_bulletin": SiteRule(
        name="鸟哥笔记·快讯",
        listing_urls=["https://www.niaogebiji.com/"],
        path_re=r"niaogebiji\.com/bulletindetail/\d+",
        min_title_len=6,
        fetch_detail=False,     # bulletins are one-liners; the title IS the item
        max_items=20,
    ),
    "huxiu": SiteRule(
        name="虎嗅·版面位",
        # www.huxiu.com/ returns 200 with a 2-byte body; /article/ is the real
        # server-rendered listing (verified 2026-07-30).
        listing_urls=["https://www.huxiu.com/article/"],
        path_re=r"huxiu\.com/article/\d+",
        min_title_len=0,
        fetch_detail=False,
        max_items=40,
        hero_ranks=6,
        # Article anchors are image-only (inner text is empty) and __NUXT__
        # carries config only — titles are fetched client-side from
        # api-ms-*.huxiu.com. Order IS reliably present, and 虎嗅 RSS already
        # gives us titles, bodies and viewCount, so we take only the ranking.
        placement_only=True,
    ),
}


# ---------------------------------------------------------------------------
# structured extraction
# ---------------------------------------------------------------------------

_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I
)
_NEXTDATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.S | re.I
)
_HREF_RE = re.compile(r'\bhref=["\']([^"\'#\s]+)["\']', re.I)
_TITLE_ATTR_RE = re.compile(r'\btitle=["\']([^"\']{6,200})["\']')
_ANCHOR_RE = re.compile(
    r'<a\b[^>]*?href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.S | re.I
)


def _iter_jsonld(text: str):
    for blob in _JSONLD_RE.findall(text or ""):
        blob = blob.strip()
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except Exception:
            # Trailing commas / concatenated objects are common; try the
            # first balanced object only.
            try:
                data = json.loads(blob[: blob.rindex("}") + 1])
            except Exception:
                continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                yield node
                stack.extend(v for v in node.values()
                             if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                stack.extend(v for v in node if isinstance(v, (dict, list)))


_ARTICLE_TYPES = {
    "article", "blogposting", "newsarticle", "report", "techarticle",
    "podcastepisode", "webpage",
}


def _jsonld_articles(text: str, base_url: str) -> list[dict]:
    out, seen = [], set()
    for node in _iter_jsonld(text):
        t = node.get("@type")
        types = {str(x).lower() for x in (t if isinstance(t, list) else [t]) if x}

        # ItemList -> follow itemListElement
        if "itemlist" in types:
            for el in node.get("itemListElement") or []:
                if not isinstance(el, dict):
                    continue
                item = el.get("item") if isinstance(el.get("item"), dict) else el
                url = item.get("url") or item.get("@id") or ""
                name = strip_html(str(item.get("name") or item.get("headline") or ""))
                if url and name:
                    u = urllib.parse.urljoin(base_url, url)
                    if u not in seen:
                        seen.add(u)
                        out.append({"url": u, "title": name,
                                    "published_at": parse_date(item.get("datePublished")),
                                    "raw_summary": strip_html(str(item.get("description") or "")),
                                    "body_text": ""})
            continue

        if not (types & _ARTICLE_TYPES):
            continue
        url = node.get("url") or node.get("mainEntityOfPage") or node.get("@id") or ""
        if isinstance(url, dict):
            url = url.get("@id") or url.get("url") or ""
        title = strip_html(str(node.get("headline") or node.get("name") or ""))
        if not (url and title):
            continue
        u = urllib.parse.urljoin(base_url, str(url))
        if u in seen:
            continue
        seen.add(u)
        body = node.get("articleBody") or ""
        out.append({
            "url": u,
            "title": title,
            "published_at": parse_date(node.get("datePublished") or node.get("dateCreated")),
            "raw_summary": strip_html(str(node.get("description") or ""))[:600],
            "body_text": strip_html(str(body)),
        })
    return out


def _nextdata_articles(text: str, base_url: str, rule: SiteRule) -> list[dict]:
    """Mine __NEXT_DATA__ for {title,slug/url,date} shaped records."""
    m = _NEXTDATA_RE.search(text or "")
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except Exception:
        return []

    found: list[dict] = []
    seen: set[str] = set()
    path_re = re.compile(rule.path_re, re.I)

    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(v for v in node if isinstance(v, (dict, list)))
            continue
        if not isinstance(node, dict):
            continue
        stack.extend(v for v in node.values() if isinstance(v, (dict, list)))

        title = node.get("title") or node.get("headline") or node.get("name")
        if not isinstance(title, str) or len(title.strip()) < rule.min_title_len:
            continue
        raw_url = (node.get("url") or node.get("permalink") or node.get("link")
                   or node.get("slug") or node.get("path") or "")
        if isinstance(raw_url, dict):
            raw_url = raw_url.get("current") or raw_url.get("url") or ""
        if not isinstance(raw_url, str) or not raw_url:
            continue
        u = urllib.parse.urljoin(base_url, raw_url)
        if not path_re.search(u) or u in seen:
            continue
        seen.add(u)
        desc = node.get("description") or node.get("excerpt") or node.get("summary") or ""
        found.append({
            "url": u,
            "title": strip_html(title),
            "published_at": parse_date(str(node.get("date") or node.get("publishedAt")
                                           or node.get("datePublished") or "")),
            "raw_summary": strip_html(str(desc))[:600],
            "body_text": "",
        })
    return found


def _placement_only(text: str, base_url: str, rule: SiteRule) -> list[dict]:
    """Harvest article URLs in DOM order, ignoring titles entirely."""
    path_re = re.compile(rule.path_re, re.I)
    out, seen = [], set()
    for href in _HREF_RE.findall(text or ""):
        u = urllib.parse.urljoin(base_url, href.strip()).split("#")[0]
        if not path_re.search(u):
            continue
        # Dedupe on the canonical article id, not the raw URL: the same card
        # links out three times with different query strings.
        m = path_re.search(u)
        key = m.group(0)
        if key in seen:
            continue
        seen.add(key)
        out.append({"url": u, "title": "", "published_at": None,
                    "raw_summary": "", "body_text": "", "placement_only": True})
    return out


def _anchor_articles(text: str, base_url: str, rule: SiteRule) -> list[dict]:
    path_re = re.compile(rule.path_re, re.I)
    deny_re = re.compile(rule.deny_re, re.I)
    out, seen = [], set()
    for href, inner in _ANCHOR_RE.findall(text or ""):
        u = urllib.parse.urljoin(base_url, href.strip())
        u = u.split("#")[0]
        if u in seen or deny_re.search(u) or not path_re.search(u):
            continue
        title = strip_html(inner)
        if len(title) < rule.min_title_len:
            # Card markup often puts the text in title=/aria-label= instead.
            m = _TITLE_ATTR_RE.search(inner)
            title = strip_html(m.group(1)) if m else title
        if len(title) < rule.min_title_len:
            continue
        seen.add(u)
        out.append({"url": u, "title": title, "published_at": None,
                    "raw_summary": "", "body_text": ""})
    return out


# ---------------------------------------------------------------------------
# detail page body extraction
# ---------------------------------------------------------------------------

_META_RE = re.compile(
    r'<meta\b[^>]*?(?:property|name)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']*)["\']',
    re.I,
)
_META_REV_RE = re.compile(
    r'<meta\b[^>]*?content=["\']([^"\']*)["\'][^>]*?(?:property|name)=["\']([^"\']+)["\']',
    re.I,
)
_ARTICLE_TAG_RE = re.compile(r"(?is)<article\b[^>]*>(.*?)</article>")
_MAIN_TAG_RE = re.compile(r"(?is)<main\b[^>]*>(.*?)</main>")
_P_RE = re.compile(r"(?is)<p\b[^>]*>(.*?)</p>")


def _metas(text: str) -> dict:
    out = {}
    for k, v in _META_RE.findall(text or ""):
        out.setdefault(k.lower(), v)
    for v, k in _META_REV_RE.findall(text or ""):
        out.setdefault(k.lower(), v)
    return out


# Site chrome that several CMSes render inside <article>/<main>, which the
# density heuristic then happily returns as "the body". Left unfiltered, every
# 鸟哥笔记 article's body was its 投稿邮箱 + 版权申明 + 跟帖评论自律公约 —
# which silently poisons every downstream quality and dedupe signal.
_BOILERPLATE_RES = [re.compile(p) for p in (
    r"如有投稿需求", r"版权及免责申明", r"版权声明", r"免责声明",
    r"跟帖评论自律", r"依法管网", r"反馈举报", r"未经授权禁止转载",
    r"本网站所有内容", r"如对文章、图片、字体等版权有疑问",
    r"^\s*(?:相关阅读|推荐阅读|热门文章|上一篇|下一篇|评论\s*\(\d+\))",
    r"^\s*(?:Share this|Subscribe to our newsletter|Sign up for our)",
    r"^\s*(?:Copyright|All rights reserved|©)",
)]


def _strip_boilerplate(paras: list[str]) -> list[str]:
    return [p for p in paras if not any(rx.search(p) for rx in _BOILERPLATE_RES)]


def extract_body(text: str) -> tuple[str, str, str | None]:
    """Return (body_text, summary, published_at) from an article page."""
    metas = _metas(text)
    summary = strip_html(metas.get("og:description") or metas.get("description") or "")
    published = parse_date(
        metas.get("article:published_time") or metas.get("datepublished")
        or metas.get("pubdate") or metas.get("date") or ""
    )

    # JSON-LD articleBody is the cleanest source when present.
    for node in _iter_jsonld(text):
        ab = node.get("articleBody")
        if isinstance(ab, str) and len(ab) > 400:
            return strip_html(ab), summary, published or parse_date(
                str(node.get("datePublished") or "")
            )

    # Otherwise take the densest <article>/<main> region by paragraph text.
    best = ""
    for rx in (_ARTICLE_TAG_RE, _MAIN_TAG_RE):
        for chunk in rx.findall(text or ""):
            paras = [strip_html(p) for p in _P_RE.findall(chunk)]
            paras = _strip_boilerplate([p for p in paras if len(p) > 40])
            joined = "\n\n".join(paras)
            if len(joined) > len(best):
                best = joined
    if not best:
        paras = [strip_html(p) for p in _P_RE.findall(text or "")]
        best = "\n\n".join(_strip_boilerplate([p for p in paras if len(p) > 40]))
    return best, summary, published


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------

def collect(site: str, *, source_key: str, source_name: str,
            http_kw: dict, want_detail: bool = True,
            listing_url: str | None = None) -> tuple[list[dict], list[str]]:
    rule = SITE_RULES.get(site)
    if not rule:
        return [], [f"{site}: no SiteRule defined"]

    errors: list[str] = []
    merged: dict[str, dict] = {}
    order: list[str] = []

    listings = [listing_url] if listing_url else rule.listing_urls
    for lurl in listings:
        res = fetch(lurl, accept="text/html,application/xhtml+xml,*/*", **http_kw)
        if not res.ok:
            errors.append(f"{site} listing {lurl}: {res.error or res.status}")
            continue

        if rule.placement_only:
            cands = _placement_only(res.text, res.url, rule)
        else:
            cands = _jsonld_articles(res.text, res.url)
            if len(cands) < 3:
                cands += _nextdata_articles(res.text, res.url, rule)
            if len(cands) < 3:
                cands += _anchor_articles(res.text, res.url, rule)

        path_re = re.compile(rule.path_re, re.I)
        for c in cands:
            u = c["url"].split("#")[0]
            if not path_re.search(u):
                continue
            if u not in merged:
                merged[u] = c
                order.append(u)
            else:
                # keep the richest version of a duplicate
                for k in ("title", "raw_summary", "body_text", "published_at"):
                    if not merged[u].get(k) and c.get(k):
                        merged[u][k] = c[k]
        if len(order) >= rule.max_items:
            break

    if not order and not errors:
        errors.append(f"{site}: listing parsed but produced 0 article links")

    out = []
    dropped_not_article: list[str] = []
    for rank, u in enumerate(order[: rule.max_items]):
        item = merged[u]
        item["url"] = u
        item["source"] = source_name or rule.name
        item["source_key"] = source_key
        item["placement_rank"] = rank
        item["placement_slot"] = "kingkong" if rank < rule.hero_ranks else "normal"
        if rule.placement_only:
            item["placement_only"] = True
            out.append(item)
            continue
        item.setdefault("view_count", None)
        item.setdefault("comment_count", None)
        item.setdefault("categories", [])
        item.setdefault("author", "")

        if want_detail and rule.fetch_detail and len(item.get("body_text") or "") < 400:
            dres = fetch(u, accept="text/html,*/*", **http_kw)
            if dres.ok:
                body, summary, published = extract_body(dres.text)
                if len(body) > len(item.get("body_text") or ""):
                    item["body_text"] = body
                item["raw_summary"] = item.get("raw_summary") or summary
                item["published_at"] = item.get("published_at") or published
            elif dres.status in (404, 410):
                # A 404 proves this URL is not an article. Mind the Product's
                # listing links author profiles (/eira-hayward) that match the
                # same slug shape as posts; keeping them would create
                # body-less rows that pollute IDF and waste a summarize slot.
                dropped_not_article.append(u)
                continue
            else:
                errors.append(f"{site} detail {u}: {dres.error or dres.status}")

        out.append(item)

    if dropped_not_article:
        errors.append(
            f"{site}: 丢弃 {len(dropped_not_article)} 个非文章链接"
            f"（详情页 404，多为作者主页）"
        )

    return out, errors
