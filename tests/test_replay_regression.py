"""Replay reproduces the research record exactly, or the port is wrong.

Everything here runs the live bot's own evaluate() through wxbot/replay.py against the
IEM archive. The fixtures are the research repo's own JSON outputs.
"""
from __future__ import annotations

import datetime as dt
import dataclasses
import json
import os

import pytest

from wxbot import config as cfgmod
from wxbot import replay
from wxbot.pnl import Trade, totals
from wxbot.signal import evaluate
from wxbot.strikes import parse_strike
from wxbot.feeds.iem import IEMArchiveFeed

from .conftest import RESEARCH, fixture_json

FULL = os.environ.get("WX_FULL_REPLAY") == "1"


def variant(cfg, **kw):
    return dataclasses.replace(cfg, signal=dataclasses.replace(cfg.signal, **kw))


def day_of(ticker: str) -> dt.date:
    return dt.datetime.strptime(ticker.split("-")[1], "%y%b%d").date()


# ------------------------------------------------------------------ sensor spikes

SPIKES = [
    # (ticker, station, tz, fire time of the RAW rule, settled result)
    ("KXHIGHMIA-26JUL18-B90.5", "MIA", "America/New_York", "2026-07-18T07:34:00+00:00", "yes"),
    ("KXHIGHNY-26JUL31-B84.5", "NYC", "America/New_York", "2026-07-31T18:15:00+00:00", "yes"),
]


@pytest.mark.parametrize("ticker,station,tz,fire_iso,result", SPIKES)
def test_raw_rule_repeats_the_two_sensor_spike_errors(cfg, ticker, station, tz, fire_iso, result):
    """earlylock_h1.json: the raw running-max rule at haircut 1 made exactly two wrong
    calls in 60 days, both one-minute sensor spikes. Reproduce them, so that the despiked
    rule not making them means something."""
    raw = variant(cfg, despike_n=1, despike_m=1, haircut_f=1, gap_filter_enabled=False,
                  min_market_volume=-1)
    day = day_of(ticker)
    feed = IEMArchiveFeed(cache_dir=cfg.get("feeds", "cache_dir"), high_rate_lag_s=0,
                          metar_lag_s=cfg.signal.metar_dissemination_lag_s)
    kalshi = replay.ArchiveKalshi(cache_dir=cfg.get("feeds", "cache_dir"))
    window = replay.city_day_windows(feed, station, tz, day, day)[day]
    market = next(m for m in kalshi.markets(ticker.split("-")[0]) if m["ticker"] == ticker)
    strike = parse_strike(market["title"])
    probe = replay._placeholder(ticker, ticker.split("-")[0], station, strike,
                                window.as_of, float(market.get("volume_fp") or 0))
    sig = evaluate(window, probe, raw)
    assert sig is not None, "raw rule should have fired on the spike"
    assert sig.fire_valid_time.isoformat() == fire_iso
    assert market["result"] == result
    assert (market["result"] == "yes") != (sig.side == "yes"), "this call must be WRONG"


@pytest.mark.parametrize("ticker,station,tz,fire_iso,result", SPIKES)
def test_frozen_rule_does_not_fire_the_spike(cfg, ticker, station, tz, fire_iso, result):
    """3-of-10 / haircut 0 must not be fooled by a lone one-minute spike."""
    day = day_of(ticker)
    feed = IEMArchiveFeed(cache_dir=cfg.get("feeds", "cache_dir"), high_rate_lag_s=0,
                          metar_lag_s=cfg.signal.metar_dissemination_lag_s)
    kalshi = replay.ArchiveKalshi(cache_dir=cfg.get("feeds", "cache_dir"))
    window = replay.city_day_windows(feed, station, tz, day, day)[day]
    market = next(m for m in kalshi.markets(ticker.split("-")[0]) if m["ticker"] == ticker)
    strike = parse_strike(market["title"])
    probe = replay._placeholder(ticker, ticker.split("-")[0], station, strike,
                                window.as_of, float(market.get("volume_fp") or 0))
    sig = evaluate(window, probe, cfg)
    assert sig is None or (market["result"] == "yes") == (sig.side == "yes")


@pytest.mark.parametrize("ticker,station,tz,fire_iso,result", SPIKES)
def test_whole_spike_day_is_clean_under_the_frozen_rule(cfg, ticker, station, tz, fire_iso, result):
    day = day_of(ticker)
    series = ticker.split("-")[0]
    for sig, market in replay.replay_range(cfg, day, day, series_filter=(series,)):
        correct = (market["result"] == "yes") == (sig.side == "yes")
        assert correct, f"{sig.ticker} fired the wrong side at {sig.fire_valid_time}"


