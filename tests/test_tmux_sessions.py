"""Managed sessions in tmux: launching, delivering mail by typing one line, reopening and closing.
tmuxctl is replaced by a fake that records what would be done; no tmux server or Claude session is started."""
import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import ORCH, run_cli
from orchagent import attention, cli, events, gate, kitty, launcher, mailbox, queue, relay, sessions, store, tmux_sessions, tmuxctl

LINE = tmuxctl.LINE
KEY = "k123456789"
NAME = "orch-demo-app-k123"
SID = "11111111-2222-4333-8444-555555555555"
# what Claude Code 2.1.356 gave a command it ran, and what a user may have set for all of theirs
CLAUDES = ("AI_AGENT", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_EXECPATH", "CLAUDE_EFFORT",
           "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_PERSONS_COREDUMP_FILTER", "CLAUDE_PID",
           "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
           "CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_ROOT", "CLAUDE_ENV_FILE")
USERS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "ANTHROPIC_MODEL",
         "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_EFFORT_LEVEL")
SERVER_DIR = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "server"


class FakeTmux:
    """Stands in for the tmuxctl module: one session's state, and every action in order."""
    LINE = LINE
    PLUGIN_ROOT = tmuxctl.PLUGIN_ROOT

    def __init__(self):
        self.alive = self.ready = True
        self.client = self.busy = self.unsent = False
        self.focus, self.input_at = True, 0.0  # of the attached client
        self.popup, self.known = False, True
        self.asks_trust = False
        self.submits = True   # what type_line returns
        self.start_error = None
        self.text = ""
        self.actions = []
        self.status = None
        self.on_escape = self.on_type = lambda: None

    def did(self, verb):
        return [a for a in self.actions if a[0] == verb]

    def available(self):
        return True

    def new_session(self, name, cwd, argv, env, orch_bin=None):
        self.actions.append(("start", name, cwd, argv, env, orch_bin))
        if self.start_error:
            raise RuntimeError(self.start_error)
        self.alive = True

    def exists(self, name):
        return self.alive

    def gone(self, name):
        return not self.alive

    def attached(self, name):
        return self.client

    def presence(self, name):
        return tmuxctl.Presence(self.client or not self.known, self.client and self.focus, self.input_at if self.client else 0, self.popup,
                                self.known)

    def ready_for_input(self, name):
        return self.ready

    def busy_on_screen(self, name):
        return self.busy

    def pane_text(self, name):
        return self.text

    def trust_question(self, name):
        return self.asks_trust

    def submit_unsent_line(self, name):
        if self.unsent:
            self.actions.append(("enter", name))
        return self.unsent

    def type_line(self, name, text):
        self.actions.append(("type", name, text))
        self.on_type()
        return self.submits

    def escape(self, name):
        self.actions.append(("escape", name))
        self.on_escape()

    def kill(self, name):
        self.actions.append(("kill", name))
        self.alive = False

    def set_status(self, name, text):
        self.status = text

    def show_popup(self, name, argv):
        self.actions.append(("popup", name, argv))
        return True


class FakeTime:
    """Real wall-clock start; sleeping only moves the clock."""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds


