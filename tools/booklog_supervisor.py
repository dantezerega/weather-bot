#!/usr/bin/env python3
"""Keep booklog.py alive, and make its death loud.

booklog.py stops itself when free disk drops below its own floor, and on 2026-08-27 it
did exactly that at 00:09Z and nobody noticed. A logger that dies quietly is worse than
no logger, because the Phase 3 depth gate assumes the data exists.

This supervisor does not modify booklog.py -- it is part of the frozen research record.
It runs it, watches it, and alerts on:
  * process exit (self-stop on low disk, crash, kill)
  * a stall: today's output file stops growing during active hours
  * free disk falling toward booklog's own MIN_FREE_GB floor, before it trips

Alerts go to three places, because the point is not missing one: a JSONL alert log, the
macOS notification centre, and stderr.

    python3 tools/booklog_supervisor.py               # run in the foreground
    nohup python3 tools/booklog_supervisor.py &       # or detached

THIS IS THE LAPTOP'S SUPERVISOR, and it supervises the *research* booklog.py in
~/all_repos/weathertest. On the VPS none of it is needed: `wxbot/booklog.py` is the same
collector with a heartbeat, and `deploy/weathertest-booklog.service` is the supervisor --
`Restart=always` with no start limit, which is strictly more reliable than a Python
process watching another Python process on a laptop with a sleep timer. See DEPLOY.md §4
for moving the collected days across without losing any.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import signal
import subprocess
import sys
import time

RESEARCH = os.path.expanduser("~/all_repos/weathertest")
BOOKLOG = os.path.join(RESEARCH, "booklog.py")
OUTDIR = os.path.join(RESEARCH, "booklog")
ALERTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "logs", "alerts.jsonl")

CHECK_S = 60                 # supervisor tick
STALL_MIN = 12               # no output growth for this long, during active hours = stall
DISK_WARN_GB = 2.0           # booklog's own floor is 0.5GB; warn well before it trips
RESTART_BACKOFF = (5, 30, 120, 300, 600)   # seconds, then steady at the last value


def alert(kind: str, msg: str, **fields) -> None:
    rec = {"t": dt.datetime.now(dt.UTC).isoformat(), "component": "booklog",
           "kind": kind, "message": msg, **fields}
    os.makedirs(os.path.dirname(ALERTS), exist_ok=True)
    with open(ALERTS, "a") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    print(f"ALERT [{kind}] {msg}", file=sys.stderr, flush=True)
    try:
        subprocess.run(["osascript", "-e",
                        f'display notification {json.dumps(msg)} with title "booklog {kind}"'],
                       capture_output=True, timeout=10)
    except Exception:                                    # noqa: BLE001 - alerting is best effort
        pass


def today_path() -> str:
    return os.path.join(OUTDIR, f"{dt.datetime.now(dt.UTC):%Y-%m-%d}.jsonl.gz")


def active_hours() -> bool:
    """booklog sleeps 03:00-13:00Z; do not call that quiet window a stall."""
    h = dt.datetime.now(dt.UTC).hour
    return h >= 13 or h < 3


def spawn() -> subprocess.Popen:
    log = open(os.path.join(RESEARCH, "booklog.out"), "a")
    return subprocess.Popen([sys.executable, "-u", BOOKLOG], cwd=RESEARCH,
                            stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)


def main() -> int:
    if not os.path.exists(BOOKLOG):
        alert("missing", f"{BOOKLOG} not found")
        return 2

    proc = spawn()
    alert("started", f"booklog started pid={proc.pid}", pid=proc.pid)
    restarts = 0
    last_size, last_growth = -1, time.time()
    warned_disk = False

    def shutdown(*_a) -> None:
        alert("supervisor_stop", "supervisor received a signal; stopping booklog")
        proc.terminate()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    while True:
        time.sleep(CHECK_S)
        free_gb = shutil.disk_usage(OUTDIR).free / 1e9

        if free_gb < DISK_WARN_GB and not warned_disk:
            alert("disk_low", f"{free_gb:.2f}GB free; booklog self-stops below 0.5GB",
                  free_gb=round(free_gb, 2))
            warned_disk = True
        elif free_gb >= DISK_WARN_GB * 1.5:
            warned_disk = False

        rc = proc.poll()
        if rc is not None:
            delay = RESTART_BACKOFF[min(restarts, len(RESTART_BACKOFF) - 1)]
            alert("died", f"booklog exited rc={rc} ({free_gb:.2f}GB free); "
                          f"restarting in {delay}s", rc=rc, free_gb=round(free_gb, 2),
                  restarts=restarts)
            time.sleep(delay)
            proc = spawn()
            restarts += 1
            last_size, last_growth = -1, time.time()
            alert("restarted", f"booklog restarted pid={proc.pid}", pid=proc.pid,
                  restarts=restarts)
            continue

        size = os.path.getsize(today_path()) if os.path.exists(today_path()) else 0
        if size > last_size:
            last_size, last_growth = size, time.time()
        elif active_hours() and time.time() - last_growth > STALL_MIN * 60:
            alert("stalled", f"no output growth for {STALL_MIN}m during active hours; "
                             f"killing pid={proc.pid} to force a restart",
                  pid=proc.pid, bytes=size)
            proc.terminate()
            last_growth = time.time()


if __name__ == "__main__":
    raise SystemExit(main())
