"""The rest of the full-repo review: the fallback inbox agent is gated (6), races (13), queue guards (14),
nested-repo project names (15), waiting across a resume (16), and the lower-confidence items."""
import http.client
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from tests.test_gate import FakeTime, no_judge
from tests import test_oversight as _oversight, test_server_queue_api as _server_api
from orchagent import config, events, gate, queue, relay, sessions, store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts"))
import hook  # noqa: E402


class InboxAgentTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)

    def tearDown(self):
        self.t.__exit__()

    def ptu(self, tool, inp, mode="read-only"):
        ev = {"session_id": "inbox-1", "cwd": str(self.cfg.state_dir), "tool_name": tool, "tool_input": inp,
              "hook_event_name": "PreToolUse"}
        with mock.patch.dict(os.environ, {"ORCH_INBOX_AGENT": mode}):
            out = gate.pre_tool_use(self.cfg, ev)
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def test_unmanaged_without_the_variable(self):
        with mock.patch.dict(os.environ, {"ORCH_INBOX_AGENT": ""}):
            self.assertIsNone(sessions.managed_entry(self.cfg, "inbox-1"))

    def test_read_only_runs_only_read_only_commands(self):
        r = str(self.repo)
        for cmd in ["git branch --format=$(id)", "git branch --sort=x;id", "git branch -a; touch x",
                    f"git -C {r} log -1 --output=/tmp/x", f"git -C {r} branch -D feat", f"git -C {r} branch -f x",
                    "cat ~/.ssh/id_rsa", f"cd {r} && make", "rm -rf /tmp/x"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.ptu("Bash", {"command": cmd}), "deny")
        for cmd in [f"git -C {r} log --oneline -5", f"git -C {r} status", f"git -C {r} branch -a", "ls",
                    f"python3 {gate.SCANNER}"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.ptu("Bash", {"command": cmd}))

    def test_read_only_writes_only_its_own_files(self):
        d = self.cfg.state_dir
        self.assertIsNone(self.ptu("Write", {"file_path": str(d / "insights.json"), "content": "{}"}))
        self.assertIsNone(self.ptu("Write", {"file_path": str(d / "reports" / "a.md"), "content": "x"}))
        self.assertEqual(self.ptu("Write", {"file_path": str(d / "inbox.json"), "content": "[]"}), "deny")
        self.assertEqual(self.ptu("Edit", {"file_path": str(self.repo / "a.py"), "old_string": "a",
                                           "new_string": "b"}), "deny")
        self.assertEqual(self.ptu("Read", {"file_path": str(Path.home() / ".ssh" / "id_rsa")}), "deny")

    def test_approved_runs_keep_the_floors(self):
        sessions.master_heartbeat(self.cfg)
        self.assertEqual(self.ptu("Bash", {"command": f"cd {self.repo} && git push origin main"},
                                  mode="approved"), "deny")
        self.assertIsNone(self.ptu("Bash", {"command": f"cd {self.repo} && touch x"}, mode="approved"))


class StoreRaceTest(unittest.TestCase):
    def test_threads_never_share_a_temp_file(self):
        with TempConfig() as t:
            p = t.root / "x.json"
            errors = []

            def writer(i):
                try:
                    for _ in range(50):
                        store.write(p, {"i": i})
                except Exception as e:  # FileNotFoundError when two threads share one temp name
                    errors.append(e)
            ts = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
            [x.start() for x in ts]
            [x.join() for x in ts]
            self.assertEqual(errors, [])
            self.assertEqual(sorted(f.name for f in t.root.glob(".x.json.*")), [])


