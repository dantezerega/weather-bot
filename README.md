# Kalshi daily-high-temp nowcasting bot

Trading plumbing for the frozen research result in `~/all_repos/weathertest`.
`PRECOMMIT.md` there is the source of truth for every strategy parameter; `config.yaml`
here is its machine-readable copy, and its sha256 is logged with every signal and order.

**Current mode: `DEMO`.** A fresh checkout cannot place a real order — not because a flag
is off, but because the object that would place one is never constructed. See
[Demo and live](#demo-and-live).

Read `HANDOFF.md` for the state of the research, `PRECOMMIT.md` for the frozen numbers,
`BUGS.md` for the bug taxonomy, and `DEPLOY.md` for the VPS.

---

## Run the demo

Python **3.11+** and `cryptography`. `discord.py` is needed only by the Discord control
bot, which is a separate process. Everything else is the standard library.

```bash
git clone <this repo> weather-bot
cd weather-bot

cp .env.example .env          # the defaults are already the safe ones; edit nothing
python3 -m pip install cryptography     # only needed for live/drill; demo runs without it

python3 run.py demo
```

Then open **<http://127.0.0.1:8787/>**.

Demo mode needs **no credentials at all**: market data and settlement come from Kalshi's
public endpoints, and execution is simulated against the real resting order book.

The rule fires a few times a day, so a freshly started demo has nothing to show yet. To
see the whole pipeline immediately, replay a real day through it:

```bash
python3 run.py demo-replay --start 2026-08-19 --end 2026-08-20
python3 run.py dashboard          # then open http://127.0.0.1:8787/
```

That is the *same* `evaluate()`, the *same* `RiskLayer` and the *same* executor, driven by
the archived 1-minute ASOS and archived Kalshi quotes the backtest uses. Its fills assume
the backtest's depth, because Kalshi publishes no historical order book — which is exactly
what `run.py booklog` is collecting and why the number is labelled
**DEPTH ASSUMED, NOT OBSERVED** everywhere it appears.

### What the dashboard shows

```
WEATHERTRADER        ● DEMO      HEALTHY

  SIMULATED — executor `demo` has no code path to Kalshi's order endpoint.

SYSTEM                          BOOKLOG (depth gate)
  Weather Feed    HEALTHY         days collected   2 / 14
  Kalshi API      HEALTHY         today            1.6 MB
  Booklogger      HEALTHY         last write       21s ago
  Signal Engine   HEALTHY         free disk        13.3 GB
  Trading loop    HEALTHY

LATEST SIGNAL                   LATEST EXECUTION
  KXHIGHTSFO-26AUG20-B67.5        action     SIMULATED BUY NO
  bucket locks at   68°F          price      22c ($0.22)
  confirmed floor   71°F          quantity   50
  verdict           NO            status     FILLED
  why  confirmed daily max        filled     50 @ 22.0c
       floor 71F is past the      executor   demo
       68F lock, so it settles NO
  entry cost        22c         RISK LIMITS
  tradeable         YES           max per signal        50 contracts
                                  max per city-day      500 contracts
RISK DECISION                     daily notional cap    $1500
  verdict     APPROVED            remaining capacity    $1472
  quantity    50                  daily loss breaker    $200
  limit       22c                 stale signal timeout  120s
  · per_fire_cap=50               kill switch           FULL
  · day_loss=$0.00 …              error tripwire        0 / 7 settled
  · city_day=2026-08-20 …         EMERGENCY STOP        clear

P&L (2026-08-20)                COUNTERS
  +$162.51                        signals / tradeable   29 / 7
  realised today   +$162.51       orders / rejected     7 / 0
  unrealised       —              risk refusals         0
  open positions   0              errors                0
  wins / losses    7 / 0
```

---

## Every command

```bash
python3 run.py demo                        # simulated execution + dashboard. The default.
python3 run.py demo-replay --start D --end D   # the same pipeline, driven by the backtest
python3 run.py status                      # health, limits, P&L, one screen
python3 run.py status --json               # the same, for a monitor
python3 run.py dashboard                   # serve the operator view alone
python3 run.py positions                   # open positions and P&L as JSON
python3 run.py booklog                     # the order-book collector

python3 run.py start [--mode demo]         # start the trader (simulated modes only)
python3 run.py stop                        # halt file, then stop the trader
python3 run.py discord-bot                 # the Discord control surface (its own process)
python3 run.py notify-test                 # prove the webhook is wired
python3 run.py halt                        # EMERGENCY STOP. Refuses orders in every mode.
python3 run.py resume                      # clear it (does not re-arm live)
python3 run.py preflight                   # the evidence live trading requires
python3 run.py arm-live --hours 6          # arm live: expiring, config-bound, audited
python3 run.py disarm-live

python3 run.py paper                       # Phase 0 paper mode: journal intents, no fills
python3 run.py micro-pilot --dry-run       # real order path, constructed and signed, not sent
python3 run.py micro-pilot                 # real orders, capped at 5 contracts / $250 total
python3 run.py trade                       # whatever TRADING_MODE says (what systemd runs)
python3 run.py live                        # the pilot. Refuses unless armed.

python3 run.py replay --start 2026-06-27 --end 2026-08-24
python3 run.py show-config                 # resolved config + hash + any env overrides
python3 run.py export-orders > orders.json # compliance-shaped order log
python3 run.py drill --dry-run             # order path, constructed and signed, not sent
python3 run.py drill-stats                 # ack/cancel latency, reject codes, fills
```

`--demo` (the flag) is a different thing from `demo` (the mode): the flag runs against
Kalshi's **demo exchange** with separate credentials (`KALSHI_DEMO_*`) and a separate
journal. Demo *mode* simulates execution against production market data. All three
journals are separate files.

---

## Demo and live

```
                    feed → evaluate() → RiskLayer → Executor
                                                      ├── DemoExecutor    (no client)
                                                      ├── PaperExecutor   (no client)
                                                      └── LiveExecutor    (gated)
```

`DemoExecutor` is constructed with a configuration and nothing else. It has no client
attribute, so there is no object on it through which a request could be made — this is
asserted by a test, along with a test that demo execution opens no socket at all and a
test that `create_order` is called from exactly three modules.

Three further layers stand behind that:

| layer | what it is |
|---|---|
| mode | `demo`/`paper` construct a client with `trading=False`, which loads no private key |
| client | `KalshiClient.create_order` raises unless `allow_orders`, set only by `from_config(trading=True)` |
| gate | `mode=live` also needs all five locks in `wxbot/arming.py` |

**The five locks.** All of them, or `LiveExecutor` refuses to construct and the process
exits 4:

1. `mode: live` in the resolved config (or `TRADING_MODE=live`)
2. `LIVE_TRADING_ENABLED=true` — the exact string; `1`, `TRUE` and `yes` are all false
3. a valid arming token from `run.py arm-live`, **bound to `config.yaml`'s sha256** and
   **expiring on a clock** (default 12h, max 72h)
4. no halt file
5. production credentials resolvable

Editing `config.yaml` disarms live trading. So does `run.py halt`. So does time passing.

`run.py arm-live` runs `preflight` first and refuses to write a token if any required
check fails, then embeds the whole report in the token — the record of *why* live was
armed lives next to the arming.

---

## Discord

A control surface, not a trading path.

```bash
cp .env.example .env        # fill in DISCORD_BOT_TOKEN / OWNER_ID / GUILD_ID
chmod 600 .env
python3 -m pip install "discord.py>=2.3"
python3 run.py discord-bot
```

Commands register **guild-scoped**, so they appear immediately rather than waiting out
global propagation. Every one is gated on `DISCORD_OWNER_ID`.

| command | does |
|---|---|
| `/start [demo\|paper]` | start the trader — **simulated modes only** |
| `/stop` | halt file, then stop the process |
| `/halt` | halt file only: refuse orders, leave the process up |
| `/resume` | clear the halt file (does **not** arm live, does not start anything) |
| `/status` | health, limits, counters, P&L, mode |
| `/health` | per-component detail |
| `/booklog` | days collected against the 14-day depth gate |
| `/logs [n]` | recent trader log lines |
| `/signals [n]` | recent fires and why each was blocked |
| `/positions` | open positions, marked at the bid on our own side |
| `/pnl` | realised and unrealised |
| `/mode [demo\|paper]` | show mode + arming state, or switch to a simulated mode |
| `/ping` | is the control bot alive |

**What Discord cannot do.** There is no `/arm-live`. `/start` and `/mode` refuse any mode
outside `SIMULATED_MODES`, so `live` and `micro_pilot` are unreachable from chat. Arming
live needs an SSH session, `LIVE_TRADING_ENABLED=true` in the host's environment file, and
`run.py arm-live` — a token bound to `config.yaml`'s sha256 that expires on a clock.

That asymmetry is the point. A Discord bot token is a bearer credential sitting in a chat
service. If it leaks, the worst case should be someone starting a paper trader or halting a
real one — both recoverable, both loud. It should never be "someone started live trading".
`tests/test_discord.py` asserts this against the bot's AST, so a future `/arm-live` fails
the suite rather than slipping through in a diff. On the VPS the same boundary is enforced
again in the host's authorisation layer: `deploy/50-weathertest-trader.rules` grants the
service account start/stop on the **trader unit only** — not booklog, not the env file.

**Invite URL** (scopes `bot` + `applications.commands`; Send Messages, Embed Links, Attach
Files):

```
https://discord.com/api/oauth2/authorize?client_id=<APP_ID>&scope=bot%20applications.commands&permissions=274877990912
```

No privileged intents — nothing to toggle in the Developer Portal.

### Notifications

The **trading process** posts to `DISCORD_WEBHOOK_URL` if one is set; unset is a silent
no-op. Stdlib `urllib` on a daemon thread, not `httpx`: the process that places orders does
not gain an HTTP client so it can send chat messages, and a webhook failure is a log line,
never an exception into the sweep.

```bash
python3 run.py notify-test        # proves the webhook is wired
```

What it posts, from `config.yaml: discord.events` — `signal` (a tradeable fire),
`order` (every execution, with `depth ASSUMED` when it is), `risk_trip` (a breaker, a cap
or the halt file — *not* an ordinary duplicate or stale-fire refusal), `health` (component
state **transitions** only, with one reminder per hour while something stays broken), and
`lifecycle` (start-up, stating the mode loudly and in red if it is real). The booklog
collector posts separately when it starts, when it self-stops on disk, and when a sweep
returns no books at all.

Alerting on every sweep would train you to mute the channel, which is worse than not
alerting. The rate limiter holds ≥1s between posts and the queue drops rather than backing
up a trading loop behind a chat server.

---

## The frozen strategy

Unchanged, and asserted by tests:

```
3-of-10 despike, haircut 0, entry cost < 85c, cap 50 contracts per fire
```

`evaluate(obs, market, cfg)` in `wxbot/signal.py` is the only implementation. It is pure —
no clock, no network, no globals. `replay.py`, `harness.py` and `demoreplay.py` all call
that one function. Nothing added for demo mode, the dashboard or the deployment touches
it.

Risk limits are enforced in `wxbot/risk.py`, which strategy code cannot reach past:
50 contracts per fire, 500 per city-day (the city's *local* day), $1,500 notional per
exchange day, a $200 daily loss breaker reading **realised** P&L, a $600 degraded breaker
when the exchange is unreachable, a 120s staleness limit, the sleeping-fraction kill
switch, the binomial error tripwire, and the halt file.

Environment variables may **tighten** any of those and may never loosen one — a looser
value is refused at start-up with the frozen number named in the error, because
`config.yaml`'s hash is what every order is logged against.

---

## Tests

```bash
python3 -m pytest tests/ -q                # 200, ~2s
WX_FULL_REPLAY=1 python3 -m pytest -q      # 229, the real regression
```

| file | what it pins |
|---|---|
| `test_signal_unit.py` | `confirmed_run`, `dead_by`, `parse_strike` against the research modules |
| `test_replay_regression.py` | every frozen fire's minute, entry cost, metar_gap, and the P&L |
| `test_risk_and_state.py` | every limit, both day clocks, kill-switch hysteresis, the tripwire |
| `test_signer.py` | RSA-PSS over the documented string; the v2 bid/ask contract |
| `test_reconcile.py` | boot reconciliation against exchange positions |
| `test_config.py` | the frozen numbers, and the YAML subset parser against PyYAML |
| `test_execution_separation.py` | **demo cannot reach the order endpoint**; the five locks; the fill model |
| `test_failures_and_health.py` | Kalshi down, feed down, malformed payloads, stale data, timeouts, restart recovery, the halt file |
| `test_booklog_health.py` | stall vs. the quiet window; heartbeats; the 14-day gate |
| `test_env_and_arming.py` | tighten-only overrides; live refuses without credentials |
| `test_discord.py` | **Discord cannot start a real-money mode**; no `/arm-live`; every command owner-gated; the webhook token never reaches a log; a slow or dead Discord never blocks or crashes the trading loop |

---

## Shape

```
config.yaml          every frozen number, hashed into every log line
run.py               CLI
DEPLOY.md            the VPS, step by step
deploy/              systemd units + install/deploy/status/logs/stop/arm-live

wxbot/signal.py      evaluate() -- THE rule. Pure. Every path calls this one.
wxbot/types.py       Obs / ObsWindow / MarketState / Signal. tz-aware UTC, asserted.
wxbot/config.py      loading, validation, tighten-only environment overrides
wxbot/env.py         the only place a secret or an override enters
wxbot/strikes.py     market title -> strike
wxbot/feeds/         Feed interface: IEMArchiveFeed | IEMCurrentsFeed | SynopticFeed(stub)
wxbot/kalshi.py      market data, RSA-PSS signing, v2 orders, rate limiting
wxbot/execution.py   the DEMO/LIVE wall: executors, the fill simulator, the factory
wxbot/arming.py      the five locks, the halt file
wxbot/preflight.py   the evidence live trading requires
wxbot/harness.py     the live loop -- every mode, one path, the executor differs
wxbot/replay.py      the same evaluate(), driven by the IEM archive
wxbot/demoreplay.py  the backtest driving the demo pipeline
wxbot/risk.py        every limit; strategy proposes, this disposes
wxbot/store.py       SQLite journal: signals, orders, drill_orders, books, kill switch
wxbot/portfolio.py   positions, simulated settlement, P&L
wxbot/status.py      health, the status snapshot, booklog freshness
wxbot/dashboard.py   the operator view and /health. stdlib http.server.
wxbot/booklog.py     the order-book collector, ported, with a heartbeat
wxbot/notify.py      Discord webhook out of the trading process. stdlib, threaded, silent.
wxbot/control.py     start/stop/logs -- and the refusal that keeps chat away from live
discord_bot.py       the Discord control surface (SEPARATE process; discord.py lives here)
wxbot/oplog.py       structured JSONL: signals-*, orders-*, run-*
wxbot/pnl.py         settled P&L in the research scripts' arithmetic
wxbot/drill.py       execution drill (exercises the order path without the signal)
wxbot/reconcile.py   boot reconciliation against Kalshi positions
```

Credentials come from the environment, never from config and never from the repo:

```bash
source ~/.kalshi/env        # KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH
```

`~/.kalshi/env` is mode 600 in a 700 directory. `KALSHI_PRIVATE_KEY_PATH` is a **path** to
a PEM; a key *value* in the environment is refused at start-up. Nothing in this repository,
its logs, or its order journal contains either — order records carry the config hash.
