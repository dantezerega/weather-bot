# Pre-commitments — set 2026-08-26, before any capital

> **Corrections, recovered definitions and regeneration scripts follow in the
> dated addendum at the end of this file (2026-08-27). This document is
> append-only: nothing above the addendum has been edited, and some of it is
> superseded there.**

Written now because these will not be set honestly once there is money on them.

## Kill switch
Track **sleeping-mode fraction** weekly: share of rule fires where the market has
not yet repriced (entry cost < 85c) at fire time.

- Baseline over 2026-06-27 .. 2026-08-24: 26,32,31,29,27,27,32,30,29 (mean 29%)
- **STOP TRADING** if the weekly figure is below **20%** for two consecutive weeks.
- Reduce size 50% if below 24% for two consecutive weeks.

Rationale: competition arrives after the backtest sample, not during it. The
decay question is not answerable statistically from 9 weeks (95% CI on the ROI
slope was [-4.16, +2.34] pts/week, i.e. only a total-edge-death-in-11-weeks bleed
is detectable). So it is converted into a live tripwire instead.

## Starting configuration
`3-of-10min despike, haircut 0, entry cost < 85c, + metar_gap <= -4 filter`
- 38 trades / 60 days, 0 observed errors

**Justification is size, NOT statistics.** Be explicit, because the statistical
version would license scaling up on false confidence:

- Continuous test failed. Logistic regression of loss on gap over all 424 fires:
  coef +0.168, SE 0.159, z=+1.06, **p=0.29**. Correctly signed, not significant.
- The bins are a cliff, not a gradient (0/12, 0/9, 0/17 | 11.7%, 12.4%, 8.4%),
  which is the shape of a fitted bin edge, not a mechanism.
- Rule of three on 0/38 bounds the true error rate at **7.6% upper 95%**, against
  a 10.1% base rate. **Not distinguishable.** The filter is NOT demonstrated to
  be better than the unfiltered rule.
- Raw p=0.011 becomes ~0.07 after accounting for the scan over ~6 cutpoints.
- The city-split "OOS" test was the same 60 days, same weather regimes, same
  market-maker behaviour -- a second slice of one summer, not a held-out test.
  The temporal split (Jul 0/24, Aug 0/13) is better evidence and is still weak
  individually (p=0.084, p=0.155).

The real reason to start here: it deploys **$500 of peak capital instead of
$2,400**, so a modelling error that has survived every test so far costs 1/5 as
much to discover live. Unfiltered haircut 0 has ~2x the ROC (1,073% vs 532%) and
10x the dollars; it is the better strategy in expectation and should be the
target once the order book log validates depth. Do not read the 0/38 as evidence
it is safer.

## Position limits
- per fire: 500 contracts (PROVISIONAL — rests on consumed-liquidity proxy)
- per city-day: 500 contracts (costs 0.2 ROI pts, cuts worst day -$542 -> -$410)
- Kalshi's own per-member limit is UNKNOWN; confirm with Kalshi before sizing up.

## Numbers that are NOT yet earned
- Flip-at-reprice ROC (1,862%) requires two fills in thin books. Quote
  hold-to-settlement (1,073%) until the log shows resting depth on both sides.
- The entire cap sweep, including the cap~2000 optimum.
- Any winter dollar figure. Winter prices do not exist; only signal
  characteristics were measured.

## Known open risks
- Live 1-min ASOS has no verified real-time source. IEM's archive lags >3h.
- 60-day sample is essentially the product's entire life (series launched 2026-06-19).
- Adverse selection: losers offered 27x more size than winners.

## Synoptic decision — budget and deadline (set 2026-08-26)
The live 1-minute ASOS feed is the only unresolved item that costs money, and the
only one that cannot change the decision to proceed. Deciding now, not by drift:

- **Budget:** up to $1,500/quarter for a real-time 1-min ASOS feed.
  Context: unfiltered rule nets ~$39k/quarter at cap=500; the gap-filtered
  starting config nets ~$4k/quarter. $1,500 is 4% of the former, 38% of the
  latter -- acceptable for the first, marginal for the second.
- **Deadline:** 2026-09-25 (30 days). If no source is confirmed delivering
  1-minute ASOS at <15 min latency within budget by then, **this becomes a
  research artifact, not a bot.** Stop and write it up.
