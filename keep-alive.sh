set -eu
# An active WSL client keeps Ubuntu alive after the launcher window is closed.
# Stop with the stack. Never start containers or override a deliberate stop.
exec 7>/run/lock/CALLREC-transcription-client
if ! flock -n 7; then
  echo ALREADY_RUNNING
  exit 0
fi
misses=0
while :; do
  active=$(timeout 12 docker ps -q --filter label=com.docker.compose.project=CALLREC-assistant --filter label=com.docker.compose.service=meeting || :)
  if [ -n "$active" ]; then
    misses=0
    printf '%s pid=%s active\n' "$(date -Is)" "$$" > state/keep-alive.log
  else
    misses=$((misses + 1))
    if [ "$misses" -ge 5 ]; then
      printf '%s stopped\n' "$(date -Is)" > state/keep-alive.log
      exit 0
    fi
  fi
  sleep 30
done
