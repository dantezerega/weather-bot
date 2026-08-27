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
           fire=T, sleeping=True, blocked=(), metar_gap=-5):
    return Signal(ticker=ticker, series="KXHIGHNY", station=station, side="no", target=0.0,
                  entry_cost_cents=cost, threshold=81, confirmed_floor=82.0,
                  fire_valid_time=fire, fire_fetch_time=fire, signal_time=fire,
                  market_quote_time=fire, metar_gap=metar_gap, tradeable=tradeable,
                  blocked_by=tuple(blocked), sleeping=sleeping)


def intent(store, cfg, coid, sid, sig, contracts, price, mode):
    """record_intent with the day fields the risk layer will query on."""
    store.record_intent(coid, sid, sig, contracts, price, mode, cfg.sha256, "seed",
                        city_day=cfg.city_day(sig.station, sig.fire_valid_time),
                        portfolio_day=cfg.portfolio_day(sig.signal_time))


def block_start(cfg, index_back: int, as_of: dt.datetime) -> dt.datetime:
    """Start of the Nth completed 7-day block before `as_of`, from the config anchor."""
    from wxbot.risk import week_block
    idx = week_block(cfg.kill_switch.week_anchor, as_of.date()) - 1 - index_back
    return dt.datetime.combine(cfg.kill_switch.week_anchor + dt.timedelta(days=7 * idx),
                               dt.time(12, 0), tzinfo=dt.UTC)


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
    intent(store, cfg, "prior", sid, sig, 313, 80.0, "micro_pilot")
    d = r.approve(sig, as_of=T)
    assert not d.approved and any("notional_cap" in x for x in d.reasons)


def test_per_city_day_cap(cfg, store):
    r = RiskLayer(cfg, store, "live")
    sig = signal(cost=40.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "prior", sid, sig, 500, 40.0, "live")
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
    intent(store, cfg, coid, sid, sig, 5, 40.0, "micro_pilot")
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
        intent(store, cfg, coid, sid, sig, 5, 40.0, "micro_pilot")
    assert store.lifetime_notional(("micro_pilot",)) == pytest.approx(5 * 0.40)


def test_kill_switch_halves_then_stops(cfg, store):
    """PRECOMMIT: <24% for two weeks halves size, <20% for two weeks stops trading.
    The fraction is computed from the bot's own fire log."""
    r = micro(cfg, store)
    as_of = T

    def seed(week: int, n: int, sleeping: int) -> None:
        """Fires the config would have traded but for the price: cheap ones are
        `sleeping`, the rest were blocked by the cost ceiling alone. Placed inside the
        Nth completed 7-day block from the config's anchor, which is what the kill switch
        actually reads."""
        base = block_start(cfg, week, as_of)
        for i in range(n):
            t = base - dt.timedelta(minutes=i)
            cheap = i < sleeping
            store.record_signal(
                signal(ticker=f"TK-{week}-{i}", fire=t, sleeping=cheap,
                       cost=40.0 if cheap else 92.0, tradeable=cheap,
                       blocked=() if cheap else ("entry_cost_92c_>=_85c",)),
                "micro_pilot", cfg.sha256, None)          # all clear the volume floor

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
    fr = weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1, modes=("paper",))
    assert fr[0] == pytest.approx(0.3)


def test_paper_fires_never_reach_the_kill_switch(cfg, store):
    """Paper mode runs the despike on hourly METARs: a different rule on a feed Kalshi
    already prices. Its fires must not calibrate a tripwire about the real one."""
    for i in range(10):
        store.record_signal(signal(ticker=f"P-{i}", fire=T - dt.timedelta(minutes=i),
                                   sleeping=False, cost=99.0, tradeable=False,
                                   blocked=("entry_cost_99c_>=_85c",)),
                            "paper", cfg.sha256, None)
    assert weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1) == [None]
    assert weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1,
                                     modes=("paper",)) == [pytest.approx(0.0)]


def test_sleeping_fraction_ignores_fires_below_the_volume_floor(cfg, store):
    """An illiquid market the config would never trade is not evidence about competition."""
    for i in range(20):
        store.record_signal(signal(ticker=f"Y-{i}", fire=T - dt.timedelta(minutes=i),
                                   sleeping=False, cost=100.0, tradeable=False,
                                   blocked=("entry_cost_100c_>=_85c", "volume_800_<=_2000")),
                            "live", cfg.sha256, None)
    assert weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1) == [None]


