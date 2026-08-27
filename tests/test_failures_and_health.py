"""What the bot does when the world stops answering.

The rule this file encodes: a dependency failing is a *reported* condition, never a
crashed process and never a silent one. A weather feed that returns nothing looks exactly
like calm weather, and a Kalshi endpoint that 500s looks exactly like a market with no
signal, so both have to be turned into a status a human can see.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import urllib.error

import pytest

from wxbot.harness import Harness
from wxbot.kalshi import KalshiError
from wxbot.oplog import OpLog
from wxbot.status import StatusBoard, read_snapshot
from wxbot.store import Store
from wxbot.types import Obs
from wxbot.util import now_utc

STATION = "NYC"
SERIES = "KXHIGHNY"


class FakeClient:
    """Enough Kalshi to drive a sweep, with each endpoint independently breakable."""

    def __init__(self, markets_fail=None, book_fail=None, markets_payload=None):
        self.demo = False
        self.can_trade = False
        self.allow_orders = False
        self.markets_fail = markets_fail
        self.book_fail = book_fail
        self.markets_payload = markets_payload
        self.calls = {"markets": 0, "orderbook": 0, "market": 0}

    def markets(self, series, status="open", limit=200):
        self.calls["markets"] += 1
        if self.markets_fail:
            raise self.markets_fail
        if self.markets_payload is not None:
            return self.markets_payload
        return [{"ticker": f"{series}-26AUG27-B80.5",
                 "title": "Will the high temp in NYC be 80-81°?",
                 "event_ticker": f"{series}-26AUG27", "volume": 9000}]

    def orderbook(self, ticker):
        self.calls["orderbook"] += 1
        if self.book_fail:
            raise self.book_fail
        return {"orderbook_fp": {"yes_dollars": [["0.60", "500"]],
                                 "no_dollars": [["0.35", "500"]]}}

    def market(self, ticker):
        self.calls["market"] += 1
        return {"status": "active"}

    def positions(self, limit=200):
        raise KalshiError(401, "unauthenticated")


class FakeFeed:
    name = "fake"

    def __init__(self, obs=None, fail=None):
        self._obs = obs if obs is not None else []
        self.fail = fail

    def poll_networks(self):
        if self.fail:
            raise self.fail
        return {STATION: list(self._obs)}


def hot_day(as_of, n=12, base=95.0, spacing=dt.timedelta(seconds=1)):
    """Twelve readings well past an 80-81 bucket: the rule fires, cheaply.

    Spaced by seconds rather than minutes so the fire lands inside the frozen 120s
    staleness limit -- the limit itself is exercised by `hot_day(long_ago)`.
    """
    return [Obs(STATION, as_of - spacing * (n - i), as_of - spacing * (n - i),
                base, "iem_metar") for i in range(n)]


@pytest.fixture
def demo_cfg(cfg, tmp_path):
    """Demo mode, one city, private state directory."""
    raw = {**cfg.raw,
           "cities": {SERIES: [STATION, "America/New_York"]},
           "storage": {**cfg.raw["storage"], "status_path": str(tmp_path / "status.json")},
           "booklog": {**cfg.get("booklog", default={}), "out_dir": str(tmp_path / "booklog")},
           "live": {"arm_file": str(tmp_path / "arm.json"),
                    "halt_file": str(tmp_path / "HALT")}}
    return dataclasses.replace(cfg, mode="demo", raw=raw,
                               cities={SERIES: (STATION, "America/New_York")})


def harness(demo_cfg, tmp_path, client=None, feed=None):
    return Harness(demo_cfg,
                   store=Store(str(tmp_path / "j.sqlite3")),
                   oplog=OpLog(str(tmp_path / "logs"), echo=False),
                   client=client or FakeClient(),
                   feed=feed or FakeFeed(hot_day(now_utc())))


# ------------------------------------------------------------------ happy path

def test_demo_sweep_fires_sizes_and_simulates_a_fill(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path)
    fired = h.poll_once()
    assert fired and fired[0].tradeable
    snap = h.board.snapshot()
    assert snap["mode"] == "DEMO" and snap["can_place_real_orders"] is False
    order = snap["last_order"]
    assert order["simulated"] is True and order["status"] == "filled"
    assert order["contracts"] == demo_cfg.risk.per_fire_contracts    # the frozen cap
    assert snap["last_signal"]["risk"]["approved"] is True


def test_demo_journal_records_the_fill_and_the_position(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path)
    h.poll_once()
    rows = h.store.filled_orders(("demo",))
    assert len(rows) == 1 and rows[0]["mode"] == "demo"
    assert h.store.day_notional(demo_cfg.portfolio_day(now_utc()), ("demo",)) > 0
    assert h.store.filled_orders(("micro_pilot", "live")) == []


# ------------------------------------------------------------------ Kalshi down

@pytest.mark.parametrize("err", [
    KalshiError(503, "service unavailable"),
    urllib.error.URLError("connection refused"),
    TimeoutError("timed out"),
    OSError("network is unreachable"),
])
def test_kalshi_unavailable_is_reported_not_raised(demo_cfg, tmp_path, err):
    h = harness(demo_cfg, tmp_path, client=FakeClient(markets_fail=err))
    h.poll_once()                                   # must not raise
    comp = h.board.snapshot()["components"]["kalshi_api"]
    assert comp["status"] in ("down", "degraded", "stale")
    assert comp["errors"] >= 1


def test_orderbook_failure_skips_the_market_and_keeps_sweeping(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path, client=FakeClient(book_fail=KalshiError(500, "boom")))
    assert h.poll_once() == []
    assert h.board.snapshot()["components"]["kalshi_api"]["errors"] >= 1
    assert h.board.sweeps == 1                      # the loop still completed


def test_malformed_market_payload_does_not_crash_the_sweep(demo_cfg, tmp_path):
    junk = [{"ticker": "X"},                                    # no title
            {"title": "80-81°"},                                # no ticker
            {"ticker": "Y-26AUG27-B80.5", "title": "not a strike at all"}]
    h = harness(demo_cfg, tmp_path, client=FakeClient(markets_payload=junk))
    assert h.poll_once() == []
    assert h.board.snapshot()["components"]["signal_engine"]["status"] == "healthy"


# ------------------------------------------------------------------ feed down

@pytest.mark.parametrize("err", [urllib.error.URLError("no route"), TimeoutError("slow"),
                                 ValueError("Expecting value: line 1 column 1")])
def test_weather_feed_failure_is_reported_not_raised(demo_cfg, tmp_path, err):
    h = harness(demo_cfg, tmp_path, feed=FakeFeed(fail=err))
    h.poll_once()
    comp = h.board.snapshot()["components"]["weather_feed"]
    assert comp["status"] in ("down", "degraded", "unknown")
    assert comp["stations_reporting"] == 0


def test_empty_feed_is_not_mistaken_for_calm_weather(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path, feed=FakeFeed(obs=[]))
    h.poll_once()
    assert h.board.snapshot()["components"]["weather_feed"]["status"] == "unknown"


def test_stale_observations_report_stale(demo_cfg, tmp_path):
    old = now_utc() - dt.timedelta(hours=9)
    h = harness(demo_cfg, tmp_path, feed=FakeFeed(hot_day(old)))
    h.poll_once()
    comp = h.board.snapshot()["components"]["weather_feed"]
    assert comp["status"] == "stale" and "old" in comp["detail"]


def test_a_stale_feed_cannot_produce_a_fresh_signal(demo_cfg, tmp_path):
    """The staleness limit is in the risk layer, not the dashboard: an old fire is not a
    trade, however healthy everything else looks."""
    old = now_utc() - dt.timedelta(hours=9)
    h = harness(demo_cfg, tmp_path, feed=FakeFeed(hot_day(old)))
    h.poll_once()
    assert h.store.filled_orders(("demo",)) == []
    assert h.board.risk_refusals == 1
    assert any("stale_signal" in r for r in h.board.last_signal["risk"]["reasons"])


# ------------------------------------------------------------------ engine health

def test_sweep_exception_is_counted_and_the_loop_survives(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path)

    def boom():
        raise RuntimeError("sweep exploded")
    h.poll_once = boom
    h.run(iterations=1)                             # must return, not raise
    assert h.board.sweep_errors == 1
    assert h.board.snapshot()["components"]["signal_engine"]["status"] in ("degraded", "unknown")


# ------------------------------------------------------------------ the snapshot

def test_snapshot_is_written_and_readable(demo_cfg, tmp_path):
    h = harness(demo_cfg, tmp_path)
    h.run(iterations=1)
    snap = read_snapshot(demo_cfg)
    assert snap["trader"]["status"] == "healthy"
    assert snap["mode"] == "DEMO"
    assert json.dumps(snap)                          # must be serialisable as written


def test_a_trader_that_stopped_writing_reads_as_stale(demo_cfg, tmp_path):
    import os
    import time
    h = harness(demo_cfg, tmp_path)
    h.run(iterations=1)
    p = str(tmp_path / "status.json")
    old = time.time() - 3600
    os.utime(p, (old, old))
    snap = read_snapshot(demo_cfg)
    assert snap["trader"]["status"] == "stale"
    assert snap["status"] in ("stale", "down")


def test_missing_snapshot_still_reports_the_limits(demo_cfg):
    snap = read_snapshot(demo_cfg)
    assert snap["trader"]["status"] == "down"
    assert snap["risk"]["per_signal_contracts"] == demo_cfg.risk.per_fire_contracts
    assert snap["can_place_real_orders"] is False


def test_halt_is_read_live_not_from_the_snapshot(demo_cfg, tmp_path):
    from wxbot import arming
    h = harness(demo_cfg, tmp_path)
    h.run(iterations=1)
    assert read_snapshot(demo_cfg)["risk"]["halted"] is False
    arming.halt(demo_cfg, "pulled by hand")
    snap = read_snapshot(demo_cfg)
    assert snap["risk"]["halted"] is True and "pulled by hand" in snap["risk"]["halt_reason"]
    arming.resume(demo_cfg)


# ------------------------------------------------------------------ kill switch

def test_halt_file_refuses_every_order_in_every_mode(demo_cfg, tmp_path):
    from wxbot import arming
    arming.halt(demo_cfg, "emergency")
    try:
        h = harness(demo_cfg, tmp_path)
        fired = h.poll_once()
        assert fired and fired[0].tradeable            # the rule still fires
        assert h.store.filled_orders(("demo",)) == []  # nothing is executed
        assert h.board.risk_refusals == 1
        assert h.board.last_signal["risk"]["reasons"][0].startswith("HALTED")
    finally:
        arming.resume(demo_cfg)


def test_halt_takes_effect_without_a_restart(demo_cfg, tmp_path):
    from wxbot import arming
    h = harness(demo_cfg, tmp_path)
    h.poll_once()
    assert len(h.store.filled_orders(("demo",))) == 1
    arming.halt(demo_cfg, "mid-flight")
    try:
        h._seen.clear()
        h.store.db.execute("DELETE FROM signals")
        h.poll_once()
        assert len(h.store.filled_orders(("demo",))) == 1     # still one, not two
    finally:
        arming.resume(demo_cfg)


# ------------------------------------------------------------------ restart recovery

def test_a_restart_does_not_re_fire_or_double_order(demo_cfg, tmp_path):
    """The crash-safety property: the journal, not memory, decides what has happened."""
    db = str(tmp_path / "j.sqlite3")
    logs = str(tmp_path / "logs")
    obs = hot_day(now_utc())

    h1 = Harness(demo_cfg, store=Store(db), oplog=OpLog(logs, echo=False),
                 client=FakeClient(), feed=FakeFeed(obs))
    h1.poll_once()
    h1.store.close()

    h2 = Harness(demo_cfg, store=Store(db), oplog=OpLog(logs, echo=False),
                 client=FakeClient(), feed=FakeFeed(obs))
    assert h2._seen, "a restart must reload the fires it already journalled"
    assert h2.poll_once() == []
    orders = h2.store.filled_orders(("demo",))
    assert len(orders) == 1


def test_state_survives_a_restart_including_the_kill_switch_level(demo_cfg, tmp_path):
    db = str(tmp_path / "j.sqlite3")
    s1 = Store(db)
    s1.set_kill_switch_level("halved", "test")
    s1.close()
    assert Store(db).kill_switch_level() == "halved"


# ------------------------------------------------------------------ board basics

def test_board_reports_unknown_before_anything_has_happened(cfg):
    b = StatusBoard(cfg, "demo")
    snap = b.snapshot(include_positions=False)
    for name in ("weather_feed", "kalshi_api", "signal_engine"):
        assert snap["components"][name]["status"] == "unknown"
