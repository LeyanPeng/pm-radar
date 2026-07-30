# -*- coding: utf-8 -*-
"""RSS 2.0 / Atom adapter — xml.etree only.

Handles the real-world messiness observed across our 20+ feeds:
  * RSS <item> and Atom <entry> in one code path
  * pubDate in RFC-822 ("Thu, 30 Jul 2026 00:46:11 +0800") AND the non-standard
    "2026-07-29 22:21:47  +0800" that 36氪 emits
  * content:encoded / description / summary / atom:content, longest wins
  * custom elements — 虎嗅 ships <viewCount>, which is our only real
    "浏览量" signal, so unknown children are kept rather than dropped
  * feed order preserved as placement_rank (position 0 == top of feed)
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# ---------------------------------------------------------------------------
# text helpers
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{3,}")
_CDATA_RE = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)


def strip_html(s: str) -> str:
    """HTML → plain text, preserving paragraph breaks.

    Paragraph breaks matter downstream: textquality measures inter-paragraph
    semantic drift, so collapsing everything to one line would destroy a
    whole quality dimension.
    """
    if not s:
        return ""
    s = _CDATA_RE.sub(r"\1", s)
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li|h[1-6]|tr|blockquote)>", "\n\n", s)
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    s = s.replace(" ", " ").replace("　", " ")
    s = _WS_RE.sub(" ", s)
    s = _NL_RE.sub("\n\n", s)
    return s.strip()


def localname(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


# ---------------------------------------------------------------------------
# date parsing
# ---------------------------------------------------------------------------

_ISO_LIKE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?\s*"
    r"(Z|[+-]\d{2}:?\d{2})?"
)


def parse_date(raw: str | None) -> str | None:
    """Return ISO-8601 UTC ('...Z') or None. Tolerant by design."""
    if not raw:
        return None
    raw = raw.strip()
    if not raw:
        return None

    # RFC-822, the RSS default
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, IndexError):
        pass

    # ISO-ish, incl. 36氪's "2026-07-29 22:21:47  +0800"
    m = _ISO_LIKE.search(raw)
    if m:
        y, mo, d, hh, mm, ss, tz = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
        except ValueError:
            return None
        if tz and tz != "Z":
            tz = tz.replace(":", "")
            sign = 1 if tz[0] == "+" else -1
            off = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])) * sign
            dt = dt.replace(tzinfo=timezone(off))
        else:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # bare date
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
    return None


def _to_int(v) -> int | None:
    if v is None:
        return None
    m = re.search(r"\d[\d,]*", str(v))
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# entry extraction
# ---------------------------------------------------------------------------

_BODY_FIELDS = ("encoded", "content", "description", "summary", "subtitle")
_DATE_FIELDS = ("pubdate", "published", "updated", "date", "created", "issued")
_VIEW_FIELDS = ("viewcount", "views", "readcount", "hits", "pageviews")
_COMMENT_FIELDS = ("comments", "commentcount", "comment_count", "replies")


def _link_of(entry: ET.Element) -> str:
    # Atom: <link rel="alternate" href="..."/> ; RSS: <link>text</link>
    best = ""
    for ch in entry:
        if localname(ch.tag).lower() != "link":
            continue
        href = ch.get("href")
        rel = (ch.get("rel") or "alternate").lower()
        if href:
            if rel == "alternate":
                return href.strip()
            best = best or href.strip()
        elif (ch.text or "").strip():
            return (ch.text or "").strip()
    if not best:
        for ch in entry:
            if localname(ch.tag).lower() == "guid" and (ch.text or "").startswith("http"):
                return (ch.text or "").strip()
    return best


def parse_entry(entry: ET.Element) -> dict:
    fields: dict[str, list[str]] = {}
    for ch in entry.iter():
        if ch is entry:
            continue
        name = localname(ch.tag).lower()
        txt = (ch.text or "").strip()
        if txt:
            fields.setdefault(name, []).append(txt)

    def first(*names) -> str:
        for n in names:
            if fields.get(n):
                return fields[n][0]
        return ""

    title = strip_html(first("title"))
    link = _link_of(entry)

    # Longest body candidate wins: description is often a teaser while
    # content:encoded holds the full article.
    body_raw = ""
    for f in _BODY_FIELDS:
        for cand in fields.get(f, []):
            if len(cand) > len(body_raw):
                body_raw = cand
    body = strip_html(body_raw)

    summary = strip_html(first("summary", "description"))
    if summary and len(summary) > 600:
        summary = summary[:600].rstrip() + "…"

    published = None
    for f in _DATE_FIELDS:
        published = parse_date(first(f))
        if published:
            break

    views = None
    for f in _VIEW_FIELDS:
        views = _to_int(first(f))
        if views is not None:
            break
    comments = None
    for f in _COMMENT_FIELDS:
        c = first(f)
        if c and not c.startswith("http"):   # RSS <comments> is often a URL
            comments = _to_int(c)
            if comments is not None:
                break

    return {
        "title": title,
        "url": link,
        "raw_summary": summary or (body[:600] if body else ""),
        "body_text": body,
        "published_at": published,
        "view_count": views,
        "comment_count": comments,
        "author": first("creator", "author", "name"),
        "categories": [c for c in fields.get("category", [])][:8],
    }


def parse(text: str, *, source_key: str = "", source_name: str = "") -> list[dict]:
    """Parse a feed document into normalised item dicts."""
    if not text:
        return []
    # Some feeds ship a BOM or leading whitespace before the declaration.
    text = text.lstrip("﻿ \t\r\n")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        # Retry after dropping control chars that are illegal in XML 1.0.
        cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        try:
            root = ET.fromstring(cleaned)
        except ET.ParseError:
            return []

    entries = [e for e in root.iter() if localname(e.tag).lower() in ("item", "entry")]
    out = []
    for rank, e in enumerate(entries):
        item = parse_entry(e)
        if not item["title"] or not item["url"]:
            continue
        item["source_key"] = source_key
        item["source"] = source_name
        item["placement_rank"] = rank
        item["placement_slot"] = "headline" if rank == 0 else "normal"
        out.append(item)
    return out


def looks_like_feed(text: str) -> bool:
    """Guard against sources that 200 with an HTML shell instead of XML.

    Observed on 鸟哥笔记 /rss.xml and every.to/feed — both return 200 with a
    SPA document. Without this check they'd silently contribute zero items and
    look like a parser bug.
    """
    head = (text or "").lstrip("﻿ \t\r\n")[:400].lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        return False
    return ("<rss" in head or "<feed" in head or "<?xml" in head
            or "<rdf:rdf" in head)
