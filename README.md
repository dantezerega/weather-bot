# Kalshi daily-high-temp nowcasting bot

Trading plumbing for the frozen research result in `~/all_repos/weathertest`.
`PRECOMMIT.md` in that repo is the source of truth for every parameter; `config.yaml`
here is its machine-readable copy, and its sha256 is logged with every signal and order.

**Phase 0 only.** No capital is at risk in paper mode. Micro-pilot sends real orders,
hard-capped at 5 contracts per fire and $250 total notional.

## Run it

```bash
python3 run.py paper                       # live loop, logs would-be orders, sends nothing
python3 run.py paper --iterations 1        # one sweep, then exit
python3 run.py micro-pilot                 # real orders, hard-capped (needs credentials)
python3 run.py replay --start 2026-08-17 --end 2026-08-17
python3 run.py replay --start 2026-06-27 --end 2026-08-24 --series KXHIGHNY KXHIGHMIA
python3 run.py export-orders > orders.json # compliance-shaped order log
python3 run.py show-config                 # resolved config + hash
```

Credentials come from the environment, never from config and never from the repo:

```bash
source ~/.kalshi/env        # KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH
```

Demo is a separate exchange with a separate account, separate API keys and separate
positions, so it has its own variables and its own journal:

```bash
source ~/.kalshi/demo-env   # KALSHI_DEMO_KEY_ID, KALSHI_DEMO_PRIVATE_KEY_PATH
python3 run.py drill --demo
python3 tools/signer_walkthrough.py --demo --ticker <demo market>
```

`--demo` refuses to fall back to production credentials when the demo ones are missing, and
writes to `state/wxbot-demo.sqlite3` — a demo fill must never count toward a production
position, a notional cap, or the error tripwire.

`~/.kalshi/env` is mode 600 in a 700 directory, outside every repo. The key ID is recorded
there; `KALSHI_PRIVATE_KEY_PATH` must point at the RSA private key downloaded when the API
key was created. Nothing in this repository, its logs, or its order journal contains either
value — order records carry the config hash, not credentials.

## Tests

```bash
python3 -m pytest tests/ -q                # ~1s once the 1-minute archive is cached
WX_FULL_REPLAY=1 python3 -m pytest -q      # all 35 frozen fires, not a 6-fire sample
```

The suite pins the port against the research record: `confirmed_run`, `dead_by` and
`parse_strike` against the research modules themselves, the two sensor-spike days
(MIA 26JUL18, NY 26JUL31), the hand-reconciled trades, every gap-filtered fire's minute,
entry cost and metar_gap, and the P&L arithmetic.

## Shape

```
config.yaml          every frozen number, hashed into every log line
run.py               CLI

wxbot/signal.py      evaluate() -- THE rule. Pure. Replay and live both call this one.
wxbot/types.py       Obs / ObsWindow / MarketState / Signal. tz-aware UTC, asserted.
wxbot/config.py      config loading + validation
wxbot/strikes.py     market title -> strike
wxbot/feeds/         Feed interface: IEMArchiveFeed | IEMCurrentsFeed | SynopticFeed(stub)
wxbot/kalshi.py      market data, RSA-PSS signing, order placement
wxbot/harness.py     live loop (paper and micro-pilot are the same path)
wxbot/replay.py      the same evaluate(), driven by the IEM archive
wxbot/risk.py        every limit; strategy proposes, this disposes
wxbot/store.py       SQLite journal: signals, orders, books
wxbot/oplog.py       structured JSONL: signals-*.jsonl, orders-*.jsonl, run-*.jsonl
wxbot/pnl.py         settled P&L in the research scripts' arithmetic
```

`PHASE0.md` records what was decided where the spec or PRECOMMIT.md was silent, and the
questions that need your answer before Phase 1.
# weather-bot
