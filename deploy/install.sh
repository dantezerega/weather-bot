#!/usr/bin/env bash
# One-time VPS setup. Idempotent: safe to re-run, and it never touches collected data.
#
#   sudo bash /opt/weathertest/deploy/install.sh
set -euo pipefail

REPO=${REPO:-/opt/weathertest}
DATA=${DATA:-/var/lib/weathertest}
ETC=${ETC:-/etc/weathertest}
USER_NAME=${USER_NAME:-weathertest}

[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }

echo "== packages =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# python3-cryptography is the ONLY third-party dependency (RSA-PSS request signing).
# Everything else is the standard library, deliberately: no build step, no wheel to pin,
# no supply chain on a machine that will hold trading credentials.
apt-get install -y -qq python3 python3-cryptography python3-pip git ufw curl
# discord.py is needed ONLY by discord_bot.py, which is its own systemd unit. The trading
# process never imports it. Skipped entirely if you are not using the Discord control bot.
pip3 install --break-system-packages -q "discord.py>=2.3" || \
  echo "   discord.py not installed -- weathertest-discord will not start (everything else will)"

python3 - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"need Python 3.11+ (datetime.UTC, zoneinfo); found {sys.version}")
print(f"python {sys.version.split()[0]} ok")
PY

echo "== service account =="
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin "$USER_NAME"

echo "== directories =="
# NOTE: mkdir -p only. Nothing here deletes: $DATA/booklog may already hold days of the
# fourteen-day dataset, and losing it costs wall-clock time that cannot be bought back.
install -d -o "$USER_NAME" -g "$USER_NAME" -m 750 "$DATA" "$DATA/state" "$DATA/logs" "$DATA/booklog"
install -d -o root -g "$USER_NAME" -m 750 "$ETC"

if [[ ! -f "$ETC/env" ]]; then
  install -o root -g "$USER_NAME" -m 640 "$REPO/deploy/weathertest.env.example" "$ETC/env"
  echo "   wrote $ETC/env from the example -- edit it before going anywhere near live"
else
  echo "   $ETC/env exists, left alone"
fi
chmod 640 "$ETC/env"; chown root:"$USER_NAME" "$ETC/env"
[[ -f "$ETC/kalshi.pem" ]] && { chmod 640 "$ETC/kalshi.pem"; chown root:"$USER_NAME" "$ETC/kalshi.pem"; }

echo "== repository permissions =="
chown -R root:"$USER_NAME" "$REPO"
chmod -R g+rX "$REPO"

echo "== systemd units =="
install -m 644 "$REPO"/deploy/weathertest-*.service /etc/systemd/system/
install -m 644 "$REPO"/deploy/weathertest-*.timer   /etc/systemd/system/
systemctl daemon-reload
systemctl enable weathertest-booklog.service weathertest-trader.service \
                 weathertest-dashboard.service weathertest-healthcheck.timer

echo "== discord control bot (optional) =="
# The bot needs to start/stop the trader unit. Grant exactly that via polkit rather than
# sudo: the bot token is a bearer credential in a chat service, so the blast radius of
# losing it is bounded in the host's authorisation layer and not only in the bot's code.
# Note what is NOT granted: booklog (it is on a deadline) and anything that edits $ETC/env.
install -d -m 755 /etc/polkit-1/rules.d
install -m 644 "$REPO/deploy/50-weathertest-trader.rules" /etc/polkit-1/rules.d/
systemctl restart polkit 2>/dev/null || true
if grep -q '^DISCORD_BOT_TOKEN=.\+' "$ETC/env" 2>/dev/null; then
  systemctl enable weathertest-discord.service
  echo "   enabled (DISCORD_BOT_TOKEN is set)"
else
  echo "   NOT enabled: set DISCORD_BOT_TOKEN in $ETC/env, then"
  echo "   systemctl enable --now weathertest-discord"
fi

echo "== firewall =="
# Only SSH is exposed. The dashboard binds 127.0.0.1 and is reached over an SSH tunnel,
# so there is no port to attack and no token to leak. Nothing here opens 8787.
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null
ufw status verbose | sed 's/^/   /'

echo
echo "installed. Next:"
echo "  1. edit $ETC/env            (TRADING_MODE=demo is the default and is correct)"
echo "  2. $REPO/deploy/deploy.sh   (starts the services)"
echo "  3. $REPO/deploy/status.sh"
