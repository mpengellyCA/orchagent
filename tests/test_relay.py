import json
import os
import subprocess
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from orchagent import launcher, mailbox, queue, relay, sessions, store


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        self.old_home = os.environ["HOME"]
        self.home = self.t.root / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)

    def tearDown(self):
        os.environ["HOME"] = self.old_home
        self.t.__exit__()

    def req(self, **kw):
        r = {"id": "r1", "kind": "message", "sessionId": "local_x", "status": "queued", "title": "hi",
             "text": "please rebase on main", "project": "demo-app"}
        r.update(kw)
        with store.locked(self.cfg.state_dir / "session-requests.json", []) as reqs:
            reqs.append(r)

    def test_show_prints_exact_message(self):
        self.req()
        code, out, _ = run_cli("relay", "show", "r1", sid=None)
        self.assertEqual(code, 0)
        d = json.loads(out)
        self.assertEqual(d["message"], "✉ Message from alice via orchAgent Mission Control:\n\nplease rebase on main")
        self.assertEqual((d["sessionId"], d["status"]), ("local_x", "queued"))

    def test_show_pause_and_notice(self):
        self.req(kind="pause_report")
        d = json.loads(run_cli("relay", "show", "r1", sid=None)[1])
        self.assertIn("Pause and report (sent by alice", d["message"])
        self.assertNotIn("{user_name}", d["message"])
        self.req(id="r2", kind="notice", text="[orchAgent] p4 approved (once): retry it")
        d = json.loads(run_cli("relay", "show", "r2", sid=None)[1])
        self.assertEqual(d["message"], "[orchAgent] p4 approved (once): retry it")

    def test_show_launch_desktop_resolves_workspace(self):
        self.req(kind="launch_desktop", text="build the thing", name="thing")
        d = json.loads(run_cli("relay", "show", "r1", sid=None)[1])
        self.assertEqual(d["cwd"], str(self.proj))
        self.assertTrue(d["message"].startswith("[orchAgent] alice launched this session"))
        self.assertIn("`orch status", d["message"])
        self.assertNotIn("/home/", d["message"])

    def test_mark_delivered(self):
        self.req()
        code, out, _ = run_cli("relay", "mark", "r1", "delivered", "sent", sid=None)
        self.assertEqual(code, 0)
        r = store.read(self.cfg.state_dir / "session-requests.json", [])[0]
        self.assertEqual((r["status"], r["delivery"]), ("delivered", "sent"))
        self.req(id="r2")
        run_cli("relay", "mark", "r2", "failed", "no such session", sid=None)
        r = store.read(self.cfg.state_dir / "session-requests.json", [])[1]
        self.assertEqual((r["status"], r["error"]), ("failed", "no such session"))

    def test_mark_launched_registers_desktop(self):
        self.req(kind="launch_desktop", name="thing")
        run_cli("relay", "mark", "r1", "launched", "local_abc", sid=None)
        e = sessions.active_entries(self.cfg)[0]
        self.assertEqual((e["desktopId"], e["kind"], e["cwd"]), ("local_abc", "desktop", str(self.proj)))

    def test_inbox_and_reply(self):
        with store.locked(self.cfg.state_dir / "inbox.json", []) as m:
            m.append({"id": "m1", "status": "new", "text": "status?"})
        self.assertEqual(json.loads(run_cli("relay", "inbox", "m1", sid=None)[1])["text"], "status?")
        code, _, _ = run_cli("relay", "reply", "m1", "answered", "-", stdin="all good", sid=None)
        self.assertEqual(code, 0)
        m = store.read(self.cfg.state_dir / "inbox.json", [])[0]
        self.assertEqual((m["status"], m["replies"][-1]["text"]), ("answered", "all good"))

    def test_launch_untrusted_folder_exit3(self):
        (self.home / ".claude.json").write_text(json.dumps({"projects": {}}))
        code, _, err = run_cli("launch", "demo-app", "do the task", sid=None)
        self.assertEqual(code, 3)
        self.assertIn("Folder not trusted yet", err)
        code, _, err = run_cli("launch", "no-such-project", "x", sid=None)
        self.assertEqual(code, 1)

    def test_project_dir_first_root_wins(self):
        from orchagent import config
        other = self.t.root / "Other"
        (other / "demo-app").mkdir(parents=True)
        (self.t.root / "Projects" / "only-here").mkdir()
        cfg = config.load(config.write_default(self.t.root / "two.toml", user_name="alice",
                                               workspace_roots=[str(other), str(self.t.root / "Projects")]))
        self.assertEqual(launcher.project_dir(cfg, "demo-app"), (other / "demo-app").resolve())
        self.assertEqual(launcher.project_dir(cfg, "only-here"), (self.t.root / "Projects" / "only-here").resolve())
        with self.assertRaises(ValueError):
            launcher.project_dir(cfg, "../etc")
        with self.assertRaises(ValueError):
            launcher.project_dir(cfg, "missing")

    def test_decide_wakes_idle_background_child(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "abc123", "sessionId": "s5", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.proj), "status": "active"})
        sessions.live_update(self.cfg, "s5", state="idle")
        p = queue.create(self.cfg, "permission", "s5", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge")
        calls = []
        orig = launcher.message
        launcher.message = lambda cfg, key, text, kind="message", sender="user": calls.append((key, text, kind)) or {}
        try:
            code, _, _ = run_cli("decide", p["id"], "allow", "ok", sid=None)
        finally:
            launcher.message = orig
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("bgkey", f"[orchAgent] {p['id']} approved (once): retry the same call", "notice")])

    def test_busy_background_child_gets_mailbox_only(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "abc123", "sessionId": "s5", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.proj), "status": "active"})
        sessions.live_update(self.cfg, "s5", state="busy")
        q = queue.create(self.cfg, "question", "s5", "demo-app", question="?")
        orig = launcher.message
        launcher.message = lambda *a, **k: self.fail("must not wake a busy child")
        try:
            run_cli("answer", q["id"], "yes", sid=None)
        finally:
            launcher.message = orig
        self.assertEqual(mailbox.pending(self.cfg, "s5")[-1]["text"], f"[orchAgent] Answer to {q['id']}: yes")


