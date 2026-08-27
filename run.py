#!/usr/bin/env python3
"""Entry point. Mode comes from config.yaml; --mode overrides it for one run.

  python3 run.py paper                      # live loop, logs intents, sends nothing
  python3 run.py micro-pilot                # live loop, real orders, hard-capped
  python3 run.py replay --start 2026-06-27 --end 2026-08-24
  python3 run.py export-orders > orders.json
  python3 run.py show-config
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import sys

from wxbot import config as cfgmod
from wxbot.harness import Harness
from wxbot.kalshi import KalshiClient, KalshiError
from wxbot.oplog import OpLog
from wxbot.pnl import Trade, totals
from wxbot.store import Store


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["paper", "micro-pilot", "replay", "export-orders",
                                        "show-config", "drill", "drill-stats"])
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--iterations", type=int, default=None, help="sweeps before exiting")
    ap.add_argument("--dry-run", action="store_true",
                    help="micro-pilot: sign and construct every order, print it, send none")
    ap.add_argument("--start", help="replay start date (YYYY-MM-DD)")
    ap.add_argument("--end", help="replay end date (YYYY-MM-DD)")
    ap.add_argument("--series", nargs="*", help="restrict replay to these series tickers")
    a = ap.parse_args(argv)

    cfg = cfgmod.load(a.config)

    if a.command == "show-config":
        print(json.dumps({"path": cfg.path, "sha256": cfg.sha256, **cfg.raw}, indent=2,
                         default=str))
        return 0

    if a.command == "drill-stats":
        store = Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
        print(json.dumps(store.drill_stats(), indent=2, default=str))
        return 0

    if a.command == "drill":
        from wxbot.drill import ExecutionDrill
        if not cfg.get("execution_drill", "enabled", default=False) and not a.dry_run:
            print("execution_drill.enabled is false in config; refusing to place orders.\n"
                  "Run with --dry-run to exercise construction only.", file=sys.stderr)
            return 2
        store = Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
        log = OpLog(cfg.get("storage", "log_dir", default="logs"))
        try:
            client = KalshiClient.from_config(cfg, trading=not a.dry_run)
        except KalshiError as e:
            print(f"cannot start drill: {e}", file=sys.stderr)
            return 2
        from wxbot.drill import ExecutionDrill as _ED
        _ED(cfg, store, client, log, dry_run=a.dry_run).run(cycles=a.iterations)
        return 0

    if a.command == "export-orders":
        store = Store(cfg.get("storage", "db_path", default="state/wxbot.sqlite3"))
        json.dump(store.export_orders(), sys.stdout, indent=1, default=str)
        return 0

    if a.command == "replay":
        if not (a.start and a.end):
            ap.error("replay needs --start and --end")
        from wxbot import replay as rp
        cfg = dataclasses.replace(cfg, mode="replay")
        start = dt.date.fromisoformat(a.start)
        end = dt.date.fromisoformat(a.end)
        fires = rp.replay_range(cfg, start, end, tuple(a.series) if a.series else None)
        trades, blocked = [], 0
        for sig, market in fires:
            won = (market["result"] == "yes") == (sig.side == "yes")
            print(f"{sig.fire_valid_time:%Y-%m-%d %H:%M}Z {sig.ticker:28s} {sig.side:3s} "
                  f"{sig.entry_cost_cents:5.1f}c gap={str(sig.metar_gap):>4s} "
                  f"{'TRADE' if sig.tradeable else 'skip '} {'win' if won else 'LOSS'} "
                  f"{'' if sig.tradeable else ','.join(sig.blocked_by)}")
            if sig.tradeable:
                trades.append(Trade(sig.ticker, cfg.risk.per_fire_contracts,
                                    sig.entry_cost_cents, won))
            else:
                blocked += 1
        fired = len(fires)
        sleeping = sum(1 for s, _ in fires if s.sleeping)
        print(f"\nfires={fired} tradeable={len(trades)} blocked={blocked} "
              f"sleeping_fraction={sleeping / fired:.3f}" if fired else "no fires")
        if trades:
            t = totals(trades)
            print(f"at cap {cfg.risk.per_fire_contracts}/fire (NOT a fill model): "
                  f"deployed=${t['deployed']:,.0f} net=${t['net']:+,.0f} "
                  f"losers={t['losers']} roi={t['roi_pct']:+.1f}%")
        return 0

    mode = "paper" if a.command == "paper" else "micro_pilot"
    cfg = dataclasses.replace(cfg, mode=mode)
    try:
        h = Harness(cfg, oplog=OpLog(cfg.get("storage", "log_dir", default="logs")),
                    dry_run=a.dry_run)
    except KalshiError as e:
        print(f"cannot start {mode}: {e}", file=sys.stderr)
        return 2
    if mode == "micro_pilot" and not h.client.can_trade:
        print("micro-pilot needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH", file=sys.stderr)
        return 2
    h.run(iterations=a.iterations)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