- Latency requirement is <15 min (measured: ROI ~33% at 15 min lag, ~30% at 30).
- Candidates: Synoptic Data (token required, 401 on open access), MADIS (public
  but carries no 1-min ASOS -- checked, only metar/sao/maritime/raob), NOAAPort
  or Unidata IDD via LDM (free but needs a relay and a running LDM node), or
  asking IEM directly how they ingest theirs.


---

# ADDENDUM — 2026-08-27

Append-only. The text above is the original pre-commitment, unedited. Everything below is
a correction, a recovered definition, or a number that turned out not to be regenerable.

**Rule adopted with this addendum:** PRECOMMIT is append-only, and every number in it must
name the script that regenerates it. A number that exists only in prose is not a result.

## A1. `volume > 2000` was a fire-time filter fed final settled volume  (bug #7)

Every research fire path (`depth.py:42`, `exposure.py:29`, `oos.py:45`, `latency.py:31`,
`hcdecide.py:29`) skipped markets on `volume_fp`, which on a settled market is the whole
day's volume -- most of it traded after the fire, much of it caused by the repricing this
strategy trades against.

Measured by `tools/volume_lookahead.py` (weather-bot), which re-derives cumulative volume
at each fire minute from 1-minute candles:

- **Starting configuration: unchanged.** All 36 of its priced fires had already cleared
  2,000 contracts at the fire minute. The "0 observed errors" record does not rest on a
  filtered sample.
- **Unfiltered rule: 13 of 453 trades removed** (2.9%), all winners, none added. Error rate
  9.5% -> 9.8%. Net at a flat 500 contracts $73,050 -> $71,240. The lookahead was *diluting*
  the edge, not inflating it: the 13 returned +39.3% against the set's +57%.

Fixed in the bot: replay resolves the floor against fire-time volume
(`feeds.replay.volume_at_fire`). The filter should eventually be a book-derived liquidity
proxy, not a volume number; that waits on the order-book log.

## A2. The kill-switch baseline series: definition recovered

`26,32,31,29,27,27,32,30,29` appears only in the text above; no research script computes a
weekly sleeping-mode fraction. `tools/sleeping_baseline.py` recomputes it under twelve
candidate definitions. Exactly one reproduces it -- 7 of 9 weeks exact, total error 3 pts:

> **share of fires on volume-qualifying markets, GAP FILTER IGNORED, still under 85c,
> bucketed into fixed 7-day blocks from 2026-06-27.**

Regenerated series: `tools/sleeping_baseline.json`.

This matters for the tripwire, not just the record. Measured over the fires the *starting
config actually trades* -- the gap-filtered population -- the same sample reads **22%**:
below the 24% halve threshold, and below the 20% stop threshold in four of nine weeks. A
bot measuring it that way would have halved size and then stopped within weeks of launch,
with the edge intact, and the halving would have looked exactly like the decay the
tripwire exists to catch.

## A3. "38 trades / 60 days" is 35

`sep.py:45` sets `metar_max = -999` when no METAR has published before the fire, making
`metar_gap = -999 - threshold` ~= -1075, which passes `<= -4`. Three MSP fires ride in that
way (`KXHIGHTMIN-26JUL08-T78`, `-26JUL31-T75`, `-26AUG04-T76`). `hcdecide.py:34` -- the
script whose table this document quotes -- skips them. All three won, so 0 observed errors
holds either way. The bot ships the 35-trade reading (`gap_filter_requires_metar: true`).

## A4. Sizes are whole contracts

The research fill model produced fractional sizes (a trade of 51.8 contracts). Floored:
the 2c winner `KXHIGHPHIL-26AUG17-B87.5` nets +$49.91, not +$50.68; the starting config
nets $2,654.28 across 35 trades, not $2,659.17.

## A5. The statistical argument had no script; now it has one

None of the statistics in "Starting configuration" above were computed by anything in the
research repo -- `grep -l "logistic\|regress\|coef\|binom" *.py` returns nothing.
`tools/gap_stats.py` regenerates them from the honest (fire-time-volume) fire set:

| | this document | regenerated |
|---|---|---|
| logistic coef, loss on gap | +0.168 | +0.140 |
| SE | 0.159 | 0.158 |
| z | +1.06 | +0.89 |
| p | 0.29 | 0.37 |
| gap <= -4 subset | 0/38 | 0/32 |
| zero-event upper 95% | 7.6% | 8.9% |
| base rate | 10.1% | 9.8% |

The conclusion is unchanged and slightly *weaker*: correctly signed, not significant. The
filter is still not demonstrated to beat the unfiltered rule. Numbers differ because the
fire set differs (fire-time volume, sentinel rows dropped, IEM revisions since August).

