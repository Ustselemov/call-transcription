set -eu
exec > >(tee state/live-check.log) 2>&1
trap 'echo LIVE_EXIT=$?' EXIT
room=$(cat state/test-room.txt)
for attempt in 1 2 3 4 5; do
  echo "Проверка Телемоста $attempt"
  before=$(sha256sum checks/live.py meeting_bot/capture.js meeting_bot/transcribe.py)
  if docker compose -p CALLREC-assistant exec -T meeting timeout 450 python - "$room" < checks/live.py; then exit 0; fi
  [ "$attempt" -lt 5 ] || exit 1
  echo 'Ожидаю исправления теста или распознавания (до 5 минут).'
  for i in $(seq 1 60); do
    sleep 5
    after=$(sha256sum checks/live.py meeting_bot/capture.js meeting_bot/transcribe.py)
    [ "$before" = "$after" ] || break
  done
  [ "$before" != "$after" ] || exit 1
  sleep 10
  if [ "$(echo "$before" | tail -2)" != "$(echo "$after" | tail -2)" ]; then bash start.sh; fi
done
