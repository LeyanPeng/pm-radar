# -*- coding: utf-8 -*-
"""JSON Feed adapter (jsonfeed.org). Used by aihot's /api/public/feed."""
from __future__ import annotations

from .rss import parse_date, strip_html


def parse(data: dict, *, source_key: str = "", source_name: str = "") -> list[dict]:
    if not isinstance(data, dict):
        return []
    items = data.get("items") or []
    feed_title = data.get("title") or source_name
    out = []
    for rank, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        url = it.get("url") or it.get("external_url") or ""
        title = strip_html(it.get("title") or "")
        if not url or not title:
            continue
        body = strip_html(it.get("content_html") or "") or (it.get("content_text") or "")
        summary = strip_html(it.get("summary") or "") or body[:600]
        author = ""
        a = it.get("authors") or ([it["author"]] if it.get("author") else [])
        if a and isinstance(a, list) and isinstance(a[0], dict):
            author = a[0].get("name", "")
        out.append({
            "title": title,
            "url": url,
            "raw_summary": summary[:600],
            "body_text": body,
            "published_at": parse_date(it.get("date_published") or it.get("date_modified")),
            "view_count": None,
            "comment_count": None,
            "author": author,
            "categories": list(it.get("tags") or [])[:8],
            "source_key": source_key,
            "source": source_name or feed_title,
            "placement_rank": rank,
            "placement_slot": "headline" if rank == 0 else "normal",
        })
    return out
