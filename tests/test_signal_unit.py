"""The frozen rule, checked against the research implementation it was ported from."""
from __future__ import annotations

import datetime as dt
import random

import pytest

from wxbot.signal import confirmed_run, dead_by, entry_cost_cents, evaluate, metar_gap
from wxbot.strikes import parse_strike
from wxbot.types import MarketState, Obs, ObsWindow, Strike
from wxbot.util import utc

T0 = dt.datetime(2026, 7, 18, 12, 0, tzinfo=dt.UTC)


def obs(vals, station="MIA", source="iem_1min", start=T0, lag_s=0):
    return tuple(Obs(station, start + dt.timedelta(minutes=i),
                     start + dt.timedelta(minutes=i, seconds=lag_s), float(v), source)
                 for i, v in enumerate(vals))


def market(strike: Strike, bid=0.60, ask=0.40, vol=5000.0, quote_time=None):
    """Default book: NO costs 40c (1 - 0.60), YES costs 40c. Both inside the ceiling."""
    return MarketState("KXHIGHMIA-26JUL18-B90.5", "KXHIGHMIA", "MIA", strike, bid, ask,
                       quote_time or (T0 + dt.timedelta(hours=6)), vol, {})


# ---------------------------------------------------------------- ports

def test_confirmed_run_matches_research(research):
    import despike
    rng = random.Random(11)
    for _ in range(200):
        seq = [rng.uniform(60, 100) for _ in range(rng.randint(1, 60))]
        n, m = rng.choice([(1, 1), (2, 5), (2, 10), (3, 10), (3, 15)])
        theirs = [r for _t, r in despike.confirmed_run(list(enumerate(seq)), n, m)]
        assert confirmed_run(seq, n, m) == theirs


def test_dead_by_matches_research(research):
    import despike
    for kind, lo, hi in (("gt", 90, None), ("lt", 90, None), ("range", 88, 90)):
        s = Strike(kind, lo, hi)
        for floor in [x / 2 for x in range(160, 200)]:
            assert dead_by(s, floor) == despike.dead_by(kind, lo, hi, floor)


def test_parse_strike_matches_research(research):
    import probe
    titles = ["Will the high temp in Miami be 88-90°?", "Will the high temp be >= 95°?",
              "high temp <= 83°", "Will it be 101-103° in Phoenix?", "no strike here"]
    for t in titles:
        mine = parse_strike(t)
        theirs = probe.parse_strike(t)
        if theirs is None:
            assert mine is None
        else:
            assert (mine.kind, mine.lo, mine.hi) == theirs


def test_threshold_matches_verify_py():
    assert Strike("gt", 95).threshold == 96
    assert Strike("lt", 83).threshold == 83
    assert Strike("range", 88, 90).threshold == 91


# ---------------------------------------------------------------- rule behaviour

def test_no_fire_when_bucket_alive(cfg):
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs([85] * 30), obs([85], source="iem_metar"))
    assert evaluate(w, market(Strike("range", 88, 90)), cfg) is None


def test_single_spike_cannot_fire_the_despiked_rule(cfg):
    """One 1-minute spike above the bucket must not kill it: that is the whole point of
    3-of-10 (despike.py). The same spike fires a raw running-max rule."""
    vals = [85] * 20
    vals[10] = 99
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), obs([85], source="iem_metar"))
    assert evaluate(w, market(Strike("range", 88, 90)), cfg) is None


def test_three_confirmations_fire(cfg):
    vals = [85] * 10 + [92, 85, 92, 85, 92] + [85] * 5
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), obs([85], source="iem_metar"))
    sig = evaluate(w, market(Strike("range", 88, 90)), cfg)
    assert sig is not None
    assert sig.fire_valid_time == T0 + dt.timedelta(minutes=14)   # third 92 in the window
    assert sig.side == "no" and sig.target == 0.0


def test_entry_cost_ceiling_blocks_but_still_reports(cfg):
    vals = [85] * 10 + [92] * 3
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), obs([85], source="iem_metar"))
    sig = evaluate(w, market(Strike("range", 88, 90), bid=0.02, ask=0.99), cfg)
    assert sig is not None and not sig.tradeable and not sig.sleeping
    assert any(b.startswith("entry_cost") for b in sig.blocked_by)


