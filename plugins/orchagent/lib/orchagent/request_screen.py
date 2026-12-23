"""The request screen: a session's open requests, shown over it in a tmux popup, and answered with one key.

An approval covers exactly what was shown, so all text from the session is drawn with nothing hidden, cut off or able
to act on the terminal, and `a` works only after the last page."""
import json
import os
import re
import select
import signal
import termios
import time
import unicodedata
from contextlib import contextmanager

from . import cli, queue, sessions, tmux_sessions, tmuxctl

GUARD_SECONDS = 1.0    # keys this soon after something new is drawn were meant for what was there before
SETTLE_SECONDS = 0.05  # a key counts once nothing has followed it for this long,
QUIET_SECONDS = 0.3    # and if nothing came this long before it: a held key repeats faster
TYPING_SECONDS = 0.01  # the same in a typed line, where only text sent by a program comes this fast
PAUSE_SECONDS = 1.0    # a message is closed by a key after a pause this long, not by someone who types on
BRIEF_SECONDS = 4.0    # how long a message stays that only says why the screen closes,
NOTICE_SECONDS = 60.0  # and any other: while it is open, nothing is typed into the session
PASTE_SECONDS = 2.0    # how long the end of a paste may take to follow
PASTE = (b"\x1b[200~", b"\x1b[201~")  # what a terminal puts around pasted text
MODES = "\x1b[?7l\x1b[?2004h"       # no wrapping by the terminal; mark pasted text
MODES_OFF = b"\x1b[?2004l\x1b[?7h"
MIN_WIDTH, MIN_ROWS = 50, 3   # below this the keys, or a useful part of a page, would not fit
SIGNALS = (signal.SIGHUP, signal.SIGTERM)
# drawn in prose, with the letters of these scripts. In a command they are codes: `“` could pass for `"`
PROSE = "–—‘’“”…•·→×≤≥"
SCRIPTS = ("LATIN ", "GREEK ", "CYRILLIC ", "HIRAGANA ", "KATAKANA ",
           "CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH", "HANGUL SYLLABLE")  # how the names of their characters begin
CLICKS = "ǀǁǂǃ"         # Latin letters that look like | and !


# ---------------------------------------------------------------- text

class Prose(str):
    """Text written to be read, not run: a reason or a question. More of it is drawn as it is."""


SEPARATOR = Prose(" · ")


def char_width(char: str, prose: bool = False) -> int:
    """The columns of a character that is drawn as itself; 0 for one that is shown as its code. Terminals disagree on
    widths, on which characters join their neighbours and on the order of right-to-left text, so that a command
    could hide or move parts of itself. Drawn are only characters that tmux and Kitty were both seen to draw plainly
    (the tests check each) and, outside prose, that can't be taken for others: ASCII and the letters of Latin-1."""
    if " " <= char <= "~" or "À" <= char <= "ÿ" and char not in "×÷":
        return 1
    if not prose:
        return 0
    if char in PROSE:
        return 1
    category = unicodedata.category(char)
    if category[0] != "L" or category == "Lm" or char in CLICKS or \
            unicodedata.bidirectional(char) in ("R", "AL", "AN") or \
            not unicodedata.name(char, "").startswith(SCRIPTS):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _escape(char):
    code = ord(char)
    short = {"\t": "\\t", "\r": "\\r", "\n": "\\n"}.get(char)
    return short or (f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}")


def _cells(text, prose=False):
    """One line of text as (what is drawn, its columns, whether it is a code)."""
    widths = [(c, char_width(c, prose)) for c in text]
    return [(c, width, False) if width else (_escape(c), len(_escape(c)), True) for c, width in widths]


def clean(text: str, prose: bool = False) -> str:
    """`text` with everything that isn't plainly drawn (see char_width) as its code (\\x1b), and newlines kept."""
    return "\n".join("".join(cell[0] for cell in _cells(line, prose)) for line in str(text).split("\n"))


def one_line(text, prose: bool = False) -> str:
    """`text` for a line of plain output: cleaned, a line break as \\n, so that no text can begin a line of its own."""
    return "".join(cell[0] for cell in _cells(re.sub(r"[ \t]+", " ", str(text)).strip(), prose))