class ServerBodyTest(_server_api.ServerQueueApiTest):
    def raw(self, headers, body=b""):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/overrides", body=body, headers={
            "Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}",
            "Content-Type": "application/json", **headers})
        r = c.getresponse()
        return r.status

    def test_bad_bodies_get_a_400(self):
        self.assertEqual(self.raw({"Content-Length": "abc"}), 400)
        self.assertEqual(self.raw({"Content-Length": "-5"}), 400)
        self.assertEqual(self.raw({"Content-Length": str(1 << 30)}), 400)
        self.assertEqual(self.raw({"Content-Length": "5"}, b"[1,2]"), 400)
        self.assertEqual(self.raw({"Content-Length": "3"}, b"{x}"), 400)

    def test_concurrent_override_edits_keep_both(self):
        with mock.patch.object(self.server, "rescan"):
            ts = [threading.Thread(target=self.call, args=("POST", "/api/overrides",
                                                            {"project": f"p{i}", "notes": "n"})) for i in range(8)]
            [x.start() for x in ts]
            [x.join() for x in ts]
        ov = json.loads((self.cfg.state_dir / "projects.overrides.json").read_text())
        self.assertEqual(sorted(ov), [f"p{i}" for i in range(8)])


class QueueGuardTest(unittest.TestCase):
    def test_guards(self):
        with TempConfig() as t:
            cfg = t.cfg
            q = queue.create(cfg, "question", "s1", "demo-app", question="A or B?")
            with self.assertRaises(ValueError):
                queue.decide(cfg, q["id"], "allow", "once", "master", "A")
            p = queue.create(cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "touch x"},
                             category="judge", rule="judge")
            with self.assertRaises(ValueError):
                queue.answer(cfg, p["id"], "no", "master")
            queue.decide(cfg, p["id"], "deny", "once", "user", "no")
            with self.assertRaises(ValueError):  # the master can't overturn the user
                queue.decide(cfg, p["id"], "allow", "once", "master", "yes")
            p2 = queue.create(cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "touch y"},
                              category="judge", rule="judge")
            queue.decide(cfg, p2["id"], "allow", "once", "master", "ok")
            queue.claim(cfg, p2["id"])
            with self.assertRaises(ValueError):  # used already: a retry files a new request
                queue.decide(cfg, p2["id"], "allow", "once", "master", "again")
            queue.answer(cfg, q["id"], "A", "user")
            with self.assertRaises(ValueError):
                queue.answer(cfg, q["id"], "B", "master")


class ProjectNameTest(unittest.TestCase):
    def test_nested_repos_and_worktrees(self):
        with TempConfig() as t:
            root = t.root / "Projects"
            for r in ("group/repo-a", "group/repo-b", "app"):
                (root / r).mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(root / r)], check=True)
            cfg = t.cfg
            self.assertEqual(cfg.project_of(str(root / "group" / "repo-a" / "src")), "group/repo-a")
            self.assertEqual(cfg.project_of(str(root / "group" / "repo-b")), "group/repo-b")
            self.assertEqual(cfg.project_of(str(root / "group")), "group")
            self.assertEqual(cfg.project_of(str(root / "app" / "x")), "app")
            subprocess.run(["git", "-C", str(root / "app"), "-c", "user.email=t@t", "-c", "user.name=t", "commit",
                            "-q", "--allow-empty", "-m", "b"], check=True)
            subprocess.run(["git", "-C", str(root / "app"), "worktree", "add", "-q", str(root / "app-review")],
                           check=True)
            self.assertEqual(cfg.project_of(str(root / "app-review")), "app")


class WaitingAcrossResumeTest(_oversight.OversightTest):
    def test_request_filed_under_the_old_id_counts(self):
        self.start_turn(0)
        self.at(0)
        queue.create(self.cfg, "question", "s1", "demo-app", question="Which layout?")
        with sessions.registry(self.cfg) as reg:
            for x in reg:
                x["previousIds"] = ["s1"]
                x["sessionId"] = "s2"
        sessions.live_update(self.cfg, "s2", state="busy", turnStartedAt=events.datetime.datetime.fromtimestamp(
            self.clock.t, events.datetime.timezone.utc).isoformat(), turnBy="orch")
        sessions.live_update(self.cfg, "s2", state="idle", turnEndedAt=events.datetime.datetime.fromtimestamp(
            self.clock.t + 180, events.datetime.timezone.utc).isoformat())
        out = self.at(3) + self.at(30)
        self.assertEqual(self.lines(out, "IDLE") + self.lines(out, "STALLED"), [], out)


