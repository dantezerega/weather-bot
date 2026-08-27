"""Tiny cached HTTP GET. Same cache layout as the research scripts' fetch.py.

Caching is opt-in per call because this machine's disk is at 100% capacity; the 1-minute
archive is ~1MB per station-week and the research cache of it has already been deleted.
"""
from __future__ import annotations

import os
import time
import urllib.request

UA = "kalshi-wx-nowcast/0.1 (phase0)"


def get(url: str, timeout: int = 25, cache_path: str | None = None,
        retries: int = 3, pause: float = 0.12, min_cache_bytes: int = 0) -> str:
    """GET with an optional on-disk cache.

    `min_cache_bytes` refuses to cache a suspiciously short body: IEM answers an invalid
    date range with a bare CSV header, and a cached empty day is a silent data hole that
    looks exactly like calm weather.
    """
    if cache_path and os.path.exists(cache_path):
        with open(cache_path) as f:
            return f.read()
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode()
            break
        except Exception as e:                       # noqa: BLE001 - re-raised below
            last = e
            if attempt == retries:
                raise
            time.sleep(2 * (attempt + 1))
    else:                                            # pragma: no cover
        raise last                                   # type: ignore[misc]
    if cache_path and len(body) >= min_cache_bytes:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w") as f:
            f.write(body)
        os.replace(tmp, cache_path)
    time.sleep(pause)
    return body