## A6. Numbers above that still have no script

Regenerable: ROC and peak capital (`hcdecide.py`, `exposure.py`), the latency/ROI curve
(`latency.py`), depth percentiles (`depth.py`), the OOS city table and base rate
(`oos.py`, `placebo2.py`), the fire sets and error records (weather-bot `replay.py`).

Not regenerable by any script, and therefore to be treated as claims rather than results
until one exists:

- the scan adjustment "raw p=0.011 becomes ~0.07 after ~6 cutpoints"
- the temporal-split p-values (0.084, 0.155)
- "losers offered 27x more size than winners"
- the quarterly extrapolations (~$39k, ~$4k) and the "$500 vs $2,400 peak capital" pairing
- "Kalshi's own per-member limit is UNKNOWN" -- still unknown, still unasked

One number named in the build spec, a "$8.50 median trade", was searched for across every
sizing, cap and exit model and exists nowhere in the research record. It is deleted, not
reconstructed.

## A7. Boundaries the document never named, now pinned in config

- **Per-city-day** counts the **city's local calendar day** (what Kalshi settles on). UTC
  days break at 18:00 in Denver and 17:00 in Los Angeles -- mid-session -- which would have
  handed a city a fresh 500-contract allowance on a summer evening.
- **Portfolio-wide daily limits** count one exchange day, `America/New_York`.
- **Kill-switch weeks** are fixed 7-day blocks from 2026-06-27, not trailing windows.
- **Daily loss breaker** $700 (two full losses at a 65c entry, cap 500); **daily notional**
  $1,500. Neither is in the original text. While the breaker is fed capital committed today
  rather than realised P&L, $700 always binds before $1,500.

## A8. The starting configuration is superseded  (2026-08-27)

PRECOMMIT starts at the gap-filtered rule, cap 500, justified explicitly as size and not
statistics: **"$500 of peak capital instead of $2,400."** That reasoning is unchanged and
is what supersedes it -- the same argument now points somewhere else.

Measured by `tools/economics.py` on the current fire set (fire-time volume, whole
contracts, local city days):

| pilot candidate | fires | errors | peak capital | net | ROC | worst portfolio day |
|---|---|---|---|---|---|---|
| gap-filtered, cap 500 (PRECOMMIT) | 33 | 0 | **$450** | $2,285 | 508% | +$4 (no losing day) |
| unfiltered, cap 25 | 400 | 43 | $191 | $2,787 | 1,458% | −$21 |
| **unfiltered, cap 50** | **400** | **43** | **$369** | **$5,093** | **1,380%** | **−$41** |
| unfiltered, cap 100 | 400 | 43 | $724 | $8,855 | 1,222% | −$82 |

At cap 50 the unfiltered rule risks **less** peak capital than the gap-filtered config at
cap 500 ($369 vs $450), while producing **12x the fires** (400 vs 33), **43 observed errors
instead of 0**, and more than twice the net. Every axis the pilot exists to serve moves the
same way, and the config being exercised becomes the one actually intended for trading
rather than a 32-trade subset never claimed to be better.

The gap filter's case had also weakened twice since it was written: 0/38 became 0/32 against
a ~10% base rate (`tools/gap_stats.py`), and its economics moved 14% on a correction the
424-fire set absorbed entirely (1,073% -> 1,068% ROC).

**Changed in `config.yaml`:** `gap_filter_enabled: false`, `per_fire_contracts: 50`.
PRECOMMIT's 500 is retained as the scale target, gated as before on two weeks of booklog
depth. One line reverts either.

## A9. Portfolio-day risk, and two limits that were calibrated wrong

The per-city-day cap bounds one city. Nothing bounded a bad day across many, so the
portfolio day was measured separately (unfiltered, cap 500, 59 trading days):

- worst portfolio day **−$410**, and it was a *single trade in a single city*
- second worst **−$349 across 7 cities on one day** -- correlated regional weather is real,
  it is simply not the largest single loss in this sample
- 7 losing days of 59, totalling −$1,090
- heaviest day deployed **$2,299**, median $850

Two consequences, both fixed:

1. **`per_day_notional_usd: 1500` would have blocked trades twice in 59 days at cap 500**
   ($2,299 and $1,556 deployed). It does not bind at the cap-50 pilot ($369 peak), but it
   must be raised alongside any return to cap 500 -- a "never binds" limit that binds is a
   silent size cut that looks like a quiet market.
