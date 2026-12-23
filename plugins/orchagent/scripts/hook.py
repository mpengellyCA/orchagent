#!/usr/bin/env python3
"""orchAgent hook router: `hook.py <Event>` with the hook's JSON on stdin.

Never breaks a session: any error is logged to state_dir/hook-errors.log and the hook exits 0 silently.
Sessions under a workspace root report live state; managed sessions also get the protocol, their mailbox
at turn boundaries, and the permission gate.
"""
import re
import json
import os
import signal
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN / "lib"))

_cfg = None
_state = {"printed": False, "managed": None, "event": ""}  # managed: None until it is known
READS = ("Read", "Grep", "Glob")
# Claude Code kills a hook at its timeout (hooks.json) and then runs the tool call unchecked. Stop short of it.
WATCHDOG = {"PreToolUse": 8.0, "PermissionRequest": 85.0, "PermissionDenied": 8.0}
HOLD_WATCHDOG = 85.0  # PreToolUse while the gate waits for a decision, counted from the hook's start
CLEANUP_SECONDS = 3.0  # what that wait's cleanup gets once the watchdog has answered


class HookTimeout(BaseException):
    """The hook is about to be killed by Claude Code: unwind (cleanup runs) and answer safely."""


def out(obj):
    if _state["printed"]:
        return
    _state["printed"] = True
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def _on_alarm(signum, frame):
    if _state["event"] == "PreToolUse":
        # the floor check didn't finish: a managed session's call is asked or denied, not let through (_unchecked)
        if _is_managed():
            out(_unchecked("orchAgent couldn't check this call in time"))
        if not _state.get("holding") or _state.get("late"):
            os._exit(0)
        # answered; now unwind the hold, so that a decision that just landed is still announced
        _state["late"] = True
        signal.setitimer(signal.ITIMER_REAL, CLEANUP_SECONDS)
    raise HookTimeout()  # PermissionRequest: unwind the hold (its cleanup runs); printing nothing shows the dialog


def _own_process():
    """The process that `orch _exec` became, if this hook runs under it (and not under another Claude inside it)."""
    try:
        from orchagent import sessions
        pid, started = map(int, os.environ["ORCH_PROCESS"].split())
        if sessions.is_running(pid, started) and sessions.claude_ancestor_pid(max_depth=2) == pid:
            return {"pid": pid, "started": started}
    except Exception:
        pass
    return None


def _found():
    """Is this a managed session, as far as can be told from the registry files, damaged or not, and the process?"""
    sids, own, known = _state.get("sids") or set(), _own_process(), False
    for path in _state.get("registries") or []:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        try:
            from orchagent import sessions
            for e in json.loads(text):
                if sids & sessions.lineage(e) or own and e.get("process") == own:
                    known = True
                    if e.get("status") not in ("removed", "stopped", "retired"):
                        _state["background"] = sessions.unattended(e)
                        return True
        except Exception:  # damaged
            if any(f'"{sid}"' in text for sid in sids):
                _state["background"] = bool(own)
                return True
    if own and not known:
        _state["background"] = True
        return True
    return False


def _is_managed():
    """Also when something failed before that was known."""
    return _found() if _state["managed"] is None else _state["managed"]


def _read_input():
    """The hook's input. When it can't be read, the session's id is still looked for, for _found: any that isn't inside a
    string, as a tool's input may hold one too."""
    raw = sys.stdin.buffer.read()
    try:
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("the hook's input isn't an object")
    except (ValueError, RecursionError):
        _state["sids"] = {m.decode() for m in re.findall(rb'"session_id"\s*:\s*"([\w.-]+)"', raw)}
        raise
    _state["sids"] = {data["session_id"]} if isinstance(data.get("session_id"), str) else set()
    return data


def _may_read(config, cfg, data):
    """Does the shipped policy let a session read this? The user's own can't be found without the config."""
    from dataclasses import replace
    from orchagent import policy
    try:
        return data.get("tool_name") in READS and policy.evaluate(
            replace(cfg, policy_dir=Path("/dev/null"), path=config.default_path()), None, data["tool_name"],
            data.get("tool_input") or {}, data.get("cwd") or os.getcwd(), None).category == "allow"
    except Exception:
        return False


