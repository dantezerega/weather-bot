#!/usr/bin/env python3
"""Regenerate the starting configuration's economics on the CURRENT fire set.

Every dollar figure in PRECOMMIT came from a run that used final settled volume,
fractional contracts, and UTC day boundaries. The fire set has moved 38 -> 35 -> 32 since,
each time for a good reason, so those figures are stale. This recomputes them with:

  * fire-time volume (not settled volume)          -- AUDIT-lookahead.md A1
  * the -999 sentinel fires excluded                -- A3
  * whole contracts                                 -- A4
  * the per-city-day cap applied on the CITY's local calendar day  -- A7
  * the per-fire cap applied before the city-day cap, in fire order

Peak concurrent capital is computed minute by minute, because it is the denominator of
return-on-capital -- the only metric that made this strategy look worth running -- and
both whole-contract rounding and the city-day fix touch concurrency.

    python3 tools/economics.py --start 2026-06-27 --end 2026-08-24
    python3 tools/economics.py --start ... --end ... --gap-filter off   # the target config
"""
from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import json
import math
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod        # noqa: E402
from wxbot import replay                  # noqa: E402
from wxbot.feeds.http import get          # noqa: E402
from wxbot.pnl import Trade, totals       # noqa: E402
from wxbot.util import parse_utc          # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.expanduser("~/all_repos/weather-bot/state/cache/trades")


