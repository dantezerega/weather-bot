# Phase 1 — execution layer

Started 2026-08-27. Micro-pilot stays gated on the signer walkthrough.

## Done

| requirement | status |
|---|---|
| idempotent orders, client IDs from `(station, ticker, signal_minute)` | done (ported early in Phase 0) |
| crash-safe state in SQLite, not memory | done; additive migrations, `synchronous=FULL` |
| **boot reconciliation against Kalshi positions, refuse + exit non-zero** | **done** — `wxbot/reconcile.py` |
| risk limits enforced in the order layer only | done; every limit tested |
| daily loss circuit breaker | done ($700), flagged: fed committed capital until settlement ingestion |
| per-fire latency budget as structured fields | done; `latency_measured` marks modelled stamps |
| clean exportable order log | done; `run.py export-orders` |
| **timezone semantics for every daily boundary** | **done** — `boundaries:` in config, asserted, tested |
| **`--dry-run` order path: signed, constructed, not sent** | **done** |
| **execution drill** | **done** — `wxbot/drill.py` |

Boot reconciliation compares net contracts per ticker (YES positive, NO negative, drill
orders included) against `/portfolio/positions`. An unexplained break refuses to trade and
exits 3. A market that settled while the journal still records the fill is classified
separately and printed rather than treated as a break — that is expected until settlement
ingestion lands, and "expected" is exactly the label a real break would hide under.

## Execution drill

The signal cannot exercise the order path. On the METAR-driven rule the starting config
fires roughly fifteen times in thirty days, and those fires are a different rule than the
one being tested — nowhere near enough to learn what a reject code looks like.

`python3 run.py drill` places one contract per order, resting at `best_bid - 25c` and never
above 5c outright, on liquid markets, cancelled after 20 seconds. Roughly 90 orders an hour
against its own budget (`max_orders_per_day: 300`, `max_notional_usd_per_day: 25`), its own
table (`drill_orders`), and its own deterministic client order IDs. It refuses to run unless
`execution_drill.enabled` is set, and `--dry-run` exercises construction with no credentials.

`run.py drill-stats` reports what it is for: ack latency percentiles, cancel latency, status
counts, reject codes by frequency, and any contracts that actually filled.

Run it alongside the signal-driven micro-pilot, not instead of it.

## The $250 question

