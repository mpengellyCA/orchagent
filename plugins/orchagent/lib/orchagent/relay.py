"""Desktop-session relay: requests the dashboard (or `orch decide`) queues for desktop children.

Only a desktop Claude session can message other desktop sessions, so the master delivers them: on a
`DELIVER <id>` line from `orch watch` it runs `orch relay show <id>`, briefs the message (the user's words quoted, plus intent and context) and sends it
with send_message, then `orch relay mark <id> delivered|failed <detail>`.
"""
import json

from . import sessions, store

PAUSE_TEXT = """⏸ Pause and report (sent by {user} from orchAgent Mission Control)

Please reach a safe stopping point: finish or cleanly stop the step you're on, and don't start anything new. Leave background tasks running only if stopping them would lose work, and say which ones you left.

Then reply with a short status report:
1. What you were working on just now
2. What's done since the last time {user} checked in (commits, tests, results)
3. What's left, and what you'd do next
4. Any blockers, risks or decisions {user} needs to make
5. Uncommitted changes and running background tasks

Then wait for {user}'s instructions before continuing."""

MESSAGE_PREFIX = "✉ Message from {user} via orchAgent Mission Control:\n\n"

LAUNCH_NOTE = """Launch a desktop session for this request ({user} asked for it from the dashboard):
  1. start_session: initiation "user_asked", context "fresh", cwd = the cwd below, title = name (or a short title from the task),
     prompt = the message below exactly, background = one line saying {user} launched it from orchAgent Mission Control for that project,
     permission_mode = the permission below (if it is at or below yours), model only if one is given.
  2. Run: orch relay mark <id> launched <the new local_ session id>"""
LAUNCH_RC_STEP = """
  3. When that session has finished its first turn, call set_remote_control(session_id, true) for it."""


def _requests(cfg, write=True):
    return store.locked(cfg.state_dir / "session-requests.json", [], write)


def _inbox(cfg, write=True):
    return store.locked(cfg.state_dir / "inbox.json", [], write)


BRIEF_NOTE = """Don't send `message` bare: brief it (see the master skill, "Messages to children").
Quote {user}'s words (`userText`) exactly, then add what {user} means, the context this session needs (decisions
already made, what other sessions are doing, anything paused or off-limits) and a clear ask: what to do, what
done looks like, what to report back. Add no scope or permission {user} didn't give. If the intent is unclear, ask
{user} one question first. After sending, record it: orch relay mark <id> delivered <how> --sent - (text on stdin)."""


def body(cfg, r):
    user = cfg.user_name
    kind = r.get("kind")
    if kind == "launch_desktop":
        from . import launcher
        return launcher.preamble(cfg) + r.get("text", "")
    if kind == "pause_report":
        return PAUSE_TEXT.format(user=user)
    if kind == "notice":
        return r.get("text", "")
    return MESSAGE_PREFIX.format(user=user) + r.get("text", "")


def show(cfg, rid) -> dict:
    with _requests(cfg, write=False) as reqs:
        r = next((x for x in reqs if x.get("id") == rid), None)
    if not r:
        raise KeyError(f"no request {rid}")
    compose = r.get("kind") in ("message", None)
    out = {"kind": r.get("kind"), "sessionId": r.get("sessionId"), "status": r.get("status"), "message": body(cfg, r),
           "compose": compose}
    if compose:
        out["userText"] = r.get("text", "")
        out["how"] = BRIEF_NOTE.format(user=cfg.user_name)
    if r.get("kind") == "launch_desktop":
        from . import launcher
        out.update({"cwd": str(launcher.project_dir(cfg, r["project"])), "name": r.get("name"),
                    "permission": r.get("permission"), "model": r.get("model"),
                    "how": LAUNCH_NOTE.format(user=cfg.user_name) + (LAUNCH_RC_STEP if cfg.remote_control else "")})
    return out


def mark(cfg, rid, outcome, detail, sent=None) -> str:
    with _requests(cfg) as reqs:
        r = next((x for x in reqs if x.get("id") == rid), None)
        if not r:
            raise KeyError(f"no request {rid}")
        if outcome == "launched":
            from . import launcher
            cwd = str(launcher.project_dir(cfg, r["project"]))
            r.update({"status": "delivered", "delivery": "launched", "desktopId": detail, "deliveredAt": store.now()})
            entry = {"key": detail.replace("local_", "")[:10], "id": detail, "desktopId": detail, "sessionId": None,
                     "name": r.get("name") or r.get("title"), "project": r["project"], "cwd": cwd,
                     "kind": "desktop", "permission": r.get("permission"), "model": r.get("model"),
                     "rc": cfg.remote_control,
                     "prompt": (r.get("text") or "")[:4000], "createdAt": store.now(), "status": "active",
                     "link": f"claude://claude.ai/epitaxy/{detail}"}
        else:
            entry = None
            ok = outcome == "delivered"
            r["status"] = "delivered" if ok else "failed"
            r["delivery" if ok else "error"] = detail
            r["deliveredAt" if ok else "failedAt"] = store.now()
            if sent:
                r["sentText"] = sent
    if entry:
        with sessions.registry(cfg) as reg:
            reg.append(entry)
        return f"{rid}: launched {detail}"
    return f"{rid}: {r['status']} {detail}"


def inbox_thread(cfg, mid) -> dict:
    with _inbox(cfg, write=False) as msgs:
        m = next((x for x in msgs if x.get("id") == mid), None)
    if not m:
        raise KeyError(f"no inbox message {mid}")
    return m


def reply(cfg, mid, status, text) -> str:
    if status not in ("answered", "needs_approval", "done"):
        raise ValueError("status must be answered | needs_approval | done")
    if not text.strip():
        raise ValueError("empty reply")
    with _inbox(cfg) as msgs:
        m = next((x for x in msgs if x.get("id") == mid), None)
        if not m:
            raise KeyError(f"no inbox message {mid}")
        if m.get("status") == "working":
            # the fallback inbox agent took it while the master looked offline: two replies would race
            raise ValueError(f"{mid}: the fallback inbox agent is answering it right now; let it finish (or stop "
                             "it from the dashboard), then reply")
        m.setdefault("replies", []).append({"ts": store.now(), "from": "agent", "by": "orchAgent", "text": text.strip()})
        m["status"] = status
        m["approved"] = False
        m.pop("progress", None)
    return f"{mid}: replied ({status})"


def show_json(cfg, rid):
    return json.dumps(show(cfg, rid), ensure_ascii=False, indent=1)
