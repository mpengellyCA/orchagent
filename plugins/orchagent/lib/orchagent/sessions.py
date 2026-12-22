"""Managed-session registry, live state, process → session lookup and the master heartbeat."""
import json
import os
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

from . import store


# what a running Claude Code (2.1.356) puts into its children's environment. The rest of CLAUDE_* is the user's: settings
# such as CLAUDE_CONFIG_DIR, CLAUDE_CODE_USE_BEDROCK or the models
_CLAUDES_OWN = re.compile(r"AI_AGENT|CLAUDECODE\w*|CLAUDE_(?:PID|EFFORT|JOB_DIR|PROJECT_DIR|ENV_FILE|(?:PLUGIN|SESSION|AGENT)_\w+)|"
                          r"CLAUDE_CODE_(?:ENTRYPOINT\w*|EXECPATH|SSE_PORT|(?:CHILD|SESSION|PARENT|MESSAGING|PERSONS|STARTER|REMOTE)_\w+)")


def without_claude(env) -> dict:
    """An environment without what marks a process as run by a Claude session: for a Claude of its own."""
    return {k: v for k, v in env.items() if not _CLAUDES_OWN.fullmatch(k)}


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


REBUILT = "registry-rebuilt.json"  # what to tell the user after that, until it is told


def _read_registry(cfg):
    """The entries, or None if the file is damaged. FileNotFoundError or another OSError if it can't be opened."""
    text = _registry_path(cfg).read_bytes()
    try:
        reg = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return reg if isinstance(reg, list) and all(isinstance(e, dict) for e in reg) else None


def _from_live(cfg) -> list:
    """The entries as the managed sessions' own live state has them (see hook.py), for when the registry is lost."""
    found = {}
    states = [store.read(p, None) for p in (cfg.state_dir / "live").glob("*.json")]
    states = [d for d in states if isinstance(d, dict) and d.get("managed") is True and d.get("sessionId")]
    for d in sorted(states, key=lambda d: str(d.get("updatedAt"))):
        sid, e = d["sessionId"], _entry_from(cfg, d)
        if e:
            ids = lineage(found.get(e.get("key"))) | lineage(e)
            found[e.get("key")] = {**e, "previousIds": sorted(ids - {sid})}
    return list(found.values())


def _entry_from(cfg, d):
    """The active entry that one session's live state tells of, or None."""
    sid, e = d["sessionId"], d.get("managedEntry")
    if not isinstance(e, dict):  # from before 0.3.0
        cwd = str(d.get("cwd") or "")
        if cwd == str(cfg.state_dir):  # the inbox agent
            return None
        e = {"key": sid[:10], "id": sid[:8], "name": d.get("managedName") or sid[:8], "cwd": cwd,
             "project": cfg.project_of(cwd), "kind": "joined", "createdAt": store.now()}
    if e.get("kind") == "inbox":
        return None
    # the changed-code baselines (review._save); without them HEAD must not pass for one
    bases = {**(e.get("review") or {}), **(d.get("reviewBases") or {})}
    if "review" not in e and not bases:
        e["reviewLost"] = True
    return {**e, "review": bases, "sessionId": sid, "previousIds": sorted(lineage(e) - {sid}), "status": "active"}


def entries(cfg) -> list:
    """The registry, unlocked. When it is damaged or gone: what the sessions' live state says."""
    try:
        reg = _read_registry(cfg)
    except OSError:
        reg = None
    return _from_live(cfg) if reg is None else reg


