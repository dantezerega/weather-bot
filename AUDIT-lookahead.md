# Audit: information from after the decision point, and sentinels that pass comparisons

Ordered by what it costs if it is wrong. Line numbers are `~/all_repos/weathertest`.

## A. Settled-outcome fields inside fire-time predicates

**A1 — `volume_fp > 2000` (bug #7). Every fire path.**
`depth.py:42`, `exposure.py:29`, `oos.py:45`, `latency.py:31`, `hcdecide.py:29`.
`volume_fp` on a settled market is its *final* volume — the whole day's trading, most of
it after the fire, much of it caused by the same repricing the strategy trades against.
Markets that end up heavily traded are disproportionately ones that stayed contested.
Every number in PRECOMMIT that came through these scripts (424 fires, 44.2% ROI, the
0/35 error record, the depth percentiles, the latency curve) was computed on a sample
selected partly on how the day turned out.
*Status: measured 2026-08-27.* `tools/volume_lookahead.py` re-derives cumulative volume at
each fire minute by summing 1-minute candles, re-runs the frozen rule, and diffs the fire
sets. Over 2026-06-27 .. 2026-08-24, 1,865 rule fires with no volume floor:

| | starting config (gap ≤ −4) | unfiltered rule |
|---|---|---|
| priced tradeable fires | 36 | 454 |
| pass both volume definitions | 36 | 440 |
| **admitted only by FINAL volume (the lookahead)** | **0** | **13** |
| admitted only by fire-time volume | 0 | 0 |
| error rate, final-volume filter | 0.0% (0/36) | 9.5% (43/453) |
| error rate, fire-time filter | 0.0% (0/36) | 9.8% (43/440) |
| net at a flat 500 contracts | $7,884 → $7,884 | $73,050 → $71,240 |

**The starting config is untouched: every one of its fires had already cleared 2,000
contracts at the fire minute.** "0 observed errors" does not rest on a filtered sample.

The unfiltered rule loses 13 of 453 trades (2.9%), all of them winners, none added. So the
lookahead was not inflating the edge — the 13 it admitted returned +39.3% against the
set's +57%, i.e. it was mildly *diluting* it. ROI rises to +57.4% once they are removed.
The feared mechanism (selecting markets that stayed contested) does not bite at a
threshold as low as 2,000.

Caveats kept honest: this measures set membership only, at a flat 500 contracts — the fill
model (A3) is still post-decision, so the dollar figures are not re-derived. And an hourly
candle reconstruction is not good enough: Kalshi truncates the hourly window, and it
understated fire-time volume on 12 of 25 boundary markets, which is why both the tool and
replay now sum 1-minute candles.

*Fixed:* `feeds.replay.volume_at_fire: true` — replay resolves `min_market_volume` against
volume traded by the fire minute, so the regression path no longer carries the bug it is
supposed to catch. The full suite (90 tests) passes unchanged under it. The filter is still
a volume number rather than a book-derived liquidity proxy; that swap belongs with the
Phase 3 depth work, when booklog has resting-depth data to build the proxy from.

**A2 — `result in ("yes","no")` as a set-membership filter.**
`despike.py:62`, `earlylock.py:59`, `hcdecide.py:29`.
Markets are admitted to the fire set only if they eventually settled cleanly. Voided,
cancelled, or still-open markets are dropped — a fact unavailable at fire time. Smaller
than A1 (few markets void), but it is the same shape, and it means "fires per day" is a
count over a set defined after the fact.
*Live equivalent:* the bot cannot filter on this at all. Reconciliation will show the
extra fires; they are not divergence bugs.

**A3 — the fill model is measured over a post-decision window.**
`depth.py:56-63`, `exposure.py:41-46`, `oos.py:60-66`, `hcdecide.py:52-57`.
Fillable size counts prints between the fire and `rep` — the moment the market repriced
to within 10c of truth. The window's *length* is therefore a function of how fast the
market figured it out, which correlates with the outcome. PRECOMMIT already marks the
cap as PROVISIONAL for a different reason (consumed liquidity is not resting depth); this
is a second, independent reason the size numbers are not a live sizing rule.
*Live equivalent:* none. The bot sends a cap-sized IOC and keeps what fills. The
order-book log (booklog) is what replaces this — that is the Phase 3 gate.

**A4 — the "a-priori tradeable" city split is fitted on the same sample.**
`oos.py:34, 102-103`. `diag%` is computed from the settled winner of each city-day, then
cities are split at `diag >= 65` and the two groups' ROIs compared. The split is chosen
on the data it then evaluates. PRECOMMIT already says the city-split OOS "was the same 60
days"; worth noting that the *grouping variable* is also outcome-derived.

**A5 — `t_close`, `exit_c`, `t_rep` in the capital curve.** `exposure.py:47-55`.
Post-decision by construction, and correctly so (they model the exit), but they feed peak
concurrent capital, which feeds ROC, which is how haircut 0 was chosen over haircut 1 in
`hcdecide.py`. Not a bug; a dependency worth naming, because it means the config choice
rests on the FLIP/HOLD exit modelling that PRECOMMIT lists as not-yet-earned.

## B. Sentinels and NaNs that satisfy comparisons silently

**B1 — `-999` passes `metar_gap <= -4` (found; shipped default excludes it).**
`sep.py:45`. `metar_max = max(pub) if pub else -999` → `metar_gap = -999 - threshold`
≈ −1075 for a fire with no METAR published yet. Three MSP fires ride into the
gap-filtered set this way: 38 trades vs 35. `hcdecide.py:34` skips them properly.

**B2 — `999` silently drops rows from a diagnostic.** `sep.py:47`.
`last_metar_min = 999` when no METAR is readable; the bins in `sep.py` end at `(45, 999)`,
which is half-open, so exactly those rows fall through every bin and vanish from the
table without appearing in any row count.

**B3 — NaN loses both comparisons.** `oos.py:86, 102-103`.
A city with no usable diagnostic day gets `acc = float("nan")`. `nan >= 65` is False and
`nan < 65` is also False, so the city is dropped from *both* the "a-priori tradeable" and
"a-priori skip" groups. The two group totals therefore need not sum to the whole, and
nothing in the output says a city went missing.

**B4 — `-999` initialisers that are safe, checked.** `despike.py:17,75`,
`earlylock.py:63,69`, `analyze.py:76`, `sep.py:49,53`. Each is a running max seeded below
any real temperature; `dead_by` is False for all three strike kinds at −999, so no
market can be declared dead before data arrives. Verified, not assumed.

## C. Numbers that exist only in prose

Per your rule — a number no script can regenerate is not a result.

- **The $8.50 median.** Not in any script or output. Dropped permanently.
- **The kill-switch baseline `26,32,31,29,27,27,32,30,29`.** Appears only in
  `PRECOMMIT.md`. No script computes a weekly sleeping-mode fraction; `grep -i "sleep|week"`
  over the research repo returns only `time.sleep` and settle.py's chunking comment.

  **Recovered 2026-08-27** by `tools/sleeping_baseline.py`, which recomputes the series
  under twelve candidate definitions. One reproduces it:

  | definition | series |
  |---|---|
  | published (PRECOMMIT) | 26, 32, **31**, 29, 27, 27, 32, 30, **29** |
  | volume > 2000, **no gap filter**, 7-day blocks from 2026-06-27 | 26, 32, **32**, 29, 27, 27, 32, 30, **27** |
  | gap ≤ −4 + volume, same anchoring | 22, 33, 21, 18, 25, 24, 28, 11, 22 |
  | all fires, no filters | 23, 28, 29, 23, 23, 21, 24, 25, 23 |

  Seven of nine weeks match exactly; total error 3 points. Week 9 is a 3-day stub
  (Aug 22–24), and the fire sets differ slightly from the research run (IEM revisions,
  coverage). Nothing else comes close. The definition is: **share of fires on
  volume-qualifying markets, gap filter ignored, that were still under 85c.**

  **This was about to break the tripwire.** The bot was computing the fraction over the
  fires its own config would trade — the gap-filtered population, which reads **22%** on
  the very sample the baseline came from. Below the 24% halve threshold, and below 20% in
  four of nine weeks. A live bot on the starting config would have halved its size and then
  refused to trade within weeks of launch, on the definitional mismatch alone, with the
  edge entirely intact — and the halving would have looked exactly like the competition
  decay the tripwire exists to catch.
  *Fixed:* the denominator is now every fire that cleared the volume floor, whatever else
  blocked it (`signals.volume_ok`). Regenerated series committed at
  `tools/sleeping_baseline.json`.
