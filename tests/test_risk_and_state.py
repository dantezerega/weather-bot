"""Risk limits are structural: strategy code cannot reach past them."""
from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from wxbot.risk import RiskLayer, weekly_sleeping_fractions
from wxbot.store import Store, client_order_id
from wxbot.types import Signal
from wxbot.util import now_utc

T = dt.datetime(2026, 8, 20, 18, 0, tzinfo=dt.UTC)


def signal(ticker="KXHIGHNY-26AUG20-B80.5", cost=40.0, tradeable=True, station="NYC",
           fire=T, sleeping=True, blocked=()):
    return Signal(ticker=ticker, series="KXHIGHNY", station=station, side="no", target=0.0,
                  entry_cost_cents=cost, threshold=81, confirmed_floor=82.0,
                  fire_valid_time=fire, fire_fetch_time=fire, signal_time=fire,
                  market_quote_time=fire, metar_gap=-5, tradeable=tradeable,
                  blocked_by=tuple(blocked), sleeping=sleeping)


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "t.sqlite3"))
    yield s
    s.close()


def micro(cfg, store):
    return RiskLayer(dataclasses.replace(cfg, mode="micro_pilot"), store, "micro_pilot")


def test_micro_pilot_caps_contracts(cfg, store):
    d = micro(cfg, store).approve(signal(), as_of=T)
    assert d.approved and d.contracts == 5 and d.limit_cents == 40


def test_micro_pilot_total_notional_is_a_hard_stop(cfg, store):
    r = micro(cfg, store)
    sig = signal(cost=80.0)
    sid = store.record_signal(sig, "micro_pilot", cfg.sha256, None)
    # burn the $250 budget: 313 contracts at 80c
    store.record_intent("prior", sid, sig, 313, 80.0, "micro_pilot", cfg.sha256, "seed")
    d = r.approve(sig, as_of=T)
    assert not d.approved and any("notional_cap" in x for x in d.reasons)


def test_per_city_day_cap(cfg, store):
    r = RiskLayer(cfg, store, "live")
    sig = signal(cost=40.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    store.record_intent("prior", sid, sig, 500, 40.0, "live", cfg.sha256, "seed")
    d = r.approve(sig, as_of=T)
    assert not d.approved and any("city_day_cap" in x for x in d.reasons)


def test_blocked_signal_never_reaches_a_size(cfg, store):
    d = micro(cfg, store).approve(signal(tradeable=False, blocked=("metar_gap_-1_>_-4",)), as_of=T)
    assert not d.approved and d.contracts == 0


def test_stale_signal_is_not_chased(cfg, store):
    d = micro(cfg, store).approve(signal(), as_of=T + dt.timedelta(minutes=10))
    assert not d.approved and any("stale_signal" in x for x in d.reasons)


def test_duplicate_fire_is_refused(cfg, store):
    r = micro(cfg, store)
    sig = signal()
    coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
    sid = store.record_signal(sig, "micro_pilot", cfg.sha256, None)
    store.record_intent(coid, sid, sig, 5, 40.0, "micro_pilot", cfg.sha256, "first")
    d = r.approve(sig, as_of=T)
    assert not d.approved and any(x.startswith("duplicate_") for x in d.reasons)


def test_client_order_id_is_deterministic():
    sig = signal()
    a = client_order_id(sig.station, sig.ticker, sig.signal_minute)
    b = client_order_id(sig.station, sig.ticker, sig.signal_minute)
    assert a == b == "wx-NYC-KXHIGHNY-26AUG20-B80.5-20260820T1800"


def test_intent_write_is_idempotent(cfg, store):
    sig = signal()
    coid = client_order_id(sig.station, sig.ticker, sig.signal_minute)
    sid = store.record_signal(sig, "micro_pilot", cfg.sha256, None)
    for _ in range(3):
        store.record_intent(coid, sid, sig, 5, 40.0, "micro_pilot", cfg.sha256, "r")
    assert store.lifetime_notional(("micro_pilot",)) == pytest.approx(5 * 0.40)


def test_kill_switch_halves_then_stops(cfg, store):
    """PRECOMMIT: <24% for two weeks halves size, <20% for two weeks stops trading.
    The fraction is computed from the bot's own fire log."""
    r = micro(cfg, store)
    as_of = T

    def seed(week: int, n: int, sleeping: int) -> None:
        """Fires the config would have traded but for the price: cheap ones are
        `sleeping`, the rest were blocked by the cost ceiling alone."""
        base = as_of - dt.timedelta(days=7 * week + 1)
        for i in range(n):
            t = base - dt.timedelta(minutes=i)
            cheap = i < sleeping
            store.record_signal(
                signal(ticker=f"TK-{week}-{i}", fire=t, sleeping=cheap,
                       cost=40.0 if cheap else 92.0, tradeable=cheap,
                       blocked=() if cheap else ("entry_cost_92c_>=_85c",)),
                "micro_pilot", cfg.sha256, None)

    seed(0, 100, 22)
    seed(1, 100, 23)
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 0.5 and any("HALVE" in w for w in why)
    assert r.approve(signal(), as_of=as_of).contracts == 2      # 5 * 0.5, floored

    store.db.execute("DELETE FROM signals")
    seed(0, 100, 19)
    seed(1, 100, 18)
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 0.0 and any("STOP" in w for w in why)
    assert not r.approve(signal(), as_of=as_of).approved


def test_sleeping_fraction_counts_cost_eligible_fires(cfg, store):
    """Numerator: fires still cheap at fire time. Denominator: fires nothing but the
    cost ceiling blocked."""
    for i in range(10):
        cheap = i < 3
        store.record_signal(signal(ticker=f"X-{i}", fire=T - dt.timedelta(minutes=i),
                                   sleeping=cheap, cost=40.0 if cheap else 92.0,
                                   tradeable=cheap,
                                   blocked=() if cheap else ("entry_cost_92c_>=_85c",)),
                            "paper", cfg.sha256, None)
    fr = weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1)
    assert fr[0] == pytest.approx(0.3)


def test_sleeping_fraction_ignores_fires_the_config_would_not_trade(cfg, store):
    """A fire on an illiquid market, or one the gap filter rejected, says nothing about
    whether the edge is being competed away -- and in paper mode there are many."""
    for i in range(20):
        store.record_signal(signal(ticker=f"Y-{i}", fire=T - dt.timedelta(minutes=i),
                                   sleeping=False, cost=100.0, tradeable=False,
                                   blocked=("entry_cost_100c_>=_85c", "volume_800_<=_2000")),
                            "paper", cfg.sha256, None)
    assert weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1) == [None]


def test_live_mode_refuses_without_a_daily_notional_cap(cfg, store):
    assert cfg.risk.per_day_notional_usd is None
    d = RiskLayer(cfg, store, "live").approve(signal(), as_of=T)
    assert not d.approved and "per_day_notional_usd_unset" in d.reasons
