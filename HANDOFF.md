# Handoff

Everything the next agent needs to pick this up. Read this, then `PRECOMMIT.md` (including
its addenda), then `BUGS.md`. Do not start editing before you have read all three.

Written 2026-08-27, at commit `6f8cf35`, immediately after the signer walkthrough passed.

> **Phase 2 update, 2026-08-27 (later the same day).** Operational hardening landed:
> demo mode with simulated execution, a structural demo/live wall, a five-lock live gate,
> health/status/dashboard, the booklogger ported with a heartbeat, and a systemd
> deployment for a DigitalOcean VPS. **No strategy number changed** — see `PRECOMMIT.md`
> addendum A13 for the config-hash record, and **`PHASE2.md` for what was built, the
> three bugs it turned up, and what is still open.** `DEPLOY.md` is the VPS runbook.
> Tests: **200 fast, 229 with `WX_FULL_REPLAY=1`** (was 102 / 131).
> §9 "How to run it" below is superseded by `README.md`; everything else here stands.
> The default mode is now `demo`, not `paper`, and demo requires no credentials.

---

## 1. What this is

A trading bot for Kalshi's daily-high-temperature bucket markets, in twenty US cities.

**The edge, in one paragraph.** Kalshi lists markets like "will the max temp be 80–81°
today". One-minute ASOS observations reveal that a bucket is already dead — the day's high
has blown past it — before the hourly METAR publishes and before Kalshi reprices. In that
window you can buy the already-settled side cheaply. The whole strategy is a bet on
latency: the gap between when a temperature was true and when the market learns it.

**Two repositories:**

| path | role | rule |
|---|---|---|
| `~/all_repos/weathertest` | the research phase, frozen | **do not modify the scripts.** Port from them. They are the evidence. |
| `~/all_repos/weather-bot` | the bot (this repo) | all new work happens here |

`PRECOMMIT.md` exists in both, identically, and is **append-only** — see §7.

---

## 2. State right now

**Phase 0 complete. Phase 1 complete. Phase 2 not started.**

| thing | status |
|---|---|
| signal, shared by replay and live | done, one implementation, `wxbot/signal.py` |
| feeds (IEM archive / IEM currents / Synoptic stub) | done |
| paper harness | done, runs |
| micro-pilot mode | done, gated on funding not code |
| execution drill | done, **runnable today**, not yet enabled |
| risk layer, all limits | done |
| boot reconciliation against Kalshi positions | done, verified clean against the live account |
| **signer walkthrough** | **PASSED on production, 2026-08-27, cost $0.00** |
| nightly reconciliation daemon (Phase 2) | **not started** |
| settlement ingestion for the reconciler | not started (the loss breaker no longer needs it) |

**Tests:** 102 fast, **131 with `WX_FULL_REPLAY=1`**. Run the full suite before and after
any change to `wxbot/`.

**Live processes:** `tools/booklog_supervisor.py` is running under `caffeinate`, keeping
`~/all_repos/weathertest/booklog.py` alive. It has **2 of the 14 days** it needs. Check it
first thing: `pgrep -f weathertest/booklog.py`.

**Money:** the production account holds **$5.23**. That is the binding constraint on
everything, not the $250 micro-pilot cap. The pilot needs ~$369 of working capital.

---

## 3. The frozen rule, and what is not frozen

Frozen, from `PRECOMMIT.md`, **do not re-tune**:

```
3-of-10 despike, haircut 0, entry cost < 85c
```

`evaluate(obs, market, cfg) -> Signal | None` in `wxbot/signal.py` is the only
implementation. It is pure — no clock, no network, no globals. `wxbot/replay.py` and
`wxbot/harness.py` both call it. **If you find yourself writing the rule a second time
anywhere, stop.**

Superseded by addendum A8 (the reasoning is there; the numbers are in §5):

| | PRECOMMIT's original | what runs now |
|---|---|---|
| gap filter (`metar_gap <= -4`) | on | **off** |
| per-fire cap | 500 | **50** |

PRECOMMIT's cap 500 is the **scale target**, gated on booklog depth. One config line
reverts either.

