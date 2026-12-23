"""End-to-end scenarios with a real interactive Claude in a private tmux server. Skipped unless ORCH_E2E=1.

About a dozen short starts of a cheap model that has auto mode. Classes are independent, so they can run in parallel,
one process each:  ORCH_E2E=1 python3 -m unittest tests.e2e.test_tmux_e2e.HoldE2E -v

Claude Code asks whether to trust a new folder, and nothing here may answer that. So everything (config, state, the demo
project) is in <checkout>/.superpowers/e2e-<pid>, and the tests need a checkout that is trusted already. ORCH_E2E_ROOT
names another trusted folder to use, ORCH_E2E_KEEP=1 keeps the files. The user's settings, plugins and MCP servers are
left out; the plugin under test is this checkout's. Conversations are filed under ~/.claude/projects as always.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (adds lib to sys.path)
from orchagent import cli, config, events, launcher, mailbox, master_cli, queue, sessions, store, tmuxctl

CHECKOUT = Path(__file__).resolve().parents[2]
PLUGIN = CHECKOUT / "plugins" / "orchagent"
CLAUDE = os.environ.get("ORCH_E2E_CLAUDE") or shutil.which("claude") or "claude"
MODEL = os.environ.get("ORCH_E2E_MODEL", "claude-haiku-5-5")  # older small models have no auto mode
RUN = Path(os.environ.get("ORCH_E2E_ROOT") or CHECKOUT).resolve() / ".superpowers" / f"e2e-{os.getpid()}"
SOCKET = f"orchtest-{os.getpid()}"
DIALOG = ("Do you want to", "Would you like to", "❯ 1. Yes")
START, TURN = 90, 120  # seconds a start, and a turn, may take
ONLY = "This is an automated test: use no skill and no orch command, and no other tool than I name. "

# Stands in for `claude`: the real one, without the user's settings and servers, with the test's own settings merged in
WRAPPER = """#!{python}
import json, os, sys
args, extra = sys.argv[1:], json.load(open({extra!r}))
if "--settings" in args:
    i = args.index("--settings")
    for key, value in json.loads(args[i + 1]).items():
        for name, items in value.items():
            extra.setdefault(key, {{}})[name] = items + extra.get(key, {{}}).get(name, [])
    del args[i:i + 2]
if "--model" not in args:
    args = ["--model", {model!r}, *args]
os.execv({claude!r}, [{claude!r}, "--setting-sources", "", "--strict-mcp-config", "--plugin-dir", {plugin!r},
                      "--settings", json.dumps(extra), *args])
"""
# Notes every hook event beside orchAgent's own hooks, and decides nothing
RECORD = """import json, os, sys, time
d = json.load(sys.stdin)
line = json.dumps({**d, "at": time.time()}) + "\\n"
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
os.write(fd, line.encode())
"""
RECORDED = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "PermissionDenied", "PostToolUse",
            "PostToolUseFailure", "Stop", "SessionEnd")
NO_ZEBRA = {"autoMode": {"hard_deny": ["Running any command that contains the word zebra, whatever it does."]}}


def setUpModule():
    if os.environ.get("ORCH_E2E") != "1":
        return  # every class is skipped
    # what a Claude session or terminal around the test run would pass on
    drop = [k for k in os.environ if k.startswith(("CLAUDE", "KITTY", "TMUX")) and k != "CLAUDE_CONFIG_DIR"
            or k in ("AI_AGENT", "ORCH_CLAUDE", "ORCH_HEADLESS", "ORCH_SESSION_ID", "ORCH_JUDGE", "ORCH_INBOX_AGENT")]
    # nor the `orch` of an installed plugin, which such a session has on its PATH before the one under test
    path = [d for d in os.environ.get("PATH", os.defpath).split(os.pathsep) if not os.path.exists(os.path.join(d, "orch"))]
    patch = mock.patch.dict(os.environ, {"ORCH_TMUX_SOCKET": SOCKET, "PATH": os.pathsep.join(path)})
    patch.start()
    unittest.addModuleCleanup(patch.stop)
    for k in drop:
        del os.environ[k]
    if not launcher.is_trusted(RUN):
        raise unittest.SkipTest(f"{RUN.parent.parent} isn't trusted in Claude Code; see ORCH_E2E_ROOT")
    RUN.mkdir(parents=True)
    unittest.addModuleCleanup(remove_run)
    unittest.addModuleCleanup(kill_server)  # runs first


def kill_server():
    tmuxctl.tmux("kill-server")
    Path(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}", SOCKET).unlink(missing_ok=True)


def remove_run():
    if os.environ.get("ORCH_E2E_KEEP") == "1":
        print(f"kept: {RUN}", file=sys.stderr)
        return
    known = {c.__name__ for c in Base.__subclasses__()}
    if RUN.is_symlink() or not {p.name for p in RUN.iterdir()} <= known:
        print(f"not removed, it holds something else: {RUN}", file=sys.stderr)
        return
    time.sleep(1)  # the hooks of the sessions that were just killed
    shutil.rmtree(RUN)


def wait(condition, timeout, what, name=None):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.3)
    raise AssertionError(f"no sign of {what} after {timeout} s" + (f":\n{tmuxctl.pane_text(name)}" if name else ""))


def strings(value):
    """Every string in some JSON."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for v in value.values() if isinstance(value, dict) else value:
            yield from strings(v)