class LowerConfidenceTest(unittest.TestCase):
    def test_markup_prompts_are_the_human(self):
        self.assertFalse(hook.is_orch_prompt("<div>why is this centered?</div>"))
        self.assertFalse(hook.is_orch_prompt('<Button onClick={x}> fix this'))
        self.assertFalse(hook.is_orch_prompt("<bash-input>ls</bash-input>"))
        self.assertTrue(hook.is_orch_prompt("<task-notification>done</task-notification>"))
        self.assertTrue(hook.is_orch_prompt("<system-reminder>x</system-reminder>"))

    def test_relay_reply_refused_while_the_fallback_agent_works(self):
        with TempConfig() as t:
            with store.locked(t.cfg.state_dir / "inbox.json", []) as m:
                m.append({"id": "m1", "ts": store.now(), "text": "q", "status": "working"})
            with self.assertRaises(ValueError):
                relay.reply(t.cfg, "m1", "answered", "hi")

    def setUp_gate(self, t):
        repo = t.root / "Projects" / "demo-app"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(repo)], check=True)
        sessions.register(t.cfg, "s1", "task", str(repo), "joined")
        sessions.master_heartbeat(t.cfg)
        return repo

    def test_presence_only_in_the_users_turn(self):
        with TempConfig(hold_seconds=45) as t:
            repo = self.setUp_gate(t)
            sessions.live_update(t.cfg, "s1", lastPromptAt=store.now(), turnBy="orch")
            ft = FakeTime()
            out = gate.permission_request(t.cfg, {"session_id": "s1", "cwd": str(repo), "tool_name": "Bash",
                                                  "tool_input": {"command": "touch x"},
                                                  "hook_event_name": "PermissionRequest"},
                                          clock=ft.clock, sleep=ft.sleep, judge=no_judge)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")  # queued, not prompted

    def test_an_ask_rule_after_a_used_grant_doesnt_file_again(self):
        with TempConfig(hold_seconds=45) as t:
            repo = self.setUp_gate(t)
            ev = {"session_id": "s1", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "git push"},
                  "hook_event_name": "PreToolUse", "prompt_id": "prompt-1"}
            gate.pre_tool_use(t.cfg, ev)
            item = queue.list(t.cfg)[0]
            queue.decide(t.cfg, item["id"], "allow", "once", "user", "ship it")
            self.assertEqual(gate.pre_tool_use(t.cfg, ev)["hookSpecificOutput"]["permissionDecision"], "allow")
            ft = FakeTime()
            out = gate.permission_request(t.cfg, dict(ev, hook_event_name="PermissionRequest"), clock=ft.clock,
                                          sleep=ft.sleep, judge=no_judge)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "allow")
            self.assertEqual(len(queue.list(t.cfg)), 1)
            out = gate.permission_request(t.cfg, dict(ev, hook_event_name="PermissionRequest"), clock=ft.clock,
                                          sleep=ft.sleep, judge=no_judge)  # but only once
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")

    def test_the_follow_up_must_be_the_same_call(self):
        with TempConfig(hold_seconds=45) as t:
            repo = self.setUp_gate(t)
            ev = {"session_id": "s1", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "git push"},
                  "hook_event_name": "PreToolUse", "tool_use_id": "call-1"}
            gate.pre_tool_use(t.cfg, ev)
            queue.decide(t.cfg, queue.list(t.cfg)[0]["id"], "allow", "once", "user", "ok")
            gate.pre_tool_use(t.cfg, ev)
            ft = FakeTime()
            out = gate.permission_request(t.cfg, dict(ev, hook_event_name="PermissionRequest", tool_use_id="call-2"),
                                          clock=ft.clock, sleep=ft.sleep, judge=no_judge)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")


def _own_tests_only(cls):
    """Run only the tests a subclass defines (it borrows its parent's fixtures, not its tests)."""
    for name in dir(cls):
        if name.startswith("test_") and name not in cls.__dict__:
            setattr(cls, name, None)  # not callable: unittest skips it


_own_tests_only(ServerBodyTest)
_own_tests_only(WaitingAcrossResumeTest)


if __name__ == "__main__":
    unittest.main()