@contextmanager
def registry(cfg, write=True):
    """The entries under the registry's lock, saved on exit when write=True. A damaged file is never overwritten: it is
    kept aside, and the registry is rebuilt. OSError if it can't be opened."""
    path = _registry_path(cfg)
    with store.lock(path):
        if not write:
            yield entries(cfg)
            return
        try:
            reg, kept = _read_registry(cfg), path.with_name(f"{path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        except FileNotFoundError:
            reg, kept = None, None
        if reg is None:
            reg = _from_live(cfg)
            if kept:
                path.replace(kept)
            if kept or reg:
                store.write(path, reg)
                store.write(cfg.state_dir / REBUILT, {"at": store.now(), "sessions": len(reg), "kept": str(kept) if kept else None})
        yield reg
        store.write(path, reg)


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


def for_live(entry) -> dict:
    """What a session's live state keeps of its entry, to rebuild the registry from (_from_live)."""
    return {**{k: v for k, v in entry.items() if k not in ("history", "needsShown", "wakeMail")},
            "review": {repo: {k: r[k] for k in ("base", "since", "seen") if k in r}
                       for repo, r in (entry.get("review") or {}).items()}}


def _process_left(cfg, entry) -> bool:
    """May the process of a session that orchAgent runs still be there?"""
    own = entry.get("process") or {}
    if is_running(own.get("pid"), own.get("started")) or any(running_processes(cfg, i) for i in lineage(entry)):
        return True
    from . import tmux_sessions
    return entry.get("kind") == "tmux" and tmux_sessions.may_exist(entry)


def release(cfg, x):
    """A session was stopped, retired or removed (`x`: its entry, in the registry's lock): _from_live must not bring it
    back, under any id it had. While orchAgent's own process of it is still running it would, so that a lost registry
    doesn't set it free: then the watcher does this once it has ended."""
    if unattended(x) and _process_left(cfg, x):
        x["releasing"] = True
        return
    x.pop("releasing", None)
    for i in lineage(x):
        if _live_path(cfg, i).exists():
            # `stopped`: managed again as soon as it runs (resumed)
            live_update(cfg, i, managed=False, stopped=unattended(x) and x.get("status") == "stopped")


def finish_release(cfg, key):
    e = next((x for x in entries(cfg) if x.get("key") == key and x.get("releasing")), None)
    if not e or e.get("status") != "active" and _process_left(cfg, e):
        return
    with registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key and x.pop("releasing", None) and x.get("status") != "active":
                release(cfg, x)


def releasing(cfg, session_id) -> bool:
    return any(e.get("releasing") and session_id in lineage(e) for e in entries(cfg))


def resumed(cfg, session_id, save=True):
    """For a hook of a session that managed_entry doesn't know: the entry of a stopped session that runs again, made active,
    whoever reopened it and whether or not the registry still has it. Else None."""
    live = live_get(cfg, session_id)

    def mine(x):
        return unattended(x) and session_id in lineage(x)
    if not live.get("stopped") and not any(mine(x) and x.get("status") == "stopped" for x in entries(cfg)):
        return None
    lost = {**live, "sessionId": session_id}
    if not save:
        return _entry_from(cfg, lost)
    try:
        with registry(cfg) as reg:
            x = next((x for x in reg if mine(x)), None)
            if x is None:
                x = _entry_from(cfg, lost)
                if not x:
                    return None
                reg[:] = [y for y in reg if y.get("key") != x["key"]] + [x]
            elif x.get("status") not in ("stopped", "active"):
                return None  # retired or removed since
            x["status"] = "active"
            x.pop("releasing", None)
            x.setdefault("history", []).append({"ts": store.now(), "event": "runs again"})
            x = dict(x)
    except OSError:  # it can't be opened
        x = _entry_from(cfg, lost)
    live_update(cfg, session_id, managed=True, stopped=False)
    return x


def unattended(entry) -> bool:
    """Does nobody normally sit at this session? orchAgent runs it itself, in the background or in tmux."""
    return (entry or {}).get("kind") in ("background", "tmux")


ADOPT_SECONDS = 600  # a launched or woken background session claims its entry within this


def _under(path, base):
    p, b = os.path.realpath(str(path)), os.path.realpath(str(base))
    return p == b or p.startswith(b.rstrip("/") + "/")


def _adopt(cfg, key, session_id, how, launching=None):
    """Write a session id into the entry it belongs to (the old id, if any, joins previousIds). With
    `launching` (a launch/wake adoption), only if that launch is still waiting to be claimed: two sessions
    racing for it can't both have it."""
    with registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                if launching is not None and x.get("launchingAt") != launching:
                    return None  # claimed meanwhile (or settled by `claude agents`)
                if x.get("sessionId") and x["sessionId"] != session_id:
                    x["previousIds"] = [i for i in x.get("previousIds") or [] if i != session_id] + [x["sessionId"]]
                x["sessionId"] = session_id
                x.pop("launchingAt", None)
                x.pop("launchingCwd", None)
                x.setdefault("history", []).append({"ts": store.now(), "event": f"adopted ({how})"})
                adopted = dict(x)
                break
        else:
            return None
    from . import mailbox  # mail sent to it under its old id while it was being woken follows it
    mailbox.gather(cfg, lineage(adopted), session_id)
    return adopted


def managed_entry(cfg, session_id, cwd=None):
    """The active registry entry for a CLI session id: its current id, an id it had before a resume, its
    desktop session (the id is recorded then), or, given the call's cwd, a background session launched or
    woken in that folder in the last few minutes whose id isn't known yet (it is gated from its first call,
    not from whenever `claude agents` reports it). Else None.

    Only a hook passes `cwd`, for its own session: then the process it runs in is looked at too."""
    if not session_id:
        return None
    reg = entries(cfg)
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
            e = desk[m[session_id]]
            return _adopt(cfg, e["key"], session_id, "desktop") or e if e.get("key") else e
    e = _in_own_process(live) if cwd else None
    if e:
        return _adopt(cfg, e["key"], session_id, "switched in the app") or e
    inbox = inbox_agent_entry(session_id)
    if inbox:
        return inbox
    if cwd:
        now = time.time()
        pending = sorted((e for e in live if e.get("launchingAt") and now - e["launchingAt"] < ADOPT_SECONDS
                          and _under(cwd, e.get("launchingCwd") or e.get("cwd") or "/")),
                         key=lambda e: e["launchingAt"])
        if pending and pending[0].get("key") and _new_since(cfg, session_id, pending[0]["launchingAt"]):
            return _adopt(cfg, pending[0]["key"], session_id, "launch", launching=pending[0]["launchingAt"])
    return None


def _in_own_process(entries):
    """The entry whose tmux session's Claude process runs this hook: /clear and /resume switch the conversation, and
    so the session id, within one process. Another Claude started from inside it is a process of its own."""
    recorded = [e for e in entries if e.get("kind") == "tmux" and e.get("process")]
    # a hook's parent is Claude, or a shell between them. Not further up: a nested Claude whose command line
    # doesn't say so would be passed over, and its session taken for this one
    pid = claude_ancestor_pid(max_depth=2) if recorded else None
    process = {"pid": pid, "started": process_started(pid)} if pid else None
    return next((e for e in recorded if e["process"] == process), None)


def follow_switch(cfg, entry, session_id):
    """For a SessionStart hook: when the user went back to an earlier conversation of this tmux session, make its
    id the current one again. Other hooks under an earlier id may be late ones."""
    if entry.get("kind") == "tmux" and entry.get("sessionId") != session_id and _in_own_process([entry]):
        return _adopt(cfg, entry["key"], session_id, "switched in the app") or entry
    return entry


def record_process(cfg, key):
    """Note this process as the one the session's Claude runs in (`orch _exec` becomes it). ValueError if the
    session isn't active: its hooks would ignore it, so it would run ungated."""
    started = process_started(os.getpid())
    with registry(cfg) as reg:
        e = next((x for x in reg if x.get("key") == key and x.get("status") == "active"), None)
        if not e or not started:
            raise ValueError(f"session {key} is not registered as active" if started else "can't read /proc")
        e["process"] = {"pid": os.getpid(), "started": started}


def process_started(pid):
    """A process's start time, in clock ticks since boot (field 22 of its stat), or None. With the pid it names one
    process: pids are reused."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def is_running(pid, started) -> bool:
    """Is this still the process that had `pid` and started then?"""
    return bool(pid and started) and process_started(pid) == started


def running_processes(cfg, session_id) -> list:
    """The Claude processes a conversation is open in, wherever they are, as their hooks reported them."""
    return _running(live_get(cfg, session_id))


def _running(live, other_than=None):
    return [p for p in live.get("processes") or [] if p["pid"] != other_than and is_running(**p)]


def running_pid(cfg, session_id):
    """The pid of one of them, or None when the conversation has ended or its processes died."""
    return next((p["pid"] for p in running_processes(cfg, session_id)), None)


def _new_since(cfg, session_id, t):
    """Did this session start after time t? Only such a session can be the one just launched or woken: the
    master that ran `orch launch` in the same folder, or another session working there, is older."""
    d = store.read(_live_path(cfg, session_id), {})
    if not d:
        return True  # its first hook call
    first = d.get("firstSeenAt")
    return isinstance(first, (int, float)) and first >= t - 2


def inbox_agent_entry(session_id):
    """The dashboard's fallback inbox agent (`claude -p` started by the dispatcher with ORCH_INBOX_AGENT in its
    environment, which its hooks inherit) runs outside any project: it is gated as a managed session of its own
    kind. The variable only ever adds checks."""
    mode = os.environ.get("ORCH_INBOX_AGENT")
    if mode not in ("read-only", "approved"):
        return None
    return {"key": None, "id": None, "name": "inbox agent", "kind": "inbox", "mode": mode,
            "sessionId": session_id, "project": None, "status": "active"}


def resolve_desktop(cfg):
    """Record the CLI session id of desktop entries that don't have one yet (the watcher and `orch` need it)."""
    reg = entries(cfg)
    missing = {e["desktopId"]: e for e in reg if e.get("desktopId") and not e.get("sessionId")
               and e.get("status") == "active" and e.get("key")}
    if not missing:
        return 0
    found = desktop_cli_ids(set(missing))
    for cli_id, desk in found.items():
        if cli_id:
            _adopt(cfg, missing[desk]["key"], cli_id, "desktop")
    return len(found)