class Base(unittest.TestCase):
    def setUp(self):
        t = TempConfig()
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        self.claude = self.t.root / "bin" / "claude"
        self.claude.parent.mkdir()
        self.claude.write_text("#!/bin/sh\n")
        self.claude.chmod(0o755)
        self.tmux = FakeTmux()
        self.clock = FakeTime()
        for p in (mock.patch.dict(os.environ, {"ORCH_CLAUDE": str(self.claude), "PATH": "/usr/bin:/bin",
                                               "CLAUDE_CONFIG_DIR": str(self.t.root / "claude-home"),
                                               "ORCH_TMUX_SOCKET": f"orchtest-{os.getpid()}"}),
                  mock.patch.object(tmux_sessions, "tmuxctl", self.tmux),
                  mock.patch.object(tmux_sessions, "time", self.clock),
                  mock.patch.object(launcher, "tmuxctl", self.tmux),
                  mock.patch.object(launcher, "is_trusted", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def spec(self, key):
        return self.cfg.state_dir / "launch" / f"{key}.json"

    def started_argv(self):
        """The Claude command line the last started tmux session will exec."""
        return json.loads(self.spec(self.tmux.did("start")[-1][3][-1]).read_text())


class LaunchTest(Base):
    def launch(self, prompt="do it", **kw):
        return launcher.launch(self.cfg, "demo-app", prompt, **kw)

    def test_launch_registers_known_id(self):
        registered = {}
        real = self.tmux.new_session

        def new_session(name, *a, **k):
            registered.update(sessions.active_entries(self.cfg)[0])
            real(name, *a, **k)
        self.tmux.new_session = new_session
        e = self.launch(name="Fix login")
        argv = self.started_argv()
        self.assertEqual(argv[argv.index("--session-id") + 1], e["sessionId"])
        self.assertEqual(registered["sessionId"], e["sessionId"])  # known before the process starts
        self.assertEqual((e["kind"], e["tmux"]), ("tmux", f"orch-demo-app-{e['key'][:4]}"))
        self.assertNotIn("launchingAt", e)
        self.assertEqual(argv[0], str(self.claude))
        self.assertEqual(argv[argv.index("-n") + 1], "Fix login")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")
        _, name, cwd, cmd, _, _ = self.tmux.did("start")[0]
        self.assertEqual((name, cwd), (e["tmux"], str(self.proj)))
        self.assertEqual(cmd[-2:], ["_exec", e["key"]])
        self.assertEqual(sessions.managed_entry(self.cfg, e["sessionId"])["key"], e["key"])

    def test_name_of_a_nested_project(self):
        (self.t.root / "Projects" / "group" / "my.repo").mkdir(parents=True)
        e = launcher.launch(self.cfg, "group/my.repo", "x")
        self.assertEqual(e["tmux"], f"orch-group-my-repo-{e['key'][:4]}")  # tmux reads "." and ":" in a target

    def test_launch_long_prompt(self):
        prompt = "é" + "x" * 99_999
        e = self.launch(prompt)
        self.assertEqual(self.started_argv()[-1], launcher.preamble(self.cfg) + prompt)
        self.assertLess(len(" ".join(self.tmux.did("start")[0][3])), 1000)
        self.assertEqual(stat.S_IMODE(self.spec(e["key"]).stat().st_mode), 0o600)

    def test_prompt_too_long_for_exec_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "too long"):  # exec would fail inside the pane, unseen
            self.launch("x" * 140_000)
        self.assertEqual(sessions.active_entries(self.cfg), [])

    def test_environment_holds_only_the_extras(self):
        self.launch()
        _, _, _, _, env, orch_bin = self.tmux.did("start")[0]
        self.assertEqual(env, {"PATH": f"/usr/bin:/bin:{self.claude.parent}", "ORCH_CONFIG": str(self.t.path)})
        self.assertEqual(orch_bin, str(ORCH.resolve()))
        with mock.patch.dict(os.environ):
            del os.environ["ORCH_CONFIG"]
            self.assertNotIn("ORCH_CONFIG", tmux_sessions._env(str(self.claude)))

    def test_orch_bin_survives_plugin_updates(self):
        current = self.cfg.state_dir / "current" / "bin" / "orch"
        current.parent.mkdir(parents=True)
        current.write_text("")
        self.launch()
        self.assertEqual(self.tmux.did("start")[0][5], str(current))

    def exec_probe(self):
        """Run `orch _exec` for real on a stand-in for Claude that prints its arguments and environment."""
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "abc", "kind": "tmux", "sessionId": SID, "status": "active"})
        spec = self.spec("abc")
        spec.parent.mkdir(parents=True, exist_ok=True)
        code = ("import json, os, sys; stat = open('/proc/self/stat').read(); "
                "print(json.dumps([sys.argv[1:], dict(os.environ), os.getpid(), stat]))")
        spec.write_text(json.dumps([sys.executable, "-c", code, "a b", "$HOME"]))
        dirty = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "TMUX": "x", "TMUX_PANE": "%1",
                 "KITTY_LISTEN_ON": "unix:x", "KEEP_ME": "yes", **{name: "1" for name in (*CLAUDES, *USERS)}}
        r = subprocess.run([sys.executable, str(ORCH), "_exec", "abc"], capture_output=True, text=True, timeout=30,
                           env={**os.environ, **dirty})
        return r, spec

    def test_exec_cleans_env(self):
        r, spec = self.exec_probe()
        self.assertEqual(r.returncode, 0, r.stderr)
        argv, env, pid, proc_stat = json.loads(r.stdout)
        self.assertEqual(argv, ["a b", "$HOME"])
        for name in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMUX", "TMUX_PANE", "KITTY_LISTEN_ON", *CLAUDES):
            self.assertNotIn(name, env)
        for name in USERS:
            self.assertIn(name, env)
        self.assertEqual(env["KEEP_ME"], "yes")
        self.assertFalse(spec.exists())
        # the process the hooks will find: exec changes neither its pid nor its start time (field 22)
        process = {"pid": pid, "started": int(proc_stat.rsplit(")", 1)[1].split()[19])}
        self.assertEqual(launcher.find(self.cfg, "abc")["process"], process)
        self.assertEqual(env["ORCH_PROCESS"], "{pid} {started}".format(**process))

    def test_exec_does_not_start_claude_ungated(self):
        def unwritable(*a, **k):
            raise OSError("disk full")
        for case in ("missing", "stopped", "unwritable"):
            with self.subTest(case), sessions.registry(self.cfg) as reg:
                reg[:] = [] if case == "missing" else [{"key": "abc", "sessionId": SID, "status":
                                                        "stopped" if case == "stopped" else "active"}]
            spec = self.spec("abc")
            spec.parent.mkdir(parents=True, exist_ok=True)
            spec.write_text(json.dumps(["claude", "the task"]))
            keys = []
            with self.subTest(case), mock.patch("os.execvp") as run, \
                    mock.patch("builtins.input", side_effect=lambda *a: keys.append(a)), \
                    mock.patch.object(sessions, "registry",
                                      unwritable if case == "unwritable" else sessions.registry):
                tty = mock.Mock(isatty=lambda: True)
                with mock.patch.object(sys, "stdin", tty):
                    code, _, err = run_cli("_exec", "abc", sid=None)
                run.assert_not_called()
                self.assertEqual(code, 1)
                self.assertIn("could not start Claude", err)
                self.assertEqual(len(keys), 1)  # the pane would close with the message otherwise
                self.assertFalse(spec.exists())

    def test_exec_without_a_spec_fails(self):
        self.assertEqual(run_cli("_exec", "nope", sid=None)[0], 1)
        self.assertEqual(run_cli("_exec", "../managed", sid=None)[0], 1)

    def test_exec_is_not_in_the_help(self):
        self.assertNotIn("_exec", run_cli("--help", sid=None)[1])

    def test_launch_failure_forgets_entry(self):
        self.tmux.start_error = "no server"
        with self.assertRaisesRegex(RuntimeError, "no server"):
            self.launch()
        self.assertEqual(sessions.active_entries(self.cfg), [])
        self.assertEqual(list(self.spec("x").parent.glob("*")), [])  # the task isn't left on disk

    def test_missing_claude_is_reported(self):
        with mock.patch.dict(os.environ, {"ORCH_CLAUDE": "no-such-claude"}):
            with self.assertRaisesRegex(RuntimeError, "no-such-claude"):
                self.launch()
        self.assertEqual(self.tmux.did("start"), [])

    def test_untrusted_folder_raises_not_trusted(self):
        with mock.patch.object(launcher, "is_trusted", return_value=False):
            with self.assertRaises(launcher.NotTrusted):
                self.launch()
        self.assertEqual((self.tmux.actions, sessions.active_entries(self.cfg)), ([], []))

    def test_the_trust_question_needs_the_user(self):
        """No hook runs before it is answered, so the watcher reads it off the screen."""
        e = self.launch()
        tmux_sessions.flush(self.cfg)
        self.assertEqual(sessions.live_get(self.cfg, e["sessionId"]), {})
        self.tmux.asks_trust = True
        tmux_sessions.flush(self.cfg)
        live = sessions.live_get(self.cfg, e["sessionId"])
        self.assertEqual(live["state"], "needs_input")
        self.assertIn("trust", live["needs"])
        self.assertTrue(launcher.find(self.cfg, e["key"])["trustAsked"])
        tmux_sessions.flush(self.cfg)  # once
        self.assertEqual(sessions.live_get(self.cfg, e["sessionId"])["needsAt"], live["needsAt"])
        # Escape would answer it with "no"
        self.clock.now += tmux_sessions.TURN_SECONDS + 1
        out = launcher.message(self.cfg, e["key"], "stop", interrupt=True)
        self.assertIn("trust", out["delivery"])
        self.assertEqual((self.tmux.did("escape"), self.tmux.did("type")), ([], []))
        # answered with yes: the hooks report from here on
        self.tmux.asks_trust = False
        sessions.live_update(self.cfg, e["sessionId"], state="busy")
        tmux_sessions.flush(self.cfg)
        self.assertNotIn("trustAsked", launcher.find(self.cfg, e["key"]))
        self.assertEqual(sessions.live_get(self.cfg, e["sessionId"])["state"], "busy")

    def test_the_trust_question_answered_with_no(self):
        e = self.launch()
        self.tmux.asks_trust = True
        tmux_sessions.flush(self.cfg)
        self.tmux.asks_trust = self.tmux.alive = False
        tmux_sessions.flush(self.cfg)
        self.assertNotIn("trustAsked", launcher.find(self.cfg, e["key"]))
        self.assertEqual(sessions.live_get(self.cfg, e["sessionId"])["state"], "ended")

    def test_falls_back_to_bg_without_tmux(self):
        self.tmux.available = lambda: False
        for on in (False, True):
            cfg = mock.Mock(wraps=self.cfg, remote_control=on)
            with mock.patch.object(launcher, "launch_bg", return_value={"kind": "background"}) as bg:
                self.assertEqual(launcher.launch(cfg, "demo-app", "x")["kind"], "background")
            self.assertIs(bg.call_args[0][-1], on)  # rc None: the config's value here too
        self.assertEqual(self.tmux.actions, [])

    def test_rc_off_by_default(self):
        self.launch()
        self.assertNotIn("--remote-control", self.started_argv())
        self.launch(rc=True, name="phone")
        argv = self.started_argv()
        self.assertEqual(argv[argv.index("--remote-control") + 1], "phone")
        self.launch(rc=False)
        self.assertNotIn("--remote-control", self.started_argv())

    def test_rc_follows_the_config(self):
        cfg = _with(self.cfg, remote_control=True)
        launcher.launch(cfg, "demo-app", "x")
        self.assertIn("--remote-control", self.started_argv())
        launcher.launch(cfg, "demo-app", "x", rc=False)
        self.assertNotIn("--remote-control", self.started_argv())

    def test_cli_launch(self):
        code, out, err = run_cli("launch", "demo-app", "do", "it", "--rc", sid=None)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["tmux"], self.tmux.did("start")[0][1])
        self.assertIn("--remote-control", self.started_argv())
        run_cli("launch", "demo-app", "do it", sid=None)
        self.assertNotIn("--remote-control", self.started_argv())


def _with(cfg, **changes):
    import dataclasses
    return dataclasses.replace(cfg, **changes)


class SessionBase(Base):
    """One tmux session, idle at its prompt, that ran its first turn an hour ago."""

    def setUp(self):
        super().setUp()
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": KEY, "id": None, "sessionId": SID, "name": "task", "kind": "tmux", "tmux": NAME,
                        "project": "demo-app", "cwd": str(self.proj), "status": "active", "rc": False,
                        "permission": "acceptEdits", "model": None, "history": [],
                        "createdAt": self.iso(-3600)})
        self.live(state="idle", turnStartedAt=self.iso(-3590), turnEndedAt=self.iso(-3000))
        p = mock.patch.object(launcher, "resume_dir", return_value=str(self.proj))
        self.resume_dir = p.start()
        self.addCleanup(p.stop)

    def iso(self, offset):
        return store.dt.datetime.fromtimestamp(self.clock.now + offset, store.dt.timezone.utc).isoformat()

    def live(self, age=0, **fields):
        """Live state, last touched by a hook `age` seconds ago."""
        with store.locked(sessions._live_path(self.cfg, SID), {}) as d:
            d.update(fields, sessionId=SID, updatedAt=self.iso(-age))

    def post(self, text="hello"):
        mailbox.post(self.cfg, SID, text)

    def pending(self):
        return [m["text"] for m in mailbox.pending(self.cfg, SID)]

    def entry(self):
        return launcher.find(self.cfg, KEY)

    def deliver(self, **kw):
        return tmux_sessions.deliver(self.cfg, KEY, **kw)

    def turn_starts(self):
        """What the UserPromptSubmit hook does."""
        mailbox.take(self.cfg, SID)
        self.live(state="busy", turnStartedAt=self.iso(0))


    def running_elsewhere(self, **state):
        """The user runs the same conversation in a terminal of their own."""
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.live(**{"state": "idle", "processes": [{"pid": p.pid, "started": sessions.process_started(p.pid)}],
                     **state})
        return p


