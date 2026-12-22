import json
import os
import time
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import sessions, store


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()

    def tearDown(self):
        self.t.__exit__()

    def test_register_and_managed_entry(self):
        e = sessions.register(self.cfg, "sid-1", "fix login", str(self.proj), "joined")
        self.assertEqual(e["project"], "demo-app")
        self.assertEqual(sessions.managed_entry(self.cfg, "sid-1")["name"], "fix login")
        self.assertIsNone(sessions.managed_entry(self.cfg, "other"))
        sessions.unregister(self.cfg, "sid-1")
        self.assertIsNone(sessions.managed_entry(self.cfg, "sid-1"))

    def test_register_relinks_on_resume(self):
        sessions.register(self.cfg, "sid-1", "fix login", str(self.proj), "joined")
        sessions.live_update(self.cfg, "sid-1", state="ended")  # the user quit it, then resumed it
        e = sessions.register(self.cfg, "sid-2", "fix login", str(self.proj), "joined")
        self.assertEqual(e["sessionId"], "sid-2")
        self.assertEqual(e["previousIds"], ["sid-1"])
        reg = store.read(self.cfg.state_dir / "managed.json", [])
        self.assertEqual(len([x for x in reg if x.get("status") == "active"]), 1)
        self.assertEqual(sessions.managed_entry(self.cfg, "sid-2")["name"], "fix login")

    def test_a_running_namesake_is_not_taken_over(self):
        sessions.register(self.cfg, "sid-1", "fix login", str(self.proj), "background")
        sessions.live_update(self.cfg, "sid-1", state="busy")
        e = sessions.register(self.cfg, "sid-2", "fix login", str(self.proj), "joined")
        self.assertNotIn("sid-1", e.get("previousIds") or [])
        self.assertEqual(sessions.managed_entry(self.cfg, "sid-1")["kind"], "background")

    def test_register_same_session_reactivates(self):
        sessions.register(self.cfg, "sid-1", "a", str(self.proj), "joined")
        sessions.unregister(self.cfg, "sid-1")
        sessions.register(self.cfg, "sid-1", "a", str(self.proj), "joined")
        reg = store.read(self.cfg.state_dir / "managed.json", [])
        self.assertEqual(len(reg), 1)
        self.assertEqual(reg[0]["status"], "active")

    def test_managed_entry_via_desktop_id(self):
        home = self.t.root / "home"
        meta = home / ".config" / "Claude" / "claude-code-sessions" / "a" / "b"
        meta.mkdir(parents=True)
        (meta / "local_abc.json").write_text(json.dumps({"cliSessionId": "cli-9"}))
        with store.locked(self.cfg.state_dir / "managed.json", []) as reg:
            reg.append({"key": "k", "desktopId": "local_abc", "sessionId": None, "name": "d", "status": "active"})
        old = os.environ["HOME"]
        os.environ["HOME"] = str(home)
        try:
            self.assertEqual(sessions.managed_entry(self.cfg, "cli-9")["name"], "d")
        finally:
            os.environ["HOME"] = old

    def test_live_update_and_get(self):
        sessions.live_update(self.cfg, "sid-1", state="busy", tool=None)
        sessions.live_update(self.cfg, "sid-1", tool="Bash")
        d = sessions.live_get(self.cfg, "sid-1")
        self.assertEqual((d["state"], d["tool"], d["sessionId"]), ("busy", "Bash", "sid-1"))
        self.assertEqual(sessions.live_get(self.cfg, "nope"), {})

    def test_master_alive_staleness(self):
        self.assertFalse(sessions.master_alive(self.cfg))
        sessions.master_heartbeat(self.cfg)
        t = time.time()
        self.assertTrue(sessions.master_alive(self.cfg, now=t + 30))
        self.assertFalse(sessions.master_alive(self.cfg, now=t + 121))

    def test_is_print_mode(self):
        self.assertTrue(sessions.is_print_mode(["/usr/bin/claude", "-p", "hi"]))
        self.assertTrue(sessions.is_print_mode(["node", "/x/claude", "--model", "haiku", "--print", "hi"]))
        self.assertFalse(sessions.is_print_mode(["/usr/bin/claude", "--resume", "x"]))
        self.assertFalse(sessions.is_print_mode(["python3", "-p"]))
        self.assertFalse(sessions.is_print_mode([]))

    def test_headless_override(self):
        import os as _os
        _os.environ["ORCH_HEADLESS"] = "1"
        self.assertTrue(sessions.headless_claude_ancestor())
        _os.environ["ORCH_HEADLESS"] = "0"
        self.assertFalse(sessions.headless_claude_ancestor())

    def test_headless_prompt_is_not_presence(self):
        import json as _json, subprocess as _sp, sys as _sys, os as _os
        hook = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts" / "hook.py"
        sessions.register(self.cfg, "s1", "t", str(self.proj), "joined")
        env = dict(_os.environ, ORCH_HEADLESS="1")
        _sp.run([_sys.executable, str(hook), "UserPromptSubmit"], env=env, text=True, capture_output=True,
                input=_json.dumps({"session_id": "s1", "cwd": str(self.proj), "prompt": "do it"}))
        self.assertFalse(sessions.live_get(self.cfg, "s1").get("lastPromptAt"))

    def test_master_heartbeat_keeps_other_fields(self):
        store.write(self.cfg.state_dir / "master.json", {"title": "master"})
        sessions.master_heartbeat(self.cfg)
        d = store.read(self.cfg.state_dir / "master.json", {})
        self.assertEqual(d["title"], "master")
        self.assertIn("heartbeat", d)


