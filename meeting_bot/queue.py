"""Очередь доверенных заявок. Права actor/project проверяет вызывающий сервис."""

import hashlib
import json
import os
import re
import socket
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


def now():
    return datetime.now(timezone.utc)


def timestamp(date):
    if isinstance(date, str):
        date = datetime.fromisoformat(date.replace("Z", "+00:00"))
    if not isinstance(date, datetime) or date.tzinfo is None or date.utcoffset() is None:
        raise ValueError("Укажите дату и время с часовым поясом.")
    return date.astimezone(timezone.utc).isoformat()


def meeting_url(value):
    if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise ValueError("Нужна прямая HTTPS-ссылка Телемоста вида https://telemost.yandex.ru/j/123456789.")
    url = urlsplit(value)
    hosts = {"telemost.yandex.ru", "telemost.yandex.com", "telemost.360.yandex.ru"}
    if (url.scheme != "https" or url.netloc.lower().removesuffix(":443") not in hosts
            or not re.fullmatch(r"/j/[0-9]{6,32}/?", url.path)):
        raise ValueError("Нужна прямая HTTPS-ссылка Телемоста вида https://telemost.yandex.ru/j/123456789.")
    return "https://telemost.yandex.ru" + url.path.rstrip("/")


def directory(data_root):
    return Path(data_root) / "meetings"


def notify_transcript_ready(data_root):
    """Wake the local importer. The committed job remains available after a missed wake."""
    if os.name != "posix":
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(b"ready", str(directory(data_root)/"transcript-ready.sock"))
    except OSError:
        # A stopped importer or a full receive queue is covered by its reconciliation.
        pass


def has_audio(work):
    return any(p.is_file() and not p.is_symlink() and p.stat().st_size > 0
               for p in work.glob("part-*.webm") if re.fullmatch(r"part-\d{2,}\.webm",p.name))


def retained_audio(work):
    if has_audio(work):
        return True
    mirror = os.environ.get("CALLREC_MEETING_AUDIO_BACKUP")
    return bool(mirror and has_audio(Path(mirror)/work.name))


def _capture_field(work, name, key):
    try:
        value = json.loads((work / name).read_text(encoding="utf-8"))
        return value.get(key) if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def verified_empty(work):
    return (_capture_field(work,"capture-complete.json","stop_reason") == "empty_room_verified"
            and _capture_field(work,"capture-start.json","joined_confirmed") is True)


def valid_result(out, job):
    from .recover_audio import read_verified
    try:
        read_verified(out, job)
        return True
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return False


RETRY_DELAYS = (15, 60, 300)


def schedule_recovery(conn, job_id, error, current):
    prev = conn.execute("SELECT attempts FROM recognition_retries WHERE job=?", (job_id,)).fetchone()
    attempts = prev["attempts"] if prev else 0
    state = "failed"
    if attempts < len(RETRY_DELAYS):
        state = "retrying"
        due = timestamp(current + timedelta(seconds=RETRY_DELAYS[attempts]))
        conn.execute("""INSERT INTO recognition_retries(job,attempts,retry_at) VALUES(?,0,?)
                        ON CONFLICT(job) DO UPDATE SET retry_at=excluded.retry_at""", (job_id,due))
    conn.execute("UPDATE jobs SET status=?,error=?,lease=NULL,owner=NULL,finished=? WHERE id=?",
                 (state,error,timestamp(current) if state=="failed" else None,job_id))


