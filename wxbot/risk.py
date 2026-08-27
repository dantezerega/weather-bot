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
  halt file                             the emergency stop; refuses everything, all modes
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

from . import arming
from .config import Config
from .execution import journal_modes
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


def binomial_upper_k(n: int, p: float, alpha: float) -> int:
    """Smallest k with P(X >= k) < alpha under Binomial(n, p).

    Exact, not normal-approximated: at n=100 and p=0.098 the counts are small enough that
    the approximation moves the threshold, and this number decides whether the bot stops.
    """
    cum = 0.0
    for k in range(n, -1, -1):
        cum += math.comb(n, k) * p ** k * (1 - p) ** (n - k)
        if cum >= alpha:
            return k + 1
    return 0


def day_of_ticker(ticker: str) -> str | None:
    """`KXHIGHNY-26AUG27-B80.5` -> '2026-08-27'. Every market belongs to one calendar day."""
    parts = ticker.split("-")
    if len(parts) < 2:
        return None
    try:
        return dt.datetime.strptime(parts[1], "%y%b%d").date().isoformat()
    except ValueError:
        return None


def week_block(anchor: dt.date, day: dt.date) -> int:
    """Index of the 7-day block containing `day`, counting from `anchor`.

    The recovered baseline used fixed 7-day blocks from 2026-06-27, not trailing windows
    from whenever someone looked. Trailing windows drift against the published series by
    up to six days, which is most of a week's fires.
    """
    return (day - anchor).days // 7


def weekly_sleeping_fractions(store: Store, as_of: dt.datetime, weeks: int,
                              modes: tuple[str, ...] = TRADING_MODES,
                              anchor: dt.date | None = None) -> list[float | None]:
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
    if anchor is None:                       # trailing windows, only for ad-hoc queries
        for w in range(weeks):
            end = as_of - dt.timedelta(days=7 * w)
            start = end - dt.timedelta(days=7)
            rows = store.fires_between(start, end, volume_ok_only=True, modes=modes)
            out.append(None if not rows else sum(int(r["sleeping"]) for r in rows) / len(rows))
        return out

    current = week_block(anchor, as_of.date())
    for w in range(weeks):                   # last N COMPLETED blocks, newest first
        idx = current - 1 - w
        if idx < 0:
            out.append(None)
            continue
        start = dt.datetime.combine(anchor + dt.timedelta(days=7 * idx), dt.time(),
                                    tzinfo=dt.UTC)
        rows = store.fires_between(start, start + dt.timedelta(days=7),
                                   volume_ok_only=True, modes=modes)
        out.append(None if not rows else sum(int(r["sleeping"]) for r in rows) / len(rows))
    return out


