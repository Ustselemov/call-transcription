"""Plain-text export of a verified recording. Existing JSON/MD stay unchanged."""
from datetime import datetime, timedelta, timezone
import hashlib
import os
import tempfile

from .queue import timestamp
from .recover_audio import read_verified
from .transcribe import clock, sync_directory


def recording_gaps(data):
    # Waiting for the first connection, silence and an empty room do not
    # demonstrate loss of recorded speech. Keep all observations in JSON/MD.
    first = min(r["offset"] for r in data["recordings"])
    spans = []
    for gap in sorted(data["gaps"],key=lambda g:g["start"]):
        reason = gap["reason"]
        if reason == "Аудиопотоки участников не наблюдались":
            continue
        if (gap["start"]==0 and gap["end"]<=first+0.5
                and reason in {"Вход или восстановление связи","Аудиоданные отсутствуют"}):
            continue
        begin = gap["start"]
        end = None if gap.get("duration_unknown") else gap["end"]
        if spans and spans[-1][1] is not None and begin <= spans[-1][1]:
            begin,previous_end = spans.pop()
            end = max(previous_end,end) if end is not None else None
        spans.append((begin,end))
    return spans


def prepare(directory, job):
    try:
        data, _ = read_verified(directory, job)
        start = datetime.fromisoformat(timestamp(data["started_at"])).astimezone(timezone(timedelta(hours=3)))
        lines = [f"Расшифровка встречи {start:%d.%m.%Y %H:%M:%S} МСК (UTC+3)"]
        lines.append("")
        gaps = recording_gaps(data)
        events = []
        for begin,end in gaps:
            stamp = clock(begin) if end is None else f"{clock(begin)}–{clock(end)}"
            events.append((begin,f"[{stamp}] [Пропуск записи]"))
        for s in data["segments"]:
            speaker = s.get("speaker")
            if not speaker:
                label = "Спикер неизвестен"
            else:
                uncertain = "≈ " if s.get("speaker_source") == "telemost" else ""
                label = f"Спикер {uncertain}«{speaker}»"
            events.append((s['start'], f"[{clock(s['start'])}–{clock(s['end'])}] [{label}] {s['text']}"))
        lines.extend(line for _,line in sorted(events,key=lambda item:item[0]))
        content = ("\n".join(lines) + "\n").encode("utf-8")
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, FileNotFoundError) as exc:
        raise ValueError("Расшифровка пуста или повреждена. Повтори распознавание командой /retry.") from exc
    path = directory / "transcript.txt"
    if not path.exists() or path.read_bytes() != content:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
        sync_directory(directory)
    filename = f"Расшифровка_{start:%Y-%m-%d_%H-%M-%S}_МСК.txt"
    return path, filename, hashlib.sha256(content).hexdigest(), bool(gaps)