def test_gap_filter_blocks_when_metar_close(gap_cfg):
    """metar_gap = published METAR max - threshold; the starting config trades only
    gap <= -4 (PRECOMMIT)."""
    vals = [85] * 10 + [92] * 3
    hot_metar = obs([90], source="iem_metar", start=T0 - dt.timedelta(minutes=30))
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), hot_metar)
    sig = evaluate(w, market(Strike("range", 88, 90)), gap_cfg)     # threshold 91, gap = -1
    assert sig is not None and not sig.tradeable
    assert sig.metar_gap == -1
    assert any(b.startswith("metar_gap") for b in sig.blocked_by)


def test_gap_filter_allows_cold_metar(gap_cfg):
    vals = [85] * 10 + [92] * 3
    cold = obs([85], source="iem_metar", start=T0 - dt.timedelta(minutes=30))
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), cold)
    sig = evaluate(w, market(Strike("range", 88, 90)), gap_cfg)     # threshold 91, gap = -6
    assert sig is not None and sig.tradeable and sig.metar_gap == -6


def test_metar_not_yet_disseminated_is_invisible(gap_cfg):
    """A METAR valid 2 minutes before the fire is not readable yet: DISS = 300s."""
    vals = [85] * 10 + [92] * 3
    fire = T0 + dt.timedelta(minutes=12)
    late = obs([90], source="iem_metar", start=fire - dt.timedelta(minutes=2), lag_s=300)
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), late)
    sig = evaluate(w, market(Strike("range", 88, 90)), gap_cfg)
    assert sig is not None and sig.metar_gap is None
    assert "no_metar_published_at_fire" in sig.blocked_by


def test_volume_floor(cfg):
    vals = [85] * 10 + [92] * 3
    cold = obs([85], source="iem_metar", start=T0 - dt.timedelta(minutes=30))
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), cold)
    sig = evaluate(w, market(Strike("range", 88, 90), vol=1500.0), cfg)
    assert sig is not None and not sig.tradeable
    assert any(b.startswith("volume_") for b in sig.blocked_by)


def test_entry_cost_sides():
    m = market(Strike("gt", 90), bid=0.30, ask=0.44)
    assert entry_cost_cents(m, 1.0) == pytest.approx(44.0)
    assert entry_cost_cents(m, 0.0) == pytest.approx(70.0)


# ---------------------------------------------------------------- invariants

def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        Obs("MIA", dt.datetime(2026, 7, 18, 12, 0), T0, 85.0, "iem_1min")


def test_fetch_before_valid_rejected():
    with pytest.raises(ValueError):
        Obs("MIA", T0, T0 - dt.timedelta(seconds=1), 85.0, "iem_1min")


def test_window_rejects_lookahead():
    with pytest.raises(ValueError):
        ObsWindow("MIA", T0, obs([85, 86], lag_s=600))


def test_signal_timestamps_ordered(cfg):
    vals = [85] * 10 + [92] * 3
    cold = obs([85], source="iem_metar", start=T0 - dt.timedelta(minutes=30))
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), cold)
    sig = evaluate(w, market(Strike("range", 88, 90)), cfg)
    assert sig.fire_valid_time <= sig.fire_fetch_time <= sig.signal_time
    assert 0.0 < sig.entry_cost_cents < 85.0


def test_despike_window_span_is_reported(cfg):
    """'3-of-10min' is ten SAMPLES in the frozen code. On a clean 1-minute feed that is
    nine minutes of span; on a gappy one it is not, and the log has to show which."""
    vals = [85] * 10 + [92] * 3
    cold = obs([85], source="iem_metar", start=T0 - dt.timedelta(minutes=30))
    w = ObsWindow("MIA", T0 + dt.timedelta(hours=6), obs(vals), cold)
    sig = evaluate(w, market(Strike("range", 88, 90)), cfg)
    assert sig.despike_window_s == 9 * 60          # ten samples, one minute apart

    gappy = list(obs(vals[:10])) + list(obs(vals[10:], start=T0 + dt.timedelta(hours=3)))
    w2 = ObsWindow("MIA", T0 + dt.timedelta(hours=6), tuple(gappy), cold)
    sig2 = evaluate(w2, market(Strike("range", 88, 90)), cfg)
    assert sig2.despike_window_s > 2 * 3600        # same rule, a very different ten minutes
