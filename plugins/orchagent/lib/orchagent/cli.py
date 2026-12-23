"""`orch`: the command line for managed sessions (child commands) and the master (master commands)."""
import argparse
import functools
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import config, confirm, mailbox, policy, queue, sessions, store

NOT_SET_UP = "orchAgent isn't set up on this machine: run `orch setup`"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
REPORT_STATE = {"status": "working", "waiting": "waiting", "blocked": "blocked", "done": "done"}


class CliError(Exception):
    pass


def _sid():
    sid, _ = sessions.session_id_from_process()
    if not sid:
        raise CliError("orch: couldn't find the Claude Code session that owns this shell.")
    return sid


def _text(args_text, what):
    text = " ".join(args_text or []).strip()
    if text == "-":
        text = sys.stdin.read().strip()
    if not text:
        raise CliError(f'orch {what}: give a message, e.g. orch {what} "running the test suite"')
    return text


# ---------------------------------------------------------------- shared actions (also used by the server)

def _requests_path(cfg):
    return cfg.state_dir / "session-requests.json"


def queue_relay(cfg, entry, text, kind="notice", title=None):
    """Queue a desktop-relay request: the master delivers it with send_message."""
    with store.locked(_requests_path(cfg), []) as reqs:
        r = {"id": "r" + os.urandom(4).hex(), "kind": kind, "sessionId": entry.get("desktopId") or entry.get("sessionId"),
             "project": entry.get("project"), "title": title or store.cut(text, 60), "text": text, "status": "queued",
             "createdAt": store.now()}
        reqs.append(r)
        return r


def notify_child(cfg, session_id, text):
    """Deliver an orchAgent notice to a child: mailbox always; desktop children also get a relay request;
    an idle background child is woken with it; for a tmux child, launcher.message decides."""
    entry = sessions.managed_entry(cfg, session_id) or {}
    # a queue item keeps the id it was filed under; a resumed session has moved on to a new one
    session_id = entry.get("sessionId") or session_id
    if entry.get("kind") == "tmux":
        from . import launcher
        return launcher.message(cfg, entry["key"], text, kind="notice")
    if entry.get("kind") == "background" and sessions.live_get(cfg, session_id).get("state") in ("idle", "ended", None):
        try:
            from . import launcher
            return launcher.message(cfg, entry["key"], text, kind="notice")
        except Exception as e:  # fall back to the mailbox
            mailbox.post(cfg, session_id, text, sender="master", kind="notice")
            return {"delivery": f"mailbox (wake failed: {e})"}
    mailbox.post(cfg, session_id, text, sender="master", kind="notice")
    if entry.get("kind") == "desktop" or entry.get("desktopId"):
        queue_relay(cfg, entry, text)
        return {"delivery": "mailbox + desktop relay"}
    return {"delivery": "mailbox"}


def apply_decision(cfg, item_id, behavior, scope, by, reason, shown=None, rev=None):
    item = queue.decide(cfg, item_id, behavior, scope, by, reason, shown, rev)
    gate_pid = item.get("gatePid")
    if gate_pid and queue.pid_alive(gate_pid):
        return {**item, "delivery": "its call waited for this and goes on"}  # no retry notice needed
    return {**item, **_told(cfg, item, decision_notice(item))}


def _told(cfg, item, text):
    """How the session was told."""
    if not item.get("sessionId"):
        return {"delivery": "no session to tell"}
    return {"delivery": (notify_child(cfg, item["sessionId"], text) or {}).get("delivery")}


def decision_notice(item):
    from .request_screen import one_line
    d = item["decision"]
    if d["behavior"] == "allow":
        text = f"[orchAgent] {item['id']} approved ({d['scope']}): retry the same call"
        if item.get("cwd"):  # an approval holds only there
            text += f" from {one_line(item['cwd'])}"
            if item.get("tool") == "Bash" and item.get("branch"):
                text += f" on branch {one_line(item['branch'])}"
        return text
    return f"[orchAgent] {item['id']} denied: {d.get('reason')}"


def apply_answer(cfg, item_id, text, by, shown=None):
    item = queue.answer(cfg, item_id, text, by, shown)
    return {**item, **_told(cfg, item, f"[orchAgent] Answer to {item_id}: {text}")}


# ---------------------------------------------------------------- child commands

def cmd_report(cfg, a):
    sid = _sid()
    verb = a.cmd
    text = _text(a.text, verb) if verb != "report" else _text(["-"] if not a.text else a.text, verb)
    cwd = os.getcwd()
    with store.locked(cfg.state_dir / "live" / f"{sid}.json", {}) as d:
        d.setdefault("reports", []).append({"ts": store.now(), "kind": verb, "text": store.cut(text, 4000 if verb == "report" else 500)})
        d["reports"] = d["reports"][-30:]
        if verb in REPORT_STATE:
            d["orchState"] = REPORT_STATE[verb]
            d["orchStatus"] = store.cut(text, 500)
        d.update({"sessionId": sid, "orchStatusAt": store.now(), "updatedAt": store.now(),
                  "cwd": d.get("cwd") or cwd})
    print(f"orchAgent: {verb} recorded for session {sid[:8]}")


