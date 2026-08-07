# -*- coding: utf-8 -*-
"""Adapter registry.

Every adapter returns (items, errors). Errors are strings, never exceptions:
a dead source must degrade the digest, not abort the run.

Normalised item keys (all optional except title/url):
    title title_orig url raw_summary body_text published_at discovered_at
    view_count comment_count point_count author categories category
    aihot_id aihot_score aihot_permalink aihot_source_count aihot_signal_count
    source source_key placement_rank placement_slot
"""
from __future__ import annotations

from . import aihot_v1, html_site, jsonfeed, rss
from .http import fetch, fetch_json

__all__ = ["aihot_v1", "html_site", "jsonfeed", "rss", "fetch", "fetch_json",
           "collect_source"]


def collect_source(src, *, http_kw: dict, want_detail: bool = True,
                   window: str = "7d") -> tuple[list[dict], list[str]]:
    """Dispatch one config.sources.Source to its adapter."""
    if src.adapter == "rss":
        res = fetch(src.url, accept="application/rss+xml,application/xml,text/xml,*/*",
                    **http_kw)
        if not res.ok:
            return [], [f"{src.key}: {res.error or res.status}"]
        if not rss.looks_like_feed(res.text):
            return [], [f"{src.key}: 200 but body is not a feed (SPA shell?) — "
                        f"needs an html adapter"]
        return rss.parse(res.text, source_key=src.key, source_name=src.name), []

    if src.adapter == "jsonfeed":
        data, res = fetch_json(src.url, **http_kw)
        if data is None:
            return [], [f"{src.key}: {res.error or res.status}"]
        return jsonfeed.parse(data, source_key=src.key, source_name=src.name), []

    if src.adapter == "aihot_v1":
        ep = src.extra.get("endpoint", "items")
        if ep == "items":
            return aihot_v1.fetch_items(
                mode=src.extra.get("mode", "selected"), window=window,
                source_key=src.key, http_kw=http_kw,
            )
        if ep == "hot-topics":
            return aihot_v1.fetch_hot_topics(source_key=src.key, http_kw=http_kw)
        if ep == "dailies":
            return aihot_v1.fetch_daily(source_key=src.key, http_kw=http_kw)
        return [], [f"{src.key}: unknown aihot endpoint {ep!r}"]

    if src.adapter == "html":
        return html_site.collect(
            src.site or src.key, source_key=src.key, source_name=src.name,
            http_kw=http_kw, want_detail=want_detail,
        )

    if src.adapter == "cdp":
        # 常驻 Chrome（PMRadar-Chrome 计划任务，调试端口 9333）+ 零依赖 CDP 客户端。
        # 以前这里直接返回空并记权限清单——开关是空的，用户就算开了也不干活。
        # 现在真的会去取；浏览器没起来才退回权限清单，且说清楚是哪一步没成。
        if not src.site:
            return [], [f"{src.key}: cdp 源必须指定 site（解析规则复用 html_site）"]
        import cdp as _cdp
        from .http import FetchResult

        def _browser_get(u: str) -> FetchResult:
            html, st = _cdp.fetch(u, timeout=40)
            return FetchResult(ok=bool(html), status=200 if html else 0,
                               url=u, body=html.encode("utf-8", "ignore"),
                               text=html, encoding="utf-8",
                               error="" if html else st)

        ok, msg = _cdp.health()
        if not ok and not _cdp.wake():
            return [], [f"{src.key}: 浏览器没起来（{msg}）"]
        return html_site.collect(
            src.site, source_key=src.key, source_name=src.name,
            http_kw=http_kw, want_detail=want_detail,
            listing_url=src.url, fetch_fn=_browser_get,
        )

    return [], [f"{src.key}: unknown adapter {src.adapter!r}"]
