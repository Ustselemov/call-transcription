"""Telegram side of the synthetic live test. Never poll or read chat history."""
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from meeting_bot import chat, queue

class CheckFailed(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise CheckFailed(reason)


def targets(db):
    me = chat.api("getMe")
    require(bool(me.get("username")), "Bot token is invalid")
    uid = int(os.getenv("CALLREC_TELEGRAM_TEST_USER_ID") or 0)
    require(uid > 0, "Missing paired owner")
    private = chat.api("getChat", chat_id=uid)
    require(private["id"] == uid and private["type"] == "private", "Owner chat mismatch")
    ids = set()
    mapped = {}
    for (actor,) in db.execute("select distinct actor from calls where actor like '-%'"):
        ids.add(int(actor.split("/")[0]))
    pinned = int(os.getenv("CALLREC_TELEGRAM_TEST_GROUP_ID") or 0)
    if pinned:
        require(pinned < 0, "Invalid pinned group")
        ids = {pinned}
    matches = []
    for cid in sorted(ids):
        try:
            g = chat.api("getChat", chat_id=cid)
            if g["id"] != cid or g["type"] not in ("group", "supergroup"):
                continue
            # Title alone is not a safe address. Require the paired owner as creator.
            admins = chat.api("getChatAdministrators", chat_id=cid)
            if any(a["user"]["id"] == uid and a["status"] == "creator" for a in admins):
                matches.append(f"{cid}/{mapped.get(cid, 0)}")
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 403):
                raise
    require(len(matches) <= 1, "Ambiguous test groups")
    return {"dm": f"{uid}/0", "group": matches[0] if matches else None}


def human_invite(db, actor, url, uid):
    deadline = time.monotonic()+240
    since = queue.timestamp(queue.now()-timedelta(minutes=4))
    while time.monotonic() < deadline:
        with queue.db(chat.ROOT) as jobs:
            row = jobs.execute("""
                select id from jobs join meeting_creators on job=id
                 where url=? and actor=? and project=? and telegram_uid=? and due>=?
                   and status in ('queued','running')
            """, (url, actor, chat.KEY, uid, since)).fetchone()
        if row:
            call = db.execute("select msg from calls where id=? and actor=?", (row[0], actor)).fetchone()
            if call:
                return row[0], call[0]
        time.sleep(1)
    raise CheckFailed("Timed out waiting for an invitation from the paired owner")


def invite(db, actor, url):
    allowed = targets(db)
    require(actor in allowed.values() and actor, "Destination refused")
    url = queue.meeting_url(url)
    db.execute("create table if not exists synthetic_tests(id primary key,actor,msg)")
    human = os.getenv("CALLREC_REAL_INVITES") == "1"
    uid = int(allowed["dm"].split("/")[0])
    cid, tid = map(int, actor.split("/"))
    username = chat.api("getMe")["username"]
    m = dict(chat=dict(id=cid, type="private" if cid > 0 else "supergroup"),
             message_thread_id=tid, is_topic_message=bool(tid), text=f"/join@{username} {url}")
    m["from"] = {"id": uid, "is_bot": False}
    prior = set()
    with queue.db(chat.ROOT) as jobs:
        for row in jobs.execute("select id,status,actor,project from jobs where url=?", (url,)):
            if human and row["status"] in ("running","queued") and row["actor"]==actor and row["project"]==chat.KEY:
                continue  # human_invite also checks creator UID and due time.
            require(row["status"] in chat.TERMINAL and db.execute(
                "select 1 from synthetic_tests where id=?", (row["id"],)).fetchone(),
                "Refusing room with unverified or unfinished jobs")
            prior.add(row["id"])
    if human:
        job, msg = human_invite(db, actor, url, uid)
    else:
        # The Bot API cannot send on behalf of a user. Use a real reply anchor
        # and pass a synthetic incoming message to the installed handler.
        anchor = chat.api("sendMessage", **chat.target(actor), text=m["text"]+"\nТест с синтетической речью.",
                          link_preview_options={"is_disabled": True})
        require(chat.scope(anchor) == actor and anchor["message_id"] > 0, "Reply anchor mismatch")
        msg = anchor["message_id"]
        with patch.object(chat, "reaction"):
            chat.handle(db, dict(m, message_id=msg), username)
        row = db.execute("select id from calls where actor=? and msg=?", (actor, msg)).fetchone()
        require(row, "Invitation refused")
        job = row[0]
    db.execute("insert into synthetic_tests values(?,?,?)", (job, actor, msg))
    with patch.object(chat, "reaction"), patch.object(chat, "send"):
        # Different event ID, same room. Do not send a second visible message.
        # Use a temporary chat DB to avoid overwriting any paired group metadata.
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as tmp:
            chat.init(tmp)
            chat.handle(tmp, dict(m, message_id=(1 << 60) + msg), BOT)
    with queue.db(chat.ROOT) as jobs:
        require({r[0] for r in jobs.execute("select id from jobs where url=?", (url,))} == prior | {job},
                "Duplicate room job")
        require(jobs.execute("select 1 from presence_subscriptions where job=? and actor=?",
                             (job,actor)).fetchone(), "Repeat invitation not processed")
    return dict(actor=actor, job=job, msg=msg, duplicate=True, human_invite=human)