def session_id_from_process():
    """The Claude Code session that owns this process, found by walking up the process tree.
    $ORCH_SESSION_ID overrides it (tests, scripts)."""
    env = os.environ.get("ORCH_SESSION_ID")
    if env and not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,127}", env):
        env = None
    if env:
        return env, None
    pid = os.getppid()
    by_pid = None
    for _ in range(12):
        f = _cli_sessions() / f"{pid}.json"
        if f.exists():
            try:
                return json.loads(f.read_text()).get("sessionId"), pid
            except Exception:
                return None, pid
        if by_pid is None:
            by_pid = _live_claude_pids(cfg_dir=None)
        if pid in by_pid:  # a background session isn't in ~/.claude/sessions: its hooks recorded its pid
            return by_pid[pid], pid
        try:
            with open(f"/proc/{pid}/stat") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            break
        if pid <= 1:
            break
    return None, None


def _live_claude_pids(cfg_dir=None):
    """{claude pid: session id} from live state, for sessions that haven't ended."""
    try:
        from . import config
        cfg = config.load()
    except Exception:
        return {}
    out = {}
    for f in (cfg.state_dir / "live").glob("*.json"):
        d = store.read(f, {})
        if d.get("claudePid") and d.get("state") != "ended" and d.get("sessionId"):
            out[int(d["claudePid"])] = d["sessionId"]
    return out