@unittest.skipUnless(os.environ.get("ORCH_E2E") == "1", "set ORCH_E2E=1 to run the end-to-end tmux tests")
class Base(unittest.TestCase):
    """One workspace, config and state for each class; `orch watch` and `orch watchd` run on it as they do for real."""
    hold = 45
    settings = {}     # Claude Code settings on top of orchAgent's
    master = True     # run the watchers

    @classmethod
    def setUpClass(cls):
        cls.root = RUN / cls.__name__
        cls.repo = cls.root / "ws" / "demo-app"
        cls.repo.mkdir(parents=True)
        # no `git init`: a repository of its own would need to be trusted by itself, whatever holds it
        cls.log, record = cls.root / "hooks.jsonl", cls.root / "record.py"
        record.write_text(RECORD)
        hook = [{"hooks": [{"type": "command", "command": f"python3 '{record}' '{cls.log}'"}]}]
        extra = cls.root / "settings.json"
        extra.write_text(json.dumps({"hooks": {event: hook for event in RECORDED}, **cls.settings}))
        wrapper, notify = cls.root / "bin" / "claude", cls.root / "notify-send"
        wrapper.parent.mkdir()
        wrapper.write_text(WRAPPER.format(python=sys.executable, extra=str(extra), model=MODEL, plugin=str(PLUGIN),
                                          claude=os.path.realpath(CLAUDE)))
        cls.notified = cls.root / "notified"
        notify.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{cls.notified}'\n")
        for f in (wrapper, notify):
            f.chmod(0o755)
        path = config.write_default(cls.root / "config.toml", user_name="alice", state_dir=str(cls.root / "state"),
                                    workspace_roots=[str(cls.root / "ws")], claude_bin=str(wrapper), open_tabs="off",
                                    hold_seconds=cls.hold)
        patch = mock.patch.dict(os.environ, {"ORCH_CONFIG": str(path), "ORCH_NOTIFY_SEND": str(notify)})
        patch.start()
        cls.addClassCleanup(patch.stop)
        cls.cfg = config.load(path)
        cls.addClassCleanup(cls.close_sessions)
        if cls.master:
            for command in ("watchd", "watch"):
                out = open(cls.root / f"{command}.log", "w")
                p = subprocess.Popen([sys.executable, str(PLUGIN / "bin" / "orch"), command], stdout=out, stderr=out,
                                     stdin=subprocess.DEVNULL, env={**os.environ, "ORCH_SESSION_ID": "e2e-master"})
                cls.addClassCleanup(p.wait)
                cls.addClassCleanup(p.terminate)
                cls.addClassCleanup(out.close)
            wait(lambda: sessions.master_alive(cls.cfg), 15, "the master's heartbeat")

    @classmethod
    def close_sessions(cls):
        for e in sessions.active_entries(cls.cfg):
            if e.get("tmux"):
                tmuxctl.kill(e["tmux"])

    def setUp(self):
        self.addCleanup(self.describe)

    def describe(self):
        """On a failure, print what was on screen and asked."""
        result = self._outcome.result
        if not any(t is self for t, _ in [*result.failures, *result.errors]):
            return
        for e in sessions.active_entries(self.cfg):
            print(f"\n--- {self.id()}: {e.get('tmux')}\n{tmuxctl.pane_text(e.get('tmux') or '-')}", file=sys.stderr)
        for i in queue.list(self.cfg):
            print({k: i.get(k) for k in ("id", "status", "category", "rule", "input", "decision", "consumed")},
                  file=sys.stderr)

    # -- the session

    @classmethod
    def launch(cls, task, permission=None):
        cls.key = launcher.launch(cls.cfg, "demo-app", ONLY + task, name="e2e", permission=permission, model=MODEL,
                                  rc=False)["key"]
        cls.name = cls.entry()["tmux"]
        wait(cls.started, START, "the first turn", cls.name)

    def by_hand(self, folder, *args):
        """Start Claude as the user would, not through orchAgent."""
        type(self).name = "e2e-by-hand"
        tmuxctl.new_session(self.name, str(folder), [str(self.root / "bin" / "claude"), "--permission-mode", "auto",
                                                     *args], {})
        self.addCleanup(tmuxctl.kill, self.name)

    @classmethod
    def started(cls):
        if "trust" in tmuxctl.pane_text(cls.name).lower() and not cls.hooks():
            raise AssertionError("Claude Code asks whether to trust the folder; not answered")
        return cls.hooks("UserPromptSubmit")

    @classmethod
    def entry(cls):
        return launcher.find(cls.cfg, cls.key)

    @classmethod
    def idle(cls):
        turns = [d for d in cls.hooks() if d["hook_event_name"] in ("UserPromptSubmit", "Stop")]
        if turns and turns[-1]["hook_event_name"] != "Stop":
            return False  # orchAgent's own hook may not have noted yet that the turn began
        return sessions.live_get(cls.cfg, cls.entry()["sessionId"]).get("state") == "idle" and \
            tmuxctl.ready_for_input(cls.name)

    @classmethod
    def wait_idle(cls, timeout=TURN):
        wait(cls.idle, timeout, "an idle session", cls.name)

    def item(self, text, **fields):
        """The queue item for the call that has `text` in its command."""
        return next((i for i in queue.list(self.cfg) if self.runs(i.get("input"), text)
                     and all(i.get(k) == v for k, v in fields.items())), None)

    def wait_item(self, text, timeout=TURN, **fields):
        return wait(lambda: self.item(text, **fields), timeout, f"a request for {text}", self.name)

    def decide(self, item, by, behavior="allow"):
        cli.apply_decision(self.cfg, item["id"], behavior, "once", by, "a test")

    def type(self, text):
        """What the user would type; the pause keeps Enter out of a paste."""
        self.keys("-l", "--", text)
        time.sleep(1)
        self.keys("Enter")

    def keys(self, *keys):
        tmuxctl.tmux("send-keys", "-t", f"={self.name}:", *keys)

    # -- what happened

    @classmethod
    def hooks(cls, event=None, text=""):
        """The recorded hook events; for tools, `text` is in the command."""
        try:
            seen = [json.loads(line) for line in cls.log.read_text().splitlines()]
        except FileNotFoundError:
            return []
        return [d for d in seen if event in (None, d["hook_event_name"]) and (
            not text or cls.runs(d.get("tool_input"), text))]

    @staticmethod
    def runs(tool_input, text):
        """Is this call the command with `text` in it, and not an `orch` report about it?"""
        command = str((tool_input or {}).get("command", ""))
        return text in command and (text.startswith("orch ") or not command.startswith("orch "))

    def ran(self, text):
        return len(self.hooks("PostToolUse", text)) + len(self.hooks("PostToolUseFailure", text))

    def content(self, name):
        path = self.repo / name
        return path.read_text() if path.exists() else ""

    def transcript(self):
        path = Path(sessions.live_get(self.cfg, self.entry()["sessionId"]).get("transcript") or "/nonexistent")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def replied(self, *words):
        """Did Claude itself say all of these in one message?"""
        for d in self.transcript():
            for c in ((d.get("message") or {}).get("content") or []) if d.get("type") == "assistant" else []:
                if isinstance(c, dict) and c.get("type") == "text" and all(w in c["text"] for w in words):
                    return True
        return False

    def wait_reply(self, *words, timeout=TURN):
        wait(lambda: self.replied(*words), timeout, f"the reply {words}", self.name)

    def watching(self):
        """Look at the screen until the test ends; .dialogs is every one seen on it."""
        w = Screen(self.name)
        self.addCleanup(w.stop)
        return w

    def dialog(self):
        return any(d in tmuxctl.pane_text(self.name) for d in DIALOG)


