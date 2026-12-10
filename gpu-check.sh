set -euo pipefail
mkdir -p state
exec 8>/run/lock/CALLREC-txt-check
flock -n 8 || exit 2
exec > >(tee state/asr-gpu.log "state/asr-$(date -u +%Y%m%dT%H%M%SZ).log") 2>&1
trap 'echo ASR_EXIT=$?' EXIT
systemctl start docker
for attempt in 1 2 3; do
  if bash checks/accelerate.sh; then exit 0; fi
  echo 'Ускорение не подтверждено. Ожидаю исправления до 5 минут.'
  for i in $(seq 1 150); do [ ! -f state/asr-retry ] || break; sleep 2; done
  [ -f state/asr-retry ] || exit 1
  mv state/asr-retry "state/asr-retried-$(date -u +%s)"
done
exit 1
