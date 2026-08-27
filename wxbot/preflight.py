"""Preflight: the evidence required before live trading can be armed.

Each check answers one question with a fact, not an opinion, and each is either REQUIRED
(arming refuses without it) or ADVISORY (arming proceeds and says so). The report is
embedded verbatim in the arming token, so the record of *why* live was armed lives next to
the arming itself.

Nothing here sends an order. The order path is proven by `run.py drill --dry-run`
(constructed and signed, discarded at the socket) and by `tools/signer_walkthrough.py`,
which is the only thing that has ever proven Kalshi accepts our signature.
"""
from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field

from . import arming
from .execution import DemoExecutor, OrderRequest
from .kalshi import KalshiClient, KalshiError
from .status import BOOKLOG_DAYS_REQUIRED, booklog_health, read_snapshot
from .util import now_utc


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True
    data: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return ("PASS" if self.ok else ("FAIL" if self.required else "WARN"))


def _check(name, required, fn) -> Check:
    try:
        ok, detail, data = fn()
        return Check(name, ok, detail, required, data or {})
    except Exception as e:                                        # noqa: BLE001
        return Check(name, False, f"{type(e).__name__}: {e}", required)


def run_preflight(cfg, store=None, want_live: bool = True) -> list[Check]:
    checks: list[Check] = []

    # 1 -- configuration -----------------------------------------------------
    def config():
        r = cfg.risk
        return True, (f"{os.path.basename(cfg.path)} sha256={cfg.sha256[:12]} "
                      f"mode={cfg.mode} per_fire={r.per_fire_contracts} "
                      f"city_day={r.per_city_day_contracts} "
                      f"notional=${r.per_day_notional_usd} loss=${r.daily_loss_breaker_usd} "
                      f"stale={r.max_signal_age_s}s"), {"sha256": cfg.sha256}
    checks.append(_check("risk limits loaded", True, config))

    # 2 -- the frozen rule is still the frozen rule --------------------------
    def frozen():
        s = cfg.signal
        want = {"despike_n": 3, "despike_m": 10, "haircut_f": 0, "entry_cost_max_cents": 85}
        got = {k: getattr(s, k) for k in want}
        return got == want, f"3-of-10 despike, haircut 0, entry < 85c: {got}", got
    checks.append(_check("frozen strategy unchanged", True, frozen))

    # 3 -- daily notional cap is set (unset means the risk layer refuses) -----
    def notional():
        cap = cfg.risk.per_day_notional_usd
        return cap is not None, ("unset: the risk layer refuses every order" if cap is None
                                 else f"${cap:,.0f}/day"), {"cap": cap}
    checks.append(_check("daily notional cap set", True, notional))

    # 4 -- emergency stop is clear -------------------------------------------
    def halt():
        h, why = arming.halted(cfg)
        return not h, ("clear" if not h else f"HALT file present: {why}"), {}
    checks.append(_check("emergency stop clear", True, halt))

    # 5 -- logs are writable --------------------------------------------------
    def logs():
        d = os.path.abspath(os.path.expanduser(cfg.get("storage", "log_dir", default="logs")))
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".preflight")
        with open(probe, "w") as f:
            f.write(now_utc().isoformat())
        os.remove(probe)
        return True, f"{d} is writable", {"dir": d}
    checks.append(_check("logs writable", True, logs))

    # 6 -- demo execution actually executes -----------------------------------
    def demo_exec():
        book = {"yes_dollars": [["0.40", "500"]], "no_dollars": [["0.55", "500"]]}
        req = OrderRequest("preflight", "KXTEST", "NYC", "yes", 50, 45, "demo", cfg.sha256)
        res = DemoExecutor(cfg).execute(req, book)
        return (res.status == "filled" and res.filled_contracts == 50 and not res.sent,
                f"simulated {res.status} {res.filled_contracts:.0f}@{res.avg_fill_cents}c, "
                f"nothing sent", {"status": res.status})
    checks.append(_check("demo execution works", True, demo_exec))

    # 7 -- weather feed freshness --------------------------------------------
    def feed():
        snap = read_snapshot(cfg)
        wf = snap.get("components", {}).get("weather_feed", {})
        last = wf.get("last_observation")
        return wf.get("status") in ("healthy", "degraded"), \
            f"{wf.get('status')}: {wf.get('detail')} (last observation {last})", wf
    checks.append(_check("weather data fresh", True, feed))

    # 8 -- the trading loop is actually running -------------------------------
    def trader():
        snap = read_snapshot(cfg)
        t = snap.get("trader", {})
        return t.get("status") == "healthy", \
            f"{t.get('status')}: {t.get('detail')}", t
    checks.append(_check("application running (fresh status snapshot)", True, trader))

    # 9 -- booklog is collecting, and how far along it is ---------------------
    b = booklog_health(cfg)
    checks.append(Check("booklog collecting", b["status"] in ("healthy", "sleeping"),
                        f"{b['status']}: {b['detail']}", True, b))
    checks.append(Check(f"booklog has {BOOKLOG_DAYS_REQUIRED} days (depth gate)",
                        b["days_collected"] >= BOOKLOG_DAYS_REQUIRED,
                        f"{b['days_collected']}/{BOOKLOG_DAYS_REQUIRED} days collected; "
                        f"{b['days_remaining']} remaining. HANDOFF.md §10.1: at cap 50 the "
                        f"cap binds on 76% of fires, so the backtest assumes 50 contracts "
                        f"were resting at the touch three times in four. Until this is "
                        f"answered, sizing is an assumption.", False, b))

    if not want_live:
        return checks

    # 10 -- credentials, signer, connectivity ---------------------------------
    def creds():
        c = KalshiClient.from_config(cfg, trading=True)
        req = c.build_request("GET", "/portfolio/balance")
        return (c.can_trade and req["signed"]),\
            f"key {str(c.key_id)[:8]}… loaded, request signs over {req['signed_path']}", \
            {"key_id_prefix": str(c.key_id)[:8]}
    checks.append(_check("credentials + signer", True, creds))

    def public():
        c = KalshiClient.from_config(cfg)
        series = next(iter(cfg.cities))
        ms = c.markets(series, status="open")
        return bool(ms), f"{len(ms)} open {series} markets readable", {"markets": len(ms)}
    checks.append(_check("Kalshi market data reachable", True, public))

    def account():
        c = KalshiClient.from_config(cfg, trading=True)
        bal = c.balance()
        cents = float(bal.get("balance") or 0)
        return True, (f"authenticated; balance ${cents / 100:,.2f}"), {"balance_cents": cents}
    checks.append(_check("Kalshi authenticated read", True, account))

    def funded():
        c = KalshiClient.from_config(cfg, trading=True)
        cents = float(c.balance().get("balance") or 0)
        need = 369.0            # HANDOFF.md §5: peak capital of the cap-50 pilot
        return cents / 100 >= need, \
            f"${cents / 100:,.2f} against the pilot's ~${need:,.0f} peak capital", \
            {"balance_usd": cents / 100, "needed_usd": need}
    checks.append(_check("account funded for the pilot", False, funded))

    def order_shape():
        """The v2 contract, constructed and signed, discarded at the socket. This is the
        check that would have caught the HTTP 410 (BUGS.md F6) before a real send."""
        c = KalshiClient.from_config(cfg, trading=True)
        out = c.create_order("KXTEST-26AUG27-B80.5", "no", 1, 40, "preflight-dryrun",
                             dry_run=True)["dry_run"]
        body = out["body"]
        ok = (out["url"].endswith("/portfolio/events/orders") and body["side"] == "ask"
              and body["price"] == "0.6000" and out["signed"])
        return ok, (f"{out['method']} {out['url'].rsplit('/', 3)[-3:] and out['url'][-30:]} "
                    f"side={body['side']} price={body['price']} count={body['count']} "
                    f"signed={out['signed']} -- constructed, signed, NOT sent"), body
    checks.append(_check("v2 order construction + signing (dry run)", True, order_shape))

    if store is not None:
        def reconcile_clean():
            from .reconcile import reconcile
            c = KalshiClient.from_config(cfg, trading=True)
            r = reconcile(store, c, cfg)
            return r.ok, (f"{r.checked} tickers checked, {len(r.unexplained)} unexplained, "
                          f"{len(r.settled)} settled-and-unswept"), \
                {"unexplained": [str(m) for m in r.unexplained]}
        checks.append(_check("journal reconciles with the exchange", True, reconcile_clean))

    return checks


def summary(checks: list[Check]) -> dict:
    return {
        "generated_at": now_utc().isoformat(),
        "passed": sum(1 for c in checks if c.ok),
        "failed_required": [c.name for c in checks if not c.ok and c.required],
        "advisory_warnings": [c.name for c in checks if not c.ok and not c.required],
        "checks": [{"name": c.name, "result": c.label, "detail": c.detail,
                    "required": c.required} for c in checks],
    }


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks) + 2
    lines = []
    for c in checks:
        lines.append(f"  [{c.label}] {c.name.ljust(width)} {c.detail}")
    req = [c for c in checks if not c.ok and c.required]
    adv = [c for c in checks if not c.ok and not c.required]
    lines.append("")
    lines.append(f"  {sum(1 for c in checks if c.ok)}/{len(checks)} passed, "
                 f"{len(req)} required failure(s), {len(adv)} advisory warning(s)")
    return "\n".join(lines)
