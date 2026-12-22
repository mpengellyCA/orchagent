"""Permission gate for managed sessions (approach C: short hold, then queue).

permission_request() handles the PermissionRequest hook; pre_tool_use() enforces the hard floor in every
permission mode, and for a session in orchAgent's tmux also holds what the master has to decide, before Claude
Code raises its prompt. Both return the full hook output object, or None for "print nothing" (the normal flow).

In Claude Code's auto mode, its classifier judges what the floor, deny and changed-code rules leave: pre_tool_use prints
nothing for it, permission_denied() takes what was blocked to the user, and only their approval lets the retry past.
What a delegation lifts from the floor is the master's to decide there.
"""
import functools
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from . import judge as judge_mod
from . import mailbox, policy, queue, review, sessions, store

POLL = 0.5
PR_BUDGET = 80.0  # seconds: the PermissionRequest hook is killed at 90, and a killed gate can't clean up
# the PreToolUse hold ends sooner: the call is checked once more after it, inside the hook's 85 s watchdog
EARLY_BUDGET = 75.0
# the tools (and mcp__*) and permission modes Claude Code raises prompts for: only these are held in PreToolUse
EARLY_TOOLS = ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch")
EARLY_MODES = ("acceptEdits", "default", "manual")
# verdicts that mean "the check didn't finish": PreToolUse must not let these through unchecked
UNFINISHED = ("judge:too-slow", "judge:error", "judge:too-many-globs", "judge:nul")
QUEUED = ("orchAgent is reviewing this as request {id} ({rule}). Don't wait. Carry on with other work or try "
          "an alternative approach. You'll get an `[orchAgent]` message when it's decided; then retry the same call.")
QUEUED_OFFLINE = ("orchAgent: this is queued as request {id} ({rule}). The master is offline, so it waits for the "
                  "master or {user}. Don't wait: carry on with other work. You'll get an `[orchAgent]` message when "
                  "it's decided; then retry the same call.")
NOT_DECIDED = ("orchAgent: request {id} was closed or used by another call before this one could use it. Nothing ran. "
               "If you still need it, retry the same call: it files a new request.")
STOPPED = "orchAgent: the wait for request {id} was stopped. Nothing ran, and the request stays queued."

FLOOR_QUEUED = ("orchAgent: this needs {user}'s approval: request {id} ({rule}). Don't wait, and don't try to get "
                "the same effect another way: carry on with other work. You'll get an `[orchAgent]` message when "
                "it's decided; then retry the same call.")
FLOOR_OFFLINE = ("orchAgent: this needs {user}'s approval: request {id} ({rule}). The master is offline, so it waits "
                 "for {user} on the dashboard. Don't try to get the same effect another way: carry on with other "
                 "work; you'll get an `[orchAgent]` message when it's decided.")
MIXED = ("orchAgent: the master may approve {rule} here, but this command also does something that isn't plainly allowed. "
         "Nothing ran. Run the delegated command by itself, and the rest as a call of its own.")
MOVED_ON = ("orchAgent: request {id} was decided, but what this call would do changed while it waited. Nothing ran. Retry "
            "the same call: it is checked again.")
TOO_MANY = ("orchAgent: this command names too many files to approve; split it. Nothing ran, and no request was filed.")
CODE_DIFFERS = "the changed code is different now"
NOT_RECORDED = "the files it names weren't recorded when this was filed; they may have changed"
MAX_NAMED, MAX_LOOKS = 5000, 500_000  # files and folders a command may name, and paths tried to find them
# files whose content is compared, and up to how many bytes; others are known by their inode's state
MAX_HASHED_FILES, MAX_HASHED = 64, 8 * 1024 * 1024
NODE_ENDS = (".js", ".cjs", ".mjs", ".json", ".node", ".ts", ".tsx", ".jsx")
APPROVAL_SECONDS = 24 * 3600       # how long the user's approval of a floor or auto item waits for its call
ASKED_RULE = "auto:asked"
OWN_REPORT = {"allow:orch-report"}
# the whole of what Claude Code 2.1.356 says when its classifier gave no verdict. Any other reason counts as a block
NO_VERDICT = re.compile(r"(Classifier unavailable( - blocking for safety)?|"
                        r"Auto mode could not evaluate this action( and is blocking it for safety)?)\.?\s*")
TOO_LONG = re.compile(r"Auto mode classifier transcript exceeded context window, so this action was not reviewed and did "
                      r"not run\.?( Nobody can approve it here\.)?( Shorten the conversation or start a new session to "
                      r"continue\.)?\s*")
TOO_LONG_CHILD = ("[orchAgent] This conversation is too long for auto mode's check: your calls aren't reviewed and don't run. "
                  "It won't pass by waiting. Run /compact if you can; if not, end your turn and ask {user} to. They were told.")
NO_VERDICTS, NO_VERDICT_SECONDS, NO_VERDICT_AGAIN = 3, 300, 3600  # so many in so long are said, once an hour
ASKED = ("auto mode asks before this call: it paused after several blocks, or a protected path or one of your ask rules "
         "is involved")


class GateKilled(BaseException):
    """Claude Code terminated the gate mid-hold. In PermissionRequest: the human answered the dialog in the
    session. In PreToolUse there is no dialog: the turn was interrupted or the session closed.
    Not an Exception: the handlers that catch those (a failed branch lookup) must not swallow it."""


def queued_message(item, cfg=None):
    if item.get("category") in queue.USER_ONLY and cfg is not None:
        return FLOOR_QUEUED.format(user=cfg.user_name, id=item["id"], rule=item.get("rule"))
    return QUEUED.format(id=item["id"], rule=item.get("rule") or item.get("category"))


def _branch(cwd):
    """The current branch (also on a repo with no commits yet; "HEAD" when detached), "" outside a repository, None when
    that couldn't be found out. At most 2 s in all."""
    end = time.monotonic() + 2
    for args in (["symbolic-ref", "--short", "-q", "HEAD"], ["rev-parse", "--abbrev-ref", "HEAD"]):
        try:
            if end - time.monotonic() <= 0.05:
                return None
            r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                               timeout=end - time.monotonic(), env={**os.environ, "LC_ALL": "C"})
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
            if "not a git repository (or any" in r.stderr:  # not "…: <path>", a worktree whose repository is missing
                return ""
        except Exception:
            return None
    return None


def _exact_rule(tool, tool_input):
    """The Claude Code rule for a session grant, or None. In rule syntax `*` is a wildcard: a command holding one
    would allow far more than was approved, so it gets no rule (each run comes back here instead)."""
    if tool == "Bash":
        c = tool_input.get("command", "")
        return None if "*" in c else c
    for k in policy.FILE_KEYS:
        if tool_input.get(k):
            return tool_input[k]
    return None


def _pr_out(behavior, message=None, updated=None):
    d = {"behavior": behavior}
    if behavior == "deny":
        d["message"] = message or "denied by orchAgent"
        d["interrupt"] = False
    if updated:
        d["updatedPermissions"] = updated
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": d}}