def consumed_liquidity(base: str, ticker: str, lo: int, hi: int, cost_c: float,
                       side: str, yes_bid: float) -> float:
    """Contracts that printed at our price or better between the fire and the exit window.

    This is the research fill proxy (depth.py), reproduced deliberately: it is a floor on
    what existed, not resting depth, and it is measured over a window whose length depends
    on how fast the market repriced (AUDIT-lookahead.md A3). Two weeks of booklog data
    replaces it; until then every size number here inherits its bias.
    """
    out, cursor, page = 0.0, "", 0
    while page < 20:
        q = {"ticker": ticker, "limit": 1000, "min_ts": lo, "max_ts": hi}
        if cursor:
            q["cursor"] = cursor
        body = get(f"{base}/markets/trades?{urllib.parse.urlencode(q)}", 45,
                   os.path.join(CACHE, f"{ticker}_{lo}_{hi}_p{page}.json"), min_cache_bytes=20)
        d = json.loads(body)
        rows = d.get("trades", [])
        for x in rows:
            yp = float(x["yes_price_dollars"])
            if (side == "yes" and yp * 100 <= cost_c) or (side == "no" and yp >= yes_bid):
                out += float(x["count_fp"])
        cursor = d.get("cursor") or ""
        page += 1
        if not cursor or not rows:
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--gap-filter", choices=["on", "off"], default="on")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--hold-hours", type=float, default=2.0,
                    help="capital release window when a market's close time is unknown")
    ap.add_argument("--per-fire-cap", type=int, help="override risk.per_fire_contracts")
    ap.add_argument("--city-day-cap", type=int, help="override risk.per_city_day_contracts")
    ap.add_argument("--label", help="label for the output file and header")
    a = ap.parse_args()

    cfg = cfgmod.load(a.config)
    if a.gap_filter == "off":
        cfg = dataclasses.replace(cfg, signal=dataclasses.replace(
            cfg.signal, gap_filter_enabled=False))
    base = cfg.get("kalshi", "base_url")
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)

    fires = [(s, m) for s, m in replay.replay_range(cfg, start, end) if s.tradeable]
    fires.sort(key=lambda x: x[0].fire_valid_time)
    print(f"tradeable fires, current definitions: {len(fires)}", file=sys.stderr)

    per_fire = a.per_fire_cap or cfg.risk.per_fire_contracts
    per_city_day = a.city_day_cap or cfg.risk.per_city_day_contracts
    used: dict[tuple[str, str], int] = collections.defaultdict(int)

    trades: list[Trade] = []
    events: dict[int, float] = collections.defaultdict(float)   # minute -> capital delta
    rows = []
    for sig, market in fires:
        ts = int(sig.fire_valid_time.timestamp())
        yes_bid = 1.0 - sig.entry_cost_cents / 100 if sig.side == "no" else 0.0
        fill = consumed_liquidity(base, sig.ticker, ts, ts + int(a.hold_hours * 3600),
                                  sig.entry_cost_cents, sig.side, yes_bid)

        # caps, in the order the live risk layer applies them
        city_day = cfg.city_day(sig.station, sig.fire_valid_time)
        room = per_city_day - used[(sig.station, city_day)]
        want = min(fill, per_fire)                       # before the city-day cap
        size = int(math.floor(min(want, max(room, 0))))
        if size <= 0:
            continue
        used[(sig.station, city_day)] += size

        won = (market["result"] == "yes") == (sig.side == "yes")
        t = Trade(sig.ticker, size, sig.entry_cost_cents, won)
        trades.append(t)

        close = market.get("close_time")
        exit_ts = int(parse_utc(close).timestamp()) if close else ts + int(a.hold_hours * 3600)
        exit_ts = max(exit_ts, ts + 60)
        events[ts // 60] += t.deployed
        events[exit_ts // 60] -= t.deployed
        rows.append({"ticker": sig.ticker, "station": sig.station, "city_day": city_day,
                     "portfolio_day": cfg.portfolio_day(sig.fire_valid_time), "fire_ts": ts,
                     "cost_c": round(sig.entry_cost_cents, 1), "fill_proxy": round(fill, 1),
                     "size": size, "won": won, "net": round(t.net, 2),
                     "lost_to_flooring": round(want - math.floor(want), 2),
                     "lost_to_city_day_cap": round(max(want - size - (want - math.floor(want)), 0.0), 1),
                     "capped_per_fire": fill > per_fire,
                     "deployed": round(t.deployed, 2), "exit_ts": exit_ts})

    cur = peak = 0.0
    peak_min = None
    for minute in sorted(events):
        cur += events[minute]
        if cur > peak:
            peak, peak_min = cur, minute

    s = totals(trades)
    label = "starting config (gap <= -4)" if a.gap_filter == "on" else "unfiltered rule"
    print(f"\n=== {label}, per-fire cap {per_fire}, city-day cap {per_city_day}, "
          f"regenerated {dt.date.today()} ===")
    print(f"  trades                    : {s['n']}   losers {s['losers']} "
          f"({100 * s['losers'] / s['n']:.1f}%)" if s["n"] else "  no trades")
    print(f"  contracts                 : {sum(t.contracts for t in trades):,.0f}")
    print(f"  cumulative deployed       : ${s['deployed']:,.0f}")
    print(f"  gross                     : ${s['gross']:+,.0f}")
    print(f"  fees                      : ${s['fees']:,.0f}")
    print(f"  NET                       : ${s['net']:+,.0f}")
    print(f"  ROI on deployed           : {s['roi_pct']:+.1f}%")
    print(f"  PEAK CONCURRENT CAPITAL   : ${peak:,.0f}"
          + (f"  (at {dt.datetime.fromtimestamp(peak_min * 60, dt.UTC):%Y-%m-%d %H:%M}Z)"
             if peak_min else ""))
    print(f"  RETURN ON PEAK CAPITAL    : {100 * s['net'] / peak:+,.0f}%  over the sample"
          if peak else "  (no capital deployed)")
    # Two different statistics, and the loss breaker is calibrated against the second.
    # A per-city-day cap bounds one city; a regional heat pattern fires several at once.
    by_city_day: dict[tuple[str, str], float] = collections.defaultdict(float)
    by_portfolio_day: dict[str, float] = collections.defaultdict(float)
    cap_by_portfolio_day: dict[str, float] = collections.defaultdict(float)
    for r in rows:
        by_city_day[(r["station"], r["city_day"])] += r["net"]
        by_portfolio_day[r["portfolio_day"]] += r["net"]
        cap_by_portfolio_day[r["portfolio_day"]] += r["deployed"]
    worst_city = min(by_city_day.items(), key=lambda kv: kv[1]) if by_city_day else None
    worst_port = min(by_portfolio_day.items(), key=lambda kv: kv[1]) if by_portfolio_day else None
    if worst_city:
        print(f"  worst CITY-day            : ${worst_city[1]:+,.0f} "
              f"({worst_city[0][0]} on {worst_city[0][1]})")
    if worst_port:
        n_cities = len({r["station"] for r in rows if r["portfolio_day"] == worst_port[0]})
        print(f"  worst PORTFOLIO day       : ${worst_port[1]:+,.0f} on {worst_port[0]} "
              f"across {n_cities} cities")
        losing = sorted(v for v in by_portfolio_day.values() if v < 0)
        print(f"  losing portfolio days     : {len(losing)} of {len(by_portfolio_day)}"
              + (f"   2nd worst ${losing[1]:+,.0f}" if len(losing) > 1 else ""))
        breaker = cfg.risk.daily_loss_breaker_usd
        print(f"  vs loss breaker ${breaker:,.0f}      : "
              f"{'BREACHED' if -worst_port[1] >= breaker else 'not reached'} "
              f"(worst day is {100 * -worst_port[1] / breaker:.0f}% of it)")
        peak_day = max(cap_by_portfolio_day.items(), key=lambda kv: kv[1])
        print(f"  most capital in one day   : ${peak_day[1]:,.0f} on {peak_day[0]} "
              f"(daily notional cap ${cfg.risk.per_day_notional_usd or 0:,.0f})")
    sizes = sorted(t.contracts for t in trades)
    if sizes:
        print(f"  size per trade            : min {sizes[0]:.0f} "
              f"med {sizes[len(sizes) // 2]:.0f} max {sizes[-1]:.0f}")
        print(f"  trades capped by per-fire : {sum(1 for r in rows if r['capped_per_fire'])}")
        print(f"  trades cut by city-day cap: "
              f"{sum(1 for r in rows if r['lost_to_city_day_cap'] > 0)}  "
              f"({sum(r['lost_to_city_day_cap'] for r in rows):,.0f} contracts)")
        print(f"  contracts lost to flooring: "
              f"{sum(r['lost_to_flooring'] for r in rows):.1f}")

    tag = a.label or f"gap{a.gap_filter}_fire{per_fire}"
    out = os.path.join(HERE, f"economics_{tag}.json")
    with open(out, "w") as f:
        json.dump({"config": label, "sha256": cfg.sha256, "generated": str(dt.date.today()),
                   "totals": s, "peak_capital": peak, "trades": rows}, f, indent=1)
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