def cmd_ask(cfg, a):
    sid = _sid()
    entry = sessions.managed_entry(cfg, sid) or {}
    opts = [o.strip() for o in (a.options or "").split("|") if o.strip()]
    item = queue.create(cfg, "question", sid, entry.get("project") or cfg.project_of(os.getcwd()),
                        question=" ".join(a.question), options=opts, recommend=a.recommend,
                        meanwhile=a.meanwhile, urgent=bool(a.urgent), cwd=os.getcwd())
    sessions.live_update(cfg, sid, orchState="waiting", orchStatus=f"asked {item['id']}", orchStatusAt=store.now())
    print(f"orchAgent: question {item['id']} queued. Keep working; the answer arrives as an [orchAgent] message.")


def cmd_join(cfg, a):
    sid = _sid()
    cwd = os.getcwd()
    name = " ".join(a.name).strip() or Path(cwd).name
    e = sessions.register(cfg, sid, name, cwd, "joined")
    title = f"{e.get('project') or Path(cwd).name}: {name}"
    print(f"orchAgent: session {sid[:8]} is now managed as '{name}'. Messages from {cfg.user_name} and the "
          f"master arrive at turn boundaries.\nTitle hint: rename this session to \"{title}\"")
    mode = sessions.live_get(cfg, sid).get("permissionMode")
    if mode == "auto":
        print(f"Permission mode: auto. What auto mode blocks goes to {cfg.user_name}, not to the master. When it is "
              "approved, retry the same call.")
    elif mode in ("bypassPermissions", "dontAsk"):
        print(f"Permission mode: {mode}. Claude Code raises no prompts in this mode, so the master can't approve any. "
              f"Tell {cfg.user_name} in one line.")


def cmd_leave(cfg, a):
    sid = _sid()
    sessions.unregister(cfg, sid)
    print(f"orchAgent: session {sid[:8]} is no longer managed.")


def cmd_whoami(cfg, a):
    sid, pid = sessions.session_id_from_process()
    e = sessions.managed_entry(cfg, sid)
    print(json.dumps({"sessionId": sid, "pid": pid, "managed": bool(e), "entry": e}, indent=1))


# ---------------------------------------------------------------- master commands

def _by(a):
    """Whose decision it is. What Claude runs is the master's, unless it uses the verb that Claude Code asks the user
    to confirm: the master's folder allows `orch decide` and `orch answer` without a prompt."""
    if a.cmd in confirm.VERBS:
        return "user"
    if not sessions.in_claude():
        return a.by or "user"
    if a.by == "user":
        raise ValueError(f"Claude can't record the user's own decision with --by user. When they told you theirs, use "
                         f"`orch user-{a.cmd}` without --by: Claude Code asks them to confirm it")
    return "master"


def _confirmed(cfg, a):
    """For the user's verbs under Claude: the version they were asked about, or ValueError. None: nothing to check."""
    return confirm.use(cfg, a.argv) if a.cmd in confirm.VERBS and sessions.in_claude() else None


def cmd_decide(cfg, a):
    by = _by(a)
    asked = _confirmed(cfg, a)
    # not the version they saw: no approval, and queue.decide says which one it takes
    rev = a.version if asked in (None, a.version or 0) else -1
    reason = " ".join(a.reason).strip()
    if a.action == "escalate":
        queue.escalate(cfg, a.id, reason or "needs the user", by="master")
        print(f"{a.id}: escalated. " + (
            f"Push one notification to {cfg.user_name} with the id, project and question." if cfg.push else
            _cannot_notify(cfg) or f"orchAgent is notifying {cfg.user_name}: don't send a notification yourself."))
        return
    item = apply_decision(cfg, a.id, a.action, a.scope, by, reason, rev=rev)
    print(f"{a.id}: {a.action} ({a.scope}, by {by}); {item.get('project') or ''} session: {item['delivery']}")


def _cannot_notify(cfg):
    """Why the user won't hear of an escalation, or None."""
    from . import events, kitty
    if not events.held(cfg, ".producer.lock"):
        why = "the watcher isn't running (`orch service install`)"
    elif not shutil.which(os.environ.get("ORCH_NOTIFY_SEND") or "notify-send") and not kitty.available(cfg):
        why = "there is neither notify-send nor a Kitty it can open tabs in"
    else:
        return None
    return f"orchAgent can't notify {cfg.user_name}: {why}. It is on the dashboard and in `orchagent pending`: tell them here."


def cmd_answer(cfg, a):
    _confirmed(cfg, a)
    item = apply_answer(cfg, a.id, " ".join(a.text).strip(), _by(a))
    print(f"{a.id}: answered; session: {item['delivery']}")


