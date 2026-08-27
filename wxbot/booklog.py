#!/usr/bin/env python3
"""Order-book logger. Ported from ~/all_repos/weathertest/booklog.py, unchanged in what
it records and changed only in how loudly it fails.

Why it exists: the backtest inferred fillable size from executed trades, which is a floor
on liquidity, not the book. This records the resting book so the depth assumption can be
checked against reality. HANDOFF.md §10.1 -- "if 50 contracts were not at the touch, the
strategy does not work at any size" -- is answered by this dataset and nothing else, and
it needs fourteen days of wall clock that cannot be compressed.

What is identical to the research script, deliberately: the sweep period (30s), the eight
book levels, the six workers, the 03:00-13:00Z quiet window, the twenty series, the
sixteen ASOS networks, the record shapes, the one-gzipped-JSONL-file-per-UTC-day layout,
and the disk floor at which it stops itself. A file written by this logger and one written
by the research script are the same dataset.

What is new, because it died silently once and nobody noticed for nine hours:

  * a heartbeat (`heartbeat.json` beside the data) rewritten every sweep, so "is it
    collecting?" is answerable without parsing gzip
  * structured JSONL run logs alongside the bot's
  * a non-zero exit on the self-stop, so a service manager restarts it or reports it
  * SIGTERM handled, so a restart does not truncate a gzip member

Run it directly, or as `python3 run.py booklog`. Under systemd it needs no supervisor:
`Restart=always` is the supervisor.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import shutil
import signal
import sys
import time
import urllib.parse
import urllib.request

from .feeds.iem import STATION_NETWORK

B = "https://api.elections.kalshi.com/trade-api/v2"
CURRENTS = "https://mesonet.agron.iastate.edu/api/1/currents.json"
LEVELS = 8
PERIOD = 30
WORKERS = 6
MIN_FREE_GB = 0.5
QUIET_START_H, QUIET_END_H = 3, 13        # UTC; markets are shut and books are empty
UA = "book-logger/1.0 (research)"

_STOP = False


def _stop(*_a) -> None:
    global _STOP
    _STOP = True


def j(url: str, timeout: int = 25):
    try:
        r = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(r, timeout=timeout) as f:
            return json.load(f)
    except Exception:                                             # noqa: BLE001
        return None


def open_markets(series: list[str]) -> list[str]:
    out: list[str] = []
    for s in series:
        d = j(f"{B}/markets?" + urllib.parse.urlencode(
            {"series_ticker": s, "status": "open", "limit": 200}))
        if d:
            out += [m["ticker"] for m in d.get("markets", [])]
        time.sleep(0.08)
    return out


def sweep(tickers: list[str], nets: list[str], stations: set[str], fh) -> tuple[int, int]:
    """Concurrent: arrival timing is the whole nowcast, so the sweep must finish inside
    its own period or transitions get smeared across sweeps."""
    ts = int(dt.datetime.now(dt.UTC).timestamp())

    def one_book(tk):
        d = j(f"{B}/markets/{tk}/orderbook")
        if not d:
            return None
        ob = d.get("orderbook_fp") or {}
        return {"t": ts, "k": tk,
                "y": [[float(p), float(q)] for p, q in (ob.get("yes_dollars") or [])[-LEVELS:]],
                "n": [[float(p), float(q)] for p, q in (ob.get("no_dollars") or [])[-LEVELS:]]}

    def one_net(net):
        d = j(f"{CURRENTS}?network={urllib.parse.quote(net)}")
        if not d:
            return []
        return [{"t": ts, "m": x["station"], "v": x["utc_valid"], "f": x.get("tmpf")}
                for x in d.get("data", [])
                if x.get("station") in stations and x.get("utc_valid")]

    books = obs = 0
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        for rec in ex.map(one_book, tickers):
            if rec:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                books += 1
        for recs in ex.map(one_net, nets):
            for r in recs:
                fh.write(json.dumps(r, separators=(",", ":")) + "\n")
                obs += 1
    return books, obs


def write_heartbeat(out: str, **fields) -> None:
    """Atomic, beside the data. The health check reads this before it reads mtimes: a
    file can be growing because gzip flushed a buffer, but a heartbeat means a sweep
    completed and says how much of it succeeded."""
    path = os.path.join(out, "heartbeat.json")
    tmp = path + ".tmp"
    rec = {"t": dt.datetime.now(dt.UTC).isoformat(), "pid": os.getpid(), **fields}
    try:
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, path)
    except OSError:
        pass


def quiet_now(now: dt.datetime) -> bool:
    return QUIET_START_H <= now.hour < QUIET_END_H


def run(out_dir: str, series: list[str], stations: set[str], log=None,
        iterations: int | None = None, notifier=None) -> int:
    """Returns a process exit code: 0 on a clean stop, 1 on the low-disk self-stop.

    `notifier` is optional and, if present, is used only for the three things worth
    interrupting somebody over: it started, it stopped itself on disk, and a sweep came
    back with no books at all. Routine progress is the heartbeat's job -- a Discord
    message every thirty seconds is a muted channel by lunchtime.
    """
    os.makedirs(out_dir, exist_ok=True)
    nets = sorted({STATION_NETWORK[s] for s in stations if s in STATION_NETWORK})
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    def note(msg: str, **f):
        print(f"[{dt.datetime.now(dt.UTC):%m-%d %H:%M}Z] {msg}", flush=True)
        if log:
            log.note(f"booklog: {msg}", component="booklog", **f)

    def alert(title: str, body: str, colour_name: str = "red", **fields):
        if notifier is None:
            return
        from .notify import BLUE, RED, YELLOW, DiscordPayload
        colour = {"red": RED, "yellow": YELLOW, "blue": BLUE}[colour_name]
        notifier.send(DiscordPayload(
            title, body, colour,
            tuple({"name": k, "value": str(v)} for k, v in fields.items())))

    note(f"start out={out_dir} series={len(series)} networks={len(nets)} "
         f"stations={len(stations)} period={PERIOD}s")
    existing = len([f for f in os.listdir(out_dir) if f.endswith(".jsonl.gz")]) \
        if os.path.isdir(out_dir) else 0
    alert("booklog started", f"Collecting {len(series)} series across {len(stations)} "
                             f"stations, every {PERIOD}s.", "blue",
          days_collected=f"{existing} / 14", directory=out_dir)
    tickers: list[str] = []
    refreshed = 0.0
    sweeps = 0
    no_book_alerted = False
    while not _STOP and (iterations is None or sweeps < iterations):
        now = dt.datetime.now(dt.UTC)
        free_gb = shutil.disk_usage(out_dir).free / 1e9
        if free_gb < MIN_FREE_GB:
            note(f"disk below {MIN_FREE_GB}GB free ({free_gb:.2f}GB) -- stopping",
                 free_gb=round(free_gb, 2), kind="disk_stop")
            write_heartbeat(out_dir, status="stopped_low_disk", free_gb=round(free_gb, 2))
            alert("BOOKLOG STOPPED — low disk",
                  f"Free space fell below {MIN_FREE_GB}GB. Collection has stopped.\n"
                  f"This is exactly how it died silently on 2026-08-27. The service "
                  f"restarts it, but it will stop again until disk is freed.",
                  free_gb=round(free_gb, 2), sweeps=sweeps, dir=out_dir)
            notifier and notifier.flush(5)
            return 1
        if quiet_now(now):
            write_heartbeat(out_dir, status="quiet", sweeps=sweeps,
                            free_gb=round(free_gb, 2), markets=len(tickers))
            if iterations is not None:
                sweeps += 1
                continue
            time.sleep(60)
            continue
        if time.time() - refreshed > 3600 or not tickers:
            tickers = open_markets(series)
            refreshed = time.time()
            note(f"tracking {len(tickers)} markets", markets=len(tickers))
        path = os.path.join(out_dir, f"{now:%Y-%m-%d}.jsonl.gz")
        t0 = time.time()
        with gzip.open(path, "at") as fh:
            books, obs = sweep(tickers, nets, stations, fh)
        el = time.time() - t0
        sweeps += 1
        size = os.path.getsize(path)
        write_heartbeat(out_dir, status="collecting", sweeps=sweeps, markets=len(tickers),
                        books_written=books, obs_written=obs, sweep_seconds=round(el, 1),
                        today_bytes=size, free_gb=round(free_gb, 2), file=path)
        note(f"swept {books}/{len(tickers)} books + {obs} obs in {el:.0f}s "
             f"({size / 1e6:.1f}MB today, {free_gb:.1f}GB free)",
             books=books, obs=obs, seconds=round(el, 1), bytes=size)
        if books == 0 and tickers:
            note("WARNING: no book fetched this sweep -- Kalshi unreachable or rate limited",
                 kind="no_books")
            if not no_book_alerted:
                no_book_alerted = True
                alert("BOOKLOG — no books this sweep",
                      "Every orderbook request came back empty. Kalshi unreachable or "
                      "rate limiting. The file is still being written, so a freshness "
                      "check alone would not catch this.",
                      "yellow", markets=len(tickers), sweeps=sweeps)
        elif books:
            no_book_alerted = False
        if iterations is None or sweeps < iterations:
            time.sleep(max(5, PERIOD - el))
    write_heartbeat(out_dir, status="stopped", sweeps=sweeps)
    note("stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    from . import config as cfgmod
    from .notify import from_config as build_notifier
    from .oplog import OpLog
    from .status import booklog_dir
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg_path = "config.yaml"
    if "--config" in argv:
        cfg_path = argv[argv.index("--config") + 1]
    cfg = cfgmod.load(cfg_path)
    out = booklog_dir(cfg)
    stations = {sta for sta, _tz in cfg.cities.values()}
    log = OpLog(cfg.get("storage", "log_dir", default="logs"), echo=False)
    return run(out, list(cfg.cities), stations, log, notifier=build_notifier(cfg, log))


if __name__ == "__main__":
    raise SystemExit(main())