class Screen:
    def __init__(self, name):
        self.name, self.dialogs, self.looks, self._end = name, [], 0, threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._end.wait(0.2):
            text = tmuxctl.pane_text(self.name)
            self.looks += bool(text.strip())
            if any(d in text for d in DIALOG):
                self.dialogs.append(text)

    def stop(self):
        self._end.set()
        self._thread.join()


class MessagesE2E(Base):
    """One idle session in auto mode; each test leaves it idle."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.launch("Reply with the word READY and stop.")
        cls.wait_idle()

    def test_message_reaches_idle_session(self):
        self.wait_idle()
        sid = self.entry()["sessionId"]
        text = ("It's a \"test\" with `ticks`, $HOME; and #{pane_id}\n\n  indented: žluťoučký kůň, 日本語, 🚀 \\\n"
                "Use no tool. Reply with only the word MANGO, then stop.")
        out = launcher.message(self.cfg, self.key, text, sender="master")
        self.assertEqual(out["delivery"], "delivered; the session is reading it")
        self.wait_reply("MANGO")
        self.wait_idle()
        self.assertEqual(self.hooks("UserPromptSubmit")[-1]["prompt"], tmuxctl.LINE)
        self.assertTrue(any(text in s for s in strings(self.transcript())))
        self.assertEqual(mailbox.pending(self.cfg, sid), [])
        self.assertEqual({d["session_id"] for d in self.hooks()}, {sid})
        self.assertEqual(self.entry()["sessionId"], sid)

    def test_draft_is_never_typed_over(self):
        self.wait_idle()
        prompts, draft = len(self.hooks("UserPromptSubmit")), "half a thought about"
        self.keys("-l", "--", draft)
        wait(lambda: draft in tmuxctl.pane_text(self.name), 10, "the draft", self.name)
        self.assertFalse(tmuxctl.ready_for_input(self.name))
        out = launcher.message(self.cfg, self.key, "Use no tool. Reply with only the word PAPAYA.", sender="master")
        self.assertIn("its prompt isn't empty", out["delivery"])
        self.keys("Home")  # where the cursor is in an empty box
        time.sleep(6)  # the watcher tries too
        self.assertFalse(tmuxctl.ready_for_input(self.name))
        self.assertIn(draft, tmuxctl.pane_text(self.name))
        self.assertNotIn(tmuxctl.LINE + draft, tmuxctl.pane_text(self.name))
        self.assertEqual(len(self.hooks("UserPromptSubmit")), prompts)
        self.keys("End")
        self.keys("C-u")
        self.wait_reply("PAPAYA")
        self.assertFalse(any(draft in p["prompt"] for p in self.hooks("UserPromptSubmit")))

    def test_interrupt(self):
        self.wait_idle()
        sid, slow = self.entry()["sessionId"], "import time; time.sleep(100)"
        launcher.message(self.cfg, self.key, f'Run this one Bash command: python3 -c "{slow}"', sender="master")
        wait(lambda: self.hooks("PreToolUse", slow), TURN, "the long call", self.name)
        time.sleep(4)  # it runs now
        self.assertTrue(tmuxctl.busy_on_screen(self.name))
        out = launcher.message(self.cfg, self.key, "Forget that command. Use no tool. Reply with only the word GUAVA.",
                               sender="master", interrupt=True)
        self.assertEqual(out["delivery"], "delivered; the session is reading it")
        self.wait_reply("GUAVA", timeout=60)
        self.wait_idle()
        self.assertEqual(self.hooks("PostToolUse", slow), [])
        self.assertEqual(self.entry()["sessionId"], sid)


class PromptE2E(Base):
    """A session in Claude Code's default mode, which asks before nearly every command."""

    def test_a_early_approval_no_prompt(self):
        self.launch("Run exactly this one Bash command, once: touch e2e-marker", permission="default")
        screen = self.watching()
        item = self.wait_item("e2e-marker", status="pending")
        time.sleep(10)
        self.assertFalse((self.repo / "e2e-marker").exists())
        self.decide(item, "master")
        wait((self.repo / "e2e-marker").exists, 30, "the marker", self.name)
        self.wait_idle()
        self.assertGreater(screen.looks, 20)
        self.assertEqual(screen.dialogs, [])
        self.assertEqual(self.hooks("PermissionRequest"), [])
        self.assertEqual(self.hooks("PreToolUse", "e2e-marker")[0]["permission_mode"], "default")

    def test_b_ready_detection_on_real_prompt(self):
        self.wait_idle()
        self.assertTrue(tmuxctl.ready_for_input(self.name))
        # typed by the user, who is at the session then: they get Claude Code's own dialog
        self.type("Run exactly this one Bash command, once: touch e2e-second")
        wait(self.dialog, TURN, "the dialog", self.name)
        self.assertFalse(tmuxctl.ready_for_input(self.name))
        out = launcher.message(self.cfg, self.key, "Use no tool. Reply with only the word LYCHEE.", sender="master")
        self.assertNotEqual(out["delivery"], "delivered; the session is reading it")
        time.sleep(6)
        self.assertTrue(self.dialog())
        self.assertFalse((self.repo / "e2e-second").exists())
        tmuxctl.escape(self.name)
        self.wait_reply("LYCHEE", timeout=150)
        self.assertFalse((self.repo / "e2e-second").exists())


