# Phase 0 — what was built, what was decided, what needs your answer

Built against `~/all_repos/weathertest` (read-only; nothing there was modified).

## Deliverables

1. **Feed abstraction** — `wxbot/feeds/`. One interface, `get_obs(station, since) -> list[Obs]`,
   three implementations selected by `feeds.obs` in config: `IEMArchiveFeed` (1-minute
   replay), `IEMCurrentsFeed` (live METAR), `SynopticFeed` (stub, raises
   `NotImplementedError` naming the unresolved token and the 2026-09-25 deadline).
   Nothing above the interface names an implementation.
2. **Config as code** — `config.yaml`, every number tagged either PRECOMMIT or
   NOT-IN-PRECOMMIT with the research script it came from. `Config.sha256` is the file
   hash and is written into every signal row, order row and log line.
3. **Paper harness** — `python3 run.py paper`. Runs the full loop against the live METAR
   feed: poll, evaluate, size through the risk layer, construct the would-be order, log
   the intent with all timestamps and the order-book snapshot. Sends nothing.
4. **Micro-pilot** — `python3 run.py micro-pilot`. Identical path, real orders, capped at
   5 contracts/fire and $250 total notional, enforced in the risk layer against SQLite
   (so the cap survives a restart) and idempotent on
   `(station, market_ticker, signal_minute)`.

One implementation of the rule: `wxbot/signal.py:evaluate`. Pure — no clock, no network,
no globals. `wxbot/replay.py` and `wxbot/harness.py` both call it; neither reimplements
any part of it. Replay is selected by config, not by a branch inside the strategy.

Ported early from Phase 1 because the micro-pilot sends real money: deterministic client
order IDs, the SQLite journal, and the risk layer itself. Left for Phase 1: boot-time
reconciliation against Kalshi's positions endpoint, and settlement ingestion (which the
loss breaker needs, see below).

## Verified against the research record

`WX_FULL_REPLAY=1 python3 -m pytest -q` → 84 passed.

- `confirmed_run`, `dead_by`, `parse_strike` compared directly against `despike.py` /
  `probe.py` on randomised inputs.
- **Sensor spikes.** The raw running-max rule at haircut 1 reproduces both errors exactly
  — `KXHIGHMIA-26JUL18-B90.5` at 07:34Z and `KXHIGHNY-26JUL31-B84.5` at 18:15Z, both
  wrong-sided (`earlylock_h1.json`). The frozen 3-of-10/haircut-0 rule fires neither, and
  every fire it does make on those two days is correct.
- **Frozen fires.** Every gap-filtered fire reproduces the research record exactly: fire
  minute (to the second), entry cost (to a cent), and metar_gap.
- **Hand-reconciled trades.** `KXHIGHNY-26AUG14-T85` — fires 1786729920, 65c, gap −3,
  lost, 500 contracts, **−$332.97**; and the 2c winner `KXHIGHPHIL-26AUG17-B87.5` —
  fires 1787001600, 2c, gap −2, won, 51.8 contracts, **+$50.68**. Both reproduce. Note
  they are trades of the **unfiltered** haircut-0 config, not the starting config: the
  gap filter blocks both (gap −3 and −2 against a −4 ceiling), and the starting config has
  no losers at all. Tests assert both the reproduction and the block.
- Invariants asserted in code, not conventions: naive datetimes rejected at every
  boundary; an `ObsWindow` refuses an observation whose `fetch_time` is after `as_of`
  (the lookahead check); signal timestamps ordered valid ≤ fetch ≤ signal; tradeable
  entry costs inside (0, 85); per-trade P&L sums to the total.

## Open questions — I need answers before Phase 1

1. **The $8.50 median does not exist in the research record.** The other two
   hand-reconciled trades were found and pinned. No sizing, cap, or exit model reproduces
   an $8.50 median trade: the unfiltered 424-fire set medians $38.94 at cap 500 (and
   $6.64 at cap 25, $12.02 at cap 50); the starting config medians $43.73 (38 rows) or
   $46.64 (35 rows). Where does $8.50 come from? Until you say, that assertion is absent
   from the tests rather than guessed at.

2. **38 trades or 35?** PRECOMMIT says the starting config is "38 trades / 60 days".
   `sep.py` writes `metar_gap = -999 - threshold` when no METAR has published before the
   fire, so three MSP fires (`KXHIGHTMIN-26JUL08-T78`, `-26JUL31-T75`, `-26AUG04-T76`)
   carry a gap of about −1075 and pass a plain `gap <= -4`. `hcdecide.py` — whose table
   PRECOMMIT quotes — skips them (`if not pub or ...: continue`). 38 includes them, 35
   does not. All three won, so the "0 observed errors" claim holds either way; the P&L is
   $2,716.30 vs $2,659.17. **Shipped default: skip them** (`gap_filter_requires_metar:
   true`), which is `hcdecide.py`'s behaviour and the conservative reading. One config
   line flips it.

3. **Daily loss circuit breaker — default $250, needs your number.** Missing from
   PRECOMMIT, as you noted. $250 is deliberately conservative: one worst-day loss in the
   backtest was −$410 at cap 500 (−$542 before the per-city-day cap). At $250 the breaker
   would have fired on the backtest's worst days, which is the point in a pilot and
   probably wrong once the pilot ends. Also: in Phase 0 it can only see **capital
   committed today**, not realised P&L, because nothing ingests settlements yet — so it
   currently trips on exposure, not on loss. Phase 2 replaces the input; the threshold is
   your call.