def shortened(text, n: int, prose: bool = False) -> str:
    """one_line in at most `n` characters. It ends with "…" exactly if something was left out, here or by store.cut:
    spaces are joined before the cut, so that they can't push the rest of a command out unseen."""
    text = re.sub(r"[ \t]+", " ", str(text)).strip()
    was_cut = text.endswith("…")
    text = text.removesuffix("…")
    line = one_line(text[:n + 1], prose)  # cleaning never makes it shorter, and a command can be very long
    return line[:n - 1] + "…" if was_cut or len(text) > n or len(line) > n else line


def _drawn(cells):
    """The codes are in reverse video, so that typed text `\\x1b` can't pass for one."""
    out, reverse = "", False
    for text, _, code in cells:
        if code != reverse:
            out += "\x1b[7m" if code else "\x1b[27m"
            reverse = code
        out += text
    return out + ("\x1b[27m" if reverse else "")


def _rows(text, width):
    """`text` (or a list of texts, drawn one after another) as rows of at most `width` columns. The first column
    is the screen's own: "⏎" is a line break in the text, "↪" a wrapped row, so no text can pass for another
    field."""
    lines = [[]]
    for part in text if isinstance(text, list) else [text]:
        first, *more = [_cells(line, isinstance(part, Prose)) for line in str(part).split("\n")]
        lines[-1] += first
        lines += more
    rows = []
    for n, line in enumerate(lines):
        mark, row, used = "⏎" if n else " ", [], 1
        for cell in line:
            if used + cell[1] > width:
                rows.append(mark + _drawn(row))
                mark, row, used = "↪", [], 1
            row.append(cell)
            used += cell[1]
        rows.append(mark + _drawn(row))
    return rows


def _fields(item):
    """What the item says, as texts for _rows; "" is an empty row."""
    where = [f"Folder: {item['cwd']}"] if item.get("cwd") else []
    where += [f"Branch: {item['branch']}"] if item.get("branch") else []
    why = (item.get("escalation") or {}).get("why")
    why = [Prose(f"Why: {why}"), ""] if why else []
    head = [item.get("project") or "-", SEPARATOR, item["id"], SEPARATOR]
    if item.get("type") == "question":
        options = [Prose(f"{n}. {o}") for n, o in enumerate(item.get("options") or [], 1)]
        more = [Prose(f"Recommended: {item['recommend']}")] if item.get("recommend") else []  # one of the options
        more += [f"Meanwhile: {item['meanwhile']}"] if item.get("meanwhile") else []
        return [[*head, "has a question" + (" (urgent)" if item.get("urgent") else "")], "",
                Prose(item.get("question") or ""), "", *options, *([""] if options else []), *why, *more, *where]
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
            if r.get("length"):
                review.append(f"    (cut: {len(r['text'])} of {r['length']} characters shown)")
        left_out = item.get("reviewLeftOut") or {}
        if left_out:
            review.append(f"Not shown: {sum(left_out.values())} more flagged lines")
            review += [f"- {file}: {count} more" for file, count in left_out.items()]
        review.append("")
    rule = item.get("rule") or item.get("category")
    return [[*head, f"needs your approval ({rule})"], "",
            *([tool, *rest] if command is None else [command]), "", *why, *review,
            *([] if command is None else [tool, *rest]), *where]


def plain(item) -> str:
    """All of it as plain text, for the dashboard: with the same codes, and with "⏎" before a line that follows a line break
    in a text, so that no text can pass for another field."""
    def row(text):
        parts = text if isinstance(text, list) else [text]
        return "".join(clean(p, isinstance(p, Prose)) for p in parts).replace("\n", "\n⏎")
    return "\n".join(row(text) for text in _fields(item)[2:]).strip()  # without the heading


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

class Settled(Exception):
    """The item was settled somewhere else while the user typed: (what happened, what they had typed)."""


