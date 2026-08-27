"""Drive the demo pipeline from the frozen backtest, so the operator view has something
real in it within a minute instead of within a day.

This is not a second strategy and not a fixture. It is `wxbot/replay.py` -- the same
`evaluate()` the live bot calls, on archived 1-minute ASOS and archived Kalshi bid/ask --
piped through the same `RiskLayer` and the same `DemoExecutor` into the same journal and
the same status snapshot. The only difference from live demo mode is where the
observations and quotes come from.

**What it assumes, loudly.** Kalshi publishes no historical order book (that is precisely
why `booklog` exists), so a replayed fill cannot be walked against resting depth. Every
order placed here is filled at its limit with `depth_assumed: true` recorded on the order
and shown on the dashboard. That is the backtest's own assumption -- HANDOFF.md §5 -- and
it is the single largest open question in the project. A P&L number produced here is a
demonstration that the pipeline works end to end, and nothing whatsoever about whether
the strategy makes money.
"""
from __future__ import annotations

import dataclasses
import datetime as dt

from .config import Config
from .execution import DemoExecutor, OrderRequest, journal_modes
from .oplog import OpLog
from .pnl import Trade
from .risk import RiskLayer
from .status import StatusBoard
from .store import Store, client_order_id
from .types import LatencyStamps
from .util import now_utc

MODE = "demo"


