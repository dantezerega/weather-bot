#!/usr/bin/env bash
# Everything an operator needs on one screen: units, health, booklog, arming.
set -uo pipefail
REPO=${REPO:-/opt/weathertest}
cd "$REPO"
set -a; [[ -f /etc/weathertest/env ]] && . /etc/weathertest/env; set +a

echo "== units =="
for u in weathertest-booklog weathertest-trader weathertest-dashboard weathertest-discord; do
  printf '   %-26s %-10s %s\n' "$u" \
    "$(systemctl is-active  "$u" 2>/dev/null)" \
    "$(systemctl is-enabled "$u" 2>/dev/null)"
done

echo
python3 run.py status || true

echo "== live arming =="
ARM="${WX_STATE_DIR:-$REPO/state}/live-arm.json"
HALT="${WX_STATE_DIR:-$REPO/state}/HALT"
if [[ -f "$HALT" ]]; then echo "   *** HALTED *** $(cat "$HALT")"; else echo "   halt file: absent"; fi
if [[ -f "$ARM" ]]; then
  echo "   ARMED FOR LIVE until $(python3 -c "import json,sys;print(json.load(open('$ARM'))['expires_at'])")"
else
  echo "   arming token: absent (live trading cannot start)"
fi
echo "   LIVE_TRADING_ENABLED=${LIVE_TRADING_ENABLED:-unset}   TRADING_MODE=${TRADING_MODE:-unset}"

echo
echo "== discord =="
if [[ -n "${DISCORD_BOT_TOKEN:-}" ]]; then
  echo "   bot token: set (owner ${DISCORD_OWNER_ID:-default}, guild ${DISCORD_GUILD_ID:-default})"
else
  echo "   bot token: unset -- no control bot"
fi
if [[ -n "${DISCORD_WEBHOOK_URL:-}" ]]; then
  # Only the id half. The trailing token is the credential.
  echo "   webhook:   $(sed -E 's#.*/webhooks/([0-9]+)/.*#id \1#' <<<"$DISCORD_WEBHOOK_URL")"
else
  echo "   webhook:   unset -- notifications are a silent no-op"
fi
echo "   the bot can start demo/paper and stop anything. It CANNOT arm live."

echo
echo "== dashboard =="
echo "   http://127.0.0.1:${DASHBOARD_PORT:-8787}/  (loopback only)"
echo "   from your laptop:  ssh -N -L 8787:127.0.0.1:${DASHBOARD_PORT:-8787} root@THIS_HOST"
