"""Bring the user what only they can settle: a Kitty tab with the request and one desktop notification. If they are
attached to that session already, its status bar says so instead.

Each thing is brought once. <state_dir>/attention.json keeps what was, and is written before anything is sent: a
crash in between loses one notification, where the other order could repeat it at every poll."""
import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import NamedTuple

from . import cli, kitty, queue, sessions, store, tmux_sessions, tmuxctl
from .request_screen import shortened

log = logging.getLogger(__name__)
FLOOR_SECONDS = 60         # how long the master has to settle a floor item (a delegation, or a deny)
ATTACH_SECONDS = 15        # how long a new tab may take to attach
KEEP_SECONDS = 7 * 86400   # how long reports and mail that no longer need the user are remembered
NOTIFY_TIMEOUT = 5
SECRET = re.compile(
    r"://[^\s/@]+@"                                                                  # user:password@host
    r"|(?i:passw(or)?d|passphrase|secret|token|bearer|credentials?|api[ _-]?key)[\w-]*(\s*[=:]\s*|\s+(is\s+)?)"
    r"(\"[^\"]*\"|'[^']*'|\S+)"
    r"|(?<![\w+/=.-])(?=[\w+/=.-]*\d)(?=[\w+/=.-]*[A-Za-z])[\w+/=.-]{20,}")          # a long random-looking word


class Need(NamedTuple):
    key: str      # the queue item's id, "blocked:…" or "mail:…"
    entry: dict   # the session's registry entry
    text: str
    since: float  # when it began to need the user


# ---------------------------------------------------------------- what needs the user

def _said(text):
    """A session's words, fit for a notification."""
    return shortened(SECRET.sub("***", str(text or "")), 100)


def _since(item, alive, now):
    """When an open item began to need the user, or None while it is the master's or the offline judge's."""
    created, escalation = store.parse_ts(item.get("createdAt")) or 0, item.get("escalation") or {}
    if item.get("status") == "escalated" and escalation.get("by") != "gate":
        return store.parse_ts(escalation.get("at")) or created
    if item.get("category") == "floor":
        since = created + (FLOOR_SECONDS if alive else 0)
        return since if now >= since else None
    if alive or item.get("gatePid") and queue.pid_alive(item["gatePid"]):  # offline, a waiting gate asks the judge
        return None
    return created


def _needs(cfg, now):
    """Everything that needs the user now, brought before or not."""
    with sessions.registry(cfg, write=False) as reg:
        entries = sorted(reg, key=lambda e: e.get("status") == "active")
    by_id = {i: e for e in entries for i in sessions.lineage(e)}  # an active entry wins
    alive, out = sessions.master_alive(cfg, now), []
    for item in queue.list(cfg, "open"):
        since = _since(item, alive, now)
        e = by_id.get(item.get("sessionId")) or {"project": item.get("project"), "status": "active"}
        if since is None or e.get("status") != "active" and (item.get("escalation") or {}).get("by") != "master":
            continue
        # not the command: it can hold secrets, and approving takes reading all of it
        what = _said(item.get("question")) if item.get("type") == "question" else \
            f"{shortened(item.get('tool') or '-', 40)} needs your approval ({shortened(item.get('rule') or '-', 40)})"
        out.append(Need(item["id"], e, f"{item['id']}: {what}", since))
    for e in entries:
        if e.get("status") != "active" or not e.get("sessionId"):
            continue
        live = sessions.live_get(cfg, e["sessionId"])
        states = [r for r in live.get("reports") or [] if r.get("kind") in cli.REPORT_STATE]
        at = store.parse_ts(states[-1].get("ts")) if states else None
        if at and states[-1]["kind"] == "blocked" and (store.parse_ts(live.get("turnStartedAt")) or 0) <= at:
            out.append(Need(f"blocked:{e.get('key')}:{states[-1]['ts']}", e, f"blocked: {_said(states[-1].get('text'))}",
                            at))
        if e.get("kind") == "tmux":
            count, oldest = tmux_sessions.stuck_mail(cfg, e, now)
            if count:
                out.append(Need(f"mail:{e['key']}:{oldest}", e, f"{tmux_sessions.waiting_text(count)}: a dialog or an "
                                "unsent draft is in the way", oldest + tmux_sessions.STUCK_SECONDS))
    return out


def due(cfg, now: float) -> list[tuple[str, dict, str]]:
    """What to bring to the user now: (dedupe key, registry entry, text)."""
    needs = _needs(cfg, now)
    announced = _load(cfg, needs)[0]["announced"]
    return [(n.key, n.entry, n.text) for n in needs if n.key not in announced]


# ---------------------------------------------------------------- what was brought before

def _load(cfg, needs):
    """{"announced": {key: when}, "tabs": {entry key: when a tab was opened for it}}, and what of it the file holds:
    the same, or None when it is damaged."""
    path = cfg.state_dir / "attention.json"
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        state = {"announced": {}, "tabs": {}}
        return state, state
    try:
        saved = json.loads(text)
        state = {name: {key: float(at) for key, at in saved[name].items()} for name in ("announced", "tabs")}
        return state, state
    except (ValueError, TypeError, KeyError, AttributeError):
        # damaged: what needed the user before it was last written had been brought by then
        written = path.stat().st_mtime
        return {"announced": {n.key: written for n in needs if n.since <= written}, "tabs": {}}, None


