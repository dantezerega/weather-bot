"""The booklogger died silently once and nobody noticed for nine hours.

These tests are about that: not whether it collects, but whether a stopped collector is
distinguishable from a running one, and whether the deliberate 03:00-13:00Z quiet window
is distinguishable from a stall. Getting that wrong in either direction is expensive --
a false stall alert trains the operator to ignore alerts, and a missed one costs days off
a fourteen-day deadline that cannot be compressed.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import gzip
import json
import os

import pytest

from wxbot.status import BOOKLOG_DAYS_REQUIRED, booklog_dir, booklog_health, booklog_quiet_now

ACTIVE = dt.datetime(2026, 8, 27, 18, 0, tzinfo=dt.UTC)     # inside collecting hours
QUIET = dt.datetime(2026, 8, 27, 6, 0, tzinfo=dt.UTC)       # inside the quiet window


@pytest.fixture
def bl_cfg(cfg, tmp_path):
    out = tmp_path / "booklog"
    out.mkdir()
    return dataclasses.replace(cfg, raw={**cfg.raw,
                                         "booklog": {"out_dir": str(out),
                                                     "stall_seconds": 720}})


def write_day(cfg, when: dt.datetime, records: int = 3, age_s: float = 0.0) -> str:
    out = booklog_dir(cfg)
    path = os.path.join(out, f"{when:%Y-%m-%d}.jsonl.gz")
    with gzip.open(path, "at") as f:
        for i in range(records):
            f.write(json.dumps({"t": int(when.timestamp()), "k": f"T{i}"}) + "\n")
    if age_s:
        t = when.timestamp() - age_s
        os.utime(path, (t, t))
    return path


# ------------------------------------------------------------------ the window

def test_quiet_window_is_the_documented_one():
    for h in range(24):
        t = dt.datetime(2026, 8, 27, h, tzinfo=dt.UTC)
        assert booklog_quiet_now(t) == (3 <= h < 13)


def test_quiet_window_is_not_a_stall(bl_cfg):
    write_day(bl_cfg, QUIET, age_s=6 * 3600)
    h = booklog_health(bl_cfg, as_of=QUIET)
    assert h["status"] == "sleeping" and h["quiet_window"] is True


def test_no_file_during_the_quiet_window_is_not_an_alarm(bl_cfg):
    assert booklog_health(bl_cfg, as_of=QUIET)["status"] == "sleeping"


# ------------------------------------------------------------------ death

def test_no_file_during_active_hours_is_down(bl_cfg):
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["status"] == "down" and "no file for today" in h["detail"]


def test_a_file_that_stopped_growing_reads_stale(bl_cfg):
    write_day(bl_cfg, ACTIVE, age_s=45 * 60)
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["status"] == "stale" and "45 min" in h["detail"]


def test_a_growing_file_reads_healthy(bl_cfg):
    write_day(bl_cfg, ACTIVE, age_s=60)
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["status"] == "healthy" and h["seconds_since_write"] <= 120


def test_the_stall_threshold_is_the_configured_one(bl_cfg):
    tight = dataclasses.replace(bl_cfg, raw={**bl_cfg.raw,
                                             "booklog": {**bl_cfg.get("booklog"),
                                                         "stall_seconds": 60}})
    write_day(tight, ACTIVE, age_s=300)
    assert booklog_health(tight, as_of=ACTIVE)["status"] == "stale"


def test_a_missing_directory_is_down(cfg, tmp_path):
    gone = dataclasses.replace(cfg, raw={**cfg.raw,
                                         "booklog": {"out_dir": str(tmp_path / "nope")}})
    h = booklog_health(gone, as_of=ACTIVE)
    assert h["status"] == "down" and "does not exist" in h["detail"]


# ------------------------------------------------------------------ heartbeat

def test_a_heartbeat_is_preferred_over_a_stale_mtime(bl_cfg):
    """gzip buffers, so an mtime can lag a working collector. A heartbeat is written when
    a sweep *completes*, which is the thing we actually want to know."""
    write_day(bl_cfg, ACTIVE, age_s=40 * 60)
    hb = os.path.join(booklog_dir(bl_cfg), "heartbeat.json")
    with open(hb, "w") as f:
        json.dump({"t": (ACTIVE - dt.timedelta(seconds=30)).isoformat(),
                   "status": "collecting", "sweeps": 400, "books_written": 240}, f)
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["status"] == "healthy"
    assert h["heartbeat"]["books_written"] == 240


def test_an_old_heartbeat_does_not_rescue_a_dead_collector(bl_cfg):
    write_day(bl_cfg, ACTIVE, age_s=40 * 60)
    hb = os.path.join(booklog_dir(bl_cfg), "heartbeat.json")
    with open(hb, "w") as f:
        json.dump({"t": (ACTIVE - dt.timedelta(hours=3)).isoformat(),
                   "status": "collecting"}, f)
    assert booklog_health(bl_cfg, as_of=ACTIVE)["status"] == "stale"


def test_a_corrupt_heartbeat_is_ignored_not_fatal(bl_cfg):
    write_day(bl_cfg, ACTIVE, age_s=30)
    with open(os.path.join(booklog_dir(bl_cfg), "heartbeat.json"), "w") as f:
        f.write("{not json")
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["status"] == "healthy" and h["heartbeat"] is None


# ------------------------------------------------------------------ the depth gate

def test_days_collected_counts_the_dataset_against_the_gate(bl_cfg):
    for d in range(5):
        write_day(bl_cfg, ACTIVE - dt.timedelta(days=d), age_s=30)
    h = booklog_health(bl_cfg, as_of=ACTIVE)
    assert h["days_collected"] == 5
    assert h["days_required"] == BOOKLOG_DAYS_REQUIRED == 14
    assert h["days_remaining"] == 9


def test_the_env_override_wins_so_the_vps_needs_no_config_edit(bl_cfg, tmp_path,
                                                              monkeypatch):
    other = tmp_path / "volume" / "booklog"
    other.mkdir(parents=True)
    monkeypatch.setenv("WX_BOOKLOG_DIR", str(other))
    assert booklog_dir(bl_cfg) == str(other)


# ------------------------------------------------------------------ the collector

def test_collector_writes_a_heartbeat_and_stops_on_a_signal(tmp_path, monkeypatch):
    """One iteration inside the quiet window: no network, but the heartbeat must appear,
    because that is what the health check will look for after a restart at 04:00Z."""
    from wxbot import booklog as bl
    monkeypatch.setattr(bl, "quiet_now", lambda _now: True)
    out = str(tmp_path / "bl")
    assert bl.run(out, ["KXHIGHNY"], {"NYC"}, iterations=1) == 0
    with open(os.path.join(out, "heartbeat.json")) as f:
        hb = json.load(f)
    assert hb["status"] in ("quiet", "stopped") and hb["pid"] == os.getpid()


def test_collector_reports_a_nonzero_exit_when_disk_forces_a_stop(tmp_path, monkeypatch):
    """It used to stop itself quietly. A service manager can only restart or alert on
    something it is told about, so the self-stop exits non-zero now."""
    import shutil
    from wxbot import booklog as bl
    monkeypatch.setattr(bl.shutil, "disk_usage",
                        lambda _p: shutil._ntuple_diskusage(100, 99, int(0.1e9)))
    out = str(tmp_path / "bl")
    assert bl.run(out, ["KXHIGHNY"], {"NYC"}, iterations=1) == 1
    with open(os.path.join(out, "heartbeat.json")) as f:
        assert json.load(f)["status"] == "stopped_low_disk"