def cmd_delegate(cfg, a):
    if a.revoke:
        d = policy.revoke_delegation(cfg, a.revoke)
        print(f"revoked {d['id']} ({d['project']}): {d['rule']}")
        return
    if a.list or not a.project:
        ds = policy.list_delegations(cfg, a.project if a.list else None)
        if not ds:
            print("no delegations")
        for d in ds:
            fl = f" [floor: {', '.join(d['allow_floor'])}]" if d.get("allow_floor") else ""
            print(f"{d['id']}  {d['project']}: {d['rule']}{fl}")
        return
    rule = " ".join(a.rule).strip()
    if not rule:
        raise CliError("orch delegate: give the rule, e.g. orch delegate demo-app \"merge wip branches yourself\"")
    floors = [f.strip().removeprefix("floor:") for f in (a.allow_floor or "").split(",") if f.strip()]
    known = policy.floor_names(cfg)
    bad = [f for f in floors if f not in known]
    if bad:
        raise ValueError(f"unknown floor categories: {', '.join(bad)} (known: {', '.join(known)})")
    d = policy.add_delegation(cfg, a.project, rule, allow_floor=floors)
    fl = f" It lifts the floor for: {', '.join(floors)}." if floors else ""
    print(f"Stored {d['id']} for {d['project']}: \"{d['rule']}\".{fl} Revoke with: orch delegate --revoke {d['id']}")


def _age(ts):
    t = store.parse_ts(ts)
    if not t:
        return "?"
    s = int(time.time() - t)
    return f"{s}s" if s < 120 else f"{s // 60}m" if s < 7200 else f"{s // 3600}h"


def _what(it):
    """What the item is about, and the rest of the tool's input."""
    if it.get("type") == "question":
        return it.get("question", ""), {}
    inp = it.get("input") or {}
    main = next((k for k in ("command", "file_path") if inp.get(k)), None)
    return f"{it.get('tool')}: {inp[main] if main else json.dumps(inp)}", {k: v for k, v in inp.items() if main and k != main}


def cmd_pending(cfg, a):
    items = queue.list(cfg, "open")
    if not items:
        print("nothing pending")
        return
    from .request_screen import one_line, shortened
    for it in items:
        def said(text, prose=False):
            line = shortened(text, 4000, prose)
            whole = line == shortened(text, 10 ** 9, prose)
            return line if whole else f"{line} (cut; full text: {cfg.state_dir / 'queue' / it['id']}.json)"

        what, rest = _what(it)
        what = said(what, it.get("type") == "question")
        print(f"{it['id']:<6} {it['status']:<9} {_age(it.get('createdAt')):>4}  {one_line(it.get('project') or '-')}  "
              f"[{one_line(it.get('rule') or it.get('type'))}]  {what}")
        for k, v in rest.items():
            print(f"         - {one_line(k)}: {said(v if isinstance(v, str) else json.dumps(v))}")
        for name in ("cwd", "branch") if it.get("type") == "permission" else ():
            if it.get(name):
                print(f"         {'Folder' if name == 'cwd' else 'Branch'}: {one_line(it[name])}")
        if it.get("category") == "auto" or it.get("rev"):
            print(f"         {'version %s: ' % it['rev'] if it.get('rev') else ''}{shortened((it.get('escalation') or {}).get('why') or '', 400, prose=True)}")
        if it.get("recommend"):
            print(f"         recommended: {shortened(it['recommend'], 4000, prose=True)}")
        for r in it.get("review") or []:  # what the changed-code scan flagged, for the master to read
            where = f"{r.get('file')}:{r['line']}" if r.get("line") else r.get("file")
            text = (r.get("text") or "") + ("…" if r.get("length") else "")  # `length`: only its beginning was kept
            print(f"         {one_line(where)}  {one_line(r.get('why'))}  | {shortened(text, 90)}")
        left_out = it.get("reviewLeftOut") or {}
        if left_out:
            named = ", ".join(f"{one_line(file)} {count}" for file, count in list(left_out.items())[:3])
            print(f"         {sum(left_out.values())} more flagged line(s) not listed: {named}"
                  + (f" and {len(left_out) - 3} more file(s)" if len(left_out) > 3 else ""))


def _git(cwd, *args):
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=2)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def current_branch(cwd):
    return _git(cwd, "symbolic-ref", "--short", "-q", "HEAD") or _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")


