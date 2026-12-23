"""Bring the user what only they can settle: a Kitty tab with the request and one desktop notification. If they are
looking at that session already, its status bar says so instead, and the notification follows only if they leave it
undone for a minute.

Each thing is brought once. <state_dir>/attention.json keeps what was, and is written before anything is sent: a
crash in between loses one notification, where the other order could repeat it at every poll."""
import functools
import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import NamedTuple

from . import automode, cli, kitty, mailbox, queue, sessions, store, tmux_sessions, tmuxctl
from .gate import ASKED_RULE
from .request_screen import shortened

log = logging.getLogger(__name__)
ASKED_QUIET, BLOCKED_QUIET = 300, 30  # for calls auto mode asks about while it is paused, and for those it blocked
DOWN_SECONDS = 600         # how long it is worth telling that auto mode's check doesn't answer
FLOOR_SECONDS = 60         # how long the master has to settle a floor or auto item (a delegation, or a deny)
ATTACH_SECONDS = 15        # how long a new tab may take to attach
LEFT_SECONDS = 60          # how long after the user looked away something they left open is brought once more
RETRY_SECONDS = (30, 120, 600, 1800)  # when neither a tab nor a notification worked; the last one repeats
KEEP_SECONDS = 7 * 86400   # how long reports and mail that no longer need the user are remembered
NOTIFY_TIMEOUT = 5
NOBODY = tmuxctl.Presence(False, False, 0)
SHOWN, READ = 100, 300     # characters of a session's text in a notification, and how many are looked at for secrets
KEYWORD = r"(?i:passw(?:or)?d|passphrase|secret|token|bearer|credentials?|api[ _-]?key)"
VALUE = r"""(?:"[^"]*(?:"|$)|'[^']*(?:'|$)|\S+)"""
NAMED = rf"{KEYWORD}[\w-]*[\"']?"
SECRET = re.compile(rf"://[^\s/@]+@"                                                  # user:password@host
                    # after "=" or ":" whatever follows; without one, the next word unless that is a keyword itself
                    rf"|{NAMED}(?:\s*[=:]\s*(?:{NAMED}[\s=:]+(?:is\s+)?)*|\s+(?!{KEYWORD})(?:is\s+)?){VALUE}"
                    r"|\b(?:gh[opsu]|github_pat|glpat|sk|xox[a-z])[_-][\w-]{8,}|\b(?:AKIA|ASIA)[A-Z0-9]{12,}")