class DeliverTest(SessionBase):
    def test_busy_queues(self):
        self.live(state="busy")
        out = launcher.message(self.cfg, KEY, "hello")
        self.assertIn("queued", out["delivery"])
        self.assertEqual((self.tmux.actions, self.pending()), ([], ["hello"]))

    def test_idle_types_line(self):
        launcher.message(self.cfg, KEY, "hello")
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])
        self.assertEqual(self.pending(), ["hello"])  # left for the hook

    def test_nothing_waiting_types_nothing(self):
        self.deliver(answered=True)
        self.assertEqual(self.tmux.actions, [])

    def test_idle_but_working_on_screen_queues(self):
        self.tmux.busy = True  # a turn is starting, or a hook reported idle in the middle of one
        self.post()
        self.deliver()
        self.assertEqual(self.tmux.actions, [])

    def test_attached_holds(self):
        self.tmux.client = True
        launcher.message(self.cfg, KEY, "hello")
        self.assertEqual((self.tmux.actions, self.tmux.status), ([], "1 message waiting"))
        launcher.message(self.cfg, KEY, "again")
        self.assertEqual((self.tmux.actions, self.tmux.status), ([], "2 messages waiting"))
        self.assertEqual(self.pending(), ["hello", "again"])

    def test_status_clears_when_nothing_waits(self):
        self.tmux.client = True
        launcher.message(self.cfg, KEY, "hello")
        self.turn_starts()  # the user's own next prompt took it along
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.status, "")
        self.tmux.status = "p42 needs you: F8"  # another writer's text is left alone while nothing changes
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.status, "p42 needs you: F8")

    def test_answered_types_while_attached(self):
        self.tmux.client = True
        self.post()
        self.deliver(answered=True)
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])

    def test_not_ready_holds(self):
        self.tmux.ready = False
        self.post()
        for answered in (False, True):
            self.deliver(answered=answered)
        self.assertEqual((self.tmux.actions, self.pending()), ([], ["hello"]))

    def test_own_unsent_line_is_submitted(self):
        self.tmux.ready, self.tmux.unsent = False, True
        self.post()
        self.deliver()
        self.assertEqual(self.tmux.actions, [("enter", NAME)])

    def test_own_unsent_line_waits_while_attached(self):
        self.tmux.ready, self.tmux.unsent, self.tmux.client = False, True, True
        self.post()
        self.deliver()
        self.assertEqual(self.tmux.actions, [])

    def test_line_not_submitted_is_retried(self):
        self.tmux.submits = False
        self.post()
        self.assertIn("left in its mailbox", self.deliver()["delivery"])
        self.tmux.submits = True
        tmux_sessions.flush(self.cfg)
        self.assertEqual(len(self.tmux.did("type")), 2)

    def test_line_is_not_typed_twice_before_the_hook_runs(self):
        launcher.message(self.cfg, KEY, "one")
        self.clock.sleep(0.2)
        launcher.message(self.cfg, KEY, "two")
        tmux_sessions.flush(self.cfg)
        self.assertEqual(len(self.tmux.did("type")), 1)
        self.clock.sleep(1)
        self.turn_starts()
        self.live(state="idle", turnEndedAt=self.iso(0))
        launcher.message(self.cfg, KEY, "three")
        self.assertEqual(len(self.tmux.did("type")), 2)

    def test_hooks_that_never_run_do_not_cause_a_typing_loop(self):
        self.post()
        for _ in range(300):  # ten minutes of watcher polls
            tmux_sessions.flush(self.cfg)
            self.clock.sleep(2)
        self.assertLessEqual(len(self.tmux.did("type")), 2)

    def test_ended_conversation_in_a_live_pane_gets_nothing(self):
        self.live(state="ended")  # closing, or /clear put another conversation there
        self.post()
        self.deliver(interrupt=True)
        self.assertEqual((self.tmux.actions, self.pending()), ([], ["hello"]))

    def test_message_while_starting_waits_for_the_first_turn(self):
        with sessions.registry(self.cfg) as reg:
            reg[0]["createdAt"] = self.iso(-5)
        self.live(turnStartedAt=None)
        self.post()
        self.deliver(interrupt=True)  # Escape now would throw its task away
        self.assertEqual(self.tmux.actions, [])

    def test_interrupt(self):
        self.live(state="busy")
        self.tmux.busy, self.tmux.client, self.tmux.ready = True, True, False

        def escaped():
            self.tmux.busy, self.tmux.ready = False, True
        self.tmux.on_escape = escaped
        launcher.message(self.cfg, KEY, "stop that", interrupt=True)
        self.assertEqual(self.tmux.actions, [("escape", NAME), ("type", NAME, LINE)])

    def test_interrupt_pauses_between_escape_and_the_line(self):
        # "ESC [" read together is the start of a terminal sequence, and LINE starts with "["
        self.live(state="busy")
        at = {}
        self.tmux.on_escape = lambda: at.update(escape=self.clock.now)
        self.tmux.on_type = lambda: at.update(type=self.clock.now)
        self.post()
        self.deliver(interrupt=True)
        self.assertGreaterEqual(at["type"] - at["escape"], 0.3)

    def test_interrupt_that_never_gets_a_prompt_leaves_the_message(self):
        self.live(state="busy")
        self.tmux.busy = True
        self.post()
        start = self.clock.now
        out = self.deliver(interrupt=True)
        self.assertEqual((self.tmux.actions, self.pending()), ([("escape", NAME)], ["hello"]))
        self.assertIn("left in its mailbox", out["delivery"])
        self.assertLess(self.clock.now - start, 7)
        self.assertEqual(sessions.live_get(self.cfg, SID)["state"], "busy")  # it still is

    def test_interrupt_ends_the_turn_in_live_state(self):
        self.live(state="busy", tool="Bash: sleep")
        self.tmux.ready = False  # Escape gave the user's queued text back to the box
        self.post()
        self.deliver(interrupt=True)
        live = sessions.live_get(self.cfg, SID)
        self.assertEqual((live["state"], live["tool"]), ("idle", ""))
        self.assertGreater(live["turnEndedAt"], live["turnStartedAt"])
        self.tmux.ready = True
        tmux_sessions.flush(self.cfg)
        self.assertEqual(len(self.tmux.did("type")), 1)

    def test_interrupt_does_not_end_a_newer_turn(self):
        self.live(state="busy")
        self.tmux.ready = False
        self.tmux.on_escape = lambda: self.live(state="busy", turnStartedAt=self.iso(0))
        self.post()
        self.deliver(interrupt=True)
        self.assertEqual(sessions.live_get(self.cfg, SID)["state"], "busy")

    def test_interrupt_types_even_if_the_stop_hook_just_took_the_mail(self):
        # the turn ended by itself and began to answer the message; Escape cut that off
        self.live(state="busy")
        self.tmux.on_escape = lambda: mailbox.take(self.cfg, SID)
        self.post()
        self.deliver(interrupt=True)
        self.assertEqual(len(self.tmux.did("type")), 1)

    def test_interrupt_idle_session_needs_no_escape(self):
        self.tmux.client = True
        self.post()
        self.deliver(interrupt=True)
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])

    def test_concurrent_delivery_types_once(self):
        def second():
            self.assertIn("queued", launcher.message(self.cfg, KEY, "two")["delivery"])
        self.tmux.on_type = second
        launcher.message(self.cfg, KEY, "one")
        self.assertEqual(len(self.tmux.did("type")), 1)
        self.assertEqual(self.pending(), ["one", "two"])

    def test_interrupt_and_answer_wait_for_a_delivery_in_progress(self):
        for kw in ({"interrupt": True}, {"answered": True}):
            with self.subTest(kw):
                self.tmux.actions.clear()
                self.tmux.client = True
                self.post()
                held = [launcher._wake_lock(self.cfg, KEY)]
                real = self.clock.sleep

                def sleep(s):
                    real(s)
                    if held:
                        held.pop().close()
                with mock.patch.object(self.clock, "sleep", sleep):
                    self.deliver(**kw)
                self.assertEqual(len(self.tmux.did("type")), 1)
                self.turn_starts()
                self.live(state="idle")

    def test_notices_go_through_the_same_door(self):
        self.live(state="busy")
        cli.notify_child(self.cfg, SID, "[orchAgent] p1 approved (once): retry it")
        self.assertEqual((self.tmux.actions, len(self.pending())), ([], 1))
        self.live(state="idle")
        cli.notify_child(self.cfg, SID, "[orchAgent] p2 approved (once): retry it")
        self.assertEqual((len(self.tmux.did("type")), len(self.pending())), (1, 2))

    def test_send(self):
        self.live(state="busy")
        self.assertIn("queued", run_cli("send", KEY, "note", sid=None)[1])
        self.assertEqual(self.tmux.actions, [])
        run_cli("send", KEY, "stop", "--interrupt", sid=None)
        self.assertEqual(self.tmux.actions, [("escape", NAME), ("type", NAME, LINE)])


