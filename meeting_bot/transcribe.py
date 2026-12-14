import errno
import hashlib
import json
import os
import shutil
import tempfile
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path

from .queue import now, timestamp


MODEL_REVISION = "536b0662742c02347bc0e980a01041f333bce120"
MODEL_REPO = "Systran/faster-whisper-small"
MODEL_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")


class TranscriptionError(ValueError):
    """Сообщение о проблеме с аудио или моделью, пригодное для показа в чате."""


def model_directory(*, prepare=False):
    configured = os.environ.get("CALLREC_WHISPER_MODEL")
    if configured:
        path = Path(configured)
        if not all((path/name).is_file() and (path/name).stat().st_size
                   for name in ("config.json", "model.bin", "tokenizer.json")):
            raise TranscriptionError("Модель распознавания недоступна. В CALLREC_WHISPER_MODEL нет полных файлов модели.")
        return str(path)

    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import LocalEntryNotFoundError
    # The installed snapshot intentionally contains only the runtime files at this commit.
    # Resolving it as an entire repository would also require its README and .gitattributes.
    for name in MODEL_FILES:
        args = dict(repo_id=MODEL_REPO, revision=MODEL_REVISION, filename=name)
        try:
            path = Path(hf_hub_download(**args, local_files_only=True))
        except LocalEntryNotFoundError as exc:
            if not prepare:
                raise TranscriptionError(f"Модель распознавания недоступна. Отсутствует {name}. Требуется подготовка модели.") from exc
            path = Path(hf_hub_download(**args))
        if prepare and path.is_file() and not path.stat().st_size:
            path = Path(hf_hub_download(**args, force_download=True))
        if not path.is_file() or not path.stat().st_size:
            raise TranscriptionError(f"Модель распознавания недоступна. Файл {name} пуст или отсутствует.")
    return str(path.parent)


def prepare_model():
    return model_directory(prepare=True)


def configured_device():
    device = os.environ.get("CALLREC_WHISPER_DEVICE", "auto")
    if device == "auto":
        import ctranslate2
        device = "cuda" if ctranslate2.get_cuda_device_count() else "cpu"
    return device


def load_model(cpu=False):
    from faster_whisper import WhisperModel
    path = model_directory()
    device = "cpu" if cpu else configured_device()
    precision = "int8" if cpu else os.environ.get("CALLREC_WHISPER_PRECISION", "int8_float32" if device == "cuda" else "int8")
    return WhisperModel(path, device=device, compute_type=precision, local_files_only=True)


@contextmanager
def gpu_slot(directory):
    """One decoder per shared meetings volume. Closing the fd or crashing releases the lock."""
    try:
        lock = (Path(directory)/"whisper-gpu.lock").open("a+b")
    except OSError:
        yield "unavailable"
        return
    with lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            state = "busy" if exc.errno in (errno.EAGAIN,errno.EACCES) else "unavailable"
        else:
            state = None
        yield state


class _GPUFailure(RuntimeError):
    """Retry inference on CPU, never retry a failed publication as a GPU error."""


def diarizer():
    local_path = os.environ.get("CALLREC_DIARIZATION_MODEL")
    if not local_path:
        return None
    if not Path(local_path).is_dir():
        raise ValueError("Укажите локальный каталог модели диаризации.")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    from pyannote.audio import Pipeline
    return Pipeline.from_pretrained(Path(local_path))


def cluster_for(start, end, intervals):
    # При пересечении с двумя голосами или неполном покрытии помечаем как неизвестный.
    overlap = [(max(0,min(end,b)-max(start,a)),label) for a,b,label in intervals]
    speakers = {label for length,label in overlap if length > 0.001}
    if len(speakers) == 1 and sum(length for length,_ in overlap) >= (end-start)*0.90:
        return speakers.pop()
    return None


def clock(value):
    m, s = divmod(int(value),60)
    return f"{m//60:02}:{m%60:02}:{s:02}"


def markdown(data):
    lines = [f"# Транскрипция встречи {data['meeting_id']}", f"Проект {data['project']}",
             f"Начало {data['started_at']}", ""]
    if data['project'] == '_transcription':
        lines[0:2] = ["# Расшифровка встречи", "≈ имя по индикатору речи Телемоста"]
    for item in data["segments"]:
        speaker = item["speaker"] or item["speaker_id"] or "Неизвестный спикер"
        if item.get("speaker_source") == "telemost":
            speaker = "≈ " + speaker
        lines.append(f"[{clock(item['start'])}–{clock(item['end'])}] {speaker}: {item['text']}")
    for gap in data["gaps"]:
        if gap.get("duration_unknown"):
            lines.append(f"Пропуск с {clock(gap['start'])}, длительность неизвестна. {gap['reason']}")
        else:
            lines.append(f"Пропуск {clock(gap['start'])}–{clock(gap['end'])}. {gap['reason']}")
    if data.get("capture_incomplete"):
        lines.append("⚠ Полнота записи не подтверждена. Расшифрована доступная часть.")
    return "\n".join(lines)+"\n"


