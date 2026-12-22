"""The request screen (`orch request`) and `orch attach`. A scripted terminal and clock stand in for the real ones,
except in PtyTest: tmux on a private socket (orchtest-<pid>) with clients in ptys."""
import fcntl
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import unittest
from unittest import mock

from tests import test_tmuxctl
from tests.helpers import TempConfig
from tests.test_cli import ORCH, run_cli
from tests.test_tmuxctl import SOCKET, wait_for
from orchagent import cli, mailbox, queue, request_screen, sessions, tmux_sessions, tmuxctl

KEY, SID = "k123456789", "11111111-2222-4333-8444-555555555555"
CLEAR = "\x1b[2J"
REVERSE = re.compile(r"\x1b\[2?7m")  # around the codes clean() makes


class ScriptedTerm:
    """Keys come from `keys`: a string is pressed 2 s after the previous one, (seconds, string) after that long. A
    function is run instead of a key press."""

    def __init__(self, *keys, lines=(), size=(80, 24), typed_ahead=()):
        self.keys, self.lines, self.columns_rows = list(keys), list(lines), size
        self.ahead = list(typed_ahead)
        self.now = 100.0
        self.out = ""
        self.prompts = []

    def read_key(self):
        if self.ahead:
            return self.ahead.pop(0)
        if not self.keys:
            raise AssertionError("the screen waits for another key; it shows:\n" + self.frame())
        key = self.keys.pop(0)
        wait, key = key if isinstance(key, tuple) else (2, key)
        self.now += wait
        if callable(key):
            key()
            return ""
        return key

    def read_line(self, prompt):
        self.prompts.append(prompt)
        return self.lines.pop(0)

    def write(self, text):
        self.out += text

    def flush(self):
        self.ahead.clear()

    def size(self):
        return self.columns_rows

    def clock(self):
        return self.now

    def frames(self):
        return [REVERSE.sub("", re.sub(r"^\x1b\[H", "", f)).replace("\r\n", "\n") for f in self.out.split(CLEAR)[1:]]

    def frame(self):
        return (self.frames() or [""])[-1]


class Base(unittest.TestCase):
    def setUp(self):
        t = TempConfig()
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.cfg = self.t.cfg
        self.entry = {"key": KEY, "kind": "tmux", "tmux": "orch-demo-app-k123", "sessionId": SID, "name": "fix login",
                      "previousIds": ["old-id"], "project": "demo-app", "cwd": "/w/demo-app", "status": "active"}
        self.register(self.entry)
        p = mock.patch.object(tmux_sessions, "deliver",
                              return_value={"delivery": "delivered; the session is reading it"})
        self.deliver = p.start()
        self.addCleanup(p.stop)

    def register(self, entry):
        with sessions.registry(self.cfg) as reg:
            reg.append(entry)

    def permission(self, command="git push origin feat/login", sid=SID, why="branch is ready for a PR", **fields):
        fields = {"tool": "Bash", "input": {"command": command}, "cwd": "/w/demo-app", "branch": "feat/login",
                  "category": "floor", "rule": "floor:push", **fields}
        item = queue.create(self.cfg, "permission", sid, "demo-app", **fields)
        return queue.escalate(self.cfg, item["id"], why) if why else item

    def question(self, text="Which one?", options=("red", "green", "blue"), **fields):
        return queue.create(self.cfg, "question", SID, "demo-app", question=text, options=list(options), **fields)

    def get(self, item):
        return queue.get(self.cfg, item["id"])

    def run_screen(self, *keys, **kw):
        term = ScriptedTerm(*keys, **kw)
        self.assertEqual(request_screen.run(self.cfg, self.entry, term), 0)
        self.assertEqual(term.keys, [], "keys left over")
        return term

    def answered(self):
        return [c for c in self.deliver.call_args_list if c.kwargs.get("answered")]


def flat(frames):
    """What the frames show, with the wrapping undone."""
    return re.sub(r"\n↪", "", REVERSE.sub("", "\n".join(f.rstrip("\n") for f in frames)))


