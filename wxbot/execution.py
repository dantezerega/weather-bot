"""The execution interface, and the wall between DEMO and LIVE.

    Signal -> Risk -> Executor -> {DemoExecutor | LiveExecutor}

Everything above this module is shared: the same `evaluate()`, the same `RiskLayer`, the
same journal, the same logs. The mode picks only which object performs the last step, and
the two objects are not variations on each other:

* `DemoExecutor` **holds no client**. It is constructed with a configuration and nothing
  else, so there is no attribute on it through which a network call could be made. Its
  fills are computed from the order book snapshot the signal was priced against.
* `LiveExecutor` is the only place in this package that calls `create_order` for real, and
  it refuses to construct unless the client it is handed was built for trading
  (`allow_orders`), and -- for `mode=live` -- unless every lock in `arming.live_gate` is
  open.

That is three independent layers: mode selection, object capability, and client
capability. `LIVE_TRADING_ENABLED=true` on its own opens none of them.

The execution drill (`wxbot/drill.py`) deliberately stays outside this split: it has no
signal behind it, it is opt-in in config, and it is the only way to learn what a reject
code looks like.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import arming
from .config import Config
from .kalshi import KalshiClient, KalshiError, book_levels
from .util import now_utc

DEMO_MODES = ("demo",)
PAPER_MODES = ("paper",)
LIVE_MODES = ("micro_pilot", "live")


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    ticker: str
    station: str
    side: str                 # "yes" | "no", in OUR terms; the v2 leg mapping is in kalshi.py
    contracts: int
    limit_cents: int
    mode: str
    config_sha: str

    @property
    def notional_usd(self) -> float:
        return self.contracts * self.limit_cents / 100.0


@dataclass(frozen=True)
class ExecutionResult:
    status: str                       # filled | partial | acked | rejected | intent | dry_run
    filled_contracts: float = 0.0
    avg_fill_cents: float | None = None
    exchange_order_id: str | None = None
    reject_code: str | None = None
    simulated: bool = False
    detail: dict = field(default_factory=dict)

    @property
    def sent(self) -> bool:
        """Did anything leave this process for the exchange's order endpoint?"""
        return self.status in ("filled", "partial", "acked", "rejected") and not self.simulated


# ---------------------------------------------------------------- fill simulation

def simulate_fill(book: dict | None, side: str, limit_cents: int,
                  contracts: int) -> tuple[float, float | None, list[dict]]:
    """Walk the resting book and take what is offered at or inside our limit.

    Kalshi publishes bids on both legs and no ask book: an offer to sell us YES *is* a
    resting NO bid, priced at 1 - our cost. So buying either side means consuming the
    opposite leg's bids, cheapest-for-us first, and our cost per contract at a level is
    `1 - that level's price`.

    Returns (filled, average cost in cents, the levels consumed).

    **This is a simulation, and it is an optimistic one.** It assumes the whole displayed
    size is available to us, that nothing moved between the snapshot and the send, and
    that we were first in the queue. It is a ceiling on what demo mode would have got, not
    an estimate of it -- which is exactly why the depth question in HANDOFF.md §10.1 is
    still open and why demo P&L is not evidence about the strategy.
    """
    if not book:
        return 0.0, None, []
    yes_levels, no_levels = book_levels(book)
    opposite = no_levels if side == "yes" else yes_levels
    limit = limit_cents / 100.0
    remaining = float(contracts)
    cost_total = 0.0
    taken: list[dict] = []
    for price, qty in opposite:
        our_cost = 1.0 - price
        if our_cost > limit + 1e-9 or remaining <= 0:
            break
        take = min(remaining, qty)
        remaining -= take
        cost_total += take * our_cost
        taken.append({"level_price": round(price, 4), "our_cost_cents": round(our_cost * 100, 2),
                      "contracts": take})
    filled = float(contracts) - remaining
    if filled <= 0:
        return 0.0, None, []
    return filled, round(cost_total / filled * 100, 4), taken


# ---------------------------------------------------------------- executors

class DemoExecutor:
    """Simulated execution. Constructed with a config; holds nothing that can reach a
    socket. There is no code path from here to Kalshi's order endpoint -- not a disabled
    one, not a guarded one: the object has no client."""

    name = "demo"
    simulated = True
    can_place_real_orders = False

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.slippage_cents = float(cfg.get("demo", "slippage_cents", default=0.0))
        self.assume_full_depth = bool(cfg.get("demo", "assume_full_depth", default=False))

    def execute(self, req: OrderRequest, book: dict | None = None) -> ExecutionResult:
        depth_assumed = self.assume_full_depth or not book
        if self.assume_full_depth:
            # Fill the whole order at its limit regardless of what is resting. This is the
            # backtest's own assumption (HANDOFF.md §5: sizes come from the
            # consumed-liquidity proxy) and it is the thing the booklog dataset exists to
            # test, so every result produced this way says so in its detail.
            filled, avg, taken = float(req.contracts), float(req.limit_cents), []
        else:
            filled, avg, taken = simulate_fill(book, req.side, req.limit_cents, req.contracts)
        if avg is not None:
            avg = min(round(avg + self.slippage_cents, 4), float(req.limit_cents))
        if filled <= 0:
            return ExecutionResult(
                "rejected", reject_code="sim_no_depth_at_limit", simulated=True,
                detail={"reason": f"no resting size at or inside {req.limit_cents}c",
                        "simulated": True, "book_present": bool(book)})
        status = "filled" if filled >= req.contracts else "partial"
        return ExecutionResult(
            status, filled_contracts=filled, avg_fill_cents=avg,
            exchange_order_id=f"SIM-{req.client_order_id}", simulated=True,
            detail={"simulated": True, "levels_consumed": taken,
                    "requested_contracts": req.contracts,
                    "depth_assumed": depth_assumed,
                    "note": ("DEPTH ASSUMED, NOT OBSERVED: filled at the limit without a "
                             "resting book. This is the backtest's assumption and the open "
                             "question in HANDOFF.md §10.1."
                             if depth_assumed else
                             "simulated against the book snapshot the signal was priced "
                             "against; displayed size assumed available and first in queue")})


