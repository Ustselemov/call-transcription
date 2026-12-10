import argparse
import importlib.util
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from contextlib import closing

from . import queue
from .calendar import import_calendar
from .recover_audio import recognize_saved, save_capture
from .telemost import MeetingError
from .record_process import record_bounded as record
from .transcribe import TranscriptionError, prepare_model, transcribe


def result_signature(out):
    signature = []
    for name in ("transcript.json","transcript.md"):
        try:
            stat = (out/name).stat()
        except FileNotFoundError:
            return None
        signature.append((stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns))
    return tuple(signature)


def audit_saved_recordings(data_root, verified=None):
    """Reconcile stopped recordings; cheaply restat previously validated transcript pairs."""
    from .audio_backup import restore_audio, AudioConflict
    verified = {} if verified is None else verified
    base = queue.directory(data_root)
    with queue.db(data_root) as conn:
        rows = conn.execute("""SELECT j.*, r.job AS attempted FROM jobs j LEFT JOIN recognition_retries r ON r.job=j.id
            WHERE j.status IN ('done','failed')""").fetchall()
    for row in rows:
        work = base/"audio"/row["id"]
        if (work/"audio-backup-error").exists():
            try:
                # This also serializes maintenance across worker processes and operator recovery.
                with closing(sqlite3.connect(work/"recognition.lock.sqlite3",timeout=0)) as lock:
                    lock.execute("BEGIN IMMEDIATE")
                    restore_audio(work)
            except (OSError, sqlite3.Error, AudioConflict) as exc:
                print(f"Копия записи требует проверки: {type(exc).__name__}.",flush=True)
        if row["status"] == "failed" and row["attempted"]:
            continue
        if row["status"] == "done":
            out = base/"results"/row["id"]
            signature = result_signature(out)
            if signature and (verified.get(row["id"]) == signature or queue.valid_result(out,row)):
                verified[row["id"]] = signature
                continue
        verified.pop(row["id"],None)
        recoverable = queue.retained_audio(work)
        if not recoverable and row["status"]=="failed":
            continue
        with queue.db(data_root) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT status,finished FROM jobs WHERE id=?", (row["id"],)).fetchone()
            if not current or (current["status"],current["finished"]) != (row["status"],row["finished"]):
                continue
            if row["status"] == "done":
                # A previously successful transcript was damaged. Its old retry
                # count must not block repair, even if the audio returns later.
                conn.execute("DELETE FROM recognition_retries WHERE job=?", (row["id"],))
            if recoverable:
                queue.schedule_recovery(conn,row["id"],"Восстановление расшифровки по сохранённой записи.",queue.now())
            elif row["status"] == "done":
                conn.execute("UPDATE jobs SET status='failed',error=? WHERE id=?",
                             ("Расшифровка повреждена. Сохранённое аудио не найдено.",row["id"]))


def maintain_recordings(data_root):
    verified = {}
    while True:
        try:
            audit_saved_recordings(data_root,verified)
        except (OSError,sqlite3.Error) as exc:
            print(f"Проверка записей прервана: {type(exc).__name__}. Проверка повторится.",flush=True)
        time.sleep(300)


