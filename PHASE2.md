# Phase 2 — operational validation

What was built between `HANDOFF.md` (commit `b278294`) and here, why, and what it does not
prove. Read `HANDOFF.md` first; nothing in it is superseded except where noted.

The objective was **operational validation, not strategy optimisation**. No signal
threshold, sizing rule, haircut, error assumption or statistical method changed. See
`PRECOMMIT.md` addendum A13 for the config-hash record.

---

## 1. What was added

| area | what | why |
|---|---|---|
| execution | `wxbot/execution.py` — `DemoExecutor` / `PaperExecutor` / `LiveExecutor` behind one interface | the last step of the pipeline is now an object, so "can this mode place an order" is a property of a type rather than of a flag |
| arming | `wxbot/arming.py` — five locks, a halt file, an expiring config-bound token | `LIVE=true` is one keystroke from a real order and says nothing about whether the system was working when it was typed |
| preflight | `wxbot/preflight.py` — sixteen checks, REQUIRED vs ADVISORY | arming should require evidence, and the evidence should be stored with the arming |
| demo | `wxbot/portfolio.py`, `wxbot/demoreplay.py` | positions, simulated settlement from the public market endpoint, P&L in the research scripts' arithmetic |
| health | `wxbot/status.py`, `wxbot/dashboard.py` | a component that fails has to become a status somebody can see |
| booklog | `wxbot/booklog.py` (ported), heartbeat, non-zero exit on self-stop | it died silently once; this is the fix |
| config | `wxbot/env.py` — `.env`, tighten-only overrides, path relocation | a deployment needs to move state and shrink limits without editing the hashed file |
| deployment | `deploy/` — four systemd units, six scripts, `DEPLOY.md` | restart, persistence, logs, status, stop, kill switch |
| tests | 4 new files, 200 fast / 229 with `WX_FULL_REPLAY=1` (was 102 / 131) | see below |

---

## 2. Bugs found and fixed while doing it