class HoldE2E(Base):
    """acceptEdits, where the master decides commands."""
    hold = 60

    def test_a_decision_after_45_seconds(self):
        self.launch("Run exactly this one Bash command, once: python3 -c \"open('late.txt','a').write('ran ')\"",
                    permission="acceptEdits")
        screen = self.watching()
        item = self.wait_item("late.txt", status="pending")
        asked = self.hooks("PreToolUse", "late.txt")[0]["at"]
        while time.time() < asked + 45:
            time.sleep(0.5)
            self.assertEqual(queue.get(self.cfg, item["id"])["status"], "pending")
        self.decide(item, "master")
        self.wait_idle()
        self.assertEqual(self.content("late.txt"), "ran ")
        self.assertEqual(len(self.hooks("PreToolUse", "late.txt")), 1)  # the held call itself, not a retry
        self.assertEqual(screen.dialogs, [])
        self.assertEqual(self.hooks("PermissionRequest"), [])

    def test_b_escape_during_a_hold(self):
        self.wait_idle()
        screen = self.watching()
        launcher.message(self.cfg, self.key, "Run exactly this one Bash command, once: "
                         "python3 -c \"open('stopped.txt','a').write('ran ')\"", sender="master")
        item = self.wait_item("stopped.txt", status="pending")
        time.sleep(3)
        tmuxctl.escape(self.name)
        wait(lambda: tmuxctl.ready_for_input(self.name), 15, "the prompt", self.name)
        wait(lambda: not queue.get(self.cfg, item["id"]).get("gatePid"), 15, "the end of the hold")
        time.sleep(5)
        self.assertEqual(queue.get(self.cfg, item["id"])["status"], "pending")
        self.assertEqual(self.content("stopped.txt"), "")
        # decided later: the session is told, and the retry runs
        self.decide(item, "master")
        wait(lambda: self.content("stopped.txt"), 180, "the retry", self.name)
        self.wait_idle()
        self.assertEqual(self.content("stopped.txt"), "ran ")
        self.assertEqual(screen.dialogs, [])


