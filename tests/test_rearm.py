"""The event producer runs as a systemd service (`orch watchd`) and appends to <state_dir>/events.stream.
The master's `orch watch` only follows that stream from a saved cursor. A desktop master runs it under the Monitor
tool, which expires every 30 min: re-arming with `--resume` must not lose or repeat lines, and the seconds between
expiry and re-arm don't make the master 'dead'."""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import events, queue, sessions, store

ORCH = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "bin" / "orch"


class RearmTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        proj = self.t.root / "Projects" / "demo-app"
        proj.mkdir()
        sessions.register(self.cfg, "s1", "fix login", str(proj), "joined")
        self.producer_lock = events._lock(self.cfg, ".producer.lock")  # as if orchagent-watch.service runs

    def tearDown(self):
        if self.producer_lock:
            self.producer_lock.close()
        self.t.__exit__()

    def item(self):
        return queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"},
                            category="judge", rule="judge")

    def test_resume_does_not_reannounce_pending(self):
        p = self.item()
        self.assertEqual([l.split()[1] for l in events.Watcher(self.cfg).poll()], [p["id"]])
        self.assertEqual(events.Watcher(self.cfg, resume=True).poll(), [])

    def test_resume_announces_items_created_since(self):
        self.item()
        events.Watcher(self.cfg).poll()
        q = self.item()
        self.assertEqual([l.split()[1] for l in events.Watcher(self.cfg, resume=True).poll()], [q["id"]])

    def test_fresh_start_reannounces_pending(self):
        p = self.item()
        events.Watcher(self.cfg).poll()
        self.assertEqual([l.split()[1] for l in events.Watcher(self.cfg).poll()], [p["id"]])

    def test_producer_appends_to_stream_and_survives_restart(self):
        p = self.item()
        events.Producer(self.cfg).step()
        events.Producer(self.cfg).step()   # a restarted producer resumes: no repeat
        lines = (self.cfg.state_dir / "events.stream").read_text().splitlines()
        self.assertEqual([l.split()[:2] for l in lines], [["APPROVAL", p["id"]]])

    def test_follower_fresh_start_lists_pending_then_follows_new_lines_only(self):
        p = self.item()
        prod = events.Producer(self.cfg)
        prod.step()
        f = events.Follower(self.cfg, resume=False)
        first = f.poll()
        self.assertEqual([l.split()[:2] for l in first if l.startswith("APPROVAL")], [["APPROVAL", p["id"]]])
        self.assertEqual(f.poll(), [])
        q = self.item()
        prod.step()
        self.assertEqual([l.split()[1] for l in f.poll()], [q["id"]])

    def test_follower_resume_continues_from_cursor_without_repeats_or_loss(self):
        prod = events.Producer(self.cfg)
        self.item()
        prod.step()
        f = events.Follower(self.cfg, resume=False)
        f.poll()
        q = self.item()          # arrives while the Monitor is expired
        prod.step()
        r = events.Follower(self.cfg, resume=True)
        self.assertEqual([l.split()[1] for l in r.poll()], [q["id"]])
        self.assertEqual(r.poll(), [])

    def test_follower_handles_rotated_stream(self):
        prod = events.Producer(self.cfg)
        self.item()
        prod.step()
        f = events.Follower(self.cfg, resume=False)
        f.poll()
        stream = self.cfg.state_dir / "events.stream"
        stream.replace(stream.with_name("events.stream.1"))     # rotated: the producer starts a new file
        q = self.item()
        prod.step()
        self.assertEqual([l.split()[1] for l in f.poll()], [q["id"]])

    def test_follower_warns_once_when_producer_not_running(self):
        self.producer_lock.close()
        self.producer_lock = None
        f = events.Follower(self.cfg, resume=False)
        first = f.poll()
        self.assertTrue(any(l.startswith("WATCH_ERROR producer not running") for l in first))
        self.assertFalse(any(l.startswith("WATCH_ERROR") for l in f.poll()))

    def dead_pid(self):
        d = subprocess.Popen(["true"])
        d.wait()
        return d.pid

    def test_master_alive_within_rearm_grace_after_watcher_exit(self):
        sessions.master_heartbeat(self.cfg)
        with store.locked(self.cfg.state_dir / "master.json", {}) as d:
            d["pid"] = self.dead_pid()
        t = time.time()
        self.assertEqual(self.cfg.rearm_grace_seconds, 20)
        self.assertTrue(sessions.master_alive(self.cfg, now=t + 5))
        self.assertFalse(sessions.master_alive(self.cfg, now=t + 21))

    def test_watch_check(self):
        env = dict(os.environ, ORCH_CONFIG=str(self.t.path))
        r = subprocess.run([sys.executable, str(ORCH), "watch", "--check"], capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout.split()[0]), (1, "NOT_RUNNING"))
        first = subprocess.Popen([sys.executable, str(ORCH), "watch"], stdout=subprocess.PIPE, text=True, env=env)
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not (self.cfg.state_dir / "master.json").exists():
                time.sleep(0.1)
            time.sleep(0.3)
            r = subprocess.run([sys.executable, str(ORCH), "watch", "--check"], capture_output=True, text=True,
                               env=env)
            self.assertEqual((r.returncode, r.stdout.split()[0]), (0, "RUNNING"))
        finally:
            first.terminate()
            first.wait(timeout=10)
            first.stdout.close()


if __name__ == "__main__":
    unittest.main()