def assign_names(segments, evidence):
    from bisect import bisect_right
    points = sorted(evidence or [], key=lambda p:p["t"])
    times = [p["t"] for p in points]
    for s in segments:
        start,end = s["start"],s["end"]
        spans = []
        for i in range(max(0,bisect_right(times,start)-1),bisect_right(times,end)):
            labels = points[i].get("ui_active_labels",[])
            right = min(end,times[i]+1.5,times[i+1] if i+1<len(times) else end)
            if not labels or right<=max(start,times[i]):
                continue
            if len(labels)!=1 or not labels[0] or not labels[0].isprintable() or "CALLREC Assistant" in labels[0]:
                spans=[]
                break
            spans.append((times[i],right,labels[0]))
        name = cluster_for(start,end,spans)
        if name:
            s.update(speaker=name,speaker_source="telemost",uncertainty=["Имя по индикатору речи"])


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_result(result_dir, data):
    result_dir = Path(result_dir)
    result_dir.parent.mkdir(parents=True,exist_ok=True)
    if result_dir.exists():
        raise FileExistsError("Этот результат уже сохранён.")
    temp = Path(tempfile.mkdtemp(prefix=".asr-", dir=result_dir.parent))
    try:
        rendered = markdown(data)
        serial = json.dumps(data,ensure_ascii=False,indent=2)
        for name, value in (("transcript.json",serial),("transcript.md",rendered)):
            with (temp/name).open("w",encoding="utf-8",newline="\n") as file:
                file.write(value)
                file.flush()
                os.fsync(file.fileno())
        if json.loads((temp/"transcript.json").read_text(encoding="utf-8")) != data or (temp/"transcript.md").read_text(encoding="utf-8") != rendered:
            raise OSError("Не удалось проверить сохранённые результаты.")
        sync_directory(temp)
        temp.rename(result_dir)
        sync_directory(result_dir.parent)
        sync_directory(result_dir.parent.parent)
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def transcribe(parts, *, project, meeting_id, started_at, result_dir, ended_at=None, gaps=None,
               evidence=None, model=None, language="ru", stop_reason=None, capture_incomplete=False,
               recovery=False, publish_guard=nullcontext, gpu_lock_dir=None, on_device=None):
    """parts — list[(локальный аудиофайл, смещение от старта встречи, с)]."""
    t0 = time.monotonic()
    processing_started = now()
    if not parts:
        raise TranscriptionError("Аудиозапись отсутствует.")
    args = dict(project=project,meeting_id=meeting_id,started_at=started_at,result_dir=result_dir,
                ended_at=ended_at,gaps=gaps,evidence=evidence,language=language,stop_reason=stop_reason,
                capture_incomplete=capture_incomplete,publish_guard=publish_guard,
                t0=t0,processing_started=processing_started,on_device=on_device)
    fallback = None
    # Verification / stand-alone callers supply their own model or no queue.
    # They must see a GPU error instead of silently benchmarking a CPU.
    if model is None and not recovery and gpu_lock_dir is not None and configured_device() == "cuda":
        with gpu_slot(gpu_lock_dir) as fallback:
            if fallback is None:
                try:
                    return _transcribe(parts,model=None,recovery=False,on_gpu=True,**args)
                except _GPUFailure:
                    fallback = "failed"
                    recovery = True
        # Contention keeps the ordinary profile. A decoder fault retries the
        # full recording with conservative CPU recovery outside the GPU lock.
    return _transcribe(parts,model=model,recovery=recovery,fallback=fallback,**args)