def snapshot(cfg):
    from . import tmuxctl
    open_items = queue.list(cfg, "open")
    out = []
    for e in sessions.active_entries(cfg):
        sid = e.get("sessionId")
        live = sessions.live_get(cfg, sid) if sid else {}
        cwd = e.get("cwd") or live.get("cwd")
        reports = live.get("reports") or []
        ahead = _git(cwd, "rev-list", "--count", "@{u}..HEAD") if cwd else None
        status = _git(cwd, "status", "--porcelain") if cwd else None
        last = store.parse_ts(live.get("updatedAt"))
        out.append({
            "name": e.get("name"), "project": e.get("project"), "key": e.get("key"), "kind": e.get("kind"),
            "sessionId": sid, "state": live.get("state"), "orchState": live.get("orchState"),
            "lastReport": reports[-1] if reports else None,
            "pending": [i["id"] for i in open_items if i.get("sessionId") in sessions.lineage(e)],
            "branch": current_branch(cwd) if cwd else None,
            "ahead": int(ahead) if ahead and ahead.isdigit() else None,
            "dirty": None if status is None else bool(status),
            "permissionMode": live.get("permissionMode"),
            # (a session closed after its work is done isn't running either: a message reopens it)
            "running": tmuxctl.exists(e["tmux"]) if e.get("kind") == "tmux" else None,
            "ended": (e.get("ended") or {}).get("how"), "remoteControl": bool(e.get("rc")),
            "desktopId": e.get("desktopId") or sessions.desktop_id_for(sid),
            "idleFor": int(time.time() - last) if last else None,
        })
    return out


def cmd_snapshot(cfg, a):
    print(json.dumps(snapshot(cfg), ensure_ascii=False, separators=(",", ":")))


def cmd_watch(cfg, a):
    from . import events
    if a.check:
        if events.check(cfg):
            print("RUNNING orch watch is following the event stream for this machine")
            return 0
        print("NOT_RUNNING no orch watch is following the event stream")
        return 1
    return events.watch(cfg, resume=a.resume)


def cmd_watchd(cfg, a):
    from . import events
    return events.watchd(cfg)


def cmd_relay(cfg, a):
    from . import relay
    if a.action == "show":
        print(relay.show_json(cfg, a.id))
    elif a.action == "inbox":
        print(json.dumps(relay.inbox_thread(cfg, a.id), ensure_ascii=False, indent=1))
    elif a.action == "mark":
        if not a.rest or a.rest[0] not in ("delivered", "failed", "launched"):
            raise ValueError("usage: orch relay mark <id> delivered|failed|launched <detail>")
        sent = sys.stdin.read() if a.sent == "-" else a.sent
        print(relay.mark(cfg, a.id, a.rest[0], " ".join(a.rest[1:]), sent=(sent or "").strip() or None))
    else:
        status = a.rest[0] if a.rest else "answered"
        text = " ".join(a.rest[1:]).strip()
        if not text or text == "-":
            text = sys.stdin.read()
        print(relay.reply(cfg, a.id, status, text))


def _managed(cfg, key):
    """A managed session by registry key, session id, project or name."""
    from . import launcher
    if not key:
        raise ValueError("no session given")
    sessions.resolve_desktop(cfg)  # a desktop session launched from the dashboard: record its id first
    e = launcher.find(cfg, key)
    if e:
        return e
    for field in ("sessionId", "name", "project"):
        found = [x for x in sessions.active_entries(cfg) if x.get(field) == key]
        if len(found) > 1:
            raise ValueError(f"{key} is the {field} of {len(found)} sessions. Say which, by key:\n" + "\n".join(
                f"  {x.get('key')}  {x.get('name')} ({x.get('project')})" for x in found))
        if found:
            return found[0]
    raise ValueError(f"no managed session {key}")


def _started(e):
    if not e.get("sessionId"):
        raise ValueError(f"{e.get('name') or e.get('key')} hasn't started yet (no Claude session id): try again "
                         "once it has made its first call")
    return e


def cmd_expect(cfg, a):
    """Master: say what a session should have done by when. If it falls due without a done report, the
    watcher sends a CHECKIN so you look again."""
    e = _started(_managed(cfg, a.key))
    if a.clear:
        sessions.live_update(cfg, e["sessionId"], expect={})
        print(f"{e.get('name')}: expectation cleared (default check-ins every {cfg.checkin_minutes} min while working)")
        return
    what = " ".join(a.what).strip()
    if not what or a.minutes is None:
        raise ValueError("usage: orch expect <key> <minutes> <what should be true by then>")
    sessions.set_expect(cfg, e["sessionId"], what, time.time() + a.minutes * 60)
    print(f'{e.get("name")}: check in {a.minutes} min from now unless done: "{what}"')


def cmd_retire(cfg, a):
    """Master: stop overseeing a session whose work is finished or was taken over by another session. One in orchAgent's
    tmux is ended, once it is idle and nobody uses its tab; others go on, and can join again."""
    e = _managed(cfg, a.key)
    reason = " ".join(a.reason).strip()
    if not reason:
        raise ValueError('usage: orch retire <key> "<why: finished / superseded by X>"')
    with sessions.registry(cfg) as reg:
        for x in reg:
            # by key: entries with no session id yet all have sessionId None
            if x.get("key") == e.get("key") if e.get("key") else x.get("sessionId") == e["sessionId"]:
                x["status"] = "retired"
                x["closing"] = x.get("kind") == "tmux"
                sessions.release(cfg, x)
                x.setdefault("history", []).append({"ts": store.now(), "event": "retired", "reason": reason})
    print(f"{e.get('name')}: retired ({reason}); no more oversight lines for it")
    if e.get("kind") == "tmux":
        from . import tmux_sessions
        print("its session has ended" if tmux_sessions.close_released(cfg, e["key"]) else
              "it is busy, or somebody uses its tab: it ends once it is idle and its tab wasn't used for ten minutes")


