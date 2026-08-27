# Deployment

Two things run here. One is a trading bot that is **in demo and cannot place an order**.
The other is a data collector with a deadline. If you only have attention for one of them,
give it to the collector: `weathertest-booklog` gates every open question in
`HANDOFF.md §10`, it needs fourteen days of wall clock that cannot be compressed, and it
has already died silently once.

Infrastructure is **systemd on Ubuntu**, not Docker. The whole application is Python 3.11+
plus `cryptography` — no build step, nothing to compile, one dependency. A container would
add an image to rebuild and a volume to get wrong, in exchange for isolation that
`ProtectSystem=strict` already provides.

---

## 0. What is where

```
/opt/weathertest/            the git checkout. Replaceable. Nothing here is precious.
/etc/polkit-1/rules.d/50-weathertest-trader.rules   lets the bot start/stop ONLY the trader
/etc/weathertest/env         mode 640 root:weathertest. Secrets and paths.
/etc/weathertest/kalshi.pem  mode 640 root:weathertest. Not needed in demo.
/var/lib/weathertest/        PERSISTENT. Never deleted by any script in this repo.
  ├── booklog/               the depth dataset. The irreplaceable one.
  ├── state/                 journals (SQLite), status.json, live-arm.json, HALT
  └── logs/                  signals-*.jsonl, orders-*.jsonl, run-*.jsonl
```

`WX_STATE_DIR`, `WX_LOG_DIR` and `WX_BOOKLOG_DIR` point the application at
`/var/lib/weathertest` **without editing `config.yaml`**, because that file's sha256 is
logged with every order and is what `PRECOMMIT.md`'s addenda are written against. A
deployment must not change it.

---

## 1. Create the VPS

From your laptop. A DigitalOcean **basic droplet, 2 vCPU / 2 GB / 50 GB, Ubuntu 24.04
LTS**, in a region near `api.elections.kalshi.com` (NYC works). The collector writes
~1.5 MB/day gzipped, so disk is not the constraint — but booklog stops itself below 0.5 GB
free, and that is exactly how it died the first time, so do not take the 25 GB tier.

```bash
# SSH keys only. Never a password: this machine will hold trading credentials.
doctl compute droplet create weathertest \
  --region nyc3 --size s-2vcpu-2gb --image ubuntu-24-04-x64 \
  --ssh-keys "$(doctl compute ssh-key list --format ID --no-header | head -1)" \
  --enable-monitoring --wait

doctl compute droplet get weathertest --format PublicIPv4 --no-header
```

Or the control panel: Create → Droplet → Ubuntu 24.04 → Basic → Regular 2 GB → **SSH
key** (not password) → Create.

```bash
ssh root@YOUR_VPS
```

Harden SSH before anything else:

```bash
sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config
systemctl restart ssh
```

---

## 2. Install prerequisites and deploy the repository

```bash
ssh root@YOUR_VPS

git clone https://github.com/YOUR_ORG/weather-bot.git /opt/weathertest
cd /opt/weathertest

sudo bash deploy/install.sh
```

`install.sh` installs `python3`, `python3-cryptography`, `git` and `ufw`; creates the
`weathertest` system user; creates `/var/lib/weathertest/{state,logs,booklog}` with
`mkdir -p` only (**it never deletes**); writes `/etc/weathertest/env` from the example if
one does not already exist; installs and enables the four units; and enables `ufw` with
**only OpenSSH open**.

---

## 3. Configure secrets

```bash
sudoedit /etc/weathertest/env
```

Demo needs no credentials. Leave it exactly as installed:

```
TRADING_MODE=demo
LIVE_TRADING_ENABLED=false
```

For live later, put the key on the box out of band — never through the repo, never in the
environment as a value:

```bash
# from your laptop, with the key file that was downloaded when the API key was created
scp kalshi.pem root@YOUR_VPS:/etc/weathertest/kalshi.pem
ssh root@YOUR_VPS 'chown root:weathertest /etc/weathertest/kalshi.pem && chmod 640 /etc/weathertest/kalshi.pem'
```

then uncomment in `/etc/weathertest/env`:

```
KALSHI_KEY_ID=<the key id>
KALSHI_PRIVATE_KEY_PATH=/etc/weathertest/kalshi.pem
```

> **The current production key must be rotated before it is used here.** `HANDOFF.md §10.6`
> records that it was pasted into a chat transcript on 2026-08-27. Treat it as
> compromised: create a new key in the Kalshi dashboard, put the new PEM on the VPS,
> confirm `run.py preflight` authenticates with it, and only then revoke the old one.
> Rotation steps are in §10 below.

---

## 4. Move the existing booklog data across (do this before starting)

There are already days of collection on the laptop. They are part of the fourteen.

