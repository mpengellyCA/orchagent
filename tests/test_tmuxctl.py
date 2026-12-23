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
        subprocess.run(["tmux", "-L", SOCKET, "kill-server"], capture_output=True)
        # tmux leaves the socket file behind, also when the server exited by itself
        Path(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}", SOCKET).unlink(missing_ok=True)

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

    def fake_systemd_run(self, body, path=None):
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "systemd-run"
        stub.write_text(f"#!/bin/sh\necho \"$@\" >> '{self.dir}/systemd-run.log'\n{body}\n")
        stub.chmod(0o755)
        return mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{path or os.environ['PATH']}"})

    def systemd_run_calls(self):
        return (self.dir / "systemd-run.log").read_text().splitlines()

    def test_server_start_goes_through_systemd_run_once(self):
        with self.fake_systemd_run('shift 4\nexec "$@"'), self.assertNoLogs(tmuxctl.log):
            self.start(["sleep", "60"], "orch-a")
            self.start(["sleep", "60"], "orch-b")
        probe, start = self.systemd_run_calls()  # nothing for the second session
        self.assertEqual(probe, "--user --scope --quiet --expand-environment=no true")
        self.assertTrue(start.startswith("--user --scope --quiet --expand-environment=no tmux "), start)
        self.assertTrue(tmuxctl.exists("orch-b"))

    def test_systemd_run_without_expand_environment(self):
        body = ('case "$*" in *--expand-environment*)\n'
                "  echo \"systemd-run: unrecognized option '--expand-environment=no'\" >&2; exit 1;; esac\n"
                'shift 3\nexec "$@"')
        with self.fake_systemd_run(body), self.assertNoLogs(tmuxctl.log):
            self.start(["sleep", "60"])
        self.assertTrue(self.systemd_run_calls()[-1].startswith("--user --scope --quiet tmux "))
        self.assertTrue(tmuxctl.exists("orch-t"))

    def test_no_scope_starts_directly_and_warns(self):
        body = "echo 'Failed to connect to user scope bus' >&2\nexit 1"
        with self.fake_systemd_run(body), self.assertLogs(tmuxctl.log, "WARNING") as logs:
            self.start(["sleep", "60"])
        self.assertIn("Failed to connect to user scope bus", logs.output[0])
        self.assertIn("restart", logs.output[0])
        self.assertEqual(len(self.systemd_run_calls()), 1)
        self.assertTrue(tmuxctl.exists("orch-t"))

    def test_probe_timeout_is_not_a_rejected_option(self):
        body = 'case "$*" in *--expand-environment*) exec sleep 30;; esac\nshift 3\nexec "$@"'
        with self.fake_systemd_run(body), mock.patch.object(tmuxctl, "START_TIMEOUT", 0.5), \
                self.assertLogs(tmuxctl.log, "WARNING"):
            self.start(["sleep", "60"])
        self.assertEqual(self.systemd_run_calls(), ["--user --scope --quiet --expand-environment=no true"])
        self.assertTrue(tmuxctl.exists("orch-t"))

    def test_missing_systemd_run_starts_directly_and_warns(self):
        (self.dir / "tmux").symlink_to(shutil.which("tmux"))
        sleep = shutil.which("sleep")
        with mock.patch.dict(os.environ, {"PATH": str(self.dir)}), self.assertLogs(tmuxctl.log, "WARNING") as logs:
            self.start([sleep, "60"])
            self.assertTrue(tmuxctl.exists("orch-t"))
        self.assertIn("systemd-run not found", logs.output[0])

    def test_tmux_failure_inside_systemd_run_is_not_retried(self):
        body = 'case "$*" in *" true") exit 0;; esac\necho "tmux says no" >&2\nexit 1'
        with self.fake_systemd_run(body):
            with self.assertRaisesRegex(RuntimeError, "tmux says no"):
                self.start(["sleep", "60"])
        self.assertFalse(tmuxctl.exists("orch-t"))

    def hanging_systemd_run(self, before):
        body = f'case "$*" in *" true") exit 0;; esac\n{before}\nexec sleep 30'
        return self.fake_systemd_run(body)

    def test_timeout_after_the_session_started_is_success(self):
        with self.hanging_systemd_run('shift 4\n"$@"'), mock.patch.object(tmuxctl, "START_TIMEOUT", 1):
            self.start(["sleep", "60"])
        self.assertTrue(tmuxctl.exists("orch-t"))

    def test_timeout_without_a_session_raises(self):
        with self.hanging_systemd_run(":"), mock.patch.object(tmuxctl, "START_TIMEOUT", 0.5):
            with self.assertRaises(RuntimeError):
                self.start(["sleep", "60"])
        self.assertFalse(tmuxctl.exists("orch-t"))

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

    def test_binding_uses_the_given_orch(self):
        with mock.patch.dict(os.environ, {"ORCH_BIN": "/from/the/caller"}):
            tmuxctl.new_session("orch-t", str(self.dir), ["sleep", "60"], {}, orch_bin="/state/current/bin/orch")
        self.assertIn("'/state/current/bin/orch' request", tmuxctl.tmux("list-keys", "-T", "root", "F8")[1])

    def test_ready_on_empty_prompt(self):
        self.draw(f"{RULE}\n❯ \n{RULE}", 1, 2)
        self.assertTrue(tmuxctl.ready_for_input("orch-t"))

    def test_trust_question(self):
        screen = (f"{RULE}\n Trust this folder?\n\n /w/demo-app\n\n Files here can run code without asking. Learn more\n\n"
                  " ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm · esc to cancel\n")
        self.draw(screen, 7, 1)
        self.assertTrue(tmuxctl.trust_question("orch-t"))
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))
        self.draw("he said: Yes, I trust this folder\n❯ ", 1, 2, "orch-u")
        self.assertFalse(tmuxctl.trust_question("orch-u"))
        self.assertFalse(tmuxctl.trust_question("orch-gone"))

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

    def test_not_ready_with_wrapped_placeholder(self):
        self.draw(f'{RULE}\n❯ \x1b[2mTry "a long\n  suggestion"\x1b[0m\n{RULE}', 1, 2)
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))

    def test_not_ready_without_the_bottom_rule(self):
        for i, below in enumerate(["", "  ──", "── draft"]):
            with self.subTest(below):
                self.draw(f"{RULE}\n❯ \n{below}", 1, 2, name=f"orch-{i}")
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
                f"sys.stdout.buffer.write('\\x1b[2J\\x1b[H❯\\u00a0\\r\\n{RULE}\\x1b[1;3H'.encode()); sys.stdout.flush()\n"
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

    def raw_box(self, below, answer):
        """A raw-mode session showing a prompt box with `below` under its first row. Every byte received is kept,
        and answered by writing `answer` (a Python expression of the bytes, `data`)."""
        out, ready = self.dir / "got", self.dir / "reading"
        screen = f"\x1b[2J\x1b[H❯\u00a0\r\n{below}\x1b[1;3H"
        body = ("import os, sys, tty\n"
                "def show(data):\n"
                "    sys.stdout.buffer.write(data); sys.stdout.flush()\n"
                "tty.setraw(0)\n"
                f"show({screen!r}.encode())\n"
                f"open({str(ready)!r}, 'w').close()\n"
                "while True:\n"
                "    data = os.read(0, 100)\n"
                f"    with open({str(out)!r}, 'ab') as fh:\n"
                "        fh.write(data)\n"
                f"    show({answer})\n")
        self.start([sys.executable, self.script("box.py", body)])
        wait_for(ready.exists)
        wait_for(lambda: "❯" in tmuxctl.pane_text("orch-t"))
        return out

    def assert_typed_without_enter(self, out):
        tmuxctl.tmux("send-keys", "-t", "=orch-t:", "-l", "Z")  # anything sent before this has arrived too
        wait_for(lambda: out.read_bytes().endswith(b"Z"))
        self.assertEqual(out.read_bytes(), (tmuxctl.LINE + "Z").encode())

    def test_type_line_never_presses_enter_on_a_dialog(self):
        dialog = "\x1b[2J\x1b[H ❯ 1. Yes\r\n   2. No\x1b[1;3H"
        out = self.raw_box(RULE, f"{dialog!r}.encode()")
        wait_for(lambda: tmuxctl.ready_for_input("orch-t"))
        self.assertFalse(tmuxctl.type_line("orch-t", tmuxctl.LINE))
        self.assert_typed_without_enter(out)

    def test_multi_line_draft_is_not_ready_and_gets_no_enter(self):
        out = self.raw_box(f"  my unfinished draft\r\n{RULE}", "data")  # echoes what is typed
        wait_for(lambda: "unfinished" in tmuxctl.pane_text("orch-t"))
        self.assertFalse(tmuxctl.ready_for_input("orch-t"))
        self.assertFalse(tmuxctl.type_line("orch-t", tmuxctl.LINE))
        self.assert_typed_without_enter(out)

    def test_type_line_fails_on_a_tmux_error(self):
        with mock.patch.object(tmuxctl, "tmux", return_value=(1, "no")) as run:
            self.assertFalse(tmuxctl.type_line("orch-t", "x"))
        self.assertEqual(run.call_count, 1)

    def test_unsent_line_is_submitted(self):
        out = self.reader()
        tmuxctl.tmux("send-keys", "-t", "=orch-t:", "-l", tmuxctl.LINE)
        wait_for(lambda: tmuxctl.LINE in tmuxctl.pane_text("orch-t"))
        self.assertTrue(tmuxctl.submit_unsent_line("orch-t"))
        wait_for(out.exists)
        self.assertEqual(out.read_text(), tmuxctl.LINE + "\n")

    def test_only_the_exact_undimmed_line_is_submitted(self):
        col = 2 + len(tmuxctl.LINE)
        for i, (text, row, x) in enumerate((
                (f"{RULE}\n❯ \n{RULE}", 1, 2),
                (f"{RULE}\n❯ {tmuxctl.LINE} and more\n{RULE}", 1, col),
                (f"{RULE}\n❯ \x1b[2m{tmuxctl.LINE}\x1b[0m\n{RULE}", 1, 2),  # a suggestion, not typed text
                (f"{RULE}\n❯ {tmuxctl.LINE}\n  second line\n{RULE}", 1, col),
                (f"{RULE}\n ❯ {tmuxctl.LINE}\n{RULE}", 1, col + 1))):
            with self.subTest(text=text):
                self.draw(text, row, x, f"orch-t{i}")
                real = tmuxctl.tmux
                with mock.patch.object(tmuxctl, "tmux", side_effect=real) as run:
                    self.assertFalse(tmuxctl.submit_unsent_line(f"orch-t{i}"))
                self.assertFalse([c for c in run.call_args_list if c[0][0] == "send-keys"])

    def test_escape(self):
        out = self.reader(raw=True)
        tmuxctl.escape("orch-t")
        wait_for(out.exists)
        self.assertEqual(out.read_bytes(), b"\x1b")

    def test_show_popup(self):
        """Over a session in a terminal that is attached, in the background: it runs there, and nobody waits for it."""
        self.start(["cat"])
        out = self.dir / "popup.txt"
        script = [sys.executable, "-c", f"import sys, time; open({str(out)!r}, 'w').write(repr(sys.argv[1:])); time.sleep(3)", "a #{x} b"]
        self.assertFalse(tmuxctl.show_popup("orch-t", script))  # no terminal
        fd, slave = pty.openpty()
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("TMUX")}, "TERM": "xterm-256color"}
        p = subprocess.Popen(tmuxctl.attach_command("orch-t"), stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, fd)
        self.addCleanup(p.wait, 10)
        self.addCleanup(tmuxctl.kill, "orch-t")
        wait_for(lambda: tmuxctl.attached("orch-t"))
        client = tmuxctl.tmux("list-clients", "-F", "#{client_name}")[1].strip()
        start = time.monotonic()
        self.assertTrue(tmuxctl.show_popup("orch-t", script))
        self.assertLess(time.monotonic() - start, 2)
        wait_for(lambda: out.exists() and out.read_text())
        self.assertEqual(out.read_text(), repr(["a #{x} b", "--client", client]))
        self.assertFalse(tmuxctl.presence("orch-t").focused)

    def test_focus(self):
        """tmux 3.8 flags a client as focused when it attaches, before any focus event. A tab opened in the background
        must not pass for one the user looks at."""
        self.start(["cat"])
        self.assertEqual(tmuxctl.presence("orch-t"), (False, False, 0, False, True))
        fds = []

        def client():
            fd, slave = pty.openpty()
            env = {**{k: v for k, v in os.environ.items() if not k.startswith("TMUX")}, "TERM": "xterm-256color"}
            p = subprocess.Popen(tmuxctl.attach_command("orch-t"), stdin=slave, stdout=slave, stderr=slave, env=env,
                                 start_new_session=True)
            os.close(slave)
            fds.append(fd)
            self.addCleanup(os.close, fd)
            self.addCleanup(p.wait, 10)

            def drain():
                try:
                    while os.read(fd, 65536):
                        pass
                except OSError:
                    pass
            threading.Thread(target=drain, daemon=True).start()
            self.addCleanup(tmuxctl.kill, "orch-t")
            wait_for(lambda: len(tmuxctl.tmux("list-clients")[1].splitlines()) == len(fds))
            # what Kitty answers to tmux's questions, whether the user looks or not
            os.write(fd, b"\x1b[?997;1n\x1b[?62;52;c\x1b[>1;4000;51c\x1bP>|kitty(0.51.1)\x1b\\\x1b[?2026;2$y"
                         b"\x1b]10;rgb:1111/1111/1111\x1b\\\x1b]11;rgb:1111/1111/1111\x1b\\")
            return fd

        def focused():
            return tmuxctl.presence("orch-t").focused
        a = client()
        time.sleep(1.1)  # tmux counts in seconds
        os.write(a, b"\x1b[?997;2n")  # the desktop's colours change
        time.sleep(0.2)
        self.assertIn("focused", tmuxctl.tmux("list-clients", "-F", "#{client_flags}")[1])
        self.assertEqual(tmuxctl.presence("orch-t")[:2], (True, False))
        os.write(a, b"\x1b[I")
        wait_for(focused)
        self.assertLess(abs(time.time() - tmuxctl.presence("orch-t").input_at), 3)
        b = client()
        self.assertTrue(focused())  # one of the two
        os.write(a, b"\x1b[O")
        wait_for(lambda: not focused())
        time.sleep(1.1)
        os.write(b, b"x")  # a key: this one is in use, though no focus event ever came
        wait_for(focused)
        os.write(b, b"\x1b[O")
        wait_for(lambda: not focused())

    def test_presence_unknown(self):
        self.start(["cat"])
        self.assertEqual(tmuxctl.presence("no-such"), (False, False, 0, False, True))
        self.kill_server()
        self.assertEqual(tmuxctl.presence("orch-t"), (False, False, 0, False, True))
        for failure in ((tmuxctl.TIMED_OUT, "timed out"), (1, "lost server"), (0, "nonsense")):
            with mock.patch.object(tmuxctl, "tmux", return_value=failure):
                p = tmuxctl.presence("orch-t")
                self.assertEqual((p.known, p.attached, p.focused), (False, True, False))

    def test_gone(self):
        self.start(["cat"])
        self.assertEqual((tmuxctl.gone("orch-t"), tmuxctl.gone("orch-x")), (False, True))
        for failure in ((tmuxctl.TIMED_OUT, "timed out"), (1, "No such file or directory: 'tmux'"), (1, "lost server")):
            with mock.patch.object(tmuxctl, "tmux", return_value=failure):
                self.assertFalse(tmuxctl.gone("orch-t"))
        self.kill_server()
        self.assertTrue(tmuxctl.gone("orch-t"))

    def test_the_server_does_not_inherit_a_claude_session(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "ORCH_KEEP": "yes"}):
            got = self.dump([])["env"]
        self.assertEqual([k for k in got if k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")], [])
        self.assertEqual(got["ORCH_KEEP"], "yes")
        names = [line.split("=")[0] for line in tmuxctl.tmux("show-environment", "-g")[1].splitlines()]
        self.assertEqual([k for k in names if k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")], [])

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