def test_gap_filtered_fires_stay_in_the_kill_switch_denominator(cfg, store):
    """The published baseline was computed over volume-passing fires with the gap filter
    OFF. Counting only the fires this config trades reads ~22% on the same sample and
    would trip the switch on the definition, not on the edge."""
    for i in range(10):                       # traded fires: cheap, gap passes
        store.record_signal(signal(ticker=f"T-{i}", fire=T - dt.timedelta(minutes=i),
                                   sleeping=True, cost=40.0, tradeable=True),
                            "live", cfg.sha256, None)
    for i in range(30):                       # gap-filtered-out fires, still liquid
        cheap = i < 5
        store.record_signal(
            signal(ticker=f"G-{i}", fire=T - dt.timedelta(minutes=100 + i),
                   sleeping=cheap, cost=40.0 if cheap else 95.0, tradeable=False,
                   metar_gap=-1, blocked=("metar_gap_-1_>_-4",) if cheap
                                 else ("entry_cost_95c_>=_85c", "metar_gap_-1_>_-4")),
            "live", cfg.sha256, None)
    fr = weekly_sleeping_fractions(store, T + dt.timedelta(hours=1), 1)
    assert fr[0] == pytest.approx(15 / 40)    # not 10/10: the gap-filtered fires count


def test_live_mode_refuses_when_the_daily_notional_cap_is_unset(cfg, store):
    """An unset cap is not an unlimited cap."""
    unset = dataclasses.replace(cfg, risk=dataclasses.replace(cfg.risk,
                                                              per_day_notional_usd=None))
    d = RiskLayer(unset, store, "live").approve(signal(), as_of=T)
    assert not d.approved and "per_day_notional_usd_unset" in d.reasons


def test_live_daily_notional_cap_binds(cfg, store):
    """Isolated from the other two limits, which bind earlier at these settings --
    see test_loss_breaker_binds_before_the_notional_cap."""
    assert cfg.risk.per_day_notional_usd == 1500
    loose = dataclasses.replace(cfg, risk=dataclasses.replace(
        cfg.risk, daily_loss_breaker_usd=1_000_000,
        daily_loss_breaker_degraded_usd=1_000_000,      # no client here: the degraded
        per_city_day_contracts=10_000,                   # threshold is the one in play
        per_fire_contracts=500))
    r = RiskLayer(loose, store, "live")
    sig = signal(cost=40.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "prior", sid, sig, 3600, 40.0, "live")
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B82.5", cost=40.0), as_of=T)
    assert d.approved and d.contracts == 150      # $60 of room left at 40c
    intent(store, cfg, "prior2", sid, sig, 200, 40.0, "live")
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B84.5", cost=40.0), as_of=T)
    assert not d.approved and any("notional_cap" in x for x in d.reasons)


def test_loss_breaker_binds_before_the_notional_cap(cfg, store):
    """With the Phase 0 proxy (capital committed today) the $700 breaker always trips
    before the $1,500 notional cap. They only become independent limits once the breaker
    is fed realised P&L in Phase 2."""
    r = RiskLayer(cfg, store, "live")
    sig = signal(cost=50.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "burn", sid, sig, 1420, 50.0, "live")
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B88.5", cost=50.0), as_of=T)
    reasons = " ".join(d.reasons)
    assert "daily_loss_breaker" in reasons and "notional_cap" not in reasons


def test_daily_loss_breaker_stops_the_day(cfg, store):
    """$200 for the cap-50 pilot: ~5x the worst portfolio day in the backtest at this cap
    and ~6 full losses. Phase 0 feeds it capital committed today, because settlement
    ingestion does not exist yet."""
    assert cfg.risk.daily_loss_breaker_usd == 200
    r = RiskLayer(cfg, store, "live")
    sig = signal(cost=65.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "burn", sid, sig, 1100, 65.0, "live")
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B86.5", cost=65.0), as_of=T)
    assert not d.approved and any("daily_loss_breaker" in x for x in d.reasons)


# ------------------------------------------------------------------ day boundaries