@contextmanager
def db(data_root):
    base = directory(data_root)
    base.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(base / "jobs.sqlite3", timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, actor TEXT NOT NULL, project TEXT NOT NULL,
            url TEXT NOT NULL, due TEXT NOT NULL, status TEXT NOT NULL,
            lease TEXT, owner TEXT, error TEXT, finished TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS recognition_retries(
            job TEXT PRIMARY KEY, attempts INTEGER NOT NULL, retry_at TEXT NOT NULL)""")
        conn.execute("CREATE TABLE IF NOT EXISTS meeting_repeats(event TEXT PRIMARY KEY, job TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS meeting_creators(job TEXT PRIMARY KEY, telegram_uid INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS scheduled_invites(event TEXT PRIMARY KEY, due TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS presence_subscriptions(
            id TEXT PRIMARY KEY, job TEXT NOT NULL, project TEXT NOT NULL, actor TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS presence_job ON presence_subscriptions(job, project, actor)")
        conn.execute("CREATE TABLE IF NOT EXISTS room_departures(job TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS active_asr(job PRIMARY KEY,owner,device,profile)")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def completion_db(data_root):
    """Coalesce completed jobs into a single wake after a successful transaction."""
    ready = set()
    with db(data_root) as conn:
        yield conn, ready
    if ready:
        notify_transcript_ready(data_root)


def _released(base, conn, job_id):
    return (conn.execute("SELECT 1 FROM room_departures WHERE job=? UNION ALL "
                         "SELECT 1 FROM recognition_retries WHERE job=?", (job_id, job_id)).fetchone()
            or (base / "audio" / job_id / "capture-complete.json").is_file())


def _invitee(conn, active, project, actor, handle):
    prior = conn.execute("SELECT id FROM presence_subscriptions WHERE job=? AND project=? AND actor=? LIMIT 1",
                         (active["id"], project, actor)).fetchone()
    if prior:
        return prior["id"]
    conn.execute("INSERT INTO presence_subscriptions VALUES(?,?,?,?)", (handle,active["id"],project,actor))
    return handle


def _variants(url):
    canonical = meeting_url(url)
    return canonical, canonical.replace("telemost.yandex.ru", "telemost.yandex.com")


def _adopt_due(conn, base, job, current):
    """Keep calendars and pre-upgrade queued invitations scoped even if they fell due mid-call."""
    if (base / (job["id"]+".stop")).exists() or _released(base, conn, job["id"]):
        return
    for other in conn.execute("""SELECT id,project,actor FROM jobs WHERE url IN (?,?)
            AND status='queued' AND due<=? AND id!=?""", (*_variants(job["url"]), current, job["id"])).fetchall():
        conn.execute("UPDATE presence_subscriptions SET job=? WHERE job=?", (job["id"], other["id"]))
        conn.execute("INSERT INTO presence_subscriptions VALUES(?,?,?,?)",
                     (other["id"], job["id"], other["project"], other["actor"]))
        conn.execute("UPDATE jobs SET status='coalesced' WHERE id=?", (other["id"],))


def room_departed(data_root, job):
    with db(data_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        held = conn.execute("SELECT * FROM jobs WHERE id=? AND owner=? AND status='running'",
                            (job["id"], job["owner"])).fetchone()
        if held:
            _adopt_due(conn, directory(data_root), held, timestamp(now()))
            conn.execute("INSERT OR IGNORE INTO room_departures VALUES(?)", (job["id"],))


def enqueue(data_root, *, project, actor, url, notified=None, start_at=None, event_id=None, creator_uid=None):
    if (start_at is not None or notified is not None) and notified is not True:
        raise ValueError("Для тестовой записи организатор должен заранее уведомить участников.")
    if not all(isinstance(s, str) and 0 < len(s.strip()) <= 200 for s in (project, actor)):
        raise ValueError("Нужны внутренние идентификаторы проекта и сотрудника.")
    url = meeting_url(url)
    due = timestamp(start_at or now())
    # При повторной доставке события вызывающий сервис передаёт стабильный event_id.
    key = json.dumps([project, actor, str(event_id or uuid.uuid4())], ensure_ascii=False)
    job = hashlib.sha256(key.encode()).hexdigest()[:32]
    base = directory(data_root)
    with db(data_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        repeat = conn.execute("SELECT job FROM meeting_repeats WHERE event=?", (job,)).fetchone()
        handle = repeat["job"] if repeat else job
        existing = conn.execute("""SELECT url,due FROM jobs WHERE id=? UNION ALL
            SELECT j.url,j.due FROM presence_subscriptions s JOIN jobs j ON s.job=j.id WHERE s.id=?""",
                                (handle,handle)).fetchone()
        if existing:
            requested = conn.execute("SELECT due FROM scheduled_invites WHERE event=?", (job,)).fetchone()
            if meeting_url(existing["url"]) != url or (start_at and (requested or existing)["due"] != due):
                raise ValueError("Это событие уже зарегистрировано с другой ссылкой или временем.")
            if repeat and handle != job:
                # Old versions returned the owner's job to a repeat in another chat.
                prior = conn.execute("SELECT id FROM jobs WHERE id=? AND status!='coalesced'", (handle,)).fetchone()
                if prior:
                    handle = _invitee(conn, prior, project, actor, job)
                    conn.execute("UPDATE meeting_repeats SET job=? WHERE event=?", (handle,job))
            return handle
        if start_at:
            conn.execute("INSERT INTO scheduled_invites VALUES(?,?)", (job,due))
        current = now()
        lower = due if start_at else timestamp(current - timedelta(minutes=15))
        upper = due if start_at else timestamp(current)
        for active in conn.execute("""SELECT id,actor,project,status FROM jobs WHERE url IN (?,?)
                AND ((status='running' AND lease>? AND ?<=?) OR (status='queued' AND due BETWEEN ? AND ?))
                ORDER BY status DESC, due,id""",
                (*_variants(url), timestamp(current), due, timestamp(current), lower, upper)):
            if active["status"] == "running" and (_released(base,conn,active["id"])
                                                  or (base/(active["id"]+".stop")).exists()):
                continue
            handle = _invitee(conn, active, project, actor, job)
            conn.execute("INSERT INTO meeting_repeats VALUES(?,?)", (job,handle))
            return handle
        conn.execute("INSERT INTO jobs(id,actor,project,url,due,status) VALUES(?,?,?,?,?,'queued')",
                     (job, actor, project, url, due))
        if type(creator_uid) is int and creator_uid > 0:
            conn.execute("INSERT INTO meeting_creators VALUES(?,?)",(job,creator_uid))
    return job


def claim(data_root, maximum=1):
    time = now()
    with completion_db(data_root) as (conn, ready):
        conn.execute("BEGIN IMMEDIATE")
        for stale in conn.execute("SELECT id,project FROM jobs WHERE status='running' AND lease<?",(timestamp(time),)).fetchall():
            work = directory(data_root)/"audio"/stale["id"]
            if verified_empty(work):
                conn.execute("UPDATE jobs SET status='empty',error=NULL,finished=?,lease=NULL WHERE id=?",
                             (timestamp(time),stale["id"]))
                continue
            saved = directory(data_root)/"results"/stale["id"]
            verified = valid_result(saved, stale)
            if not verified and retained_audio(directory(data_root)/"audio"/stale["id"]):
                schedule_recovery(conn,stale["id"],"Обработка прервана. Требуется распознавание сохранённой записи.",time)
                continue
            conn.execute("UPDATE jobs SET status=?,finished=?,error=?,lease=NULL WHERE id=?",
                         ("done" if verified else "failed", timestamp(time), None if verified else
                          "Обработка прервана. Проверьте временное аудио.",stale["id"]))
            if verified:
                ready.add(stale["id"])
        conn.execute("""UPDATE jobs SET status='failed',finished=?,error=?
            WHERE status='queued' AND due<?""", (timestamp(time),"Время подключения истекло.",timestamp(time-timedelta(minutes=15))))
        running = conn.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
        occupied = set()
        base = directory(data_root)
        for active in running:
            if not _released(base, conn, active["id"]):
                occupied.add(meeting_url(active["url"]))
                _adopt_due(conn, base, active, timestamp(time))
        if len(running) >= maximum:
            return None
        waiting = conn.execute("SELECT * FROM jobs WHERE status='queued' AND due<=? ORDER BY due,id", (timestamp(time),))
        item = next((row for row in waiting if meeting_url(row["url"]) not in occupied), None)
        if item is None:
            item = conn.execute("""SELECT j.* FROM jobs j JOIN recognition_retries r ON r.job=j.id
                WHERE j.status='retrying' AND r.retry_at<=? ORDER BY r.retry_at,j.id LIMIT 1""",(timestamp(time),)).fetchone()
        if item is None:
            return None
        if item["status"] == "retrying":
            conn.execute("UPDATE recognition_retries SET attempts=attempts+1 WHERE job=?", (item["id"],))
        else:
            _adopt_due(conn, base, item, timestamp(time))
        owner = str(uuid.uuid4())
        conn.execute("UPDATE jobs SET status='running',owner=?,lease=? WHERE id=?",
                     (owner,timestamp(time + timedelta(minutes=5)),item["id"]))
        return dict(item) | {"owner": owner}


def heartbeat(data_root, job):
    with db(data_root) as conn:
        cur = conn.execute("UPDATE jobs SET lease=? WHERE id=? AND owner=? AND status='running'",
                           (timestamp(now() + timedelta(minutes=5)),job["id"],job["owner"]))
        if cur.rowcount and job.get("url"):
            _adopt_due(conn,directory(data_root),job,timestamp(now()))
        return cur.rowcount == 1


def finish(data_root, job, error=None, *, retry_audio=False, empty=False):
    if empty and (error or not verified_empty(directory(data_root)/"audio"/job["id"])):
        raise ValueError("Для пустой встречи нужны подтверждённый вход и завершённая проверка записи.")
    with db(data_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if error and retry_audio:
            if conn.execute("SELECT 1 FROM jobs WHERE id=? AND owner=? AND status='running'",
                            (job["id"],job["owner"])).fetchone():
                schedule_recovery(conn, job["id"], error, now())
            return
        changed = conn.execute("""UPDATE jobs SET status=?,error=?,finished=?,lease=NULL
            WHERE id=? AND owner=? AND status='running'""",
            ("failed" if error else "empty" if empty else "done", error, timestamp(now()), job["id"],job["owner"]))
        completed_now = changed.rowcount and not error and not empty
    if completed_now and valid_result(directory(data_root)/"results"/job["id"], job):
        notify_transcript_ready(data_root)


def completed(data_root,skip_ids=()):
    from .recover_audio import read_verified
    skip = set(skip_ids)
    with db(data_root) as conn:
        rows = list(conn.execute("""SELECT id,actor,project,finished,telegram_uid FROM jobs
            LEFT JOIN meeting_creators ON job=id WHERE status='done' ORDER BY finished,id"""))
    for row in rows:
        if row["id"] in skip:
            continue
        base = directory(data_root)/"results"/row["id"]
        item = {"id":row["id"], "actor": row["actor"], "project": row["project"]}
        if row["telegram_uid"] is not None:
            item["creator_uid"] = row["telegram_uid"]
        try:
            meta, text = read_verified(base, row)
            # Only portable fields produced by transcribe(); no local job URL or storage paths.
            portable = {key:meta[key] for key in ("schema","meeting_id","project","started_at","ended_at",
                        "start_estimated","completed_at","participants","participants_verified","segments",
                        "gaps","observations","recordings","asr_seconds","language","requires_review","stop_reason","capture_incomplete") if key in meta}
            item.update(text=text, transcript=portable, started_at=timestamp(meta["started_at"]), ended_at=meta.get("ended_at"),
                        transcript_at=timestamp(meta["completed_at"]), completed_at=row["finished"])
        except (OSError,ValueError,TypeError,KeyError,IndexError,AttributeError,OverflowError):
            item["read_error"] = True
        yield item


def _own(conn, job_id, project, actor):
    row = conn.execute("""SELECT id,project,actor,url,status,error,due,finished FROM jobs
        WHERE id=? AND project=? AND actor=? AND status!='coalesced'""",(job_id,project,actor)).fetchone()
    if row is None:
        raise PermissionError("Встреча недоступна.")
    return dict(row)


def _presence(base, row):
    work = base / "audio" / row["id"]
    joined = _capture_field(work,"capture-start.json","joined_confirmed") is True
    state = row["status"]
    if state == "retrying" or (state == "running" and (row["departed"] or (work/"capture-complete.json").is_file())):
        state = "done" if joined else "failed"
    elif state == "queued" and row["due"] < timestamp(now() - timedelta(minutes=15)):
        state = "failed"
    elif state == "running" and row["lease"] and row["lease"] < timestamp(now()):
        state = "done" if joined else "failed"
    return {"status":state, "joined_confirmed":joined}


_SIGNAL = """SELECT j.id,j.status,j.due,j.lease,COALESCE(d.job,r.job) AS departed FROM jobs j
             LEFT JOIN room_departures d ON d.job=j.id LEFT JOIN recognition_retries r ON r.job=j.id """


def invite_signal(data_root, job_id, project):
    """Local chat provenance is checked by the Telegram caller. Never return meeting content."""
    base = directory(data_root)
    path = base / "jobs.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        if conn.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                           AND name IN ('presence_subscriptions','room_departures')""").fetchone()[0] != 2:
            return None
        row = conn.execute(_SIGNAL + """WHERE j.id=? AND j.project=? AND j.status!='coalesced' UNION ALL """
                          + _SIGNAL + """JOIN presence_subscriptions s ON s.job=j.id WHERE s.id=? AND s.project=?""",
                          (job_id,project,job_id,project)).fetchone()
        return _presence(base, row) if row else None


