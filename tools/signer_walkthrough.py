#!/usr/bin/env python3
"""Prove the RSA-PSS signer works, one step at a time, with you watching.

There is no working Kalshi auth in the arb bot to inherit -- wxbot/kalshi.py's signer is
new and has never authenticated. This walks it through the smallest possible real
exercise before the micro-pilot is allowed to send anything:

  1  read a signed endpoint (balance)              -- does the signature verify at all
  2  place ONE contract, resting, far from the touch -- does an order POST verify
  3  read the order back                            -- did the exchange really take it
  4  cancel it, and confirm the cancel              -- can we get out
  5  re-send the same client_order_id               -- does idempotency actually bind

Every step stops and waits for you. Nothing runs unattended, and step 2 is the only one
that risks money: one contract, priced where it will not fill.

    source ~/.kalshi/env        # KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH
    python3 tools/signer_walkthrough.py --ticker <a market you do not care about>

Step 6 (crash mid-send) is run by hand; the script prints the exact instructions.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wxbot import config as cfgmod                          # noqa: E402
from wxbot.kalshi import KalshiClient, KalshiError, best_prices   # noqa: E402
from wxbot.store import Store, client_order_id              # noqa: E402
from wxbot.util import now_utc                              # noqa: E402


NO_PAUSE = False


def pause(step: str) -> None:
    print(f"\n--- {step}")
    if NO_PAUSE:
        print("    (--no-pause: running)")
        return
    try:
        input("    press enter to run, ctrl-c to stop: ")
    except EOFError:
        raise SystemExit("not a terminal; run with --no-pause, or run this interactively")


def show(label: str, obj) -> None:
    print(f"    {label}: {json.dumps(obj, indent=2, default=str)[:600]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticker", required=True, help="a market you do not care about")
    ap.add_argument("--price", type=int, default=1, help="limit price in cents, far from the touch")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--demo", action="store_true",
                    help="run against the demo exchange with demo credentials")
    ap.add_argument("--no-pause", action="store_true",
                    help="run every step without waiting -- only with an explicit "
                         "instruction to place the order unattended")
    a = ap.parse_args()
    global NO_PAUSE
    NO_PAUSE = a.no_pause

    cfg = cfgmod.load(a.config)
    try:
        client = KalshiClient.from_config(cfg, trading=True, demo=a.demo)
    except KalshiError as e:
        print(f"cannot start: {e}", file=sys.stderr)
        print("set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH, then re-run.", file=sys.stderr)
        return 2
    kid = client.key_id or ""
    print(f"key id  : {kid[:8]}...{kid[-4:]}  (truncated; full value lives in ~/.kalshi/env)")
    print(f"base    : {client.base}")
    print(f"exchange: {'DEMO (no real money)' if client.demo else 'PRODUCTION (real money)'}")
    print(f"ticker  : {a.ticker}   price: {a.price}c   count: 1")

    pause("STEP 1  signed read: GET /portfolio/balance")
    try:
        show("balance", client.balance())
        print("    OK -- the signature verifies")
    except KalshiError as e:
        print(f"    FAILED: {e}")
        print("    stop here. the signer is wrong; nothing below is worth trying.")
        return 1

    book = client.orderbook(a.ticker)
    yb, ya = best_prices(book)
    print(f"\n    current book: yes bid {yb:.2f} / yes ask {ya:.2f}")
    if a.price >= yb * 100:
        print(f"    WARNING: {a.price}c is at or above the bid ({yb*100:.0f}c) -- it could fill.")

    coid = client_order_id("WALKTHROUGH", a.ticker, now_utc().strftime("%Y%m%dT%H%M"))
    print(f"    client_order_id: {coid}")

    pause(f"STEP 2  place 1 contract, resting (GTC), at {a.price}c")
    resp = client.create_order(a.ticker, "yes", 1, a.price, coid, time_in_force="good_till_canceled")
    show("create_order", resp)
    order = resp.get("order", resp)
    oid = order.get("order_id")
    print(f"    order_id: {oid}")
    if not oid:
        print("    no order_id came back -- stop and read the response above.")
        return 1

    pause("STEP 3  read it back: GET /portfolio/orders/<id>")
    show("get_order", client.get_order(oid))

    pause("STEP 4  cancel it, then confirm the cancel")
    show("cancel", client.cancel_order(oid))
    show("after cancel", client.get_order(oid))
    print("    check the status field above says cancelled, and remaining count is 0.")

    pause("STEP 5  re-send the SAME client_order_id (idempotency)")
    try:
        again = client.create_order(a.ticker, "yes", 1, a.price, coid,
                                    time_in_force="good_till_canceled")
        show("second send", again)
        second = (again.get("order", again) or {}).get("order_id")
        if second and second != oid:
            print(f"    *** IDEMPOTENCY DOES NOT BIND: a second order {second} was created.")
            print("    *** the client_order_id is not deduplicating. do not run micro-pilot.")
            print("    *** cancelling the duplicate now.")
            client.cancel_order(second)
            return 1
        print("    OK -- no second order was created.")
    except KalshiError as e:
        print(f"    rejected, which is the expected shape: {e}")

    print("""
--- STEP 6  crash mid-send (run this by hand)

  1  start the micro-pilot against a market that is about to fire, or force a fire
     by pointing config at a market whose bucket is already dead:
         python3 run.py micro-pilot
  2  kill -9 the process the moment the 'intent' line appears in logs/orders-*.jsonl
  3  restart it:
         python3 run.py micro-pilot
  4  confirm in logs/orders-*.jsonl that the restart logged `refused` with
     `duplicate_wx-...` and did NOT send a second order, and that Kalshi shows one
     order for that client_order_id.

The journal row survives the kill because state is SQLite with synchronous=FULL, not
memory. That is the claim being tested.
""")
    store = Store(cfg.get("storage", "demo_db_path" if a.demo else "db_path",
                          default="state/wxbot.sqlite3"))
    print(f"journal: {store.path}   orders recorded: {len(store.export_orders())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
