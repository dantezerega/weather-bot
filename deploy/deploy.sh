#!/usr/bin/env bash
# Pull, test, restart. Never touches /var/lib/weathertest.
#
#   /opt/weathertest/deploy/deploy.sh            # pull and restart
#   /opt/weathertest/deploy/deploy.sh --no-pull  # restart what is checked out
set -euo pipefail
REPO=${REPO:-/opt/weathertest}
cd "$REPO"

if [[ "${1:-}" != "--no-pull" ]]; then
  echo "== pull =="
  git -C "$REPO" pull --ff-only
fi

echo "== self-test =="
# A deployment that has not run the suite is a deployment of an assumption. The frozen
# replay regression is what proves the strategy did not move.
python3 -m pytest tests/ -q

echo "== units =="
install -m 644 "$REPO"/deploy/weathertest-*.service /etc/systemd/system/
install -m 644 "$REPO"/deploy/weathertest-*.timer /etc/systemd/system/
systemctl daemon-reload

# booklog first and always: it is the only thing here with a deadline.
systemctl restart weathertest-booklog.service
systemctl restart weathertest-dashboard.service
systemctl restart weathertest-trader.service
systemctl start weathertest-healthcheck.timer
systemctl is-enabled weathertest-discord.service >/dev/null 2>&1 \
  && systemctl restart weathertest-discord.service

sleep 6
exec "$REPO/deploy/status.sh"
