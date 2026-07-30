# -*- coding: utf-8 -*-
"""AI HOT /api/v1 adapter.

We talk to v1 directly rather than shelling out to the locally installed
`aihot` skill: that skill is pinned to the legacy /api/public/* surface, which
carries a published shutdown date of 2026-12-31. v1 also exposes three things
the legacy API does not, and all three feed our scoring model:

  hot-topics        sourceCount / signalCount  -> `corroboration` dimension
  dailies/{date}    editorial archive          -> only way back past 7 days
                                                  (items window is capped at 7d),
                                                  i.e. our evergreen lane
  selected/changes  incremental sync           -> cheap cross-day dedupe

Endpoint facts verified against the live openapi-v1.json on 2026-07-30:
  items:  mode=selected|all, window=24h|7d ONLY, by=timeline|published,
          limit 1..100, opaque cursor that expires once its anchor leaves the
          rolling window (invalid_cursor -> restart from page 1).
  category slugs: ai-models | ai-products | industry | paper | tip
"""
from __future__ import annotations

import urllib.parse

from .http import fetch_json
from .rss import parse_date, strip_html

BASE = "https://aihot.virxact.com"
CATEGORIES = ("ai-models", "ai-products", "industry", "paper", "tip")

# daily report section label (Chinese) -> items API category slug
SECTION_TO_CATEGORY = {
    "模型发布/更新": "ai-models",
    "产品发布/更新": "ai-products",
    "行业动态": "industry",
    "论文研究": "paper",
    "技巧与观点": "tip",
}


def _s(node, *keys, default=""):
    """Safely walk nested dicts: _s(item, 'source', 'name')."""
    cur = node
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    return cur if cur not in (None, "") else default


def _norm_item(it: dict, *, source_key: str, rank: int) -> dict | None:
    """Normalise one v1 item. Returns None if unusable."""
    if not isinstance(it, dict):
        return None
    title = strip_html(it.get("title") or "")
    url = _s(it, "links", "original") or _s(it, "links", "aihot")
    if not title or not url:
        return None

    src_name = _s(it, "source", "name") or _s(it, "source") or "AI HOT"
    summary = strip_html(it.get("summary") or "")

    return {
        "title": title,
        "title_orig": strip_html(it.get("originalTitle") or it.get("title_en") or ""),
        "url": url,
        "raw_summary": summary[:900],
        # v1 summaries are LLM-generated. They are NOT article bodies and must
        # never be quoted as source text — leaving body_text empty makes the
        # summarize stage fetch the real article instead of paraphrasing a
        # paraphrase.
        "body_text": "",
        "published_at": parse_date(it.get("publishedAt")),
        "discovered_at": parse_date(it.get("discoveredAt")),
        "view_count": None,
        "comment_count": None,
        "aihot_id": it.get("id") or "",
        "aihot_score": it.get("score"),
        "aihot_permalink": _s(it, "links", "aihot"),
        "category": it.get("category") or "",
        "categories": [it["category"]] if it.get("category") else [],
        "source": src_name,
        "source_key": source_key,
        "placement_rank": rank,
        # aihot's own editorial pick is a genuine placement signal
        "placement_slot": "editor" if it.get("selected") else "normal",
        "author": "",
    }


# ---------------------------------------------------------------------------
# items
# ---------------------------------------------------------------------------

