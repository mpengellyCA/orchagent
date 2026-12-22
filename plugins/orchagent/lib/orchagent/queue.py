"""The pending queue: permission requests and questions, one JSON file per item in state_dir/queue."""
import builtins
import hashlib
import json
import time
import re

from . import store

OPEN = ("pending", "escalated")
# only the user approves these. "auto": Claude Code's auto mode blocked the call, or asked about it
USER_ONLY = ("floor", "auto")
CLOSED_LOCALLY = ("answered_locally", "answered_in_session", "prompted")
_ID = re.compile(r"^[pq]\d+$")


def _dir(cfg):
    return cfg.state_dir / "queue"


def _path(cfg, item_id):
    if not _ID.match(str(item_id)):
        return None
    return _dir(cfg) / f"{item_id}.json"


def _log(cfg, type, **fields):
    from . import events
    events.append(cfg, type, **fields)


def _norm(v):
    if isinstance(v, str):
        return re.sub(r"[ \t]+", " ", re.sub(r"[ \t]*\n[ \t]*", "\n", v)).strip()
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, (builtins.list, tuple)):
        return [_norm(x) for x in v]
    return v


VOLATILE = ("description", "timeout", "run_in_background", "dangerouslyDisableSandbox")


def fingerprint(tool: str, tool_input: dict) -> str:
    """Identity of a tool call for matching a retry to its decision. For Bash only the command counts;
    runs of spaces/tabs are collapsed but newlines are kept (they separate commands)."""
    if tool == "Bash":
        inp = {"command": (tool_input or {}).get("command", "")}
        if (tool_input or {}).get("dangerouslyDisableSandbox"):
            inp["unsandboxed"] = True  # an approval of the sandboxed command doesn't cover running it outside
    else:
        inp = {k: v for k, v in (tool_input or {}).items() if k not in VOLATILE}
    canon = json.dumps({"tool": tool, "input": _norm(inp)}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(canon.encode("utf-8", "surrogatepass")).hexdigest()


def same_input(tool, a, b) -> bool:
    """Is it the same input in full, as the user saw it? The fingerprint is looser. Only what can't change what a Bash
    call does is left out: its description, and its timeout, which can only end it sooner. run_in_background counts: such
    a call outlives the turn, and has no time limit."""
    def seen(inp):
        inp = dict(inp or {})
        if tool == "Bash":
            inp = {k: v for k, v in inp.items() if k not in ("description", "timeout")
                   and not (k in ("run_in_background", "dangerouslyDisableSandbox") and not v)}
        return json.dumps(inp, sort_keys=True)
    return seen(a) == seen(b)


def _next_id(cfg, prefix):
    with store.locked(_dir(cfg) / ".seq", {"n": 0}) as seq:
        seq["n"] = int(seq.get("n", 0)) + 1
        return f"{prefix}{seq['n']}"


def create(cfg, type, session_id, project, **fields) -> dict:
    if type not in ("permission", "question"):
        raise ValueError("type must be permission or question")
    item_id = _next_id(cfg, "p" if type == "permission" else "q")
    item = {"id": item_id, "type": type, "sessionId": session_id, "project": project,
            "createdAt": store.now(), "status": "pending"}
    item.update(fields)
    if type == "permission":
        item.setdefault("fingerprint", fingerprint(item.get("tool", ""), item.get("input") or {}))
    store.write(_path(cfg, item_id), item)
    _log(cfg, "created", id=item_id, itemType=type, sessionId=session_id, project=project)
    return item


def get(cfg, item_id):
    p = _path(cfg, item_id)
    if p is None or not p.exists():
        return None
    return store.read(p, None)


def exists(cfg, item_id) -> bool:
    """Is there a file for it, readable or not?"""
    p = _path(cfg, item_id)
    return bool(p) and p.exists()


def list_items(cfg, status=None):
    d = _dir(cfg)
    if not d.exists():
        return []
    items = []
    for f in d.glob("*.json"):
        it = store.read(f, None)
        if it and (status is None or it.get("status") == status
                   or (status == "open" and it.get("status") in OPEN)):
            items.append(it)
    items.sort(key=lambda i: (i.get("createdAt", ""), int(i["id"][1:]) if i.get("id", "x")[1:].isdigit() else 0))
    return items


def _update(cfg, item_id, fn):
    p = _path(cfg, item_id)
    if p is None or not p.exists():
        raise KeyError(f"no queue item {item_id}")
    with store.locked(p, None) as item:
        if item is None:
            raise KeyError(f"no queue item {item_id}")
        fn(item)
        return dict(item)


def update_open(cfg, item_id, fields) -> bool:
    """Update an item only while it is still open (atomically): False once it has been decided or closed."""
    done = []

    def apply(item):
        if item.get("status") in OPEN:
            item.update(fields)
            done.append(True)
    try:
        _update(cfg, item_id, apply)
    except KeyError:
        return False
    return bool(done)


class Changed(ValueError):
    """The item is no longer the open one that was shown to the user."""


def _check_shown(item, shown):
    """An answer given on the request screen covers only what was on it. `status` is checked by itself; the other
    fields are a holding gate's own notes."""
    if item.get("status") not in OPEN:
        raise Changed(f"{item['id']} is no longer open ({item.get('status')})")
    own = ("status", "gatePid", "gateEarly", "judged")
    if any(item.get(k) != shown.get(k) for k in (item.keys() | shown.keys()) - set(own)):
        raise Changed(f"{item['id']} changed since it was shown: read it again")


def revise(cfg, item_id, why, **fields) -> bool:
    """What an open item's call would do has changed: say so on it, and count up its `rev`. Then an approval of what it was
    before is refused (see decide). False when it is no longer open. Without `why` nothing changed: the fields are only
    filled in."""
    done = []

    def apply(item):
        if item.get("status") in OPEN and not why:
            item.update({**fields, **item})
            done.append(True)
        elif item.get("status") in OPEN:
            item.update(fields, rev=item.get("rev", 0) + 1)
            escalation = item.setdefault("escalation", {"why": "", "by": "gate", "at": store.now()})
            if why not in escalation["why"]:
                escalation["why"] = f"{why}. {escalation['why']}".strip()
            done.append(True)
    _update(cfg, item_id, apply)
    return bool(done)


def _from_blocked_auto(item):
    """Before 0.3.0 a call that auto mode blocked had a status of its own, and the policy's category."""
    if item.get("status") == "blocked_auto" and item.get("category") != "floor":
        item["category"] = "auto"


def decide(cfg, item_id, behavior, scope, by, reason, shown=None, rev=None) -> dict:
    """`shown`: the item as the user saw it. Changed is raised unless it is still open and the same. Who has only seen its
    text gives its `rev`: an approval needs that of an item that was revised."""
    if behavior not in ("allow", "deny"):
        raise ValueError("behavior must be allow or deny")
    if scope not in ("once", "session"):
        raise ValueError("scope must be once or session")
    if scope == "session" and by != "user":
        raise ValueError("only the user can grant session scope; the master and the judge grant once")

    def apply(item):
        if shown is not None:
            _check_shown(item, shown)
        elif behavior == "allow" and (rev or 0) != item.get("rev", 0):
            raise Changed(f"tell {cfg.user_name} what changed and ask again: {item_id} is no longer what it was when it was "
                          f"filed (orch pending shows it). Then approve what it is now, with --version {item.get('rev', 0)}")
        _from_blocked_auto(item)
        if item.get("type") != "permission":
            raise ValueError(f"{item_id} is a question, not a permission request: answer it with `orch answer`")
        if item.get("status") in CLOSED_LOCALLY:
            raise ValueError(f"{item_id} was already answered in the session ({item['status']}); nothing to decide")
        if by == "judge" and item.get("status") != "pending":
            # decided, or passed on to the user, while the offline judge was thinking: that stands
            raise ValueError(f"{item_id} is {item.get('status')}: the judge only decides pending requests")
        if scope == "session" and item.get("rule") == "judge:unreviewed-code":
            raise ValueError(f"{item_id} approves changed code as it is now: it can only be approved once (the "
                             "next change is checked again)")
        if item.get("status") == "decided":
            prev = item.get("decision") or {}
            if item.get("consumed"):
                raise ValueError(f"{item_id} was already decided and used; if the session tries again it files a "
                                 "new request")
            if prev.get("by") == "user" and by != "user":
                raise ValueError(f"{item_id} was decided by the user ({prev.get('behavior')}); only the user can "
                                 "change that")
        if behavior == "allow" and item.get("category") == "floor" and by != "user":
            raise ValueError(f"{item_id} is a floor item ({item.get('rule')}): only the user can approve it "
                             "(or a delegation that lifts that floor category)")
        if behavior == "allow" and item.get("category") == "auto" and by != "user":
            raise ValueError(f"{item_id} was stopped by Claude Code's auto mode: only the user can approve it, and no "
                             "delegation covers it. You can deny it, with advice for the session")
        if scope == "session" and item.get("category") == "auto":
            raise ValueError(f"{item_id} was stopped by Claude Code's auto mode: it can only be decided once")
        if scope == "session" and item.get("category") == "floor":
            raise ValueError(f"{item_id} is a floor item ({item.get('rule')}); session scope never covers the floor")
        if scope == "session" and item.get("type") != "permission":
            raise ValueError("session scope only applies to permission requests")
        item["status"] = "decided"
        item.pop("consumed", None)
        item["decision"] = {"behavior": behavior, "scope": scope, "by": by, "reason": reason, "at": store.now()}
        if "reviewHashes" in item:  # what was decided on: a later refresh of the item can't widen it
            item["decision"]["reviewHashes"] = dict(item.get("reviewHashes") or {})
            item["decision"]["reviewRepo"] = item.get("reviewRepo")
            item["decision"]["reviewAt"] = item.get("reviewAt")

    item = _update(cfg, item_id, apply)
    _log(cfg, "decided", id=item_id, behavior=behavior, scope=scope, by=by, reason=reason,
         sessionId=item.get("sessionId"))
    return item


def escalate(cfg, item_id, why, by="gate") -> dict:
    """Pass an item on to the user. `by`: "master" decided that; the "gate" does it with every floor and auto
    item, which the master may still settle. A settled item stays as it is; ValueError tells the master so."""
    def apply(item):
        if item.get("status") not in (*OPEN, "blocked_auto"):
            if by == "master":
                status = str(item.get("status")).replace("_", " ")
                raise ValueError(f"{item_id} was already {status}: there is nothing to escalate, and the user is not "
                                 "notified")
            return
        _from_blocked_auto(item)
        item["status"] = "escalated"
        before = (item.get("escalation") or {}).get("why")
        # what auto mode said counts, and what has changed
        both = f"{why} ({before})" if before and (item.get("category") == "auto" or item.get("rev")) else why
        item["escalation"] = {"why": both, "by": by, "at": store.now()}

    item = _update(cfg, item_id, apply)
    if item.get("status") != "escalated":
        return item
    _log(cfg, "escalated", id=item_id, why=why, by=by, sessionId=item.get("sessionId"))
    return item


def answer(cfg, item_id, text, by, shown=None) -> dict:
    """`shown`: as for decide."""
    def apply(item):
        if shown is not None:
            _check_shown(item, shown)
        if item.get("type") != "question":
            raise ValueError(f"{item_id} is a permission request, not a question: decide it with `orch decide`")
        if item.get("status") in CLOSED_LOCALLY:
            raise ValueError(f"{item_id} was already answered in the session; nothing to answer")
        if item.get("status") == "answered" and item.get("answeredBy") == "user" and by != "user":
            raise ValueError(f"{item_id} was answered by the user; only the user can change that")
        item["status"] = "answered"
        item["answer"] = text
        item["answeredBy"] = by
        item["answeredAt"] = store.now()

    item = _update(cfg, item_id, apply)
    _log(cfg, "answered", id=item_id, by=by, sessionId=item.get("sessionId"))
    return item


def note(cfg, item_id, text) -> dict:
    return _update(cfg, item_id, lambda item: item.__setitem__("note", text))


def mark_prompted(cfg, item_id, why="fell through to prompt") -> dict:
    """The request went to the session's normal permission prompt: the human there resolves it."""
    def apply(item):
        if item.get("status") in OPEN:
            item["status"] = "prompted"
        item["note"] = why
    item = _update(cfg, item_id, apply)
    _log(cfg, "prompted", id=item_id, sessionId=item.get("sessionId"))
    return item


def mark_answered_in_session(cfg, session_id, prompt_text) -> list:
    """The human typed into the session: its open questions count as answered there."""
    changed = []
    for it in list_items(cfg):
        if it.get("sessionId") == session_id and it.get("type") == "question" and it.get("status") in OPEN:
            def apply(item):
                if item.get("status") in OPEN:
                    item["status"] = "answered_in_session"
                    item["answer"] = (prompt_text or "")[:2000]
                    item["answeredBy"] = "user"
                    item["answeredAt"] = store.now()
            _update(cfg, it["id"], apply)
            changed.append(it["id"])
            _log(cfg, "answered_in_session", id=it["id"], sessionId=session_id)
    return changed


def claim_follow_up(cfg, session_id, fp, lineage=(), within=30, call=None, prompt=None, last=None, accept=None):
    """The PermissionRequest that follows a PreToolUse which used a `once` approval (the user's own `ask` rule
    makes Claude Code ask anyway): that same call may use it, once, within a few seconds. When both hooks
    carry the tool call's id, it must be the same call. Claude Code 2.1.355 sends none with a PermissionRequest:
    then it must come from the same `prompt` as `last` ({item, prompt}), the approval used by the last call
    PreToolUse let through in this session. Only approvals PreToolUse itself used (it applied the
    floor and changed-code checks) qualify, and the caller's decision output re-checks changed code. `accept`: a
    further test of the item."""
    ids = set(lineage) | {session_id}
    now = time.time()
    for it in reversed(list_items(cfg, "decided")):
        if it.get("type") != "permission" or it.get("fingerprint") != fp or it.get("sessionId") not in ids:
            continue
        if not it.get("consumed") or it.get("consumedBy") != "pre_tool_use" or it.get("followedUp"):
            continue
        if accept and not accept(it):
            continue
        if call:
            if call != it.get("consumedCall"):
                continue  # another tool call
        elif not prompt or (last or {}).get("item") != it["id"] or last.get("prompt") != prompt:
            continue
        at = store.parse_ts(it.get("consumedAt"))
        if not at or now - at > within:
            continue
        won = []

        def apply(item):
            if not item.get("followedUp"):
                item["followedUp"] = True
                won.append(True)
        _update(cfg, it["id"], apply)
        if won:
            return get(cfg, it["id"])
    return None


def find_decision(cfg, session_id, fp, lineage=(), accept=None):
    """A decided permission for this session and fingerprint that still applies: an unconsumed `once`
    decision or a `session` grant. Newest wins.

    `lineage` holds the session's earlier ids (a resumed session has a new id): an unconsumed `once` decision
    filed under one of them still applies, since the retry it was granted for arrives under the new id.
    A `session` grant stays with the exact id it was given to. `accept`: a further test of the item. An approval that
    fails it is passed over; a denial that does ends the search, as nothing older may outdo it."""
    for it in reversed(list_items(cfg, "decided")):
        if it.get("type") != "permission" or it.get("fingerprint") != fp:
            continue
        d = it.get("decision") or {}
        if it.get("sessionId") == session_id:
            applies = d.get("scope") == "session" or not it.get("consumed")
        else:
            applies = it.get("sessionId") in lineage and d.get("scope") == "once" and not it.get("consumed")
        if applies and (not accept or accept(it)):
            return it
        if applies and d.get("behavior") != "allow":
            return None
    return None


def find_open(cfg, session_id, fp, lineage=(), category=None, accept=None):
    """`category`: only an item of this one. A call can have one for the user and one for the master. `accept`: a further
    test of the item."""
    ids = {session_id, *lineage}
    for it in list_items(cfg):
        if (it.get("status") in OPEN and it.get("sessionId") in ids
                and it.get("type") == "permission" and it.get("fingerprint") == fp
                and category in (None, it.get("category")) and (not accept or accept(it))):
            return it
    return None


def newest(cfg, session_id, fp, lineage=(), category=None, accept=None):
    """The latest permission item for this call, whatever became of it."""
    ids = {session_id, *lineage}
    return next((it for it in reversed(list_items(cfg)) if it.get("sessionId") in ids and it.get("type") == "permission"
                 and it.get("fingerprint") == fp and category in (None, it.get("category"))
                 and (not accept or accept(it))), None)


def pid_alive(pid) -> bool:
    try:
        with open(f"/proc/{int(pid)}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return False


def mark_answered_locally(cfg, item_id, why="the user answered the permission dialog in the session"):
    """The human answered the dialog while the gate held it (Claude Code killed the gate)."""
    changed = []

    def apply(item):
        if item.get("status") in OPEN:
            item["status"] = "answered_locally"
            item["note"] = why
            item["answeredAt"] = store.now()
            item.pop("gatePid", None)
            changed.append(True)

    _update(cfg, item_id, apply)
    if changed:
        _log(cfg, "answered_locally", id=item_id)
    return bool(changed)


def sweep_dead_gates(cfg, session_id=None) -> list:
    """Open permission items whose holding gate process died (killed by a local answer) → answered_locally. One
    held in PreToolUse had no dialog to answer: it stays open, without its gate."""
    out = []
    for it in list_items(cfg, "open"):
        if it.get("type") != "permission" or not it.get("gatePid"):
            continue
        if session_id and it.get("sessionId") != session_id:
            continue
        if pid_alive(it["gatePid"]):
            continue
        if it.get("gateEarly"):
            _update(cfg, it["id"], lambda item, pid=it["gatePid"]: item.get("gatePid") == pid and item.pop("gatePid"))
        elif mark_answered_locally(cfg, it["id"]):
            out.append(it["id"])
    return out


def claim(cfg, item_id, by=None, call=None) -> bool:
    """Atomically use a decision: True for a `session` grant or a `once` decision not yet consumed (which this
    call consumes); False when another call already consumed it."""
    won = []

    def apply(item):
        if (item.get("decision") or {}).get("scope") != "once":
            won.append(True)
        elif not item.get("consumed"):
            item["consumed"] = True
            item["consumedAt"] = store.now()
            if by:
                item["consumedBy"] = by
            if call:
                item["consumedCall"] = call
            won.append(True)

    _update(cfg, item_id, apply)
    return bool(won)


def consume(cfg, item_id):
    def apply(item):
        if (item.get("decision") or {}).get("scope") == "once":
            item["consumed"] = True
            item["consumedAt"] = store.now()

    return _update(cfg, item_id, apply)


list = list_items  # noqa: A001  (the planned public name)
