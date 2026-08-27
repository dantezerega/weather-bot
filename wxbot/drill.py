"""Execution drill: exercise the order path without waiting for the signal.

The signal fires perhaps fifteen times in thirty days on the only live feed that exists,
and those fires are the METAR-driven rule, not the one being tested. That is nowhere near
enough execution data to learn what a reject code looks like, how long an ack takes, or
whether idempotency actually binds across a restart.

So this drills the same order path on a schedule: one contract, resting well below the
touch, cancelled seconds later. Hundreds of samples of the things that break, none of them
depending on the weather. It shares the client, the store, and the latency logging with the
live path; the only thing it does not share is the strategy.

Orders are placed at `best_bid - price_offset_cents`, capped at `max_price_cents` outright,
so a fill needs the market to collapse through the offset within the cancel window. The
day caps below are what happens when that occurs anyway.
"""
from __future__ import annotations

import datetime as dt
import time

from .config import Config
from .kalshi import KalshiClient, KalshiError, best_prices
from .oplog import OpLog
from .store import Store
from .util import now_utc

DRILL_MODE = "execution_drill"


def drill_order_id(ticker: str, minute: str) -> str:
    """Deterministic, like the strategy's: a restart mid-send must not double-place."""
    return f"wxdrill-{ticker}-{minute}"