class LostRegistryTest(unittest.TestCase):
    def setUp(self):
        t = TempConfig()
        self.cfg = t.__enter__().cfg
        self.addCleanup(t.__exit__)
        self.path = self.cfg.state_dir / "managed.json"
        for sid, kind in (("s1", "tmux"), ("s2", "joined"), ("s3", "joined")):
            sessions.register(self.cfg, sid, f"n-{sid}", str(self.cfg.workspace_roots[0] / "demo-app"), kind)
        sessions.unregister(self.cfg, "s3")

    def test_a_write_rebuilds_it_and_keeps_the_damaged_file(self):
        good = self.path.read_text()
        for text in (good[:-4], "", "{}", None):
            with self.subTest(text=text):
                self.path.unlink() if text is None else self.path.write_text(text)
                sessions.register(self.cfg, "s4", "new", "/w", "joined")
                reg = json.loads(self.path.read_text())
                self.assertEqual({e["sessionId"]: (e["kind"], e["status"]) for e in reg},
                                 {"s1": ("tmux", "active"), "s2": ("joined", "active"), "s4": ("joined", "active")})
                kept = list(self.cfg.state_dir.glob("managed.json.damaged-*"))
                self.assertEqual([p.read_text() for p in kept], [] if text is None else [text])
                notice = json.loads((self.cfg.state_dir / sessions.REBUILT).read_text())
                self.assertEqual((notice["sessions"], notice["kept"]), (2, str(kept[0]) if kept else None))
                for p in kept:
                    p.unlink()
                sessions.unregister(self.cfg, "s4")
                (self.cfg.state_dir / "live" / "s4.json").unlink()

    def test_reading_changes_nothing(self):
        self.path.write_text("[")
        self.assertEqual({e["sessionId"] for e in sessions.active_entries(self.cfg)}, {"s1", "s2"})
        with sessions.registry(self.cfg, write=False) as reg:
            self.assertEqual(len(reg), 2)
        self.assertEqual(self.path.read_text(), "[")

    def test_a_file_that_cannot_be_opened_is_not_replaced(self):
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(OSError):
            sessions.register(self.cfg, "s4", "new", "/w", "joined")
        self.assertTrue(self.path.is_dir())

    def test_a_first_registry_is_no_loss(self):
        self.path.unlink()
        for p in (self.cfg.state_dir / "live").iterdir():
            p.unlink()
        sessions.register(self.cfg, "s4", "new", "/w", "joined")
        self.assertFalse((self.cfg.state_dir / sessions.REBUILT).exists())


if __name__ == "__main__":
    unittest.main()