class SwitchedWhilePostingTest(SessionBase):
    """A /clear or /resume hook gives the session another id between two steps of a delivery."""
    NEW = "99999999-2222-4333-8444-555555555555"

    def switch(self):
        sessions.live_update(self.cfg, self.NEW, state="idle")
        sessions._adopt(self.cfg, KEY, self.NEW, "test")

    def delivered_once(self):
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])
        self.assertEqual([m["text"] for m in mailbox.pending(self.cfg, self.NEW)], ["hello"])
        self.assertEqual(self.pending(), [])

    def test_message_posted_under_the_old_id(self):
        real = mailbox.post

        def post(*a, **k):
            self.switch()  # after message() read the id
            return real(*a, **k)
        with mock.patch.object(mailbox, "post", post):
            out = launcher.message(self.cfg, KEY, "hello")
        self.assertIn("the session is reading it", out["delivery"])
        self.delivered_once()

    def test_switch_while_delivering(self):
        real, switched = launcher.find, []

        def find(cfg, key):
            e = real(cfg, key)
            if self.pending() and not switched:
                switched.append(1)
                self.switch()  # after _deliver read the entry; the mail moves along
            return e
        with mock.patch.object(launcher, "find", find):
            out = launcher.message(self.cfg, KEY, "hello")
        self.assertIn("the session is reading it", out["delivery"])
        self.delivered_once()

    def test_flush_finds_mail_under_an_old_id(self):
        self.switch()
        self.post()
        tmux_sessions.flush(self.cfg)
        self.delivered_once()


class ReopenTest(SessionBase):
    def setUp(self):
        super().setUp()
        self.tmux.alive = False

    def test_gone_reopens(self):
        moved = self.proj / "worktree"
        moved.mkdir()
        self.resume_dir.return_value = str(moved)
        died = subprocess.Popen(["true"])
        died.wait()
        self.live(state="busy", processes=[{"pid": died.pid, "started": 1}])  # it died in the middle of a turn
        launcher.message(self.cfg, KEY, "hello")
        _, name, cwd, _, _, _ = self.tmux.did("start")[0]
        self.assertEqual((name, cwd), (NAME, str(moved)))
        argv = self.started_argv()
        self.assertEqual(argv[argv.index("--resume") + 1:], [SID, LINE])
        self.assertNotIn("--session-id", argv)
        self.assertEqual(self.pending(), ["hello"])
        e = self.entry()
        self.assertEqual((e["sessionId"], e["cwd"], e["launchCwd"]), (SID, str(moved), str(self.proj)))
        self.assertEqual(self.tmux.did("type"), [])

    def test_conversation_running_elsewhere_is_not_started_twice(self):
        for state in ("idle", "busy"):
            with self.subTest(state):
                p = self.running_elsewhere(state=state)
                out = launcher.message(self.cfg, KEY, state)["delivery"]
                self.assertIn("left in its mailbox", out)
                self.assertIn(f"running outside orchAgent's tmux (pid {p.pid})", out)
                with mock.patch.object(tmux_sessions, "_update", side_effect=AssertionError("registry written")):
                    self.deliver()
                tmux_sessions.flush(self.cfg)
                self.assertFalse(tmux_sessions.reopen(self.cfg, KEY, with_line=False))
                self.assertEqual(self.tmux.actions, [])
        self.assertEqual(self.pending(), ["idle", "busy"])
        p.kill()
        p.wait()
        tmux_sessions.flush(self.cfg)  # it is gone now, and the mail still waits
        self.assertEqual(len(self.tmux.did("start")), 1)

    def test_ended_or_reused_process_does_not_block_reopening(self):
        for case in ({"state": "ended", "processes": []}, {"processes": [{"pid": os.getpid(), "started": 1}]}):
            with self.subTest(case):
                self.tmux.alive = False
                self.tmux.actions.clear()
                self.running_elsewhere(**case)
                self.assertTrue(tmux_sessions.reopen(self.cfg, KEY, with_line=False))
                self.assertEqual(len(self.tmux.did("start")), 1)

    def test_message_to_a_stopped_session_running_elsewhere_reaches_its_hooks(self):
        self.running_elsewhere()
        with sessions.registry(self.cfg) as reg:
            reg[0]["status"] = "stopped"
        launcher.message(self.cfg, KEY, "hello")
        self.assertIsNotNone(sessions.managed_entry(self.cfg, SID))  # they ignore a stopped one

    def test_gone_without_transcript(self):
        self.resume_dir.return_value = None
        out = launcher.message(self.cfg, KEY, "hello")
        self.assertIn("left in its mailbox", out["delivery"])
        self.assertEqual((self.tmux.actions, self.pending()), ([], ["hello"]))

    def test_failed_start_keeps_the_mail_and_can_be_tried_again(self):
        self.tmux.start_error = "no server"
        with self.assertLogs("orchagent.tmux_sessions", "WARNING"):
            out = launcher.message(self.cfg, KEY, "hello")
        self.assertIn("left in its mailbox", out["delivery"])
        self.assertEqual(self.pending(), ["hello"])
        self.tmux.start_error = None
        launcher.message(self.cfg, KEY, "again")
        self.assertEqual(len(self.tmux.did("start")), 2)

    def test_flush_reopens_but_not_in_a_loop(self):
        self.post()
        for _ in range(100):  # Claude exits at once every time
            tmux_sessions.flush(self.cfg)
            self.tmux.alive = False
            self.clock.sleep(2)
        self.assertEqual(len(self.tmux.did("start")), 1)

    def test_message_reopens_a_stopped_session_but_flush_does_not(self):
        with sessions.registry(self.cfg) as reg:
            reg[0]["status"] = "stopped"
        self.post()
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.actions, [])
        self.deliver()
        self.assertEqual(len(self.tmux.did("start")), 1)
        self.assertEqual(self.entry()["status"], "active")  # else its hooks would ignore the mail

    def test_reopen_without_the_line(self):
        self.assertTrue(tmux_sessions.reopen(self.cfg, KEY, with_line=False))
        self.assertEqual(self.started_argv()[-2:], ["--resume", SID])
        self.assertTrue(tmux_sessions.reopen(self.cfg, KEY, with_line=False))  # already there
        self.assertEqual(len(self.tmux.did("start")), 1)
        self.tmux.alive = False
        self.resume_dir.return_value = None
        self.assertFalse(tmux_sessions.reopen(self.cfg, KEY, with_line=False))


class FlushTest(SessionBase):
    def test_flush_after_detach(self):
        self.tmux.client = True
        launcher.message(self.cfg, KEY, "hello")
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.actions, [])
        self.tmux.client = False
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])

    def test_flush_into_a_tab_the_user_left(self):
        """Attached but not focused, and quiet for 30 s: like detached, under the same conditions."""
        self.tmux.client, self.tmux.focus, self.tmux.input_at = True, False, self.clock.now - 29
        self.post()
        tmux_sessions.flush(self.cfg)
        self.assertEqual((self.tmux.did("type"), self.tmux.status), ([], "1 message waiting"))
        self.clock.now += 2
        for unmet in ("ready", "focus", "busy", "popup", "known"):
            with mock.patch.object(self.tmux, unmet, unmet not in ("ready", "known")):
                tmux_sessions.flush(self.cfg)
            self.assertEqual(self.tmux.did("type"), [], unmet)
        tmux_sessions.flush(self.cfg)
        self.assertEqual(len(self.tmux.did("type")), 1)

    def test_a_status_text_is_checked_and_written_under_one_lock(self):
        """`orch` in another process counts the mail while the watcher shows what the session needs."""
        self.post()
        entry, reached, go_on = launcher.find(self.cfg, KEY), threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        written = []

        def set_status(name, text):
            if not reached.is_set():
                reached.set()
                go_on.wait(0.3)  # the other one gets this long to come between
            written.append(text)
        with mock.patch.object(self.tmux, "set_status", side_effect=set_status):
            first = threading.Thread(target=tmux_sessions._show_waiting, args=(self.cfg, entry))
            first.start()
            self.assertTrue(reached.wait(5))
            tmux_sessions.show_need(self.cfg, entry, "p1 needs you: F8")
            first.join(5)
            tmux_sessions._show_waiting(self.cfg, entry)
        self.assertEqual(written, ["1 message waiting", "p1 needs you: F8"])

    def test_flush_after_user_escape(self):
        for state in ("busy", "needs_input"):  # Escape in a turn, or on a permission dialog
            with self.subTest(state):
                self.tmux.actions.clear()
                self.post()
                self.live(state=state, age=50)
                tmux_sessions.flush(self.cfg)
                self.assertEqual(self.tmux.actions, [])
                self.live(state=state, age=61)
                tmux_sessions.flush(self.cfg)
                self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])
                self.turn_starts()

    def test_flush_leaves_busy_alone(self):
        self.post()
        self.live(state="busy", age=61)
        self.tmux.busy = True
        tmux_sessions.flush(self.cfg)
        self.assertEqual((self.tmux.actions, self.pending()), ([], ["hello"]))

    def test_flush_ignores_other_sessions_and_quiet_ones(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bg", "sessionId": "s-bg", "kind": "background", "status": "active"})
        mailbox.post(self.cfg, "s-bg", "x")
        with mock.patch.object(self.tmux, "exists", side_effect=AssertionError("asked tmux")):
            tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.actions, [])

    def test_one_failing_session_does_not_stop_the_others(self):
        with sessions.registry(self.cfg) as reg:
            reg.insert(0, {**reg[0], "key": "bad", "sessionId": "s-bad", "tmux": "orch-bad"})
        mailbox.post(self.cfg, "s-bad", "x")
        self.post()
        self.tmux.exists = lambda name: 1 / 0 if name == "orch-bad" else True
        with self.assertLogs("orchagent.tmux_sessions", "WARNING"):
            tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])

    def test_remote_control_link_is_read_from_the_pane(self):
        self.tmux.text = "/remote-control is active: https://claude.ai/code/session_AbC123\n"
        tmux_sessions.flush(self.cfg)
        self.assertIsNone(self.entry().get("rcUrl"))  # not asked for
        with sessions.registry(self.cfg) as reg:
            reg[0].update(rc=True, createdAt=self.iso(-20))
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.entry()["rcUrl"], "https://claude.ai/code/session_AbC123")


