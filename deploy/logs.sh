#!/usr/bin/env bash
# Follow the journal. Default: everything. Pass a unit name for one.
#
#   ./logs.sh              # all three services, live
#   ./logs.sh booklog      # just the collector
#   ./logs.sh trader 500   # last 500 lines then follow
set -euo pipefail
N=${2:-200}
case "${1:-all}" in
  all)       exec journalctl -n "$N" -f -u weathertest-trader -u weathertest-booklog \
                              -u weathertest-dashboard -u weathertest-healthcheck \
                              -u weathertest-discord ;;
  trader|booklog|dashboard|healthcheck|discord)
             exec journalctl -n "$N" -f -u "weathertest-$1" ;;
  signals)   exec tail -f "${WX_LOG_DIR:-/var/lib/weathertest/logs}"/signals-*.jsonl ;;
  orders)    exec tail -f "${WX_LOG_DIR:-/var/lib/weathertest/logs}"/orders-*.jsonl ;;
  *)         echo "usage: $0 [all|trader|booklog|dashboard|healthcheck|discord|signals|orders] [lines]"; exit 2 ;;
esac
