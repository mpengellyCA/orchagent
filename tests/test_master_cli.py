"""The `orchagent` command: start the master from any folder. A fake `claude` on PATH, a temp HOME, never a real one."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import events, sessions, store

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "orchagent"
ORCHAGENT = PLUGIN / "bin" / "orchagent"
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "pid": os.getpid(),
                         "kitty": os.environ.get("KITTY_LISTEN_ON")}) + "\\n")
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
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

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
        for args in ((), ("--continue",), ("setup",), ("--help",)):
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
        for args in ((), ("--continue",), ("--force",), ("setup",), ("delegate", "--list"), ("attach", "x"), ("watch",),
                     ("--help",)):
            r = self.run_cmd(*args, under=under)
            self.assertEqual(r.returncode, 1, (args, r.stdout, r.stderr))
            self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
            self.assertIn("your own terminal", r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.folder.exists())

    def test_a_session_may_use_its_own_commands(self):
        under = self.stand_in()
        for env in ({}, {"CLAUDECODE": "1"}):
            r = self.run_cmd("pending", under=under, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            for cmd in ("status", "waiting", "blocked", "done", "report", "ask", "whoami", "join", "pending",
                        "snapshot"):
                r = self.run_cmd(cmd, "--help", under=under, env=env)
                self.assertEqual(r.returncode, 0, (cmd, r.stderr))
                self.assertIn(f"usage: orch {cmd}", r.stdout)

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

    def test_a_follower_without_a_process_is_reported(self):
        self.record_master(title="Master")
        lock = events._lock(self.cfg, ".watch.lock")
        self.addCleanup(lock.close)
        self.assert_blocked(self.run_cmd(), "can't tell", "follower", "orchagent --force")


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
