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
  -- Daily limits name their clock explicitly: city_day is the city's local calendar day
  -- (the one Kalshi settles on), portfolio_day is the single exchange-clock day used for
  -- portfolio-wide limits. Deriving either from substr(signal_time) was an off-by-one
  -- waiting for a Denver evening.
  city_day TEXT NOT NULL DEFAULT '', portfolio_day TEXT NOT NULL DEFAULT '',
  order_sent_time TEXT, ack_time TEXT, fill_time TEXT,
  rationale TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  -- Written when the exchange reports a settled outcome for this market. The error
  -- tripwire counts these, so they have to survive a restart.
  realized_pnl_usd REAL, settled_at TEXT
);
CREATE TABLE IF NOT EXISTS kill_switch_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  level TEXT NOT NULL,                  -- full | halved | stopped
  reason TEXT NOT NULL, updated_at TEXT NOT NULL
);

-- The execution drill has no signal behind it, so it gets its own table rather than a
-- nullable signal_id on the compliance order log.
CREATE TABLE IF NOT EXISTS drill_orders (
  client_order_id TEXT PRIMARY KEY,
  ticker TEXT NOT NULL, contracts INTEGER NOT NULL, limit_price_cents INTEGER NOT NULL,
  notional_usd REAL NOT NULL, portfolio_day TEXT NOT NULL, config_sha TEXT NOT NULL,
  status TEXT NOT NULL,                 -- intent|sent|resting|cancelled|rejected|cancel_failed|dry_run
  exchange_order_id TEXT, reject_code TEXT, error TEXT, filled_contracts REAL DEFAULT 0,
  created_at TEXT NOT NULL, sent_time TEXT, ack_time TEXT,
  cancel_sent_time TEXT, cancel_ack_time TEXT, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_drill_day ON drill_orders(portfolio_day);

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


# Indexes over columns that arrive by migration must be created after it runs: on an old
# database the column does not exist yet and the whole schema script would abort.
POST_MIGRATION_SCHEMA = """
CREATE INDEX IF NOT EXISTS ix_orders_day ON orders(portfolio_day);
CREATE INDEX IF NOT EXISTS ix_orders_city_day ON orders(station, city_day);
"""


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
        self.db.executescript(POST_MIGRATION_SCHEMA)

    def _migrate(self) -> None:
        """Additive migrations only. A journal that cannot be read after an upgrade is a
        journal that cannot reconcile."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(signals)")}
        if "volume_ok" not in have:
            self.db.execute("ALTER TABLE signals ADD COLUMN volume_ok INTEGER NOT NULL DEFAULT 0")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(orders)")}
        for col in ("city_day", "portfolio_day"):
            if col not in have:
                self.db.execute(f"ALTER TABLE orders ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        if "realized_pnl_usd" not in have:
            self.db.execute("ALTER TABLE orders ADD COLUMN realized_pnl_usd REAL")
        if "settled_at" not in have:
            self.db.execute("ALTER TABLE orders ADD COLUMN settled_at TEXT")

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
                      limit_cents: float, mode: str, config_sha: str, rationale: str,
                      city_day: str, portfolio_day: str) -> None:
        now = now_utc().isoformat()
        self.db.execute(
            """INSERT OR IGNORE INTO orders
               (client_order_id, signal_id, ticker, station, side, contracts,
                limit_price_cents, notional_usd, mode, config_sha, status,
                obs_valid_time, obs_fetch_time, signal_time, city_day, portfolio_day,
                rationale, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,'intent',?,?,?,?,?,?,?,?)""",
            (coid, signal_id, sig.ticker, sig.station, sig.side, contracts, limit_cents,
             contracts * limit_cents / 100.0, mode, config_sha,
             sig.fire_valid_time.isoformat(), sig.fire_fetch_time.isoformat(),
             sig.signal_time.isoformat(), city_day, portfolio_day, rationale, now, now))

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
    def day_notional(self, portfolio_day: str,
                     modes: tuple[str, ...] = ("micro_pilot",)) -> float:
        q = ("SELECT COALESCE(SUM(notional_usd),0) n FROM orders "
             f"WHERE portfolio_day=? AND status!='rejected' AND mode IN "
             f"({','.join('?' * len(modes))})")
        return float(self.db.execute(q, (portfolio_day, *modes)).fetchone()["n"])

    def lifetime_notional(self, modes: tuple[str, ...] = ("micro_pilot",)) -> float:
        q = ("SELECT COALESCE(SUM(notional_usd),0) n FROM orders "
             f"WHERE status!='rejected' AND mode IN ({','.join('?' * len(modes))})")
        return float(self.db.execute(q, modes).fetchone()["n"])

    def city_day_contracts(self, station: str, city_day: str,
                           modes: tuple[str, ...] = ("micro_pilot",)) -> int:
        q = ("SELECT COALESCE(SUM(contracts),0) c FROM orders "
             "WHERE station=? AND city_day=? AND status!='rejected' "
             f"AND mode IN ({','.join('?' * len(modes))})")
        return int(self.db.execute(q, (station, city_day, *modes)).fetchone()["c"])

    # ------------------------------------------------------------ settlements
    def record_settlement(self, ticker: str, realized_pnl_usd: float,
                          modes: tuple[str, ...] = ("micro_pilot", "live")) -> int:
        """Attach a settled outcome to every filled order in this market."""
        cur = self.db.execute(
            "UPDATE orders SET realized_pnl_usd=?, settled_at=?, updated_at=? "
            "WHERE ticker=? AND settled_at IS NULL AND COALESCE(filled_contracts,0) > 0 "
            f"AND mode IN ({','.join('?' * len(modes))})",
            (realized_pnl_usd, now_utc().isoformat(), now_utc().isoformat(), ticker, *modes))
        return cur.rowcount

    def realized_pnl_by_ticker(self, modes: tuple[str, ...] = ("micro_pilot", "live")) -> dict[str, float]:
        """Settled P&L per market. One market can carry several orders; the breaker and
        the tripwire both attribute by market, so they are summed here."""
        out: dict[str, float] = {}
        for r in self.db.execute(
                "SELECT ticker, COALESCE(SUM(realized_pnl_usd),0) p FROM orders "
                "WHERE settled_at IS NOT NULL "
                f"AND mode IN ({','.join('?' * len(modes))}) GROUP BY ticker", modes):
            out[r["ticker"]] = float(r["p"])
        return out

    def filled_orders(self, modes: tuple[str, ...], open_only: bool = False,
                      portfolio_day: str | None = None) -> list[sqlite3.Row]:
        q = ("SELECT * FROM orders WHERE COALESCE(filled_contracts,0) > 0 "
             f"AND mode IN ({','.join('?' * len(modes))})")
        args: list = list(modes)
        if open_only:
            q += " AND settled_at IS NULL"
        if portfolio_day:
            q += " AND portfolio_day=?"
            args.append(portfolio_day)
        return list(self.db.execute(q + " ORDER BY created_at", args))

    def counts_by_status(self, modes: tuple[str, ...],
                         portfolio_day: str | None = None) -> dict[str, int]:
        q = ("SELECT status, COUNT(*) n FROM orders "
             f"WHERE mode IN ({','.join('?' * len(modes))})")
        args: list = list(modes)
        if portfolio_day:
            q += " AND portfolio_day=?"
            args.append(portfolio_day)
        return {r["status"]: int(r["n"]) for r in self.db.execute(q + " GROUP BY status", args)}

    def signal_counts(self, modes: tuple[str, ...], since: dt.datetime | None = None) -> dict:
        q = ("SELECT COUNT(*) n, COALESCE(SUM(tradeable),0) t, COALESCE(SUM(sleeping),0) s "
             f"FROM signals WHERE mode IN ({','.join('?' * len(modes))})")
        args: list = list(modes)
        if since is not None:
            q += " AND fire_valid_time >= ?"
            args.append(utc(since).isoformat())
        r = self.db.execute(q, args).fetchone()
        return {"fires": int(r["n"]), "tradeable": int(r["t"]), "sleeping": int(r["s"])}

    def recent_signals(self, modes: tuple[str, ...], limit: int = 25) -> list[sqlite3.Row]:
        return list(self.db.execute(
            f"SELECT * FROM signals WHERE mode IN ({','.join('?' * len(modes))}) "
            "ORDER BY fire_valid_time DESC LIMIT ?", (*modes, limit)))

    def recent_orders(self, modes: tuple[str, ...], limit: int = 25) -> list[sqlite3.Row]:
        return list(self.db.execute(
            f"SELECT * FROM orders WHERE mode IN ({','.join('?' * len(modes))}) "
            "ORDER BY created_at DESC LIMIT ?", (*modes, limit)))

    def error_counts(self, modes: tuple[str, ...] = ("micro_pilot", "live")) -> tuple[int, int]:
        """(settled fires, of which lost). One market is one fire, however many orders."""
        rows = self.db.execute(
            "SELECT ticker, MIN(realized_pnl_usd) pnl FROM orders "
            "WHERE settled_at IS NOT NULL "
            f"AND mode IN ({','.join('?' * len(modes))}) GROUP BY ticker", modes)
        settled = lost = 0
        for r in rows:
            settled += 1
            if (r["pnl"] or 0) < 0:
                lost += 1
        return settled, lost

    # ------------------------------------------------------------ execution drill
    def drill_seen(self, coid: str) -> bool:
        return self.db.execute("SELECT 1 FROM drill_orders WHERE client_order_id=?",
                               (coid,)).fetchone() is not None

    def record_drill(self, coid: str, ticker: str, contracts: int, price_cents: int,
                     portfolio_day: str, config_sha: str) -> None:
        now = now_utc().isoformat()
        self.db.execute(
            """INSERT OR IGNORE INTO drill_orders
               (client_order_id, ticker, contracts, limit_price_cents, notional_usd,
                portfolio_day, config_sha, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,'intent',?,?)""",
            (coid, ticker, contracts, price_cents, contracts * price_cents / 100.0,
             portfolio_day, config_sha, now, now))

    def update_drill(self, coid: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = now_utc().isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE drill_orders SET {cols} WHERE client_order_id=?",
                        (*[v.isoformat() if isinstance(v, dt.datetime) else v
                           for v in fields.values()], coid))

    def drill_day_usage(self, portfolio_day: str) -> tuple[int, float]:
        row = self.db.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(notional_usd),0) usd FROM drill_orders "
            "WHERE portfolio_day=? AND status!='rejected'", (portfolio_day,)).fetchone()
        return int(row["n"]), float(row["usd"])

    def drill_stats(self, portfolio_day: str | None = None) -> dict:
        """What the drill is for: the shape of the order path under repetition."""
        where, args = "", []
        if portfolio_day:
            where, args = "WHERE portfolio_day=?", [portfolio_day]
        rows = list(self.db.execute(f"SELECT * FROM drill_orders {where}", args))
        def ms(a, b, r):
            if not r[a] or not r[b]:
                return None
            return (dt.datetime.fromisoformat(r[b]) - dt.datetime.fromisoformat(r[a])).total_seconds() * 1000
        acks = sorted(x for x in (ms("sent_time", "ack_time", r) for r in rows) if x is not None)
        cans = sorted(x for x in (ms("cancel_sent_time", "cancel_ack_time", r) for r in rows)
                      if x is not None)
        by_status: dict[str, int] = {}
        by_reject: dict[str, int] = {}
        for r in rows:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
            if r["reject_code"]:
                by_reject[r["reject_code"]] = by_reject.get(r["reject_code"], 0) + 1
        pct = lambda v, q: v[min(len(v) - 1, int(len(v) * q))] if v else None
        return {"orders": len(rows), "by_status": by_status, "by_reject_code": by_reject,
                "filled_contracts": sum(float(r["filled_contracts"] or 0) for r in rows),
                "ack_ms": {"p50": pct(acks, .5), "p90": pct(acks, .9), "max": acks[-1] if acks else None},
                "cancel_ms": {"p50": pct(cans, .5), "p90": pct(cans, .9),
                              "max": cans[-1] if cans else None}}

    # ------------------------------------------------------------ kill switch state
    def kill_switch_level(self) -> str:
        row = self.db.execute("SELECT level FROM kill_switch_state WHERE id=1").fetchone()
        return row["level"] if row else "full"

    def set_kill_switch_level(self, level: str, reason: str) -> None:
        self.db.execute(
            "INSERT INTO kill_switch_state (id, level, reason, updated_at) VALUES (1,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET level=excluded.level, reason=excluded.reason, "
            "updated_at=excluded.updated_at",
            (level, reason, now_utc().isoformat()))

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
