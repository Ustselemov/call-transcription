"""Graceful stop for an explicitly selected legacy recording with measured silent PCM."""
import json
import os
import re
import sys
import time
from collections import deque
from pathlib import Path

from . import queue
from .audio_backup import sync_audio


class SilentSpan:
    def __init__(self):
        self.seconds = 0.0
        self.end = None
        self.pending = None

    def add(self, start, duration, quiet):
        delta = 0.0 if self.end is None else start - self.end
        # MediaRecorder sometimes shifts one 60-ms packet by 5 ms, then the
        # next packet shifts back. Count the preceding silence only after
        # the very next timestamp confirms the original sample timeline.
        repaired = False
        if self.pending is not None:
            expected, previous, shift = self.pending
            repaired = abs(start - expected) <= 0.001 and abs(delta + shift) <= 0.001
            if repaired:
                self.seconds += previous
            self.pending = None
        if not repaired and abs(delta) > 0.004:
            if quiet and abs(delta) <= min(0.006, duration / 8):
                self.pending = self.end + duration, self.seconds, delta
            self.seconds = 0.0
        self.end = start + duration
        self.seconds = self.seconds + duration if quiet else 0.0


def measure_tail(path, seconds=180):
    import av
    import numpy as np

    packets = deque()
    with av.open(str(path)) as media:
        if len(media.streams.audio) != 1:
            raise ValueError("ambiguous_audio")
        stream = media.streams.audio[0]
        for packet in media.demux(stream):
            if packet.pts is None or not packet.size:
                continue
            t = float(packet.pts * packet.time_base)
            if packets and t < packets[-1][0]:
                raise ValueError("unordered_audio")
            packets.append((t, packet))
            while packets and t - packets[0][0] > seconds + 2:
                packets.popleft()
        tail = SilentSpan()
        for _, packet in packets:
            for frame in packet.decode():
                if frame.pts is None or not frame.sample_rate or frame.samples <= 0:
                    raise ValueError("unknown_media_time")
                start = float(frame.pts * frame.time_base)
                dt = frame.samples / frame.sample_rate
                samples = frame.to_ndarray()
                if samples.dtype.kind == "i":
                    peak = float(np.max(np.abs(samples.astype("float64")))) / (1 << (samples.dtype.itemsize * 8 - 1))
                elif samples.dtype.kind == "f":
                    peak = float(np.max(np.abs(samples)))
                else:
                    raise ValueError("unknown_pcm")
                tail.add(start, dt, peak <= 0.001)
    return tail.seconds, tail.end


def inspect(data, request, report, *, measure=measure_tail, wait=time.sleep):
    ident = request.get("meeting_id")
    project, actor = request.get("project"), request.get("actor")
    if (not isinstance(ident,str) or not re.fullmatch(r"[a-f0-9]{32}",ident)
            or not all(isinstance(s,str) and 0<len(s)<=200 for s in (actor,project))):
        return "invalid_request"
    report.update(meeting_id=ident, project=project, actor=actor)
    base = queue.directory(data)
    work = base/"audio"/ident
    with queue.db(data) as db:
        row = db.execute("""SELECT owner FROM jobs WHERE id=? AND project=? AND actor=?
            AND status='running' AND owner IS NOT NULL AND lease>?
            AND NOT EXISTS(SELECT 1 FROM recognition_retries WHERE job=jobs.id)""",
                         (ident,project,actor,queue.timestamp(queue.now()))).fetchone()
    if not row or (work/"capture-complete.json").exists() or (work/"capture-start.json").exists():
        return "not_active_legacy_capture"
    if (base/(ident+".stop")).exists():
        return "already_requested"
    def latest():
        parts = [p for p in work.glob("part-*.webm") if re.fullmatch(r"part-\d{2,}\.webm",p.name)]
        return max(parts,key=lambda p:int(p.stem.split("-")[1]),default=None)
    def fresh(file):
        return -1 <= time.time()-file.stat().st_mtime <= 8
    part = latest()
    if part is None or not fresh(part) or not fresh_heartbeat(base):
        return "capture_not_recent"
    identity = part.stat()
    quiet, first_end = measure(part)
    report["trailing_silence_seconds"] = round(quiet,2)
    if first_end is None or quiet < 180:
        return "short_or_audible"
    try:
        mirror = Path(os.environ["CALLREC_MEETING_AUDIO_BACKUP"])
        if not mirror.is_dir():
            return "backup_unavailable"
        size = part.stat().st_size
        sync_audio(work)
        saved = (mirror/ident/part.name).stat().st_size
        if saved < size or size == 0:
            return "backup_unavailable"
        report["backed_up_bytes"] = saved
    except (OSError,ValueError,KeyError) as exc:
        report["backup_error"] = type(exc).__name__
        if isinstance(exc, OSError):
            report["backup_errno"] = exc.errno
        return "backup_unavailable"
    wait(3)
    if latest()!=part or not fresh(part) or part.stat().st_ino!=identity.st_ino:
        return "capture_changed"
    quiet, end = measure(part)
    report["trailing_silence_seconds"] = round(quiet,2)
    if end is None or end <= first_end or quiet < 180 or latest()!=part or not fresh(part) or not fresh_heartbeat(base):
        return "silence_not_confirmed"
    try:
        queue.stop(data, ident, project, actor, expected_owner=row["owner"])
    except (ValueError, PermissionError):
        return "capture_changed"
    return "graceful_stop_requested"


def fresh_heartbeat(base):
    heartbeat = base/"worker-health"
    return heartbeat.is_file() and -1 <= time.time() - heartbeat.stat().st_mtime <= 90


def main():
    report = {"at_utc":queue.timestamp(queue.now())}
    try:
        report["result"] = inspect(Path("/data"), json.load(sys.stdin),report)
    except Exception as exc:
        # A bad WebM tail or unavailable library must never authorize a stop.
        report.update(result="evidence_unavailable", error=type(exc).__name__)
    print(json.dumps(report),flush=True)


if __name__ == "__main__":
    main()
