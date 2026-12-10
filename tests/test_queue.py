import json
import multiprocessing
import os
import unittest

import tests
from tests.helpers import TempConfig
from orchagent import queue


def _create(cfg_path, n):
    import sys
    sys.path.insert(0, str(tests.LIB))
    from orchagent import config, queue as q
    q.create(config.load(cfg_path), "permission", f"s{n}", "demo-app", tool="Bash", input={"command": f"x {n}"})


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg

    def tearDown(self):
        self.t.__exit__()

    def perm(self, sid="s1", cmd="npm test", category="judge"):
        return queue.create(self.cfg, "permission", sid, "demo-app", tool="Bash", input={"command": cmd},
                            category=category, rule=category)

    def test_fingerprint_ignores_description_and_whitespace(self):
        a = queue.fingerprint("Bash", {"command": "npm  test", "description": "a"})
        b = queue.fingerprint("Bash", {"command": "npm test", "description": "b"})
        self.assertEqual(a, b)
        self.assertNotEqual(a, queue.fingerprint("Bash", {"command": "npm test -x"}))
        self.assertNotEqual(a, queue.fingerprint("Write", {"command": "npm test"}))

    def test_ids_unique_under_concurrency(self):
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=_create, args=(str(self.t.path), i)) for i in range(10)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        items = queue.list(self.cfg)
        self.assertEqual(len({i["id"] for i in items}), 10)
        self.assertEqual(len([f for f in os.listdir(self.cfg.state_dir / "queue") if f.endswith(".json")]), 10)

    def test_create_fields(self):
        p = self.perm()
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?", options=["A", "B"])
        self.assertTrue(p["id"].startswith("p") and q["id"].startswith("q"))
        self.assertEqual(p["status"], "pending")
        self.assertEqual(p["fingerprint"], queue.fingerprint("Bash", {"command": "npm test"}))
        self.assertEqual(queue.get(self.cfg, q["id"])["question"], "A or B?")
        self.assertIsNone(queue.get(self.cfg, "p999"))
        self.assertIsNone(queue.get(self.cfg, "../etc"))

    def test_master_cannot_grant_session_scope(self):
        p = self.perm()
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, p["id"], "allow", "session", "master", "ok")
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, p["id"], "allow", "session", "judge", "ok")
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "pending")

    def test_user_session_scope_ok_but_not_for_floor(self):
        p = self.perm()
        queue.decide(self.cfg, p["id"], "allow", "session", "user", "ok")
        f = self.perm(cmd="git push", category="floor")
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, f["id"], "allow", "session", "user", "ok")

    def test_once_consumed(self):
        p = self.perm()
        fp = p["fingerprint"]
        self.assertIsNone(queue.find_decision(self.cfg, "s1", fp))
        queue.decide(self.cfg, p["id"], "allow", "once", "master", "routine")
        hit = queue.find_decision(self.cfg, "s1", fp)
        self.assertEqual(hit["id"], p["id"])
        self.assertIsNone(queue.find_decision(self.cfg, "s2", fp))
        queue.consume(self.cfg, p["id"])
        self.assertIsNone(queue.find_decision(self.cfg, "s1", fp))

    def test_session_grant_not_consumed(self):
        p = self.perm()
        queue.decide(self.cfg, p["id"], "allow", "session", "user", "ok")
        queue.consume(self.cfg, p["id"])
        self.assertIsNotNone(queue.find_decision(self.cfg, "s1", p["fingerprint"]))

    def test_answered_in_session_marks_pending_questions_only(self):
        q1 = queue.create(self.cfg, "question", "s1", "demo-app", question="A?")
        q2 = queue.create(self.cfg, "question", "s2", "demo-app", question="B?")
        p = self.perm()
        q3 = queue.create(self.cfg, "question", "s1", "demo-app", question="C?")
        queue.answer(self.cfg, q3["id"], "done already", "master")
        changed = queue.mark_answered_in_session(self.cfg, "s1", "use A")
        self.assertEqual(changed, [q1["id"]])
        self.assertEqual(queue.get(self.cfg, q1["id"])["status"], "answered_in_session")
        self.assertEqual(queue.get(self.cfg, q1["id"])["answer"], "use A")
        self.assertEqual(queue.get(self.cfg, q2["id"])["status"], "pending")
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "pending")
        self.assertEqual(queue.get(self.cfg, q3["id"])["status"], "answered")

    def test_escalate_and_events_log(self):
        p = self.perm()
        queue.escalate(self.cfg, p["id"], "needs the user")
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "escalated")
        queue.decide(self.cfg, p["id"], "deny", "once", "user", "no")
        lines = [json.loads(l) for l in (self.cfg.state_dir / "events.log").read_text().splitlines()]
        self.assertEqual([l["type"] for l in lines], ["created", "escalated", "decided"])
        self.assertTrue(all("ts" in l and l["id"] == p["id"] for l in lines))

    def test_decide_unknown_raises(self):
        with self.assertRaises(KeyError):
            queue.decide(self.cfg, "p404", "allow", "once", "master", "x")


if __name__ == "__main__":
    unittest.main()
