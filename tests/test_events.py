import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import events, queue, sessions, store

ORCH = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "bin" / "orch"


class Clock:
    def __init__(self):
        self.t = 10_000.0

    def __call__(self):
        return self.t


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        sessions.register(self.cfg, "s1", "fix login", str(self.proj), "joined")
        self.clock = Clock()
        self.w = events.Watcher(self.cfg, clock=self.clock)

    def tearDown(self):
        self.t.__exit__()

    def report(self, kind, text):
        with store.locked(self.cfg.state_dir / "live" / "s1.json", {}) as d:
            d.setdefault("reports", []).append({"ts": store.now(), "kind": kind, "text": text})

    def test_append_writes_log_line(self):
        events.append(self.cfg, "x", id="p1")
        line = json.loads((self.cfg.state_dir / "events.log").read_text().splitlines()[-1])
        self.assertEqual((line["type"], line["id"]), ("x", "p1"))

    def test_approval_line_once(self):
        self.assertEqual(self.w.poll(), [])
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push origin x"},
                         category="floor", rule="floor:push")
        lines = self.w.poll()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(f"APPROVAL {p['id']} demo-app Bash: git push origin x"))
        self.assertIn("(floor:push)", lines[0])
        queue.escalate(self.cfg, p["id"], "floor")
        self.assertEqual(self.w.poll(), [])

    def test_ask_line(self):
        self.w.poll()
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="Which DB?", recommend="sqlite")
        self.assertEqual(self.w.poll(), [f"ASK {q['id']} demo-app: Which DB? [recommend sqlite]"])
        queue.mark_answered_in_session(self.cfg, "s1", "sqlite")
        self.assertEqual(self.w.poll(), [f"ANSWERED_IN_SESSION {q['id']}"])

    def test_answered_locally_not_announced(self):
        self.w.poll()
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge")
        queue.mark_answered_locally(self.cfg, p["id"])
        self.assertEqual(self.w.poll(), [])

    def test_restart_reannounces_only_pending(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge")
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="?")
        queue.answer(self.cfg, q["id"], "a", "master")
        lines = events.Watcher(self.cfg, clock=self.clock).poll()
        self.assertEqual([l.split()[:2] for l in lines], [["APPROVAL", p["id"]]])

    def test_blocked_done_immediate_status_digest(self):
        self.w.poll()
        self.report("blocked", "need a decision on the schema")
        self.report("status", "running tests")
        lines = self.w.poll()
        self.assertEqual(lines, ["BLOCKED fix login (demo-app): need a decision on the schema"])
        self.report("done", "214 tests pass")
        self.assertEqual(self.w.poll(), ["DONE fix login (demo-app): 214 tests pass"])

    def test_turn_end_suppressed_when_orch_report_same_turn(self):
        self.w.poll()
        sessions.live_update(self.cfg, "s1", state="busy", turnStartedAt=store.now())
        self.w.poll()
        self.report("done", "finished")
        sessions.live_update(self.cfg, "s1", state="idle", turnEndedAt=store.now())
        self.assertEqual(self.w.poll(), ["DONE fix login (demo-app): finished"])
        self.clock.t += 601
        self.assertEqual(self.w.poll(), [])  # nothing for the digest: the turn end was suppressed
        sessions.live_update(self.cfg, "s1", state="busy", turnStartedAt=store.now())
        self.w.poll()
        sessions.live_update(self.cfg, "s1", state="idle", turnEndedAt=store.now())
        self.assertEqual(self.w.poll(), [])
        self.clock.t += 601
        lines = self.w.poll()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("DIGEST fix login (demo-app):"))
        self.assertIn("turn ended", lines[0])

    def test_digest_every_600s_and_silent_when_empty(self):
        self.w.poll()
        self.clock.t += 601
        self.assertEqual(self.w.poll(), [])
        self.report("status", "migrating step 2/4")
        self.report("waiting", "q3 pending, writing tests meanwhile")
        self.assertEqual(self.w.poll(), [])
        self.clock.t += 300
        self.assertEqual(self.w.poll(), [])
        self.clock.t += 301
        lines = self.w.poll()
        self.assertEqual(len(lines), 1)
        self.assertIn("waiting: q3 pending", lines[0])
        self.clock.t += 601
        self.assertEqual(self.w.poll(), [])

    def test_idle_notification_not_reported(self):
        self.w.poll()
        sessions.live_update(self.cfg, "s1", state="idle", needs="")
        self.assertEqual(self.w.poll(), [])
        sessions.live_update(self.cfg, "s1", state="needs_input", needs="Claude needs your permission to use Bash",
                             needsAt=store.now())
        self.assertEqual(self.w.poll(), ["NEEDS_INPUT fix login (demo-app): Claude needs your permission to use Bash"])
        self.assertEqual(self.w.poll(), [])

    def test_inbox_and_deliver(self):
        self.w.poll()
        with store.locked(self.cfg.state_dir / "inbox.json", []) as m:
            m.append({"id": "m1", "status": "new", "text": "how is demo-app doing?", "project": "demo-app"})
        with store.locked(self.cfg.state_dir / "session-requests.json", []) as r:
            r.append({"id": "r1", "status": "queued", "kind": "message", "sessionId": "local_x", "title": "hi"})
        lines = self.w.poll()
        self.assertIn("INBOX m1 (new, demo-app): how is demo-app doing?", lines)
        self.assertTrue(any(l.startswith("DELIVER r1 -> local_x") for l in lines))
        self.assertEqual(self.w.poll(), [])

    def test_sweeps_dead_gates(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge", gatePid=dead.pid)
        self.assertEqual(self.w.poll(), [])
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "answered_locally")

    def test_second_watch_prints_busy(self):
        env = dict(os.environ, ORCH_CONFIG=str(self.t.path))
        first = subprocess.Popen([sys.executable, str(ORCH), "watch"], stdout=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not sessions.master_alive(self.cfg):
                time.sleep(0.1)
            self.assertTrue(sessions.master_alive(self.cfg))
            r = subprocess.run([sys.executable, str(ORCH), "watch"], capture_output=True, text=True, env=env,
                               timeout=10)
            self.assertEqual(r.returncode, 0)
            self.assertTrue(r.stdout.startswith("WATCH_BUSY"))
        finally:
            first.terminate()
            first.wait(timeout=10)
            first.stdout.close()


if __name__ == "__main__":
    unittest.main()
