set -eu
mkdir -p state
exec > >(tee state/transcription-check.log) 2>&1
trap 'echo CHECK_EXIT=$?' EXIT
date -Is
bash start.sh
dc() { docker compose -p CALLREC-assistant -f docker-compose.yml "$@"; }
dc ps --services --status running
test "$(dc ps -q meeting | wc -l)" -eq 3
dc exec -T meeting python -c 'import sys,unittest; exec(sys.stdin.read()); unittest.main()' < test_transcription.py
dc exec -T telegram python -c "from meeting_bot.chat import api; print('TELEGRAM_OK',api('getMe')['username'], [c['command'] for c in api('getMyCommands')]); assert not api('getWebhookInfo')['url']"
dc exec -T meeting timeout 300 python -m meeting_bot.probe
echo 'Локальные проверки пройдены.'
if [ -f state/test-room.txt ]; then
  dc exec -T meeting timeout 450 python - "$(cat state/test-room.txt)" < checks/live.py
fi
