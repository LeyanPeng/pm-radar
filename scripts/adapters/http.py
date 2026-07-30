# -*- coding: utf-8 -*-
"""Shared HTTP layer. stdlib urllib only — no requests, no aiohttp.

Design notes:
  * One polite serial fetcher. Feeds are small in number (~35) and several
    sources rate-limit; parallelism buys little and risks bans.
  * gzip/deflate accepted and decoded — feeds like Product Compass are ~1MB
    uncompressed.
  * Failures never raise out of fetch(); they return a FetchResult with ok=False
    so one dead source cannot abort the whole run.
"""
from __future__ import annotations

import gzip
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass

_LAST_CALL = {"t": 0.0}


@dataclass
class FetchResult:
    ok: bool
    status: int
    url: str            # final URL after redirects
    body: bytes
    text: str
    encoding: str
    error: str = ""

    def __bool__(self) -> bool:
        return self.ok


def _decompress(data: bytes, enc: str) -> bytes:
    if not data:
        return data
    enc = (enc or "").lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(data)
        if "deflate" in enc:
            try:
                return zlib.decompress(data)
            except zlib.error:
                return zlib.decompress(data, -zlib.MAX_WBITS)
        if "br" in enc:
            # brotli is not in the stdlib; we never advertise it, but a server
            # could still send it. Surface the raw bytes rather than crashing.
            return data
    except Exception:
        return data
    return data


def _sniff_charset(headers, body: bytes) -> str:
    ctype = headers.get("Content-Type", "") if headers else ""
    if "charset=" in ctype.lower():
        cand = ctype.lower().split("charset=", 1)[1].split(";")[0].strip().strip('"\'')
        if cand:
            return cand
    head = body[:2048].lower()
    for marker in (b'encoding="', b"encoding='", b'charset="', b"charset='", b"charset="):
        i = head.find(marker)
        if i >= 0:
            rest = head[i + len(marker):]
            cand = bytes(
                c for c in rest[:32] if 45 <= c <= 122 and c not in (34, 39, 62, 32, 59)
            ).decode("ascii", "ignore")
            if cand:
                return cand
    return "utf-8"


def fetch(
    url: str,
    *,
    user_agent: str,
    timeout: float = 25.0,
    retries: int = 2,
    polite_delay_ms: int = 250,
    headers: dict | None = None,
    accept: str = "*/*",
) -> FetchResult:
    """GET a URL. Returns FetchResult; never raises for network/HTTP errors."""
    gap = polite_delay_ms / 1000.0
    elapsed = time.monotonic() - _LAST_CALL["t"]
    if elapsed < gap:
        time.sleep(gap - elapsed)

    hdrs = {
        "User-Agent": user_agent,
        "Accept": accept,
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }
    if headers:
        hdrs.update(headers)

    last_err = ""
    status = 0
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
                body = _decompress(raw, resp.headers.get("Content-Encoding", ""))
                enc = _sniff_charset(resp.headers, body)
                try:
                    text = body.decode(enc, errors="replace")
                except LookupError:
                    enc = "utf-8"
                    text = body.decode(enc, errors="replace")
                _LAST_CALL["t"] = time.monotonic()
                return FetchResult(True, status, resp.url, body, text, enc)
        except urllib.error.HTTPError as e:
            status = e.code
            last_err = f"HTTP {e.code} {e.reason}"
            # 4xx other than 429 will not fix themselves — stop retrying.
            if 400 <= e.code < 500 and e.code != 429:
                break
        except urllib.error.URLError as e:
            last_err = f"URLError {e.reason}"
        except TimeoutError:
            last_err = f"timeout after {timeout}s"
        except Exception as e:  # noqa: BLE001 - adapter must not crash the run
            last_err = f"{type(e).__name__}: {e}"
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))

    _LAST_CALL["t"] = time.monotonic()
    return FetchResult(False, status, url, b"", "", "utf-8", last_err)


def fetch_json(url: str, **kw) -> tuple[dict | list | None, FetchResult]:
    import json

    res = fetch(url, accept="application/json, */*", **kw)
    if not res.ok:
        return None, res
    try:
        return json.loads(res.text), res
    except Exception as e:  # noqa: BLE001
        res.ok = False
        res.error = f"json decode: {e}"
        return None, res
