set -euo pipefail
exec > >(tee "state/quick-$(date -u +%Y%m%dT%H%M%SZ).log" state/quick-check.log) 2>&1
trap 'echo QUICK_EXIT=$?' EXIT
exec 8>/run/lock/CALLREC-txt-check
echo 'Ожидаю завершения теста тишины и готовности обновления.'
flock -w 900 8
for i in $(seq 1 300); do [ -f state/quick-preparing ] || break; sleep 2; done
[ ! -f state/quick-preparing ] || exit 1
export CALLREC_QUICK=1
if [ -f state/real-invites ]; then export CALLREC_UI_EXIT=1 CALLREC_REAL_INVITES=1; fi
for i in 1 2 3; do
  if bash start.sh && python3 -u checks/run_rooms.py; then
    python3 checks/inventory.py > state/transcription-inventory.json
    exit 0
  fi
  echo 'Ожидаю исправления до 5 минут.'
  for j in $(seq 1 150); do [ ! -f state/quick-retry ] || break; sleep 2; done
  [ -f state/quick-retry ] || exit 1
  mv state/quick-retry "state/quick-retried-$(date -u +%s)"
done
exit 1
