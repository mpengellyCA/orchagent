"""The request screen: a session's open requests, shown over it in a tmux popup, and answered with one key.

An approval covers exactly what was shown, so all text from the session is drawn with nothing hidden, cut off or able
to act on the terminal, and `a` works only after the last page."""
import json
import os
import select
import signal
import termios
import time
import unicodedata
from contextlib import contextmanager

from . import cli, queue, sessions, tmux_sessions

GUARD_SECONDS = 1.0    # keys this soon after something new is drawn were meant for what was there before
MIN_WIDTH, MIN_ROWS = 50, 3   # below this the keys, or a useful part of a page, would not fit
MAX_MARKS = 3          # combining marks on one character; more could be drawn over other rows
SIGNALS = (signal.SIGHUP, signal.SIGTERM)
# drawn as nothing or as a blank, though their category doesn't say so: fillers and variation selectors
BLANK = {0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0x034F, *range(0x180B, 0x1810),
         *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)}


# ---------------------------------------------------------------- text

def _is_mark(char):
    return unicodedata.category(char) in ("Mn", "Me")


def _escape(char):
    code = ord(char)
    short = {"\t": "\\t", "\r": "\\r"}.get(char)
    return short or (f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}")


def clean(text: str) -> str:
    """`text` with everything that is invisible, reorders text or controls the terminal shown as text (\\x1b), and
    newlines kept."""
    out, marks = [], MAX_MARKS  # a mark with no character before it would land on the screen's own margin
    for char in str(text):
        marks = marks + 1 if _is_mark(char) else 0
        # C*: controls, formats, surrogates, private and unassigned characters. Z*: spaces and line separators
        if char in " \n" or not (unicodedata.category(char)[0] in "CZ" or ord(char) in BLANK or marks > MAX_MARKS):
            out.append(char)
            if char == "\n":
                marks = MAX_MARKS
        else:
            out.append(_escape(char))
    return "".join(out)


def char_width(char: str) -> int:
    if _is_mark(char):
        return 0
    # regional indicators (flags): terminals differ, so take the wider
    return 2 if unicodedata.east_asian_width(char) in "WF" or 0x1F1E6 <= ord(char) <= 0x1F1FF else 1


def _rows(text, width):
    """`text`, cleaned, as rows of at most `width` columns. The first column is the screen's own: "⏎" is a line break
    in the text, "↪" a wrapped row, so no text can pass for another field."""
    rows = []
    for n, line in enumerate(clean(text).split("\n")):
        row, used = "⏎" if n else " ", 1
        for char in line:
            if used + char_width(char) > width:
                rows.append(row)
                row, used = "↪", 1
            row += char
            used += char_width(char)
        rows.append(row)
    return rows


