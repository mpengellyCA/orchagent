"""tmuxctl against a real tmux server on a private socket (orchtest-<pid>), with small scripts drawing the panes."""
import json
import os
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (adds lib to sys.path)
from orchagent import tmuxctl

SOCKET = f"orchtest-{os.getpid()}"
RULE = "─" * 30

# draws argv[1] with the cursor left at row argv[2], column argv[3] (0-based), then stays
DRAW = """import sys, time
text, row, col = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
sys.stdout.buffer.write(("\\x1b[2J\\x1b[H" + text.replace("\\n", "\\r\\n") + f"\\x1b[{row + 1};{col + 1}H").encode())
sys.stdout.flush()
time.sleep(60)
"""


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TmuxTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"ORCH_TMUX_SOCKET": SOCKET})
        patch.start()
        self.addCleanup(patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.addCleanup(self.kill_server)  # runs first, and also when the test fails

    def kill_server(self):
        _, path = tmuxctl.tmux("display-message", "-p", "#{socket_path}")
        subprocess.run(["tmux", "-L", SOCKET, "kill-server"], capture_output=True)
        if path.strip().endswith("/" + SOCKET):
            Path(path.strip()).unlink(missing_ok=True)

    def script(self, name, body):
        path = self.dir / name
        path.write_text(body)
        return str(path)

    def start(self, argv, name="orch-t", env=None):
        tmuxctl.new_session(name, str(self.dir), argv, env or {})

    def draw(self, text, row, col, name="orch-t"):
        self.start([sys.executable, self.script("draw.py", DRAW), text, str(row), str(col)], name)
        first = re.sub(r"\x1b\[[0-9;]*m", "", text.split("\n")[row]).strip()

        def drawn():
            code, out = tmuxctl.tmux("display-message", "-p", "-t", f"={name}:", "#{cursor_x} #{cursor_y}")
            return code == 0 and out.split() == [str(col), str(row)] and first in tmuxctl.pane_text(name)
        wait_for(drawn)

    def dump(self, argv_tail, env=None):
        """Run a script that writes its argv, cwd and environment to a file, and return them."""
        out = self.dir / "out.json"
        body = ("import json, os, sys\n"
                f"with open({str(out) + '.tmp'!r}, 'w') as fh:\n"
                "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'env': dict(os.environ)}, fh)\n"
                f"os.replace({str(out) + '.tmp'!r}, {str(out)!r})\n")
        self.start([sys.executable, self.script("dump.py", body), *argv_tail], env=env)
        wait_for(out.exists)
        return json.loads(out.read_text())

    def test_available(self):
        self.assertTrue(tmuxctl.available())
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertFalse(tmuxctl.available())

    def test_new_session_runs_argv(self):
        args = ["two words", "it's \"quoted\"", "$HOME", "#{session_name}", "ends;", "ends\\;", ";", "-n", "a\nb"]
        got = self.dump(args, env={"ORCH_X": "semi; $HOME;"})
        self.assertEqual(got["argv"], args)
        self.assertEqual(got["env"]["ORCH_X"], "semi; $HOME;")
        self.assertEqual(os.path.realpath(got["cwd"]), os.path.realpath(self.dir))

    def test_single_argument_is_not_a_shell_line(self):
        out = self.dir / "ran here"
        program = self.dir / "a program; $HOME"
        program.write_text(f"#!/bin/sh\n: > '{out}'\n")
        program.chmod(0o755)
        self.start([str(program)])
        wait_for(out.exists)

    def test_new_session_failure_raises(self):
        self.start(["sleep", "60"])
        with self.assertRaises(RuntimeError):
            self.start(["sleep", "60"])  # duplicate name
        with self.assertRaises(RuntimeError):
            tmuxctl.new_session("orch-u", str(self.dir / "missing"), ["sleep", "60"], {})

    def test_ignores_callers_tmux(self):
        with mock.patch.dict(os.environ, {"TMUX": "/nonexistent/other,1,0", "TMUX_PANE": "%9"}):
            got = self.dump([])
            self.assertIn(f"/{SOCKET},", got["env"]["TMUX"])

    def fake_systemd_run(self, body):
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "systemd-run"
        stub.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.dir}/systemd-run.log'\n{body}\n")
        stub.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})

    def test_server_start_goes_through_systemd_run_once(self):
        with self.fake_systemd_run('shift 4\nexec "$@"'):
            self.start(["sleep", "60"], "orch-a")
            self.start(["sleep", "60"], "orch-b")
        log = (self.dir / "systemd-run.log").read_text().splitlines()
        self.assertEqual(len(log), 1)
        self.assertTrue(log[0].startswith("--user --scope --quiet --expand-environment=no tmux "), log[0])
        self.assertTrue(tmuxctl.exists("orch-b"))

    def test_failing_systemd_run_falls_back(self):
        with self.fake_systemd_run("exit 1"):
            self.start(["sleep", "60"])
        self.assertTrue((self.dir / "systemd-run.log").exists())
        self.assertTrue(tmuxctl.exists("orch-t"))

    def test_server_settings(self):
        with mock.patch.dict(os.environ, {"ORCH_BIN": "/opt/or ch/bin/orch"}):
            self.start(["sleep", "60"])
        option = lambda *a: tmuxctl.tmux("show-options", *a)[1].strip()
        self.assertEqual(option("-gv", "mouse"), "on")
        self.assertEqual(option("-sv", "focus-events"), "on")
        self.assertEqual(option("-sv", "extended-keys"), "on")
        self.assertEqual(option("-gv", "history-limit"), "50000")
        self.assertIn("xterm-kitty:RGB", option("-s", "terminal-features"))
        binding = tmuxctl.tmux("list-keys", "-T", "root", "F8")[1]
        for part in ("display-popup", "-E", "90%", "70%", "'/opt/or ch/bin/orch' request"):
            self.assertIn(part, binding)

    def test_binding_defaults_to_this_plugins_orch(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ORCH_BIN", None)
            self.start(["sleep", "60"])
        orch = Path(tmuxctl.__file__).resolve().parents[2] / "bin" / "orch"
        self.assertIn(str(orch), tmuxctl.tmux("list-keys", "-T", "root", "F8")[1])

    def test_ready_on_empty_prompt(self):
        self.draw(f"{RULE}\n❯ \n{RULE}", 1, 2)
        self.assertTrue(tmuxctl.ready_for_input("orch-t"))

    def test_ready_with_non_breaking_space_in_c_locale(self):
        self.draw(f"{RULE}\n❯\u00a0\n{RULE}", 1, 2)
        with mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C"}):
            self.assertTrue(tmuxctl.ready_for_input("orch-t"))

    def test_ready_ignores_placeholder(self):
        # as Claude Code 2.1.355 draws it
        self.draw(f'{RULE}\n\x1b[39m❯\u00a0\x1b[2mTry "how does <filepath> work?"\x1b[0m\n{RULE}', 1, 2)
        self.assertTrue(tmuxctl.ready_for_input("orch-t"))

    def test_ready_with_placeholder_when_dim_carries_over_from_the_line_above(self):
        self.draw(f'\x1b[2m{RULE}\n\x1b[22m❯ \x1b[2mTry "x"\x1b[0m\n{RULE}', 1, 2)
        self.assertTrue(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_with_draft_cursor_home(self):
        self.draw(f"{RULE}\n\x1b[39m❯\u00a0fix the thing\n{RULE}", 1, 2)
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_with_other_styling(self):
        rows = {"partly dim": "\x1b[2mfix\x1b[0m the", "coloured": "\x1b[38;5;2mfix\x1b[0m",
                "true colour": "\x1b[38;2;2;2;2mfix\x1b[0m", "dim and coloured": "\x1b[2;31mfix\x1b[0m",
                "reverse": "\x1b[7mfix\x1b[0m"}
        for i, (case, row) in enumerate(rows.items()):
            with self.subTest(case):
                self.draw(f"{RULE}\n❯ {row}\n{RULE}", 1, 2, name=f"orch-{i}")
                self.assertFalse(tmuxctl.ready_for_input(f"orch-{i}"))

    def test_not_ready_with_draft(self):
        self.draw(f"{RULE}\n❯ fix the\n{RULE}", 1, 9)
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_with_dialog(self):
        self.draw("Do you want to proceed?\n ❯ 1. Yes\n   2. No", 1, 2)
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_in_copy_mode(self):
        self.draw(f"{RULE}\n❯ \n{RULE}", 1, 2)
        tmuxctl.tmux("copy-mode", "-t", "=orch-t:")
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_without_session_or_tmux(self):
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))  # no server
        self.draw(f"{RULE}\n❯ \n{RULE}", 1, 2)
        self.assertFalse(tmuxctl.ready_for_input("orch-gone"))
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}):
            self.assertFalse(tmuxctl.ready_for_input("orch-t"))
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("tmux", 10)):
            self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_busy_on_screen(self):
        self.draw("✻ Working… (esc to interrupt)", 0, 0)
        self.assertTrue(tmuxctl.busy_on_screen("orch-t"))
        self.draw(f"{RULE}\n❯ \n{RULE}", 1, 2, name="orch-idle")
        self.assertFalse(tmuxctl.busy_on_screen("orch-idle"))
        self.assertFalse(tmuxctl.busy_on_screen("orch-gone"))

    def reader(self, raw=False):
        """A session that records the first line it receives at a prompt box (or, raw, the first key)."""
        out, ready = self.dir / "got", self.dir / "reading"
        read = ("tty.setraw(0); open(READY, 'w').close(); data = os.read(0, 100)" if raw else
                "sys.stdout.buffer.write('\\x1b[2J\\x1b[H❯\\u00a0'.encode()); sys.stdout.flush()\n"
                "open(READY, 'w').close(); data = sys.stdin.buffer.readline()")
        body = ("import os, sys, tty\n"
                f"READY = {str(ready)!r}\n"
                f"{read}\n"
                f"with open({str(out) + '.tmp'!r}, 'wb') as fh:\n    fh.write(data)\n"
                f"os.replace({str(out) + '.tmp'!r}, {str(out)!r})\n")
        self.start([sys.executable, self.script("read.py", body)])
        wait_for(ready.exists)
        if not raw:
            wait_for(lambda: tmuxctl.ready_for_input("orch-t"))
        return out

    def test_type_line_exact(self):
        out = self.reader()
        self.assertTrue(tmuxctl.type_line("orch-t", tmuxctl.LINE))
        wait_for(out.exists)
        self.assertEqual(tmuxctl.LINE, "[orchAgent] You have a message.")
        self.assertEqual(out.read_text(), tmuxctl.LINE + "\n")

    def test_type_line_is_literal(self):
        out = self.reader()
        text = "-l Enter C-c $HOME 'é' ;"
        self.assertTrue(tmuxctl.type_line("orch-t", text))
        wait_for(out.exists)
        self.assertEqual(out.read_text(), text + "\n")

    def test_type_line_never_presses_enter_on_a_dialog(self):
        out, ready = self.dir / "got", self.dir / "reading"
        body = ("import os, sys, tty\n"
                "def show(text):\n"
                "    sys.stdout.buffer.write(('\\x1b[2J\\x1b[H' + text).encode()); sys.stdout.flush()\n"
                "tty.setraw(0)\n"
                "show('❯\\u00a0')\n"
                f"open({str(ready)!r}, 'w').close()\n"
                "while True:\n"
                "    data = os.read(0, 100)\n"
                f"    with open({str(out)!r}, 'ab') as fh:\n"
                "        fh.write(data)\n"
                "    show(' ❯ 1. Yes\\r\\n   2. No\\x1b[1;3H')\n")
        self.start([sys.executable, self.script("dialog.py", body)])
        wait_for(ready.exists)
        wait_for(lambda: tmuxctl.ready_for_input("orch-t"))
        self.assertFalse(tmuxctl.type_line("orch-t", tmuxctl.LINE))
        tmuxctl.tmux("send-keys", "-t", "=orch-t:", "-l", "Z")  # anything sent before this has arrived too
        wait_for(lambda: out.read_bytes().endswith(b"Z"))
        self.assertEqual(out.read_bytes(), (tmuxctl.LINE + "Z").encode())

    def test_type_line_fails_on_a_tmux_error(self):
        with mock.patch.object(tmuxctl, "tmux", return_value=(1, "no")) as run:
            self.assertFalse(tmuxctl.type_line("orch-t", "x"))
        self.assertEqual(run.call_count, 1)

    def test_escape(self):
        out = self.reader(raw=True)
        tmuxctl.escape("orch-t")
        wait_for(out.exists)
        self.assertEqual(out.read_bytes(), b"\x1b")

    def test_attached(self):
        self.start(["sleep", "60"])
        self.assertFalse(tmuxctl.attached("orch-t"))
        master, slave = pty.openpty()
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        client = subprocess.Popen(["tmux", "-L", SOCKET, "attach", "-t", "=orch-t"], stdin=slave, stdout=slave,
                                  stderr=slave, env=dict(env, TERM="xterm"), start_new_session=True)
        os.close(slave)

        def drain():
            try:
                while os.read(master, 4096):
                    pass
            except OSError:
                pass
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            wait_for(lambda: tmuxctl.attached("orch-t"))
        finally:
            client.kill()
            client.wait()
            reader.join(5)
            os.close(master)

    def test_exists_is_exact(self):
        self.start(["sleep", "60"], "orch-ab")
        self.assertTrue(tmuxctl.exists("orch-ab"))
        self.assertFalse(tmuxctl.exists("orch-a"))
        self.assertFalse(tmuxctl.attached("orch-a"))
        self.assertEqual(tmuxctl.pane_text("orch-a"), "")

    def test_kill_is_exact(self):
        self.start(["sleep", "60"], "orch-ab")
        self.start(["sleep", "60"], "orch-other")
        tmuxctl.kill("orch-a")
        self.assertTrue(tmuxctl.exists("orch-ab"))
        tmuxctl.kill("orch-ab")
        self.assertFalse(tmuxctl.exists("orch-ab"))
        self.assertTrue(tmuxctl.exists("orch-other"))

    def test_set_status(self):
        self.start(["sleep", "60"], "orch-ab")
        self.start(["sleep", "60"], "orch-other")
        status = lambda name: tmuxctl.tmux("display-message", "-p", "-t", f"={name}:", "#{T:status-right}")[1].rstrip("\n")
        other = status("orch-other")
        tmuxctl.set_status("orch-ab", "p42 needs you: F8 #{pid} 100%;")
        self.assertEqual(status("orch-ab"), "p42 needs you: F8 #{pid} 100%;")
        self.assertEqual(status("orch-other"), other)
        tmuxctl.set_status("orch-ab", "")
        self.assertEqual(status("orch-ab"), "")


if __name__ == "__main__":
    unittest.main()