def test_city_day_cap_counts_the_city_local_day_not_utc(cfg, store):
    """A Denver fire at 19:30 MDT is 01:30Z the NEXT UTC day. Counting UTC days would
    hand the city a fresh 500-contract allowance mid-session, every evening."""
    evening = dt.datetime(2026, 8, 20, 1, 30, tzinfo=dt.UTC)      # 19:30 MDT on Aug 19
    afternoon = dt.datetime(2026, 8, 19, 21, 0, tzinfo=dt.UTC)    # 15:00 MDT on Aug 19
    assert cfg.city_day("DEN", evening) == cfg.city_day("DEN", afternoon) == "2026-08-19"
    assert evening.date().isoformat() != afternoon.date().isoformat()   # UTC disagrees

    r = RiskLayer(cfg, store, "live")
    first = signal(ticker="KXHIGHDEN-26AUG19-B90.5", station="DEN", fire=afternoon)
    sid = store.record_signal(first, "live", cfg.sha256, None)
    intent(store, cfg, "den-1", sid, first, 500, 40.0, "live")

    later = signal(ticker="KXHIGHDEN-26AUG19-T91", station="DEN", fire=evening)
    d = r.approve(later, as_of=evening)
    assert not d.approved and any("city_day_cap" in x for x in d.reasons)


def test_city_day_cap_is_per_city(cfg, store):
    when = dt.datetime(2026, 8, 19, 21, 0, tzinfo=dt.UTC)
    den = signal(ticker="KXHIGHDEN-26AUG19-B90.5", station="DEN", fire=when)
    sid = store.record_signal(den, "live", cfg.sha256, None)
    intent(store, cfg, "den-1", sid, den, 100, 40.0, "live")    # $40, under the breaker
    other = signal(ticker="KXHIGHMIA-26AUG19-B90.5", station="MIA", fire=when)
    d = RiskLayer(cfg, store, "live").approve(other, as_of=when)
    assert d.approved and d.contracts == cfg.risk.per_fire_contracts


def test_portfolio_day_is_one_clock_for_all_cities(cfg):
    t = dt.datetime(2026, 8, 20, 1, 30, tzinfo=dt.UTC)
    assert cfg.portfolio_day(t) == "2026-08-19"          # 21:30 ET, still Aug 19
    assert cfg.portfolio_day(dt.datetime(2026, 8, 20, 5, 0, tzinfo=dt.UTC)) == "2026-08-20"


# ------------------------------------------------------------------ hysteresis

def test_kill_switch_cuts_fast_and_restores_slow(cfg, store):
    """Two weeks below cuts; one good week does not undo it; two good weeks restore one
    step at a time."""
    r = micro(cfg, store)
    as_of = T

    def seed(week: int, n: int, sleeping: int) -> None:
        base = block_start(cfg, week, as_of)
        for i in range(n):
            cheap = i < sleeping
            store.record_signal(
                signal(ticker=f"H{week}-{i}", fire=base + dt.timedelta(minutes=i),
                       sleeping=cheap, cost=40.0 if cheap else 92.0, tradeable=cheap,
                       blocked=() if cheap else ("entry_cost_92c_>=_85c",)),
                "micro_pilot", cfg.sha256, None)

    seed(0, 100, 18)          # most recent completed week: 18%
    seed(1, 100, 19)          # the one before: 19%
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 0.0 and store.kill_switch_level() == "stopped"

    # one strong week is not enough to restart: the second-newest week is still 18%
    store.db.execute("DELETE FROM signals WHERE ticker LIKE 'H0-%'")
    seed(0, 100, 40)
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 0.0 and store.kill_switch_level() == "stopped"
    assert any("held_at_stopped" in w for w in why)

    # two weeks above the stop threshold: stopped -> halved, not straight to full
    store.db.execute("DELETE FROM signals WHERE ticker LIKE 'H1-%'")
    seed(1, 100, 41)
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 0.5 and store.kill_switch_level() == "halved"

    # and only then, two weeks above the halve threshold: halved -> full
    mult, why = r.kill_switch_multiplier(as_of)
    assert mult == 1.0 and store.kill_switch_level() == "full"


def test_kill_switch_holds_level_on_a_mixed_fortnight(cfg, store):
    r = micro(cfg, store)
    store.set_kill_switch_level("halved", "seeded by test")

    def seed(week: int, n: int, sleeping: int) -> None:
        base = block_start(cfg, week, T)
        for i in range(n):
            cheap = i < sleeping
            store.record_signal(
                signal(ticker=f"M{week}-{i}", fire=base + dt.timedelta(minutes=i),
                       sleeping=cheap, cost=40.0 if cheap else 92.0, tradeable=cheap,
                       blocked=() if cheap else ("entry_cost_92c_>=_85c",)),
                "micro_pilot", cfg.sha256, None)

    seed(0, 100, 30)          # above the halve threshold
    seed(1, 100, 22)          # below it -- neither two-below nor two-above
    mult, _why = r.kill_switch_multiplier(T)
    assert mult == 0.5 and store.kill_switch_level() == "halved"