LONG = re.compile(r"[\w+/=.-]{12,}")
SWITCH = re.compile(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
MIXED = re.compile(r"[A-Za-z]\d+[A-Za-z]|\d[A-Za-z]+\d")
# what the names of files and branches are made of, between "/", ".", "-" and "_"
PLAIN = re.compile(r"[a-z]*\d{0,4}|[A-Z]{1,12}\d{0,4}|\d+"
                   r"|[a-z]*(?:[A-Z]{1,3}[a-z]{2,}\d{0,3}|V\d{1,2})+"  # camel case: Base64EncoderV2Test
                   r"|[a-z]\d{1,2}[a-z]|\d{1,5}x\d{1,5}|v\d{1,2}(?:alpha|beta|rc)\d{1,2}|\d{8}T\d{4,6}Z?")  # e2e, i18n


def _random(word):
    """Does it hold a key or a hash? Then letters and digits take turns, or a long word has capitals, small letters and
    digits, and it isn't made of the parts of a file name."""
    if len(word) >= 20:
        mixed = MIXED.search(word) or all(re.search(chars, word) for chars in ("[a-z]", "[A-Z]", r"\d"))
    else:
        mixed = any(len(p) >= 12 and len(SWITCH.findall(p)) > 2 for p in re.split(r"[/.]", word))
    return bool(mixed) and not all(PLAIN.fullmatch(p) for p in re.split(r"[/._-]", word))


class Need(NamedTuple):
    key: str      # the queue item's id, "blocked:…", "trust:…" or "mail:…"
    entry: dict   # the session's registry entry
    text: str
    since: float  # when it began to need the user
    quiet: float = 0  # it waits this long after what was brought for the same session (see _joins)


# ---------------------------------------------------------------- what needs the user

def _said(text):
    """A session's words, fit for a notification."""
    return _masked(re.sub(r"\s+", lambda m: "\n" if "\n" in m.group() else " ", str(text or ""))[:READ + 1])


@functools.lru_cache(maxsize=256)
def _masked(text):
    cut = len(text) > READ
    if cut:
        text = text[:READ]
        whole = re.sub(r"\S*$", "", text)  # half a word could be a secret that no longer looks like one,
        text = whole if len(whole) >= SHOWN else text  # but the end of such a long word isn't shown anyway
    text = SECRET.sub("***", text)
    text = LONG.sub(lambda m: "***" if _random(m.group()) else m.group(), text)
    return shortened(text + ("…" if cut else ""), SHOWN, prose=True)


def _since(item, offline, now):
    """When an open item began to need the user, or None while it is the master's or the offline judge's. `offline`:
    since when the master is, or None."""
    created, escalation = store.parse_ts(item.get("createdAt")) or 0, item.get("escalation") or {}
    if item.get("rule") == ASKED_RULE:
        return created  # the session waits at it, and only the user can answer
    if item.get("status") == "escalated" and escalation.get("by") != "gate":
        return store.parse_ts(escalation.get("at")) or created
    if item.get("category") in queue.USER_ONLY and now >= created + FLOOR_SECONDS:
        return created + FLOOR_SECONDS if offline is None else min(created + FLOOR_SECONDS, max(created, offline))
    if offline is None:
        return None
    if item.get("category") not in queue.USER_ONLY and item.get("gatePid") and queue.pid_alive(item["gatePid"]):
        return None  # a gate that waits while the master is offline is asking the judge
    return max(created, offline)


def _needs(cfg, now):
    """Everything that needs the user now, brought before or not."""
    with sessions.registry(cfg, write=False) as reg:
        entries = sorted(reg, key=lambda e: e.get("status") == "active")
    by_id = {i: e for e in entries for i in sessions.lineage(e)}  # an active entry wins
    until, out = sessions.master_alive_until(cfg), []
    for item in queue.list(cfg, "open"):
        since = _since(item, until if now >= until else None, now)
        e = by_id.get(item.get("sessionId")) or {"project": item.get("project"), "status": "active"}
        if since is None or e.get("status") != "active" and (item.get("escalation") or {}).get("by") != "master":
            continue
        # not the command: it can hold secrets, and approving takes reading all of it
        what = _said(item.get("question")) if item.get("type") == "question" else \
            f"{shortened(item.get('tool') or '-', 40)} needs your approval ({shortened(item.get('rule') or '-', 40)})"
        quiet = 0 if item.get("category") != "auto" else ASKED_QUIET if item.get("rule") == ASKED_RULE else BLOCKED_QUIET
        out.append(Need(item["id"], e, f"{item['id']}: {what}", since, quiet))
    for e in entries:
        if e.get("status") != "active" or not e.get("sessionId"):
            continue
        live = sessions.live_get(cfg, e["sessionId"])
        states = [r for r in live.get("reports") or [] if r.get("kind") in cli.REPORT_STATE]
        at = store.parse_ts(states[-1].get("ts")) if states else None
        if at and states[-1]["kind"] == "blocked" and not _paused_by_user(cfg, e, states[-1]) and (store.parse_ts(live.get("turnStartedAt")) or 0) <= at:
            out.append(Need(f"blocked:{e.get('key')}:{states[-1]['ts']}", e, f"blocked: {_said(states[-1].get('text'))}",
                            at))
        down = store.parse_ts(live.get("checkDown"))
        if down and now - down < DOWN_SECONDS:
            out.append(Need(f"check:{e.get('key')}:{live['checkDown']}", e, automode.down(live), down))
        at = store.parse_ts((live.get("codeUnchecked") or {}).get("at"))
        if at and now - at < DOWN_SECONDS:
            out.append(Need(f"unchecked:{e.get('key')}:{live['codeUnchecked']['at']}", e,
                            automode.unchecked(live, cfg.user_name), at))
        if e.get("trustAsked"):
            out.append(Need(f"trust:{e.get('key')}:{e['trustAsked']}", e, "it hasn't started: Claude Code asks whether to "
                            "trust its folder. Open the session to answer", e["trustAsked"]))
        if e.get("ended") and now >= until:  # the master was told if it was there
            again = f"orchagent attach {e['key']} reopens it" if tmux_sessions.reopens(e) else "it has to be launched again"
            out.append(Need(f"ended:{e['key']}:{e['ended']['at']}", e, f"its process ended {e['ended']['how']}: {again}",
                            max(e["ended"]["at"], until)))
        if e.get("kind") == "tmux":
            count, oldest = tmux_sessions.stuck_mail(cfg, e, now)
            if count:
                out.append(Need(f"mail:{e['key']}:{oldest}", e, f"{tmux_sessions.waiting_text(count)}: a dialog, a "
                                "request screen or an unsent draft is in the way", oldest + tmux_sessions.STUCK_SECONDS))
    return out


def _paused_by_user(cfg, e, report) -> bool:
    """Does the session say that it is paused, as the user asked it to with PAUSE & REPORT?"""
    at = str(report.get("ts") or "")
    mail = [m for i in sessions.lineage(e) for m in mailbox.delivered(cfg, i)
            if m.get("kind") != "notice" and str(m.get("deliveredAt") or "") <= at]
    last = max(mail, key=lambda m: str(m.get("deliveredAt")), default={})
    return last.get("kind") == "pause_report" and str(report.get("text") or "").lower().startswith("paused")


def due(cfg, now: float) -> list[tuple[str, dict, str]]:
    """What to bring to the user now: (dedupe key, registry entry, text)."""
    needs = _needs(cfg, now)
    announced = _load(cfg, needs)[0]["announced"]
    return [(n.key, n.entry, n.text) for n in needs if n.key not in announced]


# ---------------------------------------------------------------- what was brought before

EMPTY = {"announced": {}, "tabs": {}, "seen": {}, "failed": {}}  # never changed: step builds new ones


def _load(cfg, needs):
    """What was brought and what of it the file holds: the same, or None when it is damaged.
    announced: key → when. tabs: entry key → when a tab was opened for it. seen: key → when the user looked away from
    it without settling it, 0 while they look. failed: key → (tries, when to try again)."""
    path = cfg.state_dir / "attention.json"
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        return EMPTY, EMPTY
    try:
        saved = json.loads(text)
        state = {name: {key: float(at) for key, at in saved[name].items()} for name in ("announced", "tabs", "seen")}
        state["failed"] = {key: (int(tries), float(at)) for key, (tries, at) in saved["failed"].items()}
        return state, state
    except (ValueError, TypeError, KeyError, AttributeError):
        # damaged: what needed the user before it was last written had been brought by then
        written = path.stat().st_mtime
        return {**EMPTY, "announced": {n.key: written for n in needs if n.since <= written}}, None


def _remembered(cfg, key, at, now):
    """Must something that doesn't need the user now stay on record? An open item may need them again (the master
    goes offline a second time)."""
    path = queue._path(cfg, key)
    if path is None:
        return now - at < KEEP_SECONDS
    item = queue.get(cfg, key)
    return path.exists() and (item is None or item.get("status") in queue.OPEN)  # None: it couldn't be read


def _joins(n, needs, announced, now):
    """Is it better brought later, together with what comes next? The user was just told of this session, or (for a call
    auto mode asks about) has another such request of it open."""
    return any(0 <= now - announced[m.key] < n.quiet for m in needs if m.key in announced
               and m.entry.get("key") == n.entry.get("key") and (n.quiet == BLOCKED_QUIET or m.quiet == n.quiet))


def _save(cfg, state):
    store.write(cfg.state_dir / "attention.json", state)


# ---------------------------------------------------------------- bringing it

def _tell_rebuilt(cfg):
    path = cfg.state_dir / sessions.REBUILT
    d = store.read(path, None)
    if not isinstance(d, dict) or d.get("told"):
        return
    kept = f" The damaged file is {d['kept']}." if d.get("kept") else ""
    if notify("orchAgent's list of sessions was damaged", f"It was rebuilt with {d.get('sessions')} session(s) from what they "
              f"reported themselves. Check the dashboard: join or retire what is wrong.{kept}") is not False:
        store.write(path, {**d, "told": store.now()})


def step(cfg, now: float) -> None:
    """Bring what has become due, and keep the status bars right."""
    _tell_rebuilt(cfg)
    needs = _needs(cfg, now)
    before, saved = _load(cfg, needs)
    there = _show_status(cfg, needs)
    announced, seen, failed, fresh = dict(before["announced"]), {}, {}, []
    for n in needs:
        if n.key in announced:
            continue
        if there.get(n.entry.get("key"), NOBODY).focused:
            seen[n.key] = 0  # they have it before them, in the status bar
            continue
        if n.key in before["seen"]:
            seen[n.key] = before["seen"][n.key] or now
            if abs(now - seen[n.key]) < LEFT_SECONDS:
                continue
        if n.key in before["failed"]:
            failed[n.key] = before["failed"][n.key]
            if 0 < failed[n.key][1] - now <= RETRY_SECONDS[-1]:
                continue
        if not _joins(n, needs, announced, now):
            fresh.append(n)
    current = {n.key for n in needs}
    state = {"announced": {key: at for key, at in announced.items() if key in current or _remembered(cfg, key, at, now)}
             | {n.key: now for n in fresh},
             "tabs": {key: at for key, at in before["tabs"].items() if abs(now - at) < ATTACH_SECONDS},
             "seen": {key: at for key, at in seen.items() if key not in {n.key for n in fresh}},
             "failed": {key: f for key, f in failed.items() if key not in {n.key for n in fresh}}}
    if state != saved:
        _save(cfg, state)
    if fresh:
        _bring(cfg, now, fresh, before, there, state)


def _bring(cfg, now, fresh, before, there, state):
    """One notification for all of it, and a tab for each session that has none. What reached the user by neither is
    tried again later."""
    groups = {}  # session → what is new for it
    for n in fresh:
        groups.setdefault(n.entry.get("key") or f"{n.entry.get('project')}", []).append(n)
    notified = notify(*_message(list(groups.values())))
    changed = False
    for key, group in groups.items():
        e = group[0].entry
        # nothing over the session for what they saw and left, nor for one that has ended
        p = there.get(key, NOBODY)
        if e.get("kind") == "tmux" and e.get("status") == "active" and key not in state["tabs"] and \
                any(n.key not in before["seen"] and not n.key.startswith("ended:") for n in group):
            try:
                if p.attached:  # its tab is open in the background: the request goes on top there
                    if p.known and not p.popup and cfg.open_tabs != "off" and any(queue._ID.match(n.key) for n in group):
                        tmuxctl.show_popup(e["tmux"], [str(kitty.PLUGIN_ROOT / "bin" / "orch"), "request"])
                elif kitty.open_tab(cfg, e):
                    state["tabs"][key], changed = now, True
            except Exception as ex:
                log.warning("tab for %s: %r", key, ex)
        if notified is False and key not in state["tabs"]:
            for n in group:
                tries = before["failed"].get(n.key, (0, 0))[0]
                del state["announced"][n.key]
                if n.key in before["seen"]:
                    state["seen"][n.key] = before["seen"][n.key]  # so that the next try opens no tab either
                state["failed"][n.key] = (tries + 1, now + RETRY_SECONDS[min(tries, len(RETRY_SECONDS) - 1)])
            changed = True
    if changed:
        _save(cfg, state)


def _show_status(cfg, needs):
    """Put what a session needs in its status bar while somebody is attached. Returns who is there, by entry key."""
    texts, there = {}, {}
    for n in needs:
        texts.setdefault(n.entry.get("key"), []).append(n.key)
    for e in sessions.active_entries(cfg):
        keys, shown = texts.get(e.get("key")), e.get("needsShown")
        if e.get("kind") != "tmux" or not (keys or shown):
            continue
        there[e["key"]] = tmuxctl.presence(e["tmux"]) if keys else NOBODY
        if shown or there[e["key"]].attached:  # also while detached: they may come back to a text that is out of date
            tmux_sessions.show_need(cfg, e, _status(keys or []))
    return there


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


def notify(title: str, body: str) -> bool | None:
    """Send a desktop notification: did it work? None when there is no notify-send, so that trying again is no use."""
    title = re.sub("[<>&]", " ", title)  # shown as it is by some desktops and as markup by others
    body = body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    body = body.replace("\\", "\\\\")  # notify-send reads escapes in the body: \074 would become "<"
    argv = [os.environ.get("ORCH_NOTIFY_SEND") or "notify-send", "--app-name=orchAgent", "--", title, body]
    try:
        r = subprocess.run(argv, timeout=NOTIFY_TIMEOUT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        if r.returncode:
            log.warning("notify-send failed (exit %s)", r.returncode)
        return r.returncode == 0
    except FileNotFoundError:
        log.warning("no desktop notification: notify-send isn't installed")
        return None
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("no desktop notification: %s", type(e).__name__)
        return False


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
        for call in (lambda: tmux_sessions.flush(self.cfg), lambda: tmux_sessions.note_ended(self.cfg, self.clock()),
                     lambda: step(self.cfg, self.clock()),
                     lambda: tmux_sessions.close_idle(self.cfg, self.clock())):
            try:
                call()
            except Exception as e:
                print(f"watchd error: {e!r}", flush=True)