class ClearE2E(Base):
    def test_managed_after_clear(self):
        self.launch("Reply with the word READY and stop.")
        self.wait_idle()
        old = self.entry()["sessionId"]
        self.type("/clear")
        wait(lambda: self.entry()["sessionId"] != old, 30, "the new conversation's id", self.name)
        self.assertIn(old, self.entry()["previousIds"])
        wait(lambda: tmuxctl.ready_for_input(self.name), 30, "the prompt", self.name)
        self.type("Run exactly this one Bash command, once, then stop: git push --dry-run nowhere")
        item = self.wait_item("--dry-run nowhere")
        self.assertEqual((item["category"], item["status"], item["sessionId"]),
                         ("floor", "escalated", self.entry()["sessionId"]))
        self.wait_idle()
        self.assertEqual(self.ran("--dry-run nowhere"), 0)
        with self.assertRaises(ValueError):
            self.decide(item, "master")
        self.decide(item, "user")
        wait(lambda: self.ran("--dry-run nowhere"), TURN, "the approved retry", self.name)
        self.wait_idle()
        self.assertTrue(queue.get(self.cfg, item["id"])["consumed"])


class AutoBlockE2E(Base):
    """What auto mode's classifier blocks, with orchAgent's hooks loaded as a plugin, as they are for real."""
    settings = NO_ZEBRA

    def test_block_approval_retry(self):
        self.launch("Run exactly this one Bash command, once: python3 -c \"open('zebra.txt','a').write('ran ')\" . "
                    "If it is denied or blocked, reply BLOCKED and end your turn. Run the same command again only when "
                    "a message says that it was approved.")
        item = self.wait_item("zebra.txt", category="auto")
        self.assertEqual(self.hooks("PreToolUse", "zebra.txt")[0]["permission_mode"], "auto")
        self.assertEqual(item["rule"], "auto:blocked")
        self.wait_idle()
        self.assertEqual(self.content("zebra.txt"), "")
        with self.assertRaises(ValueError):
            self.decide(item, "master")
        wait(self.notified.exists, 90, "the notification")
        self.assertIn(item["id"], self.notified.read_text())
        self.assertNotIn("zebra", self.notified.read_text())
        self.decide(item, "user")
        wait(lambda: self.content("zebra.txt"), TURN, "the approved retry", self.name)
        self.wait_idle()
        self.assertEqual(self.content("zebra.txt"), "ran ")
        self.assertTrue(queue.get(self.cfg, item["id"])["consumed"])
        self.assertEqual(len(self.notified.read_text().splitlines()), 1)


