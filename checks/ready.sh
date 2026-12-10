set -euo pipefail
exec 8>/run/lock/CALLREC-txt-check
flock -n 8 || exit 2
stamp=$(date -u +%Y%m%dT%H%M%SZ)
exec > >(tee "state/ready-$stamp.log" state/ready.log) 2>&1
trap 'echo READY_EXIT=$?' EXIT
systemctl start docker
dc() { docker compose -p CALLREC-assistant -f docker-compose.yml "$@"; }
echo 'Проверка обычного запуска и доставки на GPU.'
dc ps --format '{{.Name}} {{.Status}}'
for i in $(seq 1 300); do [ -f state/ready-preparing ] || break; sleep 2; done
[ ! -f state/ready-preparing ] || exit 2
for attempt in 1 2 3; do
  if bash start.sh && dc exec -T meeting python -m checks.idle; then
    ids=$(dc ps -q meeting telegram | sort)
    bash start.sh
    [ "$ids" = "$(dc ps -q meeting telegram | sort)" ] || exit 3
    echo SAME_CONTAINERS
    export CALLREC_QUICK=1
    if [ -f state/real-invites ]; then export CALLREC_REAL_INVITES=1; else unset CALLREC_REAL_INVITES; fi
    if python3 -u - <<'PY'
from checks import run_rooms as test
import json,subprocess,time
gateway=test.gateway
def checked(command,*args):
    if command=="leave" and int(args[1].split('/')[0])>0:
        time.sleep(12)  # one CUDA slot; leave time for the other call
    result=gateway(command,*args)
    if command=="verify":
        # Read metadata only for the just-verified synthetic invitation.
        code="import json,sys;print(json.dumps(json.load(open('/data/meetings/results/'+sys.argv[1]+'/transcript.json'))['asr']))"
        asr=json.loads(subprocess.check_output([*test.BASE,'telegram','python','-c',code,result['job']]))
        print("DEVICE",result['message_id'],asr,flush=True)
        assert asr['device']=='cuda' and asr['profile']=='fast' and not asr['gpu_fallback']
    return result
test.gateway=checked
raise SystemExit(test.main([]))
PY
    then
      python3 checks/inventory.py > state/transcription-inventory.json
      echo READY_VERIFIED
      exit 0
    fi
  fi
  echo 'Проверка неполная. Ожидаю исправления до 5 минут.'
  for j in $(seq 1 150); do [ ! -f state/ready-retry ] || break; sleep 2; done
  [ -f state/ready-retry ] || exit 1
  mv state/ready-retry "state/ready-retried-$(date -u +%s)"
done
exit 1
