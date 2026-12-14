"""Repeat local recognition of a retained failed recording, without rejoining the call."""
import argparse
import json
import math
import os
import re
import sqlite3
import tempfile
import traceback
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

from . import queue
from .transcribe import markdown, transcribe


def retained_parts(folder):
    files = sorted(path for path in folder.glob("part-*.webm")
                   if re.fullmatch(r"part-\d{2,}\.webm", path.name) and path.stat().st_size)
    if not files:
        raise FileNotFoundError("Для этой встречи не найдено сохранённое аудио.")
    ended = datetime.fromtimestamp(files[-1].stat().st_mtime, timezone.utc)
    if len(files) == 1:
        return [(files[0], 0)], ended, []

    # Older workers retained files but not their in-memory monotonic clock or speaker observations.
    # Estimate reconnect gaps from the final chunk write and the actual decoded media duration.
    import av
    parts, gaps = [], []
    first_start = previous_end = None
    for path in files:
        try:
            with av.open(str(path)) as media:
                duration = sum(frame.samples/frame.sample_rate for frame in media.decode(audio=0))
        except (ValueError, EOFError, IndexError):
            duration = 0  # Keep the part. Recognition will test it and label any unrecoverable gap.
        end = path.stat().st_mtime
        start = end - duration
        if first_start is None:
            first_start = start
        offset = max(start - first_start, previous_end or 0)
        if previous_end is not None and offset > previous_end:
            gaps.append({"start":previous_end, "end":offset, "reason":"Оценка перерыва по времени сохранения частей."})
        parts.append((path, offset))
        previous_end = offset + duration
    return parts, ended, gaps


def read_verified(out, job, *, raw_json=None):
    body = json.loads((out/"transcript.json").read_text(encoding="utf-8") if raw_json is None else raw_json.decode("utf-8"))
    text = (out/"transcript.md").read_text(encoding="utf-8")
    if (not isinstance(body,dict) or body.get("meeting_id") != job["id"] or body.get("project") != job["project"]
            or not body.get("segments") or not body.get("recordings")
            or any(not re.fullmatch(r"[a-f0-9]{64}",r["sha256"]) or not math.isfinite(r["offset"])
                   or r["offset"] < 0 or not math.isfinite(r["duration"]) or r["duration"] < 0
                   for r in body["recordings"])
            or any(not s["text"].strip() or not (math.isfinite(s["end"]) and 0 <= s["start"] <= s["end"])
                   for s in body["segments"])
            or text != markdown(body)):
        raise ValueError("Не удалось проверить сохранённые результаты.")
    return body, text


def verified(out, job):
    body, _ = read_verified(out, job)
    words = " ".join(re.findall(r"[а-яё0-9]+", " ".join(s["text"] for s in body["segments"]).lower()))
    phrase = re.search(r"\b(?:раз|один|1) (?:два|2) (?:три|3) проверка записи\b", words)
    return {"segment_count":len(body["segments"]), "recognized_test_phrase":bool(phrase)}


def save_capture(work, parts, start, end, gaps, observations, reason):
    save_receipt(work/"capture-complete.json", {
        "started_at":queue.timestamp(start), "ended_at":queue.timestamp(end),
        "parts":{Path(path).name:offset for path,offset in parts}, "gaps":gaps,
        "observations":observations, "stop_reason":reason,
    })