class Term:
    """A terminal in single-key mode; made by terminal(). EOFError when it is gone."""

    def __init__(self, fd_in, fd_out):
        self.fd_in, self.fd_out = fd_in, fd_out
        self.began = self.last = 0.0  # when the latest burst of input began, and when input last arrived
        self.on_input = None          # called once, at the first input

    def read_key(self, quiet=None) -> str:
        """The next key pressed by itself, `quiet` seconds after other input. "" for anything else: a held key, pasted
        text, an escape sequence (arrows, mouse), or half a second without input, so that the caller sees a new window
        size or a settled item."""
        before, quiet = self.last, QUIET_SECONDS if quiet is None else quiet
        text = self._burst(0.5, SETTLE_SECONDS).decode("utf-8", "replace")
        return text if len(text) == 1 and text != "\x1b" and self.began - before >= quiet else ""

    def _burst(self, timeout, settle):
        """What arrives together, with less than `settle` between its parts; a bracketed paste as a whole. b"" when
        nothing arrives within `timeout`."""
        data = b""
        try:
            while select.select([self.fd_in], [], [], timeout)[0]:
                part = os.read(self.fd_in, 65536)
                if not part:
                    raise EOFError
                self.last = self.clock()
                if self.on_input:
                    call, self.on_input = self.on_input, None
                    call()
                if not data:
                    self.began = self.last
                data += part
                timeout = PASTE_SECONDS if data.rfind(PASTE[0]) > data.rfind(PASTE[1]) else settle
        except (OSError, ValueError):
            raise EOFError from None
        return data

    def read_line(self, prompt: str, stop) -> str:
        """A line typed by the user; "" when they cancel it with Escape or Ctrl-C. Pasted text becomes part of the
        line: only Enter by itself ends it. Settled as soon as stop() returns what happened."""
        typed, data = "", b"."
        while True:
            if what := stop():
                raise Settled(what, typed)
            if data:  # the end of the line, as much as fits
                left, tail = self.size()[0] - 1 - len(prompt), []
                for cell in reversed(_cells(typed, prose=True)):
                    left -= cell[1]
                    if left < 0:
                        break
                    tail.insert(0, cell)
                self.write("\r\x1b[K" + prompt + _drawn(tail))
            data = self._burst(0.5, TYPING_SECONDS)
            text = data.decode("utf-8", "replace")
            if text in ("\r", "\n"):
                return typed
            if text in ("\x1b", "\x03", "\x04"):
                return ""
            if text and not text.strip("\x7f\b"):
                typed = typed[:-len(text)]
            elif text == "\x15":  # Ctrl-U
                typed = ""
            elif PASTE[0] in data or not text.startswith("\x1b"):
                for marker in PASTE:
                    text = text.replace(marker.decode(), "")
                typed += "".join(c for c in re.sub(r"[\r\n]+", " ", text) if c.isprintable())

    def write(self, text: str) -> None:
        data = text.encode("utf-8", "replace")
        try:
            while data:
                data = data[os.write(self.fd_out, data):]
        except OSError:
            raise EOFError from None

    def flush(self) -> None:
        """Drop what was typed and not read yet."""
        try:
            termios.tcflush(self.fd_in, termios.TCIFLUSH)
        except (OSError, termios.error):
            raise EOFError from None

    def size(self) -> tuple[int, int]:
        try:
            return tuple(os.get_terminal_size(self.fd_out))
        except OSError:
            raise EOFError from None

    def clock(self) -> float:
        return time.monotonic()


def _exit(signum, frame):
    raise SystemExit(128 + signum)


@contextmanager
def terminal(fd_in=0, fd_out=1):
    """A Term on this process's terminal, whose settings are restored however this ends."""
    try:
        before, mode = termios.tcgetattr(fd_in), termios.tcgetattr(fd_in)
    except termios.error:
        raise EOFError from None
    mode[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)  # Ctrl-C is read as a key
    mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
    handlers = {s: signal.getsignal(s) for s in SIGNALS}
    try:
        for s in SIGNALS:
            signal.signal(s, _exit)
        try:
            termios.tcsetattr(fd_in, termios.TCSAFLUSH, mode)
        except termios.error:
            raise EOFError from None
        term = Term(fd_in, fd_out)
        term.write(MODES)
        yield term
    finally:
        try:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, before)
            os.write(fd_out, MODES_OFF)
        except (OSError, termios.error):
            pass  # the terminal is gone
        for s, handler in handlers.items():
            signal.signal(s, handler)


@contextmanager
def over(session, client, term):
    """While this screen is a popup over a tmux session: the watcher types nothing under it, and a key pressed in it
    shows that the user is at that client."""
    if not session:
        yield
        return
    if client:
        term.on_input = lambda: tmuxctl.looked(client)
    tmuxctl.request_screen_opened(session)
    try:
        yield
    finally:
        tmuxctl.request_screen_closed(session)