def test_message(db, job, actor):
    require(re.fullmatch("[0-9a-f]{32}", job), "Invalid job")
    row = db.execute("select msg from synthetic_tests where id=? and actor=?", (job, actor)).fetchone()
    require(row, "Refusing non-test job")
    return row[0]


def leave(db, job, actor):
    msg = test_message(db, job, actor)
    cid, tid = map(int, actor.split("/"))
    m = dict(chat=dict(id=cid, type="private" if cid > 0 else "supergroup"),
             message_id=msg, message_thread_id=tid, is_topic_message=bool(tid),
             text="/leave@"+chat.api("getMe")["username"])
    # Only expose this test job to /leave. Simulate the Telegram UI, while the
    # actual handler and callback signal the real recording worker.
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as tmp, patch.object(chat, "api") as api:
        chat.init(tmp)
        tmp.execute("insert into calls(id,actor,msg,last,finished) values(?,?,?,'',0)", (job, actor, msg))
        chat.handle(tmp, m, BOT)
        for action in ("ask", "yes"):
            data = action+"|"+job
            require(any(b.get("callback_data")==data
                        for call in api.call_args_list
                        for row in call.kwargs.get("reply_markup", {}).get("inline_keyboard", [])
                        for b in row), "Missing leave button")
            chat.callback(tmp, dict(message=m, id="synthetic", data=data))
    require(queue.status(chat.ROOT, job, chat.KEY, actor)["stop_requested"], "Stop not requested")
    return dict(stop_requested=True)


def normalized(text):
    return " ".join(re.findall(r"\w+", text.lower().replace("ё", "е")))


def check_words(text, words, others):
    content = " "+normalized(text)+" "
    cursor = 0
    for i, word in enumerate(words, 1):
        marker = " "+normalized(word)+" "
        pos = content.find(marker, cursor)
        require(marker.strip() and pos >= 0, f"Missing or reordered control {i}")
        cursor = pos + len(marker)-1
    require(not any(" "+normalized(w)+" " in content for w in others), "Control from another room")


def verify(db, job, actor, msg, first, middle, last, *others):
    msg = int(msg)
    require(test_message(db, job, actor) == msg, "Wrong invitation")
    cid, tid = map(int, actor.split("/"))
    deadline = time.monotonic()+150
    while True:
        query = db.execute("select * from outbox where id=? and request=0", (job,))
        row = query.fetchone()
        if row:
            r = dict(zip((c[0] for c in query.description), row))
            if r["state"] == "sent":
                break
            require(r["state"] not in ("uncertain","failed","blocked","invalid"), "Delivery not confirmed")
        require(time.monotonic() < deadline, "Automatic delivery timed out")
        time.sleep(1)
    require(r["actor"]==actor and r["msg"]==msg and r["chat_id"]==cid and r["message_id"] > 0
            and (r["thread_id"] or 0)==tid and (cid > 0 or r["reply_id"]==msg), "Wrong message destination")
    require(r["file_id"] and r["file_unique_id"] and r["filename"].endswith(".txt"), "Missing TXT document")
    local = (queue.directory(chat.ROOT)/"results"/job/"transcript.txt").read_bytes()
    require(local and hashlib.sha256(local).hexdigest()==r["sha256"], "Local TXT changed")
    file = chat.api("getFile", file_id=r["file_id"])
    require(file["file_unique_id"]==r["file_unique_id"], "Wrong Telegram file")
    path = file["file_path"]
    require(re.fullmatch(r"[a-zA-Z0-9_./-]+", path) and ".." not in path, "Unsafe Telegram path")
    url = "https://api.telegram.org/file/bot"+os.environ["CALLREC_TELEGRAM_TOKEN"]+"/"+path
    with urllib.request.urlopen(url, timeout=30) as response:
        remote = response.read(len(local)+1)
    require(remote==local, "Telegram TXT bytes differ")
    words = [first, middle, last]
    error = None
    try:
        check_words(remote.decode("utf-8"), words, others)
    except CheckFailed as exc:
        error = str(exc)
    return dict(job=job, chat_id=cid, message_id=r["message_id"], thread_id=tid,
                reply_id=r["reply_id"], invitation_id=msg, document=r["filename"],
                sha256=r["sha256"], bytes=len(local), controls=words, downloaded_identical=True,
                controls_ok=error is None, control_error=error)


def main():
    command, *args = sys.argv[1:]
    path = queue.directory(chat.ROOT) / "chat.sqlite"
    mode = "ro" if command in ("targets", "verify") else "rw"
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, isolation_level=None, timeout=15)) as db:
        if command == "targets":
            result = targets(db)
        elif command == "invite":
            result = invite(db, *args)
        elif command == "leave":
            result = leave(db, *args)
        elif command == "verify":
            result = verify(db, *args)
        else:
            raise CheckFailed("Unknown operation")
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except CheckFailed as exc:
        sys.exit(str(exc))
    except Exception as exc:
        # urllib exceptions may include URLs containing the token.
        sys.exit(f"Telegram check failed ({type(exc).__name__})")