Three, all in the family `HANDOFF.md §7.6` predicted ("assume bug #11 exists and is live
in code that currently looks correct").

**F3, definitional drift — the degraded loss breaker fired on the wrong predicate.**
`realised_day_loss` classified *any* non-exchange source as degraded. Correct for the
`committed_capital` fallback it was written for; wrong for a simulated mode reading its own
settled journal, which is realised P&L. Effect: demo mode was thresholded at the $600
committed-capital figure and emitted `ALERT: loss breaker degraded to committed capital`
on every single decision. An alert that fires always is an alert that is never read. Now
`degraded = source.startswith("committed_capital")`.

**F6, external contract drift — a malformed market row ended the sweep for twenty cities.**
`refresh_markets` did `found[m["ticker"]]` after checking only the title, so a payload
without `ticker` raised `KeyError` out of `poll_once`. One bad row from a schema change
would have stopped market tracking. Now the row is skipped and the sweep continues.
`test_malformed_market_payload_does_not_crash_the_sweep` pins it.

**Robustness — a feed exception took the loop down.** `poll_obs` did not catch, so a
`URLError` from IEM propagated to `run`'s handler, which logged it and slept. The sweep
recorded nothing, and nothing distinguished "the feed is down" from "no signal today".
Now the failure is recorded on the status board and the freshness budget turns silence
into `stale`.

None of the three touches `evaluate()`. The frozen replay regression is unchanged: 229
tests pass with `WX_FULL_REPLAY=1`.

---

## 3. The demo/live wall

```
feed → evaluate() → RiskLayer → Executor ─┬─ DemoExecutor   (holds no client)
                                          ├─ PaperExecutor  (holds no client)
                                          └─ LiveExecutor   (five locks)
```

Four independent layers, in the order they fail:

1. **object capability.** `DemoExecutor.__init__` takes a config and nothing else. There
   is no attribute on the instance through which a request could be made. Asserted by
   iterating its attributes for a `KalshiClient`, and separately by monkeypatching
   `urllib.request.urlopen` to raise and running a full simulated fill through it.
2. **client capability.** Demo and paper build their Kalshi client with `trading=False`,
   which loads no private key and sets `allow_orders=False`; `create_order` raises on a
   client without it. A future caller that reached past the executor still cannot send.
3. **call-site discipline.** A test greps the package: `create_order` may be called from
   `execution.py`, `drill.py` and `preflight.py` (dry-run only) and nowhere else. A fourth
   caller fails the suite, which makes it a decision rather than a diff.
4. **the arming gate.** `mode=live` additionally needs `LIVE_TRADING_ENABLED=true`
   (exactly that string), an unexpired token bound to `config.yaml`'s sha256, no halt
   file, and credentials. Missing any one raises `ArmingRefused` and the process exits 4.
   It never falls back to demo: a run that asked for live and silently got demo is a run
   whose logs lie.

The halt file is checked in `RiskLayer.approve` before anything else, in **every** mode,
so the emergency stop does not depend on the executor split being correct.

---

## 4. What demo mode is, and what it is not

It is the production signal function, the production risk layer, the production journal
schema and the production structured logs, with the executor swapped. It needs no
credentials: market data and settlement both come from Kalshi's public endpoints.

Fills are simulated by walking the resting book the signal was priced against —
cheapest-for-us first, stopping at the limit, partial when the book is thin. That is
honest about *shape* and optimistic about *outcome*: it assumes the whole displayed size
is available to us and that we were first in the queue.

`run.py demo-replay` drives the same pipeline from the frozen backtest. It has no book at
all, because Kalshi publishes no historical order book, so it fills at the limit and marks
every such order `depth_assumed: true`.

**No demo P&L number is evidence about the strategy.** Both paths assume the thing
`tools/depth_at_cap.py` exists to measure.

---

## 5. Test coverage added

```
tests/test_execution_separation.py   37  demo cannot reach the order endpoint; the five
                                         locks; token expiry and file mode; the fill model
tests/test_failures_and_health.py    24  Kalshi 503/URLError/timeout/OSError, malformed
                                         payloads, feed down, empty feed, stale data,
                                         sweep exceptions, snapshot staleness, halt
                                         mid-flight, restart without double-ordering
tests/test_booklog_health.py         15  stall vs. the 03:00-13:00Z quiet window,
                                         heartbeat precedence, corrupt heartbeat, missing
                                         directory, the 14-day gate, low-disk exit code
tests/test_env_and_arming.py         21  tighten-only overrides (five limits, both
                                         directions), inline-secret refusal, live refuses
                                         without credentials, the shipped default is demo
```

---

## 6. Still open

Unchanged from `HANDOFF.md §10`, and none of it is closed by anything here:

1. **Depth at cap 50** — 2 of 14 days. The most important open question in the project.
   Everything in this phase is in service of getting the collector somewhere it will not
   be interrupted; none of it answers the question.
2. **Adverse selection (the 27× claim)** — same gate.
3. **The pre-registered thin-book test** — same gate, do not touch early.
4. **The Synoptic decision** — deadline 2026-09-25, hard, and decided by (1).
5. **Funding** — $5.23 against a pilot needing ~$369. `preflight` reports it as an
   advisory warning with both numbers.
6. **Key rotation** — exposed 2026-08-27. `DEPLOY.md §10` has the procedure; the checklist
   item is deliberately left unticked.
7. **Phase 2's original scope — the nightly reconciliation daemon** — *not started*. Boot
   reconciliation exists and runs before every real-money mode; the nightly re-run of the
   frozen backtest against what the bot did does not.

And one new one: **`feeds.high_rate_source` is still `iem_metar`**. The bot is running a
ten-*sample* despike over hourly METARs, which is a different rule on a feed Kalshi
already prices. Every fire logged in demo mode says so. That is plumbing validation, and
it is worth exactly what it says on the tin.