Explicitly *not* established, per PRECOMMIT — do not build on these:
the cap sweep and the cap≈2000 optimum, flip-at-reprice economics, any winter behaviour,
that the gap filter beats the unfiltered rule, and that a real-time 1-minute ASOS feed
exists at acceptable cost.

---

## 4. Repository map

```
config.yaml          every frozen number, with its source tagged; sha256 logged on every order
PRECOMMIT.md         governing document, append-only, addenda A1-A12
BUGS.md              six bug families, with the grep for each
AUDIT-lookahead.md   every settled-outcome field touching a fire-time predicate
PHASE0.md PHASE1.md  what was built and what was decided, per phase
run.py               CLI

wxbot/
  signal.py     THE rule. pure. read this first.
  types.py      Obs / ObsWindow / MarketState / Signal. tz-aware UTC, asserted at boundaries.
  config.py     loader + validation (refuses configurations whose limits are dead code)
  strikes.py    market title -> strike
  feeds/        Feed interface; iem.py (archive + currents), synoptic.py (stub)
  kalshi.py     market data, RSA-PSS signing, v2 order placement, rate limiting
  harness.py    live loop; paper and micro-pilot are the same path
  replay.py     the same evaluate(), driven by the IEM archive. the regression test.
  risk.py       every limit. strategy proposes, this disposes.
  store.py      SQLite journal: signals, orders, drill_orders, books, kill-switch state
  oplog.py      structured JSONL logs
  pnl.py        settled P&L in the research scripts' arithmetic
  drill.py      execution drill (exercises the order path without the signal)
  reconcile.py  boot reconciliation against Kalshi positions

tools/           one question per script; each regenerates a number that used to be prose
  booklog_supervisor.py  keeps the order-book logger alive, alerts on death/stall/disk
  economics.py           net, ROI, peak capital, worst day, at any cap
  volume_lookahead.py    bug #7: final-volume vs fire-time-volume fire sets
  sleeping_baseline.py   recovers the kill-switch baseline definition
  gap_stats.py           regenerates PRECOMMIT's logistic regression and bounds
  error_tripwire.py      the binomial thresholds, and where the live record stands
  depth_at_cap.py        was the cap resting at our price? (gated: needs 14 days of booklog)
  adverse_selection.py   the 27x claim, against resting depth (same gate)
  signer_walkthrough.py  the six-step live order-path proof
```

---

## 5. The numbers that matter, all regenerated

Every figure below comes from `tools/economics.py` on the **current** fire set: fire-time
volume, whole contracts, local city-day boundaries, sentinel rows dropped. The stale
versions in PRECOMMIT's body are superseded by addenda A8/A11.

| configuration | fires | errors | net / 58d | peak capital | ROC | worst portfolio day |
|---|---|---|---|---|---|---|
| gap-filtered cap 500 (old start) | 33 | 0 | $2,285 | $450 | 508% | +$4 (no losing day) |
| **unfiltered cap 50 (the pilot)** | **400** | **43 (10.8%)** | **$5,093** | **$369** | **1,380%** | **−$41** |
| unfiltered cap 100 | 400 | 43 | $8,855 | $724 | 1,222% | −$82 |
| unfiltered cap 500 (scale target) | 386 | 38 (9.8%) | $24,544 | $2,299 | 1,068% | −$410 |

**Why the pilot changed** (A8): at cap 50 the unfiltered rule risks *less* peak capital
than the gap-filtered config at cap 500, with 12× the fires and **43 observable errors
instead of 0**. A config that can be wrong in a way you would notice is the entire point of
a pilot.

**The caveat attached to every number above.** Sizes come from the consumed-liquidity proxy
— contracts that *printed* between the fire and the reprice — which is a floor on
liquidity, measured over a window whose length depends on how fast the market repriced
(`AUDIT-lookahead.md` A3). Peak capital is built from those sizes and is the denominator of
ROC. **Two weeks of booklog replaces the proxy. Do not scale off the current ROC.**

---

## 6. Risk layer — what is enforced, and against which clock

All of it lives in `wxbot/risk.py`. Strategy code cannot reach past it.