# ------------------------------------------------------------------ frozen fires

def gap_filtered_fixture(include_sentinel: bool = False):
    """The starting config's trades, from sep.json.

    sep.py records metar_gap = -999 - threshold when no METAR was published before the
    fire, so three rows carry a gap near -1075 and slip through a plain `gap <= -4`.
    hcdecide.py -- the script whose table PRECOMMIT quotes -- skips those fires instead
    (`if not pub or ...: continue`). The two readings differ by exactly these three MSP
    trades: 38 vs 35. See PHASE0.md, open question 2.
    """
    rows = [r for r in fixture_json("sep.json") if r["metar_gap"] <= -4]
    if not include_sentinel:
        rows = [r for r in rows if r["metar_gap"] > -100]
    rows.sort(key=lambda r: r["tk"])
    return rows


SENTINEL_TICKERS = ("KXHIGHTMIN-26JUL08-T78", "KXHIGHTMIN-26JUL31-T75",
                    "KXHIGHTMIN-26AUG04-T76")


def test_gap_filtered_set_size():
    """PRECOMMIT: the starting configuration is 38 trades / 60 days, 0 observed errors."""
    both = gap_filtered_fixture(include_sentinel=True)
    assert len(both) == 38
    assert sum(1 for r in both if not r["won"]) == 0
    sentinels = [r for r in both if r["metar_gap"] <= -100]
    assert len(sentinels) == 3
    assert tuple(sorted(r["tk"] for r in sentinels)) == tuple(sorted(SENTINEL_TICKERS))
    assert len(gap_filtered_fixture()) == 35


@pytest.mark.parametrize("ticker", SENTINEL_TICKERS)
def test_no_metar_fires_are_blocked_by_the_gap_filter(gap_cfg, ticker):
    """A fire with no METAR published yet has no gap to compare. The gap-filtered config
    refuses it (hcdecide.py behaviour); flipping gap_filter_requires_metar re-admits it,
    which is the 38-vs-35 decision."""
    series = ticker.split("-")[0]
    day = day_of(ticker)
    found = [(s, m) for s, m in replay.replay_range(gap_cfg, day, day, series_filter=(series,))
             if s.ticker == ticker]
    assert found, f"{ticker} did not fire in replay"
    sig, market = found[0]
    assert sig.metar_gap is None
    assert not sig.tradeable and "no_metar_published_at_fire" in sig.blocked_by
    assert (market["result"] == "yes") == (sig.side == "yes")     # it would have won

    permissive = variant(gap_cfg, gap_filter_requires_metar=False)
    sig2 = [s for s, _m in replay.replay_range(permissive, day, day, series_filter=(series,))
            if s.ticker == ticker][0]
    assert "no_metar_published_at_fire" not in sig2.blocked_by
    # KXHIGHTMIN-26AUG04-T76 is separately one of the 13 markets that only cleared the
    # volume floor AFTER the fire (580 traded by fire time, 4,776 by settlement), so under
    # fire-time volume it stays blocked for a second, unrelated reason.
    assert sig2.tradeable or all(b.startswith("volume_") for b in sig2.blocked_by)


@pytest.mark.parametrize("i", range(35 if FULL else 6))
def test_replay_reproduces_research_fire(gap_cfg, i):
    """Fire minute, entry cost and metar_gap must match the research record exactly.

    Six by default; WX_FULL_REPLAY=1 runs all 38 (slower, fetches the 1-minute archive).
    """
    row = gap_filtered_fixture()[i]
    ticker = row["tk"]
    series = ticker.split("-")[0]
    day = day_of(ticker)
    found = [(s, m) for s, m in replay.replay_range(gap_cfg, day, day, series_filter=(series,))
             if s.ticker == ticker]
    assert found, f"{ticker} did not fire in replay"
    sig, _market = found[0]
    assert int(sig.fire_valid_time.timestamp()) == row["t_in"]
    assert sig.entry_cost_cents == pytest.approx(row["cost_c"], abs=0.06)
    assert sig.metar_gap == row["metar_gap"]
    assert sig.tradeable, f"{ticker} blocked by {sig.blocked_by}"


# ------------------------------------------------------------------ P&L arithmetic

def research_fills() -> dict[str, float]:
    fills: dict[str, float] = {}
    for name in ("depth.json", "oos_backup.json"):
        for r in fixture_json(name):
            fills[r["tk"]] = r.get("fill", r.get("fill_contracts", 0))
    return fills


def gap_filtered_trades(cap: int, include_sentinel: bool = False) -> list[Trade]:
    fills = research_fills()
    return [Trade(r["tk"], min(fills.get(r["tk"], r["size"]), cap), r["cost_c"], r["won"])
            for r in gap_filtered_fixture(include_sentinel)]


