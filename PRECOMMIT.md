# Pre-commitments — set 2026-08-26, before any capital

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