class LifeCycleTest(SessionBase):
    def finished(self, age=7201, kind="done"):
        self.live(age=age, state="idle", reports=[{"kind": "status", "text": "x"}, {"kind": kind, "text": "y"}])

    def close(self):
        return tmux_sessions.close_idle(self.cfg, self.clock.now)

    def test_close_idle(self):
        self.finished()
        self.assertEqual(self.close(), [KEY])
        self.assertEqual(self.tmux.did("kill"), [("kill", NAME)])
        self.assertEqual(self.entry()["status"], "active")
        self.assertEqual(self.close(), [])  # already closed
        launcher.message(self.cfg, KEY, "one more thing")
        self.assertEqual(len(self.tmux.did("start")), 1)

    def test_close_idle_keeps_sessions_in_use(self):
        def mail(): self.post()
        def item(): queue.create(self.cfg, "question", SID, "demo-app", question="?")
        def looked_at(): self.tmux.client, self.tmux.focus = True, True
        def used(): self.tmux.client, self.tmux.focus, self.tmux.input_at = True, False, self.clock.now - 7190
        def unknown(): self.tmux.known = False
        def recent(): self.finished(age=7190)
        def not_done(): self.finished(kind="status")
        def busy(): self.live(age=7201, state="busy")
        def no_report(): self.live(age=7201, reports=[])
        for unmet in (recent, not_done, busy, no_report, looked_at, used, unknown, mail, item):  # the last two stay
            with self.subTest(unmet.__name__):
                self.tmux.client, self.tmux.known = False, True
                self.finished()
                unmet()
                self.assertEqual((self.close(), self.tmux.did("kill")), ([], []))

    def test_a_tab_left_open_keeps_no_finished_session(self):
        self.finished()
        self.tmux.client, self.tmux.focus, self.tmux.input_at = True, False, self.clock.now - 7210
        self.assertEqual(self.close(), [KEY])

    def test_a_tab_left_open_keeps_no_retired_session(self):
        self.live(state="idle", turnStartedAt=store.now(), turnEndedAt=store.now())
        with sessions.registry(self.cfg) as reg:
            reg[0].update(status="retired", closing=True)
        self.tmux.client, self.tmux.focus = True, False
        for age, focus, ends in ((590, False, False), (610, True, False), (610, False, True)):
            self.tmux.input_at, self.tmux.focus = self.clock.now - age, focus
            with mock.patch.object(tmux_sessions, "_turn_pending", return_value=False), \
                    mock.patch.object(tmux_sessions, "_in_turn", return_value=False):
                self.assertEqual(tmux_sessions.close_released(self.cfg, KEY), ends, (age, focus))

    def test_a_session_that_starts_to_work_opens_in_a_tab(self):
        with mock.patch.object(kitty, "open_tab", return_value=True) as tab, \
                mock.patch.object(launcher, "ensure_trusted", return_value=True):
            (self.t.root / "Projects" / "demo-app").mkdir(parents=True, exist_ok=True)
            e = tmux_sessions.launch(self.cfg, "demo-app", "go", None, None, None, False)
            self.assertTrue(e["tab"])
            self.assertEqual(tab.call_args.args[1]["key"], e["key"])
            tab.side_effect = OSError("boom")  # Kitty is no reason for a launch to fail
            self.assertFalse(tmux_sessions.launch(self.cfg, "demo-app", "go", None, None, None, False)["tab"])
            tab.reset_mock(side_effect=True)
            self.tmux.alive = False
            tmux_sessions.reopen(self.cfg, KEY, with_line=False)  # `orch attach`: that is a terminal already
            tab.assert_not_called()
            self.tmux.alive = False
            launcher.message(self.cfg, KEY, "one more thing")
            tab.assert_called_once()
            tab.reset_mock()
            for mode in ("needed", "off"):
                cfg = type(self.cfg)(**{**vars(self.cfg), "open_tabs": mode})
                self.assertFalse(tmux_sessions.launch(cfg, "demo-app", "go", None, None, None, False)["tab"])
            tab.assert_not_called()

    def test_close_idle_leaves_a_session_just_reopened(self):
        self.finished()  # its hooks haven't run yet, and the user is about to attach
        self.tmux.alive = False
        tmux_sessions.reopen(self.cfg, KEY, with_line=False)
        self.assertEqual((self.close(), self.tmux.did("kill")), ([], []))

    def test_close_idle_leaves_a_session_being_delivered_to(self):
        self.finished()
        held = launcher._wake_lock(self.cfg, KEY)
        self.addCleanup(held.close)
        self.assertEqual((self.close(), self.tmux.did("kill")), ([], []))

    def test_close_idle_decides_on_the_current_entry(self):
        self.finished()
        real = launcher._wake_lock

        def lock(cfg, key):
            with sessions.registry(cfg) as reg:  # reopened for `orch attach` since close_idle read the registry
                reg[0]["openedAt"] = self.clock.now
            return real(cfg, key)
        with mock.patch.object(launcher, "_wake_lock", lock):
            self.assertEqual((self.close(), self.tmux.did("kill")), ([], []))

    def test_close_idle_keeps_a_session_with_mail_under_an_old_id(self):
        self.finished()
        with sessions.registry(self.cfg) as reg:
            reg[0]["previousIds"] = ["s-old"]
        mailbox.post(self.cfg, "s-old", "x")
        self.assertEqual((self.close(), self.tmux.did("kill")), ([], []))

    def test_retired_and_removed_sessions_end_once_nobody_uses_them(self):
        def retire():
            return run_cli("retire", KEY, "finished", sid=None)[1]

        def remove():
            launcher.forget(self.cfg, KEY)
        for end in (retire, remove):
            for use in ({}, {"state": "busy"}, {"client": True}, {"known": False}, {"ready": False}, {"busy": True}):
                with self.subTest(end.__name__, use=use):
                    self.tmux.alive, self.tmux.client, self.tmux.known, self.tmux.ready, self.tmux.busy = True, False, True, True, False
                    self.live(state=use.get("state", "idle"), turnStartedAt=self.iso(-90), turnEndedAt=self.iso(-80))
                    for k, v in use.items():
                        setattr(self.tmux, k, v)
                    with sessions.registry(self.cfg) as reg:
                        reg[0].update(status="active")
                    out = end()
                    self.assertEqual(self.tmux.alive, bool(use))
                    if out:
                        self.assertIn("it ends once" if use else "has ended", out)
                    self.close()
                    self.assertEqual(self.tmux.alive, bool(use))
                    self.tmux.client, self.tmux.known, self.tmux.ready, self.tmux.busy = False, True, True, False
                    self.live(state="idle")
                    self.close()
                    self.assertFalse(self.tmux.alive)
                    self.assertNotIn("closing", self.entry())

    def seen_by_its_hooks(self, sid=SID):
        sessions.live_update(self.cfg, sid, managed=True, managedEntry=sessions.for_live(self.entry()))

    def lose(self):
        """The registry; and what is made of it."""
        (self.cfg.state_dir / "managed.json").write_text("{broken")
        return [(e["sessionId"], e["status"]) for e in sessions.entries(self.cfg)]

    def test_a_lost_registry_brings_back_no_stopped_session(self):
        self.live(state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
        self.seen_by_its_hooks()
        tmux_sessions.stop(self.cfg, KEY)
        self.post()
        self.assertEqual(self.lose(), [])
        self.clock.now += 700
        with mock.patch.object(launcher, "resume_cwd", return_value=str(self.proj)):
            tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.did("start"), [])
        # but it is managed as soon as it runs again
        self.assertEqual(sessions.resumed(self.cfg, SID)["key"], KEY)
        self.assertEqual((self.entry()["status"], self.entry()["tmux"]), ("active", NAME))
        self.assertEqual(self.lose(), [(SID, "active")])

    def test_a_lost_registry_brings_back_no_retired_session_under_an_earlier_id(self):
        for end in (lambda: run_cli("retire", KEY, "done", sid=None), lambda: launcher.forget(self.cfg, KEY),
                    lambda: sessions.unregister(self.cfg, "new-id")):
            sessions.live_update(self.cfg, SID, state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
            with sessions.registry(self.cfg) as reg:
                reg[0].update(status="active", sessionId=SID, previousIds=[])
            good = (self.cfg.state_dir / "managed.json").read_text()
            self.tmux.alive = True
            self.seen_by_its_hooks()
            sessions._adopt(self.cfg, KEY, "new-id", "switched in the app")  # /clear
            sessions.live_update(self.cfg, "new-id", state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
            self.seen_by_its_hooks("new-id")
            end()
            self.assertEqual(self.lose(), [])
            self.assertIsNone(sessions.resumed(self.cfg, SID))
            (self.cfg.state_dir / "managed.json").write_text(good)

    def test_a_released_session_that_still_runs_is_held_until_it_ends(self):
        for end in (lambda: run_cli("retire", KEY, "done", sid=None), lambda: launcher.forget(self.cfg, KEY)):
            with sessions.registry(self.cfg) as reg:
                reg[0].update(status="active")
            self.tmux.alive, self.tmux.client = True, True
            self.live(state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
            self.seen_by_its_hooks()
            end()
            self.close()
            self.assertTrue(sessions.releasing(self.cfg, SID))
            good = (self.cfg.state_dir / "managed.json").read_text()
            self.assertEqual(self.lose(), [(SID, "active")])  # held, as before
            (self.cfg.state_dir / "managed.json").write_text(good)
            self.tmux.client = False
            self.close()
            self.assertFalse(sessions.releasing(self.cfg, SID))
            self.assertEqual(self.lose(), [])
            (self.cfg.state_dir / "managed.json").write_text(good)

    def test_retired_joined_again_and_left_is_not_closed(self):
        self.live(state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
        self.tmux.client = True
        run_cli("retire", KEY, "x", sid=None)
        sessions.register(self.cfg, SID, "task", str(self.proj), "tmux")
        sessions.unregister(self.cfg, SID)
        self.tmux.client = False
        self.clock.now += 700
        self.close()
        self.assertEqual(self.tmux.did("kill"), [])

    def test_a_retired_session_that_joined_again_is_left_alone(self):
        self.live(state="busy")
        run_cli("retire", KEY, "finished", sid=None)
        sessions.register(self.cfg, SID, "task", str(self.proj), "tmux")
        self.live(state="idle")
        self.close()
        self.assertTrue(self.tmux.alive)

    def test_stop_marks_it_only_once_it_is_gone(self):
        real, seen = self.tmux.kill, []

        def kill(name):
            seen.append(self.entry()["status"])  # its hooks gate it until it is gone
            real(name)
        with mock.patch.object(self.tmux, "kill", kill):
            launcher.stop(self.cfg, KEY)
        self.assertEqual((seen, self.entry()["status"]), (["active"], "stopped"))

    def test_stop_that_fails_says_so_and_keeps_it_managed(self):
        def nothing(name):
            pass
        with mock.patch.object(self.tmux, "kill", nothing):
            with self.assertRaisesRegex(RuntimeError, "still running"):
                launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "active")

    def test_stop_waits_for_claude_itself(self):
        # tmux answers before Claude has shut down; and when tmux times out, "no such session" proves nothing
        p = subprocess.Popen(["sleep", "60"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        process = {"pid": p.pid, "started": sessions.process_started(p.pid)}
        with sessions.registry(self.cfg) as reg:
            reg[0]["process"] = process
        self.live(processes=[process])  # the hooks report the same one
        with self.assertRaisesRegex(RuntimeError, "still running, and"):
            launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "active")
        real = self.clock.sleep

        def sleep(s):
            real(s)
            p.kill()
            p.wait()
        with mock.patch.object(self.clock, "sleep", sleep):
            launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "stopped")

    def test_stop_keeps_a_conversation_running_elsewhere_managed(self):
        p = self.running_elsewhere()
        for case in ("current id", "earlier id"):
            with self.subTest(case):
                if case == "earlier id":
                    with sessions.registry(self.cfg) as reg:
                        reg[0].update(sessionId="s-new", previousIds=[SID])
                start = self.clock.now
                with self.assertRaisesRegex(RuntimeError, rf"elsewhere \(pid {p.pid}\).*orchagent retire {KEY}"):
                    launcher.stop(self.cfg, KEY)
                self.assertEqual(self.clock.now, start)  # nothing to wait for
                self.assertEqual(self.entry()["status"], "active")
                self.assertIsNotNone(gate.pre_tool_use(self.cfg, {
                    "session_id": SID, "cwd": str(self.proj), "tool_name": "Bash",
                    "tool_input": {"command": "git push --force origin main"}}))
        p.kill()
        p.wait()
        launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "stopped")

    def test_stop_kills_tmux_session(self):
        with mock.patch.object(launcher, "run", side_effect=AssertionError("ran claude")):
            launcher.stop(self.cfg, KEY)
        self.assertEqual(self.tmux.did("kill"), [("kill", NAME)])
        self.assertEqual(self.entry()["status"], "stopped")

    def test_unattended(self):
        for kind, expected in (("background", True), ("tmux", True), ("desktop", False), ("joined", False)):
            self.assertIs(sessions.unattended({"kind": kind}), expected)
        self.assertIs(sessions.unattended(None), False)

    def test_overview_says_whether_it_runs(self):
        with mock.patch.object(launcher, "run", side_effect=AssertionError("ran claude")):
            self.assertIs(launcher.overview(self.cfg)[0]["running"], True)
            self.tmux.alive = False
            self.assertIs(launcher.overview(self.cfg)[0]["running"], False)


# A stand-in for Claude: runs the hooks its JSON argument lists as its own children, as Claude Code does, and prints
# what each answered. {"run": [program, steps]} starts another program from a shell, as the Bash tool does.
HOOKS = """import json, os, shlex, subprocess, sys
out = []
for step in json.loads(sys.argv[1]):
    if "run" in step:
        program, steps = step["run"]
        line = shlex.join([sys.executable, program, json.dumps(steps)]) + "; true"
        out.append(json.loads(subprocess.run(["bash", "-c", line], capture_output=True, text=True).stdout))
    else:
        r = subprocess.run([sys.executable, HOOK, step["hook_event_name"]], input=json.dumps(step),
                           capture_output=True, text=True)
        out.append(r.stdout + r.stderr)
print(json.dumps(out))
"""


# The same, staying open: one step per line on stdin, one answer per line on stdout.
OPEN_CLAUDE = """import json, subprocess, sys
for line in sys.stdin:
    r = subprocess.run([sys.executable, HOOK, json.loads(line)["hook_event_name"]], input=line,
                       capture_output=True, text=True)
    print(json.dumps(r.stdout + r.stderr), flush=True)
"""


class TwoProcessesTest(SessionBase):
    """One conversation open in orchAgent's tmux and in the user's own terminal, each running the real hooks."""
    NEW = "99999999-2222-4333-8444-555555555555"

    def setUp(self):
        super().setUp()
        hook = SERVER_DIR.parent / "scripts" / "hook.py"
        self.claude.write_text(f"HOOK = {str(hook)!r}\n" + OPEN_CLAUDE)

    def open(self, argv):
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def close():
            p.kill()
            p.communicate()
        self.addCleanup(close)
        self.hook(p, "SessionStart", source="resume")
        return p

    def open_tmux(self):
        spec = self.spec(KEY)
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(json.dumps([sys.executable, str(self.claude)]))
        p = self.open([sys.executable, str(ORCH), "_exec", KEY])

        def kill(name):
            if self.tmux.alive:
                self.exit(p)
            self.tmux.alive = False
        self.tmux.kill = kill
        return p

    def open_terminal(self):
        return self.open([sys.executable, str(self.claude)])

    def hook(self, p, event, sid=SID, **fields):
        p.stdin.write(json.dumps({"hook_event_name": event, "session_id": sid, "cwd": str(self.proj), **fields}) + "\n")
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    def exit(self, p):
        self.hook(p, "SessionEnd", reason="other")
        p.stdin.close()
        p.wait()

    def state(self, sid=SID):
        return sessions.live_get(self.cfg, sid)["state"]

    def check_terminal_survives_a_stop(self, terminal):
        with self.assertRaisesRegex(RuntimeError, rf"elsewhere \(pid {terminal.pid}\)"):
            launcher.stop(self.cfg, KEY)
        self.assertEqual((self.entry()["status"], self.state()), ("active", "idle"))
        self.assertEqual(sessions.live_get(self.cfg, SID)["claudePid"], terminal.pid)
        self.assertIn("permissionDecision", self.hook(terminal, "PreToolUse", tool_name="Bash", tool_input={
            "command": "git push --force origin main"}))
        self.assertIn(f"pid {terminal.pid}", launcher.message(self.cfg, KEY, "hello")["delivery"])
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.tmux.did("start"), [])  # no third one
        self.exit(terminal)
        self.assertEqual(self.state(), "ended")
        launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "stopped")

    def test_stop_with_the_terminal_opened_last(self):
        self.open_tmux()
        self.check_terminal_survives_a_stop(self.open_terminal())

    def test_stop_with_the_terminal_opened_first(self):
        terminal = self.open_terminal()
        self.open_tmux()
        self.check_terminal_survives_a_stop(terminal)

    def test_stop_finds_a_terminal_that_live_state_lost_during_the_kill(self):
        terminal = self.open_terminal()
        self.open_tmux()
        kill = self.tmux.kill

        def killed(name):
            kill(name)
            self.live(state="ended", processes=[])
        self.tmux.kill = killed
        with self.assertRaisesRegex(RuntimeError, rf"elsewhere \(pid {terminal.pid}\)"):
            launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "active")

    def test_a_dead_process_does_not_keep_it_open(self):
        terminal = self.open_terminal()
        tmux = self.open_tmux()
        terminal.kill()  # no SessionEnd
        terminal.wait()
        self.exit(tmux)
        self.assertEqual(self.state(), "ended")
        self.assertIsNone(sessions.running_pid(self.cfg, SID))

    def test_a_normal_stop_and_clear_end_the_conversation(self):
        tmux = self.open_tmux()
        self.hook(tmux, "SessionEnd", reason="clear")
        self.assertEqual(self.state(), "ended")
        self.hook(tmux, "SessionStart", sid=self.NEW, source="clear")
        self.assertEqual((self.state(), self.state(self.NEW)), ("ended", "idle"))
        launcher.stop(self.cfg, KEY)
        self.assertEqual(self.entry()["status"], "stopped")