4. **Per-day total notional is unset** (`per_day_notional_usd: null`) and the risk layer
   refuses to trade in full-live mode until it has a number. Micro-pilot is unaffected —
   its $250 total cap binds instead.

5. **Live sizing rule is not in PRECOMMIT.** The backtest sized at `min(consumed
   liquidity, 500)`, which is not observable live. The bot sends the per-fire cap as an
   immediate-or-cancel limit at the touch and keeps whatever fills. That is the only
   reading consistent with "no order-chasing", but it is an assumption, not a frozen
   number.

6. **`volume > 2000` is load-bearing and is lookahead in the backtest.** Every research
   fire path skips markets with `volume_fp <= 2000`, but that is *final settled* volume;
   live, the bot can only see volume so far. It is in config as `min_market_volume: 2000`
   and applied to fire-time volume live. This will produce reconciliation divergences
   (Phase 2) that are not bugs — expect them, and consider whether the filter should exist
   at all. It is absent from PRECOMMIT.

## Decisions I made where both spec and PRECOMMIT were silent

- **METAR visibility for the gap filter** uses `valid_time + 300s <= fire valid_time`,
  ported from `hcdecide.py`/`sep.py`'s `DISS = 300`, in **both** replay and live. Using the
  live feed's real `fetch_time` instead would make live and replay structurally different
  and guarantee reconciliation noise. Real `fetch_time` is still carried on every `Obs` and
  logged — it is the latency dataset — it just does not drive the frozen rule.
- **`Obs.modelled_fetch_time`.** Archive rows and start-up backfill have no real
  publication time, so their `fetch_time` is a model. The flag rides through to the order
  log (`latency_measured`) so modelled rows cannot contaminate the latency histogram that
  decides whether to buy a feed.
- **Start-up backfill.** The despike window is ten *samples*, not ten minutes. On the
  METAR-only live feed that is ~10 hours of history, so a cold start would be blind for
  most of a day. The harness backfills today's already-published METARs from the IEM
  archive at boot. This does not touch the rule; it fills the window the rule reads.
- **Paper mode drives the despike from METAR** (`feeds.high_rate_source: iem_metar`),
  because that is the only live feed that exists. Consequence: in paper mode "3-of-10min"
  is really "3 of the last 10 hourly observations". It will rarely fire, as expected —
  but for this reason too, not only because Kalshi already prices METAR.
- **Books are fetched only for markets the rule has already fired on**
  (`feeds.book_sweep: fires_only`). 240 open markets × every 30s is rate-limited into
  429s. The candidate pass calls the same `evaluate()` with an unpriced market, so the
  rule is not duplicated. `book_sweep: all` restores the full sweep; continuous depth
  logging for the Phase 3 gate stays with the research repo's `booklog.py`.
- **Client-side rate limiting** at 8 req/s with 429 backoff on GETs only. An order POST is
  never retried: a 429 on a send may still have landed, and a duplicate order is worse
  than a missed fill.
- **The kill switch's denominator is fires blocked by nothing but the cost ceiling.**
  PRECOMMIT defines the sleeping fraction over "rule fires"; in paper mode the rule runs on
  hourly METARs across every listed market, so counting *every* fire (illiquid markets,
  gap-filtered fires, markets already at 0/1) drives the fraction to nearly zero and would
  trip the switch on noise rather than on competition. Journalled as `signals.cost_eligible`;
  the numerator is unchanged (entry cost < 85c at fire time). Flag if you read PRECOMMIT
  differently — it is one SQL predicate.
- **A YAML subset parser** (`wxbot/config.py`) instead of PyYAML: PyYAML is not installed
  and the machine's disk is at 100% capacity. It raises on any construct it does not
  recognise, and a test cross-checks it against PyYAML when PyYAML is available.

## Things you should know about the environment

- **The 1-minute archive cache was gone.** `weathertest/data/onemin/` did not exist —
  `booklog.py` stopped itself on 2026-08-27 at 00:09Z with "disk below 0.5GB free", and
  the machine still reports ~1GB free on a 228GB volume. The frozen backtest was therefore
  not reproducible offline; replay re-fetches and re-caches what it needs (about 20MB for
  the 35-fire regression, now cached). A full 20-city 60-day replay will pull roughly
  200MB. Free disk before running one.
- **There is no RSA-PSS Kalshi auth in the arb bot to reuse.** `arb-bot-dz` has empty
  `api_key`/`api_secret` strings pointed at the retired `trading-api.kalshi.com`, and its
  only request signing is Polymarket EIP-712. `wxbot/kalshi.py` implements the signer from
  scratch against Kalshi's documented scheme. It is unexercised against a real key —
  nothing has authenticated yet.

## Not built, deliberately

No dashboard, no multi-strategy framework, no ML, no parameter search, no order chasing,
no cloud infra, no scaling logic. Phase 2's nightly reconciler and Phase 1's boot-time
position reconciliation are not started, per "let me review Phase 0 first".
