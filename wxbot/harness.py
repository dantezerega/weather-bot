"""The live loop. Paper and micro-pilot are the same code path; mode picks the last step.

paper       -- evaluate, construct the would-be order, log the intent with full timestamps
               and the order-book snapshot. Nothing is sent.
micro_pilot -- identical, then actually sends, hard-capped by the risk layer.

Replay is not a branch in here: it is the same evaluate() driven by wxbot/replay.py.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import time

from .config import Config
from .feeds import build_feed
from .feeds.base import ObsStore
from .kalshi import KalshiClient, KalshiError, market_state
from .oplog import OpLog
from .risk import RiskLayer
from .signal import evaluate
from .store import Store, client_order_id
from .strikes import parse_strike
from .types import LatencyStamps, MarketState, ObsWindow, Signal
from .util import now_utc, utc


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
        self.client = client or KalshiClient.from_config(
            cfg, trading=(self.mode == "micro_pilot" and not dry_run), demo=demo)
        self.risk = RiskLayer(cfg, self.store, self.mode, client=self.client)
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
                    if parse_strike(m.get("title", "")):
                        found[m["ticker"]] = (m, station)
            except KalshiError as e:
                self.log.note(f"markets({series}) failed: {e}", series=series)
        self._markets = found
        self._markets_at = time.time()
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
        added = 0
        if hasattr(self.feed, "poll_networks"):
            for _sta, obs in self.feed.poll_networks().items():
                added += self.obs.add(obs)
        else:
            since = now_utc() - dt.timedelta(hours=24)
            for sta in self.stations:
                added += self.obs.add(self.feed.get_obs(sta, since))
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
            return self._snapshot(ticker)
        except (KalshiError, OSError) as e:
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
        if not self.client.can_trade:
            return 0
        try:
            positions = self.client.positions()
        except (KalshiError, OSError) as e:
            self.log.note(f"settlement sync failed: {e}")
            return 0
        n = 0
        for p in positions:
            raw = p.get("realized_pnl_dollars")
            pnl = float(raw) if raw is not None else float(p.get("realized_pnl") or 0) / 100.0
            if pnl:
                n += self.store.record_settlement(p["ticker"], pnl)
        if n:
            settled, lost = self.store.error_counts()
            self.log.note(f"settled {n} order(s); error record now {lost}/{settled}",
                          settled=settled, lost=lost)
        return n

    def poll_once(self) -> list[Signal]:
        if not self._markets or time.time() - self._markets_at > 3600:
            self.refresh_markets()
        self.backfill()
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
        return fired

    # ------------------------------------------------------------------ act
    def handle(self, sig: Signal, st: MarketState) -> None:
        sha = self.cfg.sha256
        self.log.signal(sig, self.mode, sha, st.book)
        signal_id = self.store.record_signal(sig, self.mode, sha, st.book)
        self.store.record_book(st.ticker, st.quote_time, st.yes_bid, st.yes_ask, st.book or {})
        if not sig.tradeable:
            return

        decision = self.risk.approve(sig)
        coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
        lat = LatencyStamps(obs_valid_time=sig.fire_valid_time,
                            obs_fetch_time=sig.fire_fetch_time,
                            signal_time=sig.signal_time)
        if not decision.approved:
            self.log.order("refused", coid, sig, 0, 0, self.mode, sha,
                           decision.rationale, lat, st.book)
            return

        self.store.record_intent(coid, signal_id, sig, decision.contracts,
                                 decision.limit_cents, self.mode, sha, decision.rationale,
                                 city_day=self.cfg.city_day(sig.station, sig.fire_valid_time),
                                 portfolio_day=self.cfg.portfolio_day(sig.signal_time))
        self.log.order("intent", coid, sig, decision.contracts, decision.limit_cents,
                       self.mode, sha, decision.rationale, lat, st.book)

        if self.mode != "micro_pilot":
            self.store.update_order(coid, status="intent")
            return
        self.send(coid, sig, decision, lat, st)

    def send(self, coid: str, sig: Signal, decision, lat: LatencyStamps,
             st: MarketState) -> None:
        if self.dry_run:
            req = self.client.create_order(sig.ticker, sig.side, decision.contracts,
                                           decision.limit_cents, coid, dry_run=True)["dry_run"]
            self.store.update_order(coid, status="dry_run")
            self.log.order("dry_run", coid, sig, decision.contracts, decision.limit_cents,
                           self.mode, self.cfg.sha256, decision.rationale, lat, st.book,
                           {"request": req})
            print(json.dumps(req, indent=2, default=str), flush=True)
            return
        sent = now_utc()
        self.store.update_order(coid, status="sent", order_sent_time=sent)
        try:
            resp = self.client.create_order(sig.ticker, sig.side, decision.contracts,
                                            decision.limit_cents, coid)
        except KalshiError as e:
            self.store.update_order(coid, status="rejected", reject_code=str(e.code or e.status),
                                    ack_time=now_utc())
            self.log.order("rejected", coid, sig, decision.contracts, decision.limit_cents,
                           self.mode, self.cfg.sha256, decision.rationale,
                           LatencyStamps(lat.obs_valid_time, lat.obs_fetch_time, lat.signal_time,
                                         sent, now_utc()),
                           st.book, {"error": str(e), "reject_code": e.code, "http": e.status})
            return
        ack = now_utc()
        order = resp.get("order", resp)
        # v2 shape: fill_count / remaining_count / average_fill_price, all fixed-point
        # strings in contracts and dollars.
        filled = float(order.get("fill_count") or order.get("taker_fill_count") or 0)
        avg = order.get("average_fill_price")
        status = "filled" if filled >= decision.contracts else ("partial" if filled else "acked")
        self.store.update_order(coid, status=status, ack_time=ack,
                                exchange_order_id=order.get("order_id"),
                                filled_contracts=filled,
                                avg_fill_cents=(float(avg) * 100 if avg else None),
                                fill_time=ack if filled else None)
        self.log.order(status, coid, sig, decision.contracts, decision.limit_cents,
                       self.mode, self.cfg.sha256, decision.rationale,
                       LatencyStamps(lat.obs_valid_time, lat.obs_fetch_time, lat.signal_time,
                                     sent, ack, ack if filled else None),
                       st.book, {"response": order, "filled_contracts": filled})

    # ------------------------------------------------------------------ loop
    def run(self, iterations: int | None = None) -> None:
        period = float(self.cfg.get("feeds", "poll_interval_s", default=30))
        if self.mode == "micro_pilot" and not self.dry_run:
            # Phase 1: reconcile before trading, refuse and exit non-zero on a break.
            from .reconcile import reconcile_or_refuse
            reconcile_or_refuse(self.store, self.client, self.cfg, self.log)
        self.log.note(f"start mode={self.mode} config={self.cfg.sha256[:12]} "
                      f"feed={getattr(self.feed, 'name', '?')} trading={self.client.can_trade} "
                      f"exchange={'DEMO' if self.client.demo else 'production'}"
                      + (" DRY RUN: requests are signed and then discarded" if self.dry_run else ""))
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
                self.log.note(f"sweep error: {type(e).__name__}: {e}")
            i += 1
            if iterations is None or i < iterations:
                time.sleep(max(1.0, period - (time.time() - t0)))