class CleanTest(unittest.TestCase):
    def test_controls_and_invisibles_are_text(self):
        for raw, shown in (("\x1b[2J", "\\x1b[2J"), ("\r", "\\r"), ("\t", "\\t"), ("\x7f", "\\x7f"),
                           ("\x9b", "\\x9b"), ("\u202e", "\\u202e"), ("\u2066", "\\u2066"), ("\u200b", "\\u200b"),
                           ("\u2028", "\\u2028"), ("\u2029", "\\u2029"), ("\ud800", "\\ud800"),
                           ("\ue000", "\\ue000"), ("\U000e0041", "\\U000e0041"), ("\ufe0f", "\\ufe0f"),
                           ("\u3164", "\\u3164"), ("\uffa0", "\\uffa0"), ("\u00a0", "\\xa0"),
                           ("\u0301", "\\u0301"), ("\u1100", "\\u1100"), ("\u270c", "\\u270c"), ("🎉", "\\U0001f389"),
                           ("\u3250", "\\u3250"), ("\uff11", "\\uff11"), ("·", "\\xb7"), ("⏎", "\\u23ce")):
            self.assertEqual(request_screen.clean(f"a{raw}b"), f"a{shown}b")

    def test_ordinary_text_is_unchanged(self):
        text = "grep 'é' ~/日本/한글 | sed s/a/b/ # Привет ٣\nnext line"
        self.assertEqual(request_screen.clean(text), text)


class PagesTest(Base):
    def text(self, item, width=80, height=200):
        return flat(request_screen.pages(item, width, height))

    def test_layout(self):
        shown = request_screen.pages(self.permission(), 80, 40)[0].split("\n")
        self.assertEqual(shown[:5], [" demo-app · p1 · needs your approval (floor:push)", "",
                                     " git push origin feat/login", "", " Why: branch is ready for a PR"])

    def test_every_field(self):
        shown = self.text(self.permission(input={"command": "make x", "dangerouslyDisableSandbox": True}))
        for part in ("make x", "Tool: Bash", "dangerouslyDisableSandbox: true", "Folder: /w/demo-app",
                     "Branch: feat/login", "floor:push"):
            self.assertIn(part, shown)

    def test_other_tools_show_their_whole_input(self):
        content = "\n".join(f"line {i}" for i in range(300))
        shown = "\n".join(request_screen.pages(self.permission(
            tool="Write", input={"file_path": "/w/x.py", "content": content, "more": {"a": ["b\x1b"]}}), 60, 12))
        self.assertIn(" Tool: Write", shown)
        self.assertIn(" - file_path: /w/x.py", shown)
        for line in content.split("\n")[1:]:
            self.assertIn("⏎" + line, shown)
        self.assertIn(' - more: {"a": ["b\\u001b"]}', shown)

    def test_changed_code(self):
        shown = self.text(self.permission(rule="judge:unreviewed-code", reviewSummary="2 flagged lines", review=[
            {"file": "a.py", "line": 7, "why": "network\x1b", "text": "urlopen(x)"},
            {"file": "b.bin", "line": None, "why": "too large"}]))
        for part in ("2 flagged lines", "a.py:7: network\\x1b", "urlopen(x)", "b.bin: too large"):
            self.assertIn(part, shown)

    def test_newline_differs_from_wrapping(self):
        rows = request_screen.pages(self.permission("a" * 25 + "\nWhy: forged"), 21, 200)[0].split("\n")
        at = rows.index(" " + "a" * 20)
        self.assertEqual(rows[at + 1:at + 3], ["↪" + "a" * 5, "⏎Why: forged"])

    def test_rows_fit(self):
        item = self.permission("日本語" * 40 + "e\u0301" * 90 + "\x1b" * 30 + "🎉" * 21)
        for width in (20, 21, 47):
            for page in request_screen.pages(item, width, 7):
                rows = page.split("\n")
                self.assertLessEqual(len(rows), 7)
                for row in rows:
                    row = REVERSE.sub("", row)
                    self.assertLessEqual(1 + sum(request_screen.char_width(c) for c in row[1:]), width)

    def test_codes_are_in_reverse_video(self):
        page = request_screen.pages(self.permission("typed \\x1b real \x1b\u202e."), 80, 40)[0]
        self.assertIn(" typed \\x1b real \x1b[7m\\x1b\\u202e\x1b[27m.", page)

    def test_cut_flagged_code_says_so(self):
        shown = self.text(self.permission(reviewSummary="s", reviewLeftOut={"a.py": 7, "b.py": 1}, review=[
            {"file": "a.py", "line": 7, "why": "w", "text": "x" * 2000, "length": 2500}]))
        self.assertIn("Not shown: 8 more flagged lines", shown)
        for part in ("- a.py: 7 more", "- b.py: 1 more", "2000 of 2500 characters"):
            self.assertIn(part, shown)

    def test_all_session_text_is_cleaned(self):
        bad = "x\x1b]0;t\x07\u202e"
        for item in (self.permission(bad, why=bad, rule=bad, cwd=bad, branch=bad, reviewSummary=bad,
                                     review=[{"file": bad, "line": 1, "why": bad, "text": bad}]),
                     self.permission(tool=bad, input={bad: bad, "l": [bad]}),
                     self.question(bad, [bad], recommend=bad, meanwhile=bad, cwd=bad)):
            item["project"] = bad
            for page in request_screen.pages(item, 40, 10):
                page = REVERSE.sub("", page)
                self.assertNotRegex(page, "[\x00-\x09\x0b-\x1f\x7f-\x9f\u202e]")


