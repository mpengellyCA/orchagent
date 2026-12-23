"""Per-session mailbox, delivered at turn boundaries by the Stop and UserPromptSubmit hooks."""
from . import store

MASTER_SENDERS = ("master", "agent", "orchAgent")


def _path(cfg, session_id):
    from .sessions import safe_id
    return cfg.state_dir / "mailbox" / f"{safe_id(session_id)}.json"


def post(cfg, session_id, text, sender="user", kind="message"):
    with store.locked(_path(cfg, session_id), []) as box:
        m = {"ts": store.now(), "from": sender, "kind": kind, "text": text, "delivered": False}
        box.append(m)
        return dict(m)


def delivered(cfg, session_id):
    """What the session was given, the last hundred or so."""
    return [m for m in store.read(_path(cfg, session_id), []) if m.get("delivered")]


def take(cfg, session_id):
    """Undelivered messages for a session, marked delivered."""
    p = _path(cfg, session_id)
    if not p.exists():
        return []
    with store.locked(p, []) as box:
        pending = [m for m in box if not m.get("delivered")]
        for m in pending:
            m["delivered"] = True
            m["deliveredAt"] = store.now()
        del box[:-100]
        return [dict(m) for m in pending]


def gather(cfg, ids, dst):
    """Move undelivered messages from every id in `ids` (a session's earlier ids) to `dst`."""
    return sum(move(cfg, i, dst) for i in set(ids) if i and i != dst)


def move(cfg, src, dst):
    """Move a session's undelivered messages to another session id (the same session resumed under a new id)."""
    if not src or not dst or src == dst:
        return 0
    msgs = take(cfg, src)
    if msgs:
        with store.locked(_path(cfg, dst), []) as box:
            for m in msgs:
                m.pop("deliveredAt", None)
                m["delivered"] = False
                m["movedFrom"] = src
                box.append(m)
    return len(msgs)


def pending(cfg, session_id):
    return [m for m in store.read(_path(cfg, session_id), []) if not m.get("delivered")]


def format(cfg, msgs, for_stop=False) -> str:
    parts = []
    for m in msgs:
        if m.get("kind") == "notice":
            parts.append(m["text"])
            continue
        # anything that isn't the master is the human (older installs used a personal sender id)
        if m.get("from") in MASTER_SENDERS:
            who = f"the orchAgent master session, on {cfg.user_name}'s behalf"
        else:
            who = f"{cfg.user_name} via orchAgent"
        head = "PAUSE & REPORT" if m.get("kind") == "pause_report" else "Message"
        parts.append(f"[orchAgent] {head} from {who}, sent {m.get('ts', '')}:\n{m.get('text', '')}")
    text = "\n\n---\n\n".join(parts)
    if for_stop:
        text = "orchAgent mailbox (not an error):\n\n" + text
    return text
