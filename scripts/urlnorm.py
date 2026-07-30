# -*- coding: utf-8 -*-
"""URL canonicalisation — the first and cheapest dedupe gate.

The same article reaches us through several doors: 虎嗅 RSS appends ?f=rss,
36氪 uses both 36kr.com and www.36kr.com, newsletters add utm_*, and aihot
hands us a permalink alongside the original. Canonicalising before the DB's
UNIQUE constraint sees the row means "已推送过" checks actually work.
"""
from __future__ import annotations

import re
import urllib.parse

# Tracking params — dropped everywhere.
_JUNK_PARAMS = {
    "f", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_brand", "utm_social", "utm_social-type",
    "gclid", "fbclid", "msclkid", "twclid", "igshid", "mc_cid", "mc_eid",
    "ref", "referrer", "source", "spm", "share_token", "share_source",
    "from", "from_source", "sr_share", "_hsenc", "_hsmi", "hss_channel",
    "s", "si", "trk", "trackingId", "originalSubdomain", "sh", "share",
    "publication_id", "post_id", "isFreemail", "triedRedirect", "r",
}

# Params that genuinely select content and must survive.
_KEEP_ALWAYS = {"id", "p", "page", "v", "story", "aid", "tid", "chksm"}

_HOST_ALIASES = {
    "36kr.com": "www.36kr.com",
    "m.36kr.com": "www.36kr.com",
    "m.huxiu.com": "www.huxiu.com",
    "huxiu.com": "www.huxiu.com",
    "m.niaogebiji.com": "www.niaogebiji.com",
    "niaogebiji.com": "www.niaogebiji.com",
    "woshipm.com": "www.woshipm.com",
    "mobile.twitter.com": "x.com",
    "twitter.com": "x.com",
    "www.x.com": "x.com",
}

# Sites where a numeric/slug id in the path fully identifies the article, so we
# can rewrite to a canonical shape and ignore everything else.
_PATH_IDENTITY = [
    (re.compile(r"^(?:www\.)?36kr\.com$"), re.compile(r"/p/(\d+)"), "https://www.36kr.com/p/{0}"),
    (re.compile(r"^(?:www\.)?huxiu\.com$"), re.compile(r"/article/(\d+)"), "https://www.huxiu.com/article/{0}.html"),
    (re.compile(r"^(?:www\.)?niaogebiji\.com$"), re.compile(r"/article-(\d+)-\d+\.html"), "https://www.niaogebiji.com/article-{0}-1.html"),
    (re.compile(r"^(?:www\.)?niaogebiji\.com$"), re.compile(r"/bulletindetail/(\d+)"), "https://www.niaogebiji.com/bulletindetail/{0}"),
    (re.compile(r"^mp\.weixin\.qq\.com$"), re.compile(r"/s/([A-Za-z0-9_\-]+)"), "https://mp.weixin.qq.com/s/{0}"),
    (re.compile(r"^(?:www\.)?woshipm\.com$"), re.compile(r"/[a-z\-]+/(\d+)\.html"), "https://www.woshipm.com/p/{0}.html"),
    (re.compile(r"^x\.com$"), re.compile(r"/([^/]+)/status/(\d+)"), "https://x.com/{0}/status/{1}"),
]


def canonicalize(url: str) -> str:
    """Return a canonical form of `url`. Never raises; returns input on failure."""
    if not url:
        return ""
    u = url.strip()
    if u.startswith("//"):
        u = "https:" + u
    if not re.match(r"^https?://", u, re.I):
        if "." not in u.split("/")[0]:
            return u
        u = "https://" + u

    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return u

    host = (p.hostname or "").lower().rstrip(".")
    host = _HOST_ALIASES.get(host, host)
    if host.startswith("www.") and host.count(".") == 1:
        # never strip www when it would break the host (e.g. www.co)
        pass

    path = p.path or "/"

    # Site-specific identity rewrite wins outright.
    for host_re, path_re, tmpl in _PATH_IDENTITY:
        if host_re.match(host):
            m = path_re.search(path)
            if m:
                return tmpl.format(*m.groups())

    # generic cleanup
    path = re.sub(r"//+", "/", path)
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    path = re.sub(r"/(index|default)\.(html?|php|aspx?)$", "", path, flags=re.I)
    if not path:
        path = "/"

    kept = []
    for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=False):
        lk = k.lower()
        if lk in _KEEP_ALWAYS:
            kept.append((k, v))
        elif lk in _JUNK_PARAMS or lk.startswith(("utm_", "mtm_", "pk_", "_ga")):
            continue
        else:
            kept.append((k, v))
    kept.sort()
    query = urllib.parse.urlencode(kept)

    scheme = "https" if p.scheme in ("http", "https", "") else p.scheme
    netloc = host
    if p.port and p.port not in (80, 443):
        netloc = f"{host}:{p.port}"

    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def domain_of(url: str) -> str:
    try:
        h = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return _HOST_ALIASES.get(h, h)


def is_wechat_url(url: str) -> bool:
    return domain_of(url) == "mp.weixin.qq.com"
