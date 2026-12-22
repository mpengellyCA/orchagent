"""The master's event stream: one line per actionable event, deduplicated, with digests.

Lines start with their type: APPROVAL, ASK, ANSWERED_IN_SESSION, BLOCKED, BLOCKED_AUTO, AUTO_OFF, DONE, REPORT,
NEEDS_INPUT, IDLE, STALLED, CHECKIN, INBOX, DELIVER, DIGEST. Non-urgent status reports are folded into DIGEST
lines every 10 min. Oversight lines are never folded: IDLE when a managed session's turn ends with work left
(no done/blocked report, no open question), STALLED while it stays that way, CHECKIN at regular intervals while
it works or when the master's `orch expect` falls due.

Two processes:
- the producer, `orch watchd` (systemd unit orchagent-watch.service), polls the state, sweeps dead gates and
  appends lines to <state_dir>/events.stream. It runs whether or not a master is open. Beside that it delivers
  waiting mail to tmux sessions and brings the user what needs them (attention.py).
- the follower, `orch watch`, is what the master session runs (a plugin monitor in a terminal session, the Monitor
  tool in the desktop app, which expires every 30 min). It prints new stream lines from a saved cursor and writes
  the master heartbeat. `--resume` continues from the cursor, so re-arming neither loses nor repeats a line.
"""
import collections
import datetime
import json
import re
import time

from . import automode, store

DIGEST_SECONDS = 600
SUMMARY = 160
MASTER_SENDERS = ("agent", "master", "orchAgent")


def append(cfg, type, **fields):
    """Append one JSON line to state_dir/events.log."""
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.state_dir / "events.log", "a") as fh:
        fh.write(store.dumps({"ts": store.now(), "type": type, **fields}) + "\n")


def _epoch(ts):
    try:
        return datetime.datetime.fromisoformat(ts).timestamp() if ts else None
    except (TypeError, ValueError):
        return None