@pytest.mark.parametrize("include_sentinel,n,lo,med,hi,net", [
    # Sizes are floored to whole contracts, which the research fill model did not do
    # (it produced trades of 51.8 contracts). Fractional research values in brackets.
    (True, 38, 1.45, 43.20, 346.86, 2710.97),    # sep.json reading, "38 trades" [2716.30]
    (False, 35, 1.45, 46.33, 346.86, 2654.28),   # hcdecide.py reading, shipped [2659.17]
])
def test_pnl_matches_research_for_the_starting_config(gap_cfg, include_sentinel, n, lo, med, hi, net):
    """Per-trade P&L of the frozen starting config at the PRECOMMIT cap of 500, in the
    research scripts' own arithmetic (research fill sizes, ceil-rounded 7% fee)."""
    trades = gap_filtered_trades(gap_cfg.risk.per_fire_contracts, include_sentinel)
    nets = sorted(round(t.net, 2) for t in trades)
    assert len(trades) == n
    assert nets[0] == lo                         # smallest winner: 2 contracts at 26c
    assert nets[len(nets) // 2] == med           # median trade
    assert nets[-1] == hi                        # largest winner
    tot = totals(trades)
    assert tot["losers"] == 0
    assert tot["net"] == pytest.approx(sum(t.net for t in trades))   # sums to total
    # per-trade rounding vs total rounding differs by cents; that is all that is allowed
    assert tot["net"] == pytest.approx(net, abs=0.02)


def test_every_entry_cost_inside_the_ceiling(gap_cfg):
    for r in gap_filtered_fixture(include_sentinel=True):
        assert 0 < r["cost_c"] < gap_cfg.signal.entry_cost_max_cents


def test_contracts_are_whole_numbers():
    """You cannot buy 0.8 of a contract. The research fill model produced fractional
    sizes; flooring them is a real haircut on small fires, not a rounding cosmetic."""
    t = Trade("X", 51.8, 2.0, True)
    assert t.contracts == 51 and t.requested_contracts == 51.8
    assert round(t.net, 2) == 49.91
    assert round(Trade("X", 51.8, 2.0, True).deployed, 4) == round(51 * 0.02, 4)
    assert Trade("X", 0.6, 40.0, True).contracts == 0        # sub-contract fill is no trade


def test_fee_matches_research_formula(research):
    import math
    from wxbot.util import fee
    for c in (1, 5, 37, 178.96, 500):
        for p in (0.02, 0.26, 0.5, 0.79, 0.84):
            assert fee(c, p) == math.ceil(0.07 * c * p * (1 - p) * 100) / 100


# ------------------------------------------------------------------ hand-reconciled trades
#
# These two are from the UNFILTERED haircut-0 configuration (424 fires), not the
# gap-filtered starting config -- the starting config has no losers at all, so the
# -$332.97 trade cannot come from it. Both are excluded live by the gap filter
# (gap -3 and -2, ceiling -4).

HAND = [
    # ticker, unfiltered-config fire ts, entry cost c, metar_gap, won, research size, net $
    ("KXHIGHNY-26AUG14-T85", 1786729920, 65.0, -3, False, 500.0, -332.97),
    # 51.8 research contracts floor to 51: +$50.68 becomes +$49.91
    ("KXHIGHPHIL-26AUG17-B87.5", 1787001600, 2.0, -2, True, 51.8, 49.91),
]


@pytest.mark.parametrize("ticker,fire_ts,cost,gap,won,size,net", HAND)
def test_hand_reconciled_trade(gap_cfg, ticker, fire_ts, cost, gap, won, size, net):
    unfiltered = variant(gap_cfg, gap_filter_enabled=False)
    series = ticker.split("-")[0]
    day = day_of(ticker)
    found = [(s, m) for s, m in replay.replay_range(unfiltered, day, day, series_filter=(series,))
             if s.ticker == ticker]
    assert found, f"{ticker} did not fire in replay"
    sig, market = found[0]
    assert int(sig.fire_valid_time.timestamp()) == fire_ts
    assert sig.entry_cost_cents == pytest.approx(cost, abs=0.06)
    assert sig.metar_gap == gap
    assert ((market["result"] == "yes") == (sig.side == "yes")) is won
    assert round(Trade(ticker, size, cost, won).net, 2) == net
    # and the frozen starting config must skip both: gap > -4
    blocked = replay.replay_range(gap_cfg, day, day, series_filter=(series,))
    hit = [s for s, _m in blocked if s.ticker == ticker]
    assert hit and not hit[0].tradeable and any(b.startswith("metar_gap") for b in hit[0].blocked_by)