def cmd_send(cfg, a):
    """Master: message a managed session. tmux sessions are told to read it once idle (with --interrupt, at
    once). Background sessions are woken (or, with --interrupt, stopped mid-turn and resumed with it). Desktop sessions get it in their mailbox; to interrupt one, the
    master uses the app's stop_session, then send_message."""
    from . import launcher
    text = sys.stdin.read() if a.text == ["-"] or not a.text else " ".join(a.text)
    text = text.strip()
    if not text:
        raise ValueError("empty message")
    e = _started(_managed(cfg, a.key))
    if sessions.unattended(e):
        out = launcher.message(cfg, e["key"], text, kind="message", sender="master", interrupt=a.interrupt)
    else:
        mailbox.post(cfg, e["sessionId"], text, sender="master")
        out = {"delivery": "mailbox (next turn boundary)" + (
            "; for a desktop session, interrupt with stop_session, then send_message" if a.interrupt else "")}
    print(f"{e.get('name')}: {out.get('delivery')}")


def cmd_launch(cfg, a):
    from . import launcher
    if a.permission in ("bypassPermissions", "dontAsk") and sessions.in_claude():
        raise ValueError(f"Claude can't launch a session in {a.permission}: its requests would reach nobody. Leave "
                         "--permission out, or ask the user to run it with `orchagent launch` in their own terminal")
    try:
        e = launcher.launch(cfg, a.project, " ".join(a.task), name=a.name,
                            permission=a.permission, model=a.model, rc=a.rc)
    except launcher.NotTrusted as ex:
        print(str(ex), file=sys.stderr)
        return 3
    print(json.dumps({k: e.get(k) for k in ("key", "id", "tmux", "sessionId", "name", "project", "cwd", "tab")}, indent=1))


def cmd_attach(cfg, a):
    """The user: open a session in this terminal, with --request showing what it needs on top."""
    from . import launcher, tmux_sessions, tmuxctl
    e = _managed(cfg, a.key)
    if e.get("kind") == "background":
        if not e.get("id"):
            raise ValueError(f"{e.get('name') or a.key} hasn't started yet")
        argv = [launcher._claude(cfg), "attach", e["id"]]
    elif e.get("kind") == "tmux":
        if not tmux_sessions.reopen(cfg, e["key"], with_line=False):
            raise ValueError(f"couldn't reopen {e.get('name')}: its conversation can't be found, or is open in "
                             "another terminal")
        popup = None
        if a.request:
            from . import request_screen
            if request_screen.items_for(cfg, e):
                popup = [str(PLUGIN_ROOT / "bin" / "orch"), "request"]
        argv = tmuxctl.attach_command(e["tmux"], popup)
    else:
        raise ValueError(f"{e.get('name') or a.key} is a {e.get('kind')} session: orchAgent can't open it here, only "
                         "where it was started")
    env = {k: v for k, v in launcher.env().items() if k not in ("TMUX", "TMUX_PANE")}
    try:
        os.execvpe(argv[0], argv, env)
    except OSError as ex:
        raise ValueError(f"could not run {argv[0]}: {ex}") from None


def cmd_request(cfg, a):
    """The user, with F8 in a session: what it needs from them."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CliError("orch request: it is answered with keys, so it needs a terminal")
    from . import request_screen, tmuxctl
    name = tmuxctl.current_session()
    e = next((x for x in sessions.active_entries(cfg) if name and x.get("tmux") == name), None)
    try:
        with request_screen.terminal() as term, request_screen.over(name, a.client, term):
            if e:
                return request_screen.run(cfg, e, term)
            request_screen.notice(term, "This isn't a session that orchAgent manages: press F8 inside one.")
    except EOFError:  # the terminal was closed
        pass
    return 1


def _exec(cfg, a):
    """Become the Claude process of a tmux session: run the command line tmux_sessions._start left for it. The
    tmux server's environment may come from a Claude session or terminal that this one has nothing to do with."""
    try:
        spec = cfg.state_dir / "launch" / f"{sessions.safe_id(a.key)}.json"
        argv = json.loads(spec.read_text())
        spec.unlink()
        sessions.record_process(cfg, a.key)
        # its hooks tell by this that it is managed when neither the config nor the registry can say so
        os.environ["ORCH_PROCESS"] = f"{os.getpid()} {sessions.process_started(os.getpid())}"
        env = {k: v for k, v in sessions.without_claude(os.environ).items()
               if k not in ("TMUX", "TMUX_PANE", "KITTY_LISTEN_ON")}
        os.execvpe(argv[0], argv, env)
    except (OSError, ValueError) as e:
        print(f"orch: could not start Claude: {e}", file=sys.stderr)
        if sys.stdin.isatty():
            input("Press Enter to close.")  # the pane closes with this process
        return 1


