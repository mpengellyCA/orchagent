"""Managed sessions in orchAgent's tmux server: launch, deliver mail, reopen, close.

A message waits in the session's mailbox. A busy session gets it from its Stop hook. In an idle one, one short
line is typed, and the UserPromptSubmit hook attaches the mail to it."""
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import automode, launcher, mailbox, queue, sessions, store, tmuxctl

log = logging.getLogger(__name__)
BUSY = ("busy", "needs_input")
QUIET_SECONDS = 60      # "busy" without a hook call for this long may be a turn the user ended with Escape
TURN_SECONDS = 600      # how long a started process or typed line may take to begin its turn
STOP_SECONDS = 10       # how long Claude may take to shut down
INTERRUPT_SECONDS = 5   # how long Escape may take to bring the prompt back
LOCK_SECONDS = 10
CLOSE_SECONDS = 7200
READ_SECONDS = 600      # how long a retired session stays open after the user last used its tab
AWAY_SECONDS = 30       # without input this long, a tab that isn't focused is one the user left open
STUCK_SECONDS = 300     # how long mail may wait for an idle session whose prompt isn't free
TRUST = "Claude Code asks whether to trust the folder it was started in, and only the user can answer that"
MAX_ARG = 128 * 1024    # Linux's limit for one argument, with its closing NUL


# ---------------------------------------------------------------- starting a process

def _env(claude):
    """What the session needs beyond the tmux server's environment (tmux limits a command's size)."""
    path = os.environ.get("PATH", os.defpath).split(os.pathsep)
    env = {"PATH": os.pathsep.join(dict.fromkeys([*path, str(Path(claude).parent)]))}
    if os.environ.get("ORCH_CONFIG"):
        env["ORCH_CONFIG"] = os.path.abspath(os.path.expanduser(os.environ["ORCH_CONFIG"]))
    return env