def _ptu_out(decision, reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def _review_current(cfg, item):
    """For an approval of changed code: does it cover the code as it is now? (It may have changed since.)"""
    if item.get("rule") != review.RULE:
        return True
    entry = sessions.managed_entry(cfg, item.get("sessionId"))
    return review.covers(item, review.check_run(cfg, entry, item.get("cwd"), (item.get("input") or {}).get(
        "command") or "", item.get("project"), item.get("branch") or None))


CHANGED_AGAIN = ("orchAgent: request {id} approved the changed code as it was then, and it has changed since. "
                 "Retry the same call: the new code is checked (and goes to review if it's flagged).")


def _decision_out(cfg, item):
    """PermissionRequest output for a decision this call has claimed."""
    d = item["decision"]
    if d["behavior"] == "allow":
        held = None if d.get("by") == "user" else _held_for_user(
            cfg, item["sessionId"], sessions.managed_entry(cfg, item["sessionId"]), item["fingerprint"])
        if held:
            return _pr_out("deny", queued_message(held, cfg))
        if item.get("rule") == review.RULE:
            if not _review_current(cfg, item):
                return _pr_out("deny", CHANGED_AGAIN.format(id=item["id"]))
        if "reviewHashes" in item:
            review.accept(cfg, item)  # the approved files' contents count as reviewed
        updated = None
        if d.get("scope") == "session":
            rc = _exact_rule(item.get("tool", ""), item.get("input") or {})
            if rc:
                updated = [{"type": "addRules", "rules": [{"toolName": item["tool"], "ruleContent": rc}],
                            "behavior": "allow", "destination": "session"}]
        return _pr_out("allow", updated=updated)
    return _pr_out("deny", f"orchAgent: request {item['id']} was denied: {d.get('reason') or 'no reason given'}. "
                           "Try an alternative approach.")


def _review_extra(rv, v):
    """The queue item fields for a run whose changed code was flagged."""
    return {"review": rv["report"], "reviewSummary": review.summary(rv), "reviewHashes": rv["hashes"],
            "reviewLeftOut": rv["leftOut"], "reviewRepo": rv["common"], "reviewAt": rv["at"],
            "reviewBaselines": rv.get("baselines") or {},
            "runnerRule": next(iter(sorted(review.RUNNER_RULES & ({v.rule} | set(v.allows)))), v.rule)}


REVIEW_OFFLINE = ("orchAgent: this runs code the session changed that needs review ({summary}), and the master is "
                  "offline. It is queued as request {id} for {user} on the dashboard. Don't work around it; continue "
                  "with other work and retry this exact call later.")
UNCHECKED_CODE = ("orchAgent couldn't check the changed code ({why}). Nothing ran, and it can't be approved. Try again in a "
                  "moment: what was checked is remembered. If that doesn't help, stash large changes or move them out of the "
                  "repo, or ask {user} to run it in a terminal of their own.")
UNCHECKED_BG = ("orchAgent couldn't check this call ({why}). Nothing ran. Retry it in a moment; if it keeps "
                "happening, split it into simpler commands.")


def _unchecked(cfg, ctx, rv):
    """The answer to a call whose changed code couldn't be checked: nobody can approve what isn't known. The watcher tells
    the master and the user, at most once an hour for a session."""
    sid, now = ctx[0], time.time()
    if now - (store.parse_ts((sessions.live_get(cfg, sid).get("codeUnchecked") or {}).get("at")) or 0) > NO_VERDICT_AGAIN:
        sessions.live_update(cfg, sid, codeUnchecked={"at": store.now(), "why": rv["incomplete"]})
    return UNCHECKED_CODE.format(why=rv["incomplete"], user=cfg.user_name)


def _runs(rv):
    return f" It also runs code the session changed: {review.summary(rv)}." if rv else ""


def _claim_decision(cfg, sid, entry, fp, accept=None, by=None, call=None):
    """The decision this retry may use, claimed atomically so a `once` grant serves exactly one call. Grants
    filed under the session's earlier ids count: a woken background session comes back under a new id."""
    lineage = sessions.lineage(entry) - {sid}
    for _ in range(8):
        hit = queue.find_decision(cfg, sid, fp, lineage, accept)
        if not hit:
            return None
        won = queue.claim(cfg, hit["id"], by=by, call=call)
        cur = queue.get(cfg, hit["id"]) or hit
        if _denied(cur):
            return cur  # also to an identical call that came second: it hears why
        if won and (not accept or accept(cur)):  # as it was claimed: it may have been decided anew since it was found
            return cur
    return None


def _auto(event):
    return event.get("permission_mode") == "auto"


def _file_state(path, read=True):
    try:
        st = os.stat(path)
    except OSError:
        return "gone"
    if read and st.st_size <= MAX_HASHED:
        try:
            with open(path, "rb") as fh:
                return hashlib.sha256(fh.read(MAX_HASHED + 1)).hexdigest()
        except OSError:  # it may be readable for the call, as in `sudo cat x`
            pass
    return f"{st.st_ino} {st.st_size} {st.st_mtime_ns} {st.st_ctime_ns}"


def _names(command):
    """The words of a command that may name a file, and what an interpreter makes of them: `python -m a.b`, `node dir`."""
    names = {}
    for seg in [command, *map(str, policy.segments(command))]:
        words = [re.sub(r"^\d*[<>&|]+", "", re.sub(r"\$(PWD\b|\{PWD\})", ".", re.sub(
            r"\$(HOME\b|\{HOME\})", lambda m: os.path.expanduser("~"), w))) for w in policy._words(seg) or seg.split()]
        tools = [os.path.basename(w) for w in words]
        python = any(re.fullmatch(r"(python|pypy)[\d.]*", t) for t in tools)
        node = any(t in ("node", "nodejs", "bun", "deno", "tsx", "ts-node") for t in tools)
        own = []
        for w, following in zip(words, [*words[1:], ""]):
            value = w.partition("=")[2]
            # `--file=x`, `-fx`, `@x`, `x::test`
            own += w, value, w[2:] if w[:1] == "-" else "", w.lstrip("@"), value.lstrip("@"), w.partition("::")[0]
            m = python and re.fullmatch(r"-[A-Za-z]*?m(.*)", w)
            if m:
                parts = (m[1] or following).split(".")
                own += ["/".join(parts) + ".py", *("/".join(parts[:n + 1]) + "/__init__.py" for n in range(len(parts))),
                        "/".join(parts) + "/__main__.py"]
        ends = ["/__main__.py"] * python + [d + e for d in ("", "/index") for e in NODE_ENDS] * node + \
            ["/package.json"] * node
        names.update(dict.fromkeys([*own, *(n + end for n in own if n for end in ends)]))
    return [n for n in names if n and len(n) <= 4096]


def _named(command, cwd):
    """The files and folders a command names, resolved through links; None if there are too many. A name may be below any
    folder that the command names: it can `cd` there."""
    absolute, dotted, plain = [], [], {}
    for name in map(os.path.expanduser, _names(command)):
        first = name.split("/")[0]
        if not first:
            absolute.append(name)
        elif first in (".", ".."):
            dotted.append(name)
        else:
            plain.setdefault(first, []).append(name)
    found, folders, looks = set(), [cwd], 0
    for folder in folders:  # it grows
        there = plain
        if len(plain) > 100:  # many words, as in a heredoc: only those that are there
            try:
                entries = os.listdir(folder)
                looks += len(entries)
                there = plain.keys() & set(entries)
            except OSError:
                pass
        names = [*absolute, *dotted, *(n for first in there for n in plain[first])]
        absolute = []
        looks += len(names)
        if looks > MAX_LOOKS:
            return None
        for name in names:
            path = os.path.join(folder, name)
            if not os.path.exists(path):
                continue
            real = os.path.realpath(path)
            if real in found or real.startswith(("/proc/", "/sys/")):
                continue
            found.add(real)
            if len(found) > MAX_NAMED:
                return None
            if os.path.isdir(real):
                folders.append(real)
    return sorted(found)


def _files(tool, inp, cwd):
    """What a call names on disk, as one value to compare: a file tool's target, resolved through links, and for Bash a
    digest of the files and folders the command names and the state of those files. None: too many to approve. Not seen:
    what those files load in turn, what is in a folder, globs, and names the shell puts together from other variables."""
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = next((inp[k] for k in policy.FILE_KEYS if isinstance(inp.get(k), str)), "")
        return os.path.realpath(os.path.join(cwd, os.path.expanduser(p)))
    if tool != "Bash":
        return ""
    named = _named(str(inp.get("command") or ""), cwd)
    if named is None:
        return None
    states = [(p, "" if os.path.exists(p) and not os.path.isfile(p) else _file_state(p, n < MAX_HASHED_FILES))
              for n, p in enumerate(named)]
    return hashlib.sha256(json.dumps(states).encode()).hexdigest()


def _too_many(tool, inp, cwd):
    return tool == "Bash" and _named(str(inp.get("command") or ""), cwd) is None


def _names_files(tool, inp, cwd):
    return bool(_files(tool, inp, cwd)) if tool != "Bash" else _named(str(inp.get("command") or ""), cwd) != []


def _compare(tool, inp, cwd):
    """A test for queue items: is this the very call that the user was shown? "" if not, "same" if it is, and "changed",
    "expired" or "unknown" (filed before items had `files`) if it is but an approval of it doesn't count.
    The fingerprint says only that it reads alike: the same text does something else in another folder, on another branch or with other files. An item that doesn't say where it
    was asked (an old one, or the branch wasn't found) is for no call."""
    branch, files = functools.cache(lambda: _branch(cwd)), functools.cache(lambda: _files(tool, inp, cwd))

    def compare(item):
        if not item.get("cwd") or os.path.realpath(item["cwd"]) != os.path.realpath(cwd) or \
                not queue.same_input(tool, item.get("input"), inp) or \
                tool == "Bash" and (item.get("branch") is None or item["branch"] != branch()):
            return ""
        if "files" not in item and not item.get("codeChanged"):
            return "unknown"
        if item.get("codeChanged") or item.get("files") is None or item["files"] != files():
            return "changed"
        if item.get("category") in queue.USER_ONLY and item.get("decision") and \
                time.time() - (store.parse_ts(item["decision"].get("at")) or 0) > APPROVAL_SECONDS:
            return "expired"
        return "same"
    return compare


def _same_call(tool, inp, cwd):
    compare = _compare(tool, inp, cwd)
    return lambda item: compare(item) == "same"


def _create(cfg, ctx, fp, category, rule, **extra):
    sid, entry, cwd, tool, inp, project = ctx
    return queue.create(cfg, "permission", sid, project, tool=tool, input=inp, cwd=cwd, branch=_branch(cwd),
                        files=_files(tool, inp, cwd), fingerprint=fp, category=category, rule=rule, **extra)


def _open_item(cfg, ctx, fp, category):
    """The open floor or auto item for this very call. If a file it names changed since, then the item says so and takes
    the files as they are now, and an answer to what it was before is refused (queue.revise)."""
    sid, entry, cwd, tool, inp, project = ctx
    compare = _compare(tool, inp, cwd)
    item = queue.find_open(cfg, sid, fp, sessions.lineage(entry), category, compare)
    state = item and compare(item)
    if state in ("changed", "unknown"):
        files = _files(tool, inp, cwd)
        why = "a file it names has changed since" if state == "changed" else \
            NOT_RECORDED if _names_files(tool, inp, cwd) else ""
        if files is not None and not queue.revise(cfg, item["id"], why, files=files):
            return None  # decided meanwhile
    return item and queue.get(cfg, item["id"])


def _review_item(cfg, ctx, fp, extra):
    """The open item for a run of changed code that was flagged. If the user wasn't asked about this code yet, then an open
    item of theirs for the call says so now, and their earlier approvals were for other code: they no longer count."""
    sid, entry, cwd, tool, inp, project = ctx
    item = queue.find_open(cfg, sid, fp, sessions.lineage(entry), "judge")
    if item and _same_code(item, extra):
        return item
    ids = sessions.lineage(entry) | {sid}
    code = {"codeHashes": extra["reviewHashes"], "codeBaselines": extra["reviewBaselines"]}
    for it in queue.list(cfg):
        if it.get("fingerprint") != fp or it.get("sessionId") not in ids or it.get("category") not in queue.USER_ONLY or \
                all((it.get(k) or {}) == v for k, v in code.items()) and "codeHashes" in it:
            continue
        if it.get("status") in queue.OPEN and _compare(tool, inp, cwd)(it) and \
                queue.revise(cfg, it["id"], f"code it runs has changed since, and the check flagged it: "
                             f"{store.cut(extra['reviewSummary'], 300)}", **code, files=_files(tool, inp, cwd)):
            continue
        it = queue.get(cfg, it["id"]) or it
        if it.get("status") == "decided" and not it.get("consumed") and not _denied(it):
            queue._update(cfg, it["id"], lambda i: i.update(codeChanged=True))
    if item and queue.revise(cfg, item["id"], CODE_DIFFERS, **extra):
        return queue.get(cfg, item["id"])
    # none, or decided meanwhile: that decision was on the code as it was; this is a new request
    return _create(cfg, ctx, fp, "judge", review.RULE, **extra)


def _same_code(item, extra):
    """Does the item say already what the check found?"""
    return item.get("reviewHashes") == extra["reviewHashes"] and \
        (item.get("reviewBaselines") or {}) == extra["reviewBaselines"]


def _floor_item(cfg, ctx, fp, rule, extra):
    """The open item of a floor call, a new one if there is none. `extra`: the changed code it would run, if that was
    flagged (_review_extra). The user sees both, and their approval covers exactly that code."""
    item = _open_item(cfg, ctx, fp, "floor")
    if item and extra and not _same_code(item, extra):
        queue.revise(cfg, item["id"], CODE_DIFFERS if "reviewHashes" in item else "it runs changed code that was flagged",
                     **extra)
        item = queue.get(cfg, item["id"])
    item = item or _create(cfg, ctx, fp, "floor", rule, **extra)
    if item.get("status") == "pending":
        item = queue.escalate(cfg, item["id"], _floor_why(cfg, ctx, fp, rule))
    return item


def _denied(item):
    return (item.get("decision") or {}).get("behavior") == "deny"


def _past_classifier(same):
    """A test for decisions: may it stand in for auto mode's classifier? Only the user's approval of the very call it
    stopped may: not the master's, given when the session was in another mode, nor one of a floor call. A denial counts
    whoever gave it, for what."""
    return lambda item: _denied(item) or \
        item.get("category") == "auto" and item["decision"].get("by") == "user" and same(item)


def _held_for_user(cfg, sid, entry, fp):
    """The open item of a call that auto mode stopped. While there is one, only the user's approval carries the call on,
    whatever mode the session is in now. By fingerprint: a small change to the call is no way around it."""
    return queue.find_open(cfg, sid, fp, sessions.lineage(entry), "auto")


def _users_again(cfg, ctx, fp):
    """The open item of a call that auto mode stopped earlier and that is still the user's, in any mode: a new one if it
    was denied, or approved as something else than it is now. Else None. Otherwise a session could try until the
    classifier, or the master in another mode, lets it through."""
    sid, entry, cwd, tool, inp, project = ctx
    item = _open_item(cfg, ctx, fp, "auto") or _held_for_user(cfg, sid, entry, fp)
    if item:
        return item
    ids, compare = sessions.lineage(entry), _compare(tool, inp, cwd)
    last = queue.newest(cfg, sid, fp, ids, "auto")
    if not last:
        return None
    if last.get("status") == "decided" and _denied(last):
        reason = (last.get("decision") or {}).get("reason") or "no reason given"
        # (none: another decision came in this moment. The call is still refused; its retry uses that)
        return _file_stopped(cfg, ctx, fp, f"it tries again what was denied as {last['id']}: {reason}") or last
    last = queue.newest(cfg, sid, fp, ids, "auto", compare)
    if not last or last.get("status") != "decided" or last.get("consumed") or compare(last) == "same":
        return None
    return _file_stopped(cfg, ctx, fp, f"{last['id']} was approved" + {
        "expired": ", but that is more than a day ago", "unknown": _unused(tool, inp, cwd)}.get(
            compare(last), ", but a file it names or the code it runs has changed since"))


def _unused(tool, inp, cwd):
    """Why an approval from before items had `files` isn't used."""
    return f", but {NOT_RECORDED}" if _names_files(tool, inp, cwd) else " before an update of orchAgent, so it asks again"


def _floor_why(cfg, ctx, fp, rule):
    sid, entry, cwd, tool, inp, project = ctx
    compare = _compare(tool, inp, cwd)
    old = queue.newest(cfg, sid, fp, sessions.lineage(entry), "floor", lambda i: i.get("decision") and compare(i))
    unused = old and compare(old) == "unknown" and not _denied(old) and not old.get("consumed")
    return f"floor: {rule}" + (f". {old['id']} was approved{_unused(tool, inp, cwd)}" if unused else "")


def _stopped_before(cfg, event, ctx, fp):
    """PreToolUse output for such a call, or None."""
    sid, entry, cwd, tool, inp, project = ctx
    if not _held_for_user(cfg, sid, entry, fp):
        last = queue.newest(cfg, sid, fp, sessions.lineage(entry), "auto")
        if last and last.get("status") == "decided" and _denied(last):
            hit = _claim_early(cfg, event, sid, entry, fp, accept=_denied)
            if hit:
                return _ptu_decision(hit)  # first it hears why
    item = _users_again(cfg, ctx, fp)
    return _ptu_out("deny", queued_message(item, cfg)) if item else None


def _file_stopped(cfg, ctx, fp, why):
    """The open item for a call that auto mode stopped, a new one if there is none. None when a decision waits for the
    call: the retry uses that."""
    sid, entry, cwd, tool, inp, project = ctx
    lineage = sessions.lineage(entry) - {sid}
    same = _same_call(tool, inp, cwd)
    with store.locked(cfg.state_dir / "locks" / "auto-blocked", None, write=False):  # parallel calls
        item = _open_item(cfg, ctx, fp, "auto")
        if item or queue.find_decision(cfg, sid, fp, lineage, _past_classifier(same)) or _too_many(tool, inp, cwd):
            return item
        return _create(cfg, ctx, fp, "auto", "auto:blocked", status="escalated",
                       escalation={"why": why, "by": "gate", "at": store.now()})


def _delegated(v):
    """The delegations without which (a part of) this call would be the floor's, as a rule for its item, or None."""
    return " ".join(sorted({r for r in (v.rule, *v.allows) if r.startswith("delegated:")})) or None


def is_interactive(entry):
    """Sessions orchAgent runs itself (background, tmux) and headless (`claude -p`) children aren't interactive."""
    if sessions.unattended(entry):
        return False
    return not sessions.headless_claude_ancestor()


def _in_tmux(entry):
    """A session in orchAgent's tmux is never left at a prompt: what isn't decided is denied and stays queued."""
    return entry.get("kind") == "tmux"


def _user_present(cfg, sid):
    """Did the user type in this session a moment ago, in a turn they started? (A turn the master relayed isn't
    the user at the keyboard.)"""
    live = sessions.live_get(cfg, sid)
    last = store.parse_ts(live.get("lastPromptAt"))
    return bool(last and time.time() - last < cfg.presence_seconds and live.get("turnBy") != "orch")


def _context(cfg, event):
    sid = event.get("session_id")
    entry = sessions.managed_entry(cfg, sid)
    if not entry:
        return None
    cwd = event.get("cwd") or entry.get("cwd") or os.getcwd()
    tool = event.get("tool_name") or ""
    inp = event.get("tool_input") or {}
    project = entry.get("project") or cfg.project_of(cwd)
    return sid, entry, cwd, tool, inp, project


def permission_request(cfg, event, *, clock=time.monotonic, sleep=time.sleep, judge=judge_mod.run,
                       interactive=None):
    ctx = _context(cfg, event)
    if not ctx:
        return None
    sid, entry, cwd, tool, inp, project = ctx
    fp = queue.fingerprint(tool, inp)
    started = clock()
    auto, same = _auto(event), _same_call(tool, inp, cwd)
    held = None if auto else _held_for_user(cfg, sid, entry, fp)

    def users(hit):
        return hit["decision"].get("by") == "user" and same(hit)

    @functools.cache
    def check():
        branch = _branch(cwd)
        return branch, policy.evaluate(cfg, project, tool, inp, cwd, branch or None)

    @functools.cache
    def flagged():
        """What the check of the changed code that this would run found (review.check_run), or None."""
        branch, v = check()
        return review.runs_code(v) and not review.just_checked(cfg, sid, fp, event.get("tool_use_id")) and \
            review.check_run(cfg, entry, cwd, str(inp.get("command") or ""), project, branch or None) or None

    def fits(hit):
        if _denied(hit):
            return True
        if hit.get("category") == "auto":  # the user approved it as an ordinary call
            return same(hit) and check()[1].category not in ("floor", "deny")
        if hit.get("category") == "floor":
            return same(hit) and (not auto or check()[1].category == "floor") and review.covers(hit, flagged())
        return not auto and not held

    def recheck(cur):
        """The hook output if the approval of a held call doesn't fit what the call would do by now, else None."""
        now = policy.evaluate(cfg, project, tool, inp, cwd, _branch(cwd) or None)
        flagged = cur.get("rule") != review.RULE and review.runs_code(now) and \
            not review.just_checked(cfg, sid, fp, event.get("tool_use_id")) and \
            review.check_run(cfg, entry, cwd, str(inp.get("command") or ""), project, _branch(cwd) or None)
        if now.category in ("floor", "deny") or flagged or now.rule in UNFINISHED and now.rule != v.rule or \
                cur.get("category") in queue.USER_ONLY and not _same_call(tool, inp, cwd)(cur):
            return _pr_out("deny", MOVED_ON.format(id=cur["id"]))
        return None

    if "incomplete" in (flagged() or {}):
        return _pr_out("deny", _unchecked(cfg, ctx, flagged()))

    # 1. retry fast path
    hit = _claim_decision(cfg, sid, entry, fp, accept=fits) or \
        queue.claim_follow_up(cfg, sid, fp, sessions.lineage(entry) - {sid}, call=event.get("tool_use_id"),
                              prompt=event.get("prompt_id"), last=sessions.live_get(cfg, sid).get("followUp"),
                              accept=users if auto or held else None)
    if hit:
        return _decision_out(cfg, hit)
    if not auto:
        held = held or _users_again(cfg, ctx, fp)

    # 2. policy fast path
    branch, v = check()
    if v.category == "deny":
        return _pr_out("deny", f"orchAgent policy never allows this ({v.rule}). Find another way.")
    if (auto or v.category == "floor") and _too_many(tool, inp, cwd):
        return _pr_out("deny", TOO_MANY)
    extra = {}
    rv = flagged()
    if rv:  # it would run code the session changed that didn't pass the guards: the master decides, or the floor's user
        extra = _review_extra(rv, v)
        if v.category != "floor":
            v = policy.Verdict("judge", review.RULE)
    if auto and v.category != "floor" and not extra:  # Claude Code wants a yes: from the user, also for routine calls
        # but for the session's own reports: the user would hear of nothing while auto mode is paused
        if v.category != "allow" or not {v.rule, *v.allows} <= OWN_REPORT or _writes_file(inp.get("command")) or _held_for_user(cfg, sid, entry, fp) or \
                _denied(queue.newest(cfg, sid, fp, sessions.lineage(entry), "auto") or {}):
            v = policy.Verdict("auto", ASKED_RULE)
    if held and v.category != "floor" and not _user_present(cfg, sid):
        if sessions.master_alive(cfg) or _in_tmux(entry):
            return _pr_out("deny", queued_message(held, cfg))
        queue.mark_prompted(cfg, held["id"])
        return None
    if v.category == "allow" and not held:
        queue._log(cfg, "policy_allow", sessionId=sid, project=project, tool=tool, rule=v.rule, by="policy")
        return _pr_out("allow")

    # 3. presence: the user is at this session, so all but the floor gets the normal prompt
    if v.category != "floor" and _user_present(cfg, sid):
        sessions.live_update(cfg, sid, needs=f"permission prompt shown to the user: {tool}", needsAt=store.now())
        return None

    # 4. queue it (one open item per fingerprint)
    item = _floor_item(cfg, ctx, fp, v.rule, extra) if v.category == "floor" else \
        _review_item(cfg, ctx, fp, extra) if extra else \
        (_open_item(cfg, ctx, fp, v.category) if v.category in queue.USER_ONLY else
         queue.find_open(cfg, sid, fp, sessions.lineage(entry), v.category)) or \
        _create(cfg, ctx, fp, v.category, v.rule)

    if v.category == "floor":  # needs the user: never held
        if sessions.master_alive(cfg):
            return _pr_out("deny", queued_message(item, cfg))
        if _in_tmux(entry):
            return _pr_out("deny", FLOOR_OFFLINE.format(user=cfg.user_name, id=item["id"], rule=v.rule) + _runs(rv))
        queue.mark_prompted(cfg, item["id"])
        return {"systemMessage": f"orchAgent: {v.rule}.{_runs(rv)}"} if rv else None  # beside Claude Code's own prompt
    if auto and extra:  # the master reviews the code, but its approval doesn't answer for the user here: not held
        if sessions.master_alive(cfg):
            return _pr_out("deny", queued_message(item, cfg))
        if _in_tmux(entry):
            return _pr_out("deny", REVIEW_OFFLINE.format(summary=review.summary(rv), id=item["id"], user=cfg.user_name))
        queue.mark_prompted(cfg, item["id"])
        return None
    if v.category == "auto" and item.get("status") != "escalated":
        item = queue.escalate(cfg, item["id"], ASKED)

    # 5. hold. If the human answers the dialog meanwhile, Claude Code kills this process (spike, spec §11):
    # the SIGTERM handler marks the item answered_locally; a SIGKILL is caught later by sweep_dead_gates.
    return _hold(cfg, item, entry, clock, sleep, judge, interactive, started, recheck=recheck)


def _on_term(cfg, item_id):
    """Raise instead of writing here: the signal may land while this process holds the item's lock."""
    def handler(signum, frame):
        raise GateKilled()
    return handler


def _hold(cfg, item, entry, clock, sleep, judge, interactive, started=None, settle=None, recheck=None):
    """Wait for the item's decision and return the hook's answer. PreToolUse passes `settle`, which turns a
    decided item into (its output, whether the decision was used), PermissionRequest `recheck`, which returns its output
    if an approval no longer fits."""
    early = settle is not None
    queue._update(cfg, item["id"], lambda it: it.update(gatePid=os.getpid(), gateEarly=early))
    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            old[sig] = signal.signal(sig, _on_term(cfg, item["id"]))
        except (ValueError, OSError):  # not the main thread
            pass
    track = {"delivered": False, "killed": False}
    try:
        return _hold_loop(cfg, item, entry, clock, sleep, judge, interactive, track,
                          clock() if started is None else started, settle, recheck)
    except GateKilled:
        track["killed"] = True
        for sig in old:
            signal.signal(sig, signal.SIG_IGN)
        if early:  # nobody answered it: it stays open, and a decision that did land is announced below
            return _ptu_out("deny", STOPPED.format(id=item["id"]))
        queue.mark_answered_locally(cfg, item["id"])
        raise SystemExit(0)
    finally:
        for sig, h in old.items():
            signal.signal(sig, signal.SIG_IGN if early else h)  # a second signal must not cut the notice short
        try:
            # only its own: a parallel identical call may be holding the same request
            queue._update(cfg, item["id"], lambda it: it.get("gatePid") == os.getpid() and (
                it.pop("gatePid"), it.pop("gateEarly", None)))
        except KeyError:
            pass
        if not track["delivered"] and (early or not track["killed"]):
            _notify_late_decision(cfg, item["id"])
        if early:
            for sig, h in old.items():
                signal.signal(sig, h)


def _notify_late_decision(cfg, item_id):
    """A decision that landed after this gate stopped looking (apply_decision skipped the notice while the
    gate was alive): send the child its retry notice now."""
    cur = queue.get(cfg, item_id) or {}
    if cur.get("status") != "decided" or cur.get("consumed"):
        return
    if cur.get("gatePid") and queue.pid_alive(cur["gatePid"]):
        return  # a parallel identical call still holds it, and returns the decision itself
    try:
        from . import cli
        cli.notify_child(cfg, cur["sessionId"], cli.decision_notice(cur))
    except Exception:
        pass


def _hold_loop(cfg, item, entry, clock, sleep, judge, interactive, track, started, settle, recheck):
    if interactive is None:
        interactive = is_interactive(entry)
    hold = cfg.interactive_hold_seconds if interactive else cfg.hold_seconds
    budget = EARLY_BUDGET if settle else PR_BUDGET
    tmux = _in_tmux(entry)
    asked = item.get("rule") == ASKED_RULE  # auto mode paused: the session can do nothing else until the user answers
    deadline = min(clock() + (budget if asked else hold), started + budget - 10)

    def deny(text):
        return _ptu_out("deny", text) if settle else _pr_out("deny", text)

    def decided(cur):
        if settle:
            res, track["delivered"] = settle(cur)
            return res
        track["delivered"] = True
        res = recheck(cur) if recheck and not _denied(cur) else None
        if res:
            return res
        won = queue.claim(cfg, cur["id"])
        now = queue.get(cfg, cur["id"]) or cur  # as it was claimed: it may have been decided anew
        if not won and not _denied(now):  # a parallel identical call used it
            return deny(NOT_DECIDED.format(id=cur["id"]))
        anew = recheck and not _denied(now) and now.get("decision") != cur.get("decision")
        return anew and recheck(now) or _decision_out(cfg, now)

    def after_judge(cur):
        if cur.get("status") == "decided":
            return decided(cur)
        text = NOT_DECIDED if cur.get("status") in queue.CLOSED_LOCALLY else \
            FLOOR_OFFLINE if cur.get("category") == "auto" else QUEUED_OFFLINE
        return deny(text.format(user=cfg.user_name, id=cur["id"], rule=cur.get("rule")))

    alive = sessions.master_alive(cfg)
    while (alive or asked and tmux) and clock() < deadline:
        sleep(POLL)
        cur = queue.get(cfg, item["id"]) or item
        if cur.get("status") == "decided":
            return decided(cur)
        if cur.get("status") in queue.CLOSED_LOCALLY:
            return deny(NOT_DECIDED.format(id=cur["id"])) if tmux else None
        alive = sessions.master_alive(cfg)

    cur = queue.get(cfg, item["id"]) or item
    if cur.get("status") == "decided":
        return decided(cur)

    # 6. master offline: the judge, then the human prompt (for a tmux session: denied, and it stays queued)
    if not alive:
        left = started + budget - clock()
        if tmux:
            # not what the master passed on to the user, and not a second time (see _ask_judge)
            if left >= 8 and cur.get("rule") != review.RULE and cur.get("category") != "auto" and \
                    not str(cur.get("rule")).startswith("delegated:") and \
                    cur.get("status") == "pending" and not cur.get("judged"):
                cur = _ask_judge(cfg, cur, judge, min(40, left - 5))
            return after_judge(cur)
        if left < 8 or cur.get("rule") == review.RULE or cur.get("category") == "auto":
            # no time for the judge before the hook is killed (or changed code: not for a one-line judge; or the user's)
            queue.mark_prompted(cfg, cur["id"])
            return None
        if judge(cfg, cur, timeout=min(40, left - 5)) == "allow":
            return after_judge(_judge_allows(cfg, cur))
        queue.mark_prompted(cfg, cur["id"])
        return None

    # 7. master live but undecided: queue and carry on
    return deny(queued_message(cur, cfg))


def _ask_judge(cfg, item, judge, timeout):
    """The item after the offline judge has seen it. It is asked once per item: a session that keeps retrying must
    not get a new chance of a yes each time."""
    if judge(cfg, item, timeout=timeout) == "allow":
        return _judge_allows(cfg, item)
    queue._update(cfg, item["id"], lambda it: it.__setitem__("judged", True))
    return queue.get(cfg, item["id"]) or item


def _judge_allows(cfg, item):
    """Record the judge's yes and return the item: as it is, when it was decided or escalated while the judge ran."""
    try:
        return queue.decide(cfg, item["id"], "allow", "once", "judge", "offline judge: routine")
    except ValueError:
        return queue.get(cfg, item["id"]) or item


SCANNER = Path(__file__).resolve().parents[2] / "server" / "scanner.py"
INBOX_READ_RULES = {"allow:git-read", "allow:git-inspect", "allow:read-shell", "allow:read", "allow:nav",
                    "allow:sed-read", "allow:xargs-read"}
_BRANCH_LIST = re.compile(r"git\s+(branch(\s+(-[arv]+|-vv|--(list|all|remotes|verbose|show-current|"
                          r"sort=\S+|format=\S+)|--(merged|no-merged|contains)(\s+[^-\s;&|<>`$]\S*)?))*"
                          r"|stash\s+list)\s*")
INBOX_RO = ("orchAgent: the inbox agent is read-only and this {what}. If the request needs it, propose a plan "
            "and end with STATUS: needs_approval.")


def _writes_file(command):
    """Does a redirection in it write a file?"""
    command = str(command or "")
    return any(t not in ("/dev/null", "/dev/stdout", "/dev/stderr") for seg in policy.segments(command) or [command]
               for t in policy._redirect_targets(str(seg)))


def _inbox_read_only(cfg, tool, inp, cwd):
    """Why the read-only inbox agent may not make this call, or None. Its allowed-tools list is by prefix
    (`Bash(git log:*)` also allows `git log --output=…`), so the gate checks what it actually runs."""
    if tool == "Bash":
        cmd = str(inp.get("command") or "").strip()
        if cmd == f"python3 {SCANNER}" or (not re.search(r"[;&|<>`$()\\'\"\n{}*?\[\]~!#]", cmd)
                                           and _BRANCH_LIST.fullmatch(cmd)):
            return None  # (no shell syntax at all: `--format=$(id)` would run id)
        v = policy.evaluate(cfg, None, "Bash", inp, cwd, None)
        if v.category != "allow" or not ({v.rule} | set(v.allows)) <= INBOX_READ_RULES:
            return f"isn't a read-only command ({v.rule})"
        # it runs in the state folder, which the policy counts as its "repo": no file output at all
        if _writes_file(cmd):
            return "writes a file (a redirection)"
        for seg in policy.segments(cmd) or [cmd]:
            words = policy._words(str(seg)) or []
            if words and os.path.basename(words[0]) in ("tee", "sponge", "dd", "cp", "mv", "install", "ln",
                                                        "touch", "mkdir", "rm", "truncate"):
                return f"writes files ({words[0]})"
        return None
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = next((inp.get(k) for k in policy.FILE_KEYS if isinstance(inp.get(k), str)), "")
        real = os.path.realpath(os.path.join(cwd or "/", os.path.expanduser(p)))
        d = os.path.realpath(str(cfg.state_dir))
        if real in (os.path.join(d, "insights.json"), os.path.join(d, "projects.overrides.json")) or \
                real.startswith(os.path.join(d, "reports") + "/"):
            return None
        return "writes outside insights.json, reports/ and projects.overrides.json"
    v = policy.evaluate(cfg, None, tool, inp, cwd, None)
    if v.category in ("floor", "deny"):
        return f"reaches something protected ({v.rule})"
    return None


def _ptu_decision(item):
    """PreToolUse output for a decision this call has claimed."""
    d = item["decision"]
    if d["behavior"] == "allow":
        return _ptu_out("allow", f"orchAgent: request {item['id']} approved by {d.get('by')}")
    return _ptu_out("deny", f"orchAgent: request {item['id']} was denied: {d.get('reason') or ''}")


USER_VERB = re.compile(r"user-(?:decide|answer)")


def users_word(cfg, event):
    """PreToolUse for a session orchAgent doesn't manage, the master too: what records the user's own decision is theirs to
    confirm, however it is spelled and in every mode. (The master's ask rule only knows the plain spelling; a managed
    session has floor:orch-control.)"""
    command = (event.get("tool_input") or {}).get("command")  # Bash, and Monitor
    if not isinstance(command, str) or not USER_VERB.search(re.sub(r"""["'\\\n]""", "", command)):
        return None
    cwd = event.get("cwd") or os.getcwd()
    if not policy.runs_user_verb(cfg, command, cwd):
        return None
    try:
        what = _named_items(cfg, command)
    except Exception:
        what = "orchAgent couldn't read which request it is for"
    return _ptu_out("ask", f"This records a decision as {cfg.user_name}'s own. {what}. Confirm it only if that is what you decided.")


def _named_items(cfg, command):
    from .cli import _what
    from .request_screen import one_line, shortened
    said = []
    for item_id in dict.fromkeys(re.findall(r"(?<![\w.-])[pq]\d+(?![\w-])", command)):
        it = queue.get(cfg, item_id)
        if it:
            said.append(f"{item_id} ({one_line(it.get('project') or '-')}, {one_line(it.get('rule') or it.get('type'))}): "
                        + shortened(_what(it)[0], 600))
    return "; ".join(said[:5]) + (f"; and {len(said) - 5} more" if len(said) > 5 else "") or \
        "It names no request that exists"


def pre_tool_use(cfg, event, *, clock=time.monotonic, sleep=time.sleep, judge=judge_mod.run, on_hold=None):
    """Hard floor in every permission mode: floor calls without a decision are queued and denied. For a session in
    orchAgent's tmux, a call for the master is held here too; `on_hold` is called when that wait starts."""
    started = clock()
    ctx = _context(cfg, event)
    if not ctx:
        return None
    sid, entry, cwd, tool, inp, project = ctx
    if entry.get("kind") == "inbox" and entry.get("mode") != "approved":
        why = _inbox_read_only(cfg, tool, inp, cwd)
        return _ptu_out("deny", INBOX_RO.format(what=why)) if why else None
    try:
        review.note(cfg, sid, entry, cwd, tool, inp)
    except Exception:
        pass  # bookkeeping: a later check takes its own baseline
    v, res = _checked(cfg, event, ctx)
    fp = queue.fingerprint(tool, inp)
    if not res and _auto(event):
        hit = _claim_early(cfg, event, sid, entry, fp, accept=_past_classifier(_same_call(tool, inp, cwd)))
        res = _ptu_decision(hit) if hit else _stopped_before(cfg, event, ctx, fp)
        lifted = _delegated(v)
        if not res and lifted and v.category != "allow":  # the classifier would see the rest, and nobody that part
            res = _ptu_out("deny", MIXED.format(rule=lifted))
        elif not res and lifted:
            res = _decide_early(cfg, event, ctx, policy.Verdict("judge", lifted), clock, sleep, judge, on_hold, started,
                                lifted)
    elif not res:
        res = _stopped_before(cfg, event, ctx, fp)
    if not res and v.category == "judge" and _in_tmux(entry) and event.get("permission_mode") in EARLY_MODES and \
            (tool in EARLY_TOOLS or tool.startswith("mcp__")):
        res = _decide_early(cfg, event, ctx, v, clock, sleep, judge, on_hold, started)
    if not res and sessions.live_get(cfg, sid).get("followUp"):
        sessions.live_update(cfg, sid, followUp={})  # another call goes on: the approval used before it is done with
    return res


def _claim_early(cfg, event, sid, entry, fp, accept=None):
    """_claim_decision for PreToolUse. A PermissionRequest may still follow the call (see queue.claim_follow_up)."""
    hit = _claim_decision(cfg, sid, entry, fp, accept=accept, by="pre_tool_use", call=event.get("tool_use_id"))
    if hit and hit["decision"]["behavior"] == "allow":
        sessions.live_update(cfg, sid, followUp={"item": hit["id"], "prompt": event.get("prompt_id")})
    return hit


def _decide_early(cfg, event, ctx, v, clock, sleep, judge, on_hold, started, lifted=None):
    """A `judge` call that passed the checks: use its decision, or queue it and hold. `lifted`: in auto mode, the
    delegations (see _delegated) that make it the master's instead of the user's. Then nothing is left to the classifier,
    which knows of no delegation, and an approval needs the same delegations and the very same call."""
    sid, entry, cwd, tool, inp, project = ctx
    fp = queue.fingerprint(tool, inp)

    def use():
        same = _same_call(tool, inp, cwd)  # as it is now: also after the hold

        def fits(h):
            if _denied(h):
                return True
            if lifted:
                return h.get("category") == "judge" and h.get("rule") == lifted and same(h) and \
                    h["decision"].get("by") in ("master", "user")
            return same(h) or h.get("category") not in queue.USER_ONLY
        hit = _claim_early(cfg, event, sid, entry, fp, accept=fits)
        return _ptu_decision(hit) if hit else None

    def settle(cur):
        # the wait was long enough for the branch, a link or the code to change: an approval of this call doesn't
        # cover what the checks would stop now
        now, res = _checked(cfg, event, ctx)
        if res:
            return res, False
        if lifted and _delegated(now) and now.category != "allow":
            return _ptu_out("deny", MIXED.format(rule=lifted)), False
        if lifted and _delegated(now) != lifted:
            return _ptu_out("deny", NOT_DECIDED.format(id=cur["id"])), False
        held = _held_for_user(cfg, sid, entry, fp)  # a parallel call was blocked meanwhile
        if held:
            return _ptu_out("deny", queued_message(held, cfg)), False
        res = use()
        now = queue.get(cfg, cur["id"]) or cur
        if not res and _denied(now):  # also when an identical call has used the denial
            res = _ptu_decision(now)
        return res or _ptu_out("deny", NOT_DECIDED.format(id=cur["id"])), bool(res)

    res = use()
    if res:
        return res
    if _user_present(cfg, sid) and not lifted:
        return None  # the normal prompt, if Claude Code's own rules call for one
    same = _same_call(tool, inp, cwd)
    item = queue.find_open(cfg, sid, fp, sessions.lineage(entry), v.category,
                           (lambda i: i.get("rule") == lifted and same(i)) if lifted else None) or \
        _create(cfg, ctx, fp, v.category, v.rule)
    if lifted and not _in_tmux(entry):  # not held, as a floor call isn't
        if sessions.master_alive(cfg):
            return _ptu_out("deny", queued_message(item, cfg))
        if is_interactive(entry):
            queue.mark_prompted(cfg, item["id"], "master offline: asked in the session")
            return _ptu_out("ask", f"orchAgent: {lifted} lets the master approve this, and it is offline")
        return _ptu_out("deny", QUEUED_OFFLINE.format(user=cfg.user_name, id=item["id"], rule=v.rule))
    if on_hold:
        on_hold()
    return _hold(cfg, item, entry, clock, sleep, judge, None, started, settle)


def _checked(cfg, event, ctx):
    """The policy's verdict on a call and, when it may not simply go on, the hook output: the floor, checks that
    didn't finish, and runs of changed code."""
    sid, entry, cwd, tool, inp, project = ctx
    branch = _branch(cwd) if tool == "Bash" else None
    v = policy.evaluate(cfg, project, tool, inp, cwd, branch or None)
    fp, same = queue.fingerprint(tool, inp), _same_call(tool, inp, cwd)
    if v.category == "deny":
        return v, _ptu_out("deny", f"orchAgent policy never allows this ({v.rule}). Find another way.")
    if v.rule in UNFINISHED:
        # the floor check didn't finish: never let it through unchecked. Claude Code answers a PreToolUse ask
        # with its own dialog (no PermissionRequest follows), which only helps where someone sits at it
        if is_interactive(entry):
            return v, _ptu_out("ask", f"orchAgent couldn't check this call ({v.rule})")
        return v, _ptu_out("deny", UNCHECKED_BG.format(why=v.rule))
    if (v.category == "floor" or _auto(event)) and _too_many(tool, inp, cwd):  # auto: before the classifier blocks it
        return v, _ptu_out("deny", TOO_MANY)
    rv = review.check_run(cfg, entry, cwd, str(inp.get("command") or ""), project, branch or None) \
        if review.runs_code(v) else None
    if rv:
        review.forget_run(cfg, sid)  # an earlier clean check must not stand in for this one
        if "incomplete" in rv:
            return v, _ptu_out("deny", _unchecked(cfg, ctx, rv))
    if review.runs_code(v) and v.category != "floor":
        if not rv:
            if review.runner_only(v):
                review.started(cfg, sid, cwd, fp, event.get("tool_use_id"))
            return v, None
        # only an approval of exactly this code (the files may have changed after it was given)
        hit = _claim_early(cfg, event, sid, entry, fp,
                           accept=lambda h: h.get("rule") == review.RULE and review.covers(h, rv))
        if hit:
            if hit["decision"]["behavior"] == "allow":
                review.accept(cfg, hit)
                if review.runner_only(policy.Verdict("allow", v.rule, v.allows)):
                    review.started(cfg, sid, cwd, fp, event.get("tool_use_id"))
                if not (hit["decision"].get("by") == "user" and same(hit)) and \
                        (_auto(event) or _held_for_user(cfg, sid, entry, fp)):
                    return v, None  # the code is fine, says the master: whether the call is, others decide
            return v, _ptu_decision(hit)
        # queued here, as a floor request is: Claude Code answers a PreToolUse ask with its own dialog and no
        # PermissionRequest (seen in auto mode, 2026-12-21), so asking would leave a background session
        # waiting on a prompt nobody sees and the master never told
        item = _review_item(cfg, ctx, fp, _review_extra(rv, v))
        if sessions.master_alive(cfg):
            return v, _ptu_out("deny", queued_message(item, cfg))
        if is_interactive(entry):
            queue.mark_prompted(cfg, item["id"], "master offline: asked in the session")
            return v, _ptu_out("ask", f"orchAgent: this runs code the session changed that needs review "
                                      f"({review.summary(rv)})")
        return v, _ptu_out("deny", REVIEW_OFFLINE.format(summary=review.summary(rv), id=item["id"],
                                                         user=cfg.user_name))
    if v.category != "floor":
        return v, None
    # only an approval given for a floor request unlocks a floor call: not a master/judge approval, and not a
    # user's approval of the same command when it wasn't a floor (the branch or a symlink changed since)
    hit = _claim_early(cfg, event, sid, entry, fp,
                       accept=lambda h: h.get("category") == "floor" and
                       (_denied(h) or same(h) and review.covers(h, rv)))
    if hit:
        if rv and not _denied(hit):
            review.accept(cfg, hit)
        return v, _ptu_decision(hit)
    item = _floor_item(cfg, ctx, fp, v.rule, _review_extra(rv, v) if rv else {})
    if sessions.master_alive(cfg):
        return v, _ptu_out("deny", queued_message(item, cfg))
    if is_interactive(entry):
        # nobody to route it to: the floor holds by asking the human in this session
        queue.mark_prompted(cfg, item["id"], "master offline: asked in the session")
        return v, _ptu_out("ask", f"orchAgent: {v.rule} needs {cfg.user_name}'s approval (master offline).{_runs(rv)}")
    return v, _ptu_out("deny", FLOOR_OFFLINE.format(user=cfg.user_name, id=item["id"], rule=v.rule) + _runs(rv))


def permission_denied(cfg, event):
    """Auto mode's classifier blocked a call: one open item for the user, however often the session tries. Returns it.
    When the classifier gave no verdict there is nothing to approve: the session may try again later."""
    ctx = _context(cfg, event)
    if not ctx:
        return None
    reason = str(event.get("reason") or "no reason given")
    if NO_VERDICT.fullmatch(reason) or TOO_LONG.fullmatch(reason):
        return _no_verdict(cfg, ctx[0], bool(TOO_LONG.fullmatch(reason)))
    return _file_stopped(cfg, ctx, queue.fingerprint(ctx[3], ctx[4]), f"auto mode blocked it: {store.cut(reason, 500)}")


def _no_verdict(cfg, sid, too_long):
    """Note it in the live state. After several in a short time, `checkDown` tells the watcher, which tells the master and
    the user (see automode.down). At once if the conversation is `too_long` for the check: waiting doesn't help."""
    now = time.time()
    with store.locked(cfg.state_dir / "live" / f"{sid}.json", {}) as d:
        recent = [t for t in d.get("noVerdict") or [] if 0 <= now - t < NO_VERDICT_SECONDS] + [now]
        d["noVerdict"] = recent[-NO_VERDICTS:]
        tell = (too_long or len(recent) >= NO_VERDICTS) and (
            bool(d.get("checkTooLong")) != too_long or now - (store.parse_ts(d.get("checkDown")) or 0) > NO_VERDICT_AGAIN)
        if tell:
            d.update(checkDown=store.now(), checkTooLong=too_long)
    if tell and too_long:
        from . import cli
        cli.notify_child(cfg, sid, TOO_LONG_CHILD.format(user=cfg.user_name))


def ran(cfg, event):
    """PostToolUse: a call that has run needs nobody any more, if its item is still open (the classifier let a later try
    through, or the user said yes in the dialog)."""
    ctx = _context(cfg, event)
    if ctx:
        sid, entry, cwd, tool, inp, _ = ctx
        item = queue.find_open(cfg, sid, queue.fingerprint(tool, inp), sessions.lineage(entry), "auto",
                               _compare(tool, inp, cwd))  # its files may have changed by the run itself
        if item:
            queue.mark_answered_locally(cfg, item["id"], "the call ran: a later try was let through")


def _safe(fn, cfg, event, **kw):
    try:
        return fn(cfg, event, **kw)
    except Exception as e:
        try:
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            with open(cfg.state_dir / "hook-errors.log", "a") as fh:
                fh.write(f"{store.now()} gate.{fn.__name__} {e!r}\n")
        except Exception:
            pass
        return None


def safe_permission_request(cfg, event, **kw):
    return _safe(permission_request, cfg, event, **kw)


def safe_pre_tool_use(cfg, event):
    return _safe(pre_tool_use, cfg, event)