def _no_config(event, error, data, bad):
    """The config can't be read, so nothing can be checked: a managed session may only read until the user has fixed it.
    Others are left alone."""
    if event not in ("PreToolUse", "PermissionRequest"):
        return
    from orchagent import config, sessions
    folders = [config.last_state()]
    if not (folders[0] / "managed.json").is_file():
        folders.append(config.default_state())
    _state["registries"] = [d / "managed.json" for d in folders]
    if bad:
        raise bad
    cfgs = [config.Config(state_dir=d) for d in folders]
    entry = next(filter(None, (sessions.managed_entry(c, data.get("session_id"), data.get("cwd") or os.getcwd())
                               for c in cfgs)), None)
    entry = entry or next(filter(None, (sessions.resumed(c, data.get("session_id"), save=False) for c in cfgs)), None)
    _state["managed"] = bool(entry) or _found()
    if not _state["managed"] or _may_read(config, cfgs[0], data):
        return
    why = (f"orchAgent's config can't be read: {error}; the user has to fix it. Until then you can only read files, and "
           "none that may hold secrets")
    if event == "PreToolUse":
        out({"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                    "permissionDecisionReason": why}})
    elif not entry or sessions.unattended(entry):  # elsewhere the user answers the dialog
        out({"hookSpecificOutput": {"hookEventName": event, "decision": {"behavior": "deny", "message": why}}})


def _unchecked(why):
    """PreToolUse output for a call the gate couldn't check. An ask shows Claude Code's own dialog (no
    PermissionRequest follows): right where someone sits at the session, a stall in a background one."""
    if _state.get("background"):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": why + ". Nothing ran; retry it in a moment."}}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                   "permissionDecisionReason": why}}


def _arm(event):
    _state["armedAt"] = time.monotonic()
    secs = WATCHDOG.get(event)
    if secs:
        try:
            signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, secs)
        except (ValueError, OSError, AttributeError):
            pass


def _arm_hold():
    """The gate starts waiting for a decision: give it longer than a check gets."""
    _state["holding"] = True
    signal.setitimer(signal.ITIMER_REAL, max(1.0, HOLD_WATCHDOG - (time.monotonic() - _state["armedAt"])))


def protocol(cfg):
    text = (PLUGIN / "skills" / "managed-session" / "protocol.md").read_text()
    return text.replace("{user_name}", cfg.user_name)


# what the human typed or ran: slash commands, `!` shell commands and local commands
HUMAN_TAGS = ("command-name", "command-message", "command-args", "bash-input", "bash-stdout", "bash-stderr",
              "local-command-stdout", "local-command-stderr", "local-command-caveat")


def is_orch_prompt(prompt):
    """True for prompts no human typed: orchAgent mail, and what Claude Code injects as a prompt (background-task
    completions, cross-session and agent messages, monitor events, reminders, webhook payloads…)."""
    p = (prompt or "").lstrip()
    if p.startswith(("[orchAgent]", "orchAgent mailbox", "Another Claude session sent a message")):
        return True
    # Claude Code's own tags are hyphenated (task-notification, system-reminder…); a prompt that starts with
    # <div>, <svg> or <Button …> is the human pasting markup
    m = re.match(r"<([a-zA-Z][\w]*-[\w-]*)[\s>]", p)
    return bool(m) and m.group(1) not in HUMAN_TAGS


REMINDER = ("[orchAgent] You are the orchAgent master. By default, hand the work in this message to a session: a new "
            "one, unless it depends on a session's unfinished work. Do it yourself only when the user asks you to do it "
            "yourself.")
EVENT_LINE = re.compile(r"(APPROVAL|ASK|ANSWERED_IN_SESSION|BLOCKED|BLOCKED_AUTO|AUTO_OFF|CODE_UNCHECKED|DONE|REPORT|NEEDS_INPUT|IDLE|"
                        r"STALLED|CHECKIN|INBOX|DELIVER|DIGEST|WATCHING|WATCH_BUSY|WATCH_ERROR) ")


def remind_master(cfg, sessions, sid, prompt):
    """With each prompt the user types to the master: what it read at startup fades in a long session."""
    if is_orch_prompt(prompt) or EVENT_LINE.match(prompt.lstrip()) or not sessions.is_master(cfg, sid) or \
            sessions.headless_claude_ancestor():
        return
    out({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": REMINDER}})


def _users_word(step, *args):
    """A step of confirm.py. An error holds up no call: without the record, `orch` refuses."""
    try:
        from orchagent import confirm
        return getattr(confirm, step)(*args)
    except Exception as e:
        _log_error(e)
        return None


def _answers_text(resp):
    if isinstance(resp, dict):
        ans = resp.get("answers")
        if isinstance(ans, dict):
            return "; ".join(f"{k} → {v}" for k, v in ans.items())
        if ans:
            return str(ans)
    return str(resp)[:2000] if resp else ""


def main():
    global _cfg
    event = sys.argv[1] if len(sys.argv) > 1 else ""
    if os.environ.get("ORCH_JUDGE"):
        return
    _state["event"] = event
    _arm(event)
    bad = None
    try:
        data = _read_input()
    except (ValueError, RecursionError) as e:  # raised once it is known where to look for the session
        data, bad = None, e
    from orchagent import config
    try:
        cfg = _cfg = config.load()
    except Exception as e:
        return _no_config(event, e, data, bad)
    _state["registries"] = [cfg.state_dir / "managed.json"]
    if bad:
        raise bad
    from orchagent import mailbox, queue, sessions, store

    sid = data.get("session_id")
    if not sid:
        if _found():
            raise ValueError("the hook's input has no session_id")
        return
    cwd = data.get("cwd") or os.getcwd()
    if event == "PreToolUse":
        _users_word("forget", cfg)  # first, whatever happens then: what the user was asked ends with the next call
    managed = sessions.managed_entry(cfg, sid, cwd)
    if not managed and event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest"):
        managed = sessions.resumed(cfg, sid)  # (the others may be a stopped process's last ones)
    if not managed and _found():
        raise ValueError("managed.json is damaged or lacks this session")
    if managed and event == "SessionStart":
        managed = sessions.follow_switch(cfg, managed, sid)
    _state["managed"] = bool(managed)
    _state["background"] = bool(managed) and sessions.unattended(managed)
    if managed:
        try:
            config.note_state(cfg)
        except OSError as e:
            _log_error(OSError(f"can't note the state folder beside the config: {e}"))
    if event == "SessionStart":
        # before the workspace check: the master's own folder is outside it
        try:
            from orchagent import service
            service.heal_current(cfg, PLUGIN)
        except Exception:
            pass
    if event == "UserPromptSubmit" and not managed:
        remind_master(cfg, sessions, sid, data.get("prompt") or "")  # the master may run outside the workspace
    asked = _users_word("ask", cfg, data) if event == "PreToolUse" and not managed else None
    if asked:  # before the workspace check: the master's folder is outside it
        out({"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "ask", "permissionDecisionReason": asked}})
    if not managed and not cfg.in_workspace(cwd):
        return
    pid = sessions.claude_ancestor_pid() if event in ("SessionStart", "UserPromptSubmit") else None
    base = {"cwd": cwd, "transcript": data.get("transcript_path"),
            "managed": bool(managed) or (None if sessions.releasing(cfg, sid) else False),  # None: it stays as it was
            "stopped": False if managed else None,
            "managedName": (managed or {}).get("name"),
            "managedEntry": sessions.for_live(managed) if managed else None, "pid": os.getppid(),
            "claudePid": pid, "claudeStarted": sessions.process_started(pid) if pid else None,
            "permissionMode": data.get("permission_mode")}

    if event == "SessionStart":
        sessions.live_update(cfg, sid, **base, state="idle", startedAt=store.now(), source=data.get("source"),
                             endedAt="")
        if managed and managed.get("kind") != "inbox":  # the inbox agent has its own instructions
            ctx = protocol(cfg)
            mailbox.gather(cfg, sessions.lineage(managed), sid)
            # a tmux session's mail waits for a turn: after /clear, or when it is opened to look at, none follows
            mail = mailbox.take(cfg, sid) if managed.get("kind") != "tmux" else []
            if mail:
                ctx += "\n\nPending messages:\n\n" + mailbox.format(cfg, mail)
            out({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}})

    elif event == "UserPromptSubmit":
        prompt = data.get("prompt") or ""
        # a `claude -p` prompt or an orchAgent message isn't a human at the keyboard (no presence window)
        human = not is_orch_prompt(prompt) and not sessions.headless_claude_ancestor()
        sessions.live_update(cfg, sid, **base, state="busy", turnStartedAt=store.now(), lastPrompt=prompt[:300],
                             tool="", needs="", lastPromptAt=store.now() if human else None,
                             turnBy="human" if human else "orch", turnTools=0, recentTools=[])
        if managed:
            if human:
                queue.mark_answered_in_session(cfg, sid, prompt)
            mailbox.gather(cfg, sessions.lineage(managed), sid)
            mail = mailbox.take(cfg, sid)
            if mail:
                out({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                            "additionalContext": "Messages from orchAgent arrived:\n\n"
                                                                 + mailbox.format(cfg, mail)}})

    elif event == "PreToolUse":
        inp = data.get("tool_input") or {}
        hint = inp.get("description") or inp.get("command") or inp.get("file_path") or inp.get("pattern") or ""
        hint = re.sub(r"[ \t]+", " ", str(hint))
        tool_at = store.now()

        def record():
            sessions.live_update(cfg, sid, **base, state="busy", tool=f"{data.get('tool_name')}: {store.cut(hint, 120)}",
                                 toolAt=tool_at, needs="")
            sessions.note_tool(cfg, sid, f"{data.get('tool_name')}: {store.cut(hint, 80)}")

        def on_hold():
            _arm_hold()
            record()

        if managed:  # the gate first: its answer must not wait behind live-state bookkeeping
            from orchagent import gate
            res = None
            try:
                res = gate.pre_tool_use(cfg, data, on_hold=on_hold)
                if res:
                    out(res)
            finally:
                # recorded when the hold began. Not again after it: the turn may have ended meanwhile
                if _state.get("holding") and \
                        (res or {}).get("hookSpecificOutput", {}).get("permissionDecision") != "allow":
                    sessions.tool_refused(cfg, sid, tool_at)
        if not _state.get("holding"):
            record()

    elif event == "PermissionRequest":
        if managed:
            from orchagent import gate
            res = gate.permission_request(cfg, data)
            if res:
                out(res)

    elif event == "PermissionDenied":
        # auto mode's classifier blocked a call: the user decides, and PreToolUse lets the retry past the classifier
        if managed:
            from orchagent import gate
            if gate.permission_denied(cfg, data):
                sessions.live_update(cfg, sid, **base, needs="blocked by auto mode", needsAt=store.now())

    elif event == "PostToolUse":
        if managed:
            queue.sweep_dead_gates(cfg, sid)
            from orchagent import gate
            gate.ran(cfg, data)
            if data.get("tool_name") == "Bash":
                from orchagent import review
                review.finished(cfg, sid, managed, queue.fingerprint("Bash", data.get("tool_input") or {}))
        if managed and data.get("tool_name") == "AskUserQuestion":
            qs = (data.get("tool_input") or {}).get("questions") or []
            q = qs[0] if qs else {}
            item = queue.create(cfg, "question", sid, managed.get("project") or cfg.project_of(cwd),
                                question=" / ".join(x.get("question", "") for x in qs)[:2000],
                                options=[o.get("label", str(o)) if isinstance(o, dict) else str(o)
                                         for o in (q.get("options") or [])],
                                via="AskUserQuestion")
            def apply(it):
                it.update({"status": "answered_in_session", "answer": _answers_text(data.get("tool_response")),
                           "answeredBy": "user", "answeredAt": store.now()})
            queue._update(cfg, item["id"], apply)
            queue._log(cfg, "answered_in_session", id=item["id"], sessionId=sid)

    elif event == "Notification":
        msg = data.get("message") or ""
        ntype = data.get("notification_type") or ""
        if ntype:
            state = {"permission_prompt": "needs_input", "idle_prompt": "idle"}.get(ntype)
        else:
            state = "needs_input" if "permission" in msg.lower() else None
        sessions.live_update(cfg, sid, **base, state=state,
                             needs=store.cut(msg, 200) if state == "needs_input" else "",
                             needsAt=store.now() if state == "needs_input" else None)

    elif event == "Stop":
        if managed:
            queue.sweep_dead_gates(cfg, sid)
            mailbox.gather(cfg, sessions.lineage(managed), sid)
            mail = mailbox.take(cfg, sid)
            if mail:
                sessions.live_update(cfg, sid, **base, state="busy", tool="reading orchAgent message")
                out({"decision": "block", "reason": mailbox.format(cfg, mail, for_stop=True)})
                return
        sessions.live_update(cfg, sid, **base, state="idle", turnEndedAt=store.now(), tool="")

    elif event == "SessionEnd":
        sessions.session_ended(cfg, sid, sessions.claude_ancestor_pid(), **base, endedAt=store.now(),
                               reason=data.get("reason"))


def _log_error(e):
    try:
        if _cfg is not None:
            _cfg.state_dir.mkdir(parents=True, exist_ok=True)
            with open(_cfg.state_dir / "hook-errors.log", "a") as fh:
                fh.write(f"{sys.argv[1:]} {e!r}\n")
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:  # never break a session
        if not isinstance(e, SystemExit):
            _log_error(e)
            if _state["event"] == "PreToolUse" and _is_managed():
                # the gate failed: a managed session's call is not let through unchecked
                out(_unchecked("orchAgent couldn't check this call"))
            elif _state["event"] == "PermissionRequest" and _is_managed() and _state.get("background"):
                # nobody sits at a background session to answer the dialog that printing nothing would show
                out({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
                    "behavior": "deny", "message": "orchAgent couldn't decide this in time; it stays queued. "
                    "Continue with other work and retry this call later."}}})
    sys.exit(0)
