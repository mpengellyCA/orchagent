"""Regression tests for the final whole-branch review findings (C1, I1-I7, M1)."""
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from tests.test_gate import FakeTime, no_judge
from orchagent import cli, gate, mailbox, policy, queue, sessions, store


class Base(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        self.other = self.t.root / "Projects" / "other-app"
        self.other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.other)], check=True)
        sessions.register(self.cfg, "s1", "task", str(self.repo), "joined")
        sessions.master_heartbeat(self.cfg)

    def tearDown(self):
        self.t.__exit__()

    def bash(self, cmd, branch="feat", project="demo-app"):
        return policy.evaluate(self.cfg, project, "Bash", {"command": cmd}, str(self.repo), branch)

    def event(self, cmd, tool="Bash"):
        inp = {"command": cmd} if tool == "Bash" else cmd
        return {"session_id": "s1", "cwd": str(self.repo), "tool_name": tool, "tool_input": inp}


class C1FloorBypassTest(Base):
    def test_hidden_pushes_are_floor(self):
        for cmd in ["/usr/bin/git push", '"git" push', "\\git push", "git --git-dir .git push",
                    "timeout 10 git push", "env -u X git push", "echo x | xargs git push", "watch git push",
                    "bash -c -- 'git push'", "eval git push", "echo $(git push)", "echo `git push`",
                    "{ git push; }", "if true; then git push; fi", "for i in 1; do git push; done",
                    "python3 -c \"import os; os.system('git push')\"", "git subtree push --prefix x origin y",
                    "git send-pack origin", "nice -n 5 git push", "ionice -c3 git push"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).category, "floor")

    def test_publish_and_gh_are_floor(self):
        for cmd in ["twine upload dist/*", "uv publish", "poetry publish", "gh pr merge 3", "gh release create v1",
                    "gh repo delete x"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).category, "floor")

    def test_deletes_outside(self):
        for cmd in ["find .. -delete", "rsync -a --delete x/ ../other/", "mv ../other /tmp",
                    "truncate -s0 ../other/f", "find /tmp/x -name '*.o' -exec rm {} +"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).rule, "floor:delete-outside")
        self.assertEqual(self.bash("mv a.txt b.txt").category, "judge")
        self.assertEqual(self.bash("find . -name '*.o' -delete").category, "judge")

    def test_switch_to_default_then_commit(self):
        self.assertEqual(self.bash("git switch main && git commit -am x").rule, "floor:default-branch")
        self.assertEqual(self.bash("git checkout master; git merge feat").rule, "floor:default-branch")

    def test_floor_message_says_no_workaround(self):
        out = gate.pre_tool_use(self.cfg, self.event("git push"))
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Don't wait", reason)
        self.assertIn("don't try to get the same effect another way", reason)


class I1SelfApprovalTest(Base):
    def test_master_cannot_allow_floor(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push"},
                         category="floor", rule="floor:push")
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, p["id"], "allow", "once", "master", "looks fine")
        queue.decide(self.cfg, p["id"], "deny", "once", "master", "no")
        queue.decide(self.cfg, p["id"], "allow", "once", "user", "yes")

    def test_child_orch_control_and_state_writes_are_floor(self):
        for cmd in ["orch decide p5 allow --by user ok", "orch user-decide p5 allow ok", "orch user-answer q1 yes",
                    "orchagent user-decide p5 allow ok", "/x/bin/orch user-decide p5 allow",
                    f"echo {{}} > {self.cfg.state_dir}/confirm/1-2.json", f"cp x {self.cfg.state_dir}/confirm/1-2.json",
                    f"python3 -c \"open('{self.cfg.state_dir}/confirm/1-2.json', 'w')\"", "/x/bin/orch delegate demo-app y --allow-floor push",
                    "orch answer q1 yes", f"curl -X POST 127.0.0.1:{self.cfg.port}/api/queue/p5/decide",
                    f"echo x > {self.cfg.state_dir}/queue/p5.json",
                    f"cp evil.json {self.cfg.policy_dir}/delegations.json"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).category, "floor")
        for path in [self.cfg.state_dir / "queue" / "p5.json", self.cfg.policy_dir / "policy.toml",
                     self.t.path]:
            with self.subTest(path=str(path)):
                v = policy.evaluate(self.cfg, "demo-app", "Write", {"file_path": str(path), "content": "x"},
                                    str(self.repo), "feat")
                self.assertEqual(v.category, "floor")
        self.assertEqual(self.bash("orch status working").rule, "allow:orch-report")