class RunTest(Base):
    def test_items_for(self):
        first, second = self.permission(sid="old-id"), self.question()
        self.permission(sid="someone-else")
        queue.decide(self.cfg, self.permission()["id"], "deny", "once", "user", "no")
        self.assertEqual([i["id"] for i in request_screen.items_for(self.cfg, self.entry)],
                         [first["id"], second["id"]])

    def test_shows_whole_command(self):
        command = "".join(chr(33 + i % 90) for i in range(3000))
        self.permission(command)
        term = self.run_screen(*[" "] * 3, "q", size=(60, 24))
        bodies = [f[:f.index("\n\n page ")] for f in term.frames()]
        self.assertGreater(len(bodies), 2)
        self.assertIn(command, flat(bodies))
        self.assertIn("floor:push", flat(bodies))
        self.assertIn("branch is ready for a PR", flat(bodies))

    def test_escapes_are_text(self):
        self.permission("echo \x1b[2J\x1b[Hhi")
        term = self.run_screen("q")
        self.assertIn("echo \\x1b[2J\\x1b[Hhi", term.frame())
        self.assertEqual(REVERSE.sub("", term.out).count("\x1b"), 2 * len(term.frames()))  # its own clear, home

    def test_frames_fit_the_window(self):
        self.permission("x" * 5000)
        for size in ((80, 24), (50, 14), (200, 50)):
            term = self.run_screen(" ", "q", size=size)
            for frame in term.frames():
                self.assertLessEqual(len(frame.split("\n")), size[1])  # the last is empty, for the prompt
                self.assertLess(max(map(len, frame.split("\n"))), size[0])  # the last column stays free

    def test_too_small_a_window(self):
        item = self.permission()
        for size in ((15, 5), (49, 40), (80, 7)):
            term = self.run_screen("a", " ", "a", "q", size=size)
            self.assertIn("small", term.frame())
        self.assertEqual(self.get(item)["status"], "escalated")

    def test_approve_only_on_last_page(self):
        item = self.permission("x" * 1500)
        seen = []
        term = self.run_screen("a", lambda: seen.append(self.get(item)["status"]), " ", "a")
        self.assertEqual(seen, ["escalated"])
        self.assertIn("page 1 of 2", term.frames()[0])
        self.assertNotIn("[a]", term.frames()[0])
        self.assertEqual(self.get(item)["decision"]["behavior"], "allow")

    def test_paging_back(self):
        item = self.permission("x" * 1500)
        term = self.run_screen(" ", "b", "a")
        self.assertIn("[b] back", term.frames()[1])
        self.assertIn("page 1 of 2", term.frames()[2])
        self.assertIn("[space] next page", term.frames()[2])
        self.assertEqual(self.get(item)["status"], "decided")

    def test_first_second_ignored(self):
        item, seen = self.permission(), []
        self.run_screen((0.5, "a"), (0, lambda: seen.append(self.get(item)["status"])), (0.6, "a"))
        self.assertEqual(seen, ["escalated"])
        decision = self.get(item)["decision"]
        self.assertEqual((decision["behavior"], decision["by"], decision["scope"]), ("allow", "user", "once"))

    def test_keys_typed_before_are_discarded(self):
        first, second = self.permission(), self.permission("git push origin other")
        self.run_screen("q", "q", typed_ahead=["a", "a"])
        self.run_screen("a", (0.5, "a"), "q")  # held down: the second a lands on the next item
        self.assertEqual(self.get(first)["status"], "decided")
        self.assertEqual(self.get(second)["status"], "escalated")

    def test_deny_needs_reason(self):
        item, seen = self.permission(), []
        term = self.run_screen("d", lambda: seen.append(self.get(item)["status"]), "d", lines=["  ", " use a PR "])
        self.assertEqual(seen, ["escalated"])
        self.assertIn("git push origin feat/login", term.frames()[1])
        decision = self.get(item)["decision"]
        self.assertEqual((decision["behavior"], decision["reason"], decision["by"]), ("deny", "use a PR", "user"))

    def test_rest_of_a_paste_is_not_a_key(self):
        item = self.permission()
        self.run_screen("d", (0.1, "a"), "q", lines=[""])
        self.assertEqual(self.get(item)["status"], "escalated")

    def test_first_second_of_the_last_page_ignored(self):
        item, seen = self.permission("x" * 1500), []
        self.run_screen(" ", (0.5, "a"), lambda: seen.append(self.get(item)["status"]), "a")
        self.assertEqual(seen, ["escalated"])
        self.assertEqual(self.get(item)["status"], "decided")

    def test_question(self):
        item = self.question("Which\x1b one?", recommend="green", meanwhile="docs")
        term = self.run_screen("2")
        for part in ("has a question", "Which\\x1b one?", " 1. red", " 2. green", " 3. blue", "Recommended: green",
                     "Meanwhile: docs"):
            self.assertIn(part, term.frame())
        self.assertEqual((self.get(item)["answer"], self.get(item)["answeredBy"]), ("green", "user"))

    def test_question_typed_answer(self):
        for line, answer in (("purple, please", "purple, please"), ("3", "blue"), ("7", "7")):
            item = self.question()
            self.run_screen("t", lines=[line])
            self.assertEqual(self.get(item)["answer"], answer)

    def test_question_keys_that_answer_nothing(self):
        item = self.question()
        self.run_screen("7", "0", "a", "d", "t", "q", lines=[""])
        self.assertEqual(self.get(item)["status"], "pending")

    def test_question_with_many_options(self):
        item = self.question(options=[f"o{i}" for i in range(1, 13)])
        self.run_screen("1", "t", lines=["12"], size=(80, 40))  # 1 could be the start of 12
        self.assertEqual(self.get(item)["answer"], "o12")

    def test_long_question_is_answered_after_its_last_page(self):
        item = self.question("x" * 1700)
        self.run_screen("2", "t", " ", "2")
        self.assertEqual(self.get(item)["answer"], "green")

    def test_decided_elsewhere(self):
        item = self.permission()
        term = self.run_screen(lambda: queue.decide(self.cfg, item["id"], "deny", "once", "master", "not now"),
                               "a", "x")
        self.assertIn("already decided", term.frame())
        self.assertEqual(self.get(item)["decision"]["by"], "master")
        self.assertEqual(self.answered(), [])

    def test_question_answered_elsewhere(self):
        item = self.question()
        self.run_screen(lambda: queue.answer(self.cfg, item["id"], "red", "master"), "2", "x")
        self.assertEqual(self.get(item)["answer"], "red")

    def test_changed_since_drawn(self):
        item = self.permission("x" * 1500, category="judge", rule="judge:unreviewed-code", reviewHashes={"a": "1"})
        seen = []
        term = self.run_screen(
            " ", lambda: queue.update_open(self.cfg, item["id"], {"reviewHashes": {"a": "2"}}), "a",
            (0.5, "a"), "a", lambda: seen.append(self.get(item)["status"]), " ", "a")
        self.assertEqual(seen, ["escalated"])
        self.assertIn("changed", term.frames()[2])
        self.assertIn("page 1 of 2", term.frames()[2])
        self.assertEqual(self.get(item)["decision"]["reviewHashes"], {"a": "2"})

    def test_new_escalation_reason_is_a_change(self):
        item = self.permission()
        term = self.run_screen(lambda: queue.escalate(self.cfg, item["id"], "it targets main"), "a", "q")
        self.assertIn("it targets main", term.frame())
        self.assertEqual(self.get(item)["status"], "escalated")

    def test_the_gate_letting_go_is_no_change(self):
        item = self.permission(gatePid=2 ** 22 + 1, gateEarly=True)
        self.run_screen(lambda: queue._update(self.cfg, item["id"], lambda i: i.pop("gatePid")), "a")
        self.assertEqual(self.get(item)["status"], "decided")

    def test_resized_window_is_drawn_again(self):
        item = self.permission("x" * 1500)
        term = ScriptedTerm(" ", "a", "q")
        read = term.read_key

        def resize_before_a():
            if term.keys[0] == "a":
                term.columns_rows = (50, 16)
            return read()
        term.read_key = resize_before_a
        request_screen.run(self.cfg, self.entry, term)
        self.assertIn("page 1 of ", term.frame())
        self.assertEqual(self.get(item)["status"], "escalated")

    def test_later_keeps_open(self):
        items = [self.permission(), self.permission("git push origin other")]
        self.run_screen("q", "q")
        term = self.run_screen("s")
        self.assertEqual(len(term.frames()), 1)  # not on to the second
        self.assertEqual([self.get(i)["status"] for i in items], ["escalated"] * 2)
        self.assertEqual(self.answered(), [])

    def test_next_item(self):
        self.permission("first command")
        self.permission("second command")
        term = self.run_screen("a", "q")
        self.assertIn("first command", term.frames()[0])
        self.assertIn("1 of 2", term.frames()[0])
        self.assertIn("second command", term.frame())
        self.assertIn("2 of 2", term.frame())

    def test_answer_wakes_session(self):
        self.permission()
        self.run_screen("a")
        self.assertEqual(self.answered(), [mock.call(self.cfg, KEY, answered=True)])
        self.assertIn("p1 approved (once)", mailbox.pending(self.cfg, SID)[0]["text"])

    def test_wake_failure_is_shown(self):
        item = self.permission()
        self.deliver.side_effect = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no\x1b tmux")) \
            if kw.get("answered") else {"delivery": "x"}
        term = self.run_screen("a", "x")
        self.assertIn("no\\x1b tmux", term.frame())
        self.assertEqual(self.get(item)["status"], "decided")

    def test_untyped_wake_up_line_is_shown(self):
        item = self.permission()
        self.deliver.return_value = {"delivery": "left in its mailbox: its prompt isn't empty, or a dialog is open"}
        term = self.run_screen("a", "x")
        shown = flat([term.frame()])
        self.assertIn("its prompt isn't empty", shown)
        self.assertIn("Send it any message", shown)
        self.assertEqual(self.get(item)["status"], "decided")

    def test_signal_while_deciding_ends_the_screen_after_it(self):
        for sig in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(sig=sig):
                self.permission()
                self.permission("the next one")
                self.deliver.reset_mock()
                self.deliver.side_effect = lambda *a, **kw: os.kill(os.getpid(), sig)
                old = signal.signal(sig, lambda *a: self.fail("interrupted"))
                try:
                    with self.assertRaises(SystemExit) as ended:
                        self.run_screen("a")
                    self.assertNotIn(signal.getsignal(sig), (signal.SIG_DFL, signal.SIG_IGN))
                finally:
                    signal.signal(sig, old)
                self.assertEqual(ended.exception.code, 128 + sig)
                self.assertEqual(len(self.answered()), 1)

    def test_nothing_open(self):
        self.entry["name"] = "fix\x1b login"
        term = self.run_screen("x")
        self.assertIn("Nothing", term.frame())
        self.assertIn("fix\\x1b login", term.frame())


