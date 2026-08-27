"""The live loop. Every mode is the same code path; mode picks the *executor*.

    feed -> ObsWindow -> evaluate() -> RiskLayer -> Executor -> journal -> status

demo        -- evaluate, size, and fill against the real order book, in simulation. The
               executor holds no client, so no order can leave the process. No
               credentials are required: market data and settlement are public.
paper       -- evaluate and journal the intent. No fill is invented.
micro_pilot -- real orders, hard-capped at 5 contracts and $250 lifetime notional.
live        -- the pilot at the frozen cap, and only with wxbot/arming.py satisfied.

Replay is not a branch in here: it is the same evaluate() driven by wxbot/replay.py.
Nothing in this file knows the trading rule -- that is signal.py, once.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import time

from . import arming
from .config import Config
from .execution import ExecutionResult, OrderRequest, build_executor, journal_modes
from .feeds import build_feed
from .feeds.base import ObsStore
from .kalshi import KalshiClient, KalshiError, market_state
from .notify import (BLUE, GREEN, RED, YELLOW, DiscordPayload, HealthAlerter,
                     from_config as build_notifier)
from .oplog import OpLog
from .portfolio import mark_open_positions, settle_simulated
from .risk import RiskLayer
from .signal import evaluate
from .status import StatusBoard, status_path
from .store import Store, client_order_id
from .strikes import parse_strike
from .types import LatencyStamps, MarketState, ObsWindow, Signal
from .util import now_utc, utc


# Refusals worth waking somebody for. A duplicate or a stale fire is the risk layer doing
# its ordinary job several times a day; a breaker, a cap or the halt file is a state change
# in the system. Alerting on both makes the channel useless for the second kind.
TRIP_PREFIXES = ("HALTED", "kill_switch_stop", "error_tripwire_stop", "daily_loss_breaker",
                 "notional_cap", "city_day_cap", "per_day_notional_usd_unset",
                 "size_capped_to_zero", "limit_price_")


def _is_trip(reasons) -> bool:
    return any(r.startswith(TRIP_PREFIXES) for r in reasons)


class Harness:
    def __init__(self, cfg: Config, store: Store | None = None, oplog: OpLog | None = None,
                 client: KalshiClient | None = None, feed=None, dry_run: bool = False,
                 demo: bool = False) -> None:
        self.cfg = cfg
        self.mode = cfg.mode
        self.dry_run = dry_run
        self.demo = demo
        if self.mode == "replay":
            raise ValueError("replay mode is driven by wxbot/replay.py, not the live harness")
        self.store = store or Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
        self.log = oplog or OpLog(cfg.get("storage", "log_dir", default="logs"))
        self.stations = tuple(sta for sta, _tz in cfg.cities.values())
        self.feed = feed or build_feed(cfg, self.stations)
        # A simulated mode never asks for credentials. `trading=False` means the client
        # loads no private key AND refuses create_order outright, so even a future caller
        # that reached past the executor could not send from demo or paper.
        self.trading_client = self.mode in ("micro_pilot", "live") and not dry_run
        self.client = client or KalshiClient.from_config(
            cfg, trading=self.trading_client, demo=demo)
        self.executor = build_executor(cfg, self.mode, self.client, dry_run=dry_run)
        self.modes = journal_modes(self.mode)
        self.risk = RiskLayer(cfg, self.store, self.mode, client=self.client)
        self.board = StatusBoard(cfg, self.mode, store=self.store, executor=self.executor)
        self.board.feed_name = getattr(self.feed, "name", "?")
        self.marks: dict[str, dict] = {}
        self.status_path = status_path(cfg)
        self.settle_every = int(cfg.get("demo", "settle_every_sweeps", default=10))
        self.notify = build_notifier(cfg, self.log)
        self.alerter = HealthAlerter(
            self.notify,
            repeat_after_s=float(cfg.get("discord", "repeat_alert_after_s", default=3600)))
        self.notify_events = set(cfg.get("discord", "events", default=None)
                                 or ("signal", "order", "risk_trip", "health", "lifecycle"))
        self.obs = ObsStore()
        self.high_rate_source = cfg.get("feeds", "high_rate_source", default="iem_1min")
        self.workers = int(cfg.get("feeds", "sweep_workers", default=6))
        self.book_sweep = cfg.get("feeds", "book_sweep", default="fires_only")
        self._markets: dict[str, tuple[dict, str]] = {}     # ticker -> (market json, station)
        self._markets_at = 0.0
        # Fires already journalled in the last two days, so a restart neither re-logs
        # them nor re-proposes an order for one.
        self._seen: set[tuple[str, str]] = self.store.recent_fire_keys(
            now_utc() - dt.timedelta(days=2))
        self._backfilled = False

    # ------------------------------------------------------------------ setup
    def refresh_markets(self) -> int:
        found: dict[str, tuple[dict, str]] = {}
        for series, (station, _tz) in self.cfg.cities.items():
            try:
                for m in self.client.markets(series, status="open"):
                    # A market with no ticker or an unparseable title is skipped, not
                    # raised on. BUGS.md F6: the external contract can move under us, and
                    # one malformed row must not end the sweep for twenty cities.
                    if m.get("ticker") and parse_strike(m.get("title", "")):
                        found[m["ticker"]] = (m, station)
                self.board.kalshi_ok()
            except (KalshiError, OSError) as e:
                self.board.kalshi_failed(f"markets({series}): {e}")
                self.log.note(f"markets({series}) failed: {e}", series=series)
        self._markets = found
        self._markets_at = time.time()
        self.board.markets_tracked = len(found)
        self.board.last_market_update = now_utc()
        self.log.note(f"tracking {len(found)} markets across {len(self.cfg.cities)} cities",
                      markets=len(found))
        return len(found)

    # ------------------------------------------------------------------ sweep
    def backfill(self) -> int:
        """Load today's published observations once at start-up (see IEMCurrentsFeed.backfill)."""
        if self._backfilled or not hasattr(self.feed, "backfill"):
            self._backfilled = True
            return 0
        from .feeds.iem import IEMArchiveFeed
        archive = IEMArchiveFeed(cache_dir=None,
                                 timeout=int(self.cfg.get("feeds", "http_timeout_s", default=25)),
                                 metar_lag_s=self.cfg.signal.metar_dissemination_lag_s)
        added = 0
        as_of = now_utc()
        for sta in self.stations:
            try:
                since = self.window(sta, as_of).as_of.replace(hour=0, minute=0, second=0,
                                                              microsecond=0) - dt.timedelta(days=1)
                added += self.obs.add(self.feed.backfill(sta, since, archive))
            except Exception as e:                              # noqa: BLE001
                self.log.note(f"backfill({sta}) failed: {e}", station=sta)
        self._backfilled = True
        self.log.note(f"backfilled {added} published observations", obs=added)
        return added

    def poll_obs(self) -> int:
        """Poll the feed and tell the status board what came back.

        A feed that raises is recorded and swallowed: the trading loop must keep sweeping
        so the failure is visible on the dashboard rather than ending the process. The
        freshness check in status.py is what turns "no new observations" into `stale`, so
        a silent feed cannot look like calm weather.
        """
        added = 0
        seen: set[str] = set()
        latest_valid = latest_fetch = None
        try:
            if hasattr(self.feed, "poll_networks"):
                batches = self.feed.poll_networks().items()
            else:
                since = now_utc() - dt.timedelta(hours=24)
                batches = ((sta, self.feed.get_obs(sta, since)) for sta in self.stations)
            for sta, obs in batches:
                added += self.obs.add(obs)
                if obs:
                    seen.add(sta)
                for o in obs:
                    if latest_valid is None or o.valid_time > latest_valid:
                        latest_valid = o.valid_time
                    if latest_fetch is None or o.fetch_time > latest_fetch:
                        latest_fetch = o.fetch_time
                    self.board.note_obs(o.station, o.tmpf, o.valid_time, o.source)
        except Exception as e:                                    # noqa: BLE001
            self.board.feed_failed(f"{type(e).__name__}: {e}")
            self.log.note(f"observation poll failed: {type(e).__name__}: {e}")
            return 0
        self.board.feed_ok(added, seen, latest_valid, latest_fetch)
        return added

    def window(self, station: str, as_of: dt.datetime) -> ObsWindow:
        """Rolling window: today's observations for this station, in UTC.

        The daily-max rule resets at local midnight; the archive scripts grouped by local
        date, so the live path does the same via the city's tz.
        """
        tz_name = next(tz for sta, tz in self.cfg.cities.values() if sta == station)
        import zoneinfo
        local_midnight = (as_of.astimezone(zoneinfo.ZoneInfo(tz_name))
                          .replace(hour=0, minute=0, second=0, microsecond=0))
        since = utc(local_midnight)
        return ObsWindow(
            station=station,
            as_of=as_of,
            high_rate=self.obs.obs(station, (self.high_rate_source,), since, as_of),
            metar=self.obs.obs(station, ("iem_metar",), since, as_of),
        )

    def _snapshot(self, ticker: str) -> MarketState | None:
        """Price one market: an orderbook request, spent only on a market that fired."""
        market, station = self._markets[ticker]
        book = self.client.orderbook(ticker)
        return market_state(market, book, station, now_utc())

    def _safe_snapshot(self, ticker: str) -> MarketState | None:
        try:
            st = self._snapshot(ticker)
            self.board.kalshi_ok()
            return st
        except (KalshiError, OSError) as e:
            self.board.kalshi_failed(f"orderbook({ticker}): {e}")
            self.log.note(f"orderbook({ticker}) failed: {e}", ticker=ticker)
            return None

    def candidates(self, windows: dict[str, ObsWindow]) -> list[str]:
        """Which markets the rule has fired on, priced or not.

        Same evaluate(), asked with an unpriced market: the fire is a property of the
        observations and the strike, so this costs no requests. Only the markets that come
        back get an orderbook fetch -- 20 cities is ~240 open markets, and sweeping every
        book every 30s is both rate-limited and pointless when the rule fires a few times
        a day. The rule itself is not duplicated to do this.
        """
        out = []
        for ticker, (market, station) in self._markets.items():
            win = windows.get(station)
            if win is None or not win.high_rate:
                continue
            strike = parse_strike(market.get("title", ""))
            if strike is None:
                continue
            unpriced = MarketState.unpriced(ticker, market.get("event_ticker", ticker).split("-")[0],
                                            station, strike, win.as_of,
                                            float(market.get("volume_fp") or market.get("volume") or 0))
            probe = evaluate(win, unpriced, self.cfg)
            if probe is not None and (probe.ticker, probe.signal_minute) not in self._seen:
                out.append(ticker)
        return out

    def sync_settlements(self) -> int:
        """Attach settled outcomes from the exchange to the journal.

        The error tripwire counts settled fires, so somebody has to write them down. Kalshi
        reports realised P&L per market on the positions endpoint; a non-zero value means
        that market is done with us. Cheap, once a sweep, and it is what makes the tripwire
        a live instrument rather than a config block.
        """
        if self.cfg.simulated:
            n = settle_simulated(self.store, self.client, self.cfg, self.modes, self.log)
            if n:
                self.board.note_event("settlement", f"settled {n} simulated position(s)")
            return n
        if not self.client.can_trade:
            return 0
        try:
            positions = self.client.positions()
        except (KalshiError, OSError) as e:
            self.board.kalshi_failed(f"positions(): {e}")
            self.log.note(f"settlement sync failed: {e}")
            return 0
        self.board.kalshi_ok()
        n = 0
        for p in positions:
            raw = p.get("realized_pnl_dollars")
            pnl = float(raw) if raw is not None else float(p.get("realized_pnl") or 0) / 100.0
            if pnl:
                n += self.store.record_settlement(p["ticker"], pnl, self.modes)
        if n:
            settled, lost = self.store.error_counts(self.modes)
            self.log.note(f"settled {n} order(s); error record now {lost}/{settled}",
                          settled=settled, lost=lost)
        return n

    def poll_once(self) -> list[Signal]:
        if not self._markets or time.time() - self._markets_at > 3600:
            self.refresh_markets()
        self.backfill()
        # Settlement is a per-ticker request in the simulated modes, so it runs on its own
        # slower cadence: a sweep is 30s and a market settles once.
        if not self.cfg.simulated or self.board.sweeps % max(1, self.settle_every) == 0:
            self.sync_settlements()
        self.poll_obs()
        as_of = now_utc()
        windows = {sta: self.window(sta, as_of) for sta in self.stations}

        tickers = (list(self._markets) if self.book_sweep == "all"
                   else self.candidates(windows))
        states: list[MarketState] = []
        if tickers:
            with cf.ThreadPoolExecutor(min(self.workers, max(1, len(tickers)))) as ex:
                states = [st for st in ex.map(self._safe_snapshot, tickers) if st is not None]

        fired: list[Signal] = []
        for st in states:
            win = windows.get(st.station)
            if win is None or not win.high_rate:
                continue
            sig = evaluate(win, st, self.cfg)
            if sig is None:
                continue
            key = (sig.ticker, sig.signal_minute)
            if key in self._seen:
                continue
            self._seen.add(key)
            fired.append(sig)
            self.handle(sig, st)

        self.board.sweeps += 1
        self.board.last_sweep = now_utc()
        self.board.last_sweep_error = None
        if self.board.sweeps % max(1, self.settle_every) == 0:
            try:
                self.marks = mark_open_positions(self.store, self.client, self.modes)
                self.board.marks = self.marks
            except Exception as e:                                # noqa: BLE001
                self.log.note(f"marking open positions failed: {type(e).__name__}: {e}")
        return fired

    # ------------------------------------------------------------------ act
    def handle(self, sig: Signal, st: MarketState) -> None:
        """One fire, from journal to execution. Identical in every mode up to `execute`."""
        sha = self.cfg.sha256
        self.log.signal(sig, self.mode, sha, st.book)
        signal_id = self.store.record_signal(sig, self.mode, sha, st.book)
        self.store.record_book(st.ticker, st.quote_time, st.yes_bid, st.yes_ask, st.book or {})

        self.board.signals_total += 1
        self.board.last_signal = {
            "t": now_utc().isoformat(), "ticker": sig.ticker, "station": sig.station,
            "series": sig.series, "side": sig.side, "threshold": sig.threshold,
            "confirmed_floor": sig.confirmed_floor, "metar_gap": sig.metar_gap,
            "entry_cost_cents": round(sig.entry_cost_cents, 1),
            "fire_valid_time": sig.fire_valid_time.isoformat(),
            "tradeable": sig.tradeable, "blocked_by": list(sig.blocked_by),
            "sleeping": sig.sleeping,
            "reason": (f"confirmed daily max floor {sig.confirmed_floor:.0f}F is past the "
                       f"{sig.threshold}F lock for this bucket, so it settles "
                       f"{sig.side.upper()}"),
            "yes_bid": st.yes_bid, "yes_ask": st.yes_ask, "volume": st.volume,
        }
        if not sig.tradeable:
            self.board.note_event("signal_blocked",
                                  f"{sig.ticker} fired but blocked: {','.join(sig.blocked_by)}")
            return
        self.board.signals_tradeable += 1
        if "signal" in self.notify_events:
            self.notify.send(DiscordPayload(
                f"SIGNAL  {sig.ticker}", self.board.last_signal["reason"], BLUE,
                ({"name": "station", "value": sig.station},
                 {"name": "side", "value": sig.side.upper()},
                 {"name": "bucket locks at", "value": f"{sig.threshold}F"},
                 {"name": "confirmed floor", "value": f"{sig.confirmed_floor:.0f}F"},
                 {"name": "entry cost", "value": f"{sig.entry_cost_cents:.0f}c"},
                 {"name": "METAR gap", "value": ("none" if sig.metar_gap is None
                                                 else f"{sig.metar_gap:+.0f}")},
                 {"name": "fired at", "value": f"{sig.fire_valid_time:%H:%M}Z"}),
                footer=f"{self.mode.upper()} · sleeping={sig.sleeping}"))

        decision = self.risk.approve(sig)
        coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
        lat = LatencyStamps(obs_valid_time=sig.fire_valid_time,
                            obs_fetch_time=sig.fire_fetch_time,
                            signal_time=sig.signal_time)
        self.board.last_signal["risk"] = {
            "approved": decision.approved, "contracts": decision.contracts,
            "limit_cents": decision.limit_cents,
            "size_multiplier": decision.size_multiplier,
            "reasons": list(decision.reasons),
        }
        if not decision.approved:
            self.board.risk_refusals += 1
            self.board.note_event("risk_refused", f"{coid}: {decision.rationale}")
            if "risk_trip" in self.notify_events and _is_trip(decision.reasons):
                self.notify.send(DiscordPayload(
                    f"RISK REFUSED  {sig.ticker}",
                    "A limit refused this order. Every reason the risk layer gave:\n"
                    + "\n".join(f"· {r}" for r in decision.reasons)[:3900],
                    RED,
                    ({"name": "requested", "value": str(self.risk._per_fire_cap())},
                     {"name": "approved", "value": "0"},
                     {"name": "mode", "value": self.mode})))
            self.log.order("refused", coid, sig, 0, 0, self.mode, sha,
                           decision.rationale, lat, st.book)
            return

        self.store.record_intent(coid, signal_id, sig, decision.contracts,
                                 decision.limit_cents, self.mode, sha, decision.rationale,
                                 city_day=self.cfg.city_day(sig.station, sig.fire_valid_time),
                                 portfolio_day=self.cfg.portfolio_day(sig.signal_time))
        self.log.order("intent", coid, sig, decision.contracts, decision.limit_cents,
                       self.mode, sha, decision.rationale, lat, st.book)
        self.execute(coid, sig, decision, lat, st)

    def execute(self, coid: str, sig: Signal, decision, lat: LatencyStamps,
                st: MarketState) -> ExecutionResult:
        """Hand the approved order to whichever executor this mode built.

        The status written before the call is `sent` only when something really leaves the
        process. A simulated fill never writes `sent`, so the journal distinguishes an
        order that was transmitted from one that was imagined -- which matters when the
        two databases are ever compared.
        """
        req = OrderRequest(client_order_id=coid, ticker=sig.ticker, station=sig.station,
                           side=sig.side, contracts=decision.contracts,
                           limit_cents=decision.limit_cents, mode=self.mode,
                           config_sha=self.cfg.sha256)
        sent = now_utc()
        if self.executor.can_place_real_orders and not self.dry_run:
            self.store.update_order(coid, status="sent", order_sent_time=sent)

        res = self.executor.execute(req, st.book)

        ack = now_utc()
        fields: dict = {"status": res.status}
        if res.exchange_order_id:
            fields["exchange_order_id"] = res.exchange_order_id
        if res.reject_code:
            fields["reject_code"] = res.reject_code
        if res.status in ("filled", "partial", "acked", "rejected"):
            fields["ack_time"] = ack
        if res.filled_contracts:
            fields["filled_contracts"] = res.filled_contracts
            fields["avg_fill_cents"] = res.avg_fill_cents
            fields["fill_time"] = ack
        self.store.update_order(coid, **fields)

        stamps = LatencyStamps(
            lat.obs_valid_time, lat.obs_fetch_time, lat.signal_time,
            sent if res.status != "intent" else None,
            ack if res.status in ("filled", "partial", "acked", "rejected") else None,
            ack if res.filled_contracts else None)
        self.log.order(res.status, coid, sig, decision.contracts, decision.limit_cents,
                       self.mode, self.cfg.sha256, decision.rationale, stamps, st.book,
                       {"executor": self.executor.name, "simulated": res.simulated,
                        "filled_contracts": res.filled_contracts,
                        "avg_fill_cents": res.avg_fill_cents, **res.detail})

        if res.status == "rejected":
            self.board.orders_rejected += 1
            self.board.errors_total += 1
        elif res.status in ("filled", "partial"):
            self.board.orders_simulated += 1
        self.board.last_order = {
            "t": ack.isoformat(), "client_order_id": coid, "ticker": sig.ticker,
            "side": sig.side, "contracts": decision.contracts,
            "limit_cents": decision.limit_cents,
            "notional_usd": round(req.notional_usd, 2), "status": res.status,
            "filled_contracts": res.filled_contracts, "avg_fill_cents": res.avg_fill_cents,
            "simulated": res.simulated, "executor": self.executor.name,
            "reject_code": res.reject_code,
        }
        self.board.note_event(
            "order",
            f"{'SIMULATED ' if res.simulated else ''}{res.status.upper()} {coid} "
            f"{decision.contracts}@{decision.limit_cents}c")
        if "order" in self.notify_events and res.status != "intent":
            colour = {"filled": GREEN, "partial": YELLOW,
                      "rejected": RED}.get(res.status, BLUE)
            self.notify.send(DiscordPayload(
                f"{'SIMULATED ' if res.simulated else ''}{res.status.upper()}  {sig.ticker}",
                ("" if res.simulated else "**REAL ORDER.**"), colour,
                ({"name": "action", "value": f"BUY {sig.side.upper()}"},
                 {"name": "quantity", "value": str(decision.contracts)},
                 {"name": "limit", "value": f"{decision.limit_cents}c"},
                 {"name": "notional", "value": f"${req.notional_usd:,.2f}"},
                 {"name": "filled", "value": (f"{res.filled_contracts:.0f}"
                                              + (f" @ {res.avg_fill_cents:.1f}c"
                                                 if res.avg_fill_cents else ""))},
                 {"name": "reject code", "value": res.reject_code or "-"},
                 {"name": "depth", "value": ("ASSUMED, not observed"
                                             if res.detail.get("depth_assumed")
                                             else "walked the resting book")}),
                footer=coid))
        if res.status == "dry_run":
            print(json.dumps(res.detail.get("request", {}), indent=2, default=str), flush=True)
        return res

    # ------------------------------------------------------------------ loop
    def run(self, iterations: int | None = None) -> None:
        period = float(self.cfg.get("feeds", "poll_interval_s", default=30))
        if self.mode in ("micro_pilot", "live") and not self.dry_run:
            # Phase 1: reconcile before trading, refuse and exit non-zero on a break.
            from .reconcile import reconcile_or_refuse
            reconcile_or_refuse(self.store, self.client, self.cfg, self.log)
        self.log.note(f"start mode={self.mode} executor={self.executor.name} "
                      f"real_orders={self.executor.can_place_real_orders} "
                      f"config={self.cfg.sha256[:12]} "
                      f"feed={getattr(self.feed, 'name', '?')} trading={self.client.can_trade} "
                      f"exchange={'DEMO' if self.client.demo else 'production'}"
                      + (" DRY RUN: requests are signed and then discarded" if self.dry_run else ""))
        for line in self.cfg.env_overrides:
            self.log.note(f"config override (tighten-only): {line}")
        halted, why = arming.halted(self.cfg)
        if halted:
            self.log.note(f"HALT FILE PRESENT: {why} -- no order will be approved")
        # Write a snapshot before the first sweep. Start-up does a market refresh and a
        # backfill that can take a minute, and without this the status file still holds
        # the *previous* process's numbers -- so `/status` right after `/start` reports a
        # stale predecessor as though it were this run.
        try:
            self.board.write(self.status_path)
        except OSError as e:                                        # noqa: BLE001
            self.log.note(f"initial status snapshot write failed: {e}")

        if "lifecycle" in self.notify_events:
            real = self.executor.can_place_real_orders
            self.notify.send(DiscordPayload(
                f"{'*** LIVE ***  ' if real else ''}weathertest started — {self.mode.upper()}",
                ("**REAL ORDERS ENABLED.**" if real else
                 "Simulated: this executor has no code path to Kalshi's order endpoint."),
                RED if real else BLUE,
                ({"name": "mode", "value": self.mode},
                 {"name": "executor", "value": self.executor.name},
                 {"name": "real orders", "value": "YES" if real else "impossible"},
                 {"name": "feed", "value": getattr(self.feed, "name", "?")},
                 {"name": "config", "value": self.cfg.sha256[:12]},
                 {"name": "per-signal cap", "value": str(self.risk._per_fire_cap())},
                 {"name": "halted", "value": "YES" if halted else "no"}),
                footer=f"host {__import__('socket').gethostname()}"))
        if self.high_rate_source == "iem_metar":
            self.log.note("PLUMBING ONLY: the despike is running on hourly METARs, so "
                          "'3-of-10min' is 3 of the last 10 hourly observations -- a "
                          "different rule, on the feed Kalshi already prices. This fire "
                          "log tests the code path and says nothing about edge.")
        i = 0
        while iterations is None or i < iterations:
            t0 = time.time()
            try:
                fired = self.poll_once()
                if fired:
                    self.log.note(f"sweep fired {len(fired)}", fires=len(fired))
            except Exception as e:                                  # noqa: BLE001
                self.board.sweep_errors += 1
                self.board.errors_total += 1
                self.board.last_sweep_error = f"{type(e).__name__}: {e}"
                self.log.note(f"sweep error: {type(e).__name__}: {e}")
            try:
                snap = self.board.snapshot()
                self.board.write(self.status_path)
                if "health" in self.notify_events:
                    self.alerter.observe(snap)
            except OSError as e:                                    # noqa: BLE001
                self.log.note(f"status snapshot write failed: {e}")
            i += 1
            if iterations is None or i < iterations:
                time.sleep(max(1.0, period - (time.time() - t0)))
