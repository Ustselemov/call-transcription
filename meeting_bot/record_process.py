"""Supervise the browser outside its synchronous Playwright thread."""
import math
import multiprocessing
import os
import signal
import sys
import time
from pathlib import Path

from .telemost import MeetingError, record


def _capture_child(channel, recorder, job, work):
    try:
        if os.name == "posix":
            os.setsid()
        if sys.platform == "linux":
            # Reparent double-forked browser/driver helpers here, not to container PID 1.
            import ctypes
            if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
                raise OSError("Не удалось изолировать дочерние процессы браузера.")
        channel.send(("ready", None))
        if channel.recv() != "start":
            return
        outcome = recorder(job, work, lambda: channel.poll(0),
                           on_silence_deadline=lambda value: channel.send(("deadline", value)))
        channel.send(("result", outcome))
    except MeetingError as exc:
        channel.send(("error", str(exc)))
    except (EOFError, BrokenPipeError):
        return
    except Exception as exc:
        channel.send(("error", f"Ошибка процесса записи ({type(exc).__name__})."))
    finally:
        # Keep the process identity and any adopted browser children alive until
        # the supervisor has collected the result and removed remaining children.
        try:
            while channel.recv() != "release":
                pass
        except (EOFError, BrokenPipeError, OSError):
            pass
        channel.close()


def _stop_linux_tree(pid):
    """Freeze parents before enumerating children, including detached Chromium."""
    stopped = []
    seen = set()
    def freeze(parent, expected_parent=None):
        if parent in seen:
            return
        try:
            # A pidfd stays bound to its process if a short-lived child's PID is reused.
            fd = os.pidfd_open(parent)
        except ProcessLookupError:
            return
        try:
            status = Path(f"/proc/{parent}/status")
            fields = dict(line.split(":", 1) for line in status.read_text().splitlines() if ":" in line)
            if expected_parent is not None and int(fields["PPid"]) != expected_parent:
                return
            signal.pidfd_send_signal(fd, signal.SIGSTOP)
            stopped.append(fd)
            fd = None
            seen.add(parent)
            children = set()
            # Chromium can spawn subprocesses from threads other than its main thread.
            for entry in Path(f"/proc/{parent}/task").glob("*/children"):
                try:
                    children.update(map(int, entry.read_text().split()))
                except FileNotFoundError:
                    pass
            for child in children:
                freeze(child, parent)
        except (FileNotFoundError, ProcessLookupError):
            pass
        finally:
            if fd is not None:
                os.close(fd)
    try:
        freeze(pid)
    finally:
        for handle in reversed(stopped):
            try:
                signal.pidfd_send_signal(handle, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(handle)
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _windows_job(process):
    """Keep the Windows browser tree in an OS-owned kill-on-close job."""
    import ctypes as ct
    from ctypes import wintypes as wt
    class Basic(ct.Structure):
        _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
                    ("flags", wt.DWORD), ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t),
                    ("process_limit", wt.DWORD), ("affinity", ct.c_size_t),
                    ("priority", wt.DWORD), ("scheduling", wt.DWORD)]
    class Extended(ct.Structure):
        _fields_ = [("basic", Basic), ("io_counters", ct.c_ulonglong * 6),
                    ("memory_limits_and_peaks", ct.c_size_t * 4)]
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    api.CreateJobObjectW.restype = wt.HANDLE
    api.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD]
    api.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    api.CloseHandle.argtypes = [wt.HANDLE]
    handle = api.CreateJobObjectW(None, None)
    if not handle:
        raise ct.WinError(ct.get_last_error())
    limits = Extended()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not api.SetInformationJobObject(handle, 9, ct.byref(limits), ct.sizeof(limits))
            or not api.AssignProcessToJobObject(handle, process.sentinel)):
        error = ct.get_last_error()
        api.CloseHandle(handle)
        raise ct.WinError(error)
    return lambda: api.CloseHandle(handle)


def _finish(process, isolated, close_job):
    if close_job is not None:
        close_job()
    if process.is_alive():
        if sys.platform == "linux" and isolated:
            _stop_linux_tree(process.pid)
        elif os.name == "posix" and isolated:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.is_alive():
            process.kill()
    process.join(timeout=3)


def _supervise(job, work, should_stop, recorder, startup_seconds):
    ctx = multiprocessing.get_context("spawn")
    channel, child_end = ctx.Pipe()
    process = ctx.Process(target=_capture_child, args=(child_end, recorder, job, work))
    deadline = time.monotonic() + startup_seconds
    stopping_at = None
    isolated = False
    close_job = None
    entered = False
    process.start()
    child_end.close()
    try:
        while True:
            now = time.monotonic()
            if stopping_at is None and should_stop():
                channel.send("cancel")
                stopping_at = now + 5
            expires = deadline if stopping_at is None else min(deadline, stopping_at)
            remaining = expires - now
            if remaining <= 0:
                if stopping_at is not None and stopping_at <= deadline:
                    raise MeetingError("Браузер не ответил на остановку. Проверьте сохранённую часть записи.")
                if entered:
                    raise MeetingError("Браузер остановлен по предельному времени без подтверждённого звука. Проверьте сохранённую часть записи.")
                raise MeetingError("Сервис записи превысил время входа в комнату.")
            if not channel.poll(min(0.25, remaining)):
                continue
            kind, value = channel.recv()
            if kind == "ready":
                if os.name == "nt":
                    close_job = _windows_job(process)
                isolated = True
                if stopping_at is not None:
                    raise MeetingError("Подключение остановлено до начала записи.")
                channel.send("start")
            elif kind == "deadline":
                if value is None:
                    # The browser already closed. Allow time to return metadata only.
                    deadline = min(deadline, time.monotonic() + 10) if not entered else time.monotonic() + 10
                else:
                    if not math.isfinite(value):
                        raise MeetingError("Неверное время окончания записи.")
                    deadline = min(value, time.monotonic() + 300)
                    entered = True
            elif kind == "result":
                return value
            elif kind == "error":
                raise MeetingError(value)
            else:
                raise MeetingError("Неизвестный ответ процесса записи.")
    except (BrokenPipeError, EOFError, ConnectionResetError) as exc:
        raise MeetingError("Процесс записи завершился до подтверждения результата.") from exc
    finally:
        try:
            _finish(process, isolated, close_job)
        finally:
            channel.close()
            if not process.is_alive():
                process.close()


def record_bounded(job, work, should_stop):
    lobby = max(0, int(os.environ.get("CALLREC_MEETING_LOBBY_SECONDS", "180")))
    return _supervise(job, work, should_stop, record, min(300, lobby + 100))