class CommandTest(Base):
    def attach(self, *argv):
        """Run `orch attach`: (exit code, stderr, the command it became or None, that command's environment)."""
        with mock.patch.object(os, "execvpe", side_effect=SystemExit(0)) as ex, \
                mock.patch.dict(os.environ, {"TMUX": "/other,1,0", "TMUX_PANE": "%1", "ORCH_TMUX_SOCKET": SOCKET,
                                             "ORCH_CLAUDE": "/x/claude"}):
            code, _, err = run_cli("attach", *argv)
        return code, err, ex.call_args and ex.call_args.args[1], ex.call_args and ex.call_args.args[2]

    def test_attach(self):
        with mock.patch.object(tmux_sessions, "reopen", return_value=True) as reopen:
            for ref in (KEY, "demo-app", "fix login"):
                _, _, argv, env = self.attach(ref, "--request")
                self.assertEqual(argv, ["tmux", "-u", "-L", SOCKET, "attach-session", "-t", "=orch-demo-app-k123"])
                self.assertNotIn("TMUX", env)
                self.assertNotIn("TMUX_PANE", env)
            reopen.assert_called_with(mock.ANY, KEY, with_line=False)
            self.permission()
            self.assertNotIn("display-popup", self.attach(KEY)[2])
            argv = self.attach(KEY, "--request")[2]
        self.assertEqual(argv[7:9], [";", "display-popup"])
        self.assertTrue(argv[-1].endswith("/bin/orch request"), argv)

    def test_attach_when_it_cant_be_reopened(self):
        with mock.patch.object(tmux_sessions, "reopen", return_value=False):
            code, err, argv, _ = self.attach(KEY)
        self.assertEqual((code, argv), (1, None))
        self.assertIn("reopen", err)

    def test_attach_other_kinds(self):
        self.register({"key": "bg", "id": "abc123", "kind": "background", "sessionId": "b", "status": "active"})
        self.register({"key": "new", "id": None, "kind": "background", "sessionId": None, "status": "active"})
        self.register({"key": "desk", "kind": "desktop", "sessionId": "d", "name": "ui", "status": "active"})
        self.assertEqual(self.attach("bg")[2], ["/x/claude", "attach", "abc123"])
        for key, why in (("new", "started"), ("desk", "desktop"), ("nope", "no managed session")):
            code, err, argv, _ = self.attach(key)
            self.assertEqual((code, argv), (1, None))
            self.assertIn(why, err)

    def test_request_needs_a_terminal(self):
        item = self.permission()
        code, _, err = run_cli("request", stdin="a")
        self.assertEqual(code, 2)
        self.assertIn("terminal", err)
        self.assertEqual(self.get(item)["status"], "escalated")


