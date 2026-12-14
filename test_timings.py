import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from meeting_bot import timings


class TimingTests(unittest.TestCase):
    def test_import_and_separate_devices(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = base/'results'/'old'
        folder.mkdir(parents=True)
        data = dict(started_at='2026-01-01T10:00:00Z', ended_at='2026-01-01T11:00:00Z',
                    asr_seconds=600, asr=dict(device='cuda', profile='fast'), text='PRIVATE_CONTENT')
        (folder/'transcript.json').write_text(json.dumps(data))
        timings.initialize(base)
        timings.initialize(base)
        for _ in range(4):
            timings.record(base,data,600)
        self.assertEqual(timings.forecast(base,3600,'cuda','fast'),(8,12))
        self.assertEqual(timings.forecast(base,3600,'cpu','fast'),(17,25))
        self.assertEqual(timings.forecast(base,3600,'cuda','standard'),(4,6))
        with closing(sqlite3.connect(base/timings.DB)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM samples').fetchone()[0],5)
            self.assertNotIn('PRIVATE_CONTENT',str(list(db.iterdump())))

    def test_broken_history(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (base/timings.DB).write_bytes(b'broken database')
        self.assertEqual(timings.forecast(base,3600,'cuda','fast'),(4,6))
