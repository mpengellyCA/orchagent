"""The request screen (`orch request`) and `orch attach`. A scripted terminal and clock stand in for the real ones,
except in LiveTest: ptys, and tmux on a private socket (orchtest-<pid>)."""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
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

    def read_key(self, quiet=0):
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

    def read_line(self, prompt, stop):
        """A line, or (typed so far, function that is run before the next look at the item)."""
        self.prompts.append(prompt)
        line = self.lines.pop(0)
        if isinstance(line, tuple):
            line, happens = line
            happens()
            if what := stop():
                raise request_screen.Settled(what, line)
        return line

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
                           ("\u3250", "\\u3250"), ("\uff11", "\\uff11"), ("·", "\\xb7"), ("⏎", "\\u23ce"),
                           ("\u0d4e", "\\u0d4e"), ("\u05d0", "\\u05d0"), ("\u0660", "\\u0660"), ("\u30fc", "\\u30fc"),
                           ("\uff9e", "\\uff9e"), ("\u01c0", "\\u01c0"), ("\u02ba", "\\u02ba")):
            self.assertEqual(request_screen.clean(f"a{raw}b"), f"a{shown}b")
            if raw != "·":
                self.assertEqual(request_screen.clean(f"a{raw}b", prose=True), f"a{shown}b")

    def test_ordinary_text_is_unchanged(self):
        text = "grep 'é' ~/Straße | sed s/a/b/ # ÀÿÖ\nnext line"
        self.assertEqual(request_screen.clean(text), text)
        prose = "日本 ひらがな カタカナ 한글 Привет ελληνικά Łódź — “ok”"
        self.assertEqual(request_screen.clean(prose, prose=True), prose)

    def test_look_alikes_are_codes_in_commands(self):
        for char in "\u02ba\u02ee\u02bc\u02b9\u02c8\ua78c\u01c0\u01c3\u0430\u03bf\xd7\xf7\xaa日한":  # \u0430: Cyrillic a
            code = f"\\u{ord(char):04x}" if ord(char) > 255 else f"\\x{ord(char):02x}"
            self.assertEqual(request_screen.clean(f"a{char}b"), f"a{code}b")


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
        text = "日本語" * 40 + "e\u0301" * 90 + "\x1b" * 30 + "🎉" * 21
        item = self.permission(text, why=text)
        self.assertIn("日本語", self.text(item))
        for width in (20, 21, 47):
            for page in request_screen.pages(item, width, 7):
                rows = page.split("\n")
                self.assertLessEqual(len(rows), 7)
                for row in rows:
                    row = REVERSE.sub("", row)
                    self.assertLessEqual(1 + sum(request_screen.char_width(c, prose=True) for c in row[1:]), width)

    def test_codes_are_in_reverse_video(self):
        page = request_screen.pages(self.permission("typed \\x1b real \x1b\u202e."), 80, 40)[0]
        self.assertIn(" typed \\x1b real \x1b[7m\\x1b\\u202e\x1b[27m.", page)

    def test_typography_is_drawn_in_prose_only(self):
        marks = "\u2013\u2014\u2018\u2019\u201c\u201d\u2026\u2022\u00b7\u2192\u00d7\u2264\u2265"
        codes = "".join(f"\\u{ord(c):04x}" if ord(c) > 255 else f"\\x{ord(c):02x}" for c in marks)
        shown = self.text(self.permission(
            marks, why=marks, rule="r" + marks, cwd=marks, branch=marks, reviewSummary=marks,
            review=[{"file": marks, "line": 3, "why": marks, "text": marks}]), 300)
        for part in (f"\n {codes}\n", f"Why: {marks}\n", f"(r{codes})", f"Folder: {codes}", f"Branch: {codes}",
                     f"Changed code: {codes}", f"- {codes}:3: {codes}\n", f"    {codes}\n"):
            self.assertIn(part, shown)
        shown = self.text(self.permission(tool="Write", input={"file_path": marks, marks: "x"}), 300)
        self.assertIn(f"- file_path: {codes}\n - {codes}: x", shown)
        question = self.question(marks, [marks], recommend=marks, meanwhile=marks)
        question["project"] = marks
        shown = self.text(question, 300)
        for part in (f" {codes} \u00b7 q", f"\n {marks}\n", f" 1. {marks}\n", f"Recommended: {marks}",
                     f"Meanwhile: {codes}"):
            self.assertIn(part, shown)
        self.assertIn("\\u270c", self.text(self.question("\u270c")))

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

    IDLE = (5, lambda: None)  # no key for that long

    def test_settled_elsewhere_closes_by_itself(self):
        def end(_):
            with sessions.registry(self.cfg) as reg:
                reg[0]["status"] = "retired"
        def decide(*how):
            return lambda i: queue.decide(self.cfg, i, how[0], "once", how[1], "")
        for kind, settle, said in (
                (self.permission, decide("deny", "master"), "was denied by orchAgent"),
                (self.permission, decide("allow", "user"), "was approved by you elsewhere"),
                (lambda: self.permission(category="judge"), decide("allow", "judge"), "was approved by the offline"),
                (self.permission, lambda i: queue.mark_answered_locally(self.cfg, i), "was answered in the session"),
                (self.permission, lambda i: queue.mark_prompted(self.cfg, i), "is now asked in the session"),
                (self.permission, lambda i: queue._update(self.cfg, i, lambda x: x.update(status="blocked_auto")),
                 "is no longer open (blocked auto)"),
                (self.permission, lambda i: (self.cfg.state_dir / "queue" / f"{i}.json").unlink(), "was withdrawn"),
                (self.question, lambda i: queue.answer(self.cfg, i, "red", "user"), "was answered by you elsewhere"),
                (self.question, lambda i: queue.mark_answered_in_session(self.cfg, SID, "red"),
                 "was answered in the session"),
                (self.permission, end, "has ended")):
            with self.subTest(said):
                item = kind()
                if said.endswith("offline"):
                    queue._update(self.cfg, item["id"], lambda x: x.update(status="pending"))
                term = self.run_screen(lambda: settle(item["id"]), self.IDLE)
                self.assertIn(said, term.frame())
                self.assertEqual(self.answered(), [])

    def test_a_file_that_cannot_be_read_keeps_the_item_on_screen(self):
        registry = self.cfg.state_dir / "managed.json"
        for name in ("queue", "registry"):
            with self.subTest(name):
                item = self.permission()
                f = registry if name == "registry" else self.cfg.state_dir / "queue" / f"{item['id']}.json"
                good = f.read_text()
                term = self.run_screen(lambda: f.write_text(good[:-5]), (1, lambda: None), lambda: f.write_text(good),
                                       (1, lambda: None), "a")
                self.assertEqual(self.get(item)["decision"]["behavior"], "allow")
                self.assertFalse([t for t in term.frames() if "withdrawn" in t or "has ended" in t])

    def test_text_for_an_item_that_changed_is_shown_back(self):
        item = self.permission()
        term = self.run_screen("d", (1, "x"), (1, lambda: None), "q", lines=[
            ("use a PR", lambda: queue.revise(self.cfg, item["id"], "a file it names has changed since"))])
        told = [flat([f]) for f in term.frames()]
        self.assertTrue([t for t in told if "Not sent: use a PR" in t and "changed" in t], told)
        self.assertIn("changed, read it again", told[-1])
        self.assertIsNone(self.get(item).get("decision"))

    def test_text_for_an_item_settled_at_enter_is_shown_back(self):
        item, decide = self.permission(), cli.apply_decision

        def late(*a, **kw):
            queue.decide(self.cfg, item["id"], "deny", "once", "master", "no")
            return decide(*a, **kw)
        with mock.patch.object(cli, "apply_decision", late):
            term = self.run_screen("d", (61, lambda: None), lines=["use a PR"])
        told = flat([term.frame()])
        self.assertIn("was denied by orchAgent", told)
        self.assertIn("Not sent: use a PR", told)

    def test_settled_elsewhere_shows_the_next_item(self):
        first, second = self.permission("first command"), self.permission("second command")
        seen = []
        term = self.run_screen(lambda: queue.decide(self.cfg, first["id"], "deny", "once", "master", "no"),
                               (0.5, "a"), lambda: seen.append(self.get(second)["status"]), "a")
        self.assertEqual(seen, ["escalated"])  # the key was meant for the first
        self.assertIn("second command", term.frames()[1])
        self.assertIn("p1 was denied by orchAgent", term.frames()[1])
        self.assertEqual((self.get(first)["decision"]["behavior"], self.get(second)["decision"]["behavior"]),
                         ("deny", "allow"))

    def test_an_item_that_comes_during_the_message_is_shown(self):
        first = self.permission("first command")
        term = self.run_screen(lambda: queue.decide(self.cfg, first["id"], "deny", "once", "master", "no"),
                               (5, lambda: self.permission("second command")), "q")
        self.assertIn("second command", term.frame())

    def test_a_key_pressed_as_it_is_settled_does_nothing(self):
        item = self.permission()
        term = ScriptedTerm("a", self.IDLE)
        read = term.read_key

        def settled_first(quiet=0):
            if term.keys[0] == "a":
                queue.decide(self.cfg, item["id"], "deny", "once", "master", "no")
            return read()
        term.read_key = settled_first
        request_screen.run(self.cfg, self.entry, term)
        self.assertIn("was denied by orchAgent", term.frame())
        self.assertEqual(self.get(item)["decision"]["by"], "master")

    def test_settled_between_the_key_and_the_answer(self):
        item, decide = self.permission(), cli.apply_decision

        def late(*a, **kw):
            queue.decide(self.cfg, item["id"], "deny", "once", "master", "no")
            return decide(*a, **kw)
        with mock.patch.object(cli, "apply_decision", late):
            term = self.run_screen("a", (61, lambda: None))
        self.assertIn("was denied by orchAgent", flat([term.frame()]))
        self.assertEqual((self.get(item)["decision"]["by"], self.answered()), ("master", []))

    def test_settled_while_typing(self):
        for last in ((3, "x"), (61, lambda: None)):  # closed with a key, or by itself after a minute
            item = self.question()
            other = self.question("Another?")
            answer = lambda: queue.answer(self.cfg, item["id"], "red", "master")
            term = self.run_screen("t", (0.5, "x"), (30, lambda: None), last, "2", lines=[("purple \x1b", answer)])
            told = flat([term.frames()[-2]])
            self.assertIn(f"{item['id']} was answered by orchAgent", told)
            self.assertIn("Not sent: purple", told)
            self.assertIn("purple \\x1b", told)
            self.assertIn("Another?", term.frame())
            self.assertEqual((self.get(item)["answer"], self.get(other)["answer"]), ("red", "green"))

    def test_settled_before_anything_was_typed(self):
        item = self.question()
        term = self.run_screen("t", self.IDLE, lines=[("", lambda: queue.answer(self.cfg, item["id"], "red", "user"))])
        self.assertNotIn("Not sent", term.frame())

    def test_no_message_stays_for_more_than_a_minute(self):
        self.run_screen((61, lambda: None))  # nothing needs you
        self.permission()
        self.deliver.return_value = {"delivery": "left in its mailbox: a dialog is open"}
        self.run_screen("a", (30, lambda: None), (31, lambda: None))

    def test_changed_since_drawn(self):
        item = self.permission("x" * 1500, category="judge", rule="judge:unreviewed-code", reviewHashes={"a": "1"})
        seen = []
        term = self.run_screen(
            " ", lambda: queue._update(self.cfg, item["id"], lambda i: i.update(reviewHashes={"a": "2"})), "a",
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

        def resize_before_a(quiet=0):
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
        with sessions.registry(self.cfg) as reg:
            reg[0]["name"] = "fix\x1b login"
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
        self.assertEqual(argv[7:10], [";", "run-shell", "-C"])
        self.assertIn("display-popup", argv[-1])
        self.assertIn("/bin/orch request --client", argv[-1])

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


# request_screen.run on this terminal, for the session with this key, with nothing to wake
SCREEN = """import sys, time
sys.path.insert(0, sys.argv[1])
from orchagent import config, launcher, request_screen, tmux_sessions
tmux_sessions.deliver = lambda *a, **kw: {"delivery": "already delivered"}
cfg = config.load()
request_screen.GUARD_SECONDS, request_screen.QUIET_SECONDS = map(float, sys.argv[3:])
with request_screen.terminal() as term:
    request_screen.run(cfg, launcher.find(cfg, sys.argv[2]), term)
    time.sleep(30)
"""
KITTY = shutil.which("kitty")
# the rows of Kitty's screen after it received `given`
KITTY_SCREEN = """
screen, data = Screen(None, 30, 100, 0, 10, 20), memoryview(given.encode())
while data:
    size = screen.test_commit_write_buffer(data, screen.test_create_write_buffer())
    data = data[size:]
    screen.test_parse_written_data(None)
result = [str(screen.line(i)).rstrip() for i in range(30)]
"""


def in_kitty(code, given):
    """Run `code`, which turns `given` into `result`, in Kitty's Python with its Screen: no window, no user config."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "data.json")
        with open(path, "w") as fh:
            json.dump(given, fh)
        code = (f"import json\nfrom kitty.fast_data_types import Screen\ngiven = json.load(open({path!r}))\n{code}\n"
                f"json.dump(result, open({path!r}, 'w'))\n")
        subprocess.run([KITTY, "+runpy", code], check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                       env={**os.environ, "KITTY_CONFIG_DIRECTORY": tmp})
        with open(path) as fh:
            return json.load(fh)


@unittest.skipUnless(KITTY, "kitty not installed")
class KittyTest(unittest.TestCase):
    def test_drawn_characters_keep_their_cells_in_kitty(self):
        chars = [(c, w) for c in map(chr, range(0x20, 0x110000)) if (w := request_screen.char_width(c, prose=True))]
        chars += [("⏎", 1), ("↪", 1)]
        self.assertGreater(len(chars), 100000)
        bad = in_kitty("""
screen, result = Screen(None, 3, 80, 0, 10, 20), []
for char, width in given:
    for text, columns in ((char, width), ("a" + char + "b", 2 + width), (";" + char * 30 + ">", 2 + 30 * width)):
        screen.reset()
        screen.draw(text)
        if screen.cursor.x != columns or str(screen.line(0)).rstrip() != text.rstrip():
            result.append(f"{ord(char):x}")
            break
""", chars)
        self.assertEqual(bad, [])


REAL = (request_screen.GUARD_SECONDS, request_screen.QUIET_SECONDS)
SHORT = (0.1, 0.1)  # for cases that are not about these times


class TooSlow(Exception):
    """The machine was too busy for a case to press its keys at the times it is about."""


def concurrently(case):
    """The cases mostly wait, so LiveTest runs them all at once; the test then reports its own one."""
    def test(self):
        self.running[case.__name__].result(100)
    test.case = case
    return test


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class LiveTest(unittest.TestCase):
    """The screen on real terminals and in real time: by itself on a pty, and in one tmux server with clients. Each
    case has sessions of its own."""

    @classmethod
    def setUpClass(cls):
        t = TempConfig()
        cls.cfg = t.__enter__().cfg
        cls.addClassCleanup(t.__exit__)
        cls.dir = t.root
        for p in (mock.patch.dict(os.environ, {"ORCH_TMUX_SOCKET": SOCKET}),
                  # new_session's scope isn't what is tested here, and the server must die with the tests
                  mock.patch.object(tmuxctl, "_scope_prefix", return_value=(None, "test")),
                  mock.patch.object(tmuxctl.log, "warning")):
            p.start()
            cls.addClassCleanup(p.stop)
        cls.addClassCleanup(test_tmuxctl.TmuxTest.kill_server, cls)
        tmuxctl.new_session("orch-first", str(cls.dir), ["sleep", "100"], {})  # starts the server
        cases = {t.case.__name__: t.case for t in vars(cls).values() if hasattr(t, "case")}
        pool = ThreadPoolExecutor(len(cases))
        cls.addClassCleanup(pool.shutdown)
        cls.running = {name: pool.submit(cls.run_case, name, case) for name, case in cases.items()}

    @classmethod
    def run_case(cls, name, case):
        for attempt in range(5):
            self = cls(name)
            self.prefix = f"{name.removeprefix('test_')[:20]}{attempt}"
            try:
                return case(self)
            except TooSlow:
                pass
            finally:
                self.doCleanups()
        raise AssertionError("the machine is too busy for this case")

    def session(self, n, *commands):
        """Register session `n` of this case, with an open request for each command."""
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": self.key(n), "kind": "tmux", "tmux": self.key(n), "sessionId": self.key(n), "name": n,
                        "project": "demo-app", "cwd": str(self.dir), "status": "active"})
        return [queue.create(self.cfg, "permission", self.key(n), "demo-app", tool="Bash", category="floor",
                             rule="floor:push", input={"command": c}) for c in commands]

    def tmux_session(self, n, *commands):
        items = self.session(n, *commands)
        tmuxctl.new_session(self.key(n), str(self.dir), ["sleep", "100"], {})
        return items

    def key(self, n):
        return f"{self.prefix}-{n}"

    def screen(self, times, n="a"):
        return [sys.executable, "-c", SCREEN, str(tmuxctl.PLUGIN_ROOT / "lib"), self.key(n), *map(str, times)]

    def terminal(self, argv, rows=24, columns=80):
        """Run argv in a terminal: (its fd, a function returning all it was sent so far)."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
        child = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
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
        return master, lambda: b"".join(got).decode(errors="replace")

    def open(self, times):
        """This case's session "a" on the screen, once it takes keys."""
        fd, shown = self.terminal(self.screen(times))
        self.wait(lambda: "later" in shown())
        time.sleep(times[0] + 0.15)
        return fd, shown

    def client(self, n, *options):
        """`orch attach` in a terminal."""
        out = self.terminal([sys.executable, str(ORCH), "attach", self.key(n), *options], 30, 100)
        self.wait(lambda: tmuxctl.attached(self.key(n)))
        return out

    def wait(self, condition):
        return wait_for(condition, 30)

    def get(self, item):
        return queue.get(self.cfg, item["id"])

    def status(self, item):
        return self.get(item)["status"]

    def press_until_decided(self, fd, item, key=b"a"):
        """The key does work when pressed by itself, so what was ignored before was ignored for a reason."""
        for _ in range(20):
            os.write(fd, key)
            time.sleep(0.45)
            if self.status(item) == "decided":
                return
        self.fail("the key never counted")

    # ------------------------------------------------ on a pty

    @concurrently
    def test_first_second_of_the_last_page_ignored(self):
        item, = self.session("a", "x" * 1500)
        fd, shown = self.open(REAL)
        turned = time.monotonic()
        os.write(fd, b" ")
        self.wait(lambda: "page 2 of 2" in shown())
        time.sleep(0.5)
        os.write(fd, b"a")
        if time.monotonic() - turned > 0.95:
            raise TooSlow
        time.sleep(0.6)
        self.assertEqual(self.status(item), "pending")
        self.press_until_decided(fd, item)

    @concurrently
    def test_held_key_does_not_reach_the_next_item(self):
        first, second = self.session("a", "first", "second")
        fd, shown = self.open(REAL)
        os.write(fd, b"a")
        self.wait(lambda: "2 of 2" in shown())
        last = time.monotonic()
        fast = last + REAL[0] + 0.4  # well past the first second of the second item
        while last < fast + 0.5:  # as a keyboard repeats: 33 a second, then 10, slower than keys are read together
            os.write(fd, b"a")
            time.sleep(0.03 if last < fast else 0.1)
            if time.monotonic() - last > REAL[1] - 0.1:
                raise TooSlow  # a gap that long is a released key
            last = time.monotonic()
        self.assertEqual((self.status(first), self.status(second)), ("decided", "pending"))
        time.sleep(0.4)
        self.assertEqual(self.status(second), "pending")
        self.press_until_decided(fd, second)  # released, and pressed again

    @concurrently
    def test_pasted_text_is_no_key(self):
        item, = self.session("a", "git push")
        fd, _ = self.open(SHORT)
        for pasted in (b"\x1b[200~a\x1b[201~", b"aaa", b"x" * 4095 + b"a", b"\x1b[1;2a", b"\x1ba"):
            os.write(fd, pasted)
            time.sleep(0.25)
            self.assertEqual(self.status(item), "pending", pasted[:20])
        os.write(fd, b"\x1b[200~")  # in pieces
        for piece in (b"a", b"a\x1b[20", b"1~"):
            time.sleep(0.2)
            os.write(fd, piece)
        time.sleep(0.25)
        self.assertEqual(self.status(item), "pending")
        self.press_until_decided(fd, item)

    @concurrently
    def test_pasted_newline_does_not_submit_a_reason(self):
        item, = self.session("a", "git push")
        fd, shown = self.open(SHORT)
        os.write(fd, b"d")
        self.wait(lambda: "Reason" in shown())
        for piece, then in ((b"\x1b[200~use\na P\x1b[31mR\r\x1b[201~", "use a P[31mR "), (b"one\rtwo", "one two"),
                            (b"\x7f", "one tw"), (b"\x1b[D", ""), ("é".encode(), "one twé")):
            os.write(fd, piece)
            self.wait(lambda: shown().split("Reason")[-1].endswith(then))
            time.sleep(0.05)
        self.assertEqual(self.status(item), "pending")
        self.assertNotIn("\x1b[31m", shown())
        os.write(fd, b"\r")
        self.wait(lambda: self.status(item) == "decided")
        self.assertEqual(self.get(item)["decision"]["reason"], "use a P[31mR one twé")

    @concurrently
    def test_reason_can_be_cancelled(self):
        item, = self.session("a", "git push")
        fd, shown = self.open(SHORT)
        for cancel in (b"\x1b", b"\x03"):
            prompts, frames = shown().count("Reason"), shown().count(CLEAR)
            os.write(fd, b"d")
            self.wait(lambda: shown().count("Reason") > prompts)
            os.write(fd, b"no")
            self.wait(lambda: shown().endswith("no"))
            time.sleep(0.05)
            os.write(fd, cancel)
            self.wait(lambda: shown().count(CLEAR) > frames)  # back at the item
            time.sleep(0.4)
        self.assertEqual(self.status(item), "pending")

    # ------------------------------------------------ in tmux

    @concurrently
    def test_attach_with_the_request_on_top(self):
        other, = self.tmux_session("b", "push-from-b")
        item, = self.tmux_session("a", "push-from-a")
        os.write(self.client("b")[0], b"x")
        fd, shown = self.client("a", "--request")
        self.wait(lambda: "push-from-a" in shown() and "approve once" in shown())
        self.assertNotIn("push-from-b", shown())
        time.sleep(1.1)
        self.press_until_decided(fd, item)
        self.assertEqual(self.get(item)["decision"]["by"], "user")
        self.assertEqual(self.status(other), "pending")

    @concurrently
    def test_f8_finds_the_session_it_was_pressed_in(self):
        items = {n: self.tmux_session(n, *[f"push-from-{n}"] * (n != "c")) for n in "abc"}
        clients = {n: self.client(n) for n in "abc"}  # c was attached last
        for n in "ab":
            self.assertNotIn("push-from", clients[n][1]())
            os.write(clients[n][0], b"\x1b[19~")
            self.wait(lambda: f"push-from-{n}" in clients[n][1]() and "deny with reason" in clients[n][1]())
        self.assertNotIn("push-from-b", clients["a"][1]())
        fd, shown = clients["a"]
        time.sleep(1.1)
        os.write(fd, b"d")
        self.wait(lambda: "Reason" in shown())
        os.write(fd, "not é yet".encode())
        self.wait(lambda: "yet" in shown())
        time.sleep(0.05)
        os.write(fd, b"\r")
        self.wait(lambda: self.status(items["a"][0]) == "decided")
        self.assertEqual(self.get(items["a"][0])["decision"]["reason"], "not é yet")
        self.assertEqual(self.status(items["b"][0]), "pending")
        os.write(clients["c"][0], b"\x1b[19~")
        self.wait(lambda: "Nothing needs you" in clients["c"][1]())

    @concurrently
    def test_drawn_characters_have_the_width_tmux_gives_them(self):
        out, probe = self.dir / "widths", self.dir / "probe.py"
        probe.write_text(f"""import os, re, sys, tty
sys.path.insert(0, {str(tmuxctl.PLUGIN_ROOT / "lib")!r})
from orchagent import request_screen as r
tty.setraw(0)
chars = [(c, r.char_width(c, prose=True)) for c in map(chr, range(0x20, 0x110000))]
chars = [(c, width) for c, width in chars if width] + [("\\u23ce", 1), ("\\u21aa", 1)]  # the screen's own
bad = []
for i in range(0, len(chars), 200):
    part = chars[i:i + 200]  # each after a letter and after itself, in case it joins
    os.write(1, "".join(f"\\r\\x1b[Ka{{c}}{{c}}\\x1b[6n" for c, _ in part).encode())
    got = b""
    while got.count(b"R") < len(part):
        got += os.read(0, 65536)
    columns = [int(x) - 1 for x in re.findall(rb";(\\d+)R", got)]
    bad += [f"{{ord(c):x}}" for (c, width), x in zip(part, columns) if x != 1 + 2 * width]
with open({str(out) + "~"!r}, "w") as fh:
    fh.write(f"{{len(chars)}} {{' '.join(bad)}}")
os.rename({str(out) + "~"!r}, {str(out)!r})
""")
        tmuxctl.new_session(self.key("a"), str(self.dir), [sys.executable, str(probe)], {})
        wait_for(out.exists, 60)
        count, *bad = out.read_text().split()
        self.assertGreater(int(count), 100000)
        self.assertEqual(bad, [])

    @concurrently
    def test_command_characters_cannot_be_hidden_or_joined(self):
        """In tmux's pane, and in Kitty's own screen fed with what tmux sends it."""
        for n, command in (("a", "echo cleaning " + "\u0d4e" * 24 + "; rm -rf x " + "\u0d4e" * 24 + "> y"),
                           ("b", "echo \u02baa; rm x; \u02ba")):
            self.session(n, command)
            tmuxctl.new_session(self.key(n), str(self.dir), self.screen(SHORT, n), {})
            _, sent = self.client(n)
            pane = self.wait(lambda: "later" in (t := tmuxctl.pane_text(self.key(n))) and t.rstrip().split("\n"))
            shown = flat(pane)
            self.assertIn(command.replace("\u0d4e", "\\u0d4e").replace("\u02ba", "\\u02ba"), shown)
            if KITTY:
                self.wait(lambda: "later" in sent())
                time.sleep(0.2)
                self.assertEqual(in_kitty(KITTY_SCREEN, sent())[:len(pane)], pane)

    @concurrently
    def test_wide_symbols_cannot_push_the_command_off(self):
        self.session("a", "DANGEROUS-PART; echo " + "\u270c" * 900)
        tmuxctl.new_session(self.key("a"), str(self.dir), self.screen(SHORT), {})  # 80x24
        text = ""
        for page in range(1, 12):
            text = self.wait(lambda: "later" in (t := tmuxctl.pane_text(self.key("a"))) and t != text and t)
            rows = text.split("\n")
            self.assertTrue(rows[0].strip().strip("\u270c"), text)  # the page's first row is still there
            if page == 1:
                self.assertIn("needs your approval", rows[0])
                self.assertIn("DANGEROUS-PART", rows[2])
            if "[a] approve once" in text:
                break
            time.sleep(0.3)
            tmuxctl.tmux("send-keys", "-t", f"={self.key('a')}:", "Space")
        else:
            self.fail("no last page")

    @concurrently
    def test_paste_into_the_popup_is_no_key(self):
        item, = self.tmux_session("a", "git push")
        fd, shown = self.client("a", "--request")
        self.wait(lambda: "approve once" in shown())
        time.sleep(1.2)
        for pasted in (b"\x1b[200~a\x1b[201~", b"\x1b[200~aaa\x1b[201~", b"aaa"):
            os.write(fd, pasted)
            time.sleep(0.45)
            self.assertEqual(self.status(item), "pending", pasted)
        self.press_until_decided(fd, item)

    @concurrently
    def test_popup_belongs_to_its_client_not_the_last_used_session(self):
        for n in "ab":
            self.tmux_session(n, f"push-from-{n}")
        clients = {n: self.client(n) for n in "ab"}
        tty = tmuxctl.tmux("list-clients", "-t", f"={self.key('a')}", "-F", "#{client_tty}")[1].strip()
        os.write(clients["b"][0], b"x")  # b is used after a
        self.wait(lambda: "x" in tmuxctl.pane_text(self.key("b")))
        popup = subprocess.Popen(tmuxctl._command(["display-popup", "-c", tty, "-t", f"={self.key('a')}:", "-w", "90%",
                                                   "-E", f"'{ORCH}' request"]),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(popup.wait)
        self.addCleanup(popup.kill)
        self.wait(lambda: "approve once" in clients["a"][1]())
        self.assertIn("push-from-a", clients["a"][1]())

    # ------------------------------------------------ is the user looking?

    def seen(self, n="a"):
        """(attached, looking, popup open)"""
        p = tmuxctl.presence(self.key(n))
        return p.attached, p.focused, p.popup

    def expect(self, *seen):
        self.wait(lambda: self.seen() == seen)

    def popup(self):
        """An open request that orchAgent's own tab shows, and that nobody has touched."""
        self.tmux_session("a", "push-from-a")
        fd, shown = self.client("a", "--request")
        self.wait(lambda: "approve once" in shown())
        self.expect(True, False, True)
        return fd, shown

    @concurrently
    def test_untouched_popup_in_a_background_tab(self):
        self.popup()
        time.sleep(1.2)
        self.assertEqual(self.seen(), (True, False, True))

    @concurrently
    def test_focus_reaches_the_session_through_the_popup(self):
        fd, _ = self.popup()
        os.write(fd, b"\x1b[I")
        self.expect(True, True, True)
        os.write(fd, b"\x1b[O")  # to another tab, with the popup left open
        self.expect(True, False, True)
        os.write(fd, b"\x1b[I")
        self.expect(True, True, True)
        time.sleep(1.2)  # keys count from then on
        os.write(fd, b"q")
        self.expect(True, True, False)  # and no key was pressed since

    @concurrently
    def test_typing_in_the_popup_is_looking(self):
        """Attached by hand: the terminal had the focus all along, so no focus event comes."""
        fd, shown = self.popup()
        time.sleep(1.1)
        os.write(fd, b"d")
        self.wait(lambda: "Reason" in shown())
        self.expect(True, True, True)
        os.write(fd, b"\x03")  # back at the item
        time.sleep(1.5)
        os.write(fd, b"q")
        self.expect(True, True, False)

    @concurrently
    def test_mail_goes_out_after_it_is_settled_elsewhere(self):
        item, = self.tmux_session("a", "push-from-a")
        _, shown = self.client("a", "--request")
        self.wait(lambda: "approve once" in shown())
        self.expect(True, False, True)
        cli.apply_decision(self.cfg, item["id"], "deny", "once", "master", "no")
        settled = time.monotonic()
        self.wait(lambda: "was denied by orchAgent" in shown())
        self.expect(True, False, False)
        self.assertLess(time.monotonic() - settled, 15)

    @concurrently
    def test_typing_on_does_not_close_the_message(self):
        item, _ = self.session("a", "git push", "git fetch")
        fd, shown = self.open(SHORT)
        os.write(fd, b"d")
        self.wait(lambda: "Reason" in shown())
        os.write(fd, b"use a P")
        self.wait(lambda: shown().endswith("use a P"))
        cli.apply_decision(self.cfg, item["id"], "allow", "once", "user", "")
        self.wait(lambda: "Not sent: use a P" in shown())
        for _ in range(8):  # slower than a held key
            last = time.monotonic()
            time.sleep(0.4)
            os.write(fd, b"R")
            if time.monotonic() - last > 0.9:
                raise TooSlow
        time.sleep(1.2)
        self.assertNotIn("git fetch", shown())
        os.write(fd, b"x")
        self.wait(lambda: "git fetch" in shown())

    @concurrently
    def test_f8_over_a_session_in_use(self):
        self.tmux_session("a", "push-from-a")
        fd, shown = self.client("a")
        other, _ = self.client("a")
        time.sleep(1.1)
        os.write(fd, b"x")
        self.expect(True, True, False)
        os.write(fd, b"\x1b[19~")
        self.wait(lambda: "approve once" in shown())
        self.expect(True, True, True)
        os.write(fd, b"\x1b[O")
        self.expect(True, False, True)  # the other client was never looked at
        os.write(other, b"\x1b[I")
        self.expect(True, True, True)

    @concurrently
    def test_a_new_client_does_not_inherit_the_focus(self):
        self.tmux_session("a")
        fd, _ = self.client("a")
        os.write(fd, b"\x1b[I")
        self.expect(True, True, False)
        name = tmuxctl.tmux("list-clients", "-t", f"={self.key('a')}", "-F", "#{client_name}")[1].strip()
        self.assertIn(f"@looked-{name} ", tmuxctl.tmux("show-options", "-s")[1])
        tmuxctl.tmux("detach-client", "-t", name)
        self.wait(lambda: f"@looked-{name} " not in tmuxctl.tmux("show-options", "-s")[1])  # names are used again

    @concurrently
    def test_a_killed_request_screen_is_no_popup(self):
        self.tmux_session("a")
        dead = subprocess.Popen(["true"])
        started = sessions.process_started(dead.pid)
        dead.wait()
        for pid, start, popup in ((dead.pid, started or 1, False), (os.getpid(), 1, False),
                                  (os.getpid(), sessions.process_started(os.getpid()), True)):
            tmuxctl.tmux("set-option", "-t", f"={self.key('a')}:", f"@request-{pid}", str(start))
            self.assertEqual(self.seen(), (False, False, popup))

    def test_current_session_needs_this_server(self):
        for value in ("", "/tmp/tmux-0/default,1,0"):  # none, and another server's session 0
            with mock.patch.dict(os.environ, {"TMUX": value}):
                self.assertIsNone(tmuxctl.current_session())


if __name__ == "__main__":
    unittest.main()
