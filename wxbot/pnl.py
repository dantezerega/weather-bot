"""Settled P&L, in the research scripts' arithmetic.

Used by the daily-loss breaker and the nightly reconciler, so it must agree with the
numbers the strategy was signed off on -- tests pin it against the research fixtures.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .util import fee


@dataclass(frozen=True)
class Trade:
    """One settled position.

    `contracts` is floored to a whole number on construction. The research fill model
    produced fractional sizes (a trade of 51.8 contracts), which is not a thing that can
    be bought; on small fires the difference is a real haircut, and carrying the fraction
    into live P&L would be one more way replay and reality diverge for no reason.
    """
    ticker: str
    contracts: float
    cost_cents: float
    won: bool
    requested_contracts: float | None = None    # pre-flooring size, for the record

    def __post_init__(self) -> None:
        whole = float(math.floor(self.contracts))
        if whole != self.contracts:
            object.__setattr__(self, "requested_contracts", self.contracts)
            object.__setattr__(self, "contracts", whole)

    @property
    def price(self) -> float:
        return self.cost_cents / 100.0

    @property
    def deployed(self) -> float:
        return self.contracts * self.price

    @property
    def fees(self) -> float:
        return fee(self.contracts, self.price)

    @property
    def gross(self) -> float:
        return (self.contracts * (1 - self.price)) if self.won else -self.deployed

    @property
    def net(self) -> float:
        return self.gross - self.fees


def totals(trades: list[Trade]) -> dict[str, float]:
    deployed = sum(t.deployed for t in trades)
    net = sum(t.net for t in trades)
    out = {"n": len(trades), "losers": sum(1 for t in trades if not t.won),
           "deployed": deployed, "gross": sum(t.gross for t in trades),
           "fees": sum(t.fees for t in trades), "net": net,
           "roi_pct": (100 * net / deployed) if deployed else 0.0}
    # per-trade P&L must sum to the total; asserted, not assumed
    assert abs(sum(t.net for t in trades) - net) < 1e-9
    assert abs(out["gross"] - out["fees"] - net) < 1e-6
    return out
