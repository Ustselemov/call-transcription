"""Local WSL Docker metadata only. No database, recording or log is opened."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import stat
import subprocess


PROJECT = "CALLREC-assistant"
LABEL = "label=com.docker.compose.project=" + PROJECT
DATA_VOLUMES = {
    "transcription", "app_data", "clean_app_data", "meetings_data",
    "clean_meetings_data", "n8n_data",
}
DATABASES = {
    "chat.sqlite", "jobs.sqlite3", "database.sqlite", "CALLREC.sqlite3",
    "telegram.sqlite3", "imports.sqlite3", "ingest-jobs.sqlite3",
    "identities.sqlite3", "llm-usage.sqlite3", "backfill.sqlite3",
}
FORMAT = """{
  "name":{{json .Name}}, "image":{{json .Image}},
  "state":{{json .State.Status}},
  "health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},
  "log_path":{{json .LogPath}},
  "log_driver":{{json .HostConfig.LogConfig.Type}},
  "log_max_size":{{with .HostConfig.LogConfig.Config}}{{json (index . "max-size")}}{{else}}null{{end}},
  "log_max_file":{{with .HostConfig.LogConfig.Config}}{{json (index . "max-file")}}{{else}}null{{end}},
  "mounts":{{json .Mounts}}
}"""


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.DEVNULL, timeout=25
    ).strip()


def part_counts(path):
    # Return no meeting IDs, filenames or participant details.
    files, sizes = Counter(), Counter()
    for directory in path.iterdir():
        if directory.is_symlink() or not directory.is_dir():
            continue
        for f in directory.iterdir():
            if f.suffix not in (".webm", ".txt", ".json", ".md"):
                continue
            info = f.lstat()
            if stat.S_ISREG(info.st_mode):
                files[f.suffix] += 1
                sizes[f.suffix] += info.st_size
    return {"file_count": files, "bytes": sizes}


def local_metadata(path, transcription):
    dbs = {}
    for folder in (path, path / "publications", path / "meetings"):
        if folder != path and (folder.is_symlink() or not folder.is_dir()):
            continue
        for item in folder.iterdir():
            if item.name not in DATABASES:
                continue
            info = item.lstat()
            if stat.S_ISREG(info.st_mode):
                dbs[str(item.relative_to(path))] = info.st_size
    result = {"database_bytes": dbs}
    if transcription:
        for subdir in ("audio", "results"):
            folder = path / subdir
            if folder.is_dir() and not folder.is_symlink():
                result[subdir] = part_counts(folder)
    return result


def inventory():
    report = {"utc": datetime.now(timezone.utc).isoformat(),
              "containers": [], "volumes": {}, "audio_backups": {}}
    for cid in docker("ps", "-aq", "--filter", LABEL).splitlines():
        meta = json.loads(docker("inspect", "--format", FORMAT, cid))
        mounts = {}
        for mount in meta["mounts"]:
            dst = mount["Destination"]
            if mount["Type"] == "volume":
                mounts[dst] = mount["Name"]
            elif dst == "/recording-backup":
                backup = mount["Source"]
                mounts[dst] = backup
                if backup not in report["audio_backups"]:
                    try:
                        report["audio_backups"][backup] = part_counts(Path(backup))
                    except OSError as exc:
                        report["audio_backups"][backup] = {"error": type(exc).__name__}
        meta["mounts"] = mounts
        report["containers"].append(meta)
    for name in docker("volume", "ls", "-q", "--filter", LABEL).splitlines():
        label = name.removeprefix(PROJECT + "_")
        vol = report["volumes"][name] = {
            "running_users": docker("ps", "--filter", "volume=" + name,
                                    "--format", "{{.Names}}").splitlines()
        }
        if label in DATA_VOLUMES:
            path = docker("volume", "inspect", "--format", "{{.Mountpoint}}", name)
            if not path or not Path(path).is_absolute():
                vol["error"] = "MountpointUnavailable"
                continue
            try:
                vol.update(local_metadata(Path(path), label == "transcription"))
            except OSError as exc:
                vol["error"] = type(exc).__name__
    return report


if __name__ == "__main__":
    try:
        print(json.dumps(inventory(), indent=2, sort_keys=True))
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        raise SystemExit(1)