HOLD = """import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
from orchagent import request_screen
with request_screen.terminal() as term:
    term.write("ready")
    if sys.argv[2] == "raise":
        term.read_key()
        raise RuntimeError("x")
    while True:
        key = term.read_key()
        if key:
            print(ascii(key), flush=True)
"""


class TerminalTest(unittest.TestCase):
    def start(self, how):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        before = termios.tcgetattr(slave)
        child = subprocess.Popen([sys.executable, "-c", HOLD, str(tmuxctl.PLUGIN_ROOT / "lib"), how],
                                 stdin=slave, stdout=slave, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.read_until(master, "ready")
        self.assertNotEqual(termios.tcgetattr(slave), before)
        return master, slave, before, child

    def read_until(self, fd, text):
        got = ""
        while text not in got:
            if not select.select([fd], [], [], 5)[0]:
                self.fail(f"{text!r} not in {got!r}")
            got += os.read(fd, 1000).decode()
        return got

    def test_settings_restored(self):
        for how in ("raise", signal.SIGHUP, signal.SIGTERM):
            with self.subTest(how=how):
                master, slave, before, child = self.start(str(how))
                if how == "raise":
                    os.write(master, b"x")
                else:
                    child.send_signal(how)
                self.assertNotEqual(child.wait(10), 0)
                self.assertEqual(termios.tcgetattr(slave), before)

    def test_modes_are_undone(self):
        master, _, _, child = self.start("raise")
        os.write(master, b"x")
        shown = self.read_until(master, "\x1b[?2004l")
        self.assertIn("\x1b[?7h", shown)
        child.wait(10)

    def test_a_lost_terminal_is_quiet(self):
        """size, flush, write and read_key on a terminal that is gone."""
        master, slave = pty.openpty()
        term = request_screen.Term(slave, slave)
        os.close(master)
        os.close(slave)
        for call in (term.size, term.flush, term.read_key, lambda: term.write("x")):
            with self.assertRaises(EOFError):
                call()


# request_screen.run on this terminal, for the first registered session, with nothing to wake
SCREEN = """import sys, time
sys.path.insert(0, sys.argv[1])
from orchagent import config, request_screen, sessions, tmux_sessions
tmux_sessions.deliver = lambda *a, **kw: {"delivery": "already delivered"}
cfg = config.load()
with request_screen.terminal() as term:
    request_screen.run(cfg, sessions.active_entries(cfg)[0], term)
    print("LEFT", flush=True)
    time.sleep(30)
"""
ARGV = [sys.executable, "-c", SCREEN, str(tmuxctl.PLUGIN_ROOT / "lib")]


class KeysTest(Base):
    """The whole screen on a pty, with real time."""

    def open(self):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        child = subprocess.Popen(ARGV, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        self.shown = ""

        def drain():
            try:
                while data := os.read(master, 65536):
                    self.shown += data.decode(errors="replace")
            except OSError:
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()

        def close():
            child.kill()
            child.wait()
            reader.join(5)
            os.close(master)
        self.addCleanup(close)
        wait_for(lambda: "later" in self.shown)
        time.sleep(1.2)
        return master

    def status(self, item):
        return self.get(item)["status"]

    def test_first_second_of_the_last_page_ignored(self):
        item = self.permission("x" * 1500)
        fd = self.open()
        os.write(fd, b" ")
        wait_for(lambda: "page 2 of 2" in self.shown)
        time.sleep(0.5)
        os.write(fd, b"a")
        time.sleep(0.9)
        self.assertEqual(self.status(item), "escalated")
        os.write(fd, b"a")
        wait_for(lambda: self.status(item) == "decided")

    def test_pasted_text_is_no_key(self):
        item = self.permission()
        fd = self.open()
        for pasted in (b"\x1b[200~a\x1b[201~", b"aaa", b"x" * 4095 + b"a", b"\x1b[1;2a", b"\x1ba"):
            with self.subTest(pasted=pasted[:20]):
                os.write(fd, pasted)
                time.sleep(0.45)
                self.assertEqual(self.status(item), "escalated")
        os.write(fd, b"\x1b[200~")  # in pieces
        for piece in (b"a", b"a\x1b[20", b"1~"):
            time.sleep(0.4)
            os.write(fd, piece)
        time.sleep(0.45)
        self.assertEqual(self.status(item), "escalated")
        os.write(fd, b"a")
        wait_for(lambda: self.status(item) == "decided")

    def test_held_key_does_not_reach_the_next_item(self):
        first, second = self.permission(), self.permission("git push origin other")
        fd = self.open()
        os.write(fd, b"a")
        time.sleep(0.4)  # the keyboard's delay before it repeats
        for _ in range(60):
            os.write(fd, b"a")
            time.sleep(0.03)
        self.assertEqual((self.status(first), self.status(second)), ("decided", "escalated"))
        time.sleep(0.4)
        os.write(fd, b"a")  # released, and pressed again
        wait_for(lambda: self.status(second) == "decided")

    def test_pasted_newline_does_not_submit_a_reason(self):
        item = self.permission()
        fd = self.open()
        os.write(fd, b"d")
        wait_for(lambda: "Reason" in self.shown)
        for piece in (b"\x1b[200~use\na P\x1b[31mR\r\x1b[201~", b"one\rtwo", b"\x7f", b"\x1b[D", "é".encode()):
            os.write(fd, piece)
            time.sleep(0.1)
        self.assertEqual(self.status(item), "escalated")
        self.assertNotIn("\x1b[31m", self.shown)
        os.write(fd, b"\r")
        wait_for(lambda: self.status(item) == "decided")
        self.assertEqual(self.get(item)["decision"]["reason"], "use a P[31mR one twé")

    def test_reason_can_be_cancelled(self):
        item = self.permission()
        fd = self.open()
        for cancel in (b"\x1b", b"\x03"):
            before = self.shown.count("Reason")
            os.write(fd, b"d")
            wait_for(lambda: self.shown.count("Reason") > before)
            for piece in (b"no", cancel):
                os.write(fd, piece)
                time.sleep(0.15)
            time.sleep(1.2)
        self.assertEqual(self.status(item), "escalated")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class PtyTest(unittest.TestCase):
    """`orch attach --request` and F8 with a real tmux and terminal clients."""

    start, kill_server = test_tmuxctl.TmuxTest.start, test_tmuxctl.TmuxTest.kill_server
    script = test_tmuxctl.TmuxTest.script

    def setUp(self):
        test_tmuxctl.TmuxTest.setUp(self)
        t = TempConfig()
        self.cfg = t.__enter__().cfg
        self.addCleanup(t.__exit__)
        # new_session's scope isn't what is tested here, and the server must die with the test
        p = mock.patch.object(tmuxctl, "_scope_prefix", return_value=(None, "test"))
        p.start()
        self.addCleanup(p.stop)
        self.items = {}
        with self.assertLogs(tmuxctl.log, "WARNING"):
            for n in "abc":
                self.start(["sleep", "60"], f"orch-{n}")
                with sessions.registry(self.cfg) as reg:
                    reg.append({"key": f"key-{n}", "kind": "tmux", "tmux": f"orch-{n}", "sessionId": f"sid-{n}",
                                "name": n, "project": "demo-app", "cwd": str(self.dir), "status": "active"})
        for n in "ab":
            self.items[n] = queue.create(self.cfg, "permission", f"sid-{n}", "demo-app", tool="Bash",
                                         input={"command": f"push-from-{n}"}, category="floor", rule="floor:push")

    def client(self, n, *options):
        """`orch attach` in a terminal: (its fd, a function returning all it was sent so far)."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        child = subprocess.Popen([sys.executable, str(ORCH), "attach", f"key-{n}", *options], stdin=slave,
                                 stdout=slave, stderr=slave, start_new_session=True,
                                 env={**os.environ, "TERM": "xterm-256color"})
        os.close(slave)
        got = []

        def drain():
            try:
                while data := os.read(master, 65536):
                    got.append(data)
            except OSError:
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()

        def close():
            child.kill()
            child.wait()
            reader.join(5)
            os.close(master)
        self.addCleanup(close)
        wait_for(lambda: tmuxctl.attached(f"orch-{n}"))
        return master, lambda: b"".join(got).decode(errors="replace")

    def status(self, n):
        return queue.get(self.cfg, self.items[n]["id"])["status"]

    def test_attach_with_the_request_on_top(self):
        os.write(self.client("b")[0], b"x")
        fd, shown = self.client("a", "--request")
        wait_for(lambda: "push-from-a" in shown() and "approve once" in shown())
        self.assertNotIn("push-from-b", shown())
        time.sleep(1.1)
        os.write(fd, b"a")
        wait_for(lambda: self.status("a") == "decided")
        self.assertEqual(queue.get(self.cfg, self.items["a"]["id"])["decision"]["by"], "user")
        self.assertEqual(self.status("b"), "pending")

    def test_f8_finds_the_session_it_was_pressed_in(self):
        clients = {n: self.client(n) for n in "abc"}  # c was attached last
        for n in "ab":
            self.assertNotIn("push-from", clients[n][1]())
            os.write(clients[n][0], b"\x1b[19~")
            wait_for(lambda: f"push-from-{n}" in clients[n][1]() and "deny with reason" in clients[n][1]())
        self.assertNotIn("push-from-b", clients["a"][1]())
        time.sleep(1.1)
        os.write(clients["a"][0], b"d")
        wait_for(lambda: "Reason" in clients["a"][1]())
        os.write(clients["a"][0], "not é yet".encode())
        time.sleep(0.1)
        os.write(clients["a"][0], b"\r")
        wait_for(lambda: self.status("a") == "decided")
        self.assertEqual(queue.get(self.cfg, self.items["a"]["id"])["decision"]["reason"], "not é yet")
        self.assertEqual(self.status("b"), "pending")
        os.write(clients["c"][0], b"\x1b[19~")
        wait_for(lambda: "Nothing needs you" in clients["c"][1]())

    def test_drawn_characters_have_the_width_tmux_gives_them(self):
        out = self.dir / "widths"
        probe = f"""import os, re, sys, tty
sys.path.insert(0, {str(tmuxctl.PLUGIN_ROOT / "lib")!r})
from orchagent import request_screen as r
tty.setraw(0)
chars = [c for c in map(chr, range(0x20, 0x110000)) if r.clean(c) == c]
bad = []
for i in range(0, len(chars), 200):
    part = chars[i:i + 200]  # each after a letter and after itself, in case it joins
    os.write(1, "".join(f"\\r\\x1b[Ka{{c}}{{c}}\\x1b[6n" for c in part).encode())
    got = b""
    while got.count(b"R") < len(part):
        got += os.read(0, 65536)
    columns = [int(x) - 1 for x in re.findall(rb";(\\d+)R", got)]
    bad += [f"{{ord(c):x}}" for c, x in zip(part, columns) if x != 1 + 2 * r.char_width(c)]
own = "\u23ce\u21aa\xb7"
os.write(1, f"\\r\\x1b[K{{own}}\\x1b[6n".encode())
if b";4R" not in os.read(0, 100):
    bad.append("own")
with open({str(out) + "~"!r}, "w") as fh:
    fh.write(f"{{len(chars)}} {{' '.join(bad)}}")
os.rename({str(out) + "~"!r}, {str(out)!r})
"""
        self.start([sys.executable, self.script("probe.py", probe)], "orch-w")
        wait_for(out.exists, 30)
        count, *bad = out.read_text().split()
        self.assertGreater(int(count), 100000)
        self.assertEqual(bad, [])

    def test_wide_symbols_cannot_push_the_command_off(self):
        queue.create(self.cfg, "permission", "sid-c", "demo-app", tool="Bash", category="floor", rule="floor:push",
                     input={"command": "DANGEROUS-PART; echo " + "\u270c" * 900})
        with sessions.registry(self.cfg) as reg:
            reg.sort(key=lambda e: e["key"] != "key-c")  # the screen shows the first session's
        self.start(ARGV, "orch-s")  # 80x24
        text = ""
        for page in range(1, 12):
            text = wait_for(lambda: "later" in (t := tmuxctl.pane_text("orch-s")) and t != text and t)
            rows = text.split("\n")
            self.assertTrue(rows[0].strip().strip("\u270c"), text)  # the page's first row is still there
            if page == 1:
                self.assertIn("needs your approval", rows[0])
                self.assertIn("DANGEROUS-PART", rows[2])
                time.sleep(1.2)
            if "[a] approve once" in text:
                break
            time.sleep(0.4)
            tmuxctl.tmux("send-keys", "-t", "=orch-s:", "Space")
        else:
            self.fail("no last page")

    def test_paste_into_the_popup_is_no_key(self):
        fd, shown = self.client("a", "--request")
        wait_for(lambda: "approve once" in shown())
        time.sleep(1.2)
        for pasted in (b"\x1b[200~a\x1b[201~", b"\x1b[200~aaa\x1b[201~", b"aaa"):
            os.write(fd, pasted)
            time.sleep(0.5)
            self.assertEqual(self.status("a"), "pending", pasted)
        os.write(fd, b"a")
        wait_for(lambda: self.status("a") == "decided")

    def test_popup_belongs_to_its_client_not_the_last_used_session(self):
        clients = {n: self.client(n) for n in "ab"}
        tty = tmuxctl.tmux("list-clients", "-t", "=orch-a", "-F", "#{client_tty}")[1].strip()
        os.write(clients["b"][0], b"x")  # b is the session used last
        wait_for(lambda: "x" in tmuxctl.pane_text("orch-b"))
        popup = subprocess.Popen([*tmuxctl._command(["display-popup", "-c", tty, "-t", "=orch-a:", "-w", "90%", "-E",
                                                      f"'{ORCH}' request"])],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(popup.wait)
        self.addCleanup(popup.kill)
        wait_for(lambda: "approve once" in clients["a"][1]())
        self.assertIn("push-from-a", clients["a"][1]())

    def test_current_session_needs_this_server(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TMUX", None)
            self.assertIsNone(tmuxctl.current_session())
            os.environ["TMUX"] = "/tmp/tmux-0/default,1,0"  # another server's session 0
            self.assertIsNone(tmuxctl.current_session())


if __name__ == "__main__":
    unittest.main()
