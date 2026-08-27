"""Timezone and hashing helpers.

Every datetime in this codebase is timezone-aware UTC. `utc()` is the only place
allowed to build one from a naive value, and it refuses to guess.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math


def utc(t: dt.datetime) -> dt.datetime:
    """Assert tz-awareness and normalise to UTC. Naive input is a bug, not a default."""
    if t.tzinfo is None or t.tzinfo.utcoffset(t) is None:
        raise ValueError(f"naive datetime crossed a boundary: {t!r}")
    return t.astimezone(dt.UTC)


def parse_utc(s: str) -> dt.datetime:
    """ISO-8601 or 'YYYY-MM-DD HH:MM'. A string with no offset is assumed UTC only
    because both IEM endpoints are requested with tz=UTC explicitly."""
    s = s.strip()
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        t = dt.datetime.strptime(s, "%Y-%m-%d %H:%M")
    return utc(t.replace(tzinfo=dt.UTC) if t.tzinfo is None else t)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def fee(contracts: float, price: float) -> float:
    """Kalshi trading fee, identical to every research script:
    ceil(0.07 * C * p * (1-p) * 100)/100, with p in dollars."""
    return math.ceil(0.07 * contracts * price * (1 - price) * 100) / 100