```bash
# from the laptop -- copy, never move, and never with --delete
rsync -av --ignore-existing \
  ~/all_repos/weathertest/booklog/ root@YOUR_VPS:/var/lib/weathertest/booklog/

ssh root@YOUR_VPS 'chown -R weathertest:weathertest /var/lib/weathertest/booklog'
```

`--ignore-existing` and the absence of `--delete` are deliberate: this command must not be
able to overwrite or remove a day, whichever direction it is run in.

---

## 5. Start the services

```bash
cd /opt/weathertest
./deploy/deploy.sh
```

It pulls, runs the test suite (a deploy that has not run the frozen replay regression is a
deploy of an assumption), reinstalls the units, and restarts **booklog first**.

---

## 6. Verify health

```bash
./deploy/status.sh
```

You want, in order: three units `active`; `Booklogger HEALTHY` with `days collected`
increasing day over day; `Weather Feed HEALTHY`; `Kalshi API HEALTHY`; `MODE DEMO`;
`EMERGENCY STOP clear`; and `arming token: absent`.

Machine-readable, for an uptime check:

```bash
curl -fsS http://127.0.0.1:8787/health | python3 -m json.tool
curl -fsS http://127.0.0.1:8787/api/booklog | python3 -m json.tool
```

`/health` returns **503** when anything is stale or down, so `curl -f` is a probe.

The dashboard is bound to loopback and is **not** exposed by the firewall. Reach it from
your laptop through SSH:

```bash
ssh -N -L 8787:127.0.0.1:8787 root@YOUR_VPS
# then open http://127.0.0.1:8787/
```

---

## 7. View logs

```bash
./deploy/logs.sh                # all units, following
./deploy/logs.sh booklog        # just the collector
./deploy/logs.sh trader 500     # last 500 lines, then follow
./deploy/logs.sh signals        # every rule fire, structured JSONL
./deploy/logs.sh orders         # every intent and its lifecycle, with latency

journalctl -u weathertest-trader -f
journalctl -u weathertest-booklog --since '2 hours ago'
```

Structured logs persist under `/var/lib/weathertest/logs/`, one file per UTC day, and are
independent of journald's retention.

---

## 8. Restart services

```bash
systemctl restart weathertest-trader
systemctl restart weathertest-booklog
systemctl restart weathertest-dashboard

./deploy/deploy.sh --no-pull    # restart all three, running the tests first
```

Restart is safe by construction: `client_order_id` is derived from
`(station, ticker, fire_minute)`, and the harness reloads two days of journalled fires on
boot, so a restart mid-fire produces a duplicate the exchange rejects rather than a second
position.

**Automatic restart** is `Restart=always` on all three units. The trader gives up after
five restarts in five minutes so a crash loop becomes a visibly failed unit; **booklog has
no such limit and restarts on any exit, including its own clean low-disk stop** — a
collector that has stopped is the failure however politely it stopped. All three are
`WantedBy=multi-user.target`, so they come back after a reboot:

```bash
reboot          # then, once it is back
./deploy/status.sh
```

---

## 9. Stop trading

```bash
./deploy/stop.sh
```

Two layers, in this order:

1. **The halt file** (`/var/lib/weathertest/state/HALT`). The risk layer checks it before
   every decision, in every mode, so it takes effect on the next sweep with no restart. It
   survives crashes, restarts and reboots, and it also deletes the live arming token.
2. `systemctl stop weathertest-trader`.

booklog and the dashboard keep running: the collector has a deadline and cannot lose
money, and the dashboard is how you see what happened. `./deploy/stop.sh --all` stops
everything.

To resume:

```bash
python3 run.py resume
systemctl start weathertest-trader
```

Resuming does **not** re-arm live trading. That is deliberate.

---

## 10. Rotating credentials

Do this whenever a key has been seen anywhere it should not have been — and once before
live, because the current one has.

```bash
# 1. create a new API key in the Kalshi dashboard; download the PEM
# 2. put it on the VPS beside the old one
scp kalshi-new.pem root@YOUR_VPS:/etc/weathertest/kalshi-new.pem
ssh root@YOUR_VPS
chown root:weathertest /etc/weathertest/kalshi-new.pem && chmod 640 /etc/weathertest/kalshi-new.pem

# 3. point the environment at it
sudoedit /etc/weathertest/env      # KALSHI_KEY_ID + KALSHI_PRIVATE_KEY_PATH=/etc/weathertest/kalshi-new.pem

# 4. prove the new key works BEFORE revoking the old one
cd /opt/weathertest && set -a && . /etc/weathertest/env && set +a
python3 run.py preflight           # "credentials + signer" and "Kalshi authenticated read" must PASS

# 5. restart, then revoke the old key in the Kalshi dashboard
systemctl restart weathertest-trader
shred -u /etc/weathertest/kalshi.pem
mv /etc/weathertest/kalshi-new.pem /etc/weathertest/kalshi.pem
sudoedit /etc/weathertest/env      # point back at kalshi.pem
systemctl restart weathertest-trader
```