def cmd_service(cfg, a):
    from . import service
    if a.action == "install":
        units, results = service.install(cfg)
        for u in units:
            print(f"wrote {u}")
        bad = [o for code, o in results if code != 0]
        for o in bad:
            print(o, file=sys.stderr)
        print(f"dashboard: http://127.0.0.1:{cfg.port}" if not bad else "systemctl reported errors (above)")
        return 1 if bad else 0
    if a.action == "uninstall":
        for code, o in service.uninstall(cfg):
            if o:
                print(o)
        print("orchAgent units removed")
        return 0
    code, o = service.status(cfg)
    print(o or ("active" if code == 0 else "inactive"))
    return 0


# ---------------------------------------------------------------- setup

TRUST_QUESTION = """
Claude Code asks for each new folder whether you trust it. A session that orchAgent starts can't answer that, so
without your OK it only starts where you accepted the question yourself. Trusting a folder lets its own Claude
settings, hooks and tools run: say yes if you trust what is in {roots}.
Let orchAgent start sessions in every folder there, new ones too? [Y/n] """


def _config_values(path):
    """The values of an existing config, for config.write_default."""
    vals = {}
    if path.exists():
        try:
            import tomllib
            raw = tomllib.loads(path.read_text())
            vals.update({k: raw[k] for k in config.TOP if k in raw})
            vals.update({k: v for k, v in (raw.get("gate") or {}).items() if k in config.GATE})
            vals.update({k: v for k, v in (raw.get("notify") or {}).items() if k in config.NOTIFY})
            vals.update({k: v for k, v in (raw.get("terminal") or {}).items() if k in config.TERMINAL})
            vals["permission"], warning = config.session_permission(raw)
            if warning:
                print(f"orch: {warning}", file=sys.stderr)
        except Exception:
            pass
    return vals


def offer_trust(cfg):
    """Ask the user, at a terminal and until they answer, whether orchAgent may trust their workspace roots. The
    config to go on with."""
    from . import launcher
    roots, declined = launcher.untrusted_roots(cfg), cfg.state_dir / "trust-declined"
    if not roots or cfg.trust_roots or declined.exists() or sessions.in_claude() or \
            not (sys.stdin.isatty() and sys.stdout.isatty()):
        return cfg
    try:
        answer = input(TRUST_QUESTION.format(roots=" and ".join(roots))).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return cfg
    if answer in ("", "y", "yes"):
        config.write_default(cfg.path, **{**_config_values(Path(cfg.path)), "trust_roots": roots})
        return config.load(cfg.path)
    if answer in ("n", "no"):
        store.write(declined, {"at": store.now(), "roots": roots})
    return cfg


