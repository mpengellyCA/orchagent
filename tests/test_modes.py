"""Managed sessions run in default mode so the gate (and so the master) answers their prompts. Auto mode's
classifier only trusts the human's own words, so its blocks are reported to the master instead; the master can
interrupt a session's current step to redirect it."""
import inspect
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from orchagent import events, launcher, queue, sessions

HOOK = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts" / "hook.py"


class ModesTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        subprocess.run(["git", "init", "-q", str(self.proj)], check=True)

    def tearDown(self):
        self.t.__exit__()

    def hook(self, event, payload):
        e = dict(os.environ, ORCH_CONFIG=str(self.t.path), ORCH_HEADLESS="0")
        data = {"session_id": "s1", "cwd": str(self.proj), "hook_event_name": event}
        data.update(payload)
        r = subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(data), capture_output=True,
                           text=True, env=e, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def manage(self):
        sessions.register(self.cfg, "s1", "task", str(self.proj), "joined")

    def test_launch_defaults_to_accept_edits(self):
        # edits in the project need no approval; commands still reach the gate. Never auto (see module doc).
        self.assertEqual(inspect.signature(launcher.launch_bg).parameters["permission"].default, "acceptEdits")
        self.assertEqual(launcher.DEFAULT_PERMISSION, "acceptEdits")

    def test_permission_mode_recorded_and_in_snapshot(self):
        self.manage()
        self.hook("UserPromptSubmit", {"prompt": "hi", "permission_mode": "auto"})
        self.assertEqual(sessions.live_get(self.cfg, "s1")["permissionMode"], "auto")
        snap = json.loads(run_cli("snapshot", sid=None)[1])
        self.assertEqual(snap[0]["permissionMode"], "auto")
        self.assertIn("desktopId", snap[0])

    def test_permission_denied_reported_to_master(self):
        self.manage()
        w = events.Watcher(self.cfg)
        w.poll()
        out = self.hook("PermissionDenied", {"tool_name": "Bash", "tool_input": {"command": "adb shell pm disable-user x"},
                                             "permission_mode": "auto", "reason": "classifier: device change"})
        self.assertEqual(out, "")  # never asks for a retry: the classifier's call stands
        items = queue.list(self.cfg)
        self.assertEqual([(i["type"], i["status"]) for i in items], [("permission", "blocked_auto")])
        lines = w.poll()
        self.assertTrue(any(l.startswith(f"BLOCKED_AUTO {items[0]['id']} ") for l in lines), lines)

    def test_permission_denied_ignored_for_unmanaged(self):
        self.hook("PermissionDenied", {"tool_name": "Bash", "tool_input": {"command": "x"}, "permission_mode": "auto"})
        self.assertEqual(queue.list(self.cfg), [])

    def test_send_interrupt_stops_busy_background_child_and_resumes_with_message(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "abc123", "sessionId": "s5", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.proj), "status": "active"})
        sessions.live_update(self.cfg, "s5", state="busy")
        with mock.patch.object(launcher, "agents", return_value=[{"id": "abc123", "pid": 99, "status": "busy"}]), \
                mock.patch.object(launcher, "agent_state", return_value={"id": "abc123", "pid": 99}), \
                mock.patch.object(launcher, "run", return_value=(0, "")) as run, \
                mock.patch.object(launcher, "resume_dir", return_value=str(self.proj)), \
                mock.patch.object(launcher, "_start_bg", return_value=("bg2", "s5")) as start:
            code, out, err = run_cli("send", "bgkey", "--interrupt", "-", sid=None, stdin="[orchAgent] change course")
        self.assertEqual(code, 0, err)
        run.assert_any_call(self.cfg, ["stop", "abc123"], timeout=30)
        self.assertIn("change course", start.call_args[0][3])
        self.assertIn("resumed", out)

    def test_send_without_interrupt_queues_for_busy_child(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "abc123", "sessionId": "s5", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.proj), "status": "active"})
        sessions.live_update(self.cfg, "s5", state="busy")
        with mock.patch.object(launcher, "agent_state", return_value={"id": "abc123", "pid": 99}), \
                mock.patch.object(launcher, "_start_bg") as start:
            code, out, _ = run_cli("send", "bgkey", "-", sid=None, stdin="note")
        self.assertEqual(code, 0)
        start.assert_not_called()
        self.assertIn("queued", out)


if __name__ == "__main__":
    unittest.main()