def recognize_saved(base, job, receipt, *, require_lease=False):
    work = base/"audio"/job["id"]
    work.mkdir(parents=True,exist_ok=True)
    # Serializes the worker, the operator CLI and crash retries for this recording only.
    with closing(sqlite3.connect(work/"recognition.lock.sqlite3", timeout=5)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        return _recognize_saved(base,job,receipt,require_lease)


def _recognize_saved(base, job, receipt, require_lease):
    from .audio_backup import restore_audio
    work = base/"audio"/job["id"]
    out = base/"results"/job["id"]
    if queue.valid_result(out,job):
        return verified(out,job)
    receipt["stage"] = "read_audio"
    restore_audio(work)
    files = sorted(p for p in work.glob("part-*.webm")
                   if re.fullmatch(r"part-\d{2,}\.webm",p.name) and p.stat().st_size)
    if not files:
        raise FileNotFoundError("Не найдено сохранённое аудио этой встречи.")
    meta = {}
    for name in ("capture-complete.json","capture-start.json"):
        try:
            data = json.loads((work/name).read_text(encoding="utf-8"))
            start = queue.timestamp(data["started_at"])
            offsets = [data["parts"][path.name] for path in files]
            if not all(math.isfinite(x) and x >= 0 for x in offsets) or offsets != sorted(offsets):
                raise ValueError
            meta = data
            break
        except (ValueError,TypeError,KeyError,OSError):
            continue
    if meta:
        if not meta.get("ended_at"):
            events = work/"capture-events.jsonl"
            if events.is_file():
                with events.open("rb") as stream:
                    for line in stream:
                        try:
                            event = json.loads(line)
                            for key in ("observations","gaps"):
                                meta.setdefault(key,[]).extend(event[key])
                        except (ValueError,TypeError,KeyError):
                            break
        ended = meta.get("ended_at") or datetime.fromtimestamp(files[-1].stat().st_mtime, timezone.utc)
        parts = list(zip(files, offsets))
        gaps = list(meta.get("gaps",[]))
        missing = set(meta["parts"]) - {p.name for p in files}
        for name in sorted(missing):
            position = meta["parts"][name]
            gaps.append({"start":position,"end":position,"duration_unknown":True,
                         "reason":f"Нет аудиоданных для файла {name}."})
    else:
        parts,ended,gaps = retained_parts(work)
        start = None
        missing = set()
    @contextmanager
    def publish_guard():
        with queue.db(base.parent) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT status,owner,lease FROM jobs WHERE id=?", (job["id"],)).fetchone()
            if require_lease:
                permitted = (current and current["status"]=="running" and current["owner"]==job["owner"]
                             and current["lease"] and current["lease"]>queue.timestamp(queue.now()))
            else:
                permitted = current and current["status"] in {"retrying","failed"}
            if not permitted:
                raise ValueError("Право обработки изменилось. Файлы встречи сохранены.")
            if out.exists():
                out.rename(out.with_name(f".damaged-{job['id']}-{uuid.uuid4().hex}"))
            yield
    receipt["stage"] = "transcribe"
    from . import timings
    try:
        timings.initialize(base)
    except Exception as exc:
        print("timing history", type(exc).__name__)
    began = time.monotonic()
    result = transcribe(parts, project=job["project"], meeting_id=job["id"], started_at=start, ended_at=ended,
               result_dir=out, gaps=gaps,evidence=meta.get("observations"),
               stop_reason=meta.get("stop_reason") if meta.get("ended_at") else "capture_interrupted",
               capture_incomplete=bool(missing) or not meta.get("ended_at") or meta.get("stop_reason") in {
                    "reconnect_failed","reconnect_exhausted","guest_left","time_limit","capture_tail_unconfirmed",
                    "audio_activity_unconfirmed_300s"},
               recovery=job["status"] in {"retrying","failed"},publish_guard=publish_guard,gpu_lock_dir=base,
               on_device=(lambda device,profile: queue.report_asr(base.parent,job,device,profile))
                         if require_lease else None)
    receipt["stage"] = "verify_transcript"
    summary = verified(out,job)
    try:
        timings.record(base, result, time.monotonic()-began)
    except Exception as exc:
        print("timing sample", type(exc).__name__)
    return summary


def recover(data, project, actor, job_id, receipt):
    base = queue.directory(data)
    receipt["stage"] = "select_recording"
    if not (base/"jobs.sqlite3").is_file():
        raise FileNotFoundError("База встреч недоступна.")
    # Dedicated transaction serializes recovery processes without locking the live jobs queue during ASR.
    with closing(sqlite3.connect(base/"audio-recovery-lock.sqlite3", timeout=5)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with queue.db(data) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS audio_recoveries(
                job TEXT PRIMARY KEY, failed_at TEXT NOT NULL)""")
            job = conn.execute("""SELECT j.*, r.job AS recovered FROM jobs j LEFT JOIN audio_recoveries r ON j.id=r.job
                WHERE j.project=? AND j.actor=? AND (? IS NULL OR j.id=?) AND j.status IN ('failed','done','retrying')
                ORDER BY COALESCE(r.failed_at,j.finished) DESC,j.id DESC LIMIT 1""",
                (project, actor, job_id, job_id)).fetchone()
        if job is None or not re.fullmatch(r"[a-f0-9]{32}", job["id"]):
            raise ValueError("Подходящая запись для этого организатора и проекта не найдена.")
        out = base/"results"/job["id"]
        receipt["meeting_id"] = job["id"]
        if job["status"] == "done":
            receipt["stage"] = "verify_transcript"
            if not queue.valid_result(out,job) and not queue.has_audio(base/"audio"/job["id"]):
                raise ValueError("Нет проверенного текста или исходной записи.")
            if not queue.valid_result(out,job):
                raise ValueError("Сохранённый результат повреждён. Рабочий процесс восстановит его при запуске.")
            receipt.update(verified(out, job), result="already_done")
            return
        summary = recognize_saved(base,job,receipt)
        receipt["stage"] = "publish_status"
        with queue.completion_db(data) as (conn, ready):
            changed = conn.execute("""UPDATE jobs SET status='done',error=NULL,lease=NULL,finished=?
                WHERE id=? AND project=? AND actor=? AND status IN ('failed','retrying') AND error IS ?""",
                (queue.timestamp(queue.now()), job["id"], project, actor, job["error"]))
            if changed.rowcount != 1:
                raise ValueError("Состояние встречи изменилось во время распознавания.")
            conn.execute("INSERT OR REPLACE INTO audio_recoveries(job,failed_at) VALUES(?,?)",
                         (job["id"],job["finished"] or queue.timestamp(queue.now())))
            ready.add(job["id"])
        receipt.update(summary, result="done")


def save_receipt(path, receipt):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as file:
        tmp = Path(file.name)
    try:
        with tmp.open("w",encoding="utf-8",newline="\n") as file:
            json.dump(receipt,file,ensure_ascii=False,indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def describe_failure(exc):
    packages = ("faster-whisper", "ctranslate2", "av", "numpy", "onnxruntime", "huggingface-hub", "tokenizers")
    modules = {name.replace("-", "_") for name in packages} | {"meeting_bot"}
    frames = []
    for frame, lineno in traceback.walk_tb(exc.__traceback__):
        module = frame.f_globals.get("__name__", "")
        if module == "__main__":
            module = getattr(frame.f_globals.get("__spec__"), "name", "")
        function = frame.f_code.co_name
        if (module.partition(".")[0] in modules and re.fullmatch(r"[a-zA-Z0-9_.]+", module)
                and re.fullmatch(r"[a-zA-Z0-9_]+|<(?:module|genexpr|listcomp|dictcomp)>", function)):
            frames.append({"module": module, "function": function, "line": lineno})
    versions = {}
    for package in packages:
        try:
            version = metadata.version(package)
        except metadata.PackageNotFoundError:
            continue
        if re.fullmatch(r"[0-9A-Za-z.+_-]{1,60}", version):
            versions[package] = version
    details = {"error_type": type(exc).__name__, "trace": frames[-8:], "versions": versions}
    if isinstance(exc, TypeError):
        # Native bindings often append all invocation arguments including arrays and local paths.
        message = str(exc).partition("\n")[0].lower()
        patterns = (
            ("unexpected keyword argument", "unexpected_keyword"),
            ("incompatible constructor arguments", "incompatible_constructor"),
            ("incompatible function arguments", "incompatible_arguments"),
            ("unsupported operand type", "unsupported_operands"),
            ("not subscriptable", "not_subscriptable"),
            ("not iterable", "not_iterable"),
        )
        details["cause"] = next((code for pattern, code in patterns if pattern in message), "type_mismatch")
    return details


def main():
    parser = argparse.ArgumentParser(description="Распознать сохранённую запись без повторного подключения.")
    parser.add_argument("--data", default="/data", type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--job")
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--run-id", help="Идентификатор вызова мастера восстановления")
    args = parser.parse_args()
    receipt = {"result":"error", "stage":"select_recording", "segment_count":None, "recognized_test_phrase":None}
    if args.run_id:
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", args.run_id):
            parser.error("Некорректный идентификатор запуска")
        receipt["run_id"] = args.run_id
    try:
        recover(args.data, args.project, args.actor, args.job, receipt)
    except Exception as exc:
        receipt.update(describe_failure(exc))
        if isinstance(exc, ValueError) and str(exc) == "Распознаваемая речь отсутствует. Нужна проверка записи.":
            receipt["cause"] = "no_recognizable_speech"
            print("В аудиофайле не удалось распознать речь. Исходная запись оставлена для проверки.")
        elif receipt["stage"] == "read_audio" and isinstance(exc, FileNotFoundError):
            receipt["cause"] = "audio_missing"
            print("Сохранённые аудиофайлы этой встречи не найдены.")
        else:
            print(f"Не удалось восстановить запись. Этап {receipt['stage']}, ошибка {receipt['error_type']}.")
            if receipt["trace"]:
                site = receipt["trace"][-1]
                print(f"Место ошибки: {site['module']}.{site['function']}, строка {site['line']}.")
            if receipt.get("cause"):
                print("Уточнение:", receipt["cause"])
    else:
        print(f"Текст сохранён. Сегментов: {receipt['segment_count']}.")
    receipt["at_utc"] = queue.timestamp(queue.now())
    if args.receipt:
        save_receipt(args.receipt, receipt)
    return int(receipt["result"] == "error")


if __name__ == "__main__":
    raise SystemExit(main())
