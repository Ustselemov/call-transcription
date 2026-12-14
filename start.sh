set -euo pipefail
systemctl start docker
exec 9>/run/lock/callrec-transcription-upgrade
flock -n 9 || { echo 'Обновление уже запущено.'; exit 1; }
extra=()
if [[ "${CALLREC_ENABLE_GPU:-}" = 1 || ( "${CALLREC_ENABLE_GPU:-}" != 0 && -f state/gpu-enabled ) ]]; then
  if [[ -c /dev/dxg ]]; then
    extra=(-f docker-compose.gpu.yml)
  elif [[ "${CALLREC_ENABLE_GPU:-}" = 1 ]]; then
    echo 'GPU недоступен в WSL. Контейнеры не изменены.'; exit 1
  else
    echo 'GPU недоступен в WSL. Временный режим CPU, настройка GPU сохранена.'
  fi
fi
dc() { docker compose -p callrec-assistant -f docker-compose.yml "${extra[@]}" "$@"; }
expected=$(dc config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["meeting"]["deploy"]["replicas"])')
[[ "$expected" =~ ^[1-9][0-9]*$ ]] || { echo "Invalid CALLREC_MEETING_WORKERS"; exit 1; }
sources() { sha256sum meeting_bot/*.py meeting_bot/*.js meeting_bot/requirements.txt checks/*.py checks/*.wav test_*.py; }
remember_mode() {
  if [ "${#extra[@]}" -gt 0 ]; then
    touch state/gpu-enabled
  elif [[ "${CALLREC_ENABLE_GPU:-}" = 0 && -f state/gpu-enabled ]]; then
    mv state/gpu-enabled "state/gpu-disabled-$stamp"
  fi
}
mkdir -p state
stamp=$(date -u +%Y%m%dT%H%M%SZ)
old=""
gateway=$(dc ps -q telegram)
workers=$(dc ps -aq meeting)
gateways=$(dc ps -aq telegram)
old_extra=()
for c in $workers; do
  dxg=$(docker inspect --format '{{range .HostConfig.Devices}}{{if eq .PathInContainer "/dev/dxg"}}yes{{end}}{{end}}' "$c")
  if [ "$dxg" = yes ]; then old_extra=(-f docker-compose.gpu.yml); fi
done
for c in $workers $gateways; do
  image=$(docker inspect --format '{{.Image}}' "$c")
  [ -z "$old" ] || [ "$old" = "$image" ] || { echo 'Разные версии контейнеров. Автообновление отменено.'; exit 1; }
  [ "$(docker inspect --format '{{.Config.Image}}' "$c")" = "callrec-transcription:local" ] || exit 1
  old=$image
done

# Starting the installed version must work offline and during a meeting.
# Never use compose up on this path: it may replace an active container.
manifest=state/txt-source.sha256
matches() {
  [[ $(wc -w <<< "$workers") = "$expected" && $(wc -w <<< "$gateways") = 1 && -s "$manifest" ]] || return 1
  [[ "${extra[*]}" = "${old_extra[*]}" ]] || return 1
  for file in .env .dockerignore docker-compose.yml docker-compose.gpu.yml meeting_bot/Dockerfile meeting_bot/check-speech.webm; do
    [[ ! "$file" -nt "$manifest" ]] || return 1
  done
  sources | cmp -s - "$manifest"
}
if matches; then
  echo 'Проверяю установленную версию без пересборки.'
  date -Is > state/start-health.log
  for c in $workers $gateways; do
    case $(docker inspect --format '{{.State.Status}}' "$c") in
      created|exited) docker start "$c" >/dev/null ;;
      running|restarting) ;;
      *) echo 'Контейнер недоступен. Автоматическая замена отменена.'; exit 1 ;;
    esac
  done
  deadline=$((SECONDS+180))
  for c in $workers $gateways; do
    until [[ $(docker inspect --format '{{.State.Status}} {{.State.Health.Status}}' "$c") = 'running healthy' ]]; do
      if (( SECONDS >= deadline )); then
        echo 'Контейнер не подтвердил готовность. Активные встречи не прерывались.'; exit 1
      fi
      sleep 2
    done
    docker exec -i "$c" sha256sum -c --quiet - < "$manifest"
    docker inspect --format 'MATCH {{.Name}} {{.Image}} {{.State.Health.Status}}' "$c" >> state/start-health.log
  done
  remember_mode
  if [ "${#extra[@]}" -gt 0 ]; then
    echo 'Три обработчика и Telegram работают. Выбран режим GPU.'
  else
    echo 'Три обработчика и Telegram работают. Выбран режим CPU.'
  fi
  echo 'Бот готов. Отправьте ему ссылку Телемоста.'
  exit 0
fi

# Install a changed version separately, with idle checks and rollback.
if [ -n "$old" ]; then
  docker tag "$old" "callrec-transcription:rollback-$stamp"
  echo "ROLLBACK=callrec-transcription:rollback-$stamp"
fi
dc build meeting
dc run --rm --no-deps meeting python -m meeting_bot prepare-model
docker run --rm --network none callrec-transcription:local python -m unittest discover -s . -p 'test_*.py'
docker run --rm --network none callrec-transcription:local python -m unittest checks.test_telegram_verify
# Stop intake only after a first idle check, then check again for racing invitations.
idle() { dc run -T --rm --no-deps meeting python -m checks.idle "$@"; }
idle
mkdir -p "state/docker-$stamp"
for c in $(dc ps -q meeting telegram); do
  docker logs --timestamps "$c" > "state/docker-$stamp/${c:0:12}.log" 2>&1
done
if [ -n "$gateway" ]; then dc stop telegram; fi
if ! idle "$stamp"; then
  if [ -n "$gateway" ]; then docker start "$gateway"; fi
  exit 1
fi
# Start workers first, never remove other services or volumes.
if ! dc up -d --no-deps --wait --wait-timeout 180 meeting; then
  if [ -n "$old" ]; then
    extra=("${old_extra[@]}")
    docker tag "$old" callrec-transcription:local
    dc up -d --no-deps --wait --wait-timeout 180 meeting
    if [ -n "$gateway" ]; then docker start "$gateway"; fi
  fi
  exit 1
fi
dc up -d --no-deps --wait --wait-timeout 180 telegram
test "$(dc ps -q meeting | wc -l)" -eq "$expected"
sources > "$manifest.new"
for c in $(dc ps -q meeting telegram); do
  docker exec -i "$c" sha256sum -c --quiet - < "$manifest.new"
  docker inspect --format 'MATCH {{.Name}} {{.Image}} {{.State.Health.Status}}' "$c"
done
mv "$manifest.new" "$manifest"
remember_mode
if [ "${CALLREC_ENABLE_GPU:-}" = 1 ]; then
  dc exec -T meeting python - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from meeting_bot.transcribe import transcribe
with TemporaryDirectory() as tmp:
    result = transcribe([("meeting_bot/check-speech.webm",0)], project="_transcription",
        meeting_id="smoke",started_at=None,result_dir=Path(tmp)/"output",gpu_lock_dir="/data/meetings")
    print("INSTALLED_ASR", result["asr"])
    assert result["segments"] and result["asr"]["device"] == "cuda"
    assert result["asr"]["profile"] == "fast" and result["asr"]["gpu_fallback"] is None
PY
fi
echo 'Бот готов. Отправьте ему ссылку Телемоста.'