It is a **total** cap, per the build spec ("hard-capped at 5 contracts per fire and $250
total notional at risk"). At 5 contracts and a ~60c median entry that is ~$3 a fire, so it
allows ~80 fires — against an expected ~15 in thirty days. It is not the binding constraint
and does not starve the pilot of data. The fire rate is the constraint, which is what the
drill is for. The drill's budget is separate and does not consume it.

## Regenerated economics — the numbers actually being decided on

Every dollar figure in PRECOMMIT came from a run with final settled volume, fractional
contracts, and UTC day boundaries. `tools/economics.py` recomputes them with fire-time
volume, sentinels dropped, whole contracts, and the per-city-day cap on the city's local
day:

| | PRECOMMIT (stale) | regenerated 2026-08-27 |
|---|---|---|
| trades | 38 | 33 |
| errors | 0 | 0 |
| cumulative deployed | — | $3,229 |
| net | $2,659* | **$2,285** |
| ROI on deployed | — | +70.8% |
| **peak concurrent capital** | **$500** | **$450** |
| **return on peak capital** | **532%** | **+508%** |
| worst day | — | +$4 (no losing day) |

\* the $2,659 figure was itself a correction of $2,716; both were fractional-contract runs
on the 35-fire set.

Five trades hit the per-fire cap, three were cut by the per-city-day cap (338 contracts),
and 10.5 contracts were lost to whole-number flooring.

The scale target -- unfiltered haircut 0, the config the starting config is meant to
graduate into -- regenerates almost exactly where PRECOMMIT left it:

| | PRECOMMIT (stale) | regenerated 2026-08-27 |
|---|---|---|
| trades | 424 | 386 |
| error rate | ~9.5% | 9.8% (38 losers) |
| net | — | $24,544 |
| ROI on deployed | 44.2% | +43.5% |
| **peak concurrent capital** | **$2,400** | **$2,299** |
| **return on peak capital** | **1,073%** | **+1,068%** |
| worst day | −$410 | **−$410** (2026-07-19) |

Three structural claims survive regeneration intact: the unfiltered rule has ~2x the ROC
of the starting config (1,068 vs 508), ~10x the dollars ($24,544 vs $2,285), and the
per-city-day cap holds the worst day at exactly the −$410 PRECOMMIT claims. That the worst
day reproduces to the dollar, now computed on *local* city days rather than UTC, is the
strongest single check any of these numbers have passed.

So the corrections landed asymmetrically: the 424-fire set absorbed them (1,073 -> 1,068)
while the 33-fire set moved (532 -> 508, net down 14%). That is what a small sample does,
and it is another reason the starting config's justification is capital risked rather than
demonstrated safety.

**Every dollar figure on this page still inherits one known bias**: sizes come from the
consumed-liquidity proxy, measured over a post-decision window (AUDIT-lookahead.md A3).
Peak capital is the denominator of ROC, and it is built from those sizes. Two weeks of
booklog replaces the proxy; until then, treat ROC as proxy-dependent. Peak capital fell with the trade
count, so return on capital held up better than net did — but it is still a 32-to-33 trade
sample with zero errors, which is not evidence of a zero error rate.

**Every correction so far has moved against the strategy.** Coef 0.168 → 0.140. p 0.29 →
0.37. Zero-event bound 7.6% → 8.9%. Sample 38 → 35 → 33. Net $2,716 → $2,659 → $2,285. That
is what removing optimistic errors looks like, and it is the right direction of travel, but
it means the working estimate of the edge belongs at the pessimistic end of every range
quoted here — not the middle. The starting config's justification is unchanged and remains
what it always was: **it risks about $450, not that it is demonstrably safer.**

## The pilot config changed

PRECOMMIT's starting config (gap-filtered, cap 500) is superseded by the **unfiltered rule
at cap 50**: fewer dollars at risk ($369 peak vs $450), 12x the fires (400 vs 33), 43
observed errors instead of 0, and more than twice the net. Reasoning and the full cap
sweep are in PRECOMMIT addendum A8; `config.yaml` carries the two changed lines and either
reverts on its own.

What this does to the pilot in practice: the micro-pilot's own caps (5 contracts, $250
total) are unchanged and still bind first, so nothing about capital at risk moves today.
What moves is the fire rate -- roughly 10x more fires reaching the order path, which is the
entire reason to prefer it.

Portfolio-day risk was measured separately from city-day risk for the first time (A9). The
worst portfolio day, −$410, was a single trade in a single city; the second worst, −$349,
was seven cities on one day, so correlated regional weather is real. Two limits were
calibrated against the wrong statistic and are fixed: the daily notional cap would have
blocked trades twice in 59 days at cap 500, and the loss breaker was set for a cap the
pilot no longer runs (now $200, with $700 recorded for the scale target). `config.py`
refuses to load a configuration where either limit is dead code.

## Risk numbers re-derived at the pilot's own cap

The loss breaker read *committed capital*; it was calibrated on *realised loss*. At cap 50
those differ by an order of magnitude -- committed capital runs to $369 on a winning day
against a worst realised loss of $41 -- so the $200 threshold would have halted trading on
18 of 59 days with nothing wrong. The input is fixed rather than the number: the breaker now
reads realised P&L from Kalshi's positions endpoint, attributed by the market's own ticker
date, and degrades loudly to committed capital only when the exchange is unreachable.
Worst-day and losing-day series are now measured natively at cap 50, not scaled from cap
500: -$41 worst day, 2 losing days of 59, -$45 total.

The cap-50 depth assumption is the new load-bearing one. The cap binds on 76% of fires
(against 39% at cap 500), so the backtest assumes 50 contracts were at the touch on three
quarters of them. `tools/depth_at_cap.py` puts that question to booklog directly and
refuses to answer on under two weeks.

## Error-rate tripwire

The failure the pilot exists to find had nothing watching for it. Pre-committed before any
money: exact one-sided binomial bounds against the assumed 9.8% rate, enforced in the order
layer alongside the kill switch, with the more cautious of the two always winning. No
verdict before 100 settled fires; at 100, halve at 13 errors and stop at 16 (16.0%
observed, P(false stop) = 3.4%). Settled outcomes are synced from the exchange's own
realised P&L every sweep, so one market counts once however many orders filled in it.
`tools/error_tripwire.py` prints the table and where the live record stands against it.