def test_kill_switch_weeks_are_anchored_blocks_not_trailing_windows(cfg, store):
    """The recovered baseline used fixed 7-day blocks from 2026-06-27. Fires in the
    in-progress block must not count -- a partial week is not a week."""
    as_of = T
    base = block_start(cfg, 0, as_of)
    assert (base.date() - cfg.kill_switch.week_anchor).days % 7 == 0
    for i in range(10):                     # current, incomplete block
        store.record_signal(signal(ticker=f"C-{i}", fire=as_of - dt.timedelta(minutes=i),
                                   sleeping=True, cost=40.0),
                            "micro_pilot", cfg.sha256, None)
    fr = weekly_sleeping_fractions(store, as_of, 2, modes=("micro_pilot",),
                                   anchor=cfg.kill_switch.week_anchor)
    assert fr == [None, None]


# ------------------------------------------------------------------ loss breaker input

class PnlClient:
    """Kalshi positions with realised P&L, in the two shapes the API has used."""

    def __init__(self, pnl_by_ticker, dollars=True, fail=False):
        self.pnl = pnl_by_ticker
        self.dollars = dollars
        self.fail = fail

    def positions(self, limit=200):
        if self.fail:
            raise ConnectionError("exchange unreachable")
        out = []
        for tk, v in self.pnl.items():
            out.append({"ticker": tk, "realized_pnl_dollars": v} if self.dollars
                       else {"ticker": tk, "realized_pnl": int(round(v * 100))})
        return out


def test_day_of_ticker():
    from wxbot.risk import day_of_ticker
    assert day_of_ticker("KXHIGHNY-26AUG27-B80.5") == "2026-08-27"
    assert day_of_ticker("KXHIGHTMIN-26JUL08-T78") == "2026-07-08"
    assert day_of_ticker("nonsense") is None


@pytest.mark.parametrize("dollars", [True, False])
def test_breaker_reads_realised_pnl_not_committed_capital(cfg, store, dollars):
    """The breaker is calibrated on realised loss (worst day -$41 at cap 50). Committed
    capital reaches $369 on a good day; reading that instead halts a working strategy."""
    client = PnlClient({"KXHIGHNY-26AUG20-B80.5": -210.0,
                        "KXHIGHMIA-26AUG20-T90": +50.0}, dollars=dollars)
    r = RiskLayer(cfg, store, "live", client=client)
    loss, source = r.realised_day_loss("2026-08-20")
    assert loss == pytest.approx(160.0) and source == "exchange"
    assert r.realised_day_loss("2026-08-20")[1] == "exchange(cached)"


def test_breaker_ignores_other_days_markets(cfg, store):
    client = PnlClient({"KXHIGHNY-26AUG19-B80.5": -500.0})     # yesterday's market
    r = RiskLayer(cfg, store, "live", client=client)
    assert r.realised_day_loss("2026-08-20")[0] == 0.0


def test_breaker_trips_on_realised_loss(cfg, store):
    client = PnlClient({"KXHIGHNY-26AUG20-B80.5": -250.0})
    r = RiskLayer(cfg, store, "live", client=client)
    d = r.approve(signal(), as_of=T)
    assert not d.approved and any("daily_loss_breaker" in x for x in d.reasons)


def test_heavy_but_profitable_day_does_not_trip_the_breaker(cfg, store):
    """$292 of capital committed on a winning day must not read as a $292 loss -- under
    the old committed-capital input that alone would have breached the $200 breaker."""
    client = PnlClient({"KXHIGHNY-26AUG20-B80.5": +80.0})
    r = RiskLayer(cfg, store, "live", client=client)
    sig = signal(cost=65.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "heavy", sid, sig, 450, 65.0, "live")     # $292 committed
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B88.5", cost=65.0), as_of=T)
    assert d.approved
    assert any("via exchange" in x for x in d.reasons)


def test_breaker_degrades_loudly_when_the_exchange_is_unreachable(cfg, store):
    r = RiskLayer(cfg, store, "live", client=PnlClient({}, fail=True))
    loss, source = r.realised_day_loss("2026-08-20")
    assert source.startswith("committed_capital(exchange unreachable")
    d = r.approve(signal(), as_of=T)
    assert any("committed_capital" in x for x in d.reasons)


# ------------------------------------------------------------------ error tripwire

def settle(store, cfg, ticker, pnl, mode="live", contracts=50, fire=T):
    sig = signal(ticker=ticker, fire=fire)
    sid = store.record_signal(sig, mode, cfg.sha256, None)
    coid = f"c-{ticker}"
    intent(store, cfg, coid, sid, sig, contracts, 40.0, mode)
    store.update_order(coid, status="filled", filled_contracts=contracts)
    store.record_settlement(ticker, pnl)


