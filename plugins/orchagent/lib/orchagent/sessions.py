"""Managed-session registry, live state, process → session lookup and the master heartbeat."""
import json
import os
import re
import time
from pathlib import Path

from . import store


def _registry_path(cfg):
    return cfg.state_dir / "managed.json"


def safe_id(session_id) -> str:
    """A session id as a file name: Claude Code's are UUIDs. Anything else (../queue/p1, a slash) is refused."""
    s = str(session_id or "")
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,127}", s) or ".." in s:
        raise ValueError(f"bad session id: {s!r}")
    return s


def _live_path(cfg, session_id):
    return cfg.state_dir / "live" / f"{safe_id(session_id)}.json"


def _desktop_meta():
    return Path.home() / ".config" / "Claude" / "claude-code-sessions"


def _cli_sessions():
    return Path.home() / ".claude" / "sessions"


def registry(cfg, write=True):
    return store.locked(_registry_path(cfg), [], write)


def desktop_cli_ids(desktop_ids):
    """Map CLI session id → desktop session id, for the given desktop ids."""
    out = {}
    for f in _desktop_meta().glob("*/*/local_*.json"):
        if f.stem in desktop_ids:
            try:
                out[json.loads(f.read_text()).get("cliSessionId")] = f.stem
            except Exception:
                pass
    return out


def desktop_id_for(cli_session_id):
    """The desktop app's session id (local_…) for a CLI session id, if the desktop app owns that session."""
    if not cli_session_id:
        return None
    for f in _desktop_meta().glob("*/*/local_*.json"):
        try:
            if json.loads(f.read_text()).get("cliSessionId") == cli_session_id:
                return f.stem
        except Exception:
            pass
    return None


def lineage(entry) -> set:
    """Every Claude session id a managed session has had: a resume (`--resume`, a woken background session)
    comes back under a new id, and the registry keeps the old ones in previousIds."""
    if not entry:
        return set()
    return {i for i in [entry.get("sessionId"), *(entry.get("previousIds") or [])] if i}


def managed_entry(cfg, session_id):
    """The active registry entry for a CLI session id (its current id, an id it had before a resume, or
    through its desktop session), else None."""
    if not session_id:
        return None
    reg = store.read(_registry_path(cfg), [])
    live = [e for e in reg if e.get("status") not in ("removed", "stopped", "retired")]
    for e in live:
        if e.get("sessionId") == session_id:
            return e
    for e in live:
        if session_id in (e.get("previousIds") or []):
            return e
    desk = {e["desktopId"]: e for e in live if e.get("desktopId")}
    if desk:
        m = desktop_cli_ids(set(desk))
        if session_id in m:
            return desk[m[session_id]]
    return None


def session_id_from_process():
    """The Claude Code session that owns this process, found by walking up the process tree.
    $ORCH_SESSION_ID overrides it (tests, scripts)."""
    env = os.environ.get("ORCH_SESSION_ID")
    if env and not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,127}", env):
        env = None
    if env:
        return env, None
    pid = os.getppid()
    for _ in range(12):
        f = _cli_sessions() / f"{pid}.json"
        if f.exists():
            try:
                return json.loads(f.read_text()).get("sessionId"), pid
            except Exception:
                return None, pid
        try:
            with open(f"/proc/{pid}/stat") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            break
        if pid <= 1:
            break
    return None, None


def is_print_mode(argv) -> bool:
    """True for a `claude -p` / `--print` command line: a headless run with no human at the keyboard."""
    if not argv or "claude" not in os.path.basename(argv[0]) and not any("claude" in a for a in argv[:2]):
        return False
    return any(a in ("-p", "--print") for a in argv[1:])


