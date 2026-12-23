import importlib
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import mailbox, policy, queue, sessions

SERVER_DIR = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "server"


class ServerQueueApiTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        sessions.register(self.cfg, "s1", "task", str(self.proj), "joined")
        if str(SERVER_DIR) not in sys.path:
            sys.path.insert(0, str(SERVER_DIR))
        import server
        self.server = importlib.reload(server)
        self.httpd = self.server.make_server(self.cfg, port=0, scan=False)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.__exit__()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              "Origin": f"http://127.0.0.1:{self.port}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def perm(self, category="judge", rule="judge", cmd="touch x"):
        return queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": cmd},
                            category=category, rule=rule)

    def test_get_queue(self):
        p = self.perm()
        code, items = self.call("GET", "/api/queue?status=open")
        self.assertEqual(code, 200)
        self.assertEqual([i["id"] for i in items], [p["id"]])
        self.assertIn("touch x", items[0]["view"])

    def test_decide_endpoint_by_user_allows_session_scope(self):
        p = self.perm()
        code, item = self.call("POST", f"/api/queue/{p['id']}/decide",
                               {"behavior": "allow", "scope": "session", "reason": "fine", "by": "master"})
        self.assertEqual(code, 200)
        d = queue.get(self.cfg, p["id"])["decision"]
        self.assertEqual((d["behavior"], d["scope"], d["by"]), ("allow", "session", "user"))
        self.assertEqual(mailbox.pending(self.cfg, "s1")[-1]["text"], f"[orchAgent] {p['id']} approved (session): retry the same call")

    def test_decide_endpoint_floor_session_scope_rejected_400(self):
        p = self.perm("floor", "floor:push", "git push")
        code, body = self.call("POST", f"/api/queue/{p['id']}/decide", {"behavior": "allow", "scope": "session"})
        self.assertEqual(code, 400)
        self.assertIn("floor", body["error"])
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "pending")

    def test_a_click_on_an_older_version_is_refused(self):
        p = self.perm("floor", "floor:push", "git push")
        queue.revise(self.cfg, p["id"], "a file it names has changed since")
        url = f"/api/queue/{p['id']}/decide"
        for body in ({}, {"rev": 0}):
            code, r = self.call("POST", url, {"behavior": "allow", "scope": "once", **body})
            self.assertEqual(code, 400)
            self.assertIn("read it again", r["error"])
        self.assertEqual(self.call("POST", url, {"behavior": "allow", "scope": "once", "rev": 1})[0], 200)

    def test_answer_endpoint_posts_mail(self):
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?")
        code, _ = self.call("POST", f"/api/queue/{q['id']}/answer", {"text": "B"})
        self.assertEqual(code, 200)
        self.assertEqual(queue.get(self.cfg, q["id"])["answeredBy"], "user")
        self.assertEqual(mailbox.pending(self.cfg, "s1")[-1]["text"], f"[orchAgent] Answer to {q['id']}: B")

    def test_unknown_item_404(self):
        code, _ = self.call("POST", "/api/queue/p999/decide", {"behavior": "allow", "scope": "once"})
        self.assertEqual(code, 404)

    def test_delegations(self):
        d = policy.add_delegation(self.cfg, "demo-app", "merge wip branches")
        code, ds = self.call("GET", "/api/delegations")
        self.assertEqual([x["id"] for x in ds], [d["id"]])
        code, _ = self.call("POST", f"/api/delegations/{d['id']}/revoke", {})
        self.assertEqual(code, 200)
        self.assertEqual(policy.list_delegations(self.cfg), [])

    def test_cross_origin_post_forbidden(self):
        p = self.perm()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/queue/{p['id']}/decide",
                                     data=b'{"behavior":"allow","scope":"once"}', method="POST",
                                     headers={"Content-Type": "application/json", "Origin": "http://evil.example"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)

    def test_post_without_origin_forbidden(self):
        p = self.perm()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/queue/{p['id']}/decide",
                                     data=b'{"behavior":"allow","scope":"once"}', method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "pending")

    def test_index_served(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            html = r.read().decode()
        self.assertIn("Pending", html)


if __name__ == "__main__":
    unittest.main()
