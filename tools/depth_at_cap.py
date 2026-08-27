#!/usr/bin/env python3
"""Was the cap actually resting at our price when the rule fired?

At cap 500 the consumed-liquidity proxy usually was not the binding constraint -- the cap
was. At cap 50 the cap binds on 76% of fires, which means every backtested fill now assumes
50 contracts were reliably available at the touch. That is a much smaller assumption than
500, and more likely true, but it is untested and it is now load-bearing for three quarters
of the fire set rather than a minority of it. If it fails, the strategy does not work at any
size.

The proxy cannot answer this: it counts contracts that PRINTED after the fire, which is a
floor on liquidity and a window whose length depends on how fast the market repriced.
booklog records the real book every 30s. This asks it directly.

    python3 tools/depth_at_cap.py --caps 5 25 50 100 500

Refuses to conclude on less than two weeks of book log, like tools/adverse_selection.py.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod                                  # noqa: E402
from wxbot import replay                                            # noqa: E402
from adverse_selection import (MIN_DAYS, MIN_FIRES, load_books,     # noqa: E402
                               offer_levels, resting_at_or_better)


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided Fisher exact p for the 2x2 table [[a,b],[c,d]]. Stdlib only."""
    n = a + b + c + d
    if n == 0:
        return float("nan")
    def prob(x):
        return (math.comb(a + b, x) * math.comb(c + d, a + c - x)) / math.comb(n, a + c)
    lo = max(0, a + c - (c + d))
    hi = min(a + b, a + c)
    observed = prob(a)
    return min(1.0, sum(prob(x) for x in range(lo, hi + 1) if prob(x) <= observed + 1e-12))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--caps", type=int, nargs="+", default=[5, 25, 50, 100, 500])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    cfg = cfgmod.load(a.config)
    books, files = load_books(a.days)
    print(f"booklog files in window: {len(files)}   markets with books: {len(books)}")
    if len(files) < MIN_DAYS and not a.force:
        print(f"\nNOT ENOUGH DATA: {len(files)} days of book log, need {MIN_DAYS}.")
        print("This question is the gate on the whole size assumption; a partial answer")
        print("from four days would be worse than none. Re-run when booklog has two weeks.")
        return 1

    start = (dt.datetime.now(dt.UTC) - dt.timedelta(days=a.days)).date()
    end = dt.datetime.now(dt.UTC).date()
    fires = [(s, m) for s, m in replay.replay_range(cfg, start, end, require_settled=False)
             if s.tradeable]
    print(f"tradeable fires in window: {len(fires)}")
    if len(fires) < MIN_FIRES and not a.force:
        print(f"NOT ENOUGH FIRES: {len(fires)}, need {MIN_FIRES}.")
        return 1

    rows = []
    for sig, market in fires:
        snaps = [s for s in books.get(sig.ticker, []) if s[0] <= int(sig.fire_valid_time.timestamp())]
        if not snaps:
            continue
        t, yes_levels, no_levels = snaps[-1]
        levels = offer_levels(yes_levels, no_levels, sig.side)
        won = (None if market.get("result") not in ("yes", "no")
               else (market["result"] == "yes") == (sig.side == "yes"))
        rows.append({"ticker": sig.ticker, "cost_c": sig.entry_cost_cents, "won": won,
                     "resting": resting_at_or_better(levels, sig.entry_cost_cents),
                     "book_age_s": int(sig.fire_valid_time.timestamp()) - t})
    if not rows:
        print("no fire had a book snapshot before it; nothing to say.")
        return 1

    v = sorted(r["resting"] for r in rows)
    p = lambda q: v[int((len(v) - 1) * q)]
    print(f"\nresting size at our price or better, at the fire ({len(rows)} fires):")
    print(f"  p10={p(.1):8.0f}  p25={p(.25):8.0f}  med={p(.5):8.0f}  "
          f"p75={p(.75):8.0f}  p90={p(.9):8.0f}")
    print("\n  cap    fires the book could fill      median shortfall when it could not")
    for cap in sorted(a.caps):
        ok = [r for r in rows if r["resting"] >= cap]
        short = sorted(cap - r["resting"] for r in rows if r["resting"] < cap)
        med_short = short[len(short) // 2] if short else 0
        print(f"  {cap:>4}   {len(ok):4d}/{len(rows)} ({100 * len(ok) / len(rows):5.1f}%)"
              f"                {med_short:8.0f}")

    ages = sorted(r["book_age_s"] for r in rows)
    print(f"\n  book snapshot age at fire: med {ages[len(ages) // 2]}s "
          f"p90 {ages[int(len(ages) * .9)]}s   (booklog sweeps every 30s)")
    print("\nRead this against the print proxy, which said 50 was available on 76% of fires")
    print("and 500 on 39%. The proxy is a floor: resting depth should be at least as good.")
    print("If it is materially worse, the proxy was measuring the reprice, not liquidity.")

    # ---------------------------------------------------------------- pre-registered
    # Registered 2026-08-27, BEFORE the data exists, so it is asked once rather than found
    # by scanning. On the print proxy the 96 thinnest fires contained zero losers against 43
    # in the other 304 -- which is what the 27x adverse-selection finding predicts at the
    # fire level: size shows up when you are wrong. But the proxy counts trades between the
    # fire and the reprice, so "thin" partly means "repriced fast", which makes it circular.
    # Resting depth at the fire minute is not circular. If the asymmetry survives here, it
    # is a fire-time-observable filter with a mechanism behind it -- everything the gap
    # filter was not. One question, one cut, stated in advance:
    #
    #   Split fires at the median resting depth. Is the error rate in the deep half higher
    #   than in the thin half? Report both rates, the counts, and a two-sided Fisher exact
    #   p. No other cut, no other threshold, no search over cutpoints.
    settled = [r for r in rows if r.get("won") is not None]
    if settled:
        med = sorted(r["resting"] for r in settled)[len(settled) // 2]
        thin = [r for r in settled if r["resting"] <= med]
        deep = [r for r in settled if r["resting"] > med]
        def rate(sub):
            bad = sum(1 for r in sub if not r["won"])
            return bad, len(sub), (100 * bad / len(sub) if sub else float("nan"))
        tb, tn, tr = rate(thin)
        db, dn, dr = rate(deep)
        print(f"\nPRE-REGISTERED: does resting depth predict loss? (median split at {med:.0f})")
        print(f"  thin half: {tb}/{tn} errors ({tr:.1f}%)")
        print(f"  deep half: {db}/{dn} errors ({dr:.1f}%)")
        print(f"  Fisher exact (two-sided): p = {fisher_exact(tb, tn - tb, db, dn - db):.4f}")
        print("  On the print proxy this asymmetry was 0/96 thin vs 43/304 deep.")

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "depth_at_cap.json")
    with open(out, "w") as f:
        json.dump({"days": a.days, "files": len(files), "rows": rows}, f, indent=1)
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
