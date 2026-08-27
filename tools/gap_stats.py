#!/usr/bin/env python3
"""Regenerate PRECOMMIT's statistical claims about the metar_gap filter.

PRECOMMIT argues -- correctly, and in the safe direction -- that the gap filter is NOT
demonstrated to beat the unfiltered rule. Every number in that argument (logistic coef
+0.168, SE 0.159, z=+1.06, p=0.29; the bin table; the rule-of-three bound; the temporal
split) appears only in prose: `grep -l "logistic\\|regress\\|coef\\|binom" *.py` over the
research repo returns nothing. This computes them from the fire set so the argument has a
script behind it.

Stdlib only: logistic regression by Newton-Raphson (IRLS), normal tail by erf.

    python3 tools/gap_stats.py            # uses tools/volume_lookahead_gapoff.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

HERE = os.path.dirname(os.path.abspath(__file__))


def logistic_fit(x: list[float], y: list[int], iters: int = 50) -> tuple[float, float, float, float]:
    """Fit P(y=1) = sigmoid(b0 + b1*x). Returns (b1, se1, z, two-sided p).

    Newton-Raphson on the 2x2 system; the information matrix is inverted in closed form.
    """
    b0 = b1 = 0.0
    for _ in range(iters):
        s00 = s01 = s11 = g0 = g1 = 0.0
        for xi, yi in zip(x, y):
            p = 1.0 / (1.0 + math.exp(-(b0 + b1 * xi)))
            w = p * (1 - p)
            r = yi - p
            g0 += r
            g1 += r * xi
            s00 += w
            s01 += w * xi
            s11 += w * xi * xi
        det = s00 * s11 - s01 * s01
        if abs(det) < 1e-12:
            break
        d0 = (s11 * g0 - s01 * g1) / det
        d1 = (s00 * g1 - s01 * g0) / det
        b0 += d0
        b1 += d1
        if max(abs(d0), abs(d1)) < 1e-10:
            break
    se1 = math.sqrt(s00 / det) if det else float("nan")
    z = b1 / se1 if se1 else float("nan")
    p = math.erfc(abs(z) / math.sqrt(2))
    return b1, se1, z, p


def zero_event_upper_95(n: int) -> float:
    """Exact one-sided 95% upper bound on an event rate after n trials with zero events:
    1 - 0.05**(1/n). PRECOMMIT's 7.6% on 38 trades is this, not the 3/n approximation
    (which gives 7.9%) -- worth matching, since the two diverge fastest at small n."""
    return 1 - 0.05 ** (1 / n) if n else float("nan")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fires", default=os.path.join(HERE, "volume_lookahead_gapoff.json"))
    a = ap.parse_args()
    rows = json.load(open(a.fires))["rows"]
    rows = [r for r in rows if r["passes_at_fire"] and r["metar_gap"] is not None
            and r["metar_gap"] > -100]                 # drop the -999 sentinel fires
    print(f"fires (unfiltered rule, fire-time volume, gap known): {len(rows)}")
    print(f"losers: {sum(not r['won'] for r in rows)} "
          f"({100 * sum(not r['won'] for r in rows) / len(rows):.1f}%)")

    x = [float(r["metar_gap"]) for r in rows]
    y = [0 if r["won"] else 1 for r in rows]           # model P(loss)
    b1, se, z, p = logistic_fit(x, y)
    print(f"\nlogistic regression of loss on metar_gap:")
    print(f"  coef {b1:+.3f}   SE {se:.3f}   z {z:+.2f}   p {p:.2f}")
    print(f"  PRECOMMIT prose: coef +0.168, SE 0.159, z=+1.06, p=0.29")

    print("\nbins (PRECOMMIT: 0/12, 0/9, 0/17 | 11.7%, 12.4%, 8.4%):")
    for lo, hi in ((-99, -6), (-6, -5), (-5, -4), (-4, -3), (-3, -2), (-2, 99)):
        sub = [r for r in rows if lo <= r["metar_gap"] < hi]
        if not sub:
            continue
        losers = sum(not r["won"] for r in sub)
        print(f"  gap [{lo:>3},{hi:>3}) n={len(sub):3d} losers={losers:2d} "
              f"err={100 * losers / len(sub):5.1f}%")

    filtered = [r for r in rows if r["metar_gap"] <= -4]
    losers = sum(not r["won"] for r in filtered)
    base = 100 * sum(not r["won"] for r in rows) / len(rows)
    print(f"\ngap <= -4 subset: n={len(filtered)} losers={losers}")
    if losers == 0:
        bound = 100 * zero_event_upper_95(len(filtered))
        print(f"  zero-event upper 95% bound: {bound:.1f}%   base rate: {base:.1f}%")
        print(f"  The bound sits {'above' if bound > base else 'below'} the base rate by "
              f"{abs(bound - base):.1f} pts. This is not a test of a difference: a zero "
              f"count over {len(filtered)} trades is consistent with the base rate, and "
              f"consistent with a much lower one.")

    print("\ntemporal split of the filtered subset:")
    for label, lo, hi in (("Jul", dt.date(2026, 7, 1), dt.date(2026, 8, 1)),
                          ("Aug", dt.date(2026, 8, 1), dt.date(2026, 9, 1))):
        sub = [r for r in filtered
               if lo <= dt.datetime.fromtimestamp(r["fire_ts"], dt.UTC).date() < hi]
        print(f"  {label}: {sum(not r['won'] for r in sub)}/{len(sub)}")

    out = os.path.join(HERE, "gap_stats.json")
    with open(out, "w") as f:
        json.dump({"n": len(rows), "coef": b1, "se": se, "z": z, "p": p,
                   "filtered_n": len(filtered), "filtered_losers": losers,
                   "zero_event_upper_95": zero_event_upper_95(len(filtered)),
                   "base_rate_pct": base}, f, indent=1)
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