class SwitchedConversationTest(SessionBase):
    """/clear and /resume in the app give the same process another session id: it stays managed."""
    NEW = "99999999-2222-4333-8444-555555555555"

    def setUp(self):
        super().setUp()
        hook = SERVER_DIR.parent / "scripts" / "hook.py"
        self.sdk = self.t.root / "sdk.py"  # a Claude whose command line doesn't say so
        for script in (self.claude, self.sdk):
            script.write_text(f"HOOK = {str(hook)!r}\n" + HOOKS)

    def step(self, event, sid, **fields):
        return {"hook_event_name": event, "session_id": sid, "cwd": str(self.proj), **fields}

    def push(self, sid):
        return self.step("PreToolUse", sid, tool_name="Bash", tool_input={"command": "git push --force origin main"})

    def run_claude(self, *steps):
        """Run the steps in a process started by `orch _exec`."""
        spec = self.spec(KEY)
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(json.dumps([sys.executable, str(self.claude), json.dumps(steps)]))
        r = subprocess.run([sys.executable, str(ORCH), "_exec", KEY], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_clear_keeps_it_managed_and_gated(self):
        before, _, start, after = self.run_claude(
            self.push(SID), self.step("SessionEnd", SID, reason="clear"),
            self.step("SessionStart", self.NEW, source="clear"), self.push(self.NEW))
        self.assertIn("permissionDecision", before)
        self.assertIn("permissionDecision", after)
        self.assertIn("orchAgent", start)  # the protocol again
        e = self.entry()
        self.assertEqual((e["sessionId"], e["previousIds"]), (self.NEW, [SID]))

    def test_pending_mail_follows_a_clear(self):
        self.post()
        self.run_claude(self.step("SessionEnd", SID, reason="clear"),
                        self.step("SessionStart", self.NEW, source="clear"))
        self.assertEqual([m["text"] for m in mailbox.pending(self.cfg, self.NEW)], ["hello"])
        self.assertEqual(self.pending(), [])
        self.clock.sleep(5)
        tmux_sessions.flush(self.cfg)  # and the session is told about it
        self.assertEqual(self.tmux.actions, [("type", NAME, LINE)])

    def test_hooks_record_which_process_runs_the_conversation(self):
        self.run_claude(self.step("SessionStart", SID))
        live, process = sessions.live_get(self.cfg, SID), self.entry()["process"]
        self.assertEqual({"pid": live["claudePid"], "started": live["claudeStarted"]}, process)

    def test_any_first_hook_call_is_enough(self):
        self.assertIn("permissionDecision", self.run_claude(self.push(self.NEW))[0])
        self.assertEqual(self.entry()["sessionId"], self.NEW)

    def test_resuming_the_earlier_conversation_switches_back(self):
        self.run_claude(self.step("SessionStart", self.NEW, source="clear"), self.step("SessionEnd", self.NEW),
                        self.step("SessionStart", SID, source="resume"), self.step("SessionEnd", self.NEW))
        e = self.entry()
        self.assertEqual((e["sessionId"], e["previousIds"]), (SID, [self.NEW]))

    def test_the_earlier_conversation_in_another_process_does_not_switch_back(self):
        self.run_claude(self.step("SessionStart", self.NEW, source="clear"),
                        {"run": [str(self.claude), [self.step("SessionStart", SID, source="resume")]]})
        self.assertEqual(self.entry()["sessionId"], self.NEW)

    def test_a_claude_started_inside_it_is_not_adopted(self):
        for program in (self.claude, self.sdk):
            with self.subTest(program.name):
                self.assertEqual(self.run_claude({"run": [str(program), [self.push("nested")]]}), [[""]])
                self.assertEqual(self.entry()["sessionId"], SID)

    def lookup(self, sid="other", cwd="/"):
        return sessions.managed_entry(self.cfg, sid, cwd)

    def record(self, **process):
        with sessions.registry(self.cfg) as reg:
            reg[0]["process"] = {"pid": os.getpid(), "started": sessions.process_started(os.getpid()), **process}

    def test_a_reused_pid_does_not_match(self):
        with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
            self.record(started=1)
            self.assertIsNone(self.lookup())
            self.record()
            self.assertEqual(self.lookup()["key"], KEY)

    def test_only_a_hooks_own_session_is_looked_up_by_process(self):
        # `orch decide` run inside a managed session asks about other sessions' ids
        self.record()
        with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
            self.assertIsNone(self.lookup(cwd=None))
        self.assertEqual(self.entry()["sessionId"], SID)

    def test_unmanaged_sessions_stay_unmanaged_without_a_process_walk(self):
        with mock.patch.object(sessions, "claude_ancestor_pid", side_effect=AssertionError("walked")):
            self.assertIsNone(self.lookup())  # nothing recorded
            self.record()
            with sessions.registry(self.cfg) as reg:
                reg[0]["status"] = "stopped"
            self.assertIsNone(self.lookup())
        with sessions.registry(self.cfg) as reg:
            reg[0]["status"] = "active"
        with mock.patch.object(sessions, "claude_ancestor_pid", return_value=None):
            self.assertIsNone(self.lookup())


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmuxTest(Base):
    def test_launch_reaches_the_process(self):
        got = self.t.root / "got.json"
        self.claude.write_text(f"""#!{sys.executable}
import json, os, sys, time
with open({str(got) + ".tmp"!r}, "w") as fh:
    json.dump([sys.argv[1:], os.getcwd(), dict(os.environ)], fh)
os.replace({str(got) + ".tmp"!r}, {str(got)!r})
time.sleep(60)
""")
        socket = os.environ["ORCH_TMUX_SOCKET"]

        def kill_server():
            subprocess.run(["tmux", "-L", socket, "kill-server"], capture_output=True)
            Path(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}", socket).unlink(missing_ok=True)
        self.addCleanup(kill_server)
        prompt = "fix \"it\";\n$HOME `x` é;" + "x" * 50_000
        with mock.patch.object(tmux_sessions, "tmuxctl", tmuxctl), mock.patch.object(launcher, "tmuxctl", tmuxctl), \
                mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            e = launcher.launch(self.cfg, "demo-app", prompt)
            end = time.monotonic() + 10
            while not got.exists() and time.monotonic() < end:
                time.sleep(0.02)
            argv, cwd, env = json.loads(got.read_text())
            self.assertTrue(tmuxctl.exists(e["tmux"]))
            launcher.stop(self.cfg, e["key"])
            self.assertFalse(tmuxctl.exists(e["tmux"]))
        self.assertEqual(argv[-1], launcher.preamble(self.cfg) + prompt)
        self.assertEqual((cwd, env["ORCH_CONFIG"]), (str(self.proj), str(self.t.path)))
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("TMUX", env)


class EndedTest(SessionBase):
    """A session's process that ends with work to do is said once: no hook does."""

    def setUp(self):
        super().setUp()
        self.w = events.Watcher(self.cfg, clock=lambda: self.clock.now, resume=True)
        self.w.poll()

    def die(self, **live):
        self.live(**live)
        self.tmux.alive = False
        tmux_sessions.note_ended(self.cfg, self.clock.now)

    def lines(self):
        out = []
        for _ in range(4):
            tmux_sessions.note_ended(self.cfg, self.clock.now)
            out += self.w.poll()
            self.clock.now += 3600
        return out

    def test_in_the_middle_of_a_turn(self):
        self.die(state="busy", turnStartedAt=self.iso(-60))
        self.assertEqual(self.lines(), [f"STALLED task (demo-app): its process ended in the middle of a turn; `orch send {KEY} -` "
                                        "reopens it"])
        self.assertEqual(sessions.live_get(self.cfg, SID)["state"], "ended")
        with mock.patch.object(tmuxctl, "exists", self.tmux.exists):
            snap = cli.snapshot(self.cfg)[0]
        self.assertEqual((snap["running"], snap["ended"]), (False, "in the middle of a turn"))
        self.assertEqual(len([x for x in events.Watcher(self.cfg).poll() if x.startswith("STALLED")]), 1)  # a new master
        launcher.message(self.cfg, KEY, "go on")
        self.assertNotIn("ended", self.entry())
        self.turn_starts()
        self.tmux.alive = False
        self.assertEqual(len(self.lines()), 1)  # another death is news again

    def test_before_the_first_turn(self):
        (self.cfg.state_dir / "live" / f"{SID}.json").unlink()
        self.tmux.alive = False
        self.assertEqual(self.lines(), [f"STALLED task (demo-app): its process ended before its first turn; nothing to reopen: "
                                        f"find out why, then `orch retire {KEY}` and launch it again"])

    def test_not_while_it_runs_or_starts_or_has_nothing_to_do(self):
        def idle(): self.live(state="idle", turnStartedAt=self.iso(-60), turnEndedAt=self.iso(-50))
        def exists(): self.tmux.alive = True
        def unsure(): self.tmux.gone = lambda name: False
        def process():
            with sessions.registry(self.cfg) as reg:
                reg[0]["process"] = {"pid": os.getpid(), "started": sessions.process_started(os.getpid())}
        def starting():
            self.addCleanup(launcher._wake_lock(self.cfg, KEY).close)
        for case in (idle, exists, unsure, process, starting):
            with self.subTest(case.__name__):
                self.live(state="busy", turnStartedAt=self.iso(-60), turnEndedAt="")
                self.tmux.alive = False
                self.tmux.__dict__.pop("gone", None)
                with sessions.registry(self.cfg) as reg:
                    reg[0].pop("process", None)
                case()
                tmux_sessions.note_ended(self.cfg, self.clock.now)
                self.assertNotIn("ended", self.entry())

    def test_the_user_closing_it_is_not_a_death(self):
        def closed(reason, turn=-60, woken=None, ended=None, **live):
            with sessions.registry(self.cfg) as reg:
                reg[0].pop("ended", None)
                reg[0]["wokenAt"] = woken
            self.live(state="busy", turnStartedAt=turn and self.iso(turn), turnEndedAt="", endedAt="", reason="")
            sessions.session_ended(self.cfg, SID, None, endedAt=ended or store.now(), reason=reason)
            self.tmux.alive = False
            tmux_sessions.note_ended(self.cfg, self.clock.now)
            return self.entry().get("ended")
        for reason in ("prompt_input_exit", "logout"):  # after Escape, for which no Stop hook runs
            self.assertIsNone(closed(reason))
            self.assertIsNotNone(closed(reason, ended=self.iso(-90)))  # an earlier end: this turn began after it
            self.assertIsNotNone(closed(reason, woken=time.time() + 60))
        self.assertIsNotNone(closed("other"))
        self.die(state="busy", turnStartedAt=self.iso(-60), turnEndedAt="", endedAt="", reason="prompt_input_exit")
        self.assertIsNotNone(self.entry().get("ended"))  # killed: no hook ran

    def test_a_death_keeps_the_others_in_the_digest(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({**reg[0], "key": "other", "sessionId": "s-other", "name": "second", "tmux": "orch-other"})
        sessions.live_update(self.cfg, "s-other", state="busy", turnStartedAt=self.iso(-60))
        w = events.Watcher(self.cfg, clock=lambda: self.clock.now, resume=True)
        w.poll()
        with sessions.registry(self.cfg) as reg:
            reg[0]["ended"] = {"at": 1, "how": "in the middle of a turn"}
        w.poll()
        sessions.live_update(self.cfg, "s-other", state="idle", turnEndedAt=self.iso(-5))
        w.poll()
        self.assertEqual(w.digest, {"second (demo-app)": ["turn ended"]})

    def test_several_at_once_are_one_line(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({**reg[0], "key": "other", "sessionId": "s-other", "name": "second", "tmux": "orch-other"})
        sessions.live_update(self.cfg, "s-other", state="busy", turnStartedAt=self.iso(-60))
        self.die(state="busy", turnStartedAt=self.iso(-60))
        lines = self.lines()
        self.assertEqual(len(lines), 1)
        for text in ("STALLED 2 sessions", "task (demo-app)", "second (demo-app)", "orch send other -"):
            self.assertIn(text, lines[0])

    def test_the_user_is_told_once_when_the_master_is_offline(self):
        sessions.master_heartbeat(self.cfg)
        self.die(state="busy", turnStartedAt=self.iso(-60))
        with mock.patch.object(attention, "tmuxctl", self.tmux), mock.patch.object(attention.kitty, "open_tab") as tab, \
                mock.patch.object(attention, "notify", return_value=True) as notify:
            attention.step(self.cfg, self.clock.now)
            notify.assert_not_called()
            (self.cfg.state_dir / "master.json").unlink()
            for k in range(5):
                attention.step(self.cfg, self.clock.now + k * 3600)
        self.assertEqual(notify.call_count, 1)
        self.assertIn("its process ended in the middle of a turn", notify.call_args.args[1])
        tab.assert_not_called()


class DashboardLaunchTest(Base):
    def test_launch_passes_remote_control_choice(self):
        if str(SERVER_DIR) not in sys.path:
            sys.path.insert(0, str(SERVER_DIR))
        import server
        httpd = importlib.reload(server).make_server(self.cfg, port=0, scan=False)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        for extra, expected in (({}, False), ({"rc": True}, True), ({"rc": False}, False)):
            req = urllib.request.Request(base + "/api/launch", method="POST", headers={
                "Content-Type": "application/json", "Origin": base},
                data=json.dumps({"project": "demo-app", "prompt": "x", **extra}).encode())
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(json.loads(r.read())["kind"], "tmux")
            self.assertIs("--remote-control" in self.started_argv(), expected)


class DesktopLaunchNoteTest(Base):
    def test_remote_control_step_follows_the_config(self):
        with store.locked(self.cfg.state_dir / "session-requests.json", []) as reqs:
            reqs.append({"id": "r1", "kind": "launch_desktop", "text": "x", "project": "demo-app", "status": "queued"})
        off = relay.show(self.cfg, "r1")["how"]
        self.assertNotIn("set_remote_control", off)
        self.assertIn("orch relay mark <id> launched", off)
        self.assertIn("set_remote_control(session_id, true)",
                      relay.show(_with(self.cfg, remote_control=True), "r1")["how"])


if __name__ == "__main__":
    unittest.main()
