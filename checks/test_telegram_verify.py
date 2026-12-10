import hashlib
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from checks import telegram_verify as v
from meeting_bot import chat, queue


class Verification(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        chat.init(self.db)
        self.db.execute("insert into calls(id,actor,msg,last,finished) values('job','-12/8',6,'',0)")
        self.chat_type = "supergroup"
        self.creator = 123
        self.messages = []
        for context in (patch.object(chat, "ROOT", Path(tmp.name)),
                        patch.object(chat, "api", self.api),
                        patch.dict(os.environ, CALLREC_TELEGRAM_TEST_USER_ID="123",
                                   CALLREC_TELEGRAM_TOKEN="test", CALLREC_REAL_INVITES="0",
                                   CALLREC_TELEGRAM_TEST_GROUP_ID="")):
            context.start()
            self.addCleanup(context.stop)

    def api(self, method, **args):
        cid = args.get("chat_id")
        if method == "getMe":
            return {"username": "example_bot"}
        if method == "getChat":
            return dict(id=cid, type="private" if cid > 0 else self.chat_type)
        if method == "getChatAdministrators":
            return [dict(user={"id": self.creator}, status="creator")]
        if method == "sendMessage":
            self.messages.append(cid)
            return dict(chat={"id": cid}, message_id=40, is_topic_message=True,
                        message_thread_id=args.get("message_thread_id",0))
        if method == "getFile":
            return dict(file_unique_id="uid", file_path="documents/file_1.txt")
        raise AssertionError(method)

    def test_destinations(self):
        self.assertEqual(v.targets(self.db), dict(dm="123/0",group="-12/8"))
        self.creator = 321
        self.assertIsNone(v.targets(self.db)["group"])
        self.chat_type = "channel"
        self.creator = 123
        with self.assertRaises(v.CheckFailed):
            v.invite(self.db,"-12/8","https://telemost.yandex.ru/j/12345678")
        self.assertEqual(self.messages, [])

    def test_invite_leave_and_readback(self):
        actor = "-12/8"
        job = v.invite(self.db,actor,"https://telemost.yandex.ru/j/12345678")["job"]
        queue.claim(chat.ROOT)
        self.assertTrue(v.leave(self.db,job,actor)["stop_requested"])
        doc = "Один. Два. Три.".encode()
        dest = queue.directory(chat.ROOT)/"results"/job
        dest.mkdir(parents=True,exist_ok=True)
        (dest/"transcript.txt").write_bytes(doc)
        self.db.execute("""insert into outbox(id,request,actor,msg,state,filename,sha256,chat_id,
            message_id,file_id,file_unique_id,thread_id,reply_id)
            values(?,0,?,40,'sent','test.txt',?,-12,43,'fid','uid',8,40)""",
            (job,actor,hashlib.sha256(doc).hexdigest()))
        args = self.db,job,actor,40,"один","два","три"
        with patch("urllib.request.urlopen",side_effect=lambda *a,**k:io.BytesIO(doc)):
            self.assertTrue(v.verify(*args)["controls_ok"])
            self.assertFalse(v.verify(*args,"два")["controls_ok"])
            self.assertFalse(v.verify(*args[:-1],"нет")["controls_ok"])
        with patch("urllib.request.urlopen",return_value=io.BytesIO(doc+b"x")):
            with self.assertRaises(v.CheckFailed):
                v.verify(*args)

    def test_human_invite(self):
        url = "https://telemost.yandex.ru/j/12345678"
        msg = {"chat":{"id":123,"type":"private"},"message_id":7,"text":url,"from":{"id":123}}
        with patch.object(chat, "reaction"):
            chat.handle(self.db,msg,v.BOT)
        with patch.dict(os.environ, CALLREC_REAL_INVITES="1"):
            result = v.invite(self.db,"123/0",url)
        self.assertTrue(result["human_invite"])
        self.assertEqual(result["msg"],7)
        self.assertEqual(self.messages, [])
