"""The `orchagent` command: start the master from any folder. A fake `claude` on PATH, a temp HOME, never a real one."""
import fcntl
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import config, events, launcher, sessions, store

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "orchagent"
ORCHAGENT = PLUGIN / "bin" / "orchagent"
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys, time
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(),
                         "kitty": os.environ.get("KITTY_LISTEN_ON"), "config": os.environ.get("ORCH_CONFIG")}) + "\\n")
time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", 0)))
sys.exit(int(os.environ.get("FAKE_CLAUDE_EXIT", 0)))
"""
# The tests may themselves run under Claude. This forks and lets the parent exit, so the command's ancestors are
# this helper and init (or systemd), as from the user's own terminal.
DETACH = """
import json, os, subprocess, sys, time
parent = os.getpid()
if os.fork():
    os._exit(0)
while os.getppid() == parent:
    time.sleep(0.005)
r = subprocess.run(sys.argv[1:], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=50)
json.dump([r.returncode, r.stdout, r.stderr], sys.stdout)
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.addCleanup(self.t.__exit__)
        self.cfg, self.root = self.t.cfg, self.t.root
        self.home = self.root / "home"
        fake = self.root / "fakebin" / "claude"
        fake.parent.mkdir()
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(0o755)
        self.home.mkdir()
        self.log = self.root / "claude.log"
        self.folder = self.cfg.state_dir / "master"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CLAUDE", "ORCH_CLAUDE", "KITTY_", "TMUX"))}
        self.env.update(HOME=str(self.home), FAKE_CLAUDE_LOG=str(self.log), ORCH_CONFIG=str(self.t.path),
                        PATH=os.pathsep.join([str(fake.parent), os.environ["PATH"]]))

    def run_cmd(self, *args, exe=ORCHAGENT, env=None, under=()):
        """Run it as from a terminal of the user's; `under`: a chain of parent processes for it."""
        argv = [*map(str, under), str(exe), *args]
        r = subprocess.run([sys.executable, "-c", DETACH, *argv], capture_output=True, text=True, timeout=60,
                           env={**self.env, **(env or {})}, cwd=self.root)
        return subprocess.CompletedProcess(argv, *json.loads(r.stdout))

    def calls(self):
        """The starts of Claude; what `orchagent` itself passes with --settings is in `settings`, not in `argv`."""
        calls = [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []
        for c in calls:
            if c["argv"][:1] == ["--settings"]:
                c["settings"], c["argv"] = json.loads(c["argv"][1]), c["argv"][2:]
        return calls

    def conversation(self):
        d = self.home / ".claude" / "projects" / "".join(
            c if c.isascii() and c.isalnum() else "-" for c in os.path.realpath(self.folder))
        d.mkdir(parents=True)
        (d / "0b9c.jsonl").write_text("{}\n")

    def process(self, stdin=subprocess.DEVNULL, **env):
        """A running process, standing in for a master's Claude."""
        p = subprocess.Popen(["sleep", "60"], cwd=self.root, stdin=stdin, env={**self.env, **env})
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid, sessions.process_started(p.pid)

    def record_master(self, **fields):
        store.write(self.cfg.state_dir / "master.json", fields)


class StartTest(Base):
    def test_starts_claude_in_the_master_folder(self):
        r = self.run_cmd(env={"KITTY_LISTEN_ON": "unix:/tmp/kitty-test"})
        self.assertEqual(r.returncode, 0, r.stderr)
        [c] = self.calls()
        self.assertEqual(c["argv"], ["/orchagent:master"])
        self.assertEqual(c["cwd"], os.path.realpath(self.folder))
        self.assertEqual(c["kitty"], "unix:/tmp/kitty-test")  # `orch watch` records the socket from it
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.home / ".claude.json").exists())  # trust is left to Claude Code
        self.assertTrue(os.access(ORCHAGENT, os.X_OK))

    def test_its_own_commands_need_no_prompt(self):
        self.conversation()
        for args in ((), ("--continue",)):
            self.run_cmd(*args)
            self.assertEqual(list(self.calls()[-1]["settings"]), ["permissions"])
            rules = self.calls()[-1]["settings"]["permissions"]

            self.assertEqual(list(rules), ["allow"])  # an ask rule would hide the hook's text for the user's verbs

            def allowed(command):
                return any(fnmatch.fnmatchcase(f"Bash({command})", r) for r in rules["allow"])
            for command in ("snapshot", "pending", "watch --check", "send s1 hi", "decide p1 allow ok", "answer q1 yes",
                            "launch app task", "expect s1 20 tests", "retire s1 done", "relay show m1"):
                self.assertTrue(allowed("orch " + command), command)
            for command in ("orch user-decide p1 allow yes", "orch user-answer q1 yes", "orch delegate app x",
                            "orch service install", "orch setup", "orchagent setup", "git push"):
                self.assertFalse(allowed(command), command)

    def test_says_which_disabled_rules_stay_on(self):
        self.cfg.policy_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.policy_dir / "policy.toml").write_text('[[rule]]\nname = "floor:orch-control"\ndisabled = true\n')
        r = self.run_cmd()
        self.assertIn("always stay on: floor:orch-control", r.stdout + r.stderr)

    def test_the_record_has_a_title(self):
        self.run_cmd()
        self.assertEqual(store.read(self.cfg.state_dir / "master.json", {})["title"], "orchAgent master")
        self.record_master(title="mine", heartbeatEpoch=1)
        self.run_cmd("--force")
        self.assertEqual(store.read(self.cfg.state_dir / "master.json", {}), {"title": "mine", "heartbeatEpoch": 1})

    def test_an_open_master_folder_is_closed_to_others(self):
        self.folder.mkdir(parents=True)
        self.folder.chmod(0o755)
        self.run_cmd()
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)

    def test_extra_arguments_follow_two_dashes(self):
        self.run_cmd("--", "--model", "opus")
        self.assertEqual(self.calls()[0]["argv"], ["/orchagent:master", "--model", "opus"])
        r = self.run_cmd("--model", "opus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("after `--`", r.stderr)
        r = self.run_cmd("--force", "status")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(len(self.calls()), 1)

    def test_continue(self):
        self.conversation()
        r = self.run_cmd("--continue", "--", "--model", "opus")
        self.assertEqual(r.returncode, 0, r.stderr)
        # the prompt again: a resumed session's monitor tasks aren't restored, and invoking the skill starts it
        self.assertEqual(self.calls()[0]["argv"], ["--continue", "/orchagent:master", "--model", "opus"])
        self.assertEqual(self.calls()[0]["cwd"], os.path.realpath(self.folder))
        self.assertEqual(r.stdout, "")

    def test_continue_without_a_conversation(self):
        r = self.run_cmd("--continue")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["argv"], ["/orchagent:master"])
        self.assertIn("no earlier master conversation", r.stdout)

    def test_refuses_inside_claude(self):
        for args in ((), ("--continue",), ("--help",)):
            r = self.run_cmd(*args, env={"CLAUDECODE": "1"})
            self.assertEqual(r.returncode, 1, args)
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
            self.assertIn("your own terminal", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.folder.exists())

    def stand_in(self):
        """A parent process that looks like Claude, with shells between it and the command."""
        script = self.root / "standin" / "claude"
        script.parent.mkdir(exist_ok=True)
        script.write_text("import subprocess, sys\nsys.exit(subprocess.run(sys.argv[1:]).returncode)\n")
        return [sys.executable, script] + ["/bin/sh", "-c", '"$@"; exit $?', "sh"] * 8

    def test_refuses_under_claude_without_its_variable(self):
        under = self.stand_in()
        for args in ((), ("--continue",), ("--force",), ("delegate", "--list"), ("attach", "x"), ("watch",),
                     ("--help",)):
            r = self.run_cmd(*args, under=under)
            self.assertEqual(r.returncode, 1, (args, r.stdout, r.stderr))
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
            self.assertIn("your own terminal", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.folder.exists())

    def test_setup_works_inside_claude(self):
        """The message about an untrusted folder says to run it, and the user may type it there with `!`."""
        for env, under in (({"CLAUDECODE": "1"}, ()), ({}, self.stand_in())):
            r = self.run_cmd("setup", "--trust-root", str(self.root / "Projects"), "--no-command", under=under, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(config.load(self.t.path).trust_roots, [self.root / "Projects"])

    def test_a_session_may_use_its_own_commands(self):
        under = self.stand_in()
        for env in ({}, {"CLAUDECODE": "1"}):
            r = self.run_cmd("pending", under=under, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            for cmd in ("status", "waiting", "blocked", "done", "report", "ask", "whoami", "join", "pending",
                        "snapshot"):
                r = self.run_cmd(cmd, "--help", under=under, env=env)
                self.assertEqual(r.returncode, 0, (cmd, r.stderr))
                self.assertIn(f"usage: orchagent {cmd}", r.stdout)

    def test_not_set_up(self):
        for args in ((), ("--continue",), ("pending",)):
            r = self.run_cmd(*args, env={"ORCH_CONFIG": str(self.root / "missing.toml")})
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("run `orchagent setup`", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_claude_not_found(self):
        r = self.run_cmd(under=[sys.executable], env={"PATH": str(self.root / "nowhere")})
        self.assertEqual(r.returncode, 2)
        self.assertIn("can't find `claude`", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_continue_with_help_shows_it(self):
        for args in (("--continue", "--help"), ("--force", "-h")):
            r = self.run_cmd(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("usage: orchagent", r.stdout)
        self.assertEqual(self.calls(), [])
        self.run_cmd("--", "--help")  # claude's own
        self.assertEqual(self.calls()[0]["argv"], ["/orchagent:master", "--help"])

    def test_claude_exit_code_passes_through(self):
        self.assertEqual(self.run_cmd(env={"FAKE_CLAUDE_EXIT": "7"}).returncode, 7)

    def test_arguments_reach_claude_unchanged(self):
        args = ["--append-system-prompt", "two  words\nand a second line", "", "--x=a 'b' \"c\"", "--"]
        r = self.run_cmd("--", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["argv"], ["/orchagent:master", *args])

    def in_removed_folder(self):
        gone = self.root / "gone"
        return ["/bin/sh", "-c", 'mkdir "$0" && cd "$0" && rmdir "$0" && exec "$@"', gone]

    def test_from_a_removed_folder(self):
        r = self.run_cmd(under=self.in_removed_folder())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["cwd"], os.path.realpath(self.folder))

    def test_relative_paths_are_resolved_before_the_folder_changes(self):
        rel = self.root / "relbin"
        shutil.copytree(self.root / "fakebin", rel)
        config.write_default(self.t.path, state_dir="state", workspace_roots=[str(self.root / "Projects")])
        r = self.run_cmd(env={"PATH": os.pathsep.join(["relbin", os.environ["PATH"]]), "ORCH_CONFIG": "config.toml"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["cwd"], os.path.realpath(self.folder))
        self.assertEqual(self.calls()[0]["config"], str(self.t.path.resolve()))
        self.conversation()
        self.run_cmd("--continue", env={"ORCH_CONFIG": "config.toml"})
        self.assertEqual(self.calls()[1]["argv"][0], "--continue")

    def test_help(self):
        r = self.run_cmd("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for text in ("--continue", "--force", "-- ", "orch"):
            self.assertIn(text, r.stdout)
        self.assertEqual(self.calls(), [])

    def test_passes_other_commands_through(self):
        r = self.run_cmd("delegate", "demo-app", "merge  wip 'branches' \"yourself\"")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("merge  wip 'branches' \"yourself\"", self.run_cmd("delegate", "--list").stdout)
        self.assertEqual(self.run_cmd("delegate", "demo-app").returncode, 2)  # orch's exit code
        self.assertEqual(self.calls(), [])

    def test_setup_passes_through_before_a_config_exists(self):
        env = {"ORCH_CONFIG": str(self.root / "new.toml")}
        r = self.run_cmd("setup", "--state-dir", str(self.root / "s2"), "--no-command", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "new.toml").exists())


class LiveMasterTest(Base):
    def assert_blocked(self, r, *texts):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        for text in texts:
            self.assertIn(text, r.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_live_master_blocks_a_second(self):
        pid, started = self.process()
        self.record_master(claudePid=pid, claudeStarted=started)  # no heartbeat: the process decides
        for args in ((), ("--continue",)):
            self.assert_blocked(self.run_cmd(*args), "already running", str(pid), str(self.root), "no terminal")

    def test_a_live_master_in_a_terminal_is_named(self):
        ours, theirs = os.openpty()
        self.addCleanup(os.close, ours)
        self.addCleanup(os.close, theirs)
        pid, started = self.process(stdin=theirs, KITTY_WINDOW_ID="7")
        self.record_master(claudePid=pid, claudeStarted=started)
        self.assert_blocked(self.run_cmd(), f"terminal {os.ttyname(theirs)} (Kitty window 7)")

    def test_no_window_is_named_for_a_process_without_a_terminal(self):
        pid, started = self.process(KITTY_WINDOW_ID="7")  # inherited, e.g. by an app started from Kitty
        self.record_master(claudePid=pid, claudeStarted=started)
        r = self.run_cmd()
        self.assert_blocked(r, "no terminal")
        self.assertNotIn("Kitty", r.stderr)

    def test_force_starts_anyway(self):
        pid, started = self.process()
        self.record_master(claudePid=pid, claudeStarted=started)
        r = self.run_cmd("--force")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["argv"], ["/orchagent:master"])

    def test_force_does_not_hide_an_earlier_start(self):
        self.record = self.cfg.state_dir / "master-start.json"
        pid, started = self.process()
        gone = {"pid": 999999999, "started": 1}
        store.write(self.record, {"pid": pid, "started": started, "others": [gone]})
        for _ in range(2):
            self.assertEqual(self.run_cmd("--force").returncode, 0)
            self.assertEqual(json.loads(self.record.read_text())["others"], [{"pid": pid, "started": started}])
        self.log.unlink()
        self.assert_blocked(self.run_cmd(), "already running", str(pid))

    def test_a_stale_master_does_not(self):
        pid, started = self.process()
        gone = subprocess.Popen(["true"])
        gone.wait()
        for record in ({"claudePid": gone.pid, "claudeStarted": 1},
                       {"claudePid": pid, "claudeStarted": started - 1}):  # the pid is someone else's now
            # a heartbeat from a moment ago
            sessions.master_heartbeat(self.cfg, record)
            r = self.run_cmd()
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls()), 2)

    def test_an_old_record_without_a_process_or_a_heartbeat_does_not(self):
        self.record_master(title="Master", heartbeatEpoch=1000.0)
        self.assertEqual(self.run_cmd().returncode, 0)

    def test_a_heartbeat_without_a_process_is_reported(self):
        sessions.master_heartbeat(self.cfg, {"claudePid": None, "claudeStarted": None})
        self.assert_blocked(self.run_cmd(), "can't tell", "orchagent --force")

    def test_a_follower_left_by_a_dead_master_is_warned_about(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        sessions.master_heartbeat(self.cfg, {"claudePid": gone.pid, "claudeStarted": 1})
        lock = events._lock(self.cfg, ".watch.lock")
        self.addCleanup(lock.close)
        r = self.run_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertIn("warning", r.stderr)
        self.assertIn(f"process {os.getpid()}", r.stderr)  # the follower, as master.json names it
        self.assertEqual(len(self.calls()), 1)

    def test_a_follower_without_a_process_is_reported(self):
        self.record_master(title="Master")
        lock = events._lock(self.cfg, ".watch.lock")
        self.addCleanup(lock.close)
        self.assert_blocked(self.run_cmd(), "can't tell", "follower", "orchagent --force")


class TwoStartsTest(Base):
    """A new master writes master.json only once its `orch watch` runs: until then the start itself is recorded."""

    def setUp(self):
        super().setUp()
        self.env["FAKE_CLAUDE_SLEEP"] = "4"
        self.record = self.cfg.state_dir / "master-start.json"

    def in_background(self, results, *args):
        t = threading.Thread(target=lambda: results.append(self.run_cmd(*args)))
        t.start()
        return t

    def wait_for_claude(self):
        for _ in range(400):
            if self.calls():
                return
            time.sleep(0.02)
        self.fail("claude didn't start")

    def test_a_second_start_a_moment_later(self):
        first = []
        t = self.in_background(first)
        self.wait_for_claude()
        time.sleep(1)
        r = self.run_cmd(env={"FAKE_CLAUDE_SLEEP": "0"})
        t.join()
        self.assertEqual(first[0].returncode, 0, first[0].stderr)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"already running: Claude process {self.calls()[0]['pid']}", r.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_two_starts_at_the_same_instant(self):
        self.env["FAKE_CLAUDE_SLEEP"] = "2"
        for _ in range(3):
            results = []
            for t in [self.in_background(results), self.in_background(results)]:
                t.join()
            self.assertEqual(sorted(r.returncode for r in results), [0, 1], [r.stderr for r in results])
            self.assertEqual(len(self.calls()), 1)
            self.log.unlink()

    def test_the_record_does_not_keep_the_lock(self):
        first = []
        t = self.in_background(first)
        self.wait_for_claude()
        with open(self.cfg.state_dir / ".master-start.json.lock") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises while the exec'd claude holds it
        r = self.run_cmd("--force", env={"FAKE_CLAUDE_SLEEP": "0"})
        t.join()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.record.read_text())["pid"], self.calls()[1]["pid"])  # --force records too

    def test_a_stale_record_is_ignored(self):
        pid, started = self.process()
        for record in ({"pid": pid, "started": started - 1}, {"pid": 999999999, "started": 1}, [], None, "s",
                       {"pid": [2], "started": "soon"}):
            store.write(self.record, record)
            r = self.run_cmd(env={"FAKE_CLAUDE_SLEEP": "0"})
            self.assertEqual(r.returncode, 0, (record, r.stderr))

    def test_a_failed_exec_removes_the_record(self):
        broken = self.root / "broken" / "claude"
        broken.parent.mkdir()
        broken.write_text("#!/nonexistent/interpreter\n")
        broken.chmod(0o755)
        r = self.run_cmd(env={"PATH": str(broken.parent)}, under=[sys.executable])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("can't run", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(self.record.exists())


class DamagedMasterFileTest(Base):
    DAMAGED = ("[]", "null", '"s"', "7", "{", '{"heartbeatEpoch":"soon"}', '{"heartbeatEpoch":NaN}',
               '{"heartbeatEpoch":Infinity}', '{"heartbeatEpoch":1,"pid":[2]}', '{"heartbeatEpoch":1,"pid":"x"}',
               '{"heartbeatEpoch":[1],"heartbeat":{"a":1}}', '{"claudePid":[2],"claudeStarted":"x"}',
               '{"claudePid":1e999,"claudeStarted":1e999}')

    def write(self, text):
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.state_dir / "master.json").write_text(text)

    def test_reading_it(self):
        for text in self.DAMAGED:
            self.write(text)
            self.assertFalse(sessions.master_alive(self.cfg), text)
            self.assertFalse(sessions.is_master(self.cfg, "s1"), text)
        self.write('{"heartbeatEpoch": %f, "pid": [2]}' % time.time())  # a fresh heartbeat still counts
        self.assertTrue(sessions.master_alive(self.cfg))

    def test_starting_over_it(self):
        for text in self.DAMAGED:
            self.write(text)
            r = self.run_cmd()
            self.assertEqual(r.returncode, 0, (text, r.stderr))

    def test_the_follower_writes_over_it(self):
        for text in ("[]", "null", '"s"'):
            self.write(text)
            sessions.master_heartbeat(self.cfg, {"claudePid": 5})
            self.assertEqual(store.read(self.cfg.state_dir / "master.json", {})["claudePid"], 5)


class ClaudeProcessTest(unittest.TestCase):
    CLAUDE = (
        ["claude"], ["claude", "--resume", "x"], ["claude bg-spare", "--bg-spare", "/tmp/x.sock"],
        ["claude bg-pty-host", "--bg-pty-host"], ["/home/u/.local/bin/claude", "daemon", "run"],
        ["/home/u/.local/share/claude/versions/2.1.356", "--resume", "/x.jsonl"],  # a background session's process
        ["/home/u/.config/Claude/claude-code/2.1.345/6a14abf06806/claude", "--output-format", "stream-json"],
        ["/home/u/.claude/remote/ccd-cli/2.1.354-1fe26167134f", "--verbose"],  # the desktop app, remote
        ["/usr/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe"],
        ["/nix/store/abc/bin/.claude-wrapped"],
        ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"],
        ["/usr/bin/node", "--max-old-space-size=8192", "/x/@anthropic-ai/claude-code/cli.js", "-p"],
        ["node", "--require", "/x/hook.js", "/x/@anthropic-ai/claude-code/cli.js"],
        ["node", "/x/@anthropic-ai/claude-agent-sdk/cli.js"], ["bun", "/home/u/.bun/bin/claude"],
        ["node", "/usr/local/bin/claude"], ["/usr/bin/python3.14", "/tmp/standin/claude", "x"],
        ["/bin/bash", "-e", "/opt/wrappers/claude"], ["/bin/sh", "/opt/wrappers/claude", "-c"],
    )
    OTHER = (
        [], ["bash"], ["/usr/bin/bash", "/home/u/bin/claude-tools"], ["sh", "/home/u/claude-tools/run.sh"],
        ["/usr/bin/vim", "/home/u/Dev/claude"], ["code", "claude"], ["claude-tools"], ["/x/claude-start.sh"],
        ["bash", "-c", "cd /home/u/claude"], ["bash", "-lc", "cd /home/u/claude"], ["python3", "-m", "claude"],
        ["node", "-e", "require('/x/claude')"], ["node", "/x/claude-tools/cli.js"],
        ["/home/u/.local/bin/claude-desktop"], ["/opt/claude-desktop/electron", "/opt/claude-desktop/app.asar"],
        ["/home/u/.claude/remote/srv/b1ed/server", "--serve"], ["tmux", "-L", "claude"],
        ["kitty", "--directory", "/home/u/claude"],
    )

    def test_every_real_form_and_no_other(self):
        for argv in self.CLAUDE:
            self.assertTrue(sessions.is_claude_process(argv), argv)
        for argv in self.OTHER:
            self.assertFalse(sessions.is_claude_process(argv), argv)

    def test_the_program_file_counts_too(self):  # a link or a rewritten name in the arguments
        self.assertTrue(sessions.is_claude_process(["cc"], "/home/u/.local/share/claude/versions/2.1.356"))
        self.assertTrue(sessions.is_claude_process(["cc"], "/home/u/.local/share/claude/versions/2.1.356 (deleted)"))
        self.assertFalse(sessions.is_claude_process(["cc"], "/usr/bin/bash"))

    def test_the_configured_program_counts_too(self):
        with TempConfig() as t:
            real, link = t.root / "opt" / "cc-next", t.root / "bin" / "cc"
            real.parent.mkdir()
            link.parent.mkdir()
            real.write_text("#!/bin/sh\n")
            real.chmod(0o755)
            link.symlink_to(real)
            config.write_default(t.path, claude_bin=str(link), state_dir=str(t.root / "state"))
            env = {k: v for k, v in os.environ.items() if k != "ORCH_CLAUDE"}
            with mock.patch.dict(os.environ, env, clear=True):
                for argv, exe in ((["cc"], str(real)), ([str(link)], ""), (["cc"], f"{real} (deleted)"),
                                  (["/bin/sh", str(real), "-c"], "/usr/bin/bash")):
                    self.assertTrue(sessions.is_claude_process(argv, exe), argv)
                for argv, exe in ((["cc"], "/usr/bin/bash"), (["vim", str(real)], "/usr/bin/vim"),
                                  (["sh", "-c", str(real)], "/usr/bin/bash"), ([], "")):
                    self.assertFalse(sessions.is_claude_process(argv, exe), argv)
                t.path.write_text("[[[")
                self.assertFalse(sessions.is_claude_process(["cc"], str(real)))

    def test_the_walk_finds_it(self):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d) / "share" / "claude" / "versions" / "9.9.9"
            fake.parent.mkdir(parents=True)
            fake.symlink_to(shutil.which("sh"))
            code = ("import sys; sys.path.insert(0, sys.argv[1]); from orchagent import sessions; "
                    "print(sessions.claude_ancestor_pid(max_depth=1))")
            p = subprocess.run([str(fake), "-c", 'echo $$; "$@"; exit $?', "sh", sys.executable, "-c", code,
                                str(PLUGIN / "lib")], capture_output=True, text=True, timeout=30)
            own, found = p.stdout.split()
            self.assertEqual(found, own, p.stderr)


class WordingTest(Base):
    def test_the_users_command_is_called_orchagent(self):
        """`orch` isn't on the user's PATH."""
        r = self.run_cmd("attach", "--help")
        self.assertIn("usage: orchagent attach", r.stdout)
        r = self.run_cmd("retire", "nobody")
        self.assertTrue(r.stderr.startswith("orchagent retire: "), r.stderr)
        self.assertIn("`orchagent setup`", self.t.path.read_text())
        for f in ("server/web/app.js", "server/web/index.html", "server/server.py", "templates/config.default.toml"):
            self.assertNotRegex((PLUGIN / f).read_text(), r"orch (attach|setup|pending|retire|service)\b", f)
        self.assertIn("`orchagent setup --trust-root", launcher.NOT_TRUSTED)


class HealTest(Base):
    def test_a_session_in_the_master_folder_repairs_current(self):
        home_cache = self.home / ".claude" / "plugins" / "cache" / "m" / "orchagent" / "2"
        for d in ("lib", "scripts", "templates", "skills"):
            shutil.copytree(PLUGIN / d, home_cache / d, ignore=shutil.ignore_patterns("__pycache__"))
        current = self.cfg.state_dir / "current"
        current.parent.mkdir(parents=True, exist_ok=True)
        current.symlink_to(self.root / "deleted-version")
        self.folder.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([sys.executable, str(home_cache / "scripts" / "hook.py"), "SessionStart"],
                           input=json.dumps({"session_id": "s1", "cwd": str(self.folder)}), capture_output=True,
                           text=True, env=self.env, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(current.resolve(), home_cache.resolve())
        self.assertEqual(sessions.live_get(self.cfg, "s1"), {})  # still not a session it reports on


class LinkTest(Base):
    def setUp(self):
        super().setUp()
        del self.env["ORCH_CONFIG"]  # the default config under the temp HOME
        self.bin = self.home / ".local" / "bin"
        self.link = self.bin / "orchagent"
        self.state = self.home / ".local" / "share" / "orchagent"

    def setup_cmd(self, *args, root=PLUGIN, **kw):
        return self.run_cmd("setup", *args, exe=root / "bin" / "orch", **kw)

    def copy(self, path):
        for d in ("bin", "lib", "templates"):
            shutil.copytree(PLUGIN / d, path / d, ignore=shutil.ignore_patterns("__pycache__"))
        return path

    def point(self, root):
        current = self.state / "current"
        current.parent.mkdir(parents=True, exist_ok=True)
        current.unlink(missing_ok=True)
        current.symlink_to(root)

    def test_setup_installs_the_link(self):
        r = self.setup_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(self.link), str(self.state / "current" / "bin" / "orchagent"))
        self.assertEqual((self.state / "current").resolve(), PLUGIN)
        self.assertIn(f"command: {self.link}", r.stdout)
        self.assertIn(f"{self.bin} isn't on your PATH", r.stdout)
        r = self.setup_cmd(env={"PATH": f"{self.env['PATH']}{os.pathsep}{self.bin}"})  # a rerun
        self.assertIn(f"command: {self.link}", r.stdout)
        self.assertNotIn("PATH", r.stdout)
        r = self.run_cmd(exe=self.link)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls()[0]["cwd"], os.path.realpath(self.state / "master"))

    def test_setup_without_the_command(self):
        r = self.setup_cmd("--no-command")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.lexists(self.link))
        self.assertFalse(os.path.lexists(self.state / "current"))
        self.assertNotIn("command:", r.stdout)

    def test_setup_keeps_a_foreign_file(self):
        self.bin.mkdir(parents=True)
        self.link.write_text("mine\n")
        r = self.setup_cmd()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.link.read_text(), "mine\n")
        self.assertIn("not installed", r.stdout)
        self.link.unlink()
        # a link to another install's command, or anywhere else, is someone else's too
        for target in ("/usr/bin/true", str(self.root / "other" / "current" / "bin" / "orchagent")):
            self.link.symlink_to(target)
            r = self.setup_cmd()
            self.assertEqual(os.readlink(self.link), target)
            self.assertIn("not installed", r.stdout)
            self.link.unlink()

    def test_setup_moves_its_link_with_the_state_folder(self):
        self.setup_cmd()
        r = self.setup_cmd("--state-dir", str(self.root / "s2"))
        self.assertIn(f"command: {self.link}", r.stdout)
        self.assertEqual(os.readlink(self.link), str(self.root / "s2" / "current" / "bin" / "orchagent"))

    def test_setup_repairs_a_dangling_current(self):
        self.point(self.root / "removed-version")
        self.setup_cmd()
        self.assertEqual((self.state / "current").resolve(), PLUGIN)

    def test_setup_leaves_a_working_current(self):
        v1 = self.copy(self.root / "v1")
        self.point(v1)
        r = self.setup_cmd()
        self.assertEqual((self.state / "current").resolve(), v1.resolve())
        self.assertIn(f"command: {self.link}", r.stdout)

    def test_an_older_version_without_the_command(self):
        old = self.root / "old"
        (old / "bin").mkdir(parents=True)
        self.point(old)
        r = self.setup_cmd()  # from a checkout: the running dashboard isn't moved
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.state / "current").resolve(), old.resolve())
        self.assertIn("orch service install", r.stdout)
        self.assertFalse(os.path.lexists(self.link))
        new = self.copy(self.home / ".claude" / "plugins" / "cache" / "m" / "orchagent" / "2")
        r = self.setup_cmd(root=new)  # an installed copy: the newer one takes over
        self.assertEqual((self.state / "current").resolve(), new.resolve())
        self.assertIn(f"command: {self.link}", r.stdout)

    def test_runs_through_the_link_after_an_update(self):
        v1 = self.copy(self.root / "v1")
        v2 = self.copy(self.root / "v2")
        self.setup_cmd(root=v1)
        with open(v2 / "lib" / "orchagent" / "master_cli.py", "a") as fh:
            fh.write('\nHELP = "this is version two"\n')
        self.point(v2)
        shutil.rmtree(v1)
        r = self.run_cmd("--help", exe=self.link)
        self.assertEqual(r.stdout.strip(), "this is version two", r.stderr)

    def test_a_removed_plugin_gives_a_short_message(self):
        v1 = self.copy(self.root / "v1")
        self.setup_cmd(root=v1)
        shutil.rmtree(v1 / "lib")
        r = self.run_cmd(exe=self.link)
        self.assertEqual(r.returncode, 1)
        self.assertIn("/orchagent:setup", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