def _mins(seconds):
    m = int(seconds // 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def _one(text, n=SUMMARY):
    """A session's command or name for an event line, at most `n` characters; ends with "…" if it was cut."""
    from .request_screen import shortened
    return shortened(text or "", n)


CUT = " (cut; full text: orch pending)"
WHOLE = 10 ** 9  # no limit


def _said(text, n=SUMMARY):
    """The same for a text it wrote to be read: a line break is only a space, and more letters stay readable."""
    from .request_screen import shortened
    return shortened(str(text or "").replace("\r\n", " ").replace("\n", " "), n, prose=True)


def _name(text):
    from .request_screen import one_line
    return one_line(text or "-")


def _line(text):
    """An event as exactly one line for every reader, whatever is in it. Commands, names and paths were made plain
    where they were put in; what else may stay are the letters and typography of prose."""
    from .request_screen import one_line
    return re.sub(r"[^ -~]+", lambda m: one_line(f".{m.group()}.", prose=True)[1:-1], text)


def _lines(data):
    """The events in bytes of the stream. Only "\\n" ends one: a stream from before _line may have other breaks."""
    return [_line(l) for l in data.decode("utf-8", "replace").split("\n") if l.strip()]


STREAM = "events.stream"
CURSOR = ".watch-cursor"
SEEN = ".watch-seen.json"
ROTATE_BYTES = 4 * 1024 * 1024


class Watcher:
    def __init__(self, cfg, clock=time.time, resume=False):
        self.cfg = cfg
        self.clock = clock
        self.resume = resume
        self.seen = set()
        self.announced = set(store.read(cfg.state_dir / SEEN, [])) if resume else set()
        self.first = True
        self.last_digest = clock()
        self.digest = {}       # session label → list of "kind: text"
        self.auto_off = {}     # session key → (when it was first seen out of auto mode, in which turn)
        self.turn_end = {}     # sessionId → last turnEndedAt seen

    def _emit(self, out, key, line):
        if key in self.seen:
            return
        self.seen.add(key)
        if not self.first:
            out.append(line)

    # ------------------------------------------------------------ queue
    def _queue(self, out):
        from . import queue
        for it in queue.list(self.cfg):
            iid, st = it["id"], it.get("status")
            version = f"{iid}@{it['rev']}" if it.get("rev") else iid  # a request that changed is announced again
            if st in queue.OPEN:
                key = ("open", version)
                if key in self.seen:
                    continue
                self.seen.add(key)  # pending items are (re-)announced on a fresh start, not on a resume
                if version in self.announced:
                    continue
                self.announced.add(version)
                proj = it.get("project") or "-"
                if it.get("type") == "permission":
                    inp = it.get("input") or {}
                    what = inp.get("command") or inp.get("file_path") or json.dumps(inp, ensure_ascii=False)
                    whole = _one(what, WHOLE)
                    what, rv = _one(what, 120), _one(it.get("reviewSummary"), 200)
                    cut = CUT if what != whole or rv.endswith("…") or "..." in rv else ""
                    if it.get("rev"):
                        cut += f" (it changed: read it again; to approve it add --version {it['rev']})"
                    if it.get("category") == "auto":  # for the master to know, not to decide
                        why = _said((it.get("escalation") or {}).get("why"), 200)
                        out.append(f"BLOCKED_AUTO {iid} {_name(proj)} {_name(it.get('tool'))}: {what} "
                                   f"({self.cfg.user_name} is asked: {why})")
                        continue
                    out.append(f"APPROVAL {iid} {_name(proj)} {_name(it.get('tool'))}: {what} "
                               f"({_name(it.get('rule'))}){cut}" + (f" review: {rv}" if rv else ""))
                else:
                    rec = _said(it.get("recommend"), 300)
                    cut = CUT if rec != _said(it.get("recommend"), WHOLE) else ""
                    rec = f" [recommend {rec}]{cut}" if rec else ""
                    urg = " URGENT" if it.get("urgent") else ""
                    out.append(f"ASK {iid} {_name(proj)}:{urg} {_said(it.get('question'), 140)}{rec}")
            elif st == "blocked_auto":  # from before 0.3.0
                self.seen.add(("open", iid))  # escalating it opens it: the master knows it already
                self.announced.add(iid)
                inp = it.get("input") or {}
                what = inp.get("command") or inp.get("file_path") or json.dumps(inp, ensure_ascii=False)
                self._emit(out, ("bauto", iid), f"BLOCKED_AUTO {iid} {_name(it.get('project'))} "
                                                f"{_name(it.get('tool'))}: {_one(what, 120)} ({_name(it.get('rule'))})")
            elif st == "answered_in_session":
                self._emit(out, ("ais", iid), f"ANSWERED_IN_SESSION {iid}")
            else:
                self.seen.add(("open", version))

    # ------------------------------------------------------------ live state of managed sessions
    def _sessions(self, out):
        from . import sessions
        try:
            sessions.resolve_desktop(self.cfg)  # desktop sessions launched from the dashboard
        except Exception:
            pass
        died = []
        for e in sessions.active_entries(self.cfg):
            sid = e.get("sessionId")
            if not sid:
                continue
            key = ("ended", e.get("key"), (e.get("ended") or {}).get("at"))
            if e.get("ended") and key not in self.seen:
                self.seen.add(key)
                died.append(e)
            live = sessions.live_get(self.cfg, sid)
            label = f"{_name(e.get('name'))} ({_name(e.get('project'))})"
            self._auto_off(out, e, live, label)
            turn_start = live.get("turnStartedAt") or ""
            reported_this_turn = False
            for r in live.get("reports") or []:
                key = ("rep", sid, r.get("ts"), r.get("kind"))
                if r.get("ts", "") >= turn_start:
                    reported_this_turn = True
                if key in self.seen:
                    continue
                self.seen.add(key)
                if self.first:
                    continue
                kind, text = r.get("kind"), r.get("text")
                if kind == "blocked":
                    out.append(f"BLOCKED {label}: {_said(text)}")
                elif kind == "done":
                    out.append(f"DONE {label}: {_said(text)}")
                elif kind == "report":
                    out.append(f"REPORT {label}: {_said(text)} (full text: orch snapshot / live state)")
                else:
                    self.digest.setdefault(label, []).append(f"{kind}: {_said(text, 80)}")
            if live.get("state") == "needs_input" and live.get("needsAt"):
                if sessions.unattended(e) and self._dialog_is_the_users(e):
                    self.seen.add(("needs", sid, live["needsAt"]))  # BLOCKED_AUTO said it
                self._emit(out, ("needs", sid, live["needsAt"]), f"NEEDS_INPUT {label}: {_said(live.get('needs'))}")
            ended = live.get("turnEndedAt")
            if ended and self.turn_end.get(sid) != ended:
                prev = self.turn_end.get(sid)
                self.turn_end[sid] = ended
                if prev is not None and not self.first and not reported_this_turn:
                    self.digest.setdefault(label, []).append("turn ended")
            elif ended:
                self.turn_end[sid] = ended
            elif sid not in self.turn_end:
                self.turn_end[sid] = ""
            self._oversee(e, sid, live, label)
        if self.first and self.resume:
            return  # said before the restart
        if len(died) == 1:
            out.append(f"STALLED {_name(died[0].get('name'))} ({_name(died[0].get('project'))}): {self._ended(died[0])}")
        elif died:
            out.append(f"STALLED {len(died)} sessions (did the computer restart?): " + "; ".join(
                f"{_name(e.get('name'))} ({_name(e.get('project'))}): {self._ended(e)}" for e in died))

    @staticmethod
    def _ended(e):
        from . import tmux_sessions
        key = _name(e.get("key"))
        return f"its process ended {e['ended'].get('how')}; " + (
            f"`orch send {key} -` reopens it" if tmux_sessions.reopens(e) else
            f"nothing to reopen: find out why, then `orch retire {key}` and launch it again")

    def _dialog_is_the_users(self, e):
        """Is a call of this session held at Claude Code's dialog for the user? The gate waits there, and the dialog goes
        when it answers."""
        from . import queue, sessions
        return any(it.get("category") == "auto" and it.get("gatePid") and it.get("sessionId") in sessions.lineage(e)
                   for it in queue.list(self.cfg, "open"))

    def _auto_off(self, out, e, live, label):
        """Say once, also over restarts, that a session isn't in the auto mode it was started in: when that lasts for a
        minute or into another turn. Once it was back in auto mode, it is said again."""
        if live.get("checkDown"):
            self._emit(out, ("check", live["checkDown"], e.get("key")), f"AUTO_OFF {label}: {automode.down(live)}. "
                       "There is nothing to approve")
        if live.get("codeUnchecked"):
            self._emit(out, ("unchecked", live["codeUnchecked"].get("at"), e.get("key")),
                       f"CODE_UNCHECKED {label}: {_one(automode.unchecked(live, self.cfg.user_name), 400)}")
        from . import sessions

        def said(at):
            with sessions.registry(self.cfg) as reg:
                for x in reg:
                    if x.get("key") == e.get("key"):
                        x["autoOffSaid"] = at
        if not self.resume:
            return  # a new master's look at what is open, whose other lines are dropped
        if not automode.missing(e, live):
            self.auto_off.pop(e.get("key"), None)
            if e.get("autoOffSaid") and live.get("permissionMode") == "auto":
                said(None)
            return
        now, turn = self.clock(), live.get("turnStartedAt")
        since, first = self.auto_off.setdefault(e.get("key"), (now, turn))
        if e.get("autoOffSaid") or now - since < 60 and turn == first:
            return
        said(store.now())
        out.append(f"AUTO_OFF {label}: auto mode isn't active in {_name(e.get('name'))} (it runs in "
                   f"{_name(live.get('permissionMode'))}): you decide its calls, as APPROVAL lines")

    # ------------------------------------------------------------ oversight: stopped, stalled, check-ins
    def _oversee(self, e, sid, live, label):
        out = self._out
        now = self.clock()
        cfg = self.cfg
        started = _epoch(live.get("turnStartedAt"))
        ended = _epoch(live.get("turnEndedAt"))
        reports = live.get("reports") or []
        last = reports[-1] if reports else None
        last_txt = f'"{_said(last.get("text"), 90)}"' if last else "no update"
        # settled only if the turn's LAST report finished or blocked it: a milestone `done` mid-turn followed
        # by more work and "next: phase 5" is a session that stopped with work left
        turn_reports = [r for r in reports if r.get("kind") in ("status", "waiting", "done", "blocked", "report")
                        and (_epoch(r.get("ts")) or 0) >= (started or 0)]
        settled = bool(turn_reports) and turn_reports[-1].get("kind") in ("done", "blocked")
        from . import sessions
        waiting = bool((sessions.lineage(e) | {sid}) & self._waiting)  # incl. requests filed before a resume
        state = live.get("state")
        if state in ("idle", "ended") and ended and (started is None or ended >= started):
            # a desktop session's turn that the user started (or one from before turnBy existed) is theirs
            human = e.get("kind") != "background" and live.get("turnBy") != "orch"
            if settled or waiting or human:
                return
            ts = live.get("turnEndedAt")
            gone = now - ended
            self._emit(out, ("idle", sid, ts), f"IDLE {label}: turn ended with work left (no done/blocked, "
                                               f"no open question); last: {last_txt}")
            exp = live.get("expect") or {}
            snooze = exp.get("by") if (exp.get("setAt") or 0) >= ended - 1 else None  # set after this stop
            if snooze and now < snooze:
                return
            base = max(ended + cfg.stall_minutes * 60, snooze or 0)
            if now >= base:
                n = int((now - base) // max(60, cfg.stall_repeat_minutes * 60))
                why = f' (you expected "{_said(exp.get("what"), 60)}")' if snooze else ""
                key = ("stall", sid, ts, n)
                if key not in self.seen:  # also on a fresh start: a stalled session is news
                    self.seen.add(key)
                    out.append(f"STALLED {label}: idle {_mins(gone)} with work left{why}; last: {last_txt}")
            return
        if state not in ("busy", "needs_input") or started is None or waiting:
            return
        exp = live.get("expect") or {}
        due = None
        if exp.get("by") and now >= exp["by"]:
            met = any(r.get("kind") == "done" and (_epoch(r.get("ts")) or 0) >= exp.get("setAt", 0) for r in reports)
            if not met:
                due = f'expected "{_said(exp.get("what"), 80)}" by now (set {_mins(now - exp.get("setAt", now))} ago)'
        busy = now - started
        every = max(60, cfg.checkin_minutes * 60)
        key = ("exp", sid, exp.get("setAt")) if due else ("chk", sid, live.get("turnStartedAt"), int(busy // every))
        if not due and busy < every:
            return
        bits = [f"{_mins(busy)} into turn", f"{int(live.get('turnTools') or 0)} tool calls",
                f"last update {_mins(now - (_epoch(last.get('ts')) or now))} ago: {last_txt}" if last else "no update yet"]
        if live.get("tool"):
            t_at = _epoch(live.get("toolAt"))
            bits.append(f"now {_one(live['tool'], 60)}" + (f" ({_mins(now - t_at)})" if t_at else ""))
        common = collections.Counter(live.get("recentTools") or []).most_common(1)
        if common and common[0][1] >= 4:
            bits.append(f'repeating "{_one(common[0][0], 50)}" x{common[0][1]} of last {len(live["recentTools"])}')
        if due:
            bits.insert(0, due)
        self._emit(out, key, f"CHECKIN {label}: " + "; ".join(bits))

    # ------------------------------------------------------------ dashboard inbox and relay requests
    def _inbox(self, out):
        for m in store.read(self.cfg.state_dir / "inbox.json", []):
            if m.get("status") != "new":
                continue
            replies = m.get("replies") or []
            key = ("inbox", m.get("id"), len(replies))
            last = replies[-1] if replies else None
            text = last.get("text") if last and last.get("from") not in MASTER_SENDERS else m.get("text")
            tag = "reply" if last else "new"
            projs = ",".join(m.get("projects") or ([m["project"]] if m.get("project") else [])) or "general"
            approved = ", APPROVED" if m.get("approved") else ""
            self._emit(out, key, f"INBOX {_name(m.get('id'))} ({tag}, {_name(projs)}{approved}): {_said(text)}")
        for r in store.read(self.cfg.state_dir / "session-requests.json", []):
            if r.get("status") == "queued":
                self._emit(out, ("deliver", r.get("id")),
                           f"DELIVER {_name(r.get('id'))} -> {_name(r.get('sessionId') or r.get('project'))} "
                           f"({_name(r.get('kind'))}: {_said(r.get('title'), 60)})")

    def _digest(self, out):
        if self.clock() - self.last_digest < DIGEST_SECONDS:
            return
        self.last_digest = self.clock()
        for label, notes in self.digest.items():
            out.append(store.cut(f"DIGEST {label}: " + "; ".join(notes[-4:]), SUMMARY + 40))
        self.digest = {}

    def poll(self):
        from . import queue
        out = []
        try:
            queue.sweep_dead_gates(self.cfg)
        except Exception:
            pass
        self._queue(out)
        rebuilt = store.read(self.cfg.state_dir / "registry-rebuilt.json", None)
        if isinstance(rebuilt, dict):
            self._emit(out, ("rebuilt", rebuilt.get("at")), f"WATCH_ERROR the list of managed sessions was damaged and rebuilt "
                       f"with {rebuilt.get('sessions')} session(s): check `orch snapshot` with {self.cfg.user_name}")
        self._out = out
        self._waiting = {it.get("sessionId") for it in queue.list(self.cfg) if it.get("status") in queue.OPEN}
        self._sessions(out)
        self._inbox(out)
        self._digest(out)
        self.first = False
        self._save_announced()
        return [_line(l) for l in out]

    def _save_announced(self):
        from . import queue
        open_ids = {it["id"] for it in queue.list(self.cfg) if it.get("status") in queue.OPEN}
        self.announced &= open_ids | self.announced  # keep everything we announced …
        keep = sorted(i for i in self.announced if i.split("@")[0] in open_ids)  # … but only persist what is still open
        if keep != sorted(store.read(self.cfg.state_dir / SEEN, [])):
            store.write(self.cfg.state_dir / SEEN, keep)


def _lock(cfg, name):
    """A non-blocking exclusive lock on <state_dir>/<name>; returns the open file, or None if another holds it."""
    import fcntl
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    lk = open(cfg.state_dir / name, "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lk
    except BlockingIOError:
        lk.close()
        return None


def held(cfg, name) -> bool:
    lk = _lock(cfg, name)
    if lk is None:
        return True
    lk.close()
    return False


class Producer:
    """One step = one poll of the state, appended to events.stream. Always resumes, so a restart doesn't repeat."""

    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.w = Watcher(cfg, clock=clock, resume=True)

    def step(self):
        lines = self.w.poll()
        if not lines:
            return 0
        path = self.cfg.state_dir / STREAM
        if path.exists() and path.stat().st_size > ROTATE_BYTES:
            path.replace(path.with_name(STREAM + ".1"))  # followers see a shorter file and restart at 0
        with open(path, "a") as fh:
            for line in lines:
                fh.write(line + "\n")
        return len(lines)


class Follower:
    """Reads new lines of events.stream from a saved cursor (byte offset)."""

    def __init__(self, cfg, resume=False):
        self.cfg = cfg
        self.path = cfg.state_dir / STREAM
        self.cursor_path = cfg.state_dir / CURSOR
        self.warned = False
        self.intro = []
        st = self.path.stat() if self.path.exists() else None
        size, ino = (st.st_size, st.st_ino) if st else (0, None)
        saved = store.read(self.cursor_path, None) if resume else None
        if isinstance(saved, dict) and saved.get("ino") == ino and 0 <= saved.get("pos", -1) <= size:
            self.pos, self.ino = saved["pos"], ino
        elif isinstance(saved, dict) and saved.get("ino") != ino and resume:
            # the stream rotated while no one followed it: the unread tail is in events.stream.1
            self.pos, self.ino = 0, ino
            self.intro = self._unread_rotated(saved)
        else:
            self.pos, self.ino = size, ino
            if not resume:  # a fresh master: tell it what is already open
                w = Watcher(cfg)
                w.first = True
                self.intro = [l for l in w.poll() if l.startswith(("APPROVAL", "BLOCKED_AUTO", "ASK", "STALLED"))]
        self._save()

    def _unread_rotated(self, saved):
        old = self.path.with_name(STREAM + ".1")
        try:
            if old.stat().st_ino != saved.get("ino"):
                return []
            with open(old, "rb") as fh:
                fh.seek(saved.get("pos", 0))
                return _lines(fh.read())
        except OSError:
            return []

    def _save(self):
        store.write(self.cursor_path, {"pos": self.pos, "ino": self.ino})

    def poll(self):
        out, self.intro = self.intro, []
        if not held(self.cfg, ".producer.lock"):
            if not self.warned:
                out.append("WATCH_ERROR producer not running: start it with `orch service install` "
                           "(systemd unit orchagent-watch.service)")
                self.warned = True
        else:
            self.warned = False
        if self.path.exists():
            st = self.path.stat()
            size = st.st_size
            if st.st_ino != self.ino:  # rotated: finish the old file, then start the new one at 0
                if self.ino is not None:
                    out += self._unread_rotated({"ino": self.ino, "pos": self.pos})
                self.pos, self.ino = 0, st.st_ino
                self._save()
            elif size < self.pos:  # truncated in place
                self.pos = 0
                self._save()
            if size > self.pos:
                with open(self.path, "rb") as fh:
                    fh.seek(self.pos)
                    data = fh.read()
                end = data.rfind(b"\n") + 1  # only whole lines
                if end:
                    out += _lines(data[:end])
                    self.pos += end
                    self._save()
        return out


def watchd(cfg, interval=2.0):
    """`orch watchd`: the producer (systemd unit orchagent-watch.service). One per state_dir."""
    lk = _lock(cfg, ".producer.lock")
    if lk is None:
        print("WATCHD_BUSY another orch watchd is already running for this state_dir", flush=True)
        return 0
    from . import attention, launcher
    p = Producer(cfg)
    links = launcher.RcLinks(cfg)
    background = attention.Background(cfg)
    print(f"orch watchd: writing {cfg.state_dir / STREAM}", flush=True)
    while True:
        try:
            p.step()
        except Exception as e:  # keep producing
            print(f"watchd error: {e!r}", flush=True)
        for part in (links, background):  # both leave what is slow to a thread
            try:
                part.step()
            except Exception as e:
                print(f"watchd error: {e!r}", flush=True)
        time.sleep(interval)


def watch(cfg, resume=False, interval=1.0):
    """`orch watch`: the master's follower. One per state_dir; it also writes the master heartbeat."""
    import os
    from . import kitty, sessions
    lk = _lock(cfg, ".watch.lock")
    if lk is None:
        print("WATCH_BUSY another orch watch is already running for this machine; not starting a second one",
              flush=True)
        return 0
    try:
        kitty.record_socket(cfg)
    except OSError as e:
        print(f"WATCH_ERROR no Kitty tabs: {e!r}", flush=True)
    master = sessions.master_session()
    f = Follower(cfg, resume=resume)
    print(f"WATCHING orchAgent events (pid {os.getpid()}{', resumed' if resume else ''})", flush=True)
    while True:
        sessions.master_heartbeat(cfg, master)
        store.write(cfg.state_dir / "relay.json", {"heartbeat": store.now(), "pid": os.getpid()})
        try:
            for line in f.poll():
                print(line, flush=True)
        except Exception as e:  # keep the stream alive
            print(f"WATCH_ERROR {e!r}", flush=True)
        time.sleep(interval)


def check(cfg) -> bool:
    """Is a follower (`orch watch`) running for this state_dir?"""
    return held(cfg, ".watch.lock")
