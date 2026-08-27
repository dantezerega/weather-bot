"""Structured logs. Fields, not sentences.

Two sinks, both append-only JSONL, one file per UTC day:
  signals-YYYY-MM-DD.jsonl   every rule fire, tradeable or blocked
  orders-YYYY-MM-DD.jsonl    every intent and its lifecycle, with the latency budget

The latency numbers are stored as structured fields because their histogram is what
decides whether a paid 1-minute feed is worth buying; a grep-able log string is not a
histogram.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

from .types import LatencyStamps, Signal
from .util import now_utc


class OpLog:
    def __init__(self, log_dir: str = "logs", echo: bool = True) -> None:
        self.dir = os.path.abspath(os.path.expanduser(log_dir))
        os.makedirs(self.dir, exist_ok=True)
        self.echo = echo

    def _write(self, kind: str, rec: dict) -> None:
        path = os.path.join(self.dir, f"{kind}-{now_utc():%Y-%m-%d}.jsonl")
        with open(path, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
        if self.echo:
            print(f"[{rec.get('t', '')[11:19]}] {kind}: {rec.get('summary', '')}",
                  file=sys.stderr, flush=True)

    def signal(self, sig: Signal, mode: str, config_sha: str, book: dict | None) -> None:
        self._write("signals", {
            "t": now_utc().isoformat(), "mode": mode, "config_sha": config_sha,
            "ticker": sig.ticker, "series": sig.series, "station": sig.station,
            "side": sig.side, "entry_cost_cents": sig.entry_cost_cents,
            "threshold": sig.threshold, "confirmed_floor": sig.confirmed_floor,
            "metar_gap": sig.metar_gap, "tradeable": sig.tradeable,
            "fire_fetch_modelled": sig.fire_fetch_modelled,
            "despike_window_s": sig.despike_window_s,
            "blocked_by": list(sig.blocked_by), "sleeping": sig.sleeping,
            "fire_valid_time": sig.fire_valid_time.isoformat(),
            "fire_fetch_time": sig.fire_fetch_time.isoformat(),
            "signal_time": sig.signal_time.isoformat(),
            "market_quote_time": sig.market_quote_time.isoformat(),
            "book": book,
            "summary": (f"{sig.ticker} {sig.side} {sig.entry_cost_cents:.0f}c "
                        f"gap={sig.metar_gap} "
                        f"{'FIRE' if sig.tradeable else 'blocked:' + ','.join(sig.blocked_by)}"),
        })

    def order(self, event: str, coid: str, sig: Signal, contracts: int, limit_cents: int,
              mode: str, config_sha: str, rationale: str, lat: LatencyStamps,
              book: dict | None = None, extra: dict | None = None) -> None:
        rec = {
            "t": now_utc().isoformat(), "event": event, "client_order_id": coid,
            "mode": mode, "config_sha": config_sha, "ticker": sig.ticker,
            "station": sig.station, "side": sig.side, "contracts": contracts,
            "limit_price_cents": limit_cents,
            "notional_usd": round(contracts * limit_cents / 100.0, 2),
            "rationale": rationale,
            "trigger": {"fire_valid_time": sig.fire_valid_time.isoformat(),
                        "fire_fetch_time": sig.fire_fetch_time.isoformat(),
                        "confirmed_floor": sig.confirmed_floor,
                        "threshold": sig.threshold, "metar_gap": sig.metar_gap},
            "latency": lat.as_dict(), "latency_measured": not sig.fire_fetch_modelled,
            "book": book,
            "summary": f"{event} {coid} {contracts}@{limit_cents}c",
        }
        rec.update(extra or {})
        self._write("orders", rec)

    def note(self, msg: str, **fields) -> None:
        self._write("run", {"t": now_utc().isoformat(), "summary": msg, **fields})