Nothing in the repository, the journals, the structured logs or the order export has ever
contained a credential value: order records carry the config sha256, and the request
signature is truncated in every log line unless explicitly revealed.

---

## 11. Arming live trading

**Read `§12 LIVE` in `README.md` first.** Short version: five independent locks, and
`LIVE_TRADING_ENABLED=true` opens exactly one of them.

```bash
cd /opt/weathertest
python3 run.py preflight                       # every REQUIRED check must PASS
sudoedit /etc/weathertest/env                  # LIVE_TRADING_ENABLED=true, TRADING_MODE=live
systemctl restart weathertest-trader           # will refuse to start: not yet armed
./deploy/arm-live.sh 6 "controlled 50-contract pilot, day 1"
systemctl restart weathertest-trader
./deploy/status.sh
```

The arming token is bound to `config.yaml`'s sha256 and expires on a clock. Editing the
frozen config disarms live trading; so does `stop.sh`; so does letting the token expire.

---

## 14. The Discord control bot

Optional. Skip the whole section and everything else still works.

```bash
sudoedit /etc/weathertest/env       # DISCORD_BOT_TOKEN / OWNER_ID / GUILD_ID / WEBHOOK_URL
systemctl enable --now weathertest-discord
journalctl -u weathertest-discord -n 20 --no-pager
```

`install.sh` puts `deploy/50-weathertest-trader.rules` into `/etc/polkit-1/rules.d/`. That
is what lets the unprivileged `weathertest` user run `systemctl start|stop|restart` on the
**trader unit and nothing else** — no sudo, no access to booklog (it is on a deadline and
is not something a chat command should be able to stop), no access to `/etc/weathertest/env`.

**What the bot can do:** start `demo` or `paper`, stop anything, read everything.
**What it cannot do:** start `live` or `micro_pilot`, write a real-money mode into the
environment file, or arm live. There is no `/arm-live` command and
`tests/test_discord.py` fails if one is ever added.

That boundary exists because a bot token is a bearer credential in a chat service. The
worst outcome of losing it should be a paper trader somebody started or a real one somebody
halted. Both are recoverable. "Someone with the bot token started live trading" is not.

Rotating the Discord credentials (do this the same way as the Kalshi key):

```bash
# 1. Developer Portal -> your app -> Bot -> Reset Token
# 2. Channel -> Integrations -> Webhooks -> delete and recreate
sudoedit /etc/weathertest/env
systemctl restart weathertest-discord
cd /opt/weathertest && set -a && . /etc/weathertest/env && set +a && python3 run.py notify-test
```

---

## 12. Security checklist

- [x] SSH key authentication only; password auth disabled; root login `prohibit-password`
- [x] `ufw` enabled with **only OpenSSH** open
- [x] Dashboard bound to `127.0.0.1`, reached over an SSH tunnel; no port opened for it
- [x] No database port listening on anything but loopback (SQLite has no port at all)
- [x] Secrets in `/etc/weathertest/`, mode 640 `root:weathertest`, outside the repo
- [x] `.env`, `*.pem`, `*.key` and every journal in `.gitignore`
- [x] Services run as an unprivileged system user with `NoNewPrivileges`,
      `ProtectSystem=strict`, `ProtectHome` and a single `ReadWritePaths`
- [x] A private key **value** in the environment is refused at start-up, not tolerated
- [x] Discord bot cannot start a real-money mode; polkit scopes it to the trader unit
- [x] Webhook URL never written to a log — only the webhook id
- [ ] **Rotate the production API key** — exposed 2026-08-27, `HANDOFF.md §10.6`
- [ ] **Rotate the Discord bot token and webhook** — both transmitted through a chat
      transcript on 2026-08-27. They work; treat them as compromised. §14 has the steps.

---

## 13. What this deployment does not solve

- **Depth at cap 50.** Two of fourteen days collected. Until `tools/depth_at_cap.py` can
  run, sizing is an assumption and no amount of uptime changes that.
- **A single VPS is a single point of failure.** There is no failover and no second
  region. For a 50-contract pilot that is the right trade; it is not the right trade at
  cap 500.
- **DigitalOcean's network is not Kalshi's colo.** The strategy is a bet on latency. The
  latency histogram in `orders-*.jsonl` is measured from the VPS once it runs there, and
  it may not look like the laptop's.
- **`feeds.high_rate_source` is still `iem_metar`.** The bot is running the despike over
  hourly METARs. That is plumbing, not the strategy — the real rule needs the 1-minute
  feed whose source is unresolved (`HANDOFF.md §10.4`, deadline 2026-09-25).
