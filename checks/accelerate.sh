set -euo pipefail
dc() { docker compose -p CALLREC-assistant -f docker-compose.yml "$@"; }
test -c /dev/dxg && test -f /usr/lib/wsl/lib/libcuda.so.1 || { echo NO_WSL_GPU; exit 2; }
gpu=(--device /dev/dxg -v /usr/lib/wsl:/usr/lib/wsl:ro -e LD_LIBRARY_PATH=/usr/lib/wsl/lib:/opt/gpu/nvidia/cublas/lib)
offline=(--rm --network none -v CALLREC-assistant_meeting_models:/data/models:ro -e HF_HUB_OFFLINE=1)
dc exec -T meeting python -m checks.idle
docker run "${offline[@]}" "${gpu[@]}" CALLREC-transcription:local python -c 'import ctypes; c=ctypes.CDLL("libcuda.so.1"); rc=c.cuInit(0); print("cuInit",rc); assert rc==0'
docker build --build-arg CALLREC_CUDA=1 -f meeting_bot/Dockerfile -t CALLREC-transcription:gpu-test .
dc exec -T meeting python -m checks.idle
bench() { docker run "${offline[@]}" "$@" ; }
bench CALLREC-transcription:gpu-test python -m checks.compare_asr --device cpu | tee state/asr-base.log
bench "${gpu[@]}" CALLREC-transcription:gpu-test python -m checks.compare_asr --device cuda --fast | tee state/asr-fast.log
python3 - <<'PY'
import json
def read(name):
    return json.loads(next(s[12:] for s in open('state/asr-'+name+'.log') if s.startswith('ASR_COMPARE ')))
a,b=read('base'),read('fast')
assert b['device']=='cuda' and b['asr_and_write_s']<a['asr_and_write_s']
assert b['controls_exact']==b['controls_total'] and b['names_wrong']==0 and b['wer_pct']<=a['wer_pct']+1
PY
if [ -f state/asr-recording-path ]; then
  audio=$(wslpath -u "$(tr -d '\r\n' < state/asr-recording-path)")
  test -f "$audio"
  bench "${gpu[@]}" -v "$audio:/tmp/sample.webm:ro" CALLREC-transcription:gpu-test python -m checks.time_recording /tmp/sample.webm | tee state/real-docker-fast.log
fi
CALLREC_ENABLE_GPU=1 bash start.sh
dc exec -T meeting python -m checks.compare_asr --device cuda --fast
python3 checks/inventory.py >state/transcription-inventory.json
echo GPU_VERIFIED
