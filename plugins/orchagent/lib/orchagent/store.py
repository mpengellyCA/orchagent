"""Locked JSON read-modify-write, shared by every writer (hooks, CLI, server)."""
import datetime as dt
import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def parse_ts(ts) -> float | None:
    """Epoch seconds for an ISO timestamp written by now(), else None."""
    try:
        return dt.datetime.fromisoformat(str(ts)).timestamp()
    except (TypeError, ValueError):
        return None


@contextmanager
def locked(path, default, write=True):
    """Yield the JSON in `path` (or `default`) under an exclusive lock; save it on exit when write=True."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name("." + path.name + ".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            obj = json.loads(path.read_text()) if path.exists() else default
        except Exception:
            obj = default
        yield obj
        if write:
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
            tmp.replace(path)


def read(path, default):
    """Unlocked read; writers replace files atomically, so a reader never sees half a file."""
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(path)