if __name__ == "__main__":
    unittest.main()


class BriefedRelayTest(RelayTest):
    """The master briefs a relayed message (the user's words quoted, plus intent and context) instead of forwarding
    it bare; what it actually sent is recorded so the user can see it."""

    def test_show_gives_the_users_words_and_asks_for_a_briefing(self):
        self.req()
        d = json.loads(run_cli("relay", "show", "r1", sid=None)[1])
        self.assertEqual(d["userText"], "please rebase on main")
        self.assertTrue(d["compose"])
        self.assertIn("brief", d["how"])

    def test_pause_report_is_sent_as_is(self):
        self.req(kind="pause_report")
        d = json.loads(run_cli("relay", "show", "r1", sid=None)[1])
        self.assertFalse(d["compose"])

    def test_mark_records_what_was_sent(self):
        self.req()
        sent = "[orchAgent] From the master, for alice\nalice said: \"please rebase on main\"\nContext: …"
        code, out, err = run_cli("relay", "mark", "r1", "delivered", "send_message", "--sent", "-", sid=None,
                                 stdin=sent)
        self.assertEqual(code, 0, err)
        r = store.read(self.cfg.state_dir / "session-requests.json", [])[0]
        self.assertEqual((r["status"], r["delivery"], r["sentText"]), ("delivered", "send_message", sent))

    def test_mark_without_sent_still_works(self):
        self.req()
        self.assertEqual(run_cli("relay", "mark", "r1", "delivered", "send_message", sid=None)[0], 0)
        r = store.read(self.cfg.state_dir / "session-requests.json", [])[0]
        self.assertNotIn("sentText", r)
