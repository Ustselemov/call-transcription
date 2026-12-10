set -euo pipefail
dc() { docker compose -p CALLREC-assistant -f docker-compose.yml "$@"; }
for attempt in 1 2 3 4; do
  if bash start.sh; then
    python3 checks/inventory.py > state/transcription-inventory.json || echo INVENTORY_FAILED
    dc exec -T telegram python -m checks.telegram_verify targets || echo TARGETS_FAILED
    if [ ! -f state/txt-metrics.log ] || [ "$attempt" = 1 ]; then
      dc exec -T meeting timeout 480 python -m checks.metrics | tee state/txt-metrics.log || echo METRICS_FAILED
    fi
    if [ -f state/real-invites ]; then export CALLREC_REAL_INVITES=1; else unset CALLREC_REAL_INVITES; fi
    if python3 -u checks/run_rooms.py; then exit 0; fi
  fi
  echo 'Тест не завершён. Ожидаю до 6 минут для исправления и повтора.'
  for i in $(seq 1 180); do
    if [ -f state/txt-retry ]; then break; fi
    sleep 2
  done
  [ -f state/txt-retry ] || exit 1
  mv state/txt-retry "state/txt-retried-$(date -u +%s)"
done
exit 1
