"""Isolated crash and RTC fault injection. No room, credentials or user media needed."""
import base64
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from meeting_bot import queue, telemost, transcribe, recover_audio
from meeting_bot.__main__ import worker

REAL_ASR = os.environ.get("CALLREC_FAULT_REAL_ASR") == "1"
CONTROL = Path(telemost.__file__).with_name("check-speech.webm").read_bytes()


@contextmanager
def browser(mode):
    clock = [0]
    def wait(ms):
        clock[0] += ms / 1000
    def new_page():
        page = Mock(wait_for_timeout=wait)
        pulls = 0
        def evaluate(_, command):
            nonlocal pulls
            action = command["action"]
            if action == "start":
                return True
            if action == "pull":
                pulls += 1
            if mode == "record" and pulls == 2:
                os._exit(81)
            interrupted = mode == "network" and 3 <= clock[0] < 19
            sound = action == "pull" and pulls == 1
            chunk = CONTROL if sound else b""
            if mode == "record" and sound:
                # No final recorder block was flushed.
                chunk = chunk[:-500]
            if mode == "silent" and pulls % 5 == 0:
                chunk = b"0"  # Keep the mock encoder alive, just like the silent WebM clock.
            return dict(tracks=int(not interrupted), interrupted=interrupted,
                        audible=sound, participants=3, last_audible_age=0,
                        chunk=base64.b64encode(chunk).decode(),
                        observations=[dict(t=0,ui_active_labels=["Мария"])] if sound else [])
        page.evaluate = evaluate
        return page
    engine = Mock()
    engine.chromium.launch.return_value.new_context.return_value.new_page.side_effect = new_page
    pw = Obj(sync_playwright=lambda:nullcontext(engine))
    def join(page, *args):
        wait(1000)
        return page, Mock(count=lambda:1,is_visible=lambda:True)
    with patch.dict(sys.modules, {"playwright.sync_api":pw}), \
         patch.object(telemost,"join",side_effect=join) as calls, \
         patch.object(telemost,"time",Obj(monotonic=lambda:clock[0])):
        yield clock,calls


def crash(tmp, mode):
    job = queue.claim(tmp)
    base = queue.directory(tmp)
    work = base/"audio"/job["id"]
    with browser(mode) as (clock,_):
        parts,start,gaps,ev,reason = telemost.record(job,work,lambda:clock[0]>=3)
    recover_audio.save_capture(work,parts,start,queue.now(),gaps,ev,reason)
    def interrupt(*a,**kw):
        if REAL_ASR:
            # Consume the first inference window, then abruptly terminate
            # before the verified transcript pair can be committed.
            raw,_ = real.transcribe(*a,**kw)
            next(iter(raw))
        os._exit(82)
    if REAL_ASR:
        real = transcribe.load_model(cpu=True)
    model = Obj(transcribe=interrupt)
    with patch.object(transcribe,"load_model",return_value=model):
        recover_audio.recognize_saved(base,job,{},require_lease=True)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        backup = self.tmp/"backup"
        backup.mkdir()
        self.enterContext(patch.dict(os.environ, CALLREC_MEETING_AUDIO_BACKUP=str(backup),
                                     CALLREC_DIARIZATION_MODEL="",CALLREC_MEETING_LIMIT_SECONDS="7200",
                                     CALLREC_WHISPER_DEVICE="cpu"))
        self.base = queue.directory(self.tmp)
        self.id = queue.enqueue(self.tmp,project="_transcription",actor="1/0",
                                url="https://telemost.yandex.ru/j/1234567")
        self.work = self.base/"audio"/self.id

    def restarted(self,mode,code):
        proc = subprocess.run([sys.executable,str(Path(__file__).resolve()),str(self.tmp),mode],
                              timeout=90 if REAL_ASR else 20)
        self.assertEqual(proc.returncode,code)
        part = self.work/"part-00.webm"
        expected = CONTROL[:-500] if mode=="record" else CONTROL
        self.assertEqual(part.read_bytes(),expected)
        self.assertEqual((self.tmp/"backup"/self.id/part.name).read_bytes(),expected)
        if mode=="record":
            # Simulate a torn metadata append and missing primary. Recovery must use the mirror.
            with (self.work/"capture-events.jsonl").open("ab") as journal:
                journal.write(b'{"observ')
            part.rename(self.work/"primary.damage")
        with queue.db(self.tmp) as db:
            db.execute("UPDATE jobs SET lease='2000' WHERE id=?", (self.id,))
        self.assertIsNone(queue.claim(self.tmp))
        with queue.db(self.tmp) as db:
            db.execute("UPDATE recognition_retries SET retry_at='2000'")
        model = Obj(transcribe=lambda *a,**kw:([Obj(start=0,end=1,text="Контрольная фраза")],Obj(duration=1)))
        loader = nullcontext() if REAL_ASR else patch.object(transcribe,"load_model",return_value=model)
        with patch("meeting_bot.__main__.record") as rejoin, loader:
            worker(self.tmp,True)
            rejoin.assert_not_called()
        with queue.db(self.tmp) as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (self.id,)).fetchone()
        self.assertEqual(job["status"],"done")
        data,txt = recover_audio.read_verified(self.base/"results"/self.id,job)
        self.assertEqual(data["observations"][0]["ui_active_labels"],["Мария"])
        if REAL_ASR:
            words = " ".join(s["text"] for s in data["segments"]).lower().replace("ё","е")
            self.assertGreaterEqual(sum(w in words for w in ("проект","отчет","пятниц")),2)
        else:
            self.assertEqual(data["segments"][0]["speaker"],"Мария")
            self.assertIn("Контрольная фраза",txt)
        self.assertEqual(part.read_bytes(),expected)
        return data

    def test_crash_during_recording(self):
        data = self.restarted("record",81)
        self.assertTrue(data["capture_incomplete"])
        self.assertEqual(data["gaps"][0]["start"],0)
        self.assertTrue(data["gaps"][-1]["duration_unknown"])

    def test_crash_during_asr(self):
        self.assertFalse(self.restarted("asr",82).get("capture_incomplete"))

    def test_disconnected_peer_rejoins_and_marks_gap(self):
        job = queue.claim(self.tmp)
        with browser("network") as (clock,calls):
            parts,_,gaps,_,reason = telemost.record(job,self.work,lambda:clock[0]>=22)
            self.assertEqual(calls.call_count,2)
        self.assertEqual(reason,"stop_requested")
        self.assertEqual(len(parts),2)
        self.assertTrue(all(path.read_bytes()==CONTROL for path,_ in parts))
        self.assertTrue(any(g["end"]-g["start"]>=15 and "связь" in g["reason"] for g in gaps))

    def test_silence_with_people_and_live_track(self):
        job = queue.claim(self.tmp)
        deadlines = []
        with browser("silent") as (clock,_):
            *_,reason = telemost.record(job,self.work,lambda:False,on_silence_deadline=deadlines.append)
        self.assertEqual(reason,"silence_limit_300s")
        self.assertEqual(clock[0]-2,285)
        self.assertEqual(deadlines[-2]-2,295)


if __name__ == "__main__":
    if len(sys.argv)==3 and sys.argv[2] in {"record","asr"}:
        crash(sys.argv[1],sys.argv[2])
    else:
        unittest.main()