def _remembered(cfg, key, at, now):
    """Must something that doesn't need the user now stay on record? An open item may need them again (the master
    goes offline a second time)."""
    path = queue._path(cfg, key)
    if path is None:
        return now - at < KEEP_SECONDS
    item = queue.get(cfg, key)
    return path.exists() and (item is None or item.get("status") in queue.OPEN)  # None: it couldn't be read


def _save(cfg, state):
    store.write(cfg.state_dir / "attention.json", state)


# ---------------------------------------------------------------- bringing it

def step(cfg, now: float) -> None:
    """Bring what has become due, and keep the status bars right."""
    needs = _needs(cfg, now)
    before, saved = _load(cfg, needs)
    attached = _show_status(cfg, needs)
    fresh = [n for n in needs if n.key not in before["announced"]]
    current = {n.key for n in needs}
    state = {"announced": {key: at for key, at in before["announced"].items()
                           if key in current or _remembered(cfg, key, at, now)} | {n.key: now for n in fresh},
             "tabs": {key: at for key, at in before["tabs"].items() if abs(now - at) < ATTACH_SECONDS}}
    if state != saved:
        _save(cfg, state)
    groups = {}  # session → what is new for it
    for n in fresh:
        if n.entry.get("key") not in attached:
            groups.setdefault(n.entry.get("key") or f"{n.entry.get('project')}", []).append(n)
    if not groups:
        return
    notify(*_message(list(groups.values())))
    for key, group in groups.items():
        e = group[0].entry
        if e.get("kind") != "tmux" or e.get("status") != "active" or key in state["tabs"]:
            continue
        try:
            if kitty.open_tab(cfg, e):
                state["tabs"][key] = now
        except Exception as ex:
            log.warning("tab for %s: %r", key, ex)
    if state["tabs"]:
        _save(cfg, state)


def _show_status(cfg, needs):
    """Put what a session needs in its status bar while the user is attached. Returns the attached ones' keys."""
    texts, attached = {}, set()
    for n in needs:
        texts.setdefault(n.entry.get("key"), []).append(n.key)
    for e in sessions.active_entries(cfg):
        keys, shown = texts.get(e.get("key")), e.get("needsShown")
        if e.get("kind") != "tmux" or not (keys or shown):
            continue
        if keys and tmuxctl.attached(e["tmux"]):
            attached.add(e["key"])
        if shown or e["key"] in attached:  # also while detached: they may come back to a text that is out of date
            tmux_sessions.show_need(cfg, e, _status(keys or []))
    return attached


def _status(keys):
    items = [k for k in keys if queue._ID.match(k)]
    if len(items) > 1:
        return f"{len(items)} requests need you: F8"
    if items:
        return f"{items[0]} needs you: F8"
    return "blocked: needs you" if any(k.startswith("blocked:") for k in keys) else ""


def _message(groups):
    """One notification (title, body) for what is new, a list for each session."""
    def what(group):
        if len(group) == 1:
            return group[0].text
        ids = [n.key if queue._ID.match(n.key) else n.key.split(":")[0] for n in group]
        return f"{len(ids)} things need you: {', '.join(ids[:5])}{', …' if len(ids) > 5 else ''}"

    def project(group):
        e = group[0].entry
        return shortened(e.get("project") or e.get("name") or "a session", 40)
    if len(groups) == 1:
        return f"{project(groups[0])} needs you", what(groups[0])
    lines = [f"{project(g)} ({shortened(g[0].entry.get('name') or '-', 40)}): {what(g)}" for g in groups[:5]]
    return f"{len(groups)} sessions need you", "\n".join(lines + (["…"] if len(groups) > 5 else []))


def notify(title: str, body: str) -> None:
    """Send a desktop notification. Without notify-send, or when it fails, only the log says so."""
    title = re.sub("[<>&]", " ", title)  # shown as it is by some desktops and as markup by others
    body = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    body = body.replace("\\", "\\\\")  # notify-send reads escapes in the body: \074 would become "<"
    argv = [os.environ.get("ORCH_NOTIFY_SEND") or "notify-send", "--app-name=orchAgent", "--", title, body]
    try:
        r = subprocess.run(argv, timeout=NOTIFY_TIMEOUT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        if r.returncode:
            log.warning("notify-send failed (exit %s)", r.returncode)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("no desktop notification: %s", type(e).__name__)


# ---------------------------------------------------------------- the watcher's side

class Background:
    """What the watcher does for tmux sessions and the user, off its own loop: tmux, Kitty and Claude can be slow, and
    events must not wait for them."""

    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock, self.thread = cfg, clock, None

    def step(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._run, name="orch-attention", daemon=True)
        self.thread.start()

    def _run(self):
        # the mail first: what it can deliver now needs nobody
        for call in (lambda: tmux_sessions.flush(self.cfg), lambda: step(self.cfg, self.clock()),
                     lambda: tmux_sessions.close_idle(self.cfg, self.clock())):
            try:
                call()
            except Exception as e:
                print(f"watchd error: {e!r}", flush=True)
