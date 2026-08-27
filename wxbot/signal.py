"""The signal. One implementation, shared by replay and live.

Frozen rule (PRECOMMIT.md "Starting configuration"):
    3-of-10min despike, haircut 0, entry cost < 85c, + metar_gap <= -4 filter.

`evaluate` is pure: no clock, no network, no globals, no file access. Everything it can
see arrives in its arguments. If the rule is ever written a second time anywhere in this
repo, that is the bug -- replay and live both call this function.

Ported from:
    despike.py:confirmed_run   -> confirmed_run
    despike.py:dead_by         -> dead_by
    hcdecide.py:build          -> the gap filter, cost ceiling and volume floor
"""
from __future__ import annotations

import datetime as dt
from typing import Iterable, Sequence

from .config import Config
from .types import MarketState, Obs, ObsWindow, Signal, Strike


def confirmed_run(values: Sequence[float], n: int, m: int) -> list[float]:
    """Running max of the n-th highest reading in each trailing m-sample window.

    Verbatim from despike.py. The window is over *samples*, not wall-clock minutes:
    with a 1-minute feed they coincide, and gaps behave the same way in replay and live
    only because both consume the same sample sequence.
    """
    out: list[float] = []
    buf: list[float] = []
    run = -999.0
    for v in values:
        buf.append(v)
        if len(buf) > m:
            buf.pop(0)
        if len(buf) >= n:
            run = max(run, sorted(buf, reverse=True)[n - 1])
        out.append(run)
    return out


def dead_by(strike: Strike, floor: float) -> bool:
    """Does this floor on the daily max already settle the market? (despike.py:dead_by)"""
    if strike.kind == "gt":
        return floor > strike.lo          # resolves YES
    if strike.kind == "lt":
        return floor >= strike.lo         # resolves NO
    assert strike.hi is not None
    return floor > strike.hi              # blown past the bucket, NO


def entry_cost_cents(market: MarketState, target: float) -> float:
    """What it costs to take the already-settled side, in cents.

    target==1 -> lift the yes ask; target==0 -> hit the yes bid (i.e. buy NO).
    Matches hcdecide.py/depth.py: cost = (ask if target==1 else 1-bid) * 100.
    An absent offer is priced at 100c by the feed layer, so it fails the ceiling.
    """
    return (market.yes_ask if target == 1.0 else 1.0 - market.yes_bid) * 100.0


def metar_gap(window: ObsWindow, threshold: int, fire_time: dt.datetime,
              dissemination_lag_s: int) -> float | None:
    """Published-METAR max minus threshold, using only METARs readable at fire time.

    Frozen definition (hcdecide.py/sep.py): a METAR counts once
    valid_time + DISS <= fire_time, where DISS = 300s and fire_time is the *valid_time*
    of the observation that fired the rule. Live and replay both use this model rather
    than the live feed's own fetch_time, so the two paths cannot diverge here; the real
    fetch_time is still carried on every Obs and logged for the latency histogram.
    Returns None when no METAR is readable yet.
    """
    lag = dt.timedelta(seconds=dissemination_lag_s)
    published = [round(o.tmpf) for o in window.metar if o.valid_time + lag <= fire_time]
    if not published:
        return None
    return max(published) - threshold


def evaluate(obs: ObsWindow, market: MarketState, cfg: Config) -> Signal | None:
    """Return a Signal if the frozen rule has fired for this market, else None.

    A Signal is returned even when a frozen gate blocks the trade (`tradeable=False`,
    `blocked_by` populated): PRECOMMIT's kill-switch metric is the share of *all* rule
    fires that are still cheap, so the blocked fires are the denominator and must be
    logged, not discarded.
    """
    if obs.station != market.station:
        raise ValueError(f"window for {obs.station} evaluated against {market.station} market")
    if not obs.high_rate:
        return None

    s = cfg.signal
    floors = confirmed_run([o.tmpf for o in obs.high_rate], s.despike_n, s.despike_m)

    fire: Obs | None = None
    fire_floor = 0.0
    window_s: float | None = None
    for i, (o, run) in enumerate(zip(obs.high_rate, floors)):
        if dead_by(market.strike, run - s.haircut_f):
            fire, fire_floor = o, run - s.haircut_f
            first = obs.high_rate[max(0, i - s.despike_m + 1)]
            window_s = (o.valid_time - first.valid_time).total_seconds()
            break
    if fire is None:
        return None

    target = 1.0 if market.strike.kind == "gt" else 0.0
    cost = entry_cost_cents(market, target)
    thr = market.strike.threshold
    gap = metar_gap(obs, thr, fire.valid_time, s.metar_dissemination_lag_s)

    blocked: list[str] = []
    if not (cost < s.entry_cost_max_cents):
        blocked.append(f"entry_cost_{cost:.0f}c_>=_{s.entry_cost_max_cents:.0f}c")
    if market.volume <= s.min_market_volume:
        blocked.append(f"volume_{market.volume:.0f}_<=_{s.min_market_volume:.0f}")
    if s.gap_filter_enabled:
        if gap is None:
            if s.gap_filter_requires_metar:
                blocked.append("no_metar_published_at_fire")
        elif gap > s.gap_filter_max_f:
            blocked.append(f"metar_gap_{gap:+.0f}_>_{s.gap_filter_max_f:+d}")

    sig = Signal(
        ticker=market.ticker,
        series=market.series,
        station=market.station,
        side="yes" if target == 1.0 else "no",
        target=target,
        entry_cost_cents=cost,
        threshold=thr,
        confirmed_floor=fire_floor,
        fire_valid_time=fire.valid_time,
        fire_fetch_time=fire.fetch_time,
        signal_time=obs.as_of,
        market_quote_time=market.quote_time,
        metar_gap=gap,
        fire_fetch_modelled=fire.modelled_fetch_time,
        despike_window_s=window_s,
        tradeable=not blocked,
        blocked_by=tuple(blocked),
        sleeping=cost < s.entry_cost_max_cents,
    )
    if sig.tradeable and not (0.0 < sig.entry_cost_cents < s.entry_cost_max_cents):
        raise AssertionError(f"tradeable signal with cost {sig.entry_cost_cents}c outside "
                             f"(0,{s.entry_cost_max_cents}) -- {sig.ticker}")
    return sig
