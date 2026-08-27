"""Boot-time reconciliation: local journal against Kalshi's positions.

Phase 1 rule: on boot, reconcile before trading. On an unexplained mismatch, refuse to
trade, alert, exit non-zero. The journal is the thing every risk limit counts against, so
a journal that disagrees with the exchange is a risk layer enforcing fiction.

A settled market is not a mismatch: the exchange closes the position and pays out, while
the journal still records the fill. Those are classified separately -- until settlement
ingestion lands (Phase 2) they are expected, and they are still printed, because "expected"
is exactly the label under which a real break would hide.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config
from .kalshi import KalshiClient, KalshiError
from .store import Store

TRADING_MODES = ("micro_pilot", "live")


@dataclass
class Mismatch:
    ticker: str
    local: float
    remote: float
    reason: str

    def __str__(self) -> str:
        return (f"{self.ticker:28s} local {self.local:+.0f} vs exchange {self.remote:+.0f} "
                f"({self.reason})")


@dataclass
class Reconciliation:
    local: dict[str, float] = field(default_factory=dict)
    remote: dict[str, float] = field(default_factory=dict)
    unexplained: list[Mismatch] = field(default_factory=list)
    settled: list[Mismatch] = field(default_factory=list)
    checked: int = 0

    @property
    def ok(self) -> bool:
        return not self.unexplained


def local_positions(store: Store, modes: tuple[str, ...] = TRADING_MODES) -> dict[str, float]:
    """Net contracts per ticker from filled orders. YES is positive, NO negative --
    the sign convention Kalshi's positions endpoint uses."""
    out: dict[str, float] = {}
    q = ("SELECT ticker, side, COALESCE(filled_contracts,0) f FROM orders "
         f"WHERE mode IN ({','.join('?' * len(modes))}) AND COALESCE(filled_contracts,0) > 0")
    for r in store.db.execute(q, modes):
        out[r["ticker"]] = out.get(r["ticker"], 0.0) + (r["f"] if r["side"] == "yes" else -r["f"])
    for r in store.db.execute("SELECT ticker, COALESCE(filled_contracts,0) f FROM drill_orders "
                              "WHERE COALESCE(filled_contracts,0) > 0"):
        out[r["ticker"]] = out.get(r["ticker"], 0.0) + r["f"]      # drill only ever buys yes
    return {k: v for k, v in out.items() if v}


def remote_positions(client: KalshiClient) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in client.positions():
        pos = float(p.get("position") or p.get("position_fp") or 0)
        if pos:
            out[p["ticker"]] = pos
    return out


def reconcile(store: Store, client: KalshiClient, cfg: Config) -> Reconciliation:
    r = Reconciliation(local=local_positions(store), remote=remote_positions(client))
    for ticker in sorted(set(r.local) | set(r.remote)):
        r.checked += 1
        loc, rem = r.local.get(ticker, 0.0), r.remote.get(ticker, 0.0)
        if loc == rem:
            continue
        reason = "unexplained"
        if rem == 0 and loc != 0:
            try:
                status = (client._request("GET", f"/markets/{ticker}")
                          .get("market", {}).get("status", "unknown"))
            except KalshiError:
                status = "unknown"
            if status in ("settled", "finalized", "closed"):
                reason = f"market {status}; settlement ingestion is Phase 2"
                r.settled.append(Mismatch(ticker, loc, rem, reason))
                continue
            reason = f"exchange has no position; market is {status}"
        r.unexplained.append(Mismatch(ticker, loc, rem, reason))
    return r


def reconcile_or_refuse(store: Store, client: KalshiClient, cfg: Config, log) -> Reconciliation:
    """Raises SystemExit(3) on an unexplained mismatch. Called before any trading mode
    sends its first order."""
    try:
        r = reconcile(store, client, cfg)
    except KalshiError as e:
        log.note(f"RECONCILE FAILED to reach the exchange: {e}")
        raise SystemExit(3) from None
    log.note(f"reconciled {r.checked} tickers: {len(r.local)} local, {len(r.remote)} remote, "
             f"{len(r.settled)} settled-and-unswept, {len(r.unexplained)} unexplained",
             local=len(r.local), remote=len(r.remote), settled=len(r.settled),
             unexplained=len(r.unexplained))
    for m in r.settled:
        log.note(f"reconcile note: {m}")
    if not r.ok:
        for m in r.unexplained:
            log.note(f"RECONCILE MISMATCH: {m}")
        log.note("refusing to trade: local state disagrees with the exchange")
        raise SystemExit(3)
    return r
