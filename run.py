#!/usr/bin/env python3
"""Entry point. Mode comes from config.yaml (`demo` by default); --mode overrides it.

  python3 run.py trade                      # run whatever TRADING_MODE says (the service)
  python3 run.py demo                       # simulated execution, dashboard, no credentials
  python3 run.py demo-replay --start 2026-08-19 --end 2026-08-20
                                            # same pipeline, driven by the frozen backtest
  python3 run.py status                     # health, one screen
  python3 run.py dashboard                  # serve the operator view only
  python3 run.py booklog                    # the order-book collector
  python3 run.py start [--mode demo]        # start the trader (simulated modes only)
  python3 run.py stop                       # halt file, then stop the trader
  python3 run.py discord-bot                # the Discord control surface (separate process)
  python3 run.py notify-test                # prove the webhook works
  python3 run.py halt / resume              # emergency stop / clear it
  python3 run.py preflight                  # the evidence live trading requires
  python3 run.py arm-live --hours 6         # arm live trading, expiring, config-bound
  python3 run.py paper                      # Phase 0 paper mode: intents only
  python3 run.py micro-pilot                # real orders, hard-capped at 5 / $250
  python3 run.py live                       # the pilot. Refuses unless armed.
  python3 run.py replay --start 2026-06-27 --end 2026-08-24
  python3 run.py export-orders > orders.json
  python3 run.py show-config
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import getpass
import json
import os
import sys

from wxbot import arming
from wxbot import config as cfgmod
from wxbot.env import load_dotenv
from wxbot.execution import ArmingRefused
from wxbot.harness import Harness
from wxbot.kalshi import KalshiClient, KalshiError
from wxbot.oplog import OpLog
from wxbot.pnl import Trade, totals
from wxbot.store import Store

COMMANDS = ["trade", "demo", "demo-replay", "paper", "micro-pilot", "live", "replay",
            "export-orders", "show-config", "drill", "drill-stats", "status", "dashboard",
            "booklog", "halt", "resume", "preflight", "arm-live", "disarm-live",
            "positions", "start", "stop", "discord-bot", "notify-test"]

# `trade` deliberately has no entry: it takes its mode from TRADING_MODE (or config.yaml)
# rather than from the command line, so the systemd unit has one fixed ExecStart and the
# mode lives in exactly one place -- /etc/weathertest/env.
MODE_FOR = {"demo": "demo", "demo-replay": "demo", "paper": "paper",
            "micro-pilot": "micro_pilot", "live": "live"}


def db_path(cfg, demo: bool = False, mode: str | None = None) -> str:
    """One journal per exchange, and one more for simulation.

    A demo-exchange fill must never count toward a production position, a notional cap or
    the error tripwire -- and a *simulated* fill must never appear in a reconciliation
    against either real account. Three databases, separated by construction rather than by
    a query filter that someone will one day forget.
    """
    mode = mode or cfg.mode
    if mode == "demo":
        return cfg.get("storage", "sim_db_path", default="state/wxbot-sim.sqlite3")
    key = "demo_db_path" if demo else "db_path"
    return cfg.get("storage", key, default="state/wxbot.sqlite3")


def _print_status(cfg) -> int:
    from wxbot.status import read_snapshot
    snap = read_snapshot(cfg)
    c = snap.get("components", {})
    r = snap.get("risk", {})
    p = snap.get("pnl", {})
    ct = snap.get("counters", {})

    def line(k, v):
        print(f"  {k:<26} {v}")

    print(f"\nWEATHERTRADER  {snap.get('status', '?').upper()}")
    print(f"MODE           {snap.get('mode', '?')}"
          + ("   (simulated: no code path to a real order)"
             if not snap.get("can_place_real_orders") else "   *** REAL ORDERS ENABLED ***"))
    print(f"\nSYSTEM")
    for name, key in (("Weather Feed", "weather_feed"), ("Kalshi API", "kalshi_api"),
                      ("Booklogger", "booklog"), ("Signal Engine", "signal_engine")):
        comp = c.get(key, {})
        line(name, f"{comp.get('status', 'unknown').upper():<9} {comp.get('detail', '')}")
    t = snap.get("trader", {})
    line("Trading loop", f"{t.get('status', 'unknown').upper():<9} {t.get('detail', '')}")

    b = c.get("booklog", {})
    print(f"\nBOOKLOG")
    line("days collected", f"{b.get('days_collected')} / {b.get('days_required')} "
                           f"({b.get('days_remaining')} to go)")
    line("today", f"{(b.get('today_bytes') or 0) / 1e6:.1f} MB, last write {b.get('last_write')}")
    line("directory", b.get("dir"))

    print(f"\nRISK")
    line("max per signal", f"{r.get('per_signal_contracts')} contracts")
    line("max per city-day", f"{r.get('per_city_day_contracts')} contracts")
    line("daily notional cap", f"${r.get('daily_notional_cap_usd')}")
    line("remaining capacity", f"${r.get('notional_remaining_usd')}")
    line("daily loss breaker", f"${r.get('daily_loss_breaker_usd')}")
    line("stale signal timeout", f"{r.get('stale_signal_seconds')}s")
    line("kill switch", str(r.get("kill_switch_level", "?")).upper())
    line("error tripwire", f"{r.get('error_fires')} errors / {r.get('settled_fires')} settled")
    line("EMERGENCY STOP", "HALTED — " + str(r.get("halt_reason"))
         if r.get("halted") else "clear")

    if p:
        print(f"\nP&L ({p.get('portfolio_day')})")
        line("realised today", f"${p.get('realized_today_usd')}")
        line("realised total", f"${p.get('realized_total_usd')}")
        line("unrealised", f"${p.get('unrealized_usd')}")
        line("open positions", f"{p.get('open_positions')} "
                               f"(${p.get('open_deployed_usd')} deployed)")
        line("wins / losses", f"{p.get('wins')} / {p.get('losses')}")

    print(f"\nCOUNTERS")
    line("signals / tradeable", f"{ct.get('signals')} / {ct.get('signals_tradeable')}")
    line("orders / rejected", f"{ct.get('orders')} / {ct.get('orders_rejected')}")
    line("risk refusals", ct.get("risk_refusals"))
    line("errors", ct.get("errors"))
    line("uptime", snap.get("uptime"))
    line("version / config", f"{snap.get('version')} / {str(snap.get('config_sha256'))[:12]}")
    for o in snap.get("env_overrides", []):
        line("override", o)
    print()
    return 0 if snap.get("status") in ("healthy", "degraded", "sleeping", "unknown") else 1


def main(argv: list[str] | None = None) -> int:
    load_dotenv(os.environ.get("WX_ENV_FILE", ".env"))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=COMMANDS)
    ap.add_argument("--config", default=os.environ.get("WX_CONFIG", "config.yaml"))
    ap.add_argument("--mode", choices=list(cfgmod.MODES),
                    help="override config.yaml's mode for this run")
    ap.add_argument("--iterations", type=int, default=None, help="sweeps before exiting")
    ap.add_argument("--dry-run", action="store_true",
                    help="trading modes: sign and construct every order, print it, send none")
    ap.add_argument("--demo", action="store_true",
                    help="run against Kalshi's DEMO EXCHANGE, with demo credentials and a "
                         "separate journal (not the same thing as `demo` mode, which is "
                         "simulated execution against production market data)")
    ap.add_argument("--no-dashboard", action="store_true",
                    help="do not serve the operator view from the trading process")
    ap.add_argument("--host", help="dashboard bind address (default 127.0.0.1)")
    ap.add_argument("--port", type=int, help="dashboard port (default 8787)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--hours", type=float, default=arming.DEFAULT_ARM_HOURS,
                    help="arm-live: how long the arming stays valid")
    ap.add_argument("--note", default="", help="arm-live: why, for the record")
    ap.add_argument("--yes", action="store_true",
                    help="arm-live: skip the typed confirmation (for a non-interactive "
                         "runbook only -- every other lock still applies)")
    ap.add_argument("--reason", default="operator halt", help="halt: why, for the record")
    ap.add_argument("--start", help="replay start date (YYYY-MM-DD)")
    ap.add_argument("--end", help="replay end date (YYYY-MM-DD)")
    ap.add_argument("--series", nargs="*", help="restrict replay to these series tickers")
    a = ap.parse_args(argv)

    mode = a.mode or MODE_FOR.get(a.command)
    try:
        cfg = cfgmod.load(a.config, mode=mode)
    except ValueError as e:
        print(f"configuration refused: {e}", file=sys.stderr)
        return 2

    # ---------------------------------------------------------------- inspect
    if a.command == "show-config":
        print(json.dumps({"path": cfg.path, "sha256": cfg.sha256,
                          "env_overrides": list(cfg.env_overrides), **cfg.raw},
                         indent=2, default=str))
        return 0

    if a.command == "status":
        if a.json:
            from wxbot.status import read_snapshot
            snap = read_snapshot(cfg)
            print(json.dumps(snap, indent=2, default=str))
            return 0 if snap.get("status") in ("healthy", "degraded", "sleeping") else 1
        return _print_status(cfg)

    if a.command == "demo-replay":
        from wxbot.demoreplay import run as replay_demo
        from wxbot.status import status_path
        if not (a.start and a.end):
            a.start = a.end = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        store = Store(db_path(cfg, mode="demo"))
        log = OpLog(cfg.get("storage", "log_dir", default="logs"), echo=False)
        print(f"\nDEMO REPLAY  {a.start} .. {a.end}  (mode DEMO, nothing is sent)\n"
              f"  the frozen rule, the frozen risk layer, simulated execution.\n"
              f"  fills assume the backtest's depth: Kalshi publishes no historical book,\n"
              f"  which is exactly what `run.py booklog` is collecting.\n")
        stats = replay_demo(cfg, store, log, dt.date.fromisoformat(a.start),
                            dt.date.fromisoformat(a.end),
                            tuple(a.series) if a.series else None,
                            status_path=status_path(cfg))
        print(f"\n  fires={stats['fires']} tradeable={stats['tradeable']} "
              f"approved={stats['approved']} risk_refused={stats['refused']} "
              f"simulated_fills={stats['filled']}")
        print(f"  wins={stats['wins']} losses={stats['losses']} "
              f"simulated net=${stats['net_usd']:+,.2f}  (DEPTH ASSUMED, NOT OBSERVED)")
        print(f"\n  see it: python3 run.py dashboard   then open "
              f"http://127.0.0.1:{cfg.get('dashboard', 'port', default=8787)}/\n")
        return 0

    if a.command == "positions":
        from wxbot.execution import journal_modes
        from wxbot.portfolio import pnl_summary
        store = Store(db_path(cfg, a.demo))
        print(json.dumps(pnl_summary(store, cfg, journal_modes(cfg.mode)), indent=2,
                         default=str))
        return 0

    if a.command == "dashboard":
        from wxbot.dashboard import serve
        httpd, url = serve(cfg, a.host, a.port)
        print(f"dashboard on {url}  (mode {cfg.mode.upper()}; reading "
              f"{cfg.get('storage', 'status_path', default='state/status.json')})",
              file=sys.stderr, flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    if a.command == "booklog":
        from wxbot.booklog import run as booklog_run
        from wxbot.notify import from_config as build_notifier
        from wxbot.status import booklog_dir
        out = booklog_dir(cfg)
        log = OpLog(cfg.get("storage", "log_dir", default="logs"), echo=False)
        stations = {sta for sta, _tz in cfg.cities.values()}
        return booklog_run(out, list(cfg.cities), stations, log, iterations=a.iterations,
                           notifier=build_notifier(cfg, log))

    # ---------------------------------------------------------------- process control
    if a.command in ("start", "stop"):
        from wxbot.control import ControlError, TraderControl
        ctl = TraderControl(cfg)
        try:
            if a.command == "start":
                print(ctl.start(a.mode))
                print(f"  backend: {ctl.backend}   dashboard: "
                      f"http://127.0.0.1:{cfg.get('dashboard', 'port', default=8787)}/")
            else:
                print(ctl.stop(reason=a.reason))
                print("  resume with: python3 run.py resume && python3 run.py start")
        except ControlError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 3
        return 0

    if a.command == "discord-bot":
        import runpy
        sys.argv = [sys.argv[0]]
        runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "discord_bot.py"), run_name="__main__")
        return 0

    if a.command == "notify-test":
        from wxbot.notify import BLUE, DiscordPayload, from_config as build_notifier
        n = build_notifier(cfg)
        if not n.enabled:
            print("DISCORD_WEBHOOK_URL is not set (and config discord.webhook_url is "
                  "null). Notifications are a silent no-op, which is the default.",
                  file=sys.stderr)
            return 1
        n.send(DiscordPayload(
            "notify-test", "If you can read this, the webhook is wired.", BLUE,
            ({"name": "mode", "value": cfg.mode},
             {"name": "config", "value": cfg.sha256[:12]},
             {"name": "real orders", "value": "impossible" if cfg.simulated else "ENABLED"},
             {"name": "host", "value": __import__("socket").gethostname()})))
        n.close()
        print(json.dumps(n.stats(), indent=2))
        return 0 if n.sent else 2

    # ---------------------------------------------------------------- safety
    if a.command == "halt":
        p = arming.halt(cfg, a.reason)
        disarmed = arming.disarm(cfg)
        print(f"HALTED. {p} written; no order will be approved in any mode."
              + (" Live arming token removed." if disarmed else ""))
        print("Running processes pick this up on their next signal, without a restart.")
        print("Clear it with: python3 run.py resume")
        return 0

    if a.command == "resume":
        if arming.resume(cfg):
            print("halt file removed. Trading modes can approve orders again.")
            print("NOTE: live trading stays disarmed until you run `run.py arm-live`.")
        else:
            print("no halt file present; nothing to do.")
        return 0

    if a.command == "disarm-live":
        print("live arming token removed." if arming.disarm(cfg)
              else "no arming token present.")
        return 0

    if a.command in ("preflight", "arm-live"):
        from wxbot.preflight import render, run_preflight, summary
        store = Store(db_path(cfg, a.demo, mode="live"))
        want_live = a.command == "arm-live" or a.mode == "live" or cfg.mode == "live"
        checks = run_preflight(cfg, store=store, want_live=want_live)
        rep = summary(checks)
        if a.json:
            print(json.dumps(rep, indent=2, default=str))
        else:
            print(f"\nPREFLIGHT  config {cfg.sha256[:12]}  mode {cfg.mode}\n")
            print(render(checks))
        if a.command == "preflight":
            return 0 if not rep["failed_required"] else 1

        if rep["failed_required"]:
            print("\nREFUSING to arm live trading. Required checks failed:", file=sys.stderr)
            for name in rep["failed_required"]:
                print(f"  - {name}", file=sys.stderr)
            return 3
        if sys.stdin.isatty() and not a.yes:
            print("\nThis arms REAL MONEY orders at the frozen "
                  f"{cfg.risk.per_fire_contracts}-contract cap, for {a.hours:g}h, "
                  f"against config {cfg.sha256[:12]}.")
            if input("Type ARM to confirm: ").strip() != "ARM":
                print("aborted; nothing armed.", file=sys.stderr)
                return 1
        gate_open, passed, blocked = arming.live_gate(cfg, "live", True)
        env_blocked = [b for b in blocked if "LIVE_TRADING_ENABLED" in b]
        if env_blocked:
            print("\nREFUSING to arm: LIVE_TRADING_ENABLED is not exactly 'true' in this "
                  "environment.\nSet it in the service's environment (not just this shell) "
                  "and re-run.", file=sys.stderr)
            return 3
        tok = arming.write_token(cfg, a.hours, getpass.getuser(), rep, a.note)
        print(f"\nLIVE TRADING ARMED until {tok['expires_at']} "
              f"for config {cfg.sha256[:12]} only.")
        for name in rep["advisory_warnings"]:
            print(f"  ADVISORY (still unproven): {name}")
        print("\nStart the live loop with:  python3 run.py live")
        print("Stop everything with:      python3 run.py halt")
        return 0

    # ---------------------------------------------------------------- journal
    if a.command == "drill-stats":
        store = Store(db_path(cfg, a.demo))
        print(json.dumps(store.drill_stats(), indent=2, default=str))
        return 0

    if a.command == "drill":
        if not cfg.get("execution_drill", "enabled", default=False) and not a.dry_run:
            print("execution_drill.enabled is false in config; refusing to place orders.\n"
                  "Run with --dry-run to exercise construction only.", file=sys.stderr)
            return 2
        store = Store(db_path(cfg, a.demo, mode="micro_pilot"))
        log = OpLog(cfg.get("storage", "log_dir", default="logs"))
        try:
            client = KalshiClient.from_config(cfg, trading=not a.dry_run, demo=a.demo)
        except KalshiError as e:
            print(f"cannot start drill: {e}", file=sys.stderr)
            return 2
        from wxbot.drill import ExecutionDrill
        ExecutionDrill(cfg, store, client, log, dry_run=a.dry_run).run(cycles=a.iterations)
        return 0

    if a.command == "export-orders":
        store = Store(db_path(cfg, a.demo))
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

    # ---------------------------------------------------------------- the loop
    try:
        h = Harness(cfg, store=Store(db_path(cfg, a.demo)),
                    oplog=OpLog(cfg.get("storage", "log_dir", default="logs")),
                    dry_run=a.dry_run, demo=a.demo)
    except ArmingRefused as e:
        print(f"\nLIVE TRADING IS NOT ARMED.\n{e}\n\n"
              f"Run `python3 run.py preflight` to see what is missing, then\n"
              f"`python3 run.py arm-live` once every required check passes.\n",
              file=sys.stderr)
        return 4
    except KalshiError as e:
        print(f"cannot start {cfg.mode}: {e}", file=sys.stderr)
        return 2

    if cfg.mode == "micro_pilot" and not h.client.can_trade:
        print("micro-pilot needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH", file=sys.stderr)
        return 2

    serve_here = (cfg.get("dashboard", "in_process", default=True)
                  and not a.no_dashboard)
    if serve_here:
        from wxbot.dashboard import serve
        try:
            _httpd, url = serve(cfg, a.host, a.port, background=True)
            print(f"\n  dashboard: {url}   (mode {cfg.mode.upper()})\n",
                  file=sys.stderr, flush=True)
        except OSError as e:
            print(f"  dashboard not started: {e}", file=sys.stderr, flush=True)

    h.run(iterations=a.iterations)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
