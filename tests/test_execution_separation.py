"""DEMO and LIVE are not two settings of one object.

The question these tests answer is not "does demo avoid sending orders today" but "is
there a reachable path from demo mode to Kalshi's order endpoint at all". A boolean that
happens to be False is not an answer to that; an object with no client is.
"""
from __future__ import annotations

import dataclasses
import os
import pathlib
import urllib.request

import pytest

from wxbot import arming
from wxbot.execution import (ArmingRefused, DemoExecutor, LiveExecutor, OrderRequest,
                             PaperExecutor, build_executor, journal_modes, simulate_fill)
from wxbot.kalshi import KalshiClient, KalshiError

REPO = pathlib.Path(__file__).resolve().parent.parent

# Kalshi publishes bids on both legs. Buying NO at c cents means taking a resting YES bid
# at (1 - c): the 0.60 level below is 100 contracts offered to us at 40c, and the 0.58
# level is 20 more at 42c.
BOOK = {"yes_dollars": [["0.58", "20"], ["0.60", "100"]],
        "no_dollars": [["0.35", "500"]]}


def req(**kw):
    base = dict(client_order_id="wx-NYC-T-1", ticker="KXHIGHNY-26AUG27-B80.5",
                station="NYC", side="no", contracts=50, limit_cents=40,
                mode="demo", config_sha="sha")
    return OrderRequest(**{**base, **kw})


@pytest.fixture
def demo_cfg(cfg):
    return dataclasses.replace(cfg, mode="demo")


# ------------------------------------------------------------------ structural

def test_demo_executor_holds_nothing_that_can_reach_the_network(demo_cfg):
    ex = DemoExecutor(demo_cfg)
    for name in dir(ex):
        if name.startswith("__"):
            continue
        assert not isinstance(getattr(ex, name), KalshiClient), (
            f"DemoExecutor.{name} holds a Kalshi client; the whole point is that it "
            f"cannot hold one")
    assert ex.can_place_real_orders is False and ex.simulated is True
    assert not hasattr(ex, "client")


def test_demo_execution_opens_no_socket(demo_cfg, monkeypatch):
    def explode(*_a, **_k):
        raise AssertionError("demo execution opened a connection")
    monkeypatch.setattr(urllib.request, "urlopen", explode)
    res = DemoExecutor(demo_cfg).execute(req(), BOOK)
    assert res.simulated and res.sent is False and res.filled_contracts > 0


def test_paper_executor_invents_no_fill(demo_cfg):
    res = PaperExecutor(demo_cfg).execute(req(), BOOK)
    assert res.status == "intent" and res.filled_contracts == 0 and res.sent is False


def test_only_two_modules_may_call_create_order():
    """A grep with a test around it. `create_order` is the one function that moves money;
    if a third module starts calling it, that is a design change and should be a decision,
    not a diff nobody noticed."""
    allowed = {"execution.py",     # LiveExecutor: the only sender on the signal path
               "drill.py",         # the execution drill, opt-in and outside the split
               "preflight.py",     # dry_run only: constructs and signs, discards
               "kalshi.py"}        # where it is defined
    offenders = []
    for path in (REPO / "wxbot").rglob("*.py"):
        text = path.read_text()
        if "create_order(" in text and path.name not in allowed:
            offenders.append(path.name)
    assert not offenders, f"create_order() called outside {sorted(allowed)}: {offenders}"


# ------------------------------------------------------------------ client capability

def test_market_data_client_refuses_to_place_an_order(cfg, monkeypatch):
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)
    c = KalshiClient.from_config(cfg)                 # trading=False
    assert c.allow_orders is False
    with pytest.raises(KalshiError) as e:
        c.create_order("T", "yes", 1, 1, "x")
    assert "not built for trading" in str(e.value)