# where Claude Code's program or script lives when its file isn't called `claude`: the native install's versions,
# the desktop app's remote copy, and the npm packages run by node
_CLAUDE_PATHS = re.compile(r"/claude/versions/[^/]+$|/\.claude/remote/ccd-cli/[^/]+$|/claude-(code|agent-sdk)/cli\.js$")


def _claude_file(path) -> bool:
    path = path.removesuffix(" (deleted)")  # /proc's mark on a program that was updated while running
    return os.path.basename(path) in ("claude", "claude.exe", ".claude-wrapped") or bool(_CLAUDE_PATHS.search(path))


def _configured_claude():
    """The program behind the config's claude_bin, or None. Not when that is called `claude`: then its processes are
    known by that name, and the program behind it may be a launcher that starts others too."""
    from . import config
    try:
        path = shutil.which(os.environ.get("ORCH_CLAUDE") or config.load().claude_bin)
    except config.NotConfigured:
        return None
    return os.path.realpath(path) if path and not _claude_file(path) else None


def is_claude_process(argv, exe="") -> bool:
    """Is this command line (and program file) Claude Code? Not anything that only has "claude" in its name."""
    if not argv:
        return False
    # "claude bg-spare": Claude Code renames some of its processes
    if argv[0].startswith("claude ") or _claude_file(argv[0]) or _claude_file(exe):
        return True
    own = _configured_claude()
    if own and own in (exe.removesuffix(" (deleted)"), os.path.isabs(argv[0]) and os.path.realpath(argv[0])):
        return True
    name = os.path.basename(argv[0])
    if name in ("node", "nodejs", "bun"):
        inline = r"-e|-p|--eval|--print"
        if any(_CLAUDE_PATHS.search(a) for a in argv[1:]):  # an option's value may come before the script
            return True
    elif re.fullmatch(r"python[\d.]*", name):
        inline = r"-m|-[A-Za-z]*c"
    elif name in ("sh", "bash", "dash", "zsh"):
        inline = r"-[A-Za-z]*c"
    else:
        return False
    for a in argv[1:]:
        if not a.startswith("-"):
            return _claude_file(a) or bool(own) and os.path.realpath(a) == own
        if re.fullmatch(inline, a):  # code or a module follows, not a script
            return False
    return False