def report_asr(data_root, job, device, profile):
    with db(data_root) as conn:
        conn.execute("""INSERT OR REPLACE INTO active_asr
            SELECT id,owner,?,? FROM jobs WHERE id=? AND owner=? AND status='running'""",
            (device, profile, job["id"], job["owner"]))


def status(data_root, job_id, project, actor):
    with db(data_root) as conn:
        time = now()
        subscription = conn.execute(_SIGNAL + """JOIN presence_subscriptions s ON s.job=j.id
                WHERE s.id=? AND s.project=? AND s.actor=?""", (job_id,project,actor)).fetchone()
        if subscription:
            return {"id":job_id,"project":project,"actor":actor,"presence_only":True,
                    **_presence(directory(data_root),subscription)}
        conn.execute("""UPDATE jobs SET status='failed',finished=?,error='Время подключения истекло.'
            WHERE id=? AND project=? AND actor=? AND status='queued' AND due<?""",
            (timestamp(time),job_id,project,actor,timestamp(time-timedelta(minutes=15))))
        job = _own(conn,job_id,project,actor)
        mode = conn.execute("""SELECT device,profile FROM active_asr a JOIN jobs j
            ON a.job=j.id AND a.owner=j.owner WHERE j.id=? AND j.status='running'""",(job_id,)).fetchone()
        if mode:
            job.update(asr_device=mode[0],asr_profile=mode[1])
        retry = conn.execute("SELECT attempts,retry_at FROM recognition_retries WHERE job=?", (job_id,)).fetchone()
    work = directory(data_root)/"audio"/job_id
    job["joined_confirmed"] = _capture_field(work,"capture-start.json","joined_confirmed") is True
    job["retained_audio"] = retained_audio(work)
    job["backup_warning"] = (work/"audio-backup-error").exists()
    job["low_disk"] = (work/"audio-low-space").exists()
    job["processing_audio"] = job["status"] in {"running","retrying"} and (retry is not None or (work/"capture-complete.json").is_file())
    if job["processing_audio"]:
        try:
            start, end = (datetime.fromisoformat(_capture_field(work, "capture-complete.json", key))
                          for key in ("started_at", "ended_at"))
            job["recorded_seconds"] = max(0, (end-start).total_seconds())
        except (TypeError, ValueError):
            pass  # Older recordings may lack timestamps.
    if retry:
        job.update(retry_attempt=retry["attempts"],retry_at=retry["retry_at"])
    job["stop_requested"] = (directory(data_root)/(job["id"]+".stop")).exists()
    if job["status"] in {"queued", "running", "retrying"}:
        health = directory(data_root)/"worker-health"
        try:
            job["worker_online"] = now().timestamp() - health.stat().st_mtime < 90
        except FileNotFoundError:
            job["worker_online"] = False
        if job["status"] == "running":
            work = directory(data_root)/"audio"/job["id"]
            job["capture_started"] = job["retained_audio"]
    return job


