"""Local timing samples only. No chat identifiers, meeting links or content."""
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from statistics import median

DB = "timings.sqlite3"


def insert(db, data, elapsed=None):
    info = data["asr"]
    device, profile = info["device"], info["profile"]
    if device not in ("cpu", "cuda") or profile not in ("standard", "fast", "recovery"):
        return
    start, end = (datetime.fromisoformat(data[k]) for k in ("started_at", "ended_at"))
    length = (end-start).total_seconds()
    cost = float(data["asr_seconds"] if elapsed is None else elapsed)
    if not (0 < length < math.inf and 0 < cost < math.inf):
        return
    usable = not (data.get("capture_incomplete") or data.get("start_estimated")
                  or info.get("gpu_fallback") == "failed")
    db.execute("INSERT INTO samples VALUES(?,?,?,?,?,?)",
               (device, profile, round(length, 2), round(cost, 3), usable, elapsed is None))


def initialize(base):
    with closing(sqlite3.connect(base/DB, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0]:
            return
        db.execute("""CREATE TABLE samples(device TEXT, profile TEXT, recording_s REAL,
                   processing_s REAL, usable INTEGER, historical INTEGER)""")
        paths = (base/"results").glob("*/transcript.json")
        for path in sorted(paths, key=lambda p:p.stat().st_mtime)[-200:]:
            try:
                insert(db, json.loads(path.read_text(encoding="utf8")))
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                continue
        db.execute("PRAGMA user_version=1")


def record(base, data, elapsed):
    with closing(sqlite3.connect(base/DB, timeout=1)) as db, db:
        insert(db, data, elapsed)
        db.execute("DELETE FROM samples WHERE rowid <= (SELECT max(rowid)-500 FROM samples)")


def forecast(base, seconds, device, profile):
    gpu = device == "cuda"
    mode = (device, profile)
    rates = []
    try:
        if (base/DB).is_file():
            with closing(sqlite3.connect(base/DB, timeout=.2)) as db:
                rates = [r[0] for r in db.execute("""
                    SELECT processing_s/recording_s FROM samples
                    WHERE device=? AND profile=? AND usable AND recording_s>=120
                    AND recording_s BETWEEN ? AND ? ORDER BY rowid DESC LIMIT 30
                    """, (*mode, seconds/3, seconds*3))]
    except sqlite3.Error:
        pass
    if len(rates) < 5:
        # Local 90-second benchmark with allowance for variable load.
        low, high = (4, 6) if gpu else (17, 25)
        low, high = low*seconds/3600, high*seconds/3600
        if rates:
            weight = len(rates)/5
            measured = median(rates)*seconds/60
            low = low*(1-weight) + measured*.85*weight
            high = high*(1-weight) + measured*1.2*weight
    else:
        rates.sort()
        mid = median(rates)
        low = min(mid*.85, rates[len(rates)//5])*seconds/60
        high = max(mid*1.2, rates[-1-len(rates)//5])*seconds/60
    lower = max(1, math.floor(low))
    return lower, max(lower+1, math.ceil(high))
