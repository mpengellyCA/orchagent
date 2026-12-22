"""Locked JSON read-modify-write, shared by every writer (hooks, CLI, server)."""
import datetime as dt
import fcntl
import json
import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path


def tmp_for(path) -> Path:
    """A temp file next to `path`, unique per process, thread and call: two writers never share one."""
    path = Path(path)
    return path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")


def dumps(obj, indent=None) -> str:
    """JSON that can be written as UTF-8. Half of a surrogate pair, which a tool's input may hold, stays an escape."""
    text = json.dumps(obj, indent=indent, ensure_ascii=False)
    try:
        text.encode()
        return text
    except UnicodeEncodeError:
        return json.dumps(obj, indent=indent)


def replace_json(path, obj, indent=1):
    """Write JSON atomically (readers see the old file or the new one, never half of one)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_for(path)
    try:
        tmp.write_text(dumps(obj, indent))
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def cut(text, n) -> str:
    """`text` in at most `n` characters. A cut shows as "…", as nothing may look complete that isn't."""
    return text if len(text) <= n else text[: n - 1] + "…"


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
            replace_json(path, obj)


def read(path, default):
    """Unlocked read; writers replace files atomically, so a reader never sees half a file."""
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def write(path, obj):
    replace_json(path, obj)
