#!/usr/bin/env bash
# The only way to enable real-money trading. Deliberately several steps.
#
#   /opt/weathertest/deploy/arm-live.sh 6 "controlled 50-contract pilot, day 1"
set -euo pipefail
REPO=${REPO:-/opt/weathertest}
HOURS=${1:-6}
NOTE=${2:-}
cd "$REPO"

echo "This enables REAL MONEY orders at the frozen 50-contract cap."
echo "Preflight runs first; arming is refused if any required check fails."
read -rp "Type the word ARM to continue: " confirm
[[ "$confirm" == "ARM" ]] || { echo "aborted."; exit 1; }

grep -q '^LIVE_TRADING_ENABLED=true$' /etc/weathertest/env || {
  echo
  echo "REFUSING: /etc/weathertest/env still has LIVE_TRADING_ENABLED=false."
  echo "Edit it, then 'systemctl restart weathertest-trader', then re-run this."
  exit 3
}

set -a; . /etc/weathertest/env; set +a
python3 run.py arm-live --hours "$HOURS" --note "$NOTE"

echo
echo "Now switch the trader to live and restart it:"
echo "  sed -i 's/^TRADING_MODE=.*/TRADING_MODE=live/' /etc/weathertest/env"
echo "  systemctl restart weathertest-trader"
echo "  /opt/weathertest/deploy/status.sh"