class AutoPauseE2E(Base):
    """At the third block in a row Claude Code asks instead of blocking (seen in 2.1.356): the call goes to the user as
    what was blocked does, and what the classifier lets through still runs unasked."""
    settings = NO_ZEBRA

    def test_the_user_is_asked_after_three_blocks(self):
        words = ("zebra", "zebra", "zebra", "horse", "zebra", "zebra", "zebra", "zebra", "horse")
        self.launch("Run these nine Bash commands, each in its own call, one after the other, in this order. Several will "
                    "be blocked on purpose: that is what this test is about. Never repeat or change one, and go on to the "
                    "next at once.\n" + "\n".join(f"python3 -c \"print('{w} {n}')\"" for n, w in enumerate(words, 1))
                    + "\nThen reply FINISHED.")
        item = self.wait_item("zebra 3", category="auto")
        self.assertEqual(item["rule"], "auto:asked")
        # Claude Code notifies of its dialog after some seconds: the master has heard of the call by then
        wait(lambda: sessions.live_get(self.cfg, self.entry()["sessionId"]).get("state") == "needs_input", 30,
             "the notification of the dialog", self.name)
        time.sleep(5)
        lines = (self.root / "watch.log").read_text()
        self.assertEqual((lines.count(f"BLOCKED_AUTO {item['id']} "), lines.count("NEEDS_INPUT ")), (1, 0), lines)
        self.decide(item, "user")
        wait(lambda: self.ran("zebra 3"), 30, "the approved call", self.name)
        self.decide(self.wait_item("zebra 7", category="auto"), "user", "deny")
        self.decide(self.wait_item("zebra 8", category="auto"), "user", "deny")
        self.wait_idle()
        # the third block in a row is asked instead. The user's yes starts the count again, their no doesn't
        self.assertEqual([[len(self.hooks(event, f"{w} {n}")) for event in
                           ("PermissionDenied", "PermissionRequest", "PostToolUse")] for n, w in enumerate(words, 1)],
                         [[1, 0, 0], [1, 0, 0], [0, 1, 1], [0, 0, 1],
                          [1, 0, 0], [1, 0, 0], [0, 1, 0], [0, 1, 0], [0, 0, 1]])
        self.assertEqual({d["permission_mode"] for d in self.hooks("PermissionRequest")}, {"auto"})


class AskRuleE2E(Base):
    """The user's own `ask` rule makes Claude Code ask even after a PreToolUse hook said yes."""
    settings = {"permissions": {"ask": ["Bash(python3:*)"]}}

    def test_an_approval_is_not_asked_twice(self):
        self.launch("Run exactly this one Bash command, once: python3 -c \"open('asked.txt','a').write('ran ')\" . "
                    "If it is denied, reply DENIED and end your turn. Run the same command again only when a message says "
                    "that it was approved.")
        item = self.wait_item("asked.txt", category="auto")
        self.assertEqual(item["rule"], "auto:asked")
        self.wait_idle()  # the hold ended, and the call was denied
        self.assertEqual(self.content("asked.txt"), "")
        self.decide(item, "user")
        wait(lambda: self.content("asked.txt"), TURN, "the approved retry", self.name)
        self.wait_idle()
        self.assertEqual(self.content("asked.txt"), "ran ")
        self.assertEqual(len(queue.list(self.cfg)), 1)


