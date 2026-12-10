"""Incremental, append-only second copy of the guest's WebM recordings."""
import errno
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path


class AudioConflict(ValueError):
    """Copies contain different data. Preserve both for inspection."""


BLOCK = 256 * 1024
CAPTURE_METADATA = ("capture-complete.json", "capture-start.json", "capture-events.jsonl")


def check_recording_space(work):
    """Warn early while continuing to save all available audio."""
    roots = [work]
    archive = os.environ.get("CALLREC_MEETING_AUDIO_BACKUP")
    if archive:
        roots.append(Path(archive))
    marker = work / "audio-low-space"
    try:
        # Two hours of 64 kbit/s audio need ~58 MB per copy.
        if any(shutil.disk_usage(root).free < 128 * 1024**2 for root in roots):
            if not marker.exists():
                marker.touch()
        else:
            marker.unlink(missing_ok=True)
    except OSError as exc:
        _warning(work, exc)


def directory_sync(path):
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(fd)


def _archive(work):
    root = os.environ.get("CALLREC_MEETING_AUDIO_BACKUP")
    if not root:
        return None
    if not re.fullmatch(r"[a-f0-9]{32}", work.name):
        raise ValueError("Invalid recording directory")
    if not Path(root).is_dir():
        raise FileNotFoundError("Audio backup mount unavailable")
    folder = Path(root) / work.name
    if folder.is_symlink() or work.is_symlink():
        raise AudioConflict("Unexpected link in recording directory")
    if not folder.exists():
        folder.mkdir(exist_ok=True)
        directory_sync(folder.parent)
    return folder


def _part(path):
    return re.fullmatch(r"part-\d{2,}\.webm", path.name) and not path.is_symlink()


def _warning(work, exc):
    message = "Копия аудио требует проверки (" + type(exc).__name__ + ")."
    marker = work / "audio-backup-error"
    try:
        if marker.is_file() and marker.read_text(encoding="utf-8") == message:
            return
        marker.write_text(message, encoding="utf-8")
    except OSError:
        pass
    print(message, file=sys.stderr, flush=True)


def _prefix(source, target, length):
    source.seek(0)
    target.seek(0)
    while length:
        chunk = source.read(min(BLOCK, length))
        if not chunk or chunk != target.read(len(chunk)):
            raise AudioConflict("Копии записи различаются. Оба файла сохранены.")
        length -= len(chunk)


def _copy_to(source, dest, length):
    """Extend to an exact source prefix without ever truncating existing bytes."""
    created = not dest.exists()
    with source.open("rb") as src, dest.open("x+b" if created else "r+b") as dst:
        existing = os.fstat(dst.fileno()).st_size
        _prefix(src, dst, min(length, existing))
        left = length - existing
        while left > 0:
            block = src.read(min(left, BLOCK))
            if not block:
                raise OSError("Исходный аудиофайл короче ожидаемого.")
            dst.write(block)
            left -= len(block)
        if created or length > existing:
            dst.flush()
            os.fsync(dst.fileno())
            _prefix(src, dst, length)
    if created:
        directory_sync(dest.parent)


def _copy_metadata(source, dest):
    """Keep the original timing evidence together with the retained audio."""
    if source.is_symlink() or dest.is_symlink():
        raise AudioConflict("Некорректный путь к данным записи.")
    if not source.is_file():
        return
    if dest.exists():
        if source.read_bytes() != dest.read_bytes():
            raise AudioConflict("Данные о времени записи различаются. Сохранены обе версии.")
        return
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as file:
        temp = Path(file.name)
    try:
        _copy_to(source, temp, source.stat().st_size)
        os.replace(temp, dest)
        directory_sync(dest.parent)
    finally:
        temp.unlink(missing_ok=True)


def _copy_timestamp(source, dest):
    stamp = source.stat().st_mtime_ns
    try:
        os.utime(dest, ns=(stamp, stamp))
    except OSError as exc:
        # A Windows bind mount can allow fsync and readback while denying the
        # container UID permission to set a file's timestamps explicitly.
        if exc.errno not in (errno.EPERM, errno.EACCES):
            raise


def mirror_chunk(work, path, offset_bytes, chunk_bytes):
    """Called for the same absolute offset even when a primary flush fails."""
    try:
        archive = _archive(work)
        if archive is None:
            return False
        dest = archive / path.name
        if path.parent != work or not _part(path) or not _part(dest) or offset_bytes < 0:
            raise AudioConflict("Некорректный путь к аудиофайлу.")
        size = dest.stat().st_size if dest.exists() else 0
        if size < offset_bytes:
            _copy_to(path, dest, offset_bytes)
        created = not dest.exists()
        with dest.open("x+b" if created else "r+b") as stream:
            stream.seek(offset_bytes)
            overlap = stream.read(len(chunk_bytes))
            if not chunk_bytes.startswith(overlap):
                raise AudioConflict("Копии записи различаются.")
            if len(overlap) < len(chunk_bytes):
                stream.write(chunk_bytes[len(overlap):])
            stream.flush()
            os.fsync(stream.fileno())
        if created:
            directory_sync(archive)
        return True
    except (OSError, ValueError) as exc:
        _warning(work, exc)
        return False


def sync_audio(work):
    """Seed or verify the archive from a frozen primary, preserving longer copies."""
    archive = _archive(work)
    if archive is None:
        return
    for source in sorted(work.glob("part-*.webm")):
        dest = archive / source.name
        if not _part(source) or not _part(dest):
            raise AudioConflict("Некорректный путь к аудиофайлу.")
        size = source.stat().st_size
        _copy_to(source, dest, size)
        if dest.stat().st_size == size:
            _copy_timestamp(source, dest)
    for name in CAPTURE_METADATA:
        _copy_metadata(work / name, archive / name)


def restore_audio(work):
    """Reconcile a stopped capture before ASR. Divergent copies require review."""
    try:
        archive = _archive(work)
        if archive is None:
            return
        parts = sorted(archive.glob("part-*.webm"))
    except OSError as exc:
        _warning(work, exc)
        return
    work.mkdir(parents=True, exist_ok=True)
    for source in parts:
        dest = work / source.name
        if not _part(source) or not _part(dest):
            raise AudioConflict("Некорректный путь к аудиофайлу.")
        try:
            size = source.stat().st_size
            grows = not dest.exists() or dest.stat().st_size < size
            if grows:
                _copy_to(source, dest, size)
                _copy_timestamp(source, dest)
        except OSError as exc:
            _warning(work, exc)
            raise
    for name in CAPTURE_METADATA:
        if not (work / name).exists():
            _copy_metadata(archive / name, work / name)
    try:
        sync_audio(work)
    except OSError as exc:
        _warning(work, exc)
    else:
        (work / "audio-backup-error").unlink(missing_ok=True)