def claude_ancestor_pid(max_depth=6):
    """The nearest ancestor process that is Claude Code (a hook runs under it, possibly through a shell)."""
    pid = os.getppid()
    for _ in range(max_depth):
        try:
            argv = [a for a in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="ignore").split("\0") if a]
            try:
                exe = os.readlink(f"/proc/{pid}/exe")
            except OSError:  # another user's process
                exe = ""
            if is_claude_process(argv, exe):
                return pid
            with open(f"/proc/{pid}/stat") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except Exception:
            return None
        if pid <= 1:
            return None
    return None


def in_claude() -> bool:
    """Run by Claude? Its variable can be unset by the caller, so the parent processes count too, all of them. A
    process detached from them isn't seen: the permission gate is what holds a managed session."""
    return bool(os.environ.get("CLAUDECODE")) or claude_ancestor_pid(max_depth=64) is not None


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
    with store.locked(_live_path(cfg, session_id), {}, sync=False) as d:
        return _update_live(d, session_id, fields)


def _update_live(d, session_id, fields):
    d.update({k: v for k, v in fields.items() if v is not None})
    if fields.get("claudePid") and fields.get("claudeStarted"):
        # claudePid is the latest one; the user may have the same conversation open in a terminal too
        d["processes"] = _running(d, fields["claudePid"]) + [{"pid": fields["claudePid"],
                                                              "started": fields["claudeStarted"]}]
    d["sessionId"] = session_id
    d["updatedAt"] = store.now()
    d.setdefault("firstSeenAt", time.time())
    return dict(d)


def session_ended(cfg, session_id, ended_pid, **fields):
    """The conversation was closed in process `ended_pid`. It has ended unless another process still has it open: then
    the live state stays that one's."""
    with store.locked(_live_path(cfg, session_id), {}, sync=False) as d:
        d["processes"] = _running(d, ended_pid)
        if d["processes"]:
            d["claudePid"], d["claudeStarted"] = d["processes"][-1]["pid"], d["processes"][-1]["started"]
        else:
            _update_live(d, session_id, {**fields, "state": "ended"})


def turn_interrupted(cfg, session_id, turn_started_at):
    """Escape ended a turn, for which Claude Code runs no Stop hook. Nothing changes if another turn has begun."""
    with store.locked(_live_path(cfg, session_id), {}, sync=False) as d:
        if d.get("state") in ("busy", "needs_input") and d.get("turnStartedAt") == turn_started_at:
            d.update(state="idle", tool="", needs="", turnEndedAt=store.now(), updatedAt=store.now())


def note_tool(cfg, session_id, call, keep=10):
    """Count this turn's tool calls and keep the last few, so a check-in can show a loop."""
    if not session_id:
        return
    with store.locked(_live_path(cfg, session_id), {}, sync=False) as d:
        d["turnTools"] = int(d.get("turnTools") or 0) + 1
        d["recentTools"] = ((d.get("recentTools") or []) + [call])[-keep:]


def tool_refused(cfg, session_id, tool_at):
    """The call recorded at `tool_at` won't run: it is no longer the current tool, unless another took its place."""
    with store.locked(_live_path(cfg, session_id), {}, sync=False) as d:
        if d.get("toolAt") == tool_at:
            d.update(tool="", updatedAt=store.now())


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
            # only a session that has gone (ended, or quiet for 10 minutes), and of the same kind: a running
            # background session's entry (with its grants and reviewed code) isn't taken over by a namesake
            e = next((x for x in reg if x.get("status") == "active" and x.get("project") == project
                      and x.get("name") == name and x.get("sessionId") and x.get("kind") == kind
                      and _gone(cfg, x)), None)
            if e is not None:
                e.setdefault("previousIds", []).append(e["sessionId"])
                e["sessionId"] = session_id
                e.setdefault("history", []).append({"ts": store.now(), "event": "relinked"})
        if e is None:
            e = {"key": session_id[:10], "id": session_id[:8], "sessionId": session_id, "name": name,
                 "cwd": str(cwd), "project": project, "kind": kind, "createdAt": store.now()}
            reg.append(e)
        e.update({"status": "active", "name": name, "cwd": str(cwd)})
        e.pop("closing", None)  # it was retired, and is back
        e.pop("releasing", None)
        out = dict(e)
    live_update(cfg, session_id, managed=True, stopped=False, managedName=name, managedEntry=for_live(out), cwd=str(cwd))
    return out