def fetch_items(
    *, mode: str = "selected", window: str = "7d", by: str = "timeline",
    category: str | None = None, q: str | None = None,
    limit: int = 100, max_pages: int = 6, source_key: str = "aihot",
    http_kw: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """Page through /api/v1/items. Returns (items, errors)."""
    http_kw = http_kw or {}
    if window not in ("24h", "7d"):
        window = "7d"
    if mode not in ("selected", "all"):
        mode = "selected"

    out: list[dict] = []
    errors: list[str] = []
    cursor = None
    rank = 0

    for page in range(max_pages):
        params = {"mode": mode, "window": window, "by": by,
                  "limit": max(1, min(100, limit))}
        if category:
            params["category"] = category
        if q:
            params["q"] = q
        if cursor:
            params["cursor"] = cursor
        url = f"{BASE}/api/v1/items?" + urllib.parse.urlencode(params)

        data, res = fetch_json(url, **http_kw)
        if data is None:
            errors.append(f"items[{mode}/{window}] page{page + 1}: {res.error or res.status}")
            break

        items = data.get("items") or []
        for it in items:
            n = _norm_item(it, source_key=source_key, rank=rank)
            if n:
                out.append(n)
                rank += 1

        page_info = data.get("page") or {}
        cursor = page_info.get("nextCursor") or data.get("nextCursor")
        has_next = page_info.get("hasNext")
        if has_next is None:
            has_next = bool(cursor)
        if not (has_next and cursor) or not items:
            break

    return out, errors


# ---------------------------------------------------------------------------
# hot-topics  ->  corroboration signal
# ---------------------------------------------------------------------------

def fetch_hot_topics(*, source_key: str = "aihot_hot_topics",
                     http_kw: dict | None = None) -> tuple[list[dict], list[str]]:
    """Cross-source hot stories. `sourceCount` is our multi-source corroboration
    evidence, and `sourceNames` lets us detect that a whitelisted 公众号 also
    covered the story (a placement bonus: it passed a second human filter)."""
    http_kw = http_kw or {}
    data, res = fetch_json(f"{BASE}/api/v1/hot-topics", **(http_kw or {}))
    if data is None:
        return [], [f"hot-topics: {res.error or res.status}"]

    out = []
    for rank, it in enumerate(data.get("items") or []):
        n = _norm_item(it, source_key=source_key, rank=rank)
        if not n:
            continue
        n["aihot_source_count"] = it.get("sourceCount")
        n["aihot_signal_count"] = it.get("signalCount")
        n["source_names"] = list(it.get("sourceNames") or [])
        n["story_url"] = _s(it, "links", "story")
        if not n["published_at"]:
            n["published_at"] = parse_date(it.get("latestAt"))
        n["placement_slot"] = "hero"    # by definition the day's biggest stories
        out.append(n)
    return out, []


# ---------------------------------------------------------------------------
# dailies  ->  editorial archive (the only path older than 7 days)
# ---------------------------------------------------------------------------

def _norm_daily_report(report: dict, *, source_key: str) -> list[dict]:
    out = []
    date = report.get("date") or ""
    generated = parse_date(report.get("generatedAt"))
    window_end = parse_date(report.get("windowEnd"))
    rank = 0

    for sec in report.get("sections") or []:
        label = sec.get("label") or ""
        cat = SECTION_TO_CATEGORY.get(label, "")
        for it in sec.get("items") or []:
            n = _norm_item(it, source_key=source_key, rank=rank)
            if not n:
                continue
            n["category"] = n["category"] or cat
            n["categories"] = [c for c in (n["category"],) if c]
            # Archive items carry no per-item timestamp; the report window end
            # is the tightest honest bound we have.
            n["published_at"] = n["published_at"] or window_end or generated
            n["daily_date"] = date
            n["placement_slot"] = "editor"
            out.append(n)
            rank += 1

    for it in report.get("flashes") or []:
        n = _norm_item(it, source_key=source_key, rank=rank)
        if not n:
            continue
        n["published_at"] = n["published_at"] or window_end or generated
        n["daily_date"] = date
        n["is_flash"] = True
        out.append(n)
        rank += 1

    return out


def fetch_daily(date: str | None = None, *, source_key: str = "aihot_daily",
                http_kw: dict | None = None) -> tuple[list[dict], list[str]]:
    """date=None -> latest report; else 'YYYY-MM-DD' (Shanghai calendar)."""
    http_kw = http_kw or {}
    path = "/api/v1/dailies/latest" if not date else f"/api/v1/dailies/{date}"
    data, res = fetch_json(f"{BASE}{path}", **http_kw)
    if data is None:
        # 404 simply means "that day has no report" — not an error worth alarming
        # the user about, so it is reported but not escalated.
        return [], [f"dailies({date or 'latest'}): {res.error or res.status}"]
    report = data.get("report") or data
    if not isinstance(report, dict) or not report.get("sections"):
        return [], [f"dailies({date or 'latest'}): unexpected shape"]
    return _norm_daily_report(report, source_key=source_key), []


def fetch_daily_archive(limit: int = 30, *, http_kw: dict | None = None
                        ) -> tuple[list[str], list[str]]:
    """List available report dates, newest first. Used to walk the evergreen
    lane back beyond the 7-day items window."""
    http_kw = http_kw or {}
    data, res = fetch_json(
        f"{BASE}/api/v1/dailies?limit={max(1, min(180, limit))}", **http_kw
    )
    if data is None:
        return [], [f"dailies index: {res.error or res.status}"]
    return [i["date"] for i in (data.get("items") or []) if i.get("date")], []
