"""Offline benchmark. Run each profile in a fresh process for comparable peak RSS."""
import argparse
import json
import os
from pathlib import Path
import random
import re
import tempfile
import time
import wave

from checks.metrics import peak_mib
from checks.run_rooms import PHRASES
from meeting_bot import transcribe as asr

RATE = 16000
CONTROLS = sum(PHRASES, ())
TEXTS = (
    'У нас за окном выросли высокие берёзы.',
    'Сегодня в корзине лежат красные яблоки.',
    'Завтра мы поедем отдыхать на море.',
    'Сейчас мы поднимаемся на высокую гору.',
    'Сегодня мы купили свежие помидоры.',
    'Завтра мы будем играть в футбол.',
    'На столе лежит новая газета.',
    'Сегодня мы будем смотреть кино.',
    'Завтра мы будем пить горячий шоколад.',
)


def speaker(index):
    return 'Алексей' if index % 3 == 1 else 'Анна'


def fixture(path):
    samples = []
    for i in range(9):
        with wave.open(str(Path(__file__).with_name(f'{i}.wav'))) as src:
            assert src.getparams()[:3] == (1, 2, RATE)
            samples.append(src.readframes(src.getnframes()))
    rng = random.Random(447)
    order = []
    for _ in range(3):
        block = rng.sample(range(9), 9)
        if order and order[-1] == block[0]:
            block.reverse()
        order += block
    order = order[:24]
    extra = RATE*90 - sum(len(samples[i])//2 for i in order)
    assert extra > 0
    evidence = []
    # Each WAV ends with ~0.7 s of silence. Simulate a visible speaking indicator
    # throughout the utterance and no label during the pauses between utterances.
    with wave.open(str(path), 'wb') as dst:
        dst.setparams((1,2,RATE,0,'NONE','NONE'))
        for k,i in enumerate(order):
            start = dst.tell()
            dst.writeframes(samples[i])
            end = dst.tell() - RATE//2
            for at in range(start,end,RATE//2):
                evidence.append(dict(t=at/RATE,ui_active_labels=[speaker(i)]))
            evidence.append(dict(t=end/RATE,ui_active_labels=[]))
            pause = (k+1)*extra//len(order) - k*extra//len(order)
            dst.writeframes(bytes(pause*2))
        assert dst.tell() == 90*RATE
    return order,evidence


def tokens(text):
    return re.findall(r'\w+',text.lower().replace('ё','е'))


def align(reference, hypothesis):
    """Levenshtein distance and exact word pairs on one minimal edit path."""
    costs = [list(range(len(hypothesis)+1))]
    for i,left in enumerate(reference,1):
        row = [i]
        for j,right in enumerate(hypothesis,1):
            row.append(min(costs[-1][j-1]+(left!=right),costs[-1][j]+1,row[-1]+1))
        costs.append(row)
    i,j = len(reference),len(hypothesis)
    matches = {}
    while i and j:
        same = reference[i-1]==hypothesis[j-1]
        if costs[i][j]==costs[i-1][j-1]+(not same):
            i,j = i-1,j-1
            if same: matches[i] = j
        elif costs[i][j]==costs[i-1][j]+1:
            i -= 1
        else:
            j -= 1
    return costs[-1][-1],matches


def score(order, segments):
    ref,expected,spans = [],[],[]
    for i in order:
        words,control = tokens(TEXTS[i]),tokens(CONTROLS[i])
        assert words[-len(control):] == control
        ref.extend(words)
        expected.extend([speaker(i)]*len(words))
        spans.append(range(len(ref)-len(control),len(ref)))
    got,names = [],[]
    for s in segments:
        words = tokens(s['text'])
        got.extend(words)
        names.extend([s['speaker']]*len(words))
    edits,pairs = align(ref,got)
    exact = [span for span in spans if span.start in pairs and all(
        pairs.get(w)==pairs[span.start]+w-span.start for w in span)]
    good = sum(expected[w]==names[j] for w,j in pairs.items())
    missing = sum(not names[j] for j in pairs.values())
    return dict(reference_words=len(ref),recognized_words=len(got),word_edits=edits,
                wer_pct=round(100*edits/len(ref),2),controls_total=len(order),
                controls_exact=len(exact),
                controls_named_correctly=sum(all(names[pairs[w]]==expected[w] for w in span) for span in exact),
                matched_words=len(pairs),names_correct=good,names_unknown=missing,
                names_wrong=len(pairs)-good-missing,
                assigned_accuracy_pct=round(100*good/(len(pairs)-missing),2) if len(pairs)>missing else None)


class Measured:
    def __init__(self,model,fast):
        self.backend = model
        self.model = model.model
        self.fast = fast
        self.temps = []

    def transcribe(self,*args,**kwargs):
        if self.fast:
            kwargs.update(beam_size=1,temperature=0,condition_on_previous_text=False,word_timestamps=True)
        self.options = kwargs
        raw,info = self.backend.transcribe(*args,**kwargs)
        self.vad = info.duration_after_vad
        def observed():
            for s in raw:
                self.temps.append(s.temperature or 0)
                yield s
        return observed(),info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device',choices=('cpu','cuda'),required=True)
    parser.add_argument('--fast',action='store_true')
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE='1',CALLREC_WHISPER_DEVICE=args.device,CALLREC_WHISPER_FAST=str(int(args.fast)))
    import ctranslate2
    import faster_whisper
    with tempfile.TemporaryDirectory(prefix='CALLREC-compare-') as tmp:
        audio = Path(tmp)/'synthetic.wav'
        order,evidence = fixture(audio)
        path = Path(asr.model_directory())
        t0 = time.perf_counter()
        model = asr.load_model()
        t1 = time.perf_counter()
        measured = Measured(model,args.fast)
        result = asr.transcribe([(audio,0)],project='_transcription',meeting_id='compare',
                                started_at=None,model=measured,evidence=evidence,
                                result_dir=Path(tmp)/'result')
        t2 = time.perf_counter()
        peak = peak_mib()
        audio_s = result['recordings'][0]['duration']
        custom = bool(os.environ.get('CALLREC_WHISPER_MODEL'))
        print('ASR_COMPARE',json.dumps(dict(
            profile='fast' if args.fast else 'default',options=measured.options,
            model=path.name if custom else asr.MODEL_REPO,revision=None if custom else path.name,
            faster_whisper=faster_whisper.__version__,ctranslate2=ctranslate2.__version__,
            device=model.model.device,compute_type=model.model.compute_type,
            audio_s=audio_s,after_vad_s=round(measured.vad,3),
            load_s=round(t1-t0,3),asr_and_write_s=round(t2-t1,3),total_s=round(t2-t0,3),
            estimated_hour_s=round(t1-t0+3600*(t2-t1)/audio_s,1),
            peak_process_rss_mib=round(peak,1),raw_segments=len(measured.temps),
            nonzero_temperature_segments=sum(t>0 for t in measured.temps),
            temperature_ge_0_5_segments=sum(t>=.5 for t in measured.temps),
            **score(order,result['segments']))))


if __name__ == '__main__':
    main()