def _transcribe(parts, *, project,meeting_id,started_at,result_dir,ended_at,gaps,evidence,model,
                language,stop_reason,capture_incomplete,recovery,publish_guard,t0,processing_started,
                fallback=None,on_gpu=False,on_device=None):
    if model is None:
        try:
            model = load_model(cpu=bool(recovery or fallback))
        except Exception as exc:
            if on_gpu:
                raise _GPUFailure from exc
            raise
    # Keep speech detection enabled. An optional speaker model or GPU failure must not block recovery.
    pipeline = None if recovery else diarizer()
    fast = not recovery and os.environ.get("CALLREC_WHISPER_FAST") == "1"
    if on_device:
        try:
            device = getattr(getattr(model, "model", None), "device", None)
            if device in ("cpu", "cuda"):
                on_device(device, "recovery" if recovery else "fast" if fast else "standard")
        except Exception as exc:
            print("ASR status", type(exc).__name__)
    options = {"beam_size":5}
    if fast:
        options.update(beam_size=1,best_of=1,temperature=0.0,condition_on_previous_text=False)
    elif recovery:
        options["vad_parameters"] = {"threshold":0.35}
    if any(p.get("ui_active_labels") for p in evidence or []):
        options["word_timestamps"] = True
    segments, recordings = [], []
    gaps = list(gaps or [])
    for part, (audio_path,offset) in enumerate(parts):
        path = Path(audio_path)
        turns = []
        if pipeline:
            for turn,speaker in pipeline(str(path)).speaker_diarization:
                turns.append((turn.start,turn.end,f"Часть {part+1}, голос {speaker}"))
        try:
            raw,info = model.transcribe(str(path),language=language,vad_filter=True,**options)
            raw = list(raw)
        except Exception as exc:
            if on_gpu:
                raise _GPUFailure from exc
            if not recovery or len(parts)==1:
                raise
            # Only skip actual media decode errors. Model/configuration failures should retry the entire job.
            if not (isinstance(exc,EOFError) or type(exc).__module__.startswith("av.")
                    or isinstance(exc,IndexError) and "stream" in str(exc).lower()):
                raise
            next_offset = parts[part+1][1] if part+1 < len(parts) else offset
            gaps.append({"start":offset,"end":next_offset,"duration_unknown":next_offset==offset,
                         "reason":f"Часть {part+1} не удалось декодировать. Файл сохранён."})
            capture_incomplete = True
            continue
        for s in raw:
            if not s.text.strip():
                continue
            cluster = cluster_for(s.start,s.end,turns)
            words = getattr(s,"words",None)
            if words and "".join(w.word for w in words).strip()==s.text.strip() and all(w.end>w.start for w in words):
                group = len(segments)
                for w in words:
                    segments.append(dict(start=round(offset+w.start,3),end=round(offset+w.end,3),
                        text=w.word,speaker=None,speaker_id=cluster,uncertainty=["Имя не подтверждено"],_group=group))
                continue
            segments.append({"start":round(offset+s.start,3),"end":round(offset+s.end,3),
                             "speaker":None,"speaker_id":cluster,
                             "uncertainty":["Имя не подтверждено"],
                             "text":s.text.strip()})
        with path.open("rb") as file:
            digest = hashlib.file_digest(file,"sha256").hexdigest()
        recordings.append({"offset":round(offset,3),"duration":round(info.duration,3),"sha256":digest})
    assign_names(segments,evidence)
    merged = []
    previous = None
    for item in segments:
        group = item.pop("_group",None)
        if group is not None and group==previous and merged[-1]["speaker"]==item["speaker"]:
            merged[-1]["text"] += item["text"]
            merged[-1]["end"] = item["end"]
        else:
            merged.append(item)
        previous = group
    segments = merged
    for item in segments:
        item["text"] = item["text"].strip()
    if not segments:
        raise TranscriptionError("Распознаваемая речь отсутствует. Нужна проверка записи.")
    recorded_until = 0
    for item in recordings:
        offset = item["offset"]
        if offset-recorded_until >= 1 and not any(
                g["start"] <= recorded_until+0.5 and g["end"] >= offset-0.5 for g in gaps):
            gaps.append({"start":recorded_until,"end":offset,"reason":"Аудиоданные отсутствуют"})
        recorded_until = max(recorded_until, round(offset+item["duration"],3))
    if stop_reason in {"capture_interrupted","reconnect_failed","reconnect_exhausted","capture_tail_unconfirmed"}:
        gaps.append({"start":recorded_until,"end":recorded_until,"duration_unknown":True,
                     "reason":"Запись прервана. Окончание встречи могло не сохраниться."})
    gaps.sort(key=lambda gap: gap["start"])
    span = timedelta(seconds=recorded_until)
    inferred_start = started_at is None
    if inferred_start:
        ended_at = ended_at or processing_started
        started_at = datetime.fromisoformat(timestamp(ended_at)) - span
    elif ended_at is None:
        ended_at = datetime.fromisoformat(timestamp(started_at)) + span
    data = {"schema":1,"meeting_id":meeting_id,"project":project,"started_at":timestamp(started_at),
            "ended_at":timestamp(ended_at), "start_estimated":inferred_start,
            "completed_at":timestamp(now()),"participants":[],"participants_verified":False,
            "segments":segments,"gaps":gaps or [],"observations":evidence or [],
            "recordings":recordings,"asr_seconds":round(time.monotonic()-t0,3),
            "language":language,"requires_review":True}
    backend = getattr(model,"model",None)
    data["asr"] = {"device":getattr(backend,"device",None),"compute_type":getattr(backend,"compute_type",None),
                   "profile":"recovery" if recovery else "fast" if fast else "standard","gpu_fallback":fallback}
    if stop_reason:
        data["stop_reason"] = stop_reason
    if capture_incomplete:
        data["capture_incomplete"] = True
    with publish_guard():
        write_result(result_dir,data)
    return data
