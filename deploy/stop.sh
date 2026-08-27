#!/usr/bin/env bash
# EMERGENCY STOP. Two layers, in this order, because they fail differently.
#
#   1. the halt file  -- refuses every order in every mode, and outlives a restart, a
#      crash, and a systemd unit that comes back up on its own. Also disarms live.
#   2. stop the trader unit.
#
# booklog and the dashboard are LEFT RUNNING on purpose: the collector has a deadline and
# collects nothing that can lose money, and the dashboard is how you see what happened.
# Use `--all` if you really want everything down.
set -euo pipefail
REPO=${REPO:-/opt/weathertest}
cd "$REPO"
# The halt file has to land where the services look for it, which is WX_STATE_DIR.
set -a; [[ -f /etc/weathertest/env ]] && . /etc/weathertest/env; set +a

echo "== halt file (takes effect immediately, no restart needed) =="
python3 run.py halt --reason "${*:-operator stop via stop.sh}"

echo "== stopping the trader =="
systemctl stop weathertest-trader.service || true

if [[ "${1:-}" == "--all" ]]; then
  echo "== stopping booklog and dashboard too =="
  echo "   NOTE: booklog stopping costs wall-clock time on the 14-day depth dataset."
  systemctl stop weathertest-booklog.service weathertest-dashboard.service || true
fi

echo
echo "STOPPED. Nothing can place an order while the halt file exists."
echo "To resume:  python3 run.py resume  &&  systemctl start weathertest-trader"
echo "Live trading stays DISARMED until you run: python3 run.py arm-live"