class ExecutionDrill:
    def __init__(self, cfg: Config, store: Store, client: KalshiClient,
                 log: OpLog, dry_run: bool = False) -> None:
        self.cfg = cfg
        self.store = store
        self.client = client
        self.log = log
        self.dry_run = dry_run
        d = cfg.get("execution_drill")
        self.contracts = int(d["contracts_per_order"])
        self.offset = int(d["price_offset_cents"])
        self.max_price = int(d["max_price_cents"])
        self.cancel_after = float(d["cancel_after_s"])
        self.per_cycle = int(d["orders_per_cycle"])
        self.cycle_s = float(d["cycle_seconds"])
        self.max_orders_day = int(d["max_orders_per_day"])
        self.max_notional_day = float(d["max_notional_usd_per_day"])
        self.min_book = float(d["min_book_contracts"])
        self._markets: list[str] = []
        self._refreshed = 0.0

    # ---------------------------------------------------------------- budget
    def budget_left(self, day: str) -> tuple[int, float]:
        used_n, used_usd = self.store.drill_day_usage(day)
        return self.max_orders_day - used_n, self.max_notional_day - used_usd

    # ---------------------------------------------------------------- market choice
    def refresh_markets(self) -> None:
        found = []
        for series in self.cfg.cities:
            try:
                found += [m["ticker"] for m in self.client.markets(series, status="open")]
            except KalshiError as e:
                self.log.note(f"drill markets({series}) failed: {e}")
        self._markets = found
        self._refreshed = time.time()

    def pick(self) -> list[tuple[str, float, float]]:
        """Liquid markets with a real bid, so the drill exercises a normal book."""
        if not self._markets or time.time() - self._refreshed > 3600:
            self.refresh_markets()
        out = []
        for ticker in self._markets:
            if len(out) >= self.per_cycle:
                break
            try:
                book = self.client.orderbook(ticker)
            except (KalshiError, OSError):
                continue
            ob = book.get("orderbook_fp") or book.get("orderbook") or {}
            depth = sum(float(q) for _p, q in (ob.get("yes_dollars") or ob.get("yes") or []))
            yes_bid, _ask = best_prices(book)
            if depth >= self.min_book and yes_bid > 0:
                out.append((ticker, yes_bid, depth))
        return out

    # ---------------------------------------------------------------- one order
    def place_and_cancel(self, ticker: str, yes_bid: float) -> dict:
        price = max(1, min(self.max_price, int(round(yes_bid * 100)) - self.offset))
        minute = now_utc().strftime("%Y%m%dT%H%M")
        coid = drill_order_id(ticker, minute)
        day = self.cfg.portfolio_day(now_utc())
        rec = {"client_order_id": coid, "ticker": ticker, "contracts": self.contracts,
               "limit_price_cents": price, "portfolio_day": day,
               "config_sha": self.cfg.sha256}

        if self.store.drill_seen(coid):
            return {**rec, "status": "duplicate_skipped"}
        self.store.record_drill(coid, ticker, self.contracts, price, day, self.cfg.sha256)

        if self.dry_run:
            req = self.client.create_order(ticker, "yes", self.contracts, price, coid,
                                           time_in_force="good_till_cancelled",
                                           dry_run=True)["dry_run"]
            self.store.update_drill(coid, status="dry_run")
            self.log.note(f"drill dry-run {coid} {self.contracts}@{price}c", request=req)
            return {**rec, "status": "dry_run", "request": req}

        sent = now_utc()
        self.store.update_drill(coid, status="sent", sent_time=sent)
        try:
            resp = self.client.create_order(ticker, "yes", self.contracts, price, coid,
                                            time_in_force="good_till_cancelled")
        except KalshiError as e:
            ack = now_utc()
            self.store.update_drill(coid, status="rejected", ack_time=ack,
                                    reject_code=str(e.code or e.status), error=str(e)[:400])
            rec.update({"status": "rejected", "reject_code": e.code, "http": e.status,
                        "ms_to_reject": round((ack - sent).total_seconds() * 1000)})
            self.log.note(f"drill REJECT {coid}: {e}", **rec)
            return rec
        ack = now_utc()
        order = resp.get("order", resp)
        oid = order.get("order_id")
        filled = float(order.get("taker_fill_count") or order.get("filled_count") or 0)
        self.store.update_drill(coid, status="resting", ack_time=ack, exchange_order_id=oid,
                                filled_contracts=filled)
        rec.update({"status": "resting", "order_id": oid, "filled": filled,
                    "ms_to_ack": round((ack - sent).total_seconds() * 1000)})

        time.sleep(self.cancel_after)
        cancel_sent = now_utc()
        try:
            self.client.cancel_order(oid)
            cancel_ack = now_utc()
            self.store.update_drill(coid, status="cancelled", cancel_sent_time=cancel_sent,
                                    cancel_ack_time=cancel_ack)
            rec["ms_to_cancel"] = round((cancel_ack - cancel_sent).total_seconds() * 1000)
        except KalshiError as e:
            self.store.update_drill(coid, status="cancel_failed",
                                    cancel_sent_time=cancel_sent, error=str(e)[:400])
            rec.update({"status": "cancel_failed", "error": str(e)})
        self.log.note(f"drill {rec['status']} {coid} {self.contracts}@{price}c", **rec)
        return rec

    # ---------------------------------------------------------------- loop
    def cycle(self) -> list[dict]:
        day = self.cfg.portfolio_day(now_utc())
        n_left, usd_left = self.budget_left(day)
        if n_left <= 0 or usd_left <= 0:
            self.log.note(f"drill budget exhausted for {day}: "
                          f"{n_left} orders / ${usd_left:.2f} left")
            return []
        out = []
        for ticker, yes_bid, _depth in self.pick():
            if len(out) >= min(self.per_cycle, n_left):
                break
            cost = self.contracts * self.max_price / 100.0
            if cost > usd_left:
                break
            out.append(self.place_and_cancel(ticker, yes_bid))
            usd_left -= cost
        return out

    def run(self, cycles: int | None = None) -> None:
        self.log.note(f"execution drill start on "
                      f"{'DEMO' if self.client.demo else 'PRODUCTION'}: "
                      f"{self.per_cycle}/cycle every "
                      f"{self.cycle_s:.0f}s, {self.contracts} contract(s) at most "
                      f"{self.max_price}c, cancel after {self.cancel_after:.0f}s"
                      + (" [DRY RUN]" if self.dry_run else ""))
        i = 0
        while cycles is None or i < cycles:
            t0 = time.time()
            try:
                self.cycle()
            except Exception as e:                                  # noqa: BLE001
                self.log.note(f"drill cycle error: {type(e).__name__}: {e}")
            i += 1
            if cycles is None or i < cycles:
                time.sleep(max(1.0, self.cycle_s - (time.time() - t0)))