def _gone(cfg, entry, quiet=600):
    d = store.read(_live_path(cfg, entry.get("sessionId")), {})
    if d.get("state") == "ended":
        return True
    at = store.parse_ts(d.get("updatedAt"))
    return not at or time.time() - at > quiet


def unregister(cfg, session_id):
    ids = {session_id}
    with registry(cfg) as reg:
        for x in reg:
            if x.get("sessionId") == session_id:
                x["status"] = "removed"
                ids |= lineage(x)
    for i in ids:  # at once, though it is running: it asked to be let go
        if i == session_id or _live_path(cfg, i).exists():
            live_update(cfg, i, managed=False, stopped=False)


def registry_ok(cfg) -> bool:
    """Can it be read?"""
    try:
        return _read_registry(cfg) is not None
    except FileNotFoundError:
        return True
    except OSError:
        return False


def active_entries(cfg):
    return [e for e in entries(cfg) if e.get("status") == "active"]


def master_session() -> dict:
    """The Claude session that runs this process (`orch watch`), as master_heartbeat records it."""
    sid, pid = session_id_from_process()
    return {"sessionId": sid, "claudePid": pid, "claudeStarted": process_started(pid) if pid else None}


def is_master(cfg, session_id) -> bool:
    """For a hook: is its session the master, with its `orch watch` running? /clear gives the master a new id in the
    same process."""
    d = store.read(cfg.state_dir / "master.json", {})
    if not isinstance(d, dict) or not master_alive(cfg):
        return False
    if d.get("sessionId") == session_id:
        return True
    pid = d.get("claudePid")
    return bool(pid) and claude_ancestor_pid(max_depth=2) == pid and is_running(pid, d.get("claudeStarted"))


def _asleep() -> float:
    """How long this machine has been suspended since it started, in seconds."""
    boot = getattr(time, "CLOCK_BOOTTIME", None)  # Linux: it counts on during a suspend, the monotonic clock doesn't
    return time.clock_gettime(boot) - time.clock_gettime(time.CLOCK_MONOTONIC) if boot is not None else 0


def master_heartbeat(cfg, session=None):
    """`session`: master_session(). Written each time, as the master may write its title over the file."""
    path = cfg.state_dir / "master.json"
    with store.locked(path, {}, write=False) as d:
        d = d if isinstance(d, dict) else {}  # a damaged file is written over
        d.update(session or {})
        d["heartbeat"] = store.now()
        d["heartbeatEpoch"] = time.time()
        d["asleep"] = _asleep()
        d["pid"] = os.getpid()
        store.write(path, d)


def master_alive(cfg, now: float | None = None) -> bool:
    return (now if now is not None else time.time()) < master_alive_until(cfg)


def master_alive_until(cfg) -> float:
    """When the master counts, or began to count, as offline; 0 if there never was one."""
    d = store.read(cfg.state_dir / "master.json", {})
    if not isinstance(d, dict):
        return 0
    t = d.get("heartbeatEpoch")
    if type(t) not in (int, float) or not 0 < t < 1e12:  # not a time: text, NaN, infinity
        t = store.parse_ts(d.get("heartbeat"))
    if not t:
        return 0
    if type(d.get("asleep")) in (int, float):  # the time asleep since then doesn't count: nobody could send a heartbeat
        t += max(0, _asleep() - d["asleep"])
    if type(d.get("pid")) is int and d["pid"]:
        from .queue import pid_alive
        if not pid_alive(d["pid"]):
            # the follower that wrote the heartbeat is gone: a desktop master re-arms it within seconds when its
            # Monitor expires, so only a short grace counts as alive
            return t + cfg.rearm_grace_seconds
    return t + cfg.master_stale_seconds
