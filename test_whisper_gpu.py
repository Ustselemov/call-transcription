"""Real interprocess file locks, fake devices. No GPU, network or working data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import Mock, patch

from meeting_bot import transcribe as asr


class WhisperProfile(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ,CALLREC_WHISPER_FAST="1",CALLREC_WHISPER_DEVICE="cuda",
                                     CALLREC_DIARIZATION_MODEL=""))
        def model(device):
            return Obj(model=Obj(device=device,compute_type="int8_float32"),
                       transcribe=Mock(return_value=([Obj(text="Слова",start=0,end=1)],Obj(duration=1))))
        self.cpu,self.gpu = model("cpu"),model("cuda")
        self.load = self.enterContext(patch.object(asr,"load_model",
                                      side_effect=lambda cpu=False:self.cpu if cpu else self.gpu))

    def run_asr(self, name="a", **kw):
        source = Path(asr.__file__).with_name("check-speech.webm")
        out = self.base/name
        report = Mock()
        result = asr.transcribe([(source,0)],project="_transcription",meeting_id=name,started_at=None,
                                evidence=[dict(t=0,ui_active_labels=["Мария"])],
                                gpu_lock_dir=self.base,result_dir=out,on_device=report,**kw)
        report.assert_called_with(result["asr"]["device"], result["asr"]["profile"])
        self.assertEqual(json.loads((out/"transcript.json").read_text("utf-8")),result)
        self.assertEqual(result["segments"][0]["speaker"],"Мария")
        return result["asr"]

    def assert_fast(self, model):
        self.assertEqual(model.transcribe.call_args.kwargs,dict(
            language="ru",vad_filter=True,word_timestamps=True,beam_size=1,best_of=1,
            temperature=0.0,condition_on_previous_text=False))

    def test_busy_cpu_then_crash_releases_gpu(self):
        script = ("from meeting_bot.transcribe import gpu_slot\n"
                  "import sys\nwith gpu_slot(sys.argv[1]) as state:\n"
                  " print(state,flush=True)\n sys.stdin.read()")
        with subprocess.Popen([sys.executable,"-c",script,str(self.base)],
                              stdout=subprocess.PIPE,stdin=subprocess.PIPE) as other:
            try:
                self.assertEqual(other.stdout.readline().strip(),b"None")
                self.assertEqual(self.run_asr(),dict(device="cpu",compute_type="int8_float32",
                                                     profile="fast",gpu_fallback="busy"))
                self.assert_fast(self.cpu)
                self.gpu.transcribe.assert_not_called()
            finally:
                other.kill()
                other.wait(timeout=10)
        self.assertEqual(self.run_asr("b"),dict(device="cuda",compute_type="int8_float32",
                                                profile="fast",gpu_fallback=None))
        self.assert_fast(self.gpu)

    def test_lazy_cuda_failure_restarts_entire_asr_with_recovery_profile(self):
        def broken():
            yield Obj(text="Нельзя публиковать",start=0,end=1)
            raise RuntimeError("GPU fault")
        self.gpu.transcribe.return_value = broken(),Obj(duration=1)
        self.assertEqual(self.run_asr(),dict(device="cpu",compute_type="int8_float32",
                                             profile="recovery",gpu_fallback="failed"))
        self.assertNotIn("Нельзя",(self.base/"a/transcript.md").read_text("utf-8"))
        self.assertEqual(self.cpu.transcribe.call_args.kwargs,dict(language="ru",beam_size=5,
                          vad_parameters={"threshold":0.35},vad_filter=True,word_timestamps=True))
        with asr.gpu_slot(self.base) as state:
            self.assertIsNone(state)

    def test_gpu_load_failure_and_recovery(self):
        self.load.side_effect = [RuntimeError(), self.cpu, self.cpu]
        self.assertEqual(self.run_asr()["gpu_fallback"],"failed")
        self.assertEqual(self.run_asr("b",recovery=True)["profile"],"recovery")
        self.assertTrue(self.load.call_args.kwargs["cpu"])

    def test_default_profile_and_publish_failure(self):
        del os.environ["CALLREC_WHISPER_FAST"]
        self.assertEqual(self.run_asr()["profile"],"standard")
        self.assertEqual(self.gpu.transcribe.call_args.kwargs,dict(language="ru",beam_size=5,
                                                                   vad_filter=True,word_timestamps=True))
        with self.assertRaises(FileExistsError):
            self.run_asr()
        self.cpu.transcribe.assert_not_called()