def run(cfg: Config, store: Store, log: OpLog, start: dt.date, end: dt.date,
        series: tuple[str, ...] | None = None, status_path: str | None = None,
        echo: bool = True) -> dict:
    from . import replay as rp

    rcfg = dataclasses.replace(cfg, mode="replay")
    fires = rp.replay_range(rcfg, start, end, series)

    # Depth is not observable in the archive, so this executor is explicitly the
    # assume-the-backtest one, and every order it produces carries that label.
    ex = DemoExecutor(dataclasses.replace(
        cfg, raw={**cfg.raw, "demo": {**cfg.get("demo", default={}), "assume_full_depth": True}}))
    risk = RiskLayer(cfg, store, MODE)
    board = StatusBoard(cfg, MODE, store=store, executor=ex)
    board.feed_name = "iem_archive (replay)"
    board.replay = True
    modes = journal_modes(MODE)

    stats = {"fires": 0, "tradeable": 0, "approved": 0, "refused": 0, "filled": 0,
             "wins": 0, "losses": 0, "net_usd": 0.0}

    for sig, market in fires:
        stats["fires"] += 1
        board.signals_total += 1
        board.last_obs_valid = sig.fire_valid_time
        board.last_obs_fetch = sig.fire_fetch_time
        board.stations_seen.add(sig.station)
        board.kalshi_ok()
        board.last_sweep = now_utc()
        board.sweeps += 1
        board.markets_tracked = len(fires)
        board.last_market_update = now_utc()

        signal_id = store.record_signal(sig, MODE, cfg.sha256, None)
        log.signal(sig, MODE, cfg.sha256, None)
        board.last_signal = {
            "t": sig.signal_time.isoformat(), "ticker": sig.ticker, "station": sig.station,
            "series": sig.series, "side": sig.side, "threshold": sig.threshold,
            "confirmed_floor": sig.confirmed_floor, "metar_gap": sig.metar_gap,
            "entry_cost_cents": round(sig.entry_cost_cents, 1),
            "fire_valid_time": sig.fire_valid_time.isoformat(),
            "tradeable": sig.tradeable, "blocked_by": list(sig.blocked_by),
            "sleeping": sig.sleeping,
            "reason": (f"confirmed daily max floor {sig.confirmed_floor:.0f}F is past the "
                       f"{sig.threshold}F lock for this bucket, so it settles "
                       f"{sig.side.upper()}"),
            "yes_bid": None, "yes_ask": None, "volume": None, "replayed": True,
        }
        if not sig.tradeable:
            board.note_event("signal_blocked",
                             f"{sig.ticker} blocked: {','.join(sig.blocked_by)}")
            if echo:
                print(f"  {sig.fire_valid_time:%m-%d %H:%M}Z {sig.ticker:28s} "
                      f"BLOCKED {','.join(sig.blocked_by)}")
            continue

        stats["tradeable"] += 1
        board.signals_tradeable += 1
        # `as_of` is the replayed moment, not wall clock: the staleness limit is being
        # exercised against the clock the fire actually happened on.
        decision = risk.approve(sig, as_of=sig.signal_time)
        board.last_signal["risk"] = {
            "approved": decision.approved, "contracts": decision.contracts,
            "limit_cents": decision.limit_cents,
            "size_multiplier": decision.size_multiplier,
            "reasons": list(decision.reasons)}
        coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
        lat = LatencyStamps(sig.fire_valid_time, sig.fire_fetch_time, sig.signal_time)
        if not decision.approved:
            stats["refused"] += 1
            board.risk_refusals += 1
            board.note_event("risk_refused", f"{coid}: {decision.rationale}")
            log.order("refused", coid, sig, 0, 0, MODE, cfg.sha256, decision.rationale,
                      lat, None)
            if echo:
                print(f"  {sig.fire_valid_time:%m-%d %H:%M}Z {sig.ticker:28s} "
                      f"RISK REFUSED {decision.rationale[:90]}")
            continue

        stats["approved"] += 1
        store.record_intent(coid, signal_id, sig, decision.contracts, decision.limit_cents,
                            MODE, cfg.sha256, decision.rationale,
                            city_day=cfg.city_day(sig.station, sig.fire_valid_time),
                            portfolio_day=cfg.portfolio_day(sig.signal_time))
        req = OrderRequest(coid, sig.ticker, sig.station, sig.side, decision.contracts,
                           decision.limit_cents, MODE, cfg.sha256)
        res = ex.execute(req, None)
        store.update_order(coid, status=res.status, filled_contracts=res.filled_contracts,
                           avg_fill_cents=res.avg_fill_cents,
                           exchange_order_id=res.exchange_order_id,
                           ack_time=sig.signal_time, fill_time=sig.signal_time)
        log.order(res.status, coid, sig, decision.contracts, decision.limit_cents, MODE,
                  cfg.sha256, decision.rationale, lat, None,
                  {"executor": ex.name, "simulated": True, **res.detail})
        board.orders_simulated += 1
        board.last_order = {
            "t": sig.signal_time.isoformat(), "client_order_id": coid, "ticker": sig.ticker,
            "side": sig.side, "contracts": decision.contracts,
            "limit_cents": decision.limit_cents,
            "notional_usd": round(req.notional_usd, 2), "status": res.status,
            "filled_contracts": res.filled_contracts, "avg_fill_cents": res.avg_fill_cents,
            "simulated": True, "executor": ex.name, "reject_code": None,
            "depth_assumed": True}

        if res.filled_contracts:
            stats["filled"] += 1
            won = (market.get("result") == sig.side)
            t = Trade(sig.ticker, res.filled_contracts, res.avg_fill_cents or
                      decision.limit_cents, won)
            store.update_order(coid, realized_pnl_usd=round(t.net, 4),
                               settled_at=now_utc().isoformat(),
                               status="settled_won" if won else "settled_lost")
            stats["wins" if won else "losses"] += 1
            stats["net_usd"] += t.net
            board.note_event("order", f"SIMULATED {'WIN' if won else 'LOSS'} {coid} "
                                      f"{decision.contracts}@{decision.limit_cents}c "
                                      f"net={t.net:+.2f}")
            if echo:
                print(f"  {sig.fire_valid_time:%m-%d %H:%M}Z {sig.ticker:28s} "
                      f"SIM BUY {sig.side.upper():3s} {decision.contracts:3d}@"
                      f"{decision.limit_cents:3d}c -> {'WIN ' if won else 'LOSS'} "
                      f"net {t.net:+7.2f}")

    stats["net_usd"] = round(stats["net_usd"], 2)
    if status_path:
        board.write(status_path)
    return stats