def cmd_setup(a):
    path = config.default_path()
    vals = _config_values(path)
    old_state = config._p(vals["state_dir"]) if vals.get("state_dir") else None
    if a.user_name:
        vals["user_name"] = a.user_name
    if a.workspace:
        vals["workspace_roots"] = a.workspace
    if a.trust_root:
        vals["trust_roots"] = sorted(set(vals.get("trust_roots") or []) | set(a.trust_root))
    if a.no_trust_roots:
        vals["trust_roots"] = []
    if a.state_dir:
        vals["state_dir"] = a.state_dir
    if a.policy_dir is not None:
        vals["policy_dir"] = a.policy_dir
    if a.port:
        vals["port"] = a.port
    vals.setdefault("user_name", os.environ.get("USER") or "the user")
    vals.setdefault("workspace_roots", ["~/Projects"])
    config.write_default(path, **vals)
    cfg = config.load(path)
    for d in ("live", "mailbox", "queue"):
        (cfg.state_dir / d).mkdir(parents=True, exist_ok=True)
    cfg.policy_dir.mkdir(parents=True, exist_ok=True)
    declined = cfg.state_dir / "trust-declined"
    if a.no_trust_roots:
        store.write(declined, {"at": store.now()})
    elif a.trust_root:
        declined.unlink(missing_ok=True)
    else:
        cfg = offer_trust(cfg)
    pol = cfg.policy_dir / "policy.toml"
    if not pol.exists() or policy.is_untouched_copy(pol):
        # your changes only: the shipped rules are layered underneath and arrive with each upgrade
        shutil.copyfile(PLUGIN_ROOT / "templates" / "policy.local.toml", pol)
    print(f"orchAgent config written to {path}\n  user: {cfg.user_name}\n  workspaces: "
          f"{', '.join(map(str, cfg.workspace_roots))}\n  state: {cfg.state_dir}\n  policy: {pol}")
    if cfg.trust_roots:
        print(f"  trust roots: {', '.join(map(str, cfg.trust_roots))} (folders under these are marked trusted in "
              "Claude Code when a session is started there)")
    else:
        from . import launcher
        roots = launcher.untrusted_roots(cfg)
        if roots:
            print("  trust roots: none. orchAgent can only start sessions in folders whose trust question you accepted "
                  "in Claude Code.\n    To allow it in all your projects: orchagent setup "
                  + " ".join(f"--trust-root {shlex.quote(r)}" for r in roots))
    if not a.no_command:
        from . import master_cli
        print(master_cli.install_command(cfg, old_state))
    from . import kitty
    for missing, what in (
            (not shutil.which("tmux"), "tmux: sessions run in it, where you can open and answer them; without it they run in the "
                                       "background"),
            (not shutil.which(os.environ.get("ORCH_NOTIFY_SEND") or "notify-send"), "notify-send: desktop notifications when you are needed"),
            (not shutil.which(os.environ.get("ORCH_SYSTEMCTL") or "systemctl"), "systemctl: keeps the dashboard and the watcher running "
                                                                                "(`orch service install`)"),
            (cfg.open_tabs != "off" and not shutil.which("kitty") and not kitty.available(cfg), "Kitty: tabs that open by themselves with a session that needs you")):
        if missing:
            print(f"  not found: {what}")
    if policy.kept(cfg):
        print(f"  note: {policy.kept_text(cfg)}")
    if policy.is_legacy_copy(pol):
        print(f"  note: {pol} is an edited copy of an older template, so it is still the whole policy and other\n"
              f"  new shipped rules don't apply. To get them, keep only your changes in it (see\n"
              f"  {PLUGIN_ROOT / 'templates' / 'policy.local.toml'}); the shipped rules then layer underneath.")


# ---------------------------------------------------------------- parser

