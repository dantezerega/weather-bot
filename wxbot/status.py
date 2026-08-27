"""Health and status. What is actually working, said in fields rather than in prose.

Three consumers, one implementation:

  run.py status        the CLI
  /health, /api/status the dashboard's endpoints
  logs                 the trading loop writes a snapshot after every sweep

The snapshot is written to `state/status.json` atomically after each sweep, so the
dashboard and the health check can run as separate processes -- or on a separate systemd
unit -- without reaching into the trading process. A snapshot that stops being rewritten
is itself the alarm: `trader.status` goes `stale` on its own age.

Every component reports one of:
    healthy    doing its job, recently
    degraded   working, but something is wrong (errors, partial coverage)
    stale      no fresh data inside its own freshness budget
    sleeping   deliberately idle (booklog's 03:00-13:00Z quiet window)
    down       not running / last attempt failed
    unknown    never observed this process lifetime
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import shutil
import time

from . import arming
from .util import now_utc

HEALTHY, DEGRADED, STALE, SLEEPING, DOWN, UNKNOWN = (
    "healthy", "degraded", "stale", "sleeping", "down", "unknown")

RANK = {HEALTHY: 0, SLEEPING: 0, UNKNOWN: 1, DEGRADED: 2, STALE: 3, DOWN: 4}
BOOKLOG_DAYS_REQUIRED = 14      # HANDOFF.md §10.1: the depth gate needs two weeks


def worst(*states: str) -> str:
    return max(states, key=lambda s: RANK.get(s, 1))


def _age(t: dt.datetime | None) -> float | None:
    return None if t is None else (now_utc() - t).total_seconds()


def _iso(t: dt.datetime | None) -> str | None:
    return None if t is None else t.isoformat()


# ---------------------------------------------------------------- booklog

def booklog_dir(cfg) -> str:
    """Where the order-book dataset lives. Env wins so the VPS can point at a volume
    without editing the hashed config."""
    d = os.environ.get("WX_BOOKLOG_DIR") or cfg.get(
        "booklog", "out_dir", default="~/all_repos/weathertest/booklog")
    return os.path.abspath(os.path.expanduser(d))


def booklog_quiet_now(as_of: dt.datetime | None = None) -> bool:
    """booklog sleeps 03:00-13:00Z by design. Do not call that a stall."""
    h = (as_of or now_utc()).hour
    return 3 <= h < 13


def booklog_health(cfg, as_of: dt.datetime | None = None) -> dict:
    """Is the order-book dataset still accruing?

    This is the check HANDOFF.md §12 asks for, in code. It works whether booklog writes a
    heartbeat (the ported logger) or not (the frozen research script), because the
    fallback is the thing that actually matters: is today's file getting bigger?
    """
    as_of = as_of or now_utc()
    out = booklog_dir(cfg)
    stall_s = float(cfg.get("booklog", "stall_seconds", default=12 * 60))
    quiet = booklog_quiet_now(as_of)
    files = sorted(glob.glob(os.path.join(out, "*.jsonl.gz")))
    today = os.path.join(out, f"{as_of:%Y-%m-%d}.jsonl.gz")

    hb_path = os.path.join(out, "heartbeat.json")
    heartbeat = None
    if os.path.exists(hb_path):
        try:
            with open(hb_path) as f:
                heartbeat = json.load(f)
        except (OSError, ValueError):
            heartbeat = None

    size = os.path.getsize(today) if os.path.exists(today) else 0
    mtime = os.path.getmtime(today) if os.path.exists(today) else None
    last_write = (dt.datetime.fromtimestamp(mtime, dt.UTC) if mtime else None)
    if heartbeat and heartbeat.get("t"):
        try:
            hb_t = dt.datetime.fromisoformat(heartbeat["t"])
            last_write = max(last_write, hb_t) if last_write else hb_t
        except ValueError:
            pass
    age = None if last_write is None else (as_of - last_write).total_seconds()

    if not os.path.isdir(out):
        state, detail = DOWN, f"output directory {out} does not exist"
    elif last_write is None:
        state, detail = (SLEEPING if quiet else DOWN), "no file for today yet"
    elif quiet:
        state, detail = SLEEPING, "quiet window 03:00-13:00Z"
    elif age is not None and age > stall_s:
        state, detail = STALE, f"no growth for {age / 60:.0f} min during active hours"
    else:
        state, detail = HEALTHY, f"last write {age / 60:.1f} min ago"

    free_gb = shutil.disk_usage(out).free / 1e9 if os.path.isdir(out) else None
    if state == HEALTHY and free_gb is not None and free_gb < 2.0:
        state, detail = DEGRADED, f"{detail}; only {free_gb:.1f}GB free (booklog self-stops at 0.5GB)"

    return {
        "status": state, "detail": detail, "dir": out,
        "days_collected": len(files), "days_required": BOOKLOG_DAYS_REQUIRED,
        "days_remaining": max(0, BOOKLOG_DAYS_REQUIRED - len(files)),
        "today_bytes": size, "last_write": _iso(last_write),
        "seconds_since_write": None if age is None else round(age),
        "quiet_window": quiet, "free_gb": None if free_gb is None else round(free_gb, 2),
        "heartbeat": heartbeat,
    }


# ---------------------------------------------------------------- the board

def risk_block(cfg, mode: str, store=None) -> dict:
    """The limits in force and how much of each is left.

    Readable without a running trader, so `run.py status` on a cold machine still shows
    what the risk layer *would* enforce -- an operator asking "what are the caps" should
    not have to start the bot to find out.
    """
    r = cfg.risk
    is_halted, halt_reason = arming.halted(cfg)
    day = cfg.portfolio_day(now_utc())
    micro = mode == "micro_pilot"
    block: dict = {
        "halted": is_halted, "halt_reason": halt_reason or None,
        "per_signal_contracts": (r.micro_pilot_per_fire_contracts if micro
                                 else r.per_fire_contracts),
        "per_city_day_contracts": r.per_city_day_contracts,
        "daily_notional_cap_usd": (r.micro_pilot_total_notional_usd if micro
                                   else r.per_day_notional_usd),
        "daily_loss_breaker_usd": r.daily_loss_breaker_usd,
        "daily_loss_breaker_degraded_usd": r.daily_loss_breaker_degraded_usd,
        "stale_signal_seconds": r.max_signal_age_s,
        "kill_switch_level": "unknown",
        "portfolio_day": day,
        "notional_used_usd": None, "notional_remaining_usd": None,
        "settled_fires": None, "error_fires": None, "error_rate": None,
    }
    if store is not None:
        from .execution import journal_modes
        modes = journal_modes(mode)
        spent = store.day_notional(day, modes)
        cap = block["daily_notional_cap_usd"]
        block["notional_used_usd"] = round(spent, 2)
        block["notional_remaining_usd"] = (None if cap is None
                                           else round(max(0.0, cap - spent), 2))
        block["kill_switch_level"] = store.kill_switch_level()
        settled, lost = store.error_counts(modes)
        block["settled_fires"] = settled
        block["error_fires"] = lost
        block["error_rate"] = round(lost / settled, 4) if settled else None
    return block


class StatusBoard:
    """Mutable status, owned by whatever is running the loop.

    Deliberately dumb: counters and timestamps, no derived state stored. Everything a
    reader wants is computed in `snapshot()` so a stale board reports as stale rather than
    reporting the last good verdict it happened to have cached.
    """

    def __init__(self, cfg, mode: str, store=None, executor=None) -> None:
        self.cfg = cfg
        self.mode = mode
        self.store = store
        self.executor = executor
        self.started = now_utc()
        self.started_monotonic = time.monotonic()

        self.last_sweep: dt.datetime | None = None
        self.last_sweep_error: str | None = None
        self.sweeps = 0
        self.sweep_errors = 0

        self.last_obs_valid: dt.datetime | None = None
        self.last_obs_fetch: dt.datetime | None = None
        self.obs_count = 0
        self.stations_seen: set[str] = set()
        self.station_obs: dict[str, dict] = {}
        """Latest reading per station, for the operator view. Display only -- the rule
        reads the ObsWindow, never this."""
        self.feed_name = "?"
        self.feed_error: str | None = None
        self.replay = False
        """Set by demo-replay. The observations in a replayed snapshot are archived and
        days old by construction, so freshness is not a verdict that can be reached about
        them -- reporting `stale` there would be a false alarm, and quietly reporting
        `healthy` would be a false all-clear."""

        self.last_kalshi_ok: dt.datetime | None = None
        self.last_kalshi_error: str | None = None
        self.last_kalshi_error_at: dt.datetime | None = None
        self.kalshi_errors = 0
        self.markets_tracked = 0
        self.last_market_update: dt.datetime | None = None

        self.signals_total = 0
        self.signals_tradeable = 0
        self.orders_simulated = 0
        self.orders_rejected = 0
        self.risk_refusals = 0
        self.errors_total = 0

        self.last_signal: dict | None = None
        self.last_order: dict | None = None
        self.recent: list[dict] = []          # newest-first ring of notable events

    # ------------------------------------------------------------ recording
    def note_event(self, kind: str, summary: str, **fields) -> None:
        self.recent.insert(0, {"t": now_utc().isoformat(), "kind": kind,
                               "summary": summary, **fields})
        del self.recent[40:]

    def kalshi_ok(self) -> None:
        self.last_kalshi_ok = now_utc()

    def kalshi_failed(self, err: str) -> None:
        self.kalshi_errors += 1
        self.errors_total += 1
        self.last_kalshi_error = err[:300]
        self.last_kalshi_error_at = now_utc()

    def note_obs(self, station: str, tmpf: float, valid_time: dt.datetime,
                 source: str) -> None:
        prev = self.station_obs.get(station)
        if prev and prev["valid_time"] >= valid_time.isoformat():
            return
        self.station_obs[station] = {"station": station, "tmpf": tmpf, "source": source,
                                     "valid_time": valid_time.isoformat()}

    def feed_ok(self, obs_added: int, stations: set[str], latest_valid: dt.datetime | None,
                latest_fetch: dt.datetime | None) -> None:
        self.obs_count += obs_added
        self.stations_seen |= stations
        self.feed_error = None
        if latest_valid and (self.last_obs_valid is None or latest_valid > self.last_obs_valid):
            self.last_obs_valid = latest_valid
        if latest_fetch and (self.last_obs_fetch is None or latest_fetch > self.last_obs_fetch):
            self.last_obs_fetch = latest_fetch

    def feed_failed(self, err: str) -> None:
        self.feed_error = err[:300]
        self.errors_total += 1

    # ------------------------------------------------------------ health
    def _feed_status(self) -> tuple[str, str]:
        if self.replay:
            return UNKNOWN, (f"replay snapshot: observations are archived "
                             f"({_iso(self.last_obs_valid)}), so freshness does not apply")
        budget = float(self.cfg.get("health", "obs_max_age_s", default=3 * 3600))
        age = _age(self.last_obs_valid)
        if age is None:
            return (UNKNOWN, "no observation received yet") if self.feed_error is None \
                else (DOWN, f"feed error: {self.feed_error}")
        want = len({sta for sta, _tz in self.cfg.cities.values()})
        if age > budget:
            return STALE, (f"newest observation is {age / 60:.0f} min old "
                           f"(budget {budget / 60:.0f} min)")
        if self.feed_error:
            return DEGRADED, f"last poll failed: {self.feed_error}"
        if len(self.stations_seen) < want:
            return DEGRADED, (f"{len(self.stations_seen)}/{want} stations reporting; "
                              f"newest observation {age / 60:.0f} min old")
        return HEALTHY, f"{len(self.stations_seen)}/{want} stations, newest {age / 60:.0f} min old"

    def _kalshi_status(self) -> tuple[str, str]:
        budget = float(self.cfg.get("health", "kalshi_max_age_s", default=600))
        age = _age(self.last_kalshi_ok)
        if age is None:
            return (DOWN, f"no successful request; last error: {self.last_kalshi_error}") \
                if self.last_kalshi_error else (UNKNOWN, "no request made yet")
        if age > budget:
            return STALE, f"last successful request {age / 60:.0f} min ago"
        err_age = _age(self.last_kalshi_error_at)
        if err_age is not None and err_age < budget:
            return DEGRADED, f"recent error: {self.last_kalshi_error}"
        return HEALTHY, f"last successful request {age:.0f}s ago, {self.markets_tracked} markets"

    def _engine_status(self) -> tuple[str, str]:
        period = float(self.cfg.get("feeds", "poll_interval_s", default=30))
        age = _age(self.last_sweep)
        if age is None:
            return UNKNOWN, "no sweep completed yet"
        if age > max(5 * period, 300):
            return STALE, f"last sweep {age:.0f}s ago (period {period:.0f}s)"
        if self.last_sweep_error:
            return DEGRADED, f"last sweep raised: {self.last_sweep_error}"
        return HEALTHY, f"{self.sweeps} sweeps, last {age:.0f}s ago"

    # ------------------------------------------------------------ snapshot
    def risk_block(self) -> dict:
        return risk_block(self.cfg, self.mode, self.store)

    def snapshot(self, include_positions: bool = True) -> dict:
        feed_s, feed_d = self._feed_status()
        kal_s, kal_d = self._kalshi_status()
        eng_s, eng_d = self._engine_status()
        book = booklog_health(self.cfg)
        risk = self.risk_block()

        overall = worst(feed_s, kal_s, eng_s, book["status"])
        if risk["halted"]:
            overall = DOWN

        from . import __version__
        snap = {
            "status": overall,
            "mode": self.mode.upper(),
            "simulated": bool(getattr(self.executor, "simulated", self.cfg.simulated)),
            "executor": getattr(self.executor, "name", "?"),
            "can_place_real_orders": bool(
                getattr(self.executor, "can_place_real_orders", False)),
            "version": __version__,
            "config_sha256": self.cfg.sha256,
            "config_path": self.cfg.path,
            "env_overrides": list(self.cfg.env_overrides),
            "started_at": _iso(self.started),
            "uptime_s": round(time.monotonic() - self.started_monotonic),
            "uptime": _human(time.monotonic() - self.started_monotonic),
            "generated_at": _iso(now_utc()),
            "replay": self.replay,
            "components": {
                "weather_feed": {"status": feed_s, "detail": feed_d, "feed": self.feed_name,
                                 "stations_reporting": len(self.stations_seen),
                                 "observations": self.obs_count,
                                 "last_observation": _iso(self.last_obs_valid),
                                 "last_observation_fetch": _iso(self.last_obs_fetch),
                                 "stations": sorted(self.station_obs.values(),
                                                    key=lambda o: o["station"])},
                "kalshi_api": {"status": kal_s, "detail": kal_d,
                               "last_success": _iso(self.last_kalshi_ok),
                               "last_error": self.last_kalshi_error,
                               "last_error_at": _iso(self.last_kalshi_error_at),
                               "errors": self.kalshi_errors,
                               "markets_tracked": self.markets_tracked,
                               "last_market_update": _iso(self.last_market_update)},
                "signal_engine": {"status": eng_s, "detail": eng_d, "sweeps": self.sweeps,
                                  "sweep_errors": self.sweep_errors,
                                  "last_sweep": _iso(self.last_sweep)},
                "booklog": book,
            },
            "counters": {
                "signals": self.signals_total, "signals_tradeable": self.signals_tradeable,
                "orders": self.orders_simulated, "orders_rejected": self.orders_rejected,
                "risk_refusals": self.risk_refusals, "errors": self.errors_total,
            },
            "risk": risk,
            "last_signal": self.last_signal,
            "last_order": self.last_order,
            "recent": self.recent[:20],
        }
        if include_positions and self.store is not None:
            from .execution import journal_modes
            from .portfolio import pnl_summary
            snap["pnl"] = pnl_summary(self.store, self.cfg, journal_modes(self.mode),
                                      getattr(self, "marks", None))
            snap["counters"]["wins"] = snap["pnl"]["wins"]
            snap["counters"]["losses"] = snap["pnl"]["losses"]
        return snap

    def write(self, path: str) -> str:
        """Atomic: a reader must never see half a snapshot."""
        path = os.path.abspath(os.path.expanduser(path))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(self.snapshot(), f, indent=1, default=str)
        os.replace(tmp, path)
        return path


def _human(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s"


# ---------------------------------------------------------------- offline reader

def status_path(cfg) -> str:
    return os.path.abspath(os.path.expanduser(
        cfg.get("storage", "status_path", default="state/status.json")))


def read_snapshot(cfg) -> dict:
    """The last snapshot the trading loop wrote, plus a verdict on its own freshness.

    The dashboard and the CLI both read this rather than the trading process, so a hung
    trader shows up as a stale snapshot instead of a hung dashboard.
    """
    p = status_path(cfg)
    if not os.path.exists(p):
        from . import __version__
        return {"status": DOWN, "trader": {"status": DOWN, "detail": f"no snapshot at {p}"},
                "mode": (os.environ.get("TRADING_MODE") or cfg.mode).upper(),
                "simulated": cfg.simulated, "can_place_real_orders": False,
                "executor": "-", "version": __version__, "config_sha256": cfg.sha256,
                "components": {"booklog": booklog_health(cfg),
                               "weather_feed": {"status": UNKNOWN, "detail": "trader not running"},
                               "kalshi_api": {"status": UNKNOWN, "detail": "trader not running"},
                               "signal_engine": {"status": UNKNOWN, "detail": "trader not running"}},
                "risk": risk_block(cfg, cfg.mode), "counters": {}, "recent": [],
                "generated_at": _iso(now_utc())}
    try:
        with open(p) as f:
            snap = json.load(f)
    except (OSError, ValueError) as e:                            # noqa: BLE001
        return {"status": DOWN, "trader": {"status": DOWN, "detail": f"unreadable snapshot: {e}"},
                "components": {"booklog": booklog_health(cfg)},
                "generated_at": _iso(now_utc())}

    budget = float(cfg.get("health", "snapshot_max_age_s", default=180))
    age = time.time() - os.path.getmtime(p)
    trader = ({"status": HEALTHY, "detail": f"snapshot {age:.0f}s old"} if age <= budget
              else {"status": STALE,
                    "detail": f"snapshot is {age:.0f}s old (budget {budget:.0f}s): "
                              f"the trading loop is not writing"})
    snap["trader"] = {**trader, "snapshot_age_s": round(age), "path": p}
    # The halt file is read live: it is the emergency stop, and a stale snapshot must not
    # be able to say "clear" after somebody has pulled it.
    is_halted, why = arming.halted(cfg)
    snap.setdefault("risk", {})["halted"] = is_halted
    snap["risk"]["halt_reason"] = why or None
    # booklog is re-read live: it has its own process and must not inherit the trader's age
    snap.setdefault("components", {})["booklog"] = booklog_health(cfg)
    snap["status"] = worst(snap.get("status", UNKNOWN), trader["status"],
                           snap["components"]["booklog"]["status"])
    return snap
