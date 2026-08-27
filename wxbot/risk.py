"""Risk layer. Strategy proposes, this disposes.

Nothing in signal.py may size an order or decide whether one is sent. Every limit in
PRECOMMIT.md is enforced here, so a strategy bug cannot breach one: the worst a broken
signal can do is propose a trade this layer then caps or refuses.

Enforced:
  per-fire contract cap                 PRECOMMIT: 500 (PROVISIONAL)
  per-city-per-day contract cap         PRECOMMIT: 500
  per-day total notional                NOT in PRECOMMIT -- unset means refuse
  daily loss circuit breaker            NOT in PRECOMMIT -- conservative default, flagged
  micro-pilot caps                      spec Phase 0.4: 5 contracts/fire, $250 total
  kill switch                           PRECOMMIT: halve <24%, stop <20%, 2 weeks running
  signal staleness                      no chasing: an old fire is not a trade
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .config import Config
from .store import Store, client_order_id
from .types import Signal
from .util import now_utc, utc


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    contracts: int
    limit_cents: int
    reasons: tuple[str, ...]
    size_multiplier: float = 1.0

    @property
    def rationale(self) -> str:
        return "; ".join(self.reasons)


TRADING_MODES = ("micro_pilot", "live")
"""Paper fires are excluded from the kill-switch metric on purpose. Paper mode runs the
despike over hourly METARs -- ten samples is ten hours, not ten minutes -- so it is a
different rule watching a feed Kalshi already prices. Its fire log tests plumbing and
carries no information about whether the edge is being competed away."""


def weekly_sleeping_fractions(store: Store, as_of: dt.datetime, weeks: int,
                              modes: tuple[str, ...] = TRADING_MODES) -> list[float | None]:
    """Sleeping-mode fraction per trailing week, newest first.

    PRECOMMIT: share of rule fires where the market has not yet repriced (entry cost < 85c)
    at fire time. Computed from the bot's own fire log -- every fire is journalled,
    including blocked ones, so the denominator exists.

    **The denominator is every fire that cleared the volume floor, whether or not the gap
    filter would have traded it.** That is the population PRECOMMIT's baseline series was
    computed over: `tools/sleeping_baseline.py` reproduces 7 of its 9 weekly figures
    exactly (total error 3 points) under "volume>2000, no gap filter, 7-day blocks from
    2026-06-27", and reproduces nothing close under any gap-filtered definition.

    This matters more than it sounds. Over the same sample the gap-filtered config's own
    fires run at 22% sleeping, not 29% -- below the 24% halve threshold and repeatedly
    below the 20% stop threshold. A bot that measured the tripwire over the fires it
    actually trades would halve its size and then stop within weeks of starting, on the
    definition mismatch alone, with the edge completely intact.

    Paper fires are excluded regardless: hourly METARs through a ten-sample despike is a
    different rule on a feed Kalshi already prices.
    """
    out: list[float | None] = []
    for w in range(weeks):
        end = as_of - dt.timedelta(days=7 * w)
        start = end - dt.timedelta(days=7)
        rows = store.fires_between(start, end, volume_ok_only=True, modes=modes)
        out.append(None if not rows else sum(int(r["sleeping"]) for r in rows) / len(rows))
    return out


class RiskLayer:
    def __init__(self, cfg: Config, store: Store, mode: str | None = None) -> None:
        self.cfg = cfg
        self.store = store
        self.mode = mode or cfg.mode
        self.micro = self.mode == "micro_pilot"

    # ------------------------------------------------------------------ caps
    def _per_fire_cap(self) -> int:
        r = self.cfg.risk
        return r.micro_pilot_per_fire_contracts if self.micro else r.per_fire_contracts

    def _day_notional_cap(self) -> float | None:
        r = self.cfg.risk
        return r.micro_pilot_total_notional_usd if self.micro else r.per_day_notional_usd

    def kill_switch_multiplier(self, as_of: dt.datetime) -> tuple[float, tuple[str, ...]]:
        k = self.cfg.kill_switch
        fr = weekly_sleeping_fractions(self.store, as_of, k.consecutive_weeks)
        known = [f for f in fr if f is not None]
        if len(known) < k.consecutive_weeks:
            return 1.0, (f"kill_switch_insufficient_history({len(known)}w)",)
        if all(f < k.stop_trading_below for f in known):
            return 0.0, (f"KILL_SWITCH_STOP sleeping={[round(f,3) for f in known]} "
                         f"< {k.stop_trading_below} for {k.consecutive_weeks}w",)
        if all(f < k.halve_size_below for f in known):
            return 0.5, (f"KILL_SWITCH_HALVE sleeping={[round(f,3) for f in known]} "
                         f"< {k.halve_size_below} for {k.consecutive_weeks}w",)
        return 1.0, ()

    def worst_case_day_loss(self, day: str) -> float:
        """Phase 0 breaker input: capital committed today, which is the most that day can
        lose (binary contracts are worth 0 or 1). Replace with realised P&L once
        settlement ingestion lands in Phase 2 -- until then this is the conservative side."""
        modes = ("micro_pilot",) if self.micro else ("micro_pilot", "live")
        return self.store.day_notional(day, modes)

    # ------------------------------------------------------------------ gate
    def approve(self, sig: Signal, as_of: dt.datetime | None = None) -> RiskDecision:
        as_of = utc(as_of or now_utc())
        r = self.cfg.risk
        reasons: list[str] = []
        refuse: list[str] = []

        if not sig.tradeable:
            return RiskDecision(False, 0, 0, ("strategy_blocked:" + ",".join(sig.blocked_by),))

        age = (as_of - sig.fire_valid_time).total_seconds()
        if age > r.max_signal_age_s:
            refuse.append(f"stale_signal_{age:.0f}s>{r.max_signal_age_s}s")

        coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
        if self.store.already_fired(coid):
            refuse.append(f"duplicate_{coid}")

        mult, ks = self.kill_switch_multiplier(as_of)
        reasons += list(ks)
        if mult == 0.0:
            refuse.append("kill_switch_stop")

        day = sig.signal_time.date().isoformat()
        modes = ("micro_pilot",) if self.micro else ("micro_pilot", "live")

        contracts = int(self._per_fire_cap() * mult)
        reasons.append(f"per_fire_cap={self._per_fire_cap()}")

        used_city = self.store.city_day_contracts(sig.station, day, modes)
        room_city = r.per_city_day_contracts - used_city
        if room_city <= 0:
            refuse.append(f"city_day_cap {used_city}/{r.per_city_day_contracts}")
        contracts = min(contracts, max(room_city, 0))

        cap = self._day_notional_cap()
        if cap is None:
            refuse.append("per_day_notional_usd_unset")
        else:
            spent = (self.store.lifetime_notional(modes) if self.micro
                     else self.store.day_notional(day, modes))
            room_usd = cap - spent
            if room_usd <= 0:
                refuse.append(f"notional_cap ${spent:,.2f}/${cap:,.2f}")
            else:
                by_usd = int(room_usd / (sig.entry_cost_cents / 100.0))
                if by_usd < contracts:
                    reasons.append(f"notional_room ${room_usd:,.2f} -> {by_usd} contracts")
                contracts = min(contracts, by_usd)

        loss = self.worst_case_day_loss(day)
        if loss >= r.daily_loss_breaker_usd:
            refuse.append(f"daily_loss_breaker ${loss:,.2f} >= ${r.daily_loss_breaker_usd:,.2f}")

        if contracts <= 0 and not refuse:
            refuse.append("size_capped_to_zero")

        # Kalshi prices in whole cents; round to the touch rather than truncating
        # below it, which would post a limit that cannot fill.
        limit = int(round(sig.entry_cost_cents))   # take the touch, never through it
        if limit <= 0 or limit >= self.cfg.signal.entry_cost_max_cents:
            refuse.append(f"limit_price_{limit}c_outside_(0,{self.cfg.signal.entry_cost_max_cents:.0f})")

        if refuse:
            return RiskDecision(False, 0, 0, tuple(refuse + reasons), mult)
        return RiskDecision(True, contracts, limit, tuple(reasons), mult)