def _fields(item):
    """What the item says, as texts; "" is an empty row."""
    where = [f"Folder: {item['cwd']}"] if item.get("cwd") else []
    where += [f"Branch: {item['branch']}"] if item.get("branch") else []
    why = (item.get("escalation") or {}).get("why")
    why = [f"Why: {why}", ""] if why else []
    head = f"{item.get('project') or '-'} · {item['id']} · "
    if item.get("type") == "question":
        options = [f"{n}. {o}" for n, o in enumerate(item.get("options") or [], 1)]
        more = [f"{label}: {item[key]}" for label, key in (("Recommended", "recommend"), ("Meanwhile", "meanwhile"))
                if item.get(key)]
        return [head + "has a question" + (" (urgent)" if item.get("urgent") else ""), "", item.get("question") or "",
                "", *options, *([""] if options else []), *why, *more, *where]
    given = item.get("input")
    given = dict(given) if isinstance(given, dict) else {"input": given}
    tool = f"Tool: {item.get('tool')}"
    command = given.pop("command") if item.get("tool") == "Bash" and isinstance(given.get("command"), str) else None
    # "- ": from the session, names included, so none can pass for one of the screen's own fields
    rest = [f"- {k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in given.items()]
    review = []
    if item.get("reviewSummary") or item.get("review"):
        review = [f"Changed code: {item.get('reviewSummary') or ''}"]
        for r in item.get("review") or []:
            review.append(f"- {r.get('file')}{':%s' % r['line'] if r.get('line') else ''}: {r.get('why')}")
            review += [f"    {r['text']}"] if r.get("text") else []
        review.append("")
    rule = item.get("rule") or item.get("category")
    return [head + f"needs your approval ({rule})", "",
            *([tool, *rest] if command is None else [command]), "", *why, *review,
            *([] if command is None else [tool, *rest]), *where]


def pages(item, width: int, height: int) -> list[str]:
    """Everything in the item, on pages of at most `height` rows of `width` columns."""
    rows = [row for text in _fields(item) for row in (_rows(text, width) if text else [""])]
    return ["\n".join(rows[i:i + height]) for i in range(0, len(rows), height)]


def _keys(item, complete, more, back, width):
    """The rows that say which keys work: those that answer (once `complete`) and those that turn the page."""
    if item.get("type") == "question":
        count = len(item.get("options") or [])
        act = [f"[1-{count}] choose"] if 0 < count < 10 else []
        act += ["[t] type an answer"]
        always = []
    else:
        act, always = ["[a] approve once"], ["[d] deny with reason"]
    rows = [""]
    turn = (["[space] next page"] if more else []) + (["[b] back"] if back else [])
    for text in [*(act if complete else []), *turn, *always, "[s] open session", "[q] later"]:
        if rows[-1] and len(rows[-1]) + 3 + len(text) > width:
            rows.append("")
        rows[-1] += ("  " if rows[-1] else "") + " " + text
    return rows


# ---------------------------------------------------------------- the terminal

class Term:
    """A terminal in single-key mode; made by terminal(). EOFError when it is gone."""

    def __init__(self, fd_in, fd_out, line_mode, key_mode):
        self.fd_in, self.fd_out, self.line_mode, self.key_mode = fd_in, fd_out, line_mode, key_mode

    def read_key(self) -> str:
        """The next key. "" for anything else: an escape sequence (arrows, mouse), pasted text, or half a second
        without a key, so that the caller sees a new window size."""
        if not select.select([self.fd_in], [], [], 0.5)[0]:
            return ""
        data = self._read()
        if data == b"\x1b" and select.select([self.fd_in], [], [], 0.05)[0]:
            data += self._read()
        text = data.decode("utf-8", "replace")
        return text[0] if len(set(text)) == 1 and text != "\x1b" else ""  # a held key can arrive as "aaa"

    def _read(self):
        try:
            data = os.read(self.fd_in, 65536)
        except OSError:
            data = b""
        if not data:
            raise EOFError
        return data

    def read_line(self, prompt: str) -> str:
        """A line typed by the user; "" when they cancel it with Ctrl-C or Ctrl-D."""
        try:
            import readline  # noqa: F401  (input() then edits properly, and takes a pasted newline as text)
        except ImportError:
            pass
        termios.tcsetattr(self.fd_in, termios.TCSADRAIN, self.line_mode)
        try:
            return input(prompt)
        except (EOFError, KeyboardInterrupt, UnicodeDecodeError):
            return ""
        finally:
            termios.tcsetattr(self.fd_in, termios.TCSADRAIN, self.key_mode)

    def write(self, text: str) -> None:
        data = text.encode("utf-8", "replace")
        try:
            while data:
                data = data[os.write(self.fd_out, data):]
        except OSError:
            raise EOFError from None

    def flush(self) -> None:
        """Drop what was typed and not read yet."""
        termios.tcflush(self.fd_in, termios.TCIFLUSH)

    def size(self) -> tuple[int, int]:
        return tuple(os.get_terminal_size(self.fd_out))

    def clock(self) -> float:
        return time.monotonic()


def _exit(signum, frame):
    raise SystemExit(128 + signum)


@contextmanager
def terminal(fd_in=0, fd_out=1):
    """A Term on this process's terminal, whose settings are restored however this ends."""
    before = termios.tcgetattr(fd_in)
    mode = termios.tcgetattr(fd_in)
    mode[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)  # Ctrl-C is read as a key
    mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
    handlers = {s: signal.getsignal(s) for s in SIGNALS}
    try:
        for s in SIGNALS:
            signal.signal(s, _exit)
        termios.tcsetattr(fd_in, termios.TCSAFLUSH, mode)
        yield Term(fd_in, fd_out, before, mode)
    finally:
        try:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, before)
        except termios.error:
            pass  # the terminal is gone
        for s, handler in handlers.items():
            signal.signal(s, handler)


@contextmanager
def _unbroken():
    """Closing the terminal must not come between a decision and telling the session. (Not SIG_IGN: the commands
    run meanwhile would inherit it.)"""
    old = {s: signal.signal(s, lambda *_: None) for s in SIGNALS}
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


# ---------------------------------------------------------------- the screen

def items_for(cfg, entry) -> list[dict]:
    """The session's open items, oldest first."""
    ids = sessions.lineage(entry)
    return [i for i in queue.list(cfg, "open") if i.get("sessionId") in ids]


def _draw(term, rows):
    term.write("\x1b[2J\x1b[H" + "\r\n".join(rows) + "\r\n")