class PaperExecutor:
    """Phase 0 paper mode, unchanged: journal the intent and stop. No fill is invented,
    which is the difference from demo -- paper measures whether the plumbing fires, demo
    shows what the whole pipeline would have done."""

    name = "paper"
    simulated = True
    can_place_real_orders = False

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def execute(self, req: OrderRequest, book: dict | None = None) -> ExecutionResult:
        return ExecutionResult("intent", simulated=True,
                               detail={"simulated": True, "note": "paper mode: nothing sent"})


class LiveExecutor:
    """Real orders. The only caller of `KalshiClient.create_order` on the signal path."""

    name = "live"
    simulated = False
    can_place_real_orders = True

    def __init__(self, cfg: Config, client: KalshiClient, mode: str,
                 dry_run: bool = False) -> None:
        if client is None:
            raise ArmingRefused("LiveExecutor needs a Kalshi client")
        if not dry_run and not getattr(client, "allow_orders", False):
            raise ArmingRefused(
                "LiveExecutor was handed a market-data client (allow_orders is False). "
                "Build it with KalshiClient.from_config(cfg, trading=True).")
        if not dry_run and not client.can_trade:
            raise ArmingRefused("LiveExecutor needs credentials: no private key is loaded")
        if mode == "live" and not dry_run:
            open_, passed, blocked = arming.live_gate(cfg, mode, client.can_trade)
            if not open_:
                raise ArmingRefused("live trading is not armed:\n  - " + "\n  - ".join(blocked))
            self.gate_passed = passed
        else:
            self.gate_passed = [f"mode={mode}"] + (["DRY RUN"] if dry_run else [])
        self.cfg = cfg
        self.client = client
        self.mode = mode
        self.dry_run = dry_run

    def execute(self, req: OrderRequest, book: dict | None = None) -> ExecutionResult:
        if self.dry_run:
            r = self.client.create_order(req.ticker, req.side, req.contracts,
                                         req.limit_cents, req.client_order_id,
                                         dry_run=True)["dry_run"]
            return ExecutionResult("dry_run", simulated=True, detail={"request": r})
        try:
            resp = self.client.create_order(req.ticker, req.side, req.contracts,
                                            req.limit_cents, req.client_order_id)
        except KalshiError as e:
            return ExecutionResult("rejected", reject_code=str(e.code or e.status),
                                   detail={"error": str(e), "http": e.status})
        order = resp.get("order", resp)
        # v2 shape: fill_count / remaining_count / average_fill_price, fixed-point strings
        # in contracts and dollars.
        filled = float(order.get("fill_count") or order.get("taker_fill_count") or 0)
        avg = order.get("average_fill_price")
        status = ("filled" if filled >= req.contracts
                  else ("partial" if filled else "acked"))
        return ExecutionResult(status, filled_contracts=filled,
                               avg_fill_cents=(float(avg) * 100 if avg else None),
                               exchange_order_id=order.get("order_id"),
                               detail={"response": order})


class ArmingRefused(RuntimeError):
    """Raised when a live executor is asked for and the gate is shut. Never caught to
    fall back to demo: a run that asked for live and silently got demo is a run whose logs
    lie about what happened."""


# ---------------------------------------------------------------- factory

def build_executor(cfg: Config, mode: str, client: KalshiClient | None = None,
                   dry_run: bool = False):
    """Mode picks the executor. Demo and paper are never handed the client."""
    if mode in DEMO_MODES:
        return DemoExecutor(cfg)
    if mode in PAPER_MODES:
        return PaperExecutor(cfg)
    if mode in LIVE_MODES:
        return LiveExecutor(cfg, client, mode, dry_run=dry_run)
    raise ValueError(f"no executor for mode {mode!r}")


def journal_modes(mode: str) -> tuple[str, ...]:
    """Which journal rows a mode's risk limits count against.

    One exchange, one set of books. Demo counts only demo rows, so its caps bind on its
    own simulated activity and an operator can watch a limit actually work; the micro
    pilot counts only its own, because its $250 cap is a lifetime total; live counts both
    real-money modes.
    """
    if mode == "demo":
        return ("demo",)
    if mode == "micro_pilot":
        return ("micro_pilot",)
    if mode == "paper":
        return ("paper",)
    return LIVE_MODES
