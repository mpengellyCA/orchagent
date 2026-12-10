"""Locked access to the dashboard's inbox and session-request lists in state_dir (server and dispatcher).

`init(cfg)` must run before use; it points DATA/INBOX/REQUESTS at the configured state directory.
"""
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from orchagent import store as _store  # noqa: E402

DATA = INBOX = REQUESTS = None
AGENT_SENDERS = ("agent", "master", "orchAgent")


def init(cfg):
    global DATA, INBOX, REQUESTS
    DATA = Path(cfg.state_dir)
    INBOX = DATA / "inbox.json"
    REQUESTS = DATA / "session-requests.json"


def now():
    return _store.now()


@contextmanager
def locked_list(path, write=True):
    with _store.locked(path, [], write) as items:
        yield items


def inbox(write=True):
    return locked_list(INBOX, write)


def requests(write=True):
    return locked_list(REQUESTS, write)


def read():
    return _store.read(INBOX, [])


def find(msgs, mid):
    return next((m for m in msgs if m.get("id") == mid), None)


def is_user(entry):
    """Thread entries from the human: anything not written by an agent (older installs used a personal id)."""
    return (entry or {}).get("from") not in AGENT_SENDERS