def worker(data_root, once):
    maximum = max(1,min(4,int(os.environ.get("CALLREC_MEETING_PARALLEL","1"))))
    health = queue.directory(data_root)/"worker-health"
    health.parent.mkdir(parents=True,exist_ok=True)
    health.touch()
    if once:
        audit_saved_recordings(data_root)
    else:
        # A long backup copy must never block the browser worker from joining an invitation.
        threading.Thread(target=maintain_recordings,args=(data_root,),daemon=True).start()
    # Новые заявки принимаются отдельными рабочими процессами с общим лимитом SQLite.
    while True:
        health.touch()
        job = queue.claim(data_root,maximum)
        if not job:
            if once:
                return
            time.sleep(2)
            continue
        stop, lost_lease = threading.Event(),threading.Event()
        def renew():
            while not stop.wait(25):
                health.touch()
                if not queue.heartbeat(data_root,job):
                    lost_lease.set()
                    return
        lease = threading.Thread(target=renew,daemon=True)
        lease.start()
        base = queue.directory(data_root)
        out = base/"results"/job["id"]
        work = base/"audio"/job["id"]
        try:
            if (job["status"] != "retrying" and not out.exists() and not queue.retained_audio(work)):
                stop_file = base/(job["id"]+".stop")
                try:
                    parts,start,gaps,observations,reason = record(job,work,lambda: stop_file.exists() or lost_lease.is_set())
                finally:
                    queue.room_departed(data_root, job)
                if lost_lease.is_set():
                    raise MeetingError("Работник потерял право обработки встречи. Запись остановлена.")
                save_capture(work,parts,start,queue.now(),gaps,observations,reason)
            if queue.verified_empty(work):
                queue.finish(data_root,job,empty=True)
            else:
                recognize_saved(base,job,{},require_lease=True)
                queue.finish(data_root,job)
        except Exception as exc:
            if isinstance(exc, (MeetingError, TranscriptionError)):
                reason = str(exc)
            elif isinstance(exc, ModuleNotFoundError):
                reason = f"Отсутствует модуль {exc.name}. Проверьте зависимости."
            else:
                reason = f"Ошибка обработки {type(exc).__name__}."
            retained = queue.retained_audio(work)
            if not retained:
                reason += " Сохранённая запись пока не найдена."
            queue.finish(data_root,job,reason,retry_audio=retained)
            print(reason,flush=True)
        finally:
            stop.set()
            lease.join(timeout=2)
        if once:
            return


def status():
    print("Распознавание Faster-Whisper", "доступно" if importlib.util.find_spec("faster_whisper") else "требует установки")
    print("Браузерный модуль Playwright", "доступен" if importlib.util.find_spec("playwright") else "требует установки")


def main():
    ap = argparse.ArgumentParser(description="Сбор и транскрибация тестовых встреч CALLREC")
    sub = ap.add_subparsers(dest="cmd",required=True)
    w = sub.add_parser("worker",help="Обработать очередь")
    w.add_argument("--data",default="data")
    w.add_argument("--once",action="store_true")
    p = sub.add_parser("transcribe",help="Распознать локальный аудиофайл")
    p.add_argument("audio",type=Path)
    p.add_argument("--project",required=True)
    p.add_argument("--start",help="Дата начала в ISO 8601 с часовым поясом")
    p.add_argument("--output",type=Path,required=True,help="Новый каталог результата")
    p.add_argument("--id",default=None)
    c = sub.add_parser("calendar",help="Загрузить отдельные события тестового календаря")
    c.add_argument("ics",type=Path)
    c.add_argument("--data",default="data")
    c.add_argument("--project",required=True)
    c.add_argument("--actor",required=True)
    c.add_argument("--notified",action="store_true",help="Участники заранее уведомлены")
    prepare = sub.add_parser("prepare-model",help="Подготовить модель и проверить распознавание WebM")
    prepare.add_argument("--receipt", type=Path)
    sub.add_parser("status",help="Проверить установленные модули")
    h = sub.add_parser("health",help="Проверить активность рабочего процесса")
    h.add_argument("--data",default="data")
    args = ap.parse_args()
    if args.cmd == "worker":
        worker(args.data,args.once)
    elif args.cmd == "transcribe":
        result = transcribe([(args.audio,0)],project=args.project,meeting_id=args.id or uuid.uuid4().hex,
                            started_at=args.start,result_dir=args.output)
        print(f"Сегментов {len(result['segments'])}, обработка {result['asr_seconds']} с. Файлы в {args.output}")
    elif args.cmd == "prepare-model":
        from .check_asr import check_asr
        from .recover_audio import describe_failure, save_receipt
        receipt = {"stage":"prepare_model", "result":"error"}
        try:
            print(prepare_model())
            receipt["stage"] = "recognize_control_audio"
            check_asr()
            receipt["result"] = "ok"
        except Exception as exc:
            receipt.update(describe_failure(exc))
            raise
        finally:
            if args.receipt:
                receipt["at_utc"] = queue.timestamp(queue.now())
                save_receipt(args.receipt, receipt)
    elif args.cmd == "calendar":
        print("Запланировано встреч:",len(import_calendar(args.data,args.ics,project=args.project,actor=args.actor,notified=args.notified)))
    elif args.cmd == "health":
        path = queue.directory(args.data)/"worker-health"
        raise SystemExit(0 if path.is_file() and time.time()-path.stat().st_mtime<90 else 1)
    else:
        status()


if __name__ == "__main__":
    main()
