"""Crash-safe journal. SQLite, not memory.

Phase 0 needs this already: the micro-pilot's $250 total-notional cap is only a cap if it
survives a restart. Positions reconciliation against Kalshi on boot is Phase 1 and lands
on the same tables.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3

from .types import Signal
from .util import now_utc, utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY,
  client_order_id TEXT UNIQUE,          -- deterministic; NULL for non-tradeable fires
  ticker TEXT NOT NULL, series TEXT NOT NULL, station TEXT NOT NULL,
  side TEXT NOT NULL, target REAL NOT NULL,
  entry_cost_cents REAL NOT NULL, threshold INTEGER NOT NULL,
  confirmed_floor REAL NOT NULL, metar_gap REAL,
  fire_valid_time TEXT NOT NULL, fire_fetch_time TEXT NOT NULL,
  signal_time TEXT NOT NULL, market_quote_time TEXT NOT NULL,
  tradeable INTEGER NOT NULL, blocked_by TEXT NOT NULL, sleeping INTEGER NOT NULL,
  -- 1 when nothing but the entry-cost ceiling stood in the way.
  cost_eligible INTEGER NOT NULL,
  -- 1 when the market cleared the volume floor at fire time, whatever else blocked it.
  -- This is the kill switch's denominator, because that is the population PRECOMMIT's
  -- baseline series was computed over (see AUDIT-lookahead.md C).
  volume_ok INTEGER NOT NULL DEFAULT 0,
  mode TEXT NOT NULL, config_sha TEXT NOT NULL,
  book_json TEXT, created_at TEXT NOT NULL
);
-- One row per (market, fire minute): a restart re-observes the same fire, and a double
-- count would quietly inflate the kill switch's denominator.
CREATE UNIQUE INDEX IF NOT EXISTS ux_signals_fire ON signals(ticker, fire_valid_time);
CREATE INDEX IF NOT EXISTS ix_signals_day ON signals(substr(fire_valid_time,1,10));
CREATE INDEX IF NOT EXISTS ix_signals_ticker ON signals(ticker);

CREATE TABLE IF NOT EXISTS orders (
  client_order_id TEXT PRIMARY KEY,
  signal_id INTEGER NOT NULL REFERENCES signals(id),
  ticker TEXT NOT NULL, station TEXT NOT NULL, side TEXT NOT NULL,
  contracts INTEGER NOT NULL, limit_price_cents REAL NOT NULL,
  notional_usd REAL NOT NULL,
  mode TEXT NOT NULL, config_sha TEXT NOT NULL,
  status TEXT NOT NULL,                 -- intent | sent | acked | rejected | filled | partial
  exchange_order_id TEXT, reject_code TEXT,
  filled_contracts REAL DEFAULT 0, avg_fill_cents REAL,
  obs_valid_time TEXT NOT NULL, obs_fetch_time TEXT NOT NULL, signal_time TEXT NOT NULL,
  order_sent_time TEXT, ack_time TEXT, fill_time TEXT,
  rationale TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_orders_day ON orders(substr(signal_time,1,10));

CREATE TABLE IF NOT EXISTS books (
  id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, quote_time TEXT NOT NULL,
  yes_bid REAL, yes_ask REAL, book_json TEXT NOT NULL
);
"""


def client_order_id(station: str, ticker: str, signal_minute: str) -> str:
    """Deterministic from (station, market_ticker, signal_minute), per spec Phase 1.

    A crash mid-fire and a restart produce the same id, so the second send is a duplicate
    the exchange rejects rather than a second position. Ported here in Phase 0 because the
    micro-pilot sends real orders.
    """
    return f"wx-{station}-{ticker}-{signal_minute}"