| limit | value | reads |
|---|---|---|
| per fire | 50 contracts | — |
| per city-day | 500 contracts | the **city's local** calendar day |
| per day notional | $1,500 | one exchange day, `America/New_York` |
| daily loss breaker | $200 | **realised P&L** from Kalshi positions, by market date |
| loss breaker, degraded | $600 | committed capital, only when the exchange is unreachable; alerts |
| signal staleness | 120s | no chasing |
| kill switch | halve <24%, stop <20%, 2 weeks | sleeping fraction over **volume-qualifying fires, gap filter ignored**, in 7-day blocks from 2026-06-27 |
| error tripwire | halve at 13, stop at 16 errors per 100 settled fires | exact binomial bounds vs an assumed 9.8% |

Two of these were live misconfigurations found by walking the bug taxonomy, and both are
instructive — see `BUGS.md` F3 and PRECOMMIT A9/A10.

---

## 7. The rules of engagement — read this before you touch anything

These were learned expensively. They are not style preferences.

1. **`PRECOMMIT.md` is append-only.** Never edit its body. Add a dated addendum. Every
   number in it must name the script that regenerates it; if none exists, it is a claim,
   not a result (addendum A6 is the list of remaining claims).
2. **A number that exists only in prose is not a result.** Two were found this way — a
   "$8.50 median trade" that exists nowhere (deleted, do not go looking for it) and the
   kill-switch baseline series (definition recovered, now regenerated by a script).
3. **When a number was set against one configuration and the configuration changes,
   re-derive it and say so.** Do not preserve the digit. This has now happened three times
   (A9, A10, A11) and each was a live bug.
4. **Do not re-tune the signal.** Parameter search is finished. Plumbing only.
5. **Every correction so far has moved against the strategy.** Coef 0.168→0.140, p
   0.29→0.37, bound 7.6%→8.9%, sample 38→35→33, net $2,716→$2,659→$2,285. That is what
   removing optimistic errors looks like. **Your working estimate of the edge belongs at
   the pessimistic end of every range in this document, not the middle.**
6. **Assume bug #11 exists and is live in code that currently looks correct.** Ten have
   been found; the rate has been roughly constant under scrutiny. `BUGS.md` has the six
   families and the grep for each. Walk them rather than waiting.
7. **Ask when a number is not in PRECOMMIT.** Do not invent it, and do not carry one over
   from a research script without confirming it is the frozen one.

---

## 8. Bug families (`BUGS.md` has the detail and the greps)

| family | instances | how it is caught |
|---|---|---|
| F1 lookahead — post-decision information in a decision | 5 | grep every settled-outcome field for use in a *predicate* |
| F2 sentinel / NaN satisfying a comparison | 3 | grep `-999`, `999`, `nan`; ask which comparisons each silently passes |
| F3 definitional drift — code means something else than the doc | 3 | enumerate every term the implementation must interpret; pin each in config with a test |
| F4 fractional sizing | 1 | any size/count typed `float` |
| F5 phantom number from prose | 3 | take each number in the governing doc and find its script |
| F6 external contract drift — the API changed under us | 1 | **no grep exists.** Only exercising the real path finds it. |

F6 was found the first time a real order was attempted: `POST /portfolio/orders` now
returns HTTP 410 and the v2 endpoint is a *different contract* — `side` is bid/ask on the
YES leg, so **buying NO is an ask at 1 − our cost**. Getting that wrong fills instantly at a
terrible price rather than erroring. It has its own test. Assume other external contracts
(IEM endpoints, candle schema, positions shape) can move the same way.

---

## 9. How to run it

```bash
cd ~/all_repos/weather-bot

python3 -m pytest tests/ -q                  # 102, fast
WX_FULL_REPLAY=1 python3 -m pytest -q        # 131, the real regression

python3 run.py paper                         # live loop, logs would-be orders, sends nothing
python3 run.py replay --start 2026-06-27 --end 2026-08-24
python3 run.py show-config                   # resolved config + hash
python3 run.py export-orders > orders.json   # compliance-shaped order log
python3 run.py drill --dry-run               # order path, constructed and signed, not sent
python3 run.py drill-stats                   # ack/cancel latency, reject codes, fills

source ~/.kalshi/env                         # KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH
python3 run.py drill                         # real orders: 1 contract, <=5c, cancelled in 20s
python3 run.py micro-pilot --dry-run
```