def notice(term, text) -> None:
    """Show a message until a key is pressed."""
    _draw(term, _rows(text, max(term.size()[0], 3)) + ["", " Press any key."])
    term.flush()
    while not term.read_key():
        pass


def run(cfg, entry, term) -> int:
    """Go through the session's open items. Returns the exit code."""
    seen = set()
    while True:
        items = [i for i in items_for(cfg, entry) if i["id"] not in seen]
        if not items:
            if not seen:
                notice(term, f"Nothing needs you in {entry.get('name') or entry['key']}.")
            return 0
        count = f"{len(seen) + 1} of {len(seen) + len(items)}" if len(seen) + len(items) > 1 else ""
        if not _show(cfg, entry["key"], term, items[0], count):
            return 0
        seen.add(items[0]["id"])


def _show(cfg, key, term, item, count):
    """One item, until it is answered or left. False when the user wants the session instead of the next item."""
    size = views = None      # None: (re)start at page 1
    page, complete, draw, guarded, changed = 0, False, True, True, ""
    ready = 0.0
    while True:
        if size != term.size():
            size, page, complete, draw, guarded = term.size(), 0, False, True, True
            # below the page: an empty row, the status, the keys and the row a prompt is typed in
            height = size[1] - 3 - len(_keys(item, True, True, True, size[0]))
            views = pages(item, size[0], height) if size[0] >= MIN_WIDTH and height >= MIN_ROWS else []
        if draw:
            if views:
                of = f"page {page + 1} of {len(views)}" if len(views) > 1 else ""
                complete = complete or page == len(views) - 1
                status = " · ".join(filter(None, (changed, count, of)))
                _draw(term, [*views[page].split("\n"), "", *([" " + status] if status else []),
                             *_keys(item, complete, page + 1 < len(views), page > 0, size[0])])
            else:
                _draw(term, _rows("Too small.\n[q] later", max(size[0], 3)))
            draw = False
        if guarded:
            term.flush()
            ready, guarded = term.clock() + GUARD_SECONDS, False
        pressed = term.read_key()
        if not pressed or term.clock() < ready or size != term.size():
            continue
        if pressed in ("s", "\x03"):
            return False
        if pressed == "q":
            return True
        if pressed == " " and page + 1 < len(views):
            page, draw = page + 1, True
            continue
        if pressed == "b" and page:
            page, draw = page - 1, True
            continue
        act = _action(cfg, term, item, pressed, complete) if views else None
        if act is None:
            continue
        if act:
            term.write(" Sending…")  # waking the session takes a second or more
            now, problem = _carry_out(cfg, key, item, act)
            if problem:
                notice(term, problem)
            if not now:
                return True
            item, size, changed = now, None, "changed: read it again"
        draw = guarded = True


def _action(cfg, term, item, pressed, complete):
    """What a key does to the item, as a function to call; None for nothing, False when a prompt was left empty."""
    if item.get("type") != "question":
        if pressed == "a" and complete:
            return lambda: cli.apply_decision(cfg, item["id"], "allow", "once", "user", "", shown=item)
        if pressed != "d":
            return None
        reason = term.read_line(" Reason (empty: back): ").strip()
        return bool(reason) and (lambda: cli.apply_decision(cfg, item["id"], "deny", "once", "user", reason,
                                                            shown=item))
    options = item.get("options") or []
    if not complete:
        return None
    if pressed == "t":
        text = term.read_line(" Answer (empty: back): ").strip()
    elif len(options) < 10 and _option(options, pressed):
        text = pressed
    else:
        return None
    text = _option(options, text) or text
    return bool(text) and (lambda: cli.apply_answer(cfg, item["id"], text, "user", shown=item))


def _option(options, text):
    """The option that `text` is the number of, or None."""
    return next((o for n, o in enumerate(options, 1) if text == str(n)), None)


def _carry_out(cfg, key, item, act):
    """Decide and wake the session: (the item to show again if it changed since it was drawn, a message)."""
    with _unbroken():
        try:
            act()
            tmux_sessions.deliver(cfg, key, answered=True)
            return None, ""
        except queue.Changed:
            now = queue.get(cfg, item["id"])
            if now and now.get("status") in queue.OPEN:
                return now, ""
            return None, f"{item['id']} was already decided. Nothing was changed."
        except Exception as e:
            now = queue.get(cfg, item["id"]) or {}
            if now.get("status") in queue.OPEN:
                return None, f"{item['id']} is still open: {e}"
            return None, f"{item['id']} is {now.get('status')}, but telling the session failed: {e}"
