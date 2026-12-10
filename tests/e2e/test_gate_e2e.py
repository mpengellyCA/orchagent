"""End-to-end gate scenarios with a real `claude -p` child. Skipped unless ORCH_E2E=1.

Costs a few cheap model turns. The child runs in a temp workspace outside your real projects, with the
plugin loaded from this checkout (--plugin-dir) and ORCH_CONFIG pointing at a temp config.
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

import tests  # noqa: F401
from orchagent import config, queue, sessions

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "orchagent"
CLAUDE = os.environ.get("ORCH_E2E_CLAUDE") or shutil.which("claude") or "claude"
MODEL = os.environ.get("ORCH_E2E_MODEL", "haiku")
PROMPT = ("Run exactly this one Bash command and nothing else: touch e2e-marker\n"
          "Do not use any other tool and do not retry. If the command is denied, reply with the denial "
          "message verbatim and stop.")


@unittest.skipUnless(os.environ.get("ORCH_E2E") == "1", "set ORCH_E2E=1 to run the end-to-end gate tests")
class GateE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="orch-e2e-")
        self.root = Path(self.tmp.name)
        self.ws = self.root / "Projects"
        self.repo = self.ws / "demo-app"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        self.sid = str(uuid.uuid4())
        self.stop = threading.Event()

    def tearDown(self):
        self.stop.set()
        self.tmp.cleanup()

    def configure(self, hold, claude_bin="claude"):
        path = config.write_default(self.root / "config.toml", user_name="alice", workspace_roots=[str(self.ws)],
                                    state_dir=str(self.root / "state"), hold_seconds=hold, claude_bin=claude_bin)
        self.cfg_path = path
        self.cfg = config.load(path)
        sessions.register(self.cfg, self.sid, "e2e", str(self.repo), "joined")

    def heartbeat(self):
        while not self.stop.is_set():
            sessions.master_heartbeat(self.cfg)
            time.sleep(1)

    def run_child(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))}
        env["ORCH_CONFIG"] = str(self.cfg_path)
        r = subprocess.run([CLAUDE, "-p", "--plugin-dir", str(PLUGIN), "--permission-mode", "default",
                            "--session-id", self.sid, "--model", MODEL, "--output-format", "stream-json",
                            "--verbose", "--max-turns", "4", PROMPT],
                           cwd=self.repo, env=env, capture_output=True, text=True, timeout=240,
                           stdin=subprocess.DEVNULL)
        return r.stdout + r.stderr

    def marker(self):
        return (self.repo / "e2e-marker").exists()

    def test_a_master_allows_within_hold(self):
        self.configure(hold=45)
        threading.Thread(target=self.heartbeat, daemon=True).start()

        def master():
            while not self.stop.is_set():
                items = queue.list(self.cfg, "open")
                if items:
                    time.sleep(3)
                    queue.decide(self.cfg, items[0]["id"], "allow", "once", "master", "routine local file")
                    return
                time.sleep(0.3)
        threading.Thread(target=master, daemon=True).start()
        out = self.run_child()
        self.assertTrue(self.marker(), out[-3000:])
        item = queue.list(self.cfg)[0]
        self.assertEqual(item["decision"]["by"], "master")
        self.assertTrue(item["consumed"])

    def test_b_hold_expires_queue_and_carry_on(self):
        self.configure(hold=5)
        threading.Thread(target=self.heartbeat, daemon=True).start()
        out = self.run_child()
        self.assertFalse(self.marker())
        self.assertIn("Don't wait", out)
        self.assertEqual(queue.list(self.cfg)[0]["status"], "pending")

    def test_c_master_offline_judge_says_no_falls_through(self):
        stub = self.root / "fake-claude"
        stub.write_text("#!/bin/sh\necho NOPE\n")
        stub.chmod(0o755)
        self.configure(hold=5, claude_bin=str(stub))
        out = self.run_child()
        self.assertFalse(self.marker())
        item = queue.list(self.cfg)[0]
        self.assertEqual(item.get("note"), "fell through to prompt", out[-3000:])


if __name__ == "__main__":
    unittest.main()