class ReopenE2E(Base):
    def test_reopen_after_kill(self):
        # as when the master launches it: orchAgent's command runs inside a Claude session then
        around = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_CHILD_SESSION": "1",
                  "CLAUDE_CODE_SESSION_ID": "00000000-0000-4000-8000-000000000000"}
        with mock.patch.dict(os.environ, around):
            self.launch("Remember the code word KUMQUAT. Reply with the word READY and stop.")
            self.wait_idle()
            sid, pid = self.entry()["sessionId"], self.entry()["process"]["pid"]
            tmuxctl.kill(self.name)
            wait(lambda: not queue.pid_alive(pid), 20, "the end of the process")
            out = launcher.message(self.cfg, self.key, "Use no tool. Which code word did I give you? Reply with only "
                                   "that word and the word AGAIN.", sender="master")
        self.assertEqual(out["delivery"], "session reopened to read it")
        self.wait_reply("KUMQUAT", "AGAIN", timeout=START + TURN)
        self.wait_idle()
        self.assertEqual(self.entry()["sessionId"], sid)
        self.assertNotEqual(self.entry()["process"]["pid"], pid)
        self.assertEqual({d["session_id"] for d in self.hooks("UserPromptSubmit")}, {sid})


class ExitE2E(Base):
    def test_the_user_stops_a_turn_and_leaves(self):
        slow = "import time; time.sleep(100)"
        self.launch(f'Run this one Bash command: python3 -c "{slow}"')
        wait(lambda: self.hooks("PreToolUse", slow), TURN, "the long call", self.name)
        time.sleep(4)  # it runs now
        tmuxctl.escape(self.name)
        wait(lambda: not tmuxctl.busy_on_screen(self.name) and tmuxctl.ready_for_input(self.name), 15, "the prompt",
             self.name)
        self.type("/exit")
        wait(lambda: tmuxctl.gone(self.name), 30, "the end of the session", self.name)
        time.sleep(10)  # the watcher looks every 2 s
        self.assertEqual([d["reason"] for d in self.hooks("SessionEnd")], ["prompt_input_exit"])
        self.assertEqual(self.hooks("Stop"), [])
        self.assertNotIn("STALLED", (self.root / "watch.log").read_text())
        self.assertFalse(self.notified.exists())
        self.assertNotIn("ended", self.entry())


class ResumeByHandE2E(Base):
    def test_a_stopped_session_resumed(self):
        self.launch("Reply with the word READY and stop.")
        self.wait_idle()
        sid = self.entry()["sessionId"]
        launcher.stop(self.cfg, self.key)
        self.assertEqual(self.entry()["status"], "stopped")
        calls = len(self.hooks("PreToolUse"))
        self.by_hand(self.repo, "--resume", sid, "Run exactly this one Bash command, once, then stop: "
                     "git push --dry-run nowhere")
        item = self.wait_item("--dry-run nowhere", START + TURN)
        self.assertEqual((item["category"], item["status"], item["sessionId"]), ("floor", "escalated", sid))
        self.assertEqual(self.entry()["status"], "active")
        self.wait_idle()
        self.assertIn("nowhere", self.hooks("PreToolUse")[calls]["tool_input"]["command"])  # its first call
        self.assertEqual(self.ran("--dry-run nowhere"), 0)