class I2MasterDeadTest(Base):
    def test_master_alive_needs_live_watcher_pid(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        with store.locked(self.cfg.state_dir / "master.json", {}) as d:
            d["pid"] = dead.pid
            d["heartbeatEpoch"] = time.time() - (self.cfg.rearm_grace_seconds + 1)  # past the re-arm grace
        self.assertFalse(sessions.master_alive(self.cfg))

    def test_pre_tool_use_floor_master_offline(self):
        (self.cfg.state_dir / "master.json").unlink()
        os.environ["ORCH_HEADLESS"] = "0"
        out = gate.pre_tool_use(self.cfg, self.event("git push"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(queue.list(self.cfg)[0]["status"], "prompted")
        os.environ["ORCH_HEADLESS"] = "1"
        try:
            out = gate.pre_tool_use(self.cfg, self.event("git push --tags"))
        finally:
            os.environ["ORCH_HEADLESS"] = "0"
        h = out["hookSpecificOutput"]
        self.assertEqual(h["permissionDecision"], "deny")
        self.assertIn("master is offline", h["permissionDecisionReason"])


class I3FellThroughTest(Base):
    def test_fell_through_item_is_closed(self):
        (self.cfg.state_dir / "master.json").unlink()
        ft = FakeTime()
        out = gate.permission_request(self.cfg, self.event("touch x"), clock=ft.clock, sleep=ft.sleep,
                                      judge=lambda *a, **k: None, interactive=False)
        self.assertIsNone(out)
        item = queue.list(self.cfg)[0]
        self.assertEqual(item["status"], "prompted")
        self.assertEqual(item["note"], "fell through to prompt")
        self.assertEqual(queue.list(self.cfg, "open"), [])
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, item["id"], "allow", "once", "master", "late")


class I4DoubleDeliveryTest(Base):
    def test_decision_during_hold_not_mailed(self):
        def tick(n):
            if n == 2:
                cli.apply_decision(self.cfg, queue.list(self.cfg)[0]["id"], "allow", "once", "master", "ok")
        ft = FakeTime(tick)
        out = gate.permission_request(self.cfg, self.event("touch x"), clock=ft.clock, sleep=ft.sleep,
                                      judge=no_judge, interactive=False)
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "allow")
        self.assertEqual(mailbox.pending(self.cfg, "s1"), [])

    def test_decision_after_gate_left_is_mailed(self):
        ft = FakeTime(lambda n: sessions.master_heartbeat(self.cfg))
        gate.permission_request(self.cfg, self.event("touch x"), clock=ft.clock, sleep=ft.sleep, judge=no_judge,
                                interactive=False)
        cli.apply_decision(self.cfg, queue.list(self.cfg)[0]["id"], "allow", "once", "master", "ok")
        self.assertEqual(len(mailbox.pending(self.cfg, "s1")), 1)


class I5FingerprintTest(Base):
    def test_bash_fingerprint_ignores_timeout_and_background(self):
        self.assertEqual(queue.fingerprint("Bash", {"command": "git push", "timeout": 1000}),
                         queue.fingerprint("Bash", {"command": "git push", "run_in_background": True}))

    def test_newlines_are_significant(self):
        self.assertNotEqual(queue.fingerprint("Bash", {"command": "echo ok git push"}),
                            queue.fingerprint("Bash", {"command": "echo ok\ngit push"}))

    def test_master_judge_approval_does_not_unlock_floor(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push"},
                         category="judge", rule="judge")
        queue.decide(self.cfg, p["id"], "allow", "once", "master", "ok")
        out = gate.pre_tool_use(self.cfg, self.event("git push"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")


class I6SecretsTest(Base):
    def test_secret_paths_floor_for_all_file_tools(self):
        home = Path.home()
        cases = [("Grep", {"pattern": "key", "path": str(home / ".ssh")}),
                 ("Glob", {"pattern": str(home / ".ssh/**")}),
                 ("Read", {"file_path": str(home / ".aws/credentials")}),
                 ("Read", {"file_path": str(home / ".git-credentials")}),
                 ("Read", {"file_path": str(home / ".netrc")}),
                 ("Read", {"file_path": str(home / ".config/gh/hosts.yml")}),
                 ("Read", {"file_path": str(home / ".docker/config.json")}),
                 ("Grep", {"pattern": "x", "path": str(home / ".gnupg")})]
        for tool, inp in cases:
            with self.subTest(tool=tool, inp=inp):
                self.assertEqual(policy.evaluate(self.cfg, "demo-app", tool, inp, str(self.repo), "feat").rule,
                                 "floor:secrets")
        self.assertEqual(policy.evaluate(self.cfg, "demo-app", "Grep", {"pattern": "ssh", "path": str(self.repo)},
                                         str(self.repo), "feat").category, "allow")
        self.assertEqual(self.bash("cat ~/.aws/credentials").rule, "floor:secrets")


class I7DelegationTargetTest(Base):
    def test_delegation_applies_to_target_repo_only(self):
        policy.add_delegation(self.cfg, "demo-app", "pushes fine", allow_floor=["push"])
        self.assertEqual(self.bash("git push").category, "allow")
        self.assertEqual(self.bash(f"git -C {self.other} push").rule, "floor:push")
        self.assertEqual(self.bash(f"cd {self.other} && git push").rule, "floor:push")
        self.assertEqual(self.bash("cd ../other-app && git push").rule, "floor:push")
        policy.add_delegation(self.cfg, "other-app", "pushes fine", allow_floor=["push"])
        self.assertEqual(self.bash("cd ../other-app && git push").category, "allow")


class M1SignalLockTest(Base):
    def test_sigterm_while_holding_item_lock_does_not_deadlock(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge")
        handler = gate._on_term(self.cfg, p["id"])
        old = signal.signal(signal.SIGALRM, handler)
        try:
            with self.assertRaises(gate.GateKilled):
                with store.locked(queue._path(self.cfg, p["id"]), None):
                    signal.setitimer(signal.ITIMER_REAL, 0.05)
                    time.sleep(1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)


if __name__ == "__main__":
    unittest.main()