def seed_errors(store, cfg, settled, lost):
    """Spread across days so the per-day and per-city-day caps do not absorb the seed --
    this is a test about error counts, not about capacity."""
    for i in range(settled):
        settle(store, cfg, f"KXHIGHNY-26AUG{(i % 28) + 1:02d}-B{i}",
               -30.0 if i < lost else +20.0, fire=T - dt.timedelta(days=i))


def test_binomial_thresholds_are_exact():
    from wxbot.risk import binomial_upper_k
    import math
    n, p = 100, 0.098
    k = binomial_upper_k(n, p, 0.05)
    assert k == 16
    tail = sum(math.comb(n, j) * p ** j * (1 - p) ** (n - j) for j in range(k, n + 1))
    assert tail < 0.05
    tail_below = sum(math.comb(n, j) * p ** j * (1 - p) ** (n - j) for j in range(k - 1, n + 1))
    assert tail_below >= 0.05                    # k really is the smallest such threshold


def test_tripwire_is_silent_before_the_minimum_sample(cfg, store):
    seed_errors(store, cfg, settled=40, lost=20)          # 50% errors, but only 40 fires
    mult, why = RiskLayer(cfg, store, "live").error_tripwire()
    assert mult == 1.0 and any("warming_up" in w for w in why)


def test_tripwire_passes_a_normal_error_rate(cfg, store):
    seed_errors(store, cfg, settled=100, lost=10)         # 10%, against an assumed 9.8%
    mult, why = RiskLayer(cfg, store, "live").error_tripwire()
    assert mult == 1.0 and any("under the" in w for w in why)


def test_tripwire_halves_then_stops(cfg, store):
    seed_errors(store, cfg, settled=100, lost=13)         # the 80% bound
    mult, why = RiskLayer(cfg, store, "live").error_tripwire()
    assert mult == 0.5 and any("ERROR_TRIPWIRE_HALVE" in w for w in why)

    store.db.execute("DELETE FROM orders")
    store.db.execute("DELETE FROM signals")
    seed_errors(store, cfg, settled=100, lost=16)         # the 95% bound
    mult, why = RiskLayer(cfg, store, "live").error_tripwire()
    assert mult == 0.0 and any("ERROR_TRIPWIRE_STOP" in w for w in why)


def test_tripwire_stop_refuses_the_order(cfg, store):
    seed_errors(store, cfg, settled=100, lost=20)
    d = RiskLayer(cfg, store, "live", client=PnlClient({})).approve(signal(), as_of=T)
    assert not d.approved and "error_tripwire_stop" in d.reasons


def test_the_more_cautious_of_the_two_tripwires_wins(cfg, store):
    """A halve from errors and a full-size kill switch must still halve."""
    seed_errors(store, cfg, settled=100, lost=13)
    d = RiskLayer(cfg, store, "live", client=PnlClient({})).approve(signal(), as_of=T)
    assert d.approved and d.size_multiplier == 0.5
    assert d.contracts == cfg.risk.per_fire_contracts // 2


def test_one_market_counts_once_however_many_orders(cfg, store):
    """Two fills in the same market are one fire for the error rate."""
    settle(store, cfg, "KXHIGHNY-26AUG20-B80.5", -30.0)
    sig = signal(ticker="KXHIGHNY-26AUG20-B80.5")
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "second", sid, sig, 10, 40.0, "live")
    store.update_order("second", status="filled", filled_contracts=10)
    store.record_settlement("KXHIGHNY-26AUG20-B80.5", -30.0)
    assert store.error_counts() == (1, 1)


def test_degraded_breaker_uses_its_own_threshold(cfg, store):
    """The fallback reads committed capital, which is a bigger number for the same day."""
    assert cfg.risk.daily_loss_breaker_degraded_usd == 600
    r = RiskLayer(cfg, store, "live", client=PnlClient({}, fail=True))
    sig = signal(cost=65.0)
    sid = store.record_signal(sig, "live", cfg.sha256, None)
    intent(store, cfg, "heavy", sid, sig, 450, 65.0, "live")     # $292 committed
    d = r.approve(signal(ticker="KXHIGHNY-26AUG20-B88.5", cost=65.0), as_of=T)
    assert d.approved                                            # would have refused at $200
    assert any("ALERT: loss breaker degraded" in x for x in d.reasons)
