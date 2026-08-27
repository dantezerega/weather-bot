#!/usr/bin/env python3
"""Print the error-rate tripwire thresholds, and where the live record stands against them.

The thresholds in config.yaml come from here. They are exact one-sided binomial bounds
against the assumed error rate, so "stop" means the observed count would occur less than
`stop_alpha` of the time if the backtest's rate were the true one -- not that it feels like
a lot. Computed and pinned before there is money on them, which is the only time such a
number gets set honestly.

    python3 tools/error_tripwire.py                # the table, and the live position
    python3 tools/error_tripwire.py --rate 0.15    # what a worse true rate would imply
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod          # noqa: E402
from wxbot.risk import binomial_upper_k     # noqa: E402
from wxbot.store import Store               # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--rate", type=float)
    a = ap.parse_args()
    cfg = cfgmod.load(a.config)
    e = cfg.error_tripwire
    rate = a.rate if a.rate is not None else e.assumed_error_rate

    print(f"assumed error rate {rate:.3f}   halve at alpha={e.halve_alpha}, "
          f"stop at alpha={e.stop_alpha}   no verdict under {e.min_settled_fires} fires\n")
    print(f"{'settled':>8} {'expected':>9} {'halve at':>9} {'stop at':>8} {'stop rate':>10}")
    for n in (25, 50, 75, 100, 150, 200, 300, 400, 600):
        kh = binomial_upper_k(n, rate, e.halve_alpha)
        ks = binomial_upper_k(n, rate, e.stop_alpha)
        mark = "  <- first verdict" if n == e.min_settled_fires else ""
        print(f"{n:>8} {n * rate:>9.1f} {kh:>9} {ks:>8} {ks / n:>9.1%}{mark}")

    store = Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
    settled, lost = store.error_counts()
    print(f"\nlive record: {lost}/{settled} settled fires")
    if settled < e.min_settled_fires:
        print(f"  {e.min_settled_fires - settled} more settled fires before the tripwire "
              f"has a verdict.")
    else:
        kh = binomial_upper_k(settled, rate, e.halve_alpha)
        ks = binomial_upper_k(settled, rate, e.stop_alpha)
        state = "STOP" if lost >= ks else ("HALVE" if lost >= kh else "ok")
        print(f"  halve at {kh}, stop at {ks}  ->  {state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
