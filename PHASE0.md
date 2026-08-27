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

## Answers taken (2026-08-27)

- **$8.50 median** — dropped permanently, not hunted. It exists in session prose, not in a
  script. Same test applied to the rest of PRECOMMIT: see `AUDIT-lookahead.md` section C,
  which found a second prose-only number — the kill-switch baseline series itself.
- **38 vs 35** — 35, as shipped (`gap_filter_requires_metar: true`). The sentinel sweep it
  prompted is in `AUDIT-lookahead.md` section B: `-999` passing `<= -4` (this bug), `999`
  falling out of every bin in `sep.py`, and NaN losing *both* sides of the city split in
  `oos.py:102-103` so a city vanishes from both groups.
- **Loss breaker $700** (two full losses at a 65c entry, cap 500) and **per-day notional
  $1,500** (~3x the starting config's peak capital). Both in config, both tested.
  Note the interaction: while the breaker is fed *capital committed today* (Phase 0 has no
  settlement ingestion), $700 always trips before the $1,500 notional cap. They become
  independent limits only when Phase 2 feeds the breaker realised P&L.
- **Integer sizing** — `pnl.Trade` floors to whole contracts and keeps the fractional
  request for the record. The pinned regression values moved with it: the 2c winner is
  +$49.91, not +$50.68 (51.8 contracts -> 51); the starting config nets $2,654.28 across
  35 trades, not $2,659.17.
- **Paper fires are excluded from the kill-switch metric** (`risk.TRADING_MODES`), and the
  paper harness says so in its own start-up log. Hourly METARs through a ten-*sample*
  despike is a different rule on a feed Kalshi already prices; its fire log tests the code
  path and carries no information about edge.

## Still open


1. **`volume > 2000` is bug #7 and it is in the frozen numbers.** Reconstruction is
   running: `tools/volume_lookahead.py` rebuilds cumulative volume at each fire minute from
   the 1-minute candles and diffs the fire sets against the final-volume filter. Until it
   lands, PRECOMMIT's headline numbers are provisional and Phase 1 is not started. The
   filter should end up as a fire-time liquidity proxy from the book, not a volume number.

2. **The kill-switch baseline cannot be regenerated.** `26,32,31,29,27,27,32,30,29` appears
   only in PRECOMMIT.md; no research script computes a weekly sleeping-mode fraction.
   `tools/sleeping_baseline.py` recomputes the series under each candidate definition
   (volume floor on/off, gap filter on/off, three week anchorings) and reports whether any
   reproduces it. If none does, the baseline gets reissued from a script or the tripwire
   gets recalibrated — a tripwire pointed at prose does not trip. Runs once the 1-minute
   archive cache is warm.

3. **The signer has still never authenticated.** `tools/signer_walkthrough.py` is written
   and waits on credentials: signed read, one resting contract far from the touch, read
   back, cancel, confirm cancel, then a same-client_order_id re-send to prove idempotency
   binds — each step pausing for you. Step 6 (kill -9 mid-send, restart, confirm no second
   order) is by hand; the script prints the procedure. Micro-pilot stays off until this
   passes.

4. **Live sizing rule is not in PRECOMMIT.** The backtest sized at `min(consumed
   liquidity, 500)`, which is not observable live. The bot sends the per-fire cap as an
   immediate-or-cancel limit at the touch and keeps whatever fills. That is the only
   reading consistent with "no order-chasing", but it is an assumption, not a frozen
   number.

5. **Booklog is running on this laptop, not the VPS.** It is alive again under a
   supervisor (`tools/booklog_supervisor.py`) that alerts on death, stall, and disk
   pressure, and under `caffeinate` because this machine's sleep timer is 1 minute — an
   idle laptop would have gapped the log every night. The Phase 3 depth gate is two weeks
   of wall-clock data behind a 2026-09-25 deadline, so it belongs on the VPS with a
   launchd/systemd unit rather than on a machine that travels.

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
