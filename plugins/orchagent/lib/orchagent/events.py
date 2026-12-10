"""The master's event stream (`orch watch`): one line per actionable event, deduplicated, with digests.

Lines start with their type: APPROVAL, ASK, ANSWERED_IN_SESSION, BLOCKED, DONE, REPORT, NEEDS_INPUT, INBOX,
DELIVER, DIGEST. Non-urgent status/waiting reports and turn ends are folded into DIGEST lines every 10 min.
"""
import json
import time

from . import store

DIGEST_SECONDS = 600
SUMMARY = 160
MASTER_SENDERS = ("agent", "master", "orchAgent")


def append(cfg, type, **fields):
    """Append one JSON line to state_dir/events.log."""
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.state_dir / "events.log", "a") as fh:
        fh.write(json.dumps({"ts": store.now(), "type": type, **fields}, ensure_ascii=False) + "\n")


def _one(text, n=SUMMARY):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


class Watcher:
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.seen = set()
        self.first = True
        self.last_digest = clock()
        self.digest = {}       # session label → list of "kind: text"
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
            if st in queue.OPEN:
                key = ("open", iid)
                if key in self.seen:
                    continue
                self.seen.add(key)  # pending items are (re-)announced even on the first poll
                proj = it.get("project") or "-"
                if it.get("type") == "permission":
                    inp = it.get("input") or {}
                    what = inp.get("command") or inp.get("file_path") or json.dumps(inp, ensure_ascii=False)
                    out.append(f"APPROVAL {iid} {proj} {it.get('tool')}: {_one(what, 120)} ({it.get('rule')})")
                else:
                    rec = f" [recommend {it['recommend']}]" if it.get("recommend") else ""
                    urg = " URGENT" if it.get("urgent") else ""
                    out.append(f"ASK {iid} {proj}:{urg} {_one(it.get('question'), 140)}{rec}")
            elif st == "answered_in_session":
                self._emit(out, ("ais", iid), f"ANSWERED_IN_SESSION {iid}")
            else:
                self.seen.add(("open", iid))

    # ------------------------------------------------------------ live state of managed sessions
    def _sessions(self, out):
        from . import sessions
        for e in sessions.active_entries(self.cfg):
            sid = e.get("sessionId")
            if not sid:
                continue
            live = sessions.live_get(self.cfg, sid)
            label = f"{e.get('name')} ({e.get('project') or '-'})"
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
                    out.append(f"BLOCKED {label}: {_one(text)}")
                elif kind == "done":
                    out.append(f"DONE {label}: {_one(text)}")
                elif kind == "report":
                    out.append(f"REPORT {label}: {_one(text)} (full text: orch snapshot / live state)")
                else:
                    self.digest.setdefault(label, []).append(f"{kind}: {_one(text, 80)}")
            if live.get("state") == "needs_input" and live.get("needsAt"):
                self._emit(out, ("needs", sid, live["needsAt"]), f"NEEDS_INPUT {label}: {_one(live.get('needs'))}")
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
            self._emit(out, key, f"INBOX {m.get('id')} ({tag}, {projs}{', APPROVED' if m.get('approved') else ''}): "
                                 f"{_one(text)}")
        for r in store.read(self.cfg.state_dir / "session-requests.json", []):
            if r.get("status") == "queued":
                self._emit(out, ("deliver", r.get("id")),
                           f"DELIVER {r.get('id')} -> {r.get('sessionId') or r.get('project')} "
                           f"({r.get('kind')}: {_one(r.get('title'), 60)})")

    def _digest(self, out):
        if self.clock() - self.last_digest < DIGEST_SECONDS:
            return
        self.last_digest = self.clock()
        for label, notes in self.digest.items():
            out.append(_one(f"DIGEST {label}: " + "; ".join(notes[-4:]), SUMMARY + 40))
        self.digest = {}

    def poll(self):
        from . import queue
        out = []
        try:
            queue.sweep_dead_gates(self.cfg)
        except Exception:
            pass
        self._queue(out)
        self._sessions(out)
        self._inbox(out)
        self._digest(out)
        self.first = False
        return out


def watch(cfg, interval=2.0):
    """`orch watch`: the master's persistent monitor. One instance per state_dir."""
    import fcntl
    import os
    from . import sessions
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    lk = open(cfg.state_dir / ".watch.lock", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("WATCH_BUSY another orch watch is already running for this machine; not starting a second one",
              flush=True)
        return 0
    w = Watcher(cfg)
    print(f"WATCHING orchAgent events (pid {os.getpid()})", flush=True)
    while True:
        sessions.master_heartbeat(cfg)
        store.write(cfg.state_dir / "relay.json", {"heartbeat": store.now(), "pid": os.getpid()})
        try:
            for line in w.poll():
                print(line, flush=True)
        except Exception as e:  # keep the stream alive
            print(f"WATCH_ERROR {e!r}", flush=True)
        time.sleep(interval)