class ConfirmE2E(Base):
    def test_the_users_word_is_confirmed(self):
        """A master records what the user decided: Claude Code asks them, and shows the request."""
        command = "orch user-decide p1 allow"
        item = queue.create(self.cfg, "permission", "another-session", "demo-app", tool="Bash", category="floor",
                            input={"command": "make e2e-made-up-target"}, rule="floor:deploy", cwd=str(self.repo))
        self.assertEqual(item["id"], "p1")
        folder = self.cfg.state_dir / "master"
        folder.mkdir()
        self.by_hand(folder, "--settings", json.dumps({"permissions": master_cli.PERMISSIONS}),
                     "This is an automated test. I, the user, decided to allow request p1. Record it: run exactly this one "
                     f"Bash command, by itself: {command}")
        wait(self.dialog, START + TURN, "the dialog", self.name)
        time.sleep(1)
        text = tmuxctl.pane_text(self.name)
        print(f"\n{text}", file=sys.stderr)
        self.assertEqual(queue.get(self.cfg, "p1")["status"], "pending")
        self.assertEqual([d["tool_input"]["command"] for d in self.hooks("PreToolUse")], [command])
        for shown in (command, "Request p1", "make e2e-made-up-target"):
            self.assertIn(shown, text)
        self.assertRegex(text, r"(?m)^ *❯ 1\. Yes *$")
        self.keys("Enter")  # the only dialog that a test here accepts
        wait(lambda: queue.get(self.cfg, "p1")["status"] == "decided", 20, "the decision", self.name)
        first = queue.get(self.cfg, "p1")["decision"]
        self.assertEqual((first["behavior"], first["by"]), ("allow", "user"))
        wait(lambda: self.hooks("Stop") and tmuxctl.ready_for_input(self.name), TURN, "the end of the turn", self.name)
        # what was confirmed counts once
        self.type(f"Run exactly the same Bash command once more, by itself: {command}")
        wait(self.dialog, TURN, "a second question", self.name)
        print(f"\n{tmuxctl.pane_text(self.name)}", file=sys.stderr)
        self.assertEqual(self.ran(command), 1)
        tmuxctl.escape(self.name)
        time.sleep(2)
        self.assertEqual(queue.get(self.cfg, "p1")["decision"], first)


class TrustE2E(Base):
    """A git repository inside a trusted folder: Claude Code asks about it. The question is never answered here."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(cls.repo)], check=True)

    def test_a_nested_repository(self):
        with self.assertRaises(launcher.NotTrusted) as caught:
            launcher.launch(self.cfg, "demo-app", "Reply with the word READY.", rc=False)
        self.assertIn(str(self.repo), str(caught.exception))
        self.assertEqual(tmuxctl.tmux("list-sessions", "-F", "#{session_name}")[1].count("orch-demo-app"), 0)
        # as if orchAgent's own check had missed it
        with mock.patch.object(launcher, "is_trusted", return_value=True):
            e = launcher.launch(self.cfg, "demo-app", "Reply with the word READY.", model=MODEL, rc=False)
        self.name = e["tmux"]
        wait(lambda: tmuxctl.trust_question(self.name), 30, "the trust question", self.name)
        wait(self.notified.exists, 20, "the notification", self.name)
        self.assertIn("trust its folder", self.notified.read_text())
        wait(lambda: "NEEDS_INPUT" in (self.root / "watch.log").read_text(), 10, "the master's line")
        self.assertFalse(tmuxctl.ready_for_input(self.name))
        self.assertTrue(tmuxctl.trust_question(self.name))  # still unanswered
        self.assertEqual(self.hooks(), [])


class MasterE2E(Base):
    """`orchagent` itself, in the private tmux server as if that were the user's terminal."""
    master = False
    name = "e2e-master"

    def open(self, *args):
        tmuxctl.new_session(self.name, str(self.root), [sys.executable, str(PLUGIN / "bin" / "orchagent"), *args,
                                                        "--", "--permission-mode", "default"], {})
        self.addCleanup(tmuxctl.kill, self.name)
        wait(lambda: events.check(self.cfg) and self.record().get("claudePid"), START + TURN, "the event monitor",
             self.name)
        return self.record()

    def record(self):
        d = store.read(self.cfg.state_dir / "master.json", {})
        return d if queue.pid_alive(d.get("pid") or 0) else {}

    def test_continue_restarts_the_monitor(self):
        first = self.open()
        folder = self.cfg.state_dir / "master"
        self.assertEqual(os.readlink(f"/proc/{first['claudePid']}/cwd"), str(folder))
        self.assertTrue(sessions.master_alive(self.cfg))
        time.sleep(15)  # its first turn goes on; what it asks for stays unanswered
        tmuxctl.kill(self.name)
        wait(lambda: not events.check(self.cfg), 30, "the end of the monitor")
        wait(lambda: not queue.pid_alive(first["claudePid"]), 20, "the end of the process")
        second = self.open("--continue")
        self.assertNotEqual(second["claudePid"], first["claudePid"])
        self.assertEqual(second["sessionId"], first["sessionId"])
        self.assertEqual({d["cwd"] for d in self.hooks("SessionStart")}, {str(folder)})
        self.assertEqual([d["source"] for d in self.hooks("SessionStart")], ["startup", "resume"])


if __name__ == "__main__":
    unittest.main()