def stop(data_root, job_id, project, actor, *, expected_owner=None):
    with db(data_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = _own(conn,job_id,project,actor)
        if expected_owner is not None and not conn.execute(
                """SELECT 1 FROM jobs WHERE id=? AND actor=? AND project=? AND status='running'
                   AND owner=? AND lease>?""",(job_id,actor,project,expected_owner,timestamp(now()))).fetchone():
            raise ValueError("Работник встречи сменился. Запрос остановки пропущен.")
        if job["status"]=="queued":
            conn.execute("UPDATE jobs SET status='cancelled',finished=? WHERE id=?",(timestamp(now()),job_id))
        elif job["status"]=="running":
            (directory(data_root)/(job["id"]+".stop")).touch()
    return status(data_root,job_id,project,actor)


def retry_recording(data_root, job_id, project, actor):
    with db(data_root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = _own(conn,job_id,project,actor)
        broken = job["status"]=="done" and not valid_result(directory(data_root)/"results"/job_id,job)
        if not (broken or job["status"] in {"failed","retrying"}) or not retained_audio(directory(data_root)/"audio"/job_id):
            raise ValueError("Нет записи, доступной для повторной обработки.")
        conn.execute("INSERT OR REPLACE INTO recognition_retries VALUES(?,0,?)",(job_id,timestamp(now())))
        conn.execute("UPDATE jobs SET status='retrying',finished=NULL WHERE id=?",(job_id,))
    return status(data_root,job_id,project,actor)


def cleanup(data_root, hours=24):
    """Compatibility for old callers. Receipt, age and draft status never authorize deleting raw audio."""