def headless_claude_ancestor(max_depth=6) -> bool:
    """Is this hook running under a `claude -p` process? (Hooks inherit no reliable marker for it.)
    $ORCH_HEADLESS=0|1 overrides the process-tree check."""
    env = os.environ.get("ORCH_HEADLESS")
    if env in ("0", "1"):
        return env == "1"
    pid = os.getppid()
    for _ in range(max_depth):
        try:
            argv = [a for a in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="ignore").split("\0") if a]
            if is_print_mode(argv):
                return True
            with open(f"/proc/{pid}/stat") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            return False
        if pid <= 1:
            return False
    return False


def live_update(cfg, session_id, **fields):
    if not session_id:
        return {}
    with store.locked(_live_path(cfg, session_id), {}) as d:
        d.update({k: v for k, v in fields.items() if v is not None})
        d["sessionId"] = session_id
        d["updatedAt"] = store.now()
        return dict(d)


def note_tool(cfg, session_id, call, keep=10):
    """Count this turn's tool calls and keep the last few, so a check-in can show a loop."""
    if not session_id:
        return
    with store.locked(_live_path(cfg, session_id), {}) as d:
        d["turnTools"] = int(d.get("turnTools") or 0) + 1
        d["recentTools"] = ((d.get("recentTools") or []) + [call])[-keep:]


def set_expect(cfg, session_id, what, by_epoch, now=None):
    """The master's expectation for a session ("phase 5 committed" by a time). When it falls due without a
    done report, the watcher sends a CHECKIN."""
    now = time.time() if now is None else now
    exp = {"what": what, "by": by_epoch, "setAt": now}
    live_update(cfg, session_id, expect=exp)
    return exp


def live_get(cfg, session_id) -> dict:
    if not session_id:
        return {}
    return store.read(_live_path(cfg, session_id), {})


def register(cfg, session_id, name, cwd, kind) -> dict:
    """Make a session managed. An active entry with the same project and name under another session id is
    taken to be the same work resumed under a new id: it is re-linked rather than duplicated."""
    project = cfg.project_of(cwd)
    with registry(cfg) as reg:
        e = next((x for x in reg if x.get("sessionId") == session_id), None)
        if e is None:
            e = next((x for x in reg if x.get("status") == "active" and x.get("project") == project
                      and x.get("name") == name and x.get("sessionId")), None)
            if e is not None:
                e.setdefault("previousIds", []).append(e["sessionId"])
                e["sessionId"] = session_id
                e.setdefault("history", []).append({"ts": store.now(), "event": "relinked"})
        if e is None:
            e = {"key": session_id[:10], "id": session_id[:8], "sessionId": session_id, "name": name,
                 "cwd": str(cwd), "project": project, "kind": kind, "createdAt": store.now()}
            reg.append(e)
        e.update({"status": "active", "name": name, "cwd": str(cwd)})
        out = dict(e)
    live_update(cfg, session_id, managed=True, managedName=name, cwd=str(cwd))
    return out


def unregister(cfg, session_id):
    with registry(cfg) as reg:
        for x in reg:
            if x.get("sessionId") == session_id:
                x["status"] = "removed"
    live_update(cfg, session_id, managed=False)


def active_entries(cfg):
    return [e for e in store.read(_registry_path(cfg), []) if e.get("status") == "active"]


def master_heartbeat(cfg):
    with store.locked(cfg.state_dir / "master.json", {}) as d:
        d["heartbeat"] = store.now()
        d["heartbeatEpoch"] = time.time()
        d["pid"] = os.getpid()


def master_alive(cfg, now: float | None = None) -> bool:
    d = store.read(cfg.state_dir / "master.json", {})
    t = d.get("heartbeatEpoch") or store.parse_ts(d.get("heartbeat"))
    if not t:
        return False
    age = (now if now is not None else time.time()) - t
    if d.get("pid"):
        from .queue import pid_alive
        if not pid_alive(d["pid"]):
            # the follower that wrote the heartbeat is gone: a desktop master re-arms it within seconds when its
            # Monitor expires, so only a short grace counts as alive
            return age < cfg.rearm_grace_seconds
    return age < cfg.master_stale_seconds