class Store:
    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(os.path.expanduser(path))
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive migrations only. A journal that cannot be read after an upgrade is a
        journal that cannot reconcile."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(signals)")}
        if "volume_ok" not in have:
            self.db.execute("ALTER TABLE signals ADD COLUMN volume_ok INTEGER NOT NULL DEFAULT 0")

    # ---------------------------------------------------------------- writes
    def record_signal(self, sig: Signal, mode: str, config_sha: str,
                      book: dict | None) -> int:
        coid = client_order_id(sig.station, sig.ticker, sig.signal_minute) if sig.tradeable else None
        cur = self.db.execute(
            """INSERT OR IGNORE INTO signals
               (client_order_id, ticker, series, station, side, target, entry_cost_cents,
                threshold, confirmed_floor, metar_gap, fire_valid_time, fire_fetch_time,
                signal_time, market_quote_time, tradeable, blocked_by, sleeping,
                cost_eligible, volume_ok, mode, config_sha, book_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (coid, sig.ticker, sig.series, sig.station, sig.side, sig.target,
             sig.entry_cost_cents, sig.threshold, sig.confirmed_floor, sig.metar_gap,
             sig.fire_valid_time.isoformat(), sig.fire_fetch_time.isoformat(),
             sig.signal_time.isoformat(), sig.market_quote_time.isoformat(),
             int(sig.tradeable), json.dumps(list(sig.blocked_by)), int(sig.sleeping),
             int(all(b.startswith("entry_cost") for b in sig.blocked_by)),
             int(not any(b.startswith("volume_") for b in sig.blocked_by)),
             mode, config_sha, json.dumps(book) if book else None, now_utc().isoformat()))
        if cur.rowcount == 0:
            row = self.db.execute(
                "SELECT id FROM signals WHERE ticker=? AND fire_valid_time=?",
                (sig.ticker, sig.fire_valid_time.isoformat())).fetchone()
            return int(row["id"])
        return int(cur.lastrowid)

    def already_fired(self, coid: str) -> bool:
        row = self.db.execute("SELECT 1 FROM orders WHERE client_order_id=?", (coid,)).fetchone()
        return row is not None

    def record_intent(self, coid: str, signal_id: int, sig: Signal, contracts: int,
                      limit_cents: float, mode: str, config_sha: str, rationale: str) -> None:
        now = now_utc().isoformat()
        self.db.execute(
            """INSERT OR IGNORE INTO orders
               (client_order_id, signal_id, ticker, station, side, contracts,
                limit_price_cents, notional_usd, mode, config_sha, status,
                obs_valid_time, obs_fetch_time, signal_time, rationale, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,'intent',?,?,?,?,?,?)""",
            (coid, signal_id, sig.ticker, sig.station, sig.side, contracts, limit_cents,
             contracts * limit_cents / 100.0, mode, config_sha,
             sig.fire_valid_time.isoformat(), sig.fire_fetch_time.isoformat(),
             sig.signal_time.isoformat(), rationale, now, now))

    def update_order(self, coid: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = now_utc().isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE orders SET {cols} WHERE client_order_id=?",
                        (*[v.isoformat() if isinstance(v, dt.datetime) else v for v in fields.values()], coid))

    def record_book(self, ticker: str, quote_time: dt.datetime, yes_bid: float,
                    yes_ask: float, book: dict) -> None:
        self.db.execute("INSERT INTO books (ticker, quote_time, yes_bid, yes_ask, book_json) "
                        "VALUES (?,?,?,?,?)",
                        (ticker, utc(quote_time).isoformat(), yes_bid, yes_ask, json.dumps(book)))

    # ---------------------------------------------------------------- reads
    def day_notional(self, day: str, modes: tuple[str, ...] = ("micro_pilot",)) -> float:
        q = ("SELECT COALESCE(SUM(notional_usd),0) n FROM orders "
             f"WHERE substr(signal_time,1,10)=? AND status!='rejected' AND mode IN "
             f"({','.join('?' * len(modes))})")
        return float(self.db.execute(q, (day, *modes)).fetchone()["n"])

    def lifetime_notional(self, modes: tuple[str, ...] = ("micro_pilot",)) -> float:
        q = ("SELECT COALESCE(SUM(notional_usd),0) n FROM orders "
             f"WHERE status!='rejected' AND mode IN ({','.join('?' * len(modes))})")
        return float(self.db.execute(q, modes).fetchone()["n"])

    def city_day_contracts(self, station: str, day: str,
                           modes: tuple[str, ...] = ("micro_pilot",)) -> int:
        q = ("SELECT COALESCE(SUM(contracts),0) c FROM orders "
             "WHERE station=? AND substr(signal_time,1,10)=? AND status!='rejected' "
             f"AND mode IN ({','.join('?' * len(modes))})")
        return int(self.db.execute(q, (station, day, *modes)).fetchone()["c"])

    def recent_fire_keys(self, since: dt.datetime) -> set[tuple[str, str]]:
        """(ticker, signal_minute) already journalled -- re-loaded on boot so a restart
        does not re-log fires it has already seen."""
        rows = self.db.execute(
            "SELECT ticker, fire_valid_time FROM signals WHERE fire_valid_time >= ?",
            (utc(since).isoformat(),))
        return {(r["ticker"], dt.datetime.fromisoformat(r["fire_valid_time"]).strftime("%Y%m%dT%H%M"))
                for r in rows}

    def fires_between(self, start: dt.datetime, end: dt.datetime,
                      cost_eligible_only: bool = False,
                      modes: tuple[str, ...] | None = None,
                      volume_ok_only: bool = False) -> list[sqlite3.Row]:
        args: list = [utc(start).isoformat(), utc(end).isoformat()]
        q = "SELECT * FROM signals WHERE fire_valid_time >= ? AND fire_valid_time < ?"
        if cost_eligible_only:
            q += " AND cost_eligible=1"
        if volume_ok_only:
            q += " AND volume_ok=1"
        if modes:
            q += f" AND mode IN ({','.join('?' * len(modes))})"
            args += list(modes)
        return list(self.db.execute(q + " ORDER BY fire_valid_time", args))

    def export_orders(self) -> list[dict]:
        """Clean, exportable order log -- assume a compliance reviewer reads it."""
        return [dict(r) for r in self.db.execute(
            "SELECT o.*, s.entry_cost_cents AS signal_cost_cents, s.metar_gap, "
            "s.confirmed_floor, s.threshold, s.blocked_by, s.book_json "
            "FROM orders o JOIN signals s ON s.id=o.signal_id ORDER BY o.created_at")]

    def close(self) -> None:
        self.db.close()
