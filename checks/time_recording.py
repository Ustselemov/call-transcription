"""Time one explicitly selected local recording. Never print or store its text."""
import argparse
import json
import logging
import os
from pathlib import Path
import time
from checks.metrics import peak_mib
from meeting_bot import transcribe as asr


def main():
    p = argparse.ArgumentParser()
    p.add_argument('path', type=Path)
    p.add_argument('--device', default='cuda', choices=('cpu','cuda'))
    p.add_argument('--standard', action='store_true')
    a = p.parse_args()
    os.environ.update(HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', CALLREC_WHISPER_DEVICE=a.device)
    logging.disable(logging.CRITICAL)
    import faster_whisper, ctranslate2
    t = time.perf_counter()
    model = asr.load_model()
    loaded = time.perf_counter()
    assert model.model.device == a.device
    options = (dict(beam_size=5) if a.standard else
               dict(beam_size=1,best_of=1,temperature=0.0,condition_on_previous_text=False))
    raw, info = model.transcribe(str(a.path),language='ru',vad_filter=True,word_timestamps=True,**options)
    ready = time.perf_counter()
    print('DECODED',round(info.duration,2),round(info.duration_after_vad,2),flush=True)
    first, last, segments, words, mark = None,0,0,0,0
    thirds = [0,0,0]
    for s in raw:
        if not s.text.strip(): continue
        if first is None: first = s.start
        last = max(last,s.end)
        segments += 1
        n = len(s.text.split())
        words += n
        thirds[min(2,int(s.start*3/info.duration))] += n
        pct = int(100*last/info.duration)
        if pct >= mark+10:
            mark = pct
            print('PROGRESS', pct, round(time.perf_counter()-t,1),flush=True)
    total = time.perf_counter()-t
    assert words
    print('REAL_ASR',json.dumps(dict(device=model.model.device,type=model.model.compute_type,
        model=asr.MODEL_REPO,fw=faster_whisper.__version__,ct2=ctranslate2.__version__,
        audio_s=info.duration,after_vad_s=info.duration_after_vad,beam=options['beam_size'],
        load_s=round(loaded-t,2),decode_vad_features_s=round(ready-loaded,2),total_s=round(total,2),
        peak_ram_mib=round(peak_mib()),segments=segments,words=words,thirds=thirds,
        first_s=first,last_s=last)),flush=True)


if __name__=='__main__':
    main()