2. **The loss breaker was calibrated to a cap the pilot no longer runs.** $700 was two full
   losses at cap 500. At cap 50 it is 17x the worst observed day -- inert. Re-derived to
   **$200** (~5x the worst day at this cap, ~6 full losses). $700 is recorded for the
   scale target.

`wxbot/config.py` now refuses to load a configuration where the breaker would trip on two
ordinary losses at the configured cap, or where the daily notional cap sits below the
breaker (which would make the breaker dead code).

## A10. Two risk numbers re-derived natively at the pilot's own cap  (2026-08-27)

**The loss breaker was calibrated against a statistic it does not read.** $200 came from
the worst portfolio day at cap 50 (-$41, measured natively at that cap: only 2 losing days
in 59, -$45 in total). But the Phase 0 breaker input was *capital committed today*, which
at cap 50 runs to a median $148 and a maximum $369 -- on winning days. A $200 threshold
against that proxy would have halted trading on **18 of 59 days** with the strategy working
perfectly.

Fixed by changing the input, not the threshold: the breaker now reads **realised P&L from
Kalshi's positions endpoint**, attributed to the day by the market's own ticker date
(`KXHIGHNY-26AUG27-B80.5` is 2026-08-27's market and nothing else's). No settlement
ingestion pipeline was needed for this after all. When the exchange is unreachable it
degrades to committed capital and says so in the refusal reason, because a breaker silently
reading a different statistic than it was calibrated on is worse than no breaker.

**Depth at the new cap is now load-bearing.** At cap 500 the cap itself was the binding
constraint on 39% of fires; at cap 50 it binds on **76%**, so the backtest now assumes 50
contracts were reliably available at the touch on three quarters of fires. By the print
proxy: 50 available on 76% of fires, 25 on 84%, 500 on 39%. The 96 fires where the proxy
could not supply even 50 contracts (median 14) contained **zero losers** and $815 of the
$5,093 net.

That is a floor, not the book. `tools/depth_at_cap.py` asks booklog directly -- at the fire
minute, was the cap resting at our price -- and refuses to answer on under two weeks of
data. It is the same gate as the adverse-selection question and it is the more important
one: if 50 was not there, the strategy does not work at any size.

## A11. The Synoptic budget, re-derived against the config actually being run  (2026-08-27)

The $1,500/quarter feed budget above was justified as "4% of the unfiltered rule's ~$39k
per quarter at cap=500". The pilot runs cap 50. Same error class as A9 and A10 -- a number
calibrated against a configuration no longer in force -- and it sits under the largest
decision in this file.

Regenerated quarterly economics (`tools/economics.py`, 58-day sample scaled x1.57):

| configuration | net / quarter | peak capital | $1,500/quarter is |
|---|---|---|---|
| gap-filtered, cap 500 (the old starting config) | $3,585 | $450 | **41.8%** |
| unfiltered, cap 25 | $4,373 | $191 | 34.3% |
| **unfiltered, cap 50 (the pilot)** | **$7,990** | **$369** | **18.8%** |
| unfiltered, cap 100 | $13,893 | $724 | 10.8% |
| unfiltered, cap 500 (the scale target) | $38,509 | $2,299 | 3.9% |

The original 4% figure was right about cap 500 and it is the only row where it is right.
At the pilot's own cap the feed is **19% of gross P&L before the VPS and before any of the
operator's time** -- and every net figure in the table still rests on the consumed-liquidity
proxy (A6, A10), which booklog is about to replace.

**The decision rule, written now so it is not made under deadline pressure:**

> Buy the feed if its cost is **at or under 10% of the honest quarterly net at the largest
> cap the depth data supports**. Otherwise do not buy it at the asking price: negotiate,
> pursue the free paths (NOAAPort/Unidata IDD via a relay, or asking IEM how they ingest
> theirs), or accept that this is a sub-$10k/quarter business and write it up.

Applied to the table: cap 500 (3.9%) and cap 100 (10.8%, borderline) clear it; cap 50
(18.8%) and below do not. So **the depth answer decides the money**, which is the right
dependency and the right order -- booklog lands around 2026-09-08, the deadline is
2026-09-25, and `tools/depth_at_cap.py` reports which cap the book actually supports.

Nothing here changes the deadline. If no source is confirmed under budget by 2026-09-25,
the original commitment stands: this becomes a research artifact, not a bot.

## A12. A tripwire for the failure the pilot exists to find  (2026-08-27)