The degraded loss-breaker path got its own threshold ($600, above anything the backtest
ever committed in a day at cap 50) because it reads committed capital rather than realised
loss -- the same statistic mismatch A10 fixed, which the fallback had quietly reinherited.
Every use of the degraded path alerts.

## The Synoptic budget now depends on the depth answer

$1,500/quarter was 4% of the unfiltered rule at cap 500. At the pilot's cap it is **18.8%**
of quarterly net, before the VPS and before any of the operator's time. The decision rule is
written down in PRECOMMIT A11 -- buy at or under 10% of the honest quarterly net at the
largest cap the depth data supports -- so booklog (≈Sept 8) decides the money before the
deadline (Sept 25), rather than the deadline deciding it.

## Demo exchange

`--demo` on `run.py` (paper, micro-pilot, drill, drill-stats, export-orders) and on the
signer walkthrough. Demo is a different exchange with a different account behind it, so it
gets different credential variables (`KALSHI_DEMO_*`) and a different journal
(`state/wxbot-demo.sqlite3`). It refuses to fall back to production credentials: silently
sending real orders while every log line says "demo" is the failure this prevents.

Production auth is verified end to end (signed read, positions, reconciliation, orders --
all clean). Demo auth needs a demo account and its own API key; the production key returns
`authentication_error / NOT_FOUND` there, which is the expected answer, not a bug.

## Signer walkthrough — PASSED 2026-08-27, on production

Run end to end against the live account with one contract at 1c on
`KXHIGHNY-26AUG27-T80` (bid 34c, so a 1c resting bid could not fill):

| step | result |
|---|---|
| 1 signed read `/portfolio/balance` | PASS — the from-scratch RSA-PSS signer authenticates |
| 2 place 1 contract, resting, at 1c | PASS after the v2 port — `order_id 01a0415c…` |
| 3 read the order back | PASS — `remaining 1.00`, `fill 0.00` |
| 4 cancel, confirm | PASS — `reduced_by 1.00`, status `canceled` |
| 5 re-send the same client_order_id | PASS — **no second order was created** |
| 6 SIGKILL between journal write and send, restart | PASS — restart returned `duplicate_skipped`, sent nothing |

Total cost: $0.00. Balance $5.2270 before and after, zero positions, zero fills.

Step 2 failed on the first attempt with HTTP 410 `deprecated_v1_order_endpoint` — the order
API had moved under us. See BUGS.md F6: the v2 endpoint is a different contract, and the
part that matters is that `side` is now bid/ask on the YES leg, so buying NO is an **ask at
1 − our cost**. Getting that wrong would have offered YES far under the market and filled
instantly at a terrible price, rather than erroring. It has its own test.

Step 6 was a real `kill -9` between the journal write and the send, in a subprocess, with
`create_order` replaced by the kill so the crash lands exactly where it hurts. The journal
row survived (SQLite, `synchronous=FULL`), and the restart refused the duplicate.

## Queued, blocked on wall-clock

- `tools/adverse_selection.py` — re-asks "losers offered 27x more size than winners"
  against booklog's real resting depth instead of the consumed-liquidity proxy. Refuses to
  report on fewer than 14 days of book log or 20 settled fires; currently 2 days. This is
  load-bearing: it justifies the cap structure, and it is the finding a writeup would lead
  with. If 27x survives on resting depth it is a strong result; if it does not, the cap
  structure needs rethinking before scaling past the starting config.
- `tools/depth_at_cap.py` — was the cap resting at our price at the fire minute? The cap
  binds on 76% of fires now, so this gates the size assumption entirely.
- Nightly reconciliation daemon (Phase 2) — not started.
- Settlement ingestion for the reconciler. The loss breaker no longer needs it: realised
  P&L comes straight off the positions endpoint.

## The calendar

~30 days to the 2026-09-25 Synoptic deadline. Booklog needs 14 of them and is running.
The drill and the micro-pilot both accumulate in wall-clock time and both sit behind one
manual step: `tools/signer_walkthrough.py`, which needs credentials and a person watching.
Everything else in Phase 1 is done.
