#!/usr/bin/env python3
"""Re-ask the adverse-selection question against RESTING depth.

PRECOMMIT: "losers offered 27x more size than winners." That finding justifies the entire
cap structure, and it is both unregenerable by any script and computed on the consumed-
liquidity proxy -- contracts that printed after the fire, in a window whose length depends
on how fast the market repriced (AUDIT-lookahead.md A3). Prints are not the book.

booklog.py now records real order books every 30s. This measures the same question against
them: at each fire, how much size was actually RESTING at our price or better, and does
that size differ between fires that went on to win and fires that lost.

Refuses to conclude on less than the configured minimum coverage -- the whole point is to
stop trusting a number nobody can regenerate, not to mint another one from four days of
data.

    python3 tools/adverse_selection.py --days 14
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod        # noqa: E402
from wxbot import replay                  # noqa: E402
from wxbot.store import Store             # noqa: E402

BOOKLOG = os.path.expanduser("~/all_repos/weathertest/booklog")
MIN_DAYS = 14
MIN_FIRES = 20


def load_books(days: int) -> dict[str, list[tuple[int, list, list]]]:
    """{ticker: [(ts, yes_levels, no_levels)]}, ascending. Levels are [[price, qty], ...]
    in dollars, as booklog writes them."""
    out: dict[str, list[tuple[int, list, list]]] = collections.defaultdict(list)
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).date().isoformat()
    files = sorted(f for f in glob.glob(os.path.join(BOOKLOG, "*.jsonl.gz"))
                   if os.path.basename(f)[:10] >= cutoff)
    for path in files:
        with gzip.open(path, "rt") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue                        # a torn last line after a kill
                if "k" not in r:
                    continue                        # a METAR arrival row
                out[r["k"]].append((int(r["t"]), r.get("y") or [], r.get("n") or []))
    for v in out.values():
        v.sort()
    return out, files


def offer_levels(yes_levels: list, no_levels: list, side: str) -> list:
    """The side of the book we would have to lift.

    Kalshi quotes both sides as bids. A NO bid at p is a YES offer at 1-p, and a YES bid at
    p is a NO offer at 1-p -- so buying YES lifts the `no` array and buying NO lifts the
    `yes` array. Once the right array is chosen the price arithmetic is the same for both.
    """
    return no_levels if side == "yes" else yes_levels


def resting_at_or_better(levels: list, cost_cents: float) -> float:
    """Contracts resting at our price or better on the side we would lift."""
    return sum(float(q) for p, q in levels
               if (1.0 - float(p)) * 100 <= cost_cents + 1e-9)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--force", action="store_true", help="report on insufficient data anyway")
    a = ap.parse_args()

    cfg = cfgmod.load(a.config)
    books, files = load_books(a.days)
    print(f"booklog files in window: {len(files)}   markets with books: {len(books)}")
    if len(files) < MIN_DAYS and not a.force:
        print(f"\nNOT ENOUGH DATA: {len(files)} days of book log, need {MIN_DAYS}.")
        print("The point of this tool is to stop trusting a number nobody can regenerate,")
        print("not to mint a new one from a few days. Re-run when booklog has two weeks.")
        return 1

    store = Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
    start = (dt.datetime.now(dt.UTC) - dt.timedelta(days=a.days)).date()
    end = dt.datetime.now(dt.UTC).date()

    fires = []
    for sig, market in replay.replay_range(cfg, start, end):
        if not sig.tradeable or market.get("result") not in ("yes", "no"):
            continue
        won = (market["result"] == "yes") == (sig.side == "yes")
        fires.append((sig, won))
    print(f"settled tradeable fires in window: {len(fires)}")
    if len(fires) < MIN_FIRES and not a.force:
        print(f"NOT ENOUGH FIRES: {len(fires)}, need {MIN_FIRES}.")
        return 1

    rows = []
    for sig, won in fires:
        snaps = books.get(sig.ticker) or []
        ts = int(sig.fire_valid_time.timestamp())
        before = [s for s in snaps if s[0] <= ts]
        if not before:
            continue
        t, yes_levels, no_levels = before[-1]
        levels = offer_levels(yes_levels, no_levels, sig.side)
        rows.append({"ticker": sig.ticker, "won": won, "cost_c": sig.entry_cost_cents,
                     "resting": resting_at_or_better(levels, sig.entry_cost_cents),
                     "book_age_s": ts - t})
    if not rows:
        print("no fire had a book snapshot before it; nothing to say.")
        return 1

    def summarise(label, sub):
        if not sub:
            return
        v = sorted(r["resting"] for r in sub)
        med = v[len(v) // 2]
        print(f"  {label:9s} n={len(sub):4d}  median resting {med:8.0f}  "
              f"mean {sum(v) / len(v):8.0f}  p90 {v[int(len(v) * .9)]:8.0f}")
        return med

    print(f"\nresting size at our price or better, at the fire ({len(rows)} fires):")
    med_w = summarise("winners", [r for r in rows if r["won"]])
    med_l = summarise("losers", [r for r in rows if not r["won"]])
    if med_w and med_l:
        print(f"\n  losers were offered {med_l / med_w:.1f}x the size of winners "
              f"(PRECOMMIT prose, on consumed liquidity: 27x)")
        print("  If this holds on resting depth it is a real result and the cap structure")
        print("  stands. If it does not, the cap rests on a proxy that did not survive.")

    ages = sorted(r["book_age_s"] for r in rows)
    print(f"\n  book snapshot age at fire: med {ages[len(ages) // 2]}s "
          f"p90 {ages[int(len(ages) * .9)]}s  (booklog sweeps every 30s)")

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adverse_selection.json")
    with open(out, "w") as f:
        json.dump({"days": a.days, "files": len(files), "rows": rows}, f, indent=1)
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
