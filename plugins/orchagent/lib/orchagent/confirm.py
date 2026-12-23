"""`orch user-decide` and `orch user-answer` record the user's own word, so that the master doesn't do it by mistake, under
Claude they need a record: the PreToolUse hook leaves it when it asks the user about the call, and the command uses it up.

Only one form is asked about: the plain command, alone. No other spelling needs to be recognised: without a record the
command refuses, and any other call of the session deletes the record first.

This is no barrier against a process that works around it on purpose: one that writes the record or the queue file itself,
detaches from Claude and unsets CLAUDECODE, or uses the record from the background while the dialog is open. All of them run
as the user. Managed sessions are held by the policy's floor on these verbs and on the state folder."""
import os
import re
import shlex
import time
import uuid

from . import queue, sessions, store

VERBS = ("user-decide", "user-answer")
MAX_AGE = 900
MAX_WORDS = 500  # characters. Longer words aren't asked about: cut, they could hide an option such as --scope
# one simple command of literal words: outside quotes nothing that a shell acts on
_WORD = r"""(?:[\w@%+=:,./-]|'[^'\x00-\x08\x0b-\x1f\x7f]*'|"[^"$`\\\x00-\x08\x0b-\x1f\x7f]*")+"""
_PLAIN = re.compile(rf"orch(?:agent)? (?:{'|'.join(VERBS)})(?: +{_WORD})+ *")


def _path(cfg):
    """The record of the Claude process this runs under: one, whatever its session is called after a /clear."""
    pid = sessions.claude_ancestor_pid(max_depth=64)
    started = pid and sessions.process_started(pid)
    return cfg.state_dir / "confirm" / f"{pid}-{started}.json" if started else None


def _plain(command):
    """The arguments of such a command after its verb, with the verb; or None."""
    if not isinstance(command, str) or not _PLAIN.fullmatch(command):
        return None
    _, verb, item_id, *rest = shlex.split(command)
    return (verb, item_id, rest) if re.fullmatch(r"[pq]\d+", item_id) and rest else None


def _words(rest):
    """What is recorded, on one line: it comes from Claude, and must not pass for the request or push it away."""
    from .request_screen import one_line
    return one_line(shlex.join(rest))


def _does(verb, item_id, rest):
    if verb == "user-answer":
        return f"Yes settles {item_id}: the session takes this as your answer and goes on with it:"
    done = {"allow": "Yes approves", "deny": "Yes refuses"}.get(rest[0], "Yes records your decision on")
    return f"{done} {item_id}, in your name:"


def forget(cfg):
    path = _path(cfg)
    if path:
        path.unlink(missing_ok=True)


def ask(cfg, event):
    """PreToolUse in a session that isn't managed (those have the floor): the question for this call, or None."""
    path = _path(cfg)
    asked = _plain((event.get("tool_input") or {}).get("command")) if event.get("tool_name") == "Bash" else None
    if not path or not asked:
        return None
    verb, item_id, rest = asked
    item = queue.get(cfg, item_id)
    words = _words(rest)
    if not item or len(words) > MAX_WORDS:
        return None
    from .request_screen import plain
    # what Yes does comes first: Claude Code folds a long text, and the words are one line of limited length
    text = f"{_does(verb, item_id, rest)} {words}\nNo records nothing.\n\nRequest {item_id}:\n{plain(item)}"
    store.write(path, {"session": event.get("session_id"), "verb": verb, "id": item_id, "rev": item.get("rev", 0),
                       "args": rest, "at": time.time()})
    return text


def use(cfg, argv):
    """Under Claude: the version of the item that the user was asked about, once. ValueError if they weren't."""
    verb, item_id, *rest = argv
    if len(_words(rest)) > MAX_WORDS:
        raise ValueError(f"the text is too long to show the user when they are asked: at most {MAX_WORDS} characters, options "
                         "and quotes included. Nothing was recorded; shorten it and run it again")
    path, asked = _path(cfg), None
    if path:
        mine = path.with_name(f".{path.stem}.{os.getpid()}.{uuid.uuid4().hex}")
        try:
            os.rename(path, mine)  # of two at once, one gets it
            asked = store.read(mine, None)
            mine.unlink()
        except FileNotFoundError:
            pass
    item = queue.get(cfg, item_id) or {}
    if not isinstance(asked, dict) or not 0 <= time.time() - asked.get("at", 0) <= MAX_AGE or \
            [asked.get(k) for k in ("verb", "id", "args", "rev")] != [verb, item_id, rest, item.get("rev", 0)]:
        raise ValueError(f"the user hasn't been asked: run it alone, as `orch {verb} {item_id} "
                         f"{'allow' if verb == 'user-decide' else chr(39) + '<their words>' + chr(39)}`, with nothing before or "
                         "after it and their words in quotes, without $, ` or \\")
    return asked["rev"]
