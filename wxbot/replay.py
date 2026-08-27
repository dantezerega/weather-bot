"""Replay: the live bot's code path driven by the IEM archive.

Selected by config (mode: replay), not by a branch inside the strategy -- evaluate() is
called here exactly as the live harness calls it, with archive-sourced observations and
archive-sourced quotes. This is the permanent regression test: if a change moves a replay
fire, the change moved the strategy.

Pricing comes from Kalshi's 1-minute bid/ask candles, cached on disk by the research
scripts under data/candles/<ticker>.json, so a replay of the frozen sample runs offline
and reproduces the numbers in PRECOMMIT.md.
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.parse
import zoneinfo
import dataclasses
from dataclasses import dataclass

from .config import Config
from .feeds.iem import IEMArchiveFeed
from .feeds.http import get
from .kalshi import DEFAULT_BASE
from .signal import evaluate
from .strikes import parse_strike
from .types import MarketState, Obs, ObsWindow, Signal
from .util import utc

# despike.py / earlylock.py: a city-day is only usable with near-complete 1-minute
# coverage. Same constant, same reason -- a sparse day is not a quiet day.
MIN_ONEMIN_SAMPLES = 1000


@dataclass
class ArchiveKalshi:
    """Read-only Kalshi archive access, cached exactly like the research fetch.py."""
    cache_dir: str
    base: str = DEFAULT_BASE
    timeout: int = 90

    def _cache(self, *p: str) -> str:
        import os
        return os.path.join(os.path.expanduser(self.cache_dir), *p)

    def markets(self, series: str, status: str = "settled") -> list[dict]:
        out, cursor, page = [], "", 0
        while page <= 12:
            q = {"series_ticker": series, "status": status, "limit": 200}
            if cursor:
                q["cursor"] = cursor
            body = get(f"{self.base}/markets?{urllib.parse.urlencode(q)}", self.timeout,
                       self._cache("markets", f"{series}_p{page}.json"))
            d = json.loads(body)
            out += d.get("markets", [])
            cursor = d.get("cursor") or ""
            page += 1
            if not cursor:
                break
        return out

    def volume_at(self, series: str, ticker: str, fire_ts: int, day: dt.date) -> float:
        """Cumulative volume traded in this market up to the fire minute.

        The market json's `volume_fp` is FINAL volume -- the whole day's trading, most of
        it after the fire and much of it caused by the repricing this strategy trades
        against. Using it to decide whether a market was liquid enough to trade is bug #7:
        a fire-time predicate fed a settled-outcome number. This sums the 1-minute candles
        instead, which is what the live bot can actually see.

        Hourly candles are not a shortcut here: Kalshi truncates the returned window, and
        an hourly reconstruction understated fire-time volume on 12 of 25 boundary markets.
        """
        start = int(dt.datetime.combine(day - dt.timedelta(days=2), dt.time(),
                                        tzinfo=dt.UTC).timestamp())
        q = {"start_ts": start, "end_ts": fire_ts, "period_interval": 1}
        body = get(f"{self.base}/series/{series}/markets/{ticker}/candlesticks?"
                   f"{urllib.parse.urlencode(q)}", self.timeout,
                   self._cache("candles_min", f"{ticker}_{fire_ts}.json"), min_cache_bytes=20)
        return sum(float(c.get("volume_fp") or 0)
                   for c in json.loads(body).get("candlesticks", [])
                   if int(c["end_period_ts"]) <= fire_ts)

    def quotes(self, series: str, ticker: str, start_ts: int, end_ts: int) -> dict[int, tuple[float, float]]:
        """{unix_minute_end: (yes_bid, yes_ask)}; probe.py:quote_series, unchanged."""
        q = {"start_ts": start_ts, "end_ts": end_ts, "period_interval": 1}
        body = get(f"{self.base}/series/{series}/markets/{ticker}/candlesticks?"
                   f"{urllib.parse.urlencode(q)}", self.timeout,
                   self._cache("candles", f"{ticker}.json"))
        out: dict[int, tuple[float, float]] = {}
        for c in json.loads(body).get("candlesticks", []):
            b = float(c.get("yes_bid", {}).get("close_dollars") or 0)
            a = float(c.get("yes_ask", {}).get("close_dollars") or 0)
            out[int(c["end_period_ts"])] = (b, a if a > 0 else 1.0)
        return out


def quote_at(q: dict[int, tuple[float, float]], ts: int) -> tuple[float, float] | None:
    ks = [k for k in q if k <= ts]
    return q[max(ks)] if ks else None


_placeholder = MarketState.unpriced          # pass-1 market; see MarketState.unpriced


def replay_market(cfg: Config, window: ObsWindow, market: dict, series: str, station: str,
                  kalshi: ArchiveKalshi, volume_at_fire: bool = True) -> Signal | None:
    """One market, one city-day. Two calls to the same evaluate(): find the fire, then
    price it at that minute."""
    strike = parse_strike(market.get("title", ""))
    if strike is None:
        return None
    volume = float(market.get("volume_fp") or market.get("volume") or 0)

    probe = evaluate(window, _placeholder(market["ticker"], series, station, strike,
                                          window.as_of, volume), cfg)
    if probe is None:
        return None

    ts = int(probe.fire_valid_time.timestamp())
    q = kalshi.quotes(series, market["ticker"], ts - 3 * 3600, ts + 9 * 3600)
    px = quote_at(q, ts)
    if px is None:
        return None

    as_of = probe.fire_fetch_time
    truncated = ObsWindow(
        station=window.station, as_of=as_of,
        high_rate=tuple(o for o in window.high_rate if o.fetch_time <= as_of),
        metar=tuple(o for o in window.metar if o.fetch_time <= as_of))
    priced = MarketState(ticker=market["ticker"], series=series, station=station, strike=strike,
                         yes_bid=px[0], yes_ask=px[1], quote_time=as_of, volume=volume,
                         book=None)
    sig = evaluate(truncated, priced, cfg)
    if sig is None or not volume_at_fire:
        return sig

    # Everything above priced the market on FINAL volume, which is lookahead. Only a fire
    # that survives the other gates is worth an extra request, so the fire-time volume is
    # resolved here and the market re-evaluated with it.
    if sig.tradeable or all(b.startswith("volume_") for b in sig.blocked_by):
        day = dt.datetime.strptime(market["ticker"].split("-")[1], "%y%b%d").date()
        try:
            at_fire = kalshi.volume_at(series, market["ticker"], ts, day)
        except Exception:                                  # noqa: BLE001 - keep the fire
            return sig
        return evaluate(truncated, dataclasses.replace(priced, volume=at_fire), cfg)
    return sig


def city_day_windows(feed: IEMArchiveFeed, station: str, tz: str, start: dt.date,
                     end: dt.date) -> dict[dt.date, ObsWindow]:
    """Archive observations grouped by *local* date, as every research script did."""
    zone = zoneinfo.ZoneInfo(tz)
    # The trading day is the city's *local* day, so the replay clock must run to local
    # midnight after `end` (plus the METAR dissemination margin), not UTC midnight --
    # stopping at 00:00Z would silently cut the afternoon off every western city.
    horizon = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tzinfo=zone)
    feed.set_clock(utc(horizon) + dt.timedelta(seconds=feed.metar_lag_s))
    obs = feed.get_obs(station, utc(dt.datetime.combine(start - dt.timedelta(days=1),
                                                        dt.time(), tzinfo=dt.UTC)))
    by_day: dict[dt.date, list[Obs]] = {}
    for o in obs:
        by_day.setdefault(o.valid_time.astimezone(zone).date(), []).append(o)

    out: dict[dt.date, ObsWindow] = {}
    for day, rows in by_day.items():
        if not (start <= day <= end):
            continue
        high = tuple(o for o in rows if o.source == "iem_1min")
        met = tuple(o for o in rows if o.source == "iem_metar")
        if len(high) < MIN_ONEMIN_SAMPLES or not met:
            continue
        as_of = max(o.fetch_time for o in rows)
        out[day] = ObsWindow(station=station, as_of=as_of, high_rate=high, metar=met)
    return out


def replay_range(cfg: Config, start: dt.date, end: dt.date,
                 series_filter: tuple[str, ...] | None = None,
                 volume_at_fire: bool | None = None,
                 require_settled: bool = True) -> list[tuple[Signal, dict]]:
    """Every fire the frozen rule produces over [start, end], with its market json.

    `require_settled` keeps only markets that settled yes/no, because scoring a fire needs
    an outcome. It is still a selection on information from after the decision (the same
    shape as bug #7, milder), so anything counting *fires* rather than scoring them --
    the kill switch's denominator, for instance -- should pass False.
    """
    if volume_at_fire is None:
        volume_at_fire = bool(cfg.get("feeds", "replay", "volume_at_fire", default=True))
    cache = cfg.get("feeds", "cache_dir", default=None)
    feed = IEMArchiveFeed(cache_dir=cache,
                          timeout=int(cfg.get("feeds", "http_timeout_s", default=25)),
                          high_rate_lag_s=int(cfg.get("feeds", "replay", "high_rate_lag_s",
                                                      default=0)),
                          metar_lag_s=cfg.signal.metar_dissemination_lag_s)
    kalshi = ArchiveKalshi(cache_dir=cache or "data")
    out: list[tuple[Signal, dict]] = []
    for series, (station, tz) in cfg.cities.items():
        if series_filter and series not in series_filter:
            continue
        windows = city_day_windows(feed, station, tz, start, end)
        if not windows:
            continue
        by_day: dict[dt.date, list[dict]] = {}
        for m in kalshi.markets(series):
            try:
                d = dt.datetime.strptime(m["ticker"].split("-")[1], "%y%b%d").date()
            except (IndexError, ValueError):
                continue
            by_day.setdefault(d, []).append(m)
        for day, window in sorted(windows.items()):
            for m in by_day.get(day, []):
                if require_settled and m.get("result") not in ("yes", "no"):
                    continue
                sig = replay_market(cfg, window, m, series, station, kalshi,
                                    volume_at_fire=volume_at_fire)
                if sig is not None:
                    out.append((sig, m))
    out.sort(key=lambda x: x[0].fire_valid_time)
    return out
