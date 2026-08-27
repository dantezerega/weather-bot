"""Positions, settlement and P&L for the simulated modes -- and the position view the
dashboard shows in every mode.

Demo mode has no account to ask, so settlement comes from the public market endpoint: the
exchange publishes `status` and `result` whether or not anybody held the market. That is
the same outcome the live path reads out of `realized_pnl`, arrived at from the other end,
and it means demo mode needs no credentials at all.

P&L arithmetic is `wxbot/pnl.py` -- the research scripts' formula, fees included -- so a
demo P&L number and a backtest P&L number are computed the same way. Neither is evidence
that the strategy makes money; see `simulate_fill` in wxbot/execution.py for what the
fills assume.
"""
from __future__ import annotations

import datetime as dt

from .config import Config
from .kalshi import KalshiClient, KalshiError, best_prices
from .pnl import Trade
from .store import Store
from .util import now_utc

SETTLED_STATUSES = ("settled", "finalized")


def settle_simulated(store: Store, client: KalshiClient, cfg: Config,
                     modes: tuple[str, ...], log=None, limit: int = 40) -> int:
    """Attach outcomes to simulated fills from the public market endpoint.

    Returns the number of orders settled. Every network failure is swallowed per-ticker:
    a settlement sweep that raises would take the trading loop down with it, and the next
    sweep will try again.
    """
    open_rows = store.filled_orders(modes, open_only=True)
    tickers: dict[str, list] = {}
    for r in open_rows:
        tickers.setdefault(r["ticker"], []).append(r)
    n = 0
    for ticker in list(tickers)[:limit]:
        try:
            m = client.market(ticker)
        except (KalshiError, OSError) as e:                       # noqa: BLE001
            if log:
                log.note(f"settlement probe failed for {ticker}: {e}", ticker=ticker)
            continue
        status, result = m.get("status"), (m.get("result") or "").lower()
        if status not in SETTLED_STATUSES or result not in ("yes", "no"):
            continue
        for r in tickers[ticker]:
            won = (result == r["side"])
            cost = float(r["avg_fill_cents"] if r["avg_fill_cents"] is not None
                         else r["limit_price_cents"])
            t = Trade(ticker, float(r["filled_contracts"]), cost, won)
            store.update_order(r["client_order_id"], realized_pnl_usd=round(t.net, 4),
                               settled_at=now_utc().isoformat(),
                               status="settled_won" if won else "settled_lost")
            n += 1
            if log:
                log.note(f"simulated settlement {ticker} {'WIN' if won else 'LOSS'} "
                         f"{t.contracts:.0f}@{cost:.0f}c net={t.net:+.2f}",
                         ticker=ticker, won=won, net=round(t.net, 2), simulated=True)
    return n


def mark_open_positions(store: Store, client: KalshiClient, modes: tuple[str, ...],
                        limit: int = 25) -> dict[str, float]:
    """Current mark, in cents, for each open position's own side. Best effort."""
    marks: dict[str, float] = {}
    tickers = sorted({r["ticker"] for r in store.filled_orders(modes, open_only=True)})
    for ticker in tickers[:limit]:
        try:
            book = client.orderbook(ticker)
        except (KalshiError, OSError):
            continue
        yes_bid, yes_ask = best_prices(book)
        marks[ticker] = {"yes": yes_bid * 100, "no": (1.0 - yes_ask) * 100}
    return marks


def positions(store: Store, modes: tuple[str, ...],
              marks: dict[str, dict] | None = None) -> list[dict]:
    """Open simulated/real positions, marked where a mark is available.

    A position is marked at the price we could *exit* at -- the bid on our own side, not
    the mid. A mid-marked book is a P&L that assumes a counterparty who is not there,
    which is precisely the assumption this project has not yet tested.
    """
    out: list[dict] = []
    for r in store.filled_orders(modes, open_only=True):
        contracts = float(r["filled_contracts"])
        cost = float(r["avg_fill_cents"] if r["avg_fill_cents"] is not None
                     else r["limit_price_cents"])
        deployed = contracts * cost / 100.0
        mark = (marks or {}).get(r["ticker"], {}).get(r["side"]) if marks else None
        value = contracts * mark / 100.0 if mark is not None else None
        out.append({
            "client_order_id": r["client_order_id"], "ticker": r["ticker"],
            "station": r["station"], "side": r["side"], "contracts": contracts,
            "avg_cost_cents": round(cost, 2), "deployed_usd": round(deployed, 2),
            "mark_cents": None if mark is None else round(mark, 2),
            "value_usd": None if value is None else round(value, 2),
            "unrealized_usd": None if value is None else round(value - deployed, 2),
            "opened_at": r["created_at"],
        })
    return out


def pnl_summary(store: Store, cfg: Config, modes: tuple[str, ...],
                marks: dict[str, dict] | None = None,
                as_of: dt.datetime | None = None) -> dict:
    """Realised, unrealised, wins and losses. Today's clock is the portfolio day."""
    as_of = as_of or now_utc()
    day = cfg.portfolio_day(as_of)
    rows = list(store.db.execute(
        "SELECT portfolio_day, realized_pnl_usd, ticker FROM orders "
        f"WHERE settled_at IS NOT NULL AND mode IN ({','.join('?' * len(modes))})", modes))
    realized_total = sum(float(r["realized_pnl_usd"] or 0) for r in rows)
    realized_today = sum(float(r["realized_pnl_usd"] or 0) for r in rows
                         if r["portfolio_day"] == day)
    wins = sum(1 for r in rows if (r["realized_pnl_usd"] or 0) > 0)
    losses = sum(1 for r in rows if (r["realized_pnl_usd"] or 0) < 0)
    pos = positions(store, modes, marks)
    unreal = [p["unrealized_usd"] for p in pos if p["unrealized_usd"] is not None]
    return {
        "portfolio_day": day,
        "realized_today_usd": round(realized_today, 2),
        "realized_total_usd": round(realized_total, 2),
        "unrealized_usd": round(sum(unreal), 2) if unreal else None,
        "unrealized_marked": len(unreal),
        "open_positions": len(pos),
        "open_deployed_usd": round(sum(p["deployed_usd"] for p in pos), 2),
        "settled_trades": len(rows),
        "wins": wins,
        "losses": losses,
        "positions": pos,
    }
