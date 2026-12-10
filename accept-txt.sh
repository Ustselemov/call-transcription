set -euo pipefail
mkdir -p state
exec 8>/run/lock/CALLREC-txt-check
flock -n 8 || { echo 'Проверка уже запущена'; exit 2; }
exec > >(tee "state/txt-$(date -u +%Y%m%dT%H%M%SZ).log" state/txt-check.log) 2>&1
trap 'echo TXT_EXIT=$?' EXIT
date -Is
systemctl start docker
dc() { docker compose -p CALLREC-assistant -f docker-compose.yml "$@"; }
docker compose version
dc ps --format '{{.Name}} {{.Status}}'
python3 checks/inventory.py > state/transcription-inventory.json || echo INVENTORY_FAILED
for c in $(dc ps -q); do
  docker inspect --format '{{.Name}} {{.Image}}' "$c"
  docker exec "$c" sh -c 'sha256sum meeting_bot/*.py meeting_bot/*.js' > "state/before-${c:0:12}.txt" || true
done
if [ -n "$(dc ps -q telegram)" ]; then
  dc exec -T -e CALLREC_TELEGRAM_SANDBOX_ID="$(sed -n 's/^CALLREC_TELEGRAM_SANDBOX_ID=//p' .env | tr -d '\r')" telegram python - targets < checks/telegram_verify.py || echo PREFLIGHT_TARGETS_FAILED
fi
if [ -f state/txt-preparing ]; then
  echo 'Проверка состояния завершена. Ожидаю готовности сборки и тестов.'
  for i in $(seq 1 600); do [ -f state/txt-preparing ] || break; sleep 2; done
  [ ! -f state/txt-preparing ] || exit 2
fi
bash checks/accept.sh