@contextmanager
def _unbroken():
    """A signal must not come between a decision and telling the session: it ends the screen after that. (Not
    SIG_IGN: the commands run meanwhile would inherit it.)"""
    got = []
    old = {s: signal.signal(s, lambda signum, _: got.append(signum)) for s in SIGNALS}
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
        if got:
            _exit(got[0], None)


# ---------------------------------------------------------------- the screen

def items_for(cfg, entry) -> list[dict]:
    """The session's open items, oldest first."""
    ids = sessions.lineage(entry)
    return [i for i in queue.list(cfg, "open") if i.get("sessionId") in ids]


def _draw(term, rows):
    term.write("\x1b[2J\x1b[H" + "\r\n".join(rows) + "\r\n")


def notice(term, text, seconds=NOTICE_SECONDS) -> None:
    """Show a message until a key is pressed, or for so many seconds."""
    width, height = term.size()
    _draw(term, _rows(text, max(width - 1, 12))[:max(height - 3, 1)] + ["", " Press any key."])
    term.flush()
    began = term.clock()
    while term.clock() < began + seconds:
        if term.read_key(PAUSE_SECONDS) and term.clock() >= began + PAUSE_SECONDS:
            break


def _settled(cfg, key, item_id):
    """What happened to an item that no longer needs the user here, or ""."""
    if ended := _ended(cfg, key):
        return ended
    item = queue.get(cfg, item_id)
    if not item:
        return "" if queue.exists(cfg, item_id) else f"{item_id} was withdrawn"  # "": it can't be read just now
    status, by = item.get("status"), item.get("answeredBy")
    if status in queue.OPEN:
        return ""
    if status == "decided":
        decision = item.get("decision") or {}
        status, by = "approved" if decision.get("behavior") == "allow" else "denied", decision.get("by")
    if status in ("answered", "approved", "denied"):
        who = {"user": " by you elsewhere", "master": " by orchAgent", "judge": " by the offline judge"}.get(by, "")
        return f"{item_id} was {status}{who}"
    if status in ("answered_in_session", "answered_locally"):
        return f"{item_id} was answered in the session"
    if status == "prompted":
        return f"{item_id} is now asked in the session"
    return f"{item_id} is no longer open ({str(status).replace('_', ' ')})"


def _ended(cfg, key):
    if any(e.get("key") == key for e in sessions.active_entries(cfg)) or not sessions.registry_ok(cfg):
        return ""
    return "This session has ended"


def run(cfg, entry, term) -> int:
    """Go through the session's open items. Returns the exit code."""
    seen, said = set(), ""  # said: what happened to the last item, until the user is told
    while True:
        entry = next((e for e in sessions.active_entries(cfg) if e.get("key") == entry["key"]), entry)  # a new id
        if ended := _ended(cfg, entry["key"]):
            notice(term, f"{ended}.", BRIEF_SECONDS)
            return 0
        items = [i for i in items_for(cfg, entry) if i["id"] not in seen]
        if not items:
            if said:
                notice(term, f"{said}.", BRIEF_SECONDS)
                said = ""
                continue  # something may have come meanwhile
            if not seen:
                notice(term, f"Nothing needs you in {entry.get('name') or entry['key']}.")
            return 0
        count = f"{len(seen) + 1} of {len(seen) + len(items)}" if len(seen) + len(items) > 1 else ""
        left = _show(cfg, entry["key"], term, items[0], count, said)
        if left is None:
            return 0
        seen.add(items[0]["id"])
        said = left


