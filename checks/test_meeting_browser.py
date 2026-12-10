"""Проверка синтетического браузерного звука. Внешние сети и устройства не требуются."""
import array
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(os.environ.get("CALLREC_TEST_CHROME"),"Нужен путь к Chrome/Edge в CALLREC_TEST_CHROME")
class BrowserCapture(unittest.TestCase):
    def test_synthetic_stream_delivers_webm_and_activity_evidence(self):
        helper = Path(__file__).with_suffix(".cjs")
        with tempfile.TemporaryDirectory(prefix="CALLREC-capture-") as tmp:
            proc = subprocess.run(["node", str(helper), os.environ["CALLREC_TEST_CHROME"], tmp],
                                  capture_output=True, encoding="utf-8", timeout=65)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            data = json.loads(proc.stdout)
            self.assertTrue(data["empty"]["solo"])
            self.assertFalse(data["empty"]["remote"])
            silent = Path(tmp)/"alone.webm"
            silent.write_bytes(b"".join(base64.b64decode(c,validate=True) for c in data["empty"]["chunks"]))
            self.assertGreater(silent.stat().st_size,0)
            from meeting_bot.telemost import silent_recording
            self.assertTrue(silent_recording(silent,1.5,ever_remote=False))
        sound = b"".join(base64.b64decode(c,validate=True) for c in data["chunks"])
        self.assertTrue(sound.startswith(bytes.fromhex("1a45dfa3")),
                        f"WebM {len(sound)} байт, {data['tracks']} дорожек, clock={data['clock']}, настройки {data['settings']}")
        self.assertEqual(data["tracks"], 1)
        self.assertIn({"tracks":1,"audible":True,"participants":2},data["pulls"])
        self.assertIn({"tracks":1,"audible":False,"participants":1},data["pulls"][-3:])
        self.assertTrue(any("Тестовый участник" in o["ui_active_labels"] for o in data["observations"]))
        self.assertTrue(any(not part for part in data["chunks"][:-1]))
        self.assertTrue(any(data["chunks"][:-1]))
        ffmpeg = shutil.which("ffmpeg")
        self.assertTrue(ffmpeg, "Нужен ffmpeg для проверки потока")
        decoded = subprocess.run([ffmpeg,"-v","error","-i","pipe:0","-map","0:a:0","-ac","1","-ar","16000",
                                  "-c:a","pcm_s16le","-f","s16le","pipe:1"],
                                 input=sound, capture_output=True, check=True, timeout=10)
        samples = array.array("h")
        samples.frombytes(decoded.stdout)
        if sys.byteorder != "little":
            samples.byteswap()
        self.assertGreater(len(samples), 2*16000)
        self.assertLess(len(samples), 8*16000)
        self.assertGreater(max(samples),1000,"Захвачен поток без синтетического звука.")
        mid=samples[16000:32000]
        crossings=sum(a<=0<b for a,b in zip(mid,mid[1:]))
        self.assertAlmostEqual(crossings,440,delta=8)
