"""One fresh ASR process. Reads only the bundled fixture and local model files."""
import json
import os
from pathlib import Path
import tempfile
import time
import wave

from meeting_bot import transcribe as asr


def peak_mib():
    if os.name == 'nt':
        import ctypes as c
        class Counters(c.Structure):
            _fields_ = [('size', c.c_uint32), ('faults', c.c_uint32),
                        ('peak', c.c_size_t), ('rest', c.c_size_t * 7)]
        counters = Counters(size=c.sizeof(Counters))
        if not c.windll.psapi.GetProcessMemoryInfo(
                c.c_void_p(-1), c.byref(counters), counters.size):
            raise c.WinError()
        return counters.peak / 2**20
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # Linux KiB


def fixture(path):
    from faster_whisper.audio import decode_audio
    sample = decode_audio(str(Path(asr.__file__).with_name('check-speech.webm')))
    pcm = (sample * 32767).astype('<i2').tobytes()
    # Enough audio for multiple Whisper windows. Enable actual word-level alignment.
    with wave.open(str(path), 'wb') as f:
        f.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        for _ in range(6):
            f.writeframes(pcm)
    return [dict(t=t, ui_active_labels=['Test'])
            for t in range(int(6 * len(sample) / 16000) + 1)]


def main():
    os.environ['HF_HUB_OFFLINE'] = '1'
    import ctranslate2
    import faster_whisper
    with tempfile.TemporaryDirectory(prefix='CALLREC-asr-metrics-') as tmp:
        audio = Path(tmp)/'speech.wav'
        evidence = fixture(audio)
        path = Path(asr.model_directory())
        t0 = time.perf_counter()
        model = asr.load_model()
        t1 = time.perf_counter()
        result = asr.transcribe([(audio, 0)], project='_transcription',
                                meeting_id='metrics', started_at=None, model=model,
                                evidence=evidence, result_dir=Path(tmp)/'result')
        t2 = time.perf_counter()
        peak = peak_mib()
        words = ' '.join(s['text'] for s in result['segments']).lower().replace('ё', 'е')
        if sum(w in words for w in ('альфа', 'проект', 'отчет', 'пятниц')) < 2:
            raise ValueError('Synthetic reference words missing')
        seconds = result['recordings'][0]['duration']
        custom = bool(os.environ.get('CALLREC_WHISPER_MODEL'))
        backend = model.model
        print('ASR_METRICS', json.dumps(dict(
            platform=os.name, faster_whisper=faster_whisper.__version__,
            ctranslate2=ctranslate2.__version__, model=path.name if custom else asr.MODEL_REPO,
            revision=None if custom else path.name,
            model_bytes=(path/'model.bin').stat().st_size,
            device=backend.device, compute_type=backend.compute_type,
            audio_s=seconds, load_s=round(t1-t0, 3),
            asr_and_write_s=round(t2-t1, 3), total_s=round(t2-t0, 3),
            peak_process_rss_mib=round(peak, 1),
            estimated_hour_s=round(t1-t0 + 3600*(t2-t1)/seconds, 1))))


if __name__ == '__main__':
    main()
