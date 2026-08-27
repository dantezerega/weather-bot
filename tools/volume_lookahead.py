#!/usr/bin/env python3
"""Bug #7: `volume > 2000` is a fire-time predicate fed a settled-outcome number.

Every research fire path skips markets with `volume_fp <= 2000`, but `volume_fp` on a
settled market is its FINAL volume -- the whole day's trading, most of it after the fire.
Markets that end up heavily traded are disproportionately ones that stayed contested, so
the filter selects the sample partly on how the day turned out.

This reconstructs cumulative volume as it stood at each fire minute, from the 1-minute
candles (`volume_fp` per candle, summed from market open to the fire), re-runs the frozen
rule with the filter applied to that number instead, and diffs the fire sets.

    python3 tools/volume_lookahead.py --start 2026-06-27 --end 2026-08-24
    python3 tools/volume_lookahead.py --start ... --end ... --gap-filter off

Writes tools/volume_lookahead.json for the record.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod          # noqa: E402
from wxbot import replay                    # noqa: E402
from wxbot.feeds.http import get            # noqa: E402
from wxbot.pnl import Trade, totals         # noqa: E402

CACHE = os.path.expanduser("~/all_repos/weather-bot/state/cache/candles_open")


def cumulative_volume(series: str, ticker: str, fire_ts: int, day: dt.date,
                      base: str) -> float:
    """Volume traded in this market up to and including the fire minute.

    The research candle cache only spans fire-3h .. fire+9h, which would understate the
    number, so this pulls the full window from the day before the market's date (markets
    list a day ahead) through the fire minute, into its own cache.
    """
    start = int(dt.datetime.combine(day - dt.timedelta(days=2), dt.time(), tzinfo=dt.UTC).timestamp())
    q = {"start_ts": start, "end_ts": fire_ts, "period_interval": 60}   # hourly is enough
    body = get(f"{base}/series/{series}/markets/{ticker}/candlesticks?{urllib.parse.urlencode(q)}",
               timeout=45, cache_path=os.path.join(CACHE, f"{ticker}_{fire_ts}.json"),
               min_cache_bytes=20)
    total = 0.0
    for c in json.loads(body).get("candlesticks", []):
        if int(c["end_period_ts"]) <= fire_ts:
            total += float(c.get("volume_fp") or 0)
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--gap-filter", choices=["on", "off"], default="on")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--series", nargs="*")
    a = ap.parse_args()

    cfg = cfgmod.load(a.config)
    base = cfg.get("kalshi", "base_url")
    # the rule, with the volume floor removed entirely: we need every fire, then we apply
    # the two volume definitions to the same set.
    novol = dataclasses.replace(cfg, mode="replay", signal=dataclasses.replace(
        cfg.signal, min_market_volume=-1.0,
        gap_filter_enabled=(a.gap_filter == "on")))

    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    fires = replay.replay_range(novol, start, end, tuple(a.series) if a.series else None)
    print(f"rule fires with no volume floor: {len(fires)}", file=sys.stderr)

    floor = cfg.signal.min_market_volume
    rows = []
    for i, (sig, market) in enumerate(fires, 1):
        if not sig.tradeable:                     # blocked by cost or gap: volume is moot
            continue
        fire_ts = int(sig.fire_valid_time.timestamp())
        day = dt.datetime.strptime(sig.ticker.split("-")[1], "%y%b%d").date()
        try:
            vol_at_fire = cumulative_volume(sig.series, sig.ticker, fire_ts, day, base)
        except Exception as e:                    # noqa: BLE001
            print(f"  candles({sig.ticker}) failed: {e}", file=sys.stderr)
            continue
        final = float(market.get("volume_fp") or market.get("volume") or 0)
        rows.append({
            "ticker": sig.ticker, "series": sig.series, "fire_ts": fire_ts,
            "cost_c": round(sig.entry_cost_cents, 1), "metar_gap": sig.metar_gap,
            "won": (market["result"] == "yes") == (sig.side == "yes"),
            "volume_final": final, "volume_at_fire": round(vol_at_fire, 2),
            "share_before_fire": round(vol_at_fire / final, 4) if final else None,
            "passes_final": final > floor, "passes_at_fire": vol_at_fire > floor,
        })
        if i % 25 == 0:
            print(f"  {i}/{len(fires)}", file=sys.stderr)

    both = [r for r in rows if r["passes_final"] and r["passes_at_fire"]]
    only_final = [r for r in rows if r["passes_final"] and not r["passes_at_fire"]]
    only_fire = [r for r in rows if r["passes_at_fire"] and not r["passes_final"]]
    neither = [r for r in rows if not r["passes_final"] and not r["passes_at_fire"]]

    print(f"\ngap filter: {a.gap_filter}   tradeable fires priced: {len(rows)}")
    print(f"  pass both definitions            : {len(both)}")
    print(f"  pass FINAL only (lookahead adds) : {len(only_final)}  losers={sum(not r['won'] for r in only_final)}")
    print(f"  pass FIRE-TIME only (lookahead drops): {len(only_fire)}  losers={sum(not r['won'] for r in only_fire)}")
    print(f"  pass neither                     : {len(neither)}")

    shares = sorted(r["share_before_fire"] for r in rows if r["share_before_fire"] is not None)
    if shares:
        p = lambda q: shares[int((len(shares) - 1) * q)]
        print(f"\n  share of a market's final volume that had traded by fire time: "
              f"p10={p(.1):.2f} med={p(.5):.2f} p90={p(.9):.2f}")

    def pnl(label, subset):
        if not subset:
            return
        t = [Trade(r["ticker"], 500, r["cost_c"], r["won"]) for r in subset]
        s = totals(t)
        print(f"  {label:34s} n={s['n']:3d} losers={s['losers']:2d} "
              f"err={100*s['losers']/s['n']:5.1f}% net@cap500=${s['net']:+,.0f} roi={s['roi_pct']:+.1f}%")

    print("\nat a flat 500 contracts (not a fill model -- for comparing sets only):")
    pnl("final-volume filter (as researched)", both + only_final)
    pnl("fire-time volume filter (honest)", both + only_fire)
    pnl("no volume filter at all", rows)
    pnl("the lookahead-only markets", only_final)

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "volume_lookahead.json")
    with open(out, "w") as f:
        json.dump({"gap_filter": a.gap_filter, "start": a.start, "end": a.end,
                   "floor": floor, "rows": rows}, f, indent=1)
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
