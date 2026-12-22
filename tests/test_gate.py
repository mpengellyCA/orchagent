import subprocess
import time
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import gate, judge, queue, sessions, store


class FakeTime:
    """A fake monotonic clock; sleep() advances it and runs an optional hook on each tick."""

    def __init__(self, on_tick=None):
        self.t = 1000.0
        self.ticks = 0
        self.on_tick = on_tick

    def clock(self):
        return self.t

    def sleep(self, s):
        self.ticks += 1
        self.t += s
        if self.on_tick:
            self.on_tick(self.ticks)


def no_judge(cfg, item, timeout=40):
    raise AssertionError("judge must not run")


class GateTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig(hold_seconds=45).__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        sessions.register(self.cfg, "s1", "task", str(self.repo), "joined")
        sessions.master_heartbeat(self.cfg)

    def tearDown(self):
        self.t.__exit__()

    def event(self, cmd="touch x", sid="s1", tool="Bash"):
        inp = {"command": cmd} if tool == "Bash" else {"file_path": cmd}
        return {"session_id": sid, "cwd": str(self.repo), "tool_name": tool, "tool_input": inp,
                "hook_event_name": "PermissionRequest"}

    def run_gate(self, ev, ft=None, judge_fn=no_judge, interactive=False):
        ft = ft or FakeTime()
        return gate.permission_request(self.cfg, ev, clock=ft.clock, sleep=ft.sleep, judge=judge_fn,
                                       interactive=interactive)

    def decision(self, out):
        return out["hookSpecificOutput"]["decision"]

    def test_unmanaged_returns_none(self):
        self.assertIsNone(self.run_gate(self.event(sid="stranger")))
        self.assertEqual(queue.list(self.cfg), [])
        self.assertIsNone(gate.pre_tool_use(self.cfg, self.event("git push", sid="stranger")))

    def test_policy_allow_immediate(self):
        out = self.run_gate(self.event("pytest -q"))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PermissionRequest")
        self.assertEqual(self.decision(out)["behavior"], "allow")
        self.assertEqual(queue.list(self.cfg), [])

    def test_policy_deny(self):
        out = self.run_gate(self.event("rm -rf /"))
        self.assertEqual(self.decision(out)["behavior"], "deny")
        self.assertIn("deny:rm-root", self.decision(out)["message"])

    def test_a_policy_deny_is_denied_before_every_call(self):
        for kind in ("joined", "desktop", "background", "tmux"):
            with sessions.registry(self.cfg) as reg:
                reg[0]["kind"] = kind
            for mode in ("default", "acceptEdits", "bypassPermissions", "plan", "auto", None):
                with self.subTest(kind=kind, mode=mode):
                    out = gate.pre_tool_use(self.cfg, {**self.event("rm -rf ~"), "permission_mode": mode})
                    self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertIn("deny:rm-root", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_decision_within_hold_allows(self):
        def tick(n):
            if n == 3:
                item = queue.list(self.cfg)[0]
                queue.decide(self.cfg, item["id"], "allow", "once", "master", "routine")
        ft = FakeTime(tick)
        out = self.run_gate(self.event(), ft)
        self.assertEqual(self.decision(out)["behavior"], "allow")
        self.assertEqual(ft.ticks, 3)
        item = queue.list(self.cfg)[0]
        self.assertTrue(item["consumed"])

    def test_deny_within_hold_returns_reason(self):
        def tick(n):
            if n == 2:
                queue.decide(self.cfg, queue.list(self.cfg)[0]["id"], "deny", "once", "master", "use make instead")
        out = self.run_gate(self.event(), FakeTime(tick))
        self.assertEqual(self.decision(out)["behavior"], "deny")
        self.assertIn("use make instead", self.decision(out)["message"])

    def test_hold_expiry_master_alive_denies_with_queued_message(self):
        ft = FakeTime(lambda n: sessions.master_heartbeat(self.cfg))
        out = self.run_gate(self.event(), ft)
        d = self.decision(out)
        item = queue.list(self.cfg)[0]
        self.assertEqual(d["behavior"], "deny")
        self.assertFalse(d["interrupt"])
        self.assertIn(item["id"], d["message"])
        self.assertIn("Don't wait", d["message"])
        self.assertEqual(item["status"], "pending")
        self.assertAlmostEqual(ft.t - 1000.0, 45, delta=1)

    def test_interactive_uses_interactive_hold(self):
        self.t.__exit__()
        self.t = TempConfig(hold_seconds=45, interactive_hold_seconds=0).__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        sessions.register(self.cfg, "s1", "task", str(self.repo), "joined")
        sessions.master_heartbeat(self.cfg)
        ft = FakeTime()
        out = self.run_gate(self.event(), ft, interactive=True)
        self.assertEqual(self.decision(out)["behavior"], "deny")
        self.assertEqual(ft.ticks, 0)

    def test_master_dies_mid_hold_runs_judge_then_falls_through(self):
        calls = []

        def judge_fn(cfg, item, timeout=40):
            calls.append(item["id"])
            return None

        def tick(n):
            if n == 4:  # heartbeat goes stale
                with store.locked(self.cfg.state_dir / "master.json", {}) as d:
                    d["heartbeatEpoch"] = time.time() - 500
                    d["heartbeat"] = "2000-01-01T00:00:00+00:00"
        ft = FakeTime(tick)
        out = self.run_gate(self.event(), ft, judge_fn=judge_fn)
        self.assertIsNone(out)
        self.assertEqual(ft.ticks, 4)
        item = queue.list(self.cfg)[0]
        self.assertEqual(calls, [item["id"]])
        self.assertEqual(item["status"], "prompted")  # closed: the human answers the normal prompt
        self.assertEqual(item["note"], "fell through to prompt")

    def test_master_offline_judge_allows(self):
        (self.cfg.state_dir / "master.json").unlink()
        out = self.run_gate(self.event(), judge_fn=lambda cfg, item, timeout=40: "allow")
        self.assertEqual(self.decision(out)["behavior"], "allow")
        item = queue.list(self.cfg)[0]
        self.assertEqual(item["decision"]["by"], "judge")
        self.assertEqual(item["decision"]["scope"], "once")

    def test_retry_after_approval_passes_and_consumes(self):
        out = self.run_gate(self.event(), FakeTime(lambda n: sessions.master_heartbeat(self.cfg)))
        self.assertEqual(self.decision(out)["behavior"], "deny")
        item = queue.list(self.cfg)[0]
        queue.decide(self.cfg, item["id"], "allow", "once", "master", "fine")
        ft = FakeTime()
        out = self.run_gate(self.event("touch   x"), ft)
        self.assertEqual(self.decision(out)["behavior"], "allow")
        self.assertEqual(ft.ticks, 0)
        self.assertTrue(queue.get(self.cfg, item["id"])["consumed"])
        self.assertEqual(len(queue.list(self.cfg)), 1)

    def test_repeat_request_reuses_open_item(self):
        hb = FakeTime(lambda n: sessions.master_heartbeat(self.cfg))
        self.run_gate(self.event(), hb)
        self.run_gate(self.event(), FakeTime(lambda n: sessions.master_heartbeat(self.cfg)))
        self.assertEqual(len(queue.list(self.cfg)), 1)

    def test_presence_window_returns_none_for_judge_but_not_floor(self):
        sessions.live_update(self.cfg, "s1", lastPromptAt=store.now())
        self.assertIsNone(self.run_gate(self.event()))
        self.assertEqual(queue.list(self.cfg), [])
        self.assertTrue(sessions.live_get(self.cfg, "s1").get("needs"))
        out = self.run_gate(self.event("git push"))
        self.assertEqual(self.decision(out)["behavior"], "deny")
        self.assertEqual(queue.list(self.cfg)[0]["category"], "floor")

    def test_presence_expired_routes_again(self):
        sessions.live_update(self.cfg, "s1", lastPromptAt="2000-01-01T00:00:00+00:00")
        out = self.run_gate(self.event(), FakeTime(lambda n: sessions.master_heartbeat(self.cfg)))
        self.assertEqual(self.decision(out)["behavior"], "deny")

    def test_pre_tool_use_floor_denied_and_escalated(self):
        out = gate.pre_tool_use(self.cfg, self.event("cd sub && git push"))
        h = out["hookSpecificOutput"]
        self.assertEqual((h["hookEventName"], h["permissionDecision"]), ("PreToolUse", "deny"))
        item = queue.list(self.cfg)[0]
        self.assertIn(item["id"], h["permissionDecisionReason"])
        self.assertIn("Don't wait", h["permissionDecisionReason"])
        self.assertEqual(item["status"], "escalated")
        self.assertEqual(item["escalation"]["why"], "floor: floor:push")
        gate.pre_tool_use(self.cfg, self.event("cd sub && git push"))
        self.assertEqual(len(queue.list(self.cfg)), 1)
        gate.pre_tool_use(self.cfg, self.event("cd sub &&  git push"))  # not what the user is shown: spaces can count
        self.assertEqual(len(queue.list(self.cfg)), 2)

    def test_pre_tool_use_non_floor_passes(self):
        self.assertIsNone(gate.pre_tool_use(self.cfg, self.event("touch x")))
        self.assertIsNone(gate.pre_tool_use(self.cfg, self.event("pytest")))
        self.assertEqual(queue.list(self.cfg), [])

    def test_pre_tool_use_floor_with_user_decision_passes(self):
        gate.pre_tool_use(self.cfg, self.event("git push"))
        item = queue.list(self.cfg)[0]
        queue.decide(self.cfg, item["id"], "allow", "once", "user", "ship it")
        out = gate.pre_tool_use(self.cfg, self.event("git push"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertTrue(queue.get(self.cfg, item["id"])["consumed"])
        out = gate.pre_tool_use(self.cfg, self.event("git push"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pre_tool_use_floor_with_delegation_passes(self):
        from orchagent import policy
        policy.add_delegation(self.cfg, "demo-app", "pushes to feature branches", allow_floor=["push"])
        self.assertIsNone(gate.pre_tool_use(self.cfg, self.event("git push")))

    def test_session_grant_emits_exact_rule(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "touch x"},
                         category="judge", rule="judge")
        queue.decide(self.cfg, p["id"], "allow", "session", "user", "fine for this session")
        out = self.run_gate(self.event())
        d = self.decision(out)
        self.assertEqual(d["behavior"], "allow")
        self.assertEqual(d["updatedPermissions"], [{"type": "addRules", "rules": [
            {"toolName": "Bash", "ruleContent": "touch x"}], "behavior": "allow", "destination": "session"}])

    def test_internal_error_returns_none(self):
        def boom(*a, **k):
            raise RuntimeError("x")
        ev = self.event()
        orig = queue.create
        queue.create = boom
        try:
            self.assertIsNone(gate.safe_permission_request(self.cfg, ev))
        finally:
            queue.create = orig


class GateKilledTest(unittest.TestCase):
    """Spike result: a human answering the dialog kills the PermissionRequest hook mid-hold."""

    def setUp(self):
        self.t = TempConfig(hold_seconds=45).__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        sessions.register(self.cfg, "s1", "task", str(self.repo), "joined")
        sessions.master_heartbeat(self.cfg)

    def tearDown(self):
        self.t.__exit__()

    def test_sigterm_marks_answered_locally(self):
        import json as _json
        import os as _os
        import signal
        import sys as _sys
        hook = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts" / "hook.py"
        ev = {"session_id": "s1", "cwd": str(self.repo), "tool_name": "Bash", "tool_input": {"command": "touch x"}}
        proc = subprocess.Popen([_sys.executable, str(hook), "PermissionRequest"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, env=dict(_os.environ, ORCH_CONFIG=str(self.t.path)))
        proc.stdin.write(_json.dumps(ev))
        proc.stdin.close()
        deadline = time.time() + 10
        # the gate files the item, then records its pid when the hold starts: wait for the pid, not the item
        while time.time() < deadline and not any(i.get("gatePid") for i in queue.list(self.cfg)):
            time.sleep(0.05)
        items = queue.list(self.cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].get("gatePid"), proc.pid)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out = proc.stdout.read()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(out, "")
        self.assertEqual(queue.get(self.cfg, items[0]["id"])["status"], "answered_locally")

    def test_normal_exit_clears_gate_pid(self):
        ft = FakeTime(lambda n: sessions.master_heartbeat(self.cfg))
        gate.permission_request(self.cfg, {"session_id": "s1", "cwd": str(self.repo), "tool_name": "Bash",
                                           "tool_input": {"command": "touch x"}},
                                clock=ft.clock, sleep=ft.sleep, judge=no_judge, interactive=False)
        item = queue.list(self.cfg)[0]
        self.assertIsNone(item.get("gatePid"))
        self.assertEqual(queue.sweep_dead_gates(self.cfg), [])
        self.assertEqual(queue.get(self.cfg, item["id"])["status"], "pending")

    def test_sweep_dead_gate(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        a = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "a"},
                         category="judge", rule="judge", gatePid=dead.pid)
        b = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "b"},
                         category="judge", rule="judge", gatePid=__import__("os").getpid())
        c = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "c"},
                         category="judge", rule="judge")
        self.assertEqual(queue.sweep_dead_gates(self.cfg), [a["id"]])
        self.assertEqual(queue.get(self.cfg, a["id"])["status"], "answered_locally")
        self.assertEqual(queue.get(self.cfg, b["id"])["status"], "pending")
        self.assertEqual(queue.get(self.cfg, c["id"])["status"], "pending")
        with self.assertRaises(ValueError):
            queue.decide(self.cfg, a["id"], "allow", "once", "master", "late")


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg

    def tearDown(self):
        self.t.__exit__()

    def stub(self, out):
        import tempfile
        self.bin_dir = getattr(self, "bin_dir", None) or tempfile.TemporaryDirectory()
        self.addCleanup(self.bin_dir.cleanup)
        p = Path(self.bin_dir.name) / "fake-claude"
        p.write_text(f"#!/bin/sh\nprintf '%s\\n' 'thinking...' '{out}'\n")
        p.chmod(0o755)
        self.t.__exit__()
        self.t = TempConfig(claude_bin=str(p)).__enter__()
        self.cfg = self.t.cfg

    def item(self, category="judge"):
        return {"id": "p1", "project": "demo-app", "tool": "Bash", "input": {"command": "touch x"},
                "category": category, "rule": category}

    def test_allow_only_on_exact_last_line(self):
        self.stub("ALLOW")
        self.assertEqual(judge.run(self.cfg, self.item()), "allow")
        self.stub("ALLOW, probably")
        self.assertIsNone(judge.run(self.cfg, self.item()))

    def test_never_runs_on_floor(self):
        self.stub("ALLOW")
        self.assertIsNone(judge.run(self.cfg, self.item("floor")))

    def test_missing_binary_is_none(self):
        self.t.__exit__()
        self.t = TempConfig(claude_bin="/nonexistent/claude").__enter__()
        self.assertIsNone(judge.run(self.t.cfg, self.item()))


if __name__ == "__main__":
    unittest.main()