def _start(cfg, e, cwd, args):
    """Start Claude in the entry's tmux session. RuntimeError if that fails. The command line goes through a file
    that `orch _exec` reads and deletes: a task can be longer than tmux allows."""
    claude = shutil.which(launcher._claude(cfg))
    if not claude:
        raise RuntimeError(f"{launcher._claude(cfg)} not found on PATH")
    argv = [claude, "-n", e["name"], "--permission-mode", e.get("permission") or "default",
            *automode.args(e.get("permission"))]
    if e.get("rc"):
        argv += ["--remote-control", e["name"]]
    if e.get("model"):
        argv += ["--model", e["model"]]
    argv += args
    if any(len(os.fsencode(a)) >= MAX_ARG for a in argv):  # exec would fail inside the pane, unseen
        raise RuntimeError("the task is too long for a command line (128 KB)")
    spec = cfg.state_dir / "launch" / f"{sessions.safe_id(e['key'])}.json"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.unlink(missing_ok=True)
    orch = tmuxctl.PLUGIN_ROOT / "bin" / "orch"
    current = cfg.state_dir / "current" / "bin" / "orch"  # stays valid when the plugin is updated
    try:
        with os.fdopen(os.open(spec, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            json.dump(argv, fh)
        tmuxctl.new_session(e["tmux"], str(cwd), [sys.executable, str(orch), "_exec", e["key"]], _env(claude),
                            orch_bin=str(current if current.exists() else orch))
    except Exception:
        spec.unlink(missing_ok=True)
        raise


def launch(cfg, project, prompt, name, permission, model, rc) -> dict:
    """Start a managed session on a task and return its registry entry."""
    e = launcher.new_entry(cfg, project, prompt, name, permission, model, rc, "tmux")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", project).strip("-")
    # its id is chosen here, so it is gated and can be sent mail from its first hook call
    e.update(tmux=f"orch-{slug}-{e['key'][:4]}", sessionId=str(uuid.uuid4()))
    lock = launcher._wake_lock(cfg, e["key"])  # a message meanwhile must not take it for a closed session
    try:
        with sessions.registry(cfg) as reg:
            reg.append(e)
        try:
            _start(cfg, e, e["cwd"], ["--session-id", e["sessionId"], launcher.preamble(cfg) + prompt.strip()])
        except Exception:
            launcher.forget(cfg, e["key"])
            raise
        e = _update(cfg, e["key"], "launched")
    finally:
        lock.close()
    return {**e, "tab": _open_tab(cfg, e)}


def _open_tab(cfg, e) -> bool:
    """A session that starts to work opens in a tab, which leaves the focus where it is. Nothing depends on it."""
    if cfg.open_tabs != "auto":
        return False
    from . import kitty  # it needs this module
    try:
        return kitty.open_tab(cfg, e)
    except Exception as ex:
        log.warning("tab for %s: %r", e.get("key"), ex)
        return False


def reopen(cfg, key, with_line: bool) -> bool:
    """Bring back a session whose tmux session is gone, resuming its conversation; True if it is there now.
    with_line=True starts a turn on the waiting mail."""
    lock = _lock(cfg, key, wait=True)
    if lock is None:
        return False
    try:
        e = launcher.find(cfg, key)
        return tmuxctl.exists(e["tmux"]) or not _reopen(cfg, e, with_line)
    finally:
        lock.close()


def _reopen(cfg, e, with_line):
    """Under the lock: "" when it was reopened, else why not."""
    pid = sessions.running_pid(cfg, e["sessionId"])
    if pid:  # the user resumed it in a terminal of their own, or in another session; or it is still shutting down
        if with_line and e.get("status") != "active":
            _update(cfg, e["key"], None, lambda x: x.update(status="active"))  # its hooks ignore a stopped session
        return f"it is running outside orchAgent's tmux (pid {pid}) and gets this at its next prompt or turn end"
    cwd = launcher.resume_cwd(cfg, e)
    if not cwd:  # a blank session would take the mail without knowing what it is about
        return "can't find this session's conversation to resume it (not starting a blank session)"

    def starting(x):
        # active first: the hooks ignore a stopped session. wokenAt first: a start that fails isn't repeated by
        # every flush
        x["status"], x["rcUrl"], x["openedAt"] = "active", None, time.time()
        x.pop("waitingShown", None)
        x.pop("needsShown", None)
        x.pop("closing", None)
        if with_line:
            x["wokenAt"] = time.time()
        if cwd != x.get("cwd"):
            x.setdefault("launchCwd", x.get("cwd"))
            x["cwd"] = cwd
    _update(cfg, e["key"], None, starting)
    try:
        _start(cfg, e, cwd, ["--resume", e["sessionId"], *([tmuxctl.LINE] if with_line else [])])
    except (RuntimeError, OSError) as ex:
        log.warning("could not reopen %s: %s", e["tmux"], ex)
        _update(cfg, e["key"], None, lambda x: x.update(status=e.get("status")))
        return f"couldn't reopen it: {ex}"
    _update(cfg, e["key"], "reopened", lambda x: x.pop("ended", None))
    return ""


def _update(cfg, key, event, change=None):
    """Change a registry entry, optionally noting `event` in its history; returns a copy."""
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                if change:
                    change(x)
                if event:
                    x.setdefault("history", []).append({"ts": store.now(), "event": event})
                return dict(x)


def _lock(cfg, key, wait):
    """The session's delivery lock, or None while someone else holds it (after LOCK_SECONDS with wait=True)."""
    end = time.monotonic() + LOCK_SECONDS
    while True:
        lock = launcher._wake_lock(cfg, key)
        if lock or not wait or time.monotonic() >= end:
            return lock
        time.sleep(0.2)


# ---------------------------------------------------------------- delivering mail

def deliver(cfg, key, interrupt=False, answered=False) -> dict:
    """Get the session to read the mail in its mailbox, now if possible. While the user is at it nothing is
    typed, except with interrupt=True (the current turn is stopped first) or answered=True (the user has just
    answered on its request screen). Mail that can't go out now stays, for its hooks or the next flush."""
    return _locked_deliver(cfg, key, interrupt, answered)


def _locked_deliver(cfg, key, interrupt=False, answered=False, flushing=False):
    # an interrupt or answer that gave way to a delivery in progress would be dropped; plain mail is not
    lock = _lock(cfg, key, wait=interrupt or answered)
    if lock is None:
        return {"delivery": "queued; another delivery to this session is in progress"}
    try:
        return {"delivery": _deliver(cfg, key, interrupt, answered, flushing)}
    finally:
        lock.close()


def _deliver(cfg, key, interrupt, answered, flushing):
    while True:
        e = launcher.find(cfg, key)
        name, sid = e["tmux"], e["sessionId"]
        mailbox.gather(cfg, sessions.lineage(e), sid)  # posted under the old id while /clear or /resume changed it
        if mailbox.pending(cfg, sid):
            break
        if launcher.find(cfg, key)["sessionId"] == sid:  # else a hook has just moved it to a new id
            return "already delivered"
    active = e.get("status") == "active"
    pending_turn = _turn_pending(cfg, e)
    if not tmuxctl.exists(name):
        if flushing and (pending_turn or not active):
            return "left in its mailbox: its tmux session is gone"
        why = _reopen(cfg, e, True)
        if why:
            return f"left in its mailbox: {why}"
        _open_tab(cfg, e)
        return "session reopened to read it"
    if e.get("trustAsked"):
        return "queued; Claude Code asks first whether to trust its folder"  # Escape would answer that with "no"
    if pending_turn:
        return "queued; its turn is just starting and gets this"
    why = _type_or_hold(cfg, e, interrupt, answered) if active else "it is no longer managed"
    if not why:
        return "delivered; the session is reading it"
    _show_waiting(cfg, e)
    return why if why.startswith("queued") else f"left in its mailbox: {why}"


def _type_or_hold(cfg, e, interrupt, answered):
    """"" when the line was typed and submitted, else why not."""
    name, sid = e["tmux"], e["sessionId"]
    live = sessions.live_get(cfg, sid)
    state = live.get("state")
    if state == "ended":  # it is closing, or /clear put another conversation in this pane
        return "its conversation has ended, but its tmux session is still open"
    on_screen = tmuxctl.busy_on_screen(name)
    if interrupt and (state in BUSY or on_screen):
        return _interrupt(cfg, e, live)
    if on_screen or _in_turn(live, time.time()):
        return "queued; delivered when its current turn ends"
    p = tmuxctl.presence(name)
    if not (interrupt or answered) and (p.popup or _user_there(p, time.time())):
        return "the user may be at this session; it goes out with their next prompt, or when they leave it"
    return "" if _type(cfg, e) else "its prompt isn't empty, or a dialog is open"


def _user_there(p, now):
    """Is the user looking at the session, or using it until a moment ago? A tab left open in the background isn't
    in the way. When tmux doesn't say, they may be."""
    return not p.known or p.focused or p.attached and now - p.input_at < AWAY_SECONDS


def _tab_in_use(p, now, quiet):
    """Would closing the session take it from the user? They look at it, or used it less than `quiet` seconds ago. Each
    session has a tab, so one that is merely open doesn't keep it."""
    return not p.known or p.popup or p.focused or p.attached and now - p.input_at < quiet


def _in_turn(live, now):
    seen = store.parse_ts(live.get("updatedAt"))
    return live.get("state") in BUSY and (not seen or now - seen <= QUIET_SECONDS)


def _type(cfg, e):
    """Submit the line if the prompt is free (or already holds it, unsent)."""
    name, at = e["tmux"], time.time()
    if not (tmuxctl.submit_unsent_line(name) or
            (tmuxctl.ready_for_input(name) and tmuxctl.type_line(name, tmuxctl.LINE))):
        return False
    _update(cfg, e["key"], None, lambda x: x.update(wokenAt=at))
    return True


def _interrupt(cfg, e, live):
    """Escape, then the line once the prompt is back. The line goes out even if the mail was picked up meanwhile:
    the turn that picked it up is the one Escape stopped."""
    tmuxctl.escape(e["tmux"])
    end = time.monotonic() + INTERRUPT_SECONDS
    while time.monotonic() < end:
        time.sleep(0.5)  # also keeps ESC and the line's "[" from being read as one terminal sequence
        if not tmuxctl.busy_on_screen(e["tmux"]):
            sessions.turn_interrupted(cfg, e["sessionId"], live.get("turnStartedAt"))
            if _type(cfg, e):
                return ""
    return "interrupted, but its prompt didn't come back empty"


def _turn_pending(cfg, e):
    """Was it started, or a line typed, without a turn since? Its hooks still report the old state then: typing
    again would repeat the line, and Escape could throw away the task it was started with."""
    at = e.get("wokenAt") or store.parse_ts(e.get("createdAt"))
    return bool(at) and time.time() - at < TURN_SECONDS and not launcher._turn_started_since(cfg, e, at)


def waiting_text(count) -> str:
    return f"{count} message{'' if count == 1 else 's'} waiting" if count else ""


def _show_waiting(cfg, e):
    """Show the number of waiting messages in the status bar, only when it changed, and not over what the session
    needs from the user (show_need)."""
    with _status_bar(cfg, e) as e:
        count = len(mailbox.pending(cfg, e["sessionId"]))
        if count != (e.get("waitingShown") or 0):
            if not e.get("needsShown"):
                tmuxctl.set_status(e["tmux"], waiting_text(count))
            _update(cfg, e["key"], None, lambda x: x.update(waitingShown=count))


def show_need(cfg, e, text) -> None:
    """Show in the status bar what the session needs from the user; "" brings the waiting mail back."""
    if text == (e.get("needsShown") or ""):
        return
    with _status_bar(cfg, e) as e:
        count = len(mailbox.pending(cfg, e["sessionId"]))
        tmuxctl.set_status(e["tmux"], text or waiting_text(count))
        _update(cfg, e["key"], None, lambda x: x.update(needsShown=text, waitingShown=count))


@contextmanager
def _status_bar(cfg, e):
    """The current entry, while no other process changes the session's status bar. Not the registry's lock: tmux can be
    slow, and every hook waits for that one."""
    with store.locked(cfg.state_dir / "locks" / f"status-{sessions.safe_id(e['key'])}", None, write=False):
        yield launcher.find(cfg, e["key"]) or e


def stuck_mail(cfg, e, now: float) -> tuple[int, float]:
    """(how many messages wait, since when) if the oldest has waited five minutes for a session that is idle and that
    the user isn't at, but can't be typed into: a dialog or a request screen is open, or a draft is in its prompt.
    Else (0, 0)."""
    mail = [m for i in sessions.lineage(e) for m in mailbox.pending(cfg, i)]
    oldest = min((store.parse_ts(m.get("ts")) or now for m in mail), default=now)
    name = e["tmux"]
    # a line typed a moment ago is about to start a turn that reads the mail
    if now - oldest < STUCK_SECONDS or now - (e.get("wokenAt") or 0) < QUIET_SECONDS or \
            _in_turn(sessions.live_get(cfg, e["sessionId"]), now) or not tmuxctl.exists(name) or \
            tmuxctl.busy_on_screen(name):
        return 0, 0
    p = tmuxctl.presence(name)
    if _user_there(p, now) or not p.popup and tmuxctl.ready_for_input(name):
        return 0, 0
    return len(mail), oldest


# ---------------------------------------------------------------- the watcher's calls

def _has_mail(cfg, e):
    return any(mailbox.pending(cfg, i) for i in sessions.lineage(e))


def _entries(cfg):
    return [e for e in sessions.active_entries(cfg) if e.get("kind") == "tmux"]


def _look_for_trust_question(cfg, e):
    """A session at Claude Code's trust question has started nothing, and no hook says so: only its screen does."""
    asked = bool(e.get("trustAsked"))
    if not asked and not _turn_pending(cfg, e) or tmuxctl.trust_question(e["tmux"]) == asked:
        return
    sid = e["sessionId"]
    if not asked:
        _update(cfg, e["key"], None, lambda x: x.update(trustAsked=time.time()))
        sessions.live_update(cfg, sid, cwd=e.get("cwd"), managed=True, managedName=e.get("name"), state="needs_input",
                             needs=TRUST, needsAt=store.now())
        return
    _update(cfg, e["key"], None, lambda x: x.pop("trustAsked", None))
    if sessions.live_get(cfg, sid).get("needs") == TRUST:  # else its hooks report again
        sessions.live_update(cfg, sid, state=None if tmuxctl.exists(e["tmux"]) else "ended", needs="")


def flush(cfg) -> None:
    """Deliver waiting mail where that is possible now."""
    for e in _entries(cfg):
        try:
            _look_for_trust_question(cfg, e)
            if _has_mail(cfg, e):
                _locked_deliver(cfg, e["key"], flushing=True)
            elif e.get("waitingShown"):
                _show_waiting(cfg, e)
            if e.get("rc") and not e.get("rcUrl"):
                _read_rc_url(cfg, e)
        except Exception as ex:
            log.warning("flush %s: %r", e.get("tmux"), ex)


def _read_rc_url(cfg, e):
    """Remote Control's link is on screen shortly after a start; it scrolls away later."""
    at = e.get("openedAt") or store.parse_ts(e.get("createdAt")) or 0
    if time.time() - at < TURN_SECONDS:
        found = launcher.RC_URL.findall(tmuxctl.pane_text(e["tmux"]))
        if found:
            _update(cfg, e["key"], None, lambda x: x.update(rcUrl=found[-1]))


def close_idle(cfg, now: float) -> list[str]:
    """Close sessions that reported done and have been idle for two hours, in which nobody used them. They stay active:
    the next message reopens the conversation. Returns the keys closed. Also ends retired and removed ones (close_released)."""
    closed = []
    for e in sessions.entries(cfg):
        if e.get("releasing"):
            sessions.finish_release(cfg, e["key"])
        if e.get("closing") and e.get("status") in ("retired", "removed"):
            close_released(cfg, e["key"])
    for e in _entries(cfg):
        if not _finished(cfg, e, now):
            continue
        lock = _lock(cfg, e["key"], wait=False)
        if lock is None:
            continue
        try:
            e = launcher.find(cfg, e["key"])  # it may have been stopped, reopened or switched meanwhile
            if e.get("status") == "active" and _finished(cfg, e, now) and tmuxctl.exists(e["tmux"]) and \
                    not _tab_in_use(tmuxctl.presence(e["tmux"]), now, CLOSE_SECONDS):
                tmuxctl.kill(e["tmux"])
                _update(cfg, e["key"], "closed (done and idle)")
                closed.append(e["key"])
        finally:
            lock.close()
    return closed


def _finished(cfg, e, now):
    live = sessions.live_get(cfg, e["sessionId"])
    reports, seen = live.get("reports"), store.parse_ts(live.get("updatedAt"))
    return bool(live.get("state") == "idle" and reports and reports[-1].get("kind") == "done"
                # openedAt: just reopened, its hooks may not have run yet
                and seen and now - max(seen, e.get("openedAt") or 0) >= CLOSE_SECONDS and not _has_mail(cfg, e)
                and not any(i.get("sessionId") in sessions.lineage(e) for i in queue.list(cfg, "open")))


def _unfinished(cfg, e) -> str:
    """The work that the session's process still has: how it ended, if it has ended. "" when it is idle."""
    live = sessions.live_get(cfg, e["sessionId"])
    turn, end = store.parse_ts(live.get("turnStartedAt")), store.parse_ts(live.get("turnEndedAt"))
    if live.get("state") == "ended" and live.get("reason") in ("prompt_input_exit", "logout") and \
            (store.parse_ts(live.get("endedAt")) or 0) > max(turn or 0, e.get("wokenAt") or 0):
        return ""  # the user closed it, perhaps after Escape, for which no Stop hook runs
    if not launcher._turn_started_since(cfg, e, 1):
        return "before its first turn"
    if e.get("wokenAt") and not launcher._turn_started_since(cfg, e, e["wokenAt"]):
        return "before it began on its message"
    return "in the middle of a turn" if turn and (not end or end < turn) else ""


def may_exist(e) -> bool:
    return not tmuxctl.gone(e["tmux"])


def _is_gone(cfg, e):
    process = e.get("process") or {}
    return not sessions.is_running(process.get("pid"), process.get("started")) and not _elsewhere(cfg, e) and \
        tmuxctl.gone(e["tmux"])


def note_ended(cfg, now: float) -> None:
    """Note which sessions' processes ended while they had work to do: no hook says so. The watcher tells the master, and
    the user when it is offline."""
    found, locks = {}, []
    try:
        for e in _entries(cfg):
            if e.get("ended"):
                if _elsewhere(cfg, e):  # the user resumed it in a terminal of their own
                    _update(cfg, e["key"], None, lambda x: x.pop("ended", None))
                continue
            if not _unfinished(cfg, e) or not _is_gone(cfg, e):
                continue
            lock = _lock(cfg, e["key"], wait=False)  # held while it is being started
            if lock is None:
                continue
            locks.append(lock)
            e = launcher.find(cfg, e["key"])
            how = _unfinished(cfg, e)
            if e.get("status") == "active" and how and _is_gone(cfg, e):
                found[e["key"]] = how
        if not found:
            return
        with sessions.registry(cfg) as reg:  # at once, for one line after a restart of the computer
            for x in reg:
                if x.get("key") in found:
                    x["ended"] = {"at": now, "how": found[x["key"]]}
                    x.setdefault("history", []).append({"ts": store.now(), "event": f"its process ended {found[x['key']]}"})
                    sessions.live_update(cfg, x["sessionId"], state="ended", needs="", tool="")
    finally:
        for lock in locks:
            lock.close()


def reopens(e) -> bool:
    """Is there a conversation to reopen after its process ended?"""
    return (e.get("ended") or {}).get("how") != "before its first turn"


def close_released(cfg, key) -> bool:
    """End a session that was retired or removed, if it is idle and nobody uses its tab: has it ended? If not, close_idle
    tries again."""
    lock = _lock(cfg, key, wait=False)
    if lock is None:
        return False
    try:
        e, now = launcher.find(cfg, key), time.time()
        if not e or not e.get("closing") or e.get("status") not in ("retired", "removed"):
            return False
        if not tmuxctl.gone(e["tmux"]):
            p = tmuxctl.presence(e["tmux"])
            if _turn_pending(cfg, e) or _in_turn(sessions.live_get(cfg, e["sessionId"]), now) or \
                    _tab_in_use(p, now, READ_SECONDS) or tmuxctl.busy_on_screen(e["tmux"]) or not tmuxctl.ready_for_input(e["tmux"]):
                return False
            tmuxctl.kill(e["tmux"])
        _update(cfg, key, "closed", lambda x: x.pop("closing", None))
        sessions.finish_release(cfg, key)
        return True
    finally:
        lock.close()


def _elsewhere(cfg, e):
    """The running processes that have any of the session's conversations open, other than its own."""
    return [p for i in sessions.lineage(e) for p in sessions.running_processes(cfg, i) if p != e.get("process")]


def stop(cfg, key) -> None:
    """End the session's process; the conversation is kept. RuntimeError if it is still running afterwards."""
    lock = _lock(cfg, key, wait=True)  # a delivery in progress could reopen it
    try:
        e = launcher.find(cfg, key)
        elsewhere = _elsewhere(cfg, e)  # before the kill, whose hooks change live state
        tmuxctl.kill(e["tmux"])
        # stopped only once Claude is gone: hooks ignore a stopped session, so its last calls would be ungated. The
        # tmux session goes first, and tmux timing out looks the same as no session, so the process counts too
        end = time.monotonic() + STOP_SECONDS
        while True:
            e = launcher.find(cfg, key)
            process = e.get("process") or {}
            if not tmuxctl.exists(e["tmux"]) and not sessions.is_running(process.get("pid"), process.get("started")):
                pid = next((p["pid"] for p in elsewhere + _elsewhere(cfg, e) if sessions.is_running(**p)), None)
                if not pid:
                    break
                raise RuntimeError(f"{e['name']}: its conversation is still running elsewhere (pid {pid}), so it stays "
                                   f'managed. Close it there, or let it go with: orchagent retire {key} "<why>"')
            if time.monotonic() >= end:
                raise RuntimeError(f"couldn't stop {e['name']}: it is still running, and still managed")
            time.sleep(0.2)
        def stopped(x):
            x["status"] = "stopped"
            sessions.release(cfg, x)
        _update(cfg, key, "stopped", stopped)
    finally:
        if lock:
            lock.close()