def _show(cfg, key, term, item, count, changed):
    """One item, until it is answered or left: "", or what happened to it elsewhere. None when the user wants the
    session instead of the next item. `changed`: what to tell the user above the keys."""
    def settled():
        return _settled(cfg, key, item["id"])

    size = views = None      # None: (re)start at page 1
    page, complete, draw, guarded = 0, False, True, True
    ready = 0.0
    while True:
        if size != term.size():
            size, page, complete, draw, guarded = term.size(), 0, False, True, True
            # below the page: an empty row, the status, the keys and the row a prompt is typed in
            width = size[0] - 1  # the last column stays free: a character there could make the terminal wrap
            height = size[1] - 3 - len(_keys(item, True, True, True, width))
            views = pages(item, width, height) if size[0] >= MIN_WIDTH and height >= MIN_ROWS else []
        if draw:
            if views:
                of = f"page {page + 1} of {len(views)}" if len(views) > 1 else ""
                if page == len(views) - 1 and not complete:
                    complete = guarded = True  # now `a` works: not for a key meant to turn the page
                status = " · ".join(filter(None, (count, of, changed)))[:width - 1]
                _draw(term, [*views[page].split("\n"), "", *([" " + status] if status else []),
                             *_keys(item, complete, page + 1 < len(views), page > 0, width)])
            else:
                _draw(term, _rows("Too small.\n[q] later", max(width, 12)))
            draw = False
        if guarded:
            term.flush()
            ready, guarded = term.clock() + GUARD_SECONDS + SETTLE_SECONDS, False
        pressed = term.read_key()
        if what := settled():
            return what
        if not pressed or term.clock() < ready or size != term.size():
            continue
        if pressed in ("s", "\x03"):
            return None
        if pressed == "q":
            return ""
        if pressed == " " and page + 1 < len(views):
            page, draw = page + 1, True
            continue
        if pressed == "b" and page:
            page, draw = page - 1, True
            continue
        try:
            act = _action(cfg, term, item, pressed, complete, settled) if views else None
        except Settled as e:
            what, typed = e.args
            if not typed.strip():
                return what
            notice(term, [f"{what} while you were typing.\n\nNot sent: ", Prose(typed)])
            return ""
        if act is None:
            continue
        if act:
            term.write(" Sending…")  # waking the session takes a second or more
            now, problem = _carry_out(cfg, key, item, *act)
            if problem:
                notice(term, problem)
            if not now:
                return ""
            size, changed = None, "" if now is item else "changed, read it again"
            item = now
        draw = guarded = True


def _action(cfg, term, item, pressed, complete, settled):
    """What a key does to the item, as (a function to call, the text typed for it); None for nothing, False when a prompt
    was left empty."""
    if item.get("type") != "question":
        if pressed == "a" and complete:
            return (lambda: cli.apply_decision(cfg, item["id"], "allow", "once", "user", "", shown=item)), ""
        if pressed != "d":
            return None
        reason = term.read_line(" Reason (empty: back): ", settled).strip()
        return bool(reason) and ((lambda: cli.apply_decision(cfg, item["id"], "deny", "once", "user", reason,
                                                             shown=item)), reason)
    options = item.get("options") or []
    if not complete:
        return None
    typed = ""
    if pressed == "t":
        text = typed = term.read_line(" Answer (empty: back): ", settled).strip()
    elif len(options) < 10 and _option(options, pressed):
        text = pressed
    else:
        return None
    text = _option(options, text) or text
    return bool(text) and ((lambda: cli.apply_answer(cfg, item["id"], text, "user", shown=item)), typed)


def _option(options, text):
    """The option that `text` is the number of, or None."""
    return next((o for n, o in enumerate(options, 1) if text == str(n)), None)


def _carry_out(cfg, key, item, act, typed):
    """Decide and wake the session: (the item to show again if it is still open, a message). `typed` is shown back when it
    wasn't sent."""
    def unsent(text):
        return [f"{text}\n\nNot sent: ", Prose(typed)] if typed else text

    with _unbroken():
        try:
            act()
            delivery = tmux_sessions.deliver(cfg, key, answered=True)["delivery"]
            if delivery.startswith("left in its mailbox"):
                return None, (f"{item['id']} is answered, but the session doesn't know yet ({delivery}). Send it any "
                              "message (finish the draft or dialog there first) and it gets the answer too.")
            return None, ""
        except queue.Changed:
            now = queue.get(cfg, item["id"])
            if now and now.get("status") in queue.OPEN:
                return now, typed and unsent(f"{item['id']} changed while you were typing.")
            what = _settled(cfg, key, item["id"])
            if not what:
                return item, unsent(f"{item['id']} can't be read just now, so your answer was not sent.")
            return None, unsent(f"{what} just before your answer, which was not sent.")
        except Exception as e:
            now = queue.get(cfg, item["id"]) or {}
            if not now and not _settled(cfg, key, item["id"]):
                return item, unsent(f"{item['id']} can't be read just now: {e}")
            if now.get("status") in queue.OPEN:
                return None, unsent(f"{item['id']} is still open: {e}")
            return None, f"{item['id']} is {now.get('status')}, but telling the session failed: {e}"