class RiskLayer:
    def __init__(self, cfg: Config, store: Store, mode: str | None = None,
                 client=None) -> None:
        self.cfg = cfg
        self.store = store
        self.mode = mode or cfg.mode
        self.micro = self.mode == "micro_pilot"
        self.modes = journal_modes(self.mode)
        """Which journal rows this mode's daily counters read. Demo counts demo rows, so
        every limit below is exercised for real against simulated activity."""
        self.simulated = self.mode in ("demo", "paper", "replay")
        self.client = client            # optional: lets the breaker read realised P&L
        self._pnl_cache: tuple[float, str, float] | None = None   # (fetched_at, day, loss)

    # ------------------------------------------------------------------ caps
    def _per_fire_cap(self) -> int:
        r = self.cfg.risk
        return r.micro_pilot_per_fire_contracts if self.micro else r.per_fire_contracts

    def _day_notional_cap(self) -> float | None:
        r = self.cfg.risk
        return r.micro_pilot_total_notional_usd if self.micro else r.per_day_notional_usd

    LEVEL_MULTIPLIER = {"full": 1.0, "halved": 0.5, "stopped": 0.0}

    def error_tripwire(self) -> tuple[float, tuple[str, ...]]:
        """Is the live error rate consistent with the backtest's?

        The loss breaker is daily and the kill switch watches competition; neither notices
        a model that is simply wrong more often than it was. At cap 50 a 25% error rate
        bleeds about $8 a fire and would trip nothing for months.

        Thresholds are exact one-sided binomial bounds against the assumed rate, so a stop
        means "this many errors would happen less than `stop_alpha` of the time if the
        backtest rate were true", not "this feels like a lot".
        """
        e = self.cfg.error_tripwire
        settled, lost = self.store.error_counts(self.modes)
        if settled < e.min_settled_fires:
            return 1.0, (f"error_tripwire_warming_up({lost}/{settled} of "
                         f"{e.min_settled_fires})",)
        k_stop = binomial_upper_k(settled, e.assumed_error_rate, e.stop_alpha)
        k_halve = binomial_upper_k(settled, e.assumed_error_rate, e.halve_alpha)
        if lost >= k_stop:
            return 0.0, (f"ERROR_TRIPWIRE_STOP {lost}/{settled} errors "
                         f"({100 * lost / settled:.1f}%) >= {k_stop}, the {1 - e.stop_alpha:.0%} "
                         f"bound for a {e.assumed_error_rate:.1%} rate",)
        if lost >= k_halve:
            return 0.5, (f"ERROR_TRIPWIRE_HALVE {lost}/{settled} errors "
                         f"({100 * lost / settled:.1f}%) >= {k_halve}, the "
                         f"{1 - e.halve_alpha:.0%} bound",)
        return 1.0, (f"error_rate {lost}/{settled} ({100 * lost / settled:.1f}%) "
                     f"under the {k_halve}-error halve mark",)

    def kill_switch_multiplier(self, as_of: dt.datetime) -> tuple[float, tuple[str, ...]]:
        """Cut fast, restore slow, and hold otherwise.

        Two consecutive completed weeks below a threshold cut size; restoring takes
        `restore_consecutive_weeks` weeks back above it, and only one step at a time
        (stopped -> halved -> full). Anything in between holds the current level, which is
        persisted: a dip of unknown cause should cost size immediately and give it back
        only on evidence, and recomputing from scratch each call would silently restore
        size the moment one good week landed.
        """
        k = self.cfg.kill_switch
        level = self.store.kill_switch_level()
        n = max(k.consecutive_weeks, k.restore_consecutive_weeks)
        fr = weekly_sleeping_fractions(self.store, as_of, n, anchor=k.week_anchor)
        cut = [f for f in fr[:k.consecutive_weeks] if f is not None]
        restore = [f for f in fr[:k.restore_consecutive_weeks] if f is not None]

        new, why = level, ""
        if len(cut) == k.consecutive_weeks and all(f < k.stop_trading_below for f in cut):
            new, why = "stopped", (f"KILL_SWITCH_STOP sleeping={[round(f, 3) for f in cut]} "
                                   f"< {k.stop_trading_below} for {k.consecutive_weeks}w")
        elif len(cut) == k.consecutive_weeks and all(f < k.halve_size_below for f in cut):
            if level != "stopped":
                new, why = "halved", (f"KILL_SWITCH_HALVE sleeping={[round(f, 3) for f in cut]} "
                                      f"< {k.halve_size_below} for {k.consecutive_weeks}w")
        elif len(restore) == k.restore_consecutive_weeks:
            if level == "stopped" and all(f >= k.stop_trading_below for f in restore):
                new, why = "halved", (f"KILL_SWITCH_RESTORE stopped->halved "
                                      f"sleeping={[round(f, 3) for f in restore]}")
            elif level == "halved" and all(f >= k.halve_size_below for f in restore):
                new, why = "full", (f"KILL_SWITCH_RESTORE halved->full "
                                    f"sleeping={[round(f, 3) for f in restore]}")

        if new != level:
            self.store.set_kill_switch_level(new, why)
            level = new
        reasons: list[str] = []
        if why:
            reasons.append(why)
        elif level != "full":
            reasons.append(f"kill_switch_held_at_{level} sleeping="
                           f"{[None if f is None else round(f, 3) for f in fr]}")
        if not cut and level == "full":
            reasons.append("kill_switch_insufficient_history(0w)")
        return self.LEVEL_MULTIPLIER[level], tuple(reasons)

    def realised_day_loss(self, portfolio_day: str, ttl_s: float = 60.0) -> tuple[float, str]:
        """Realised loss today, read from the exchange. Returns (loss_usd, source).

        Kalshi reports realised P&L per market, and every market belongs to exactly one
        calendar day (`KXHIGHNY-26AUG27-B80.5`), so today's markets are today's realised
        P&L -- no settlement ingestion pipeline required. Losses are returned positive.

        When the exchange cannot be reached the breaker degrades to committed capital and
        says so, because a breaker that silently reads a different statistic than it was
        calibrated on is worse than no breaker: at the cap-50 pilot, committed capital
        reaches $369 on a day whose worst realised loss is $41, so a $200 threshold on the
        proxy would have halted trading on 18 of 59 days with the strategy working.
        """
        import time as _time
        if self._pnl_cache and self._pnl_cache[1] == portfolio_day \
                and _time.time() - self._pnl_cache[0] < ttl_s:
            return self._pnl_cache[2], "exchange(cached)"
        if self.simulated:
            # There is no account to ask. The simulated journal is the book of record, and
            # it is read through the same day attribution as the exchange path so the
            # breaker being exercised in demo is the breaker that runs live.
            total = sum(pnl for ticker, pnl in
                        self.store.realized_pnl_by_ticker(self.modes).items()
                        if day_of_ticker(ticker) == portfolio_day)
            return max(0.0, -total), "simulated_journal"
        if self.client is None:
            return self.store.day_notional(portfolio_day, self.modes), "committed_capital(no client)"
        try:
            positions = self.client.positions()
        except Exception as e:                                   # noqa: BLE001
            return (self.store.day_notional(portfolio_day, self.modes),
                    f"committed_capital(exchange unreachable: {type(e).__name__})")
        total = 0.0
        for p in positions:
            ticker = p.get("ticker", "")
            if day_of_ticker(ticker) != portfolio_day:
                continue
            raw = p.get("realized_pnl_dollars")
            pnl = float(raw) if raw is not None else float(p.get("realized_pnl") or 0) / 100.0
            total += pnl
        loss = max(0.0, -total)
        self._pnl_cache = (_time.time(), portfolio_day, loss)
        return loss, "exchange"

    # ------------------------------------------------------------------ gate
    def approve(self, sig: Signal, as_of: dt.datetime | None = None) -> RiskDecision:
        as_of = utc(as_of or now_utc())
        r = self.cfg.risk
        reasons: list[str] = []
        refuse: list[str] = []

        is_halted, halt_reason = arming.halted(self.cfg)
        if is_halted:
            # The emergency stop, checked before anything else and in every mode: an
            # operator who reached for it does not want to hear about the kill switch.
            return RiskDecision(False, 0, 0, (f"HALTED: {halt_reason}",))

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

        err_mult, err_why = self.error_tripwire()
        reasons += list(err_why)
        if err_mult == 0.0:
            refuse.append("error_tripwire_stop")
        mult = min(mult, err_mult)      # the more cautious of the two always wins

        # Each daily limit names its own clock. The per-city cap counts in the city's
        # local day (what Kalshi settles on); portfolio limits count in one exchange day.
        city_day = self.cfg.city_day(sig.station, sig.fire_valid_time)
        portfolio_day = self.cfg.portfolio_day(sig.signal_time)
        modes = self.modes

        contracts = int(self._per_fire_cap() * mult)
        reasons.append(f"per_fire_cap={self._per_fire_cap()}")

        used_city = self.store.city_day_contracts(sig.station, city_day, modes)
        room_city = r.per_city_day_contracts - used_city
        if room_city <= 0:
            refuse.append(f"city_day_cap {used_city}/{r.per_city_day_contracts}")
        contracts = min(contracts, max(room_city, 0))

        cap = self._day_notional_cap()
        if cap is None:
            refuse.append("per_day_notional_usd_unset")
        else:
            spent = (self.store.lifetime_notional(modes) if self.micro
                     else self.store.day_notional(portfolio_day, modes))
            room_usd = cap - spent
            if room_usd <= 0:
                refuse.append(f"notional_cap ${spent:,.2f}/${cap:,.2f}")
            else:
                by_usd = int(room_usd / (sig.entry_cost_cents / 100.0))
                if by_usd < contracts:
                    reasons.append(f"notional_room ${room_usd:,.2f} -> {by_usd} contracts")
                contracts = min(contracts, by_usd)

        loss, source = self.realised_day_loss(portfolio_day)
        # "Degraded" means the breaker is reading committed capital instead of realised
        # P&L, which is a different and much larger statistic. A simulated mode reading
        # its own settled journal is reading realised P&L -- the right number, from the
        # only book of record it has -- so it is not degraded and must not alert.
        degraded = source.startswith("committed_capital")
        # The fallback reads committed capital, which is a different and much larger
        # statistic: at cap 50 it reaches $369 on a winning day. Threshold it separately,
        # or the safe direction becomes a silent size cut that looks like a quiet market.
        threshold = (r.daily_loss_breaker_degraded_usd if degraded
                     else r.daily_loss_breaker_usd)
        reasons.append(f"day_loss=${loss:,.2f} via {source} (threshold ${threshold:,.0f})")
        if degraded:
            reasons.append("ALERT: loss breaker degraded to committed capital")
        if loss >= threshold:
            refuse.append(f"daily_loss_breaker ${loss:,.2f} >= ${threshold:,.2f} ({source})")

        if contracts <= 0 and not refuse:
            refuse.append("size_capped_to_zero")

        # Kalshi prices in whole cents; round to the touch rather than truncating
        # below it, which would post a limit that cannot fill.
        limit = int(round(sig.entry_cost_cents))   # take the touch, never through it
        if limit <= 0 or limit >= self.cfg.signal.entry_cost_max_cents:
            refuse.append(f"limit_price_{limit}c_outside_(0,{self.cfg.signal.entry_cost_max_cents:.0f})")

        reasons.append(f"city_day={city_day} portfolio_day={portfolio_day}")
        if refuse:
            return RiskDecision(False, 0, 0, tuple(refuse + reasons), mult)
        return RiskDecision(True, contracts, limit, tuple(reasons), mult)
