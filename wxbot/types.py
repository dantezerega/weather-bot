"""Data the signal function is allowed to see. No I/O types live here."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace
from typing import Literal

from .util import utc

Kind = Literal["gt", "lt", "range"]
Source = Literal["iem_1min", "iem_metar", "synoptic"]


@dataclass(frozen=True, slots=True)
class Obs:
    """One temperature observation.

    valid_time: when the air was that temperature.
    fetch_time: when this process could first have known it. The entire strategy is a
    bet on the gap between the two, so both are mandatory and neither may be dropped.
    """
    station: str
    valid_time: dt.datetime
    fetch_time: dt.datetime
    tmpf: float
    source: Source
    modelled_fetch_time: bool = False
    """True when fetch_time is a model, not a measurement -- archive rows and start-up
    backfill, where nothing recorded when the observation actually became readable. The
    latency histogram that decides whether to buy a faster feed must exclude these."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "valid_time", utc(self.valid_time))
        object.__setattr__(self, "fetch_time", utc(self.fetch_time))
        if self.fetch_time < self.valid_time:
            raise ValueError(f"{self.station}: fetch_time precedes valid_time ({self})")


@dataclass(frozen=True, slots=True)
class ObsWindow:
    """Everything known about one station at decision time `as_of`.

    high_rate: the 1-minute feed (archive in replay, Synoptic when it exists).
    metar:     hourly/special METARs, used only for the gap filter.
    Both ascending by valid_time. Nothing with fetch_time > as_of may be in here --
    that is the lookahead check, asserted in __post_init__.
    """
    station: str
    as_of: dt.datetime
    high_rate: tuple[Obs, ...] = ()
    metar: tuple[Obs, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", utc(self.as_of))
        for name in ("high_rate", "metar"):
            seq = tuple(getattr(self, name))
            object.__setattr__(self, name, seq)
            prev = None
            for o in seq:
                if o.station != self.station:
                    raise ValueError(f"{name} carries station {o.station} in window for {self.station}")
                if prev is not None and o.valid_time < prev:
                    raise ValueError(f"{name} not sorted by valid_time at {o.valid_time}")
                prev = o.valid_time
                if o.fetch_time > self.as_of:
                    raise ValueError(f"lookahead: {name} obs fetched {o.fetch_time} > as_of {self.as_of}")


@dataclass(frozen=True, slots=True)
class Strike:
    """Parsed market strike. `range` uses lo..hi inclusive; gt/lt use lo only."""
    kind: Kind
    lo: int
    hi: int | None = None

    @property
    def threshold(self) -> int:
        """Whole-degree running max at which this market's outcome is locked.
        Ported from verify.py:threshold()."""
        if self.kind == "gt":
            return self.lo + 1
        if self.kind == "lt":
            return self.lo
        assert self.hi is not None
        return self.hi + 1


@dataclass(frozen=True, slots=True)
class MarketState:
    """Kalshi's side of the decision, snapshotted at one instant."""
    ticker: str
    series: str
    station: str
    strike: Strike
    yes_bid: float          # dollars, 0..1
    yes_ask: float          # dollars, 0..1
    quote_time: dt.datetime  # when the book snapshot was taken (fetch time)
    volume: float = 0.0
    book: dict | None = None    # raw orderbook snapshot, logged verbatim, never traded off
    close_time: dt.datetime | None = None

    @classmethod
    def unpriced(cls, ticker: str, series: str, station: str, strike: "Strike",
                 as_of: dt.datetime, volume: float = 0.0) -> "MarketState":
        """A market with an empty book, for asking evaluate() *whether* the rule fires
        before spending a request on the price.

        An empty book prices at 100c, which the frozen cost ceiling blocks, so a signal
        built on this can never be tradeable -- it is only ever used to learn the fire
        time, which is a property of the observations and the strike, not of the price.
        """
        return cls(ticker=ticker, series=series, station=station, strike=strike,
                   yes_bid=0.0, yes_ask=1.0, quote_time=as_of, volume=volume, book=None)

    def __post_init__(self) -> None:
        object.__setattr__(self, "quote_time", utc(self.quote_time))
        if self.close_time is not None:
            object.__setattr__(self, "close_time", utc(self.close_time))
        for f in ("yes_bid", "yes_ask"):
            v = getattr(self, f)
            if not (0.0 <= v <= 1.0):
                raise ValueError(f"{self.ticker}: {f}={v} outside [0,1]")


@dataclass(frozen=True, slots=True)
class Signal:
    """A fire of the frozen rule.

    `tradeable` is False when the rule fired but a frozen gate (cost ceiling, gap filter,
    volume floor) blocks the trade. Those fires are still returned because the kill-switch
    denominator is *all* rule fires, not just the tradeable ones (PRECOMMIT: sleeping-mode
    fraction = share of rule fires where entry cost < 85c).
    """
    ticker: str
    series: str
    station: str
    side: Literal["yes", "no"]
    target: float                  # 1.0 if the market must resolve YES, else 0.0
    entry_cost_cents: float
    threshold: int
    confirmed_floor: float         # despiked running max minus haircut at fire time
    fire_valid_time: dt.datetime   # valid_time of the observation that fired the rule
    fire_fetch_time: dt.datetime   # when that observation became knowable
    signal_time: dt.datetime       # when evaluate() decided (== window.as_of)
    market_quote_time: dt.datetime
    metar_gap: float | None        # published METAR max - threshold, at fire time
    tradeable: bool
    blocked_by: tuple[str, ...] = ()
    sleeping: bool = False         # entry cost < ceiling at fire time (kill-switch numerator)
    fire_fetch_modelled: bool = False   # firing obs carried a modelled, not measured, fetch_time
    despike_window_s: float | None = None
    """Wall-clock span of the despike window that fired, in seconds.

    PRECOMMIT says "3-of-10min"; the frozen code (despike.py:confirmed_run) counts ten
    *samples*. On a gapless 1-minute feed those agree. On a feed with holes, or on hourly
    METARs, ten samples can span hours -- the document and the code then mean different
    things, and only this field makes that visible in the log."""

    def __post_init__(self) -> None:
        for f in ("fire_valid_time", "fire_fetch_time", "signal_time", "market_quote_time"):
            object.__setattr__(self, f, utc(getattr(self, f)))
        # cheap invariant, asserted not conventioned: the signal cannot postdate the quote
        # it was priced against, and the observation cannot postdate the signal.
        if self.fire_valid_time > self.signal_time:
            raise ValueError(f"{self.ticker}: fire {self.fire_valid_time} after signal {self.signal_time}")
        if self.fire_fetch_time > self.signal_time:
            raise ValueError(f"{self.ticker}: obs fetched after the signal fired")

    @property
    def signal_minute(self) -> str:
        """Idempotency component: the fire minute, not the poll minute."""
        return self.fire_valid_time.strftime("%Y%m%dT%H%M")


@dataclass(frozen=True, slots=True)
class LatencyStamps:
    """Per-fire latency budget. Structured fields, never a log string."""
    obs_valid_time: dt.datetime
    obs_fetch_time: dt.datetime
    signal_time: dt.datetime
    order_sent_time: dt.datetime | None = None
    ack_time: dt.datetime | None = None
    fill_time: dt.datetime | None = None

    def as_dict(self) -> dict:
        d = {}
        for f in ("obs_valid_time", "obs_fetch_time", "signal_time",
                  "order_sent_time", "ack_time", "fill_time"):
            v = getattr(self, f)
            d[f] = v.isoformat() if v else None
        base = self.obs_valid_time
        for f in ("obs_fetch_time", "signal_time", "order_sent_time", "ack_time", "fill_time"):
            v = getattr(self, f)
            d[f"ms_from_valid_{f[:-5]}" if f.endswith("_time") else f] = (
                round((v - base).total_seconds() * 1000) if v else None)
        return d