def test_dry_run_still_works_on_a_market_data_client(cfg, monkeypatch):
    """Constructing and signing is not sending. The dry run has to keep working without
    trading rights or the preflight order-shape check could not exist."""
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    c = KalshiClient.from_config(cfg)
    out = c.create_order("T", "no", 3, 40, "x", dry_run=True)["dry_run"]
    assert out["body"]["side"] == "ask" and out["signed"] is False


def test_live_executor_refuses_a_market_data_client(cfg):
    c = KalshiClient.from_config(cfg)
    with pytest.raises(ArmingRefused):
        LiveExecutor(cfg, c, "micro_pilot")


def test_live_executor_refuses_without_a_client(cfg):
    with pytest.raises(ArmingRefused):
        LiveExecutor(cfg, None, "live")


# ------------------------------------------------------------------ the factory

def test_factory_maps_mode_to_executor(cfg):
    assert isinstance(build_executor(cfg, "demo"), DemoExecutor)
    assert isinstance(build_executor(cfg, "paper"), PaperExecutor)
    with pytest.raises(ValueError):
        build_executor(cfg, "replay")


def test_live_mode_refuses_when_not_armed(cfg, tmp_path, monkeypatch, key_pem):
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(tmp_path / "arm.json"),
                                                        "halt_file": str(tmp_path / "HALT")}})
    monkeypatch.setenv("KALSHI_KEY_ID", "k")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", key_pem)
    monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
    client = KalshiClient.from_config(live, trading=True)
    with pytest.raises(ArmingRefused) as e:
        build_executor(live, "live", client)
    assert "LIVE_TRADING_ENABLED" in str(e.value)


def test_live_needs_every_lock_open(cfg, tmp_path, monkeypatch, key_pem):
    arm, halt = tmp_path / "arm.json", tmp_path / "HALT"
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(arm),
                                                        "halt_file": str(halt)}})
    monkeypatch.setenv("KALSHI_KEY_ID", "k")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", key_pem)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    client = KalshiClient.from_config(live, trading=True)

    # 1. env set, but no arming token
    with pytest.raises(ArmingRefused):
        build_executor(live, "live", client)

    # 2. token written -> gate opens
    arming.write_token(live, 1.0, "test", {"checks": []})
    ex = build_executor(live, "live", client)
    assert isinstance(ex, LiveExecutor) and ex.can_place_real_orders

    # 3. halt file shuts it again, with no restart and no config change
    arming.halt(live, "test halt")
    with pytest.raises(ArmingRefused) as e:
        build_executor(live, "live", client)
    assert "HALT" in str(e.value)
    arming.resume(live)

    # 4. editing the frozen config invalidates the arming
    moved = dataclasses.replace(live, sha256="0" * 64)
    with pytest.raises(ArmingRefused) as e:
        build_executor(moved, "live", client)
    assert "bound to config" in str(e.value)


@pytest.mark.parametrize("value", ["1", "TRUE", "True", "yes", "on", "enabled", ""])
def test_almost_true_does_not_enable_live(cfg, tmp_path, monkeypatch, key_pem, value):
    """`LIVE_TRADING_ENABLED` fails closed on anything but the exact string. A variable
    that gates real money should not accept a near miss from a shell script."""
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(tmp_path / "a.json"),
                                                        "halt_file": str(tmp_path / "H")}})
    arming.write_token(live, 1.0, "test", {})
    monkeypatch.setenv("KALSHI_KEY_ID", "k")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", key_pem)
    client = KalshiClient.from_config(live, trading=True)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", value)
    with pytest.raises(ArmingRefused):
        build_executor(live, "live", client)


def test_arming_token_expires(cfg, tmp_path, monkeypatch):
    import datetime as dt
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(tmp_path / "a.json"),
                                                        "halt_file": str(tmp_path / "H")}})
    arming.write_token(live, 1.0, "test", {})
    ok, why = arming.token_state(live)
    assert ok, why
    later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)
    ok, why = arming.token_state(live, as_of=later)
    assert not ok and "expired" in why