`--demo` runs against Kalshi's demo exchange with **separate credentials**
(`KALSHI_DEMO_*`) and a **separate journal** (`state/wxbot-demo.sqlite3`). It refuses to
fall back to production credentials. There is no demo key yet; the production key returns
`authentication_error / NOT_FOUND` there, which is correct, not a bug.

Credentials live in `~/.kalshi/env`, mode 600 in a 700 directory, outside every repo.
Nothing in this repo, its logs, or its order journal contains a credential value.

---

## 10. Open questions, in dependency order

1. **Depth at cap 50** — `tools/depth_at_cap.py`, needs 14 days of booklog (has 2, lands
   ≈2026-09-08). At cap 50 the cap binds on **76%** of fires (vs 39% at cap 500), so the
   backtest now assumes 50 contracts were at the touch on three quarters of them. *If 50
   was not there, the strategy does not work at any size.* This is the most important open
   question in the project.
2. **Adverse selection** — `tools/adverse_selection.py`, same gate. "Losers offered 27×
   more size than winners" justifies the whole cap structure, is unregenerable, and was
   computed on the proxy. If it survives on resting depth it is a strong result.
3. **Pre-registered, do not touch early**: does resting depth at the fire minute predict
   loss? Registered in `depth_at_cap.py` before the data exists — median split, Fisher
   exact, no search over cutpoints. On the proxy the thinnest 96 fires had 0 losers against
   43 in the other 304, but "thin" partly means "repriced fast", which is circular.
4. **The Synoptic decision — deadline 2026-09-25, hard.** Budget $1,500/quarter was 4% of
   the unfiltered rule at cap 500; it is **18.8%** of the pilot at cap 50. Decision rule,
   pre-committed in A11: *buy at or under 10% of the honest quarterly net at the largest
   cap the depth data supports.* So question 1 decides this, and it lands first. If no
   source is confirmed under budget by the deadline, **this becomes a research artifact,
   not a bot** — that commitment stands.
5. **Funding.** $5.23 against a pilot needing ~$369. Nothing about fills can be learned
   until this is resolved. The drill works at this balance; the pilot does not.
6. **Rotate the production API key.** It was pasted into a chat transcript on 2026-08-27.
   It works and is stored correctly now, but the exposure already happened.
7. **Phase 2**: nightly reconciliation daemon (re-run the frozen backtest over the previous
   day and diff against what the bot did), and settlement ingestion for the reconciler.

---

## 11. Environment notes that will otherwise waste your time

- **Disk was at 100%** on 2026-08-27 (302MB free of 228GB). Cleared to ~14GB from npm cache
  (7.1G), app-updater staging (3.1G), pip and brew. It filled up once; check
  `df -h /System/Volumes/Data` before any large fetch. A full 20-city 60-day replay pulls
  ~200MB of 1-minute archive.
- **booklog sleeps 03:00–13:00Z** by design. The supervisor knows; don't call it a stall.
- **This is a laptop with a 1-minute sleep timer.** The supervisor runs under `caffeinate`.
  Booklog belongs on the VPS with a launchd/systemd unit — it is two weeks of wall-clock
  data behind a hard deadline, on a machine that travels.
- **PyYAML is not installed.** `wxbot/config.py` parses the strict subset `config.yaml`
  uses and raises on anything it does not recognise. A test cross-checks it against PyYAML
  when PyYAML is present.
- **The research repo has no git.** Only `weather-bot` is versioned.
- **IEM's 1-minute archive is slow** (~40s per station-week) and its cache under
  `weathertest/data/onemin/` was deleted once for disk. Re-fetching 20 cities × 60 days
  takes 1–2 hours. It is cached now.
- Kalshi rate-limits bursts of reads; the client has a token bucket at 8 req/s and retries
  429s on GETs only — never on an order POST, because a 429 on a send may still have landed.

---

## 12. If you do exactly one thing

Check booklog is alive and accruing:

```bash
pgrep -f weathertest/booklog.py && ls ~/all_repos/weathertest/booklog/*.jsonl.gz | wc -l
tail -3 logs/alerts.jsonl
```

It gates questions 1, 2, 3 and 4 in §10, it is the only thing in this project that cannot
be rushed, and it has already died silently once.