There was no tripwire on error rate. The loss breaker is daily and the sleeping-mode switch
watches competition; neither notices a model that is simply wrong more often than the
backtest was. At cap 50 the worst observed day is -$41 against a $200 breaker, so a live
error rate of 25% against an assumed 9.8% would bleed for months and trip nothing.

Pre-committed now, before there is money on it. Thresholds are exact one-sided binomial
bounds against the assumed rate (`tools/error_tripwire.py`, enforced in the order layer):

| settled fires | expected errors | halve at | stop at | stop rate |
|---|---|---|---|---|
| 50 | 4.9 | 8 | 10 | 20.0% |
| **100** (first verdict) | **9.8** | **13** | **16** | **16.0%** |
| 200 | 19.6 | 24 | 28 | 14.0% |
| 400 | 39.2 | 45 | 50 | 12.5% |

P(false stop at n=100 | the assumed rate is true) = 3.4%. No verdict before 100 settled
fires; one market is one fire however many orders filled in it. Settled outcomes come from
the exchange's own realised P&L, synced every sweep, so the tripwire counts something
durable rather than something inferred.

This is the instrument that makes the A8 supersession worth anything: a config with 43
observable errors is only better than one with 0 if something is actually watching them.

## A13. Operational hardening: demo mode, the live gate, and a config hash that moved  (2026-08-27)

**No number in this document changed.** This addendum exists because `config.yaml`'s
sha256 changed and that hash is stamped on every signal and order, so a reader comparing
an old log line to a new one has to be able to tell which kind of change it was.

What moved in `config.yaml`: `mode:` from `paper` to `demo`, and five new sections
(`demo`, `health`, `booklog`, `dashboard`, `live`) plus `storage.sim_db_path` and
`storage.status_path`. Every one is operational. None of them can reach `evaluate()`, none
is read by the risk layer's thresholds, and the frozen block is bit-identical:

```
3-of-10 despike, haircut 0, entry cost < 85c, gap filter off, cap 50,
city-day 500, notional $1,500, loss breaker $200 / degraded $600, stale 120s,
kill switch halve 0.24 stop 0.20 over 2 anchored weeks, tripwire 9.8% / 100 / 13 / 16
```

`tests/test_config.py::test_frozen_numbers_match_precommit` asserts that list, unchanged.

**Three things worth recording as decisions, not as diffs.**

1. **Environment variables may tighten a frozen limit and may never loosen one.** A
   deployment needs to be able to run smaller than the research configuration -- a first
   live day at 5 contracts rather than 50 -- without editing this document's machine-
   readable copy. It must not be able to run *larger* that way, because a machine-local
   loosening would be invisible in the order log, which records the file hash and not the
   environment. `MAX_CONTRACTS_PER_SIGNAL=500` is refused at start-up with the frozen
   number named in the error.

2. **The degraded-breaker classification was wrong for a simulated mode, and is fixed.**
   `RiskLayer.realised_day_loss` classified any source that was not the exchange as
   degraded. A simulated mode reading its own settled journal is reading realised P&L --
   the right statistic from the only book of record it has -- so it was being thresholded
   at the $600 committed-capital figure and emitting a false "breaker degraded" alert on
   every decision. Degraded now means specifically "fell back to committed capital". A10's
   reasoning is unchanged; only the predicate that selects it is.

3. **Demo P&L is not evidence and is labelled as such wherever it appears.** Simulated
   fills walk the real resting book where one exists, which is honest but optimistic --
   it assumes the whole displayed size is ours and that we were first in the queue. The
   backtest-driven demo (`run.py demo-replay`) has no book at all, because Kalshi
   publishes no historical order book, and fills at the limit with `depth_assumed: true`
   on the order and **DEPTH ASSUMED, NOT OBSERVED** on the dashboard. That is the same
   assumption §A8's economics already rest on, and it is what booklog exists to retire.
   Nothing about demo mode moves the depth question one inch.

**Live trading is off by default and cannot be turned on by one variable.** `LIVE=true`
opens one of five locks. The others are `mode: live`, an arming token that is bound to
this configuration's sha256 and expires on a clock, the absence of a halt file, and
resolvable production credentials. Arming runs a preflight first and embeds its report in
the token, so the record of why live was armed sits next to the arming. Editing
`config.yaml` -- including by appending to this document's machine-readable copy --
invalidates any outstanding arming, which is the intended behaviour: an arming is a
statement about one frozen configuration.