def test_arming_token_is_not_world_readable(cfg, tmp_path):
    live = dataclasses.replace(cfg, mode="live",
                               raw={**cfg.raw, "live": {"arm_file": str(tmp_path / "a.json"),
                                                        "halt_file": str(tmp_path / "H")}})
    arming.write_token(live, 1.0, "test", {})
    assert oct(os.stat(tmp_path / "a.json").st_mode)[-3:] == "600"


# ------------------------------------------------------------------ journals

def test_each_mode_counts_only_its_own_journal_rows():
    assert journal_modes("demo") == ("demo",)
    assert journal_modes("micro_pilot") == ("micro_pilot",)
    assert journal_modes("live") == ("micro_pilot", "live")
    assert "demo" not in journal_modes("live")


def test_demo_mode_uses_a_third_database(cfg):
    import run
    prod = run.db_path(cfg, demo=False, mode="live")
    demo_exchange = run.db_path(cfg, demo=True, mode="live")
    simulated = run.db_path(cfg, mode="demo")
    assert len({prod, demo_exchange, simulated}) == 3


# ------------------------------------------------------------------ fill model

def test_fill_walks_the_opposite_leg():
    """Buying NO at 40c takes YES bids at 0.60 or better: 100 rest there, so 50 fill at
    40c and the 0.58 level (42c, outside the limit) is never touched."""
    filled, avg, taken = simulate_fill(BOOK, "no", 40, 50)
    assert filled == 50 and avg == pytest.approx(40.0)
    assert len(taken) == 1 and taken[0]["level_price"] == 0.60


def test_fill_stops_at_the_limit_rather_than_paying_through_it():
    filled, avg, taken = simulate_fill(BOOK, "no", 40, 150)
    assert filled == 100 and avg == pytest.approx(40.0) and len(taken) == 1


def test_fill_walks_multiple_levels_when_the_limit_allows():
    filled, avg, taken = simulate_fill(BOOK, "no", 42, 110)
    assert filled == 110 and len(taken) == 2
    assert avg == pytest.approx((100 * 40 + 10 * 42) / 110)


def test_buying_yes_consumes_the_no_leg():
    filled, avg, _ = simulate_fill(BOOK, "yes", 65, 200)
    assert filled == 200 and avg == pytest.approx(65.0)


def test_fill_is_partial_when_the_book_is_thin():
    """The case the whole depth question is about: the cap wants 50 and 7 are resting."""
    thin = {"yes_dollars": [["0.95", "7"]], "no_dollars": []}
    filled, avg, _ = simulate_fill(thin, "no", 10, 50)
    assert filled == 7 and avg == pytest.approx(5.0)


def test_no_fill_when_nothing_rests_inside_the_limit(demo_cfg):
    away = {"yes_dollars": [["0.10", "999"]], "no_dollars": []}   # costs us 90c
    res = DemoExecutor(demo_cfg).execute(req(limit_cents=40), away)
    assert res.status == "rejected" and res.reject_code == "sim_no_depth_at_limit"


def test_an_empty_book_does_not_invent_a_fill(demo_cfg):
    assert simulate_fill(None, "no", 40, 50) == (0.0, None, [])
    assert simulate_fill({}, "no", 40, 50) == (0.0, None, [])
    res = DemoExecutor(demo_cfg).execute(req(), {})
    assert res.status == "rejected"


def test_assumed_depth_is_labelled_as_such(cfg):
    loud = dataclasses.replace(cfg, raw={**cfg.raw, "demo": {"assume_full_depth": True}})
    res = DemoExecutor(loud).execute(req(), None)
    assert res.filled_contracts == 50
    assert res.detail["depth_assumed"] is True
    assert "DEPTH ASSUMED" in res.detail["note"]


@pytest.mark.parametrize("limit", [1, 10, 39, 40, 41, 60, 84])
def test_simulated_fill_never_prices_through_the_limit(demo_cfg, limit):
    res = DemoExecutor(demo_cfg).execute(req(limit_cents=limit), BOOK)
    assert res.status == "rejected" or res.avg_fill_cents <= limit