def parser(prog="orch"):
    exact = functools.partial(argparse.ArgumentParser, allow_abbrev=False)
    p = exact(prog=prog, description="orchAgent: Mission Control for Claude Code sessions.")
    sub = p.add_subparsers(dest="cmd", parser_class=exact)
    for verb, help in (("status", "what you're doing now"), ("waiting", "something is pending, work continues"),
                       ("blocked", "fully stopped"), ("done", "a milestone is finished, with numbers"),
                       ("report", "a long report; `orch report -` reads stdin")):
        s = sub.add_parser(verb, help=help)
        s.add_argument("text", nargs="*")
    s = sub.add_parser("ask", help="queue a question for the master; returns at once")
    s.add_argument("question", nargs="+")
    s.add_argument("--options", help='choices separated by "|"')
    s.add_argument("--recommend")
    s.add_argument("--meanwhile", help="what you'll do while waiting")
    s.add_argument("--urgent", action="store_true")
    s = sub.add_parser("join", help="make this session managed")
    s.add_argument("name", nargs="*")
    sub.add_parser("leave", help="stop being managed")
    sub.add_parser("whoami", help="this session's id and managed state")

    by = "whose it is: the master's when Claude runs this, else yours"
    for verb, help in (("decide", "decide or escalate a queued item"),
                       ("user-decide", "master: record what the user decided; Claude Code asks them to confirm")):
        s = sub.add_parser(verb, help=help)
        s.add_argument("id")
        s.add_argument("action", choices=("allow", "deny", "escalate"))
        s.add_argument("--scope", choices=("once", "session"), default="once")
        if verb == "decide":
            s.add_argument("--by", choices=("master", "user"), help=by)
        s.add_argument("--version", type=int, help="which version of a request that changed (see orch pending) is approved")
        s.add_argument("reason", nargs="*")
    for verb, help in (("answer", "answer a queued question"),
                       ("user-answer", "master: record the user's answer; Claude Code asks them to confirm")):
        s = sub.add_parser(verb, help=help)
        s.add_argument("id")
        s.add_argument("text", nargs="+")
        if verb == "answer":
            s.add_argument("--by", choices=("master", "user"), help=by)
    s = sub.add_parser("delegate", help="master: record, list or revoke a per-project delegation")
    s.add_argument("project", nargs="?")
    s.add_argument("rule", nargs="*")
    s.add_argument("--allow-floor", help="floor categories this delegation lifts, comma-separated")
    s.add_argument("--list", action="store_true")
    s.add_argument("--revoke", metavar="ID")
    sub.add_parser("pending", help="master: open queue items")
    s = sub.add_parser("watch", help="master: follow the event stream (a plugin monitor, or the Monitor tool)")
    s.add_argument("--resume", action="store_true", help="continue from the saved cursor (re-arming a monitor)")
    s.add_argument("--check", action="store_true", help="exit 0 if a follower is running, else 1")
    sub.add_parser("watchd", help="the event producer (run by systemd: orchagent-watch.service)")
    s = sub.add_parser("relay", help="master: desktop-relay requests and dashboard inbox threads")
    s.add_argument("action", choices=("show", "mark", "inbox", "reply"))
    s.add_argument("id")
    s.add_argument("rest", nargs="*", help="mark: delivered|failed|launched <detail>; reply: <status> -")
    s.add_argument("--sent", metavar="TEXT", help="mark: the briefed message actually sent ('-' reads stdin)")
    s = sub.add_parser("expect", help="master: when to check in on a session, and what should be done by then")
    s.add_argument("key", help="registry key, project or session name")
    s.add_argument("minutes", type=int, nargs="?")
    s.add_argument("what", nargs="*")
    s.add_argument("--clear", action="store_true")
    s = sub.add_parser("retire", help="master: stop overseeing a finished or superseded session; one in tmux ends once idle")
    s.add_argument("key")
    s.add_argument("reason", nargs="*")
    s = sub.add_parser("send", help="master: message a managed session (briefed text; '-' reads stdin)")
    s.add_argument("key", help="registry key, project or session name")
    s.add_argument("text", nargs="*")
    s.add_argument("--interrupt", action="store_true", help="stop its current step first (redirecting work)")
    s = sub.add_parser("launch", help="master: launch a managed session (in tmux if installed)")
    s.add_argument("project")
    s.add_argument("task", nargs="+")
    s.add_argument("--name")
    s.add_argument("--permission", default=None,
                   help="permission mode (default: the config's [sessions] permission, auto)")
    s.add_argument("--model")
    s.add_argument("--rc", action="store_true", default=None, help="turn on Remote Control (default: the "
                   "config's remote_control)")
    s = sub.add_parser("attach", help="you: open a managed session in this terminal")
    s.add_argument("key", help="registry key, project or session name")
    s.add_argument("--request", action="store_true", help="with what it needs from you on top")
    s = sub.add_parser("request", help="you: answer what this session needs (F8 inside it)")
    s.add_argument("--client", help="the tmux client it opens in")
    sub.add_parser("snapshot", help="master: compact JSON state of every managed session")
    s = sub.add_parser("service", help="install, remove or check the dashboard's systemd user units")
    s.add_argument("action", choices=("install", "uninstall", "status"))
    s = sub.add_parser("setup", help="write the config for this machine")
    s.add_argument("--user-name")
    s.add_argument("--workspace", action="append", help="a workspace root (repeatable)")
    s.add_argument("--trust-root", action="append", help="let orchAgent mark folders under this trusted in Claude "
                   "Code when it launches a background session there (repeatable; adds to the list)")
    s.add_argument("--no-trust-roots", action="store_true", help="clear the trust roots")
    s.add_argument("--state-dir")
    s.add_argument("--policy-dir")
    s.add_argument("--port", type=int)
    s.add_argument("--no-command", action="store_true", help="don't install the `orchagent` command in ~/.local/bin")
    return p


COMMANDS = {"status": cmd_report, "waiting": cmd_report, "blocked": cmd_report, "done": cmd_report,
            "report": cmd_report, "ask": cmd_ask, "join": cmd_join, "leave": cmd_leave, "whoami": cmd_whoami,
            "decide": cmd_decide, "answer": cmd_answer, "user-decide": cmd_decide, "user-answer": cmd_answer, "delegate": cmd_delegate, "pending": cmd_pending, "watch": cmd_watch, "watchd": cmd_watchd,
            "relay": cmd_relay, "launch": cmd_launch, "send": cmd_send, "expect": cmd_expect, "retire": cmd_retire, "service": cmd_service,
            "attach": cmd_attach, "request": cmd_request, "snapshot": cmd_snapshot, "_exec": _exec}


def main(argv=None, prog="orch"):
    """`prog`: how it was called, by a session as `orch` or by the user as `orchagent`."""
    p = parser(prog)
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_exec"] and len(argv) == 2:  # internal, so not in the parser's help
        a = argparse.Namespace(cmd="_exec", key=argv[1])
    else:
        a = p.parse_args(argv)
        a.argv = list(argv)
    if not a.cmd:
        p.print_help()
        return 0
    try:
        if a.cmd == "setup":
            cmd_setup(a)
            return 0
        try:
            cfg = config.load()
        except config.NotConfigured:
            print(NOT_SET_UP, file=sys.stderr)
            return 2
        if a.cmd not in ("_exec", "attach", "request"):  # those have a screen of their own
            for warning in cfg.warnings:
                print(f"{prog}: {warning}", file=sys.stderr)
        return COMMANDS[a.cmd](cfg, a) or 0
    except CliError as e:
        print(str(e), file=sys.stderr)
        return 2
    except (ValueError, KeyError) as e:
        print(f"{prog} {a.cmd}: {e.args[0] if e.args else e}", file=sys.stderr)
        return 1
