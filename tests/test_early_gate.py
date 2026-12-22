"""Sessions in orchAgent's tmux are decided in PreToolUse, before Claude Code raises its permission prompt."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from tests.test_gate import FakeTime, no_judge
from orchagent import cli, gate, policy, queue, review, sessions, store

SCRIPTS = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts"
HOOK = SCRIPTS / "hook.py"


def judge_says(answer, calls=None):
    def judge(cfg, item, timeout=40):
        if calls is not None:
            calls.append(timeout)
        return answer
    return judge


class EarlyGateBase(unittest.TestCase):
    kind = "tmux"

    def setUp(self):
        self.t = TempConfig(hold_seconds=45).__enter__()
        self.addCleanup(self.t.__exit__)
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        sessions.register(self.cfg, "s1", "task", str(self.repo), self.kind)
        sessions.master_heartbeat(self.cfg)
        # a notice to a tmux session would go through tmux
        p = mock.patch.object(cli, "notify_child", side_effect=lambda cfg, sid, text: self.notices.append(text))
        self.notices = []
        p.start()
        self.addCleanup(p.stop)

    def event(self, cmd="touch x", tool="Bash", mode="acceptEdits", **kw):
        return {"session_id": "s1", "cwd": str(self.repo), "tool_name": tool, "tool_input": {"command": cmd},
                "permission_mode": mode, "tool_use_id": "call-1", "hook_event_name": "PreToolUse", **kw}

    def pre(self, ev=None, ft=None, judge=no_judge, on_hold=None):
        ft = ft or FakeTime(self.beat)
        return gate.pre_tool_use(self.cfg, ev or self.event(), clock=ft.clock, sleep=ft.sleep, judge=judge,
                                 on_hold=on_hold)

    def pr(self, ev=None, ft=None, judge=no_judge):
        ft = ft or FakeTime(self.beat)
        return gate.permission_request(self.cfg, ev or self.event(), clock=ft.clock, sleep=ft.sleep, judge=judge)

    def beat(self, n):
        sessions.master_heartbeat(self.cfg)

    def offline(self):
        (self.cfg.state_dir / "master.json").unlink()

    def items(self):
        return queue.list(self.cfg)

    def decide(self, behavior="allow", scope="once", by="master", reason="routine", which=-1, **kw):
        return cli.apply_decision(self.cfg, self.items()[which]["id"], behavior, scope, by, reason, **kw)

    def deciding(self, *a, at=3, **kw):
        return FakeTime(lambda n: self.decide(*a, **kw) if n == at else None)

    def verdict(self, out):
        h = out["hookSpecificOutput"]
        self.assertEqual(h["hookEventName"], "PreToolUse")
        return h["permissionDecision"], h["permissionDecisionReason"]

    def pr_verdict(self, out):
        d = out["hookSpecificOutput"]["decision"]
        return d["behavior"], d.get("message", "")


class EarlyGateTest(EarlyGateBase):
    def test_master_allows_during_hold(self):
        ft = self.deciding()
        self.assertEqual(self.verdict(self.pre(ft=ft))[0], "allow")
        self.assertEqual(ft.ticks, 3)
        self.assertTrue(self.items()[0]["consumed"])
        self.assertNotIn("gatePid", self.items()[0])
        self.assertEqual(self.notices, [])  # the answer itself told the session

    def test_master_denies_during_hold(self):
        d, why = self.verdict(self.pre(ft=self.deciding("deny", reason="use make instead")))
        self.assertEqual(d, "deny")
        self.assertIn("use make instead", why)
        self.assertEqual(self.notices, [])

    def test_a_decision_that_changes_as_the_hold_claims_it(self):
        real = queue.claim
        for run, verdict in ((self.pre, self.verdict), (self.pr, self.pr_verdict)):
            for won in (True, False):
                def denied(cfg, item_id, **kw):
                    queue.decide(cfg, item_id, "deny", "once", "user", "use make instead")
                    if not won:
                        real(cfg, item_id)
                    return real(cfg, item_id, **kw)
                with self.subTest(run.__name__, won=won), mock.patch.object(queue, "claim", side_effect=denied):
                    d, why = verdict(run(self.event(f"touch {run.__name__}{won}"), ft=self.deciding()))
                    self.assertEqual(d, "deny")
                    self.assertIn("use make instead", why)

    def test_an_approval_given_anew_as_the_hold_claims_it_is_checked(self):
        real = queue.claim

        def anew(cfg, item_id, **kw):
            p = mock.patch.object(policy, "evaluate", return_value=policy.Verdict("floor", "floor:push"))
            p.start()  # e.g. another branch was checked out
            self.addCleanup(p.stop)
            queue.decide(cfg, item_id, "allow", "once", "master", "again")
            return real(cfg, item_id, **kw)
        with mock.patch.object(queue, "claim", side_effect=anew):
            d, why = self.pr_verdict(self.pr(ft=self.deciding()))
        self.assertEqual((d, "changed while it waited" in why), ("deny", True), why)

    def test_undecided_is_queued(self):
        ft = FakeTime(self.beat)
        d, why = self.verdict(self.pre(ft=ft))
        item = self.items()[0]
        self.assertEqual((d, item["status"]), ("deny", "pending"))
        self.assertIn(item["id"], why)
        self.assertIn("Don't wait", why)
        self.assertAlmostEqual(ft.t - 1000, 45, delta=1)

    def test_retry_uses_once_grant(self):
        self.pre()
        self.decide()
        self.assertEqual(self.notices, [f"[orchAgent] {self.items()[0]['id']} approved (once): retry the same call "
                                        f"from {self.repo} on branch feat"])
        ft = FakeTime()
        self.assertEqual(self.verdict(self.pre(ft=ft))[0], "allow")
        self.assertEqual((ft.ticks, len(self.items())), (0, 1))
        self.assertEqual(self.verdict(self.pre())[0], "deny")
        self.assertEqual([i["status"] for i in self.items()], ["decided", "pending"])

    def test_session_grant_keeps_applying(self):
        self.assertEqual(self.verdict(self.pre(ft=self.deciding("allow", "session", "user")))[0], "allow")
        self.assertEqual(self.verdict(self.pre(ft=FakeTime()))[0], "allow")
        self.assertEqual((len(self.items()), self.notices), (1, []))

    def test_policy_allow_is_silent(self):
        self.assertIsNone(self.pre(self.event("ls")))
        self.assertEqual(self.items(), [])

    def test_policy_deny_is_denied_at_once(self):
        for mode in ("acceptEdits", "auto"):
            d, why = self.verdict(self.pre(self.event("rm -rf /", mode=mode)))
            self.assertEqual(d, "deny")
            self.assertIn("deny:rm-root", why)
        self.assertEqual(self.items(), [])

    def test_other_tools_pass(self):
        with mock.patch.object(policy, "evaluate", return_value=policy.Verdict("judge", "judge")):
            self.assertIsNone(self.pre(self.event(tool="TaskCreate")))
            self.assertEqual(self.items(), [])
            for tool in (*gate.EARLY_TOOLS, "mcp__x__y"):
                with self.subTest(tool=tool):
                    self.assertEqual(self.verdict(self.pre(self.event(tool, tool=tool)))[0], "deny")

    def test_auto_mode_passes(self):
        for mode in ("auto", "plan", "dontAsk", "bypassPermissions", None):
            with self.subTest(mode=mode):
                self.assertIsNone(self.pre(self.event(mode=mode)))
        self.assertEqual(self.items(), [])
        for mode in ("default", "manual"):
            with self.subTest(mode=mode):
                self.assertEqual(self.verdict(self.pre(self.event(mode=mode)))[0], "deny")

    def test_present_user_gets_prompt(self):
        sessions.live_update(self.cfg, "s1", lastPromptAt=store.now(), turnBy="human")
        self.assertIsNone(self.pre())
        self.assertEqual(self.items(), [])
        self.assertFalse(sessions.live_get(self.cfg, "s1").get("needs"))  # no prompt yet, and maybe none
        self.assertIsNone(self.pr())  # the prompt itself stays too
        sessions.live_update(self.cfg, "s1", turnBy="orch")
        self.assertEqual(self.verdict(self.pre())[0], "deny")

    def test_present_user_does_not_waste_a_grant(self):
        self.pre()
        self.decide()
        sessions.live_update(self.cfg, "s1", lastPromptAt=store.now(), turnBy="human")
        self.assertEqual(self.verdict(self.pre())[0], "allow")

    def test_hold_is_announced_only_when_it_starts(self):
        held = []
        self.pre(self.event("ls"), on_hold=lambda: held.append(1))
        self.pre(self.event("git push"), on_hold=lambda: held.append(1))
        self.assertEqual(held, [])
        self.pre(on_hold=lambda: held.append(1))
        self.assertEqual(held, [1])


class OfflineTest(EarlyGateBase):
    def setUp(self):
        super().setUp()
        self.offline()

    def test_master_offline_never_prompts(self):
        d, why = self.verdict(self.pre(judge=judge_says(None)))
        item = self.items()[0]
        self.assertEqual((d, item["status"]), ("deny", "pending"))
        self.assertIn("offline", why)
        self.assertIn(item["id"], why)

    def test_the_backstop_never_prompts_either(self):
        d, why = self.pr_verdict(self.pr(judge=judge_says(None)))
        self.assertEqual((d, self.items()[0]["status"]), ("deny", "pending"))
        self.assertIn("offline", why)
        d, why = self.pr_verdict(self.pr(self.event("git push")))
        self.assertEqual((d, self.items()[1]["status"]), ("deny", "escalated"))
        self.assertIn("offline", why)

    def test_floor_and_unfinished_checks_never_prompt(self):
        self.assertEqual(self.verdict(self.pre(self.event("git push")))[0], "deny")
        self.assertEqual(self.items()[0]["status"], "escalated")
        for rule in gate.UNFINISHED:
            with mock.patch.object(policy, "evaluate", return_value=policy.Verdict("judge", rule)):
                self.assertEqual(self.verdict(self.pre())[0], "deny")

    def test_judge_allows_once(self):
        self.assertEqual(self.verdict(self.pre(judge=judge_says("allow")))[0], "allow")
        item = self.items()[0]
        self.assertEqual((item["decision"]["by"], item["consumed"]), ("judge", True))

    def test_a_retry_does_not_ask_the_judge_again(self):
        calls = []
        self.pre(judge=judge_says(None, calls))
        self.assertEqual(self.verdict(self.pre(judge=judge_says("allow", calls)))[0], "deny")
        self.assertEqual(self.pr_verdict(self.pr(judge=judge_says("allow", calls)))[0], "deny")
        self.assertEqual((len(calls), len(self.items())), (1, 1))

    def test_the_judge_does_not_decide_what_the_master_escalated(self):
        self.beat(0)
        self.pre()
        queue.escalate(self.cfg, self.items()[0]["id"], "for the user")
        self.offline()
        self.assertEqual(self.verdict(self.pre())[0], "deny")  # no_judge: it must not run
        self.assertEqual(self.items()[0]["status"], "escalated")

    def test_a_decision_made_while_the_judge_runs_stands(self):
        for run in (self.pre, self.pr):
            for answer in ("allow", None):
                with self.subTest(run=run.__name__, judge=answer):
                    def judge(cfg, item, timeout=40):
                        self.decide("deny", reason="not that")
                        return answer
                    self.assertIn("not that", json.dumps(run(judge=judge)))
                    self.assertEqual(self.items()[-1]["decision"]["by"], "master")
        self.assertEqual(self.notices, [])

    def test_the_judge_cannot_allow_what_is_escalated_while_it_runs(self):
        def judge(cfg, item, timeout=40):
            queue.escalate(self.cfg, item["id"], "for the user")
            return "allow"
        for kind in ("tmux", "background", "joined"):
            for run in (self.pre, self.pr) if kind == "tmux" else (self.pr,):
                with self.subTest(kind=kind, run=run.__name__):
                    with sessions.registry(self.cfg) as reg:
                        reg[0]["kind"] = kind
                    out = json.dumps(run(self.event(f"touch {kind}-{run.__name__}"), judge=judge))
                    self.assertIn('"deny"', out)
                    self.assertNotIn('"allow"', out)
                    self.assertEqual(self.items()[-1]["status"], "escalated")

    def test_hold_and_judge_fit_the_budget(self):
        self.beat(0)
        ft, calls = FakeTime(), []

        def tick(n):
            if ft.t - 1000 >= 44:
                store.write(self.cfg.state_dir / "master.json", {})
        ft.on_tick = tick
        self.pre(ft=ft, judge=judge_says(None, calls))
        self.assertLessEqual(ft.t - 1000 + calls[0], gate.EARLY_BUDGET)
        # policy evaluation again, then the watchdog's cleanup, before Claude Code's 90 s
        self.assertLess(gate.EARLY_BUDGET + 8, 85)


class RecheckTest(EarlyGateBase):
    """An approval given during the hold is for the call as it was checked when the hold began."""

    def approve_and(self, change):
        def tick(n):
            if n == 2:
                change()
                self.decide()
        return FakeTime(tick)

    def test_a_call_that_became_a_floor_is_stopped(self):
        real, now = policy.evaluate, []

        def evaluate(*a, **k):
            return now[0] if now else real(*a, **k)
        with mock.patch.object(policy, "evaluate", side_effect=evaluate):
            ft = self.approve_and(lambda: now.append(policy.Verdict("floor", "floor:push")))
            self.assertEqual(self.verdict(self.pre(ft=ft))[0], "deny")
        self.assertEqual([i["category"] for i in self.items()], ["judge", "floor"])
        self.assertFalse(self.items()[0].get("consumed"))

    def test_code_that_changed_during_the_hold_is_stopped(self):
        clean, flagged = None, {"report": [], "leftOut": {}, "flagged": 1, "files": ["a.py"], "hashes": {"a.py": "h"},
                                "common": "/r", "at": 1}
        seen = [clean]
        with mock.patch.object(review, "check_run", side_effect=lambda *a, **k: seen[-1]):
            ft = self.approve_and(lambda: seen.append(flagged))
            self.assertEqual(self.verdict(self.pre(self.event("pytest -q && touch x"), ft=ft))[0], "deny")
        self.assertEqual([i["rule"] == review.RULE for i in self.items()], [False, True])

    def test_flagged_code_is_not_held(self):
        flagged = {"report": [], "leftOut": {}, "flagged": 1, "files": ["a.py"], "hashes": {"a.py": "h"}, "common": "/r", "at": 1}
        ft = FakeTime()
        with mock.patch.object(review, "check_run", return_value=flagged):
            self.assertEqual(self.verdict(self.pre(self.event("pytest -q && touch x"), ft=ft))[0], "deny")
        self.assertEqual((ft.ticks, self.items()[0]["rule"]), (0, review.RULE))

    def test_a_call_the_policy_now_denies_is_stopped(self):
        real, now = policy.evaluate, []
        with mock.patch.object(policy, "evaluate", side_effect=lambda *a, **k: now[0] if now else real(*a, **k)):
            ft = self.approve_and(lambda: now.append(policy.Verdict("deny", "deny:rm-root")))
            d, why = self.verdict(self.pre(ft=ft))
        self.assertEqual(d, "deny")
        self.assertIn("deny:rm-root", why)

    def test_a_denial_stands_when_the_policy_now_allows(self):
        real, now = policy.evaluate, []

        def tick(n):
            if n == 2:
                now.append(policy.Verdict("allow", "allow:x"))
                self.decide("deny", reason="no")
        with mock.patch.object(policy, "evaluate", side_effect=lambda *a, **k: now[0] if now else real(*a, **k)):
            self.assertEqual(self.verdict(self.pre(ft=FakeTime(tick)))[0], "deny")


class OnceTest(EarlyGateBase):
    def asked(self, cmd="touch x", prompt="prompt-1"):
        """The PermissionRequest a user's own `ask` rule raises after PreToolUse allowed the call. Claude Code
        2.1.355 sends no tool_use_id with it."""
        ev = self.event(cmd, hook_event_name="PermissionRequest", prompt_id=prompt)
        del ev["tool_use_id"]
        return self.pr_verdict(self.pr(ev))[0]

    def allowed(self, **kw):
        ev = self.event(prompt_id="prompt-1", **kw)
        self.assertEqual(self.verdict(self.pre(ev, ft=self.deciding()))[0], "allow")

    def test_follow_up_after_an_approval_in_the_hold(self):
        self.allowed()
        self.assertEqual(self.asked(), "allow")
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(self.asked(), "deny")  # once
        self.assertEqual(len(self.items()), 2)

    def test_follow_up_after_a_late_approval(self):
        self.pre()
        self.decide()
        self.assertEqual(self.verdict(self.pre(self.event(prompt_id="prompt-1"), ft=FakeTime()))[0], "allow")
        self.assertEqual(self.asked(), "allow")

    def test_follow_up_needs_the_same_prompt(self):
        self.allowed()
        for prompt in ("prompt-2", "", None):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.asked(prompt=prompt), "deny")

    def test_follow_up_needs_a_prompt_id(self):
        self.assertEqual(self.verdict(self.pre(ft=self.deciding()))[0], "allow")
        self.assertEqual(self.asked(prompt=None), "deny")

    def test_follow_up_is_only_for_the_last_call_let_through(self):
        for later in ("ls", "touch y"):
            with self.subTest(later=later):
                self.allowed()
                ev = self.event(later, prompt_id="prompt-1", tool_use_id="call-2")
                self.pre(ev, ft=FakeTime() if later == "ls" else self.deciding())
                self.assertEqual(self.asked(), "deny")
                self.decide("deny")
                self.pre()  # uses that denial

    def test_a_refused_call_in_between_changes_nothing(self):
        self.allowed()
        self.assertEqual(self.verdict(self.pre(self.event("git push", prompt_id="prompt-1")))[0], "deny")
        self.assertEqual(self.asked(), "allow")

    def test_follow_up_expires(self):
        self.allowed()
        queue._update(self.cfg, self.items()[0]["id"],
                      lambda it: it.update(consumedAt="2000-01-01T00:00:00+00:00"))
        self.assertEqual(self.asked(), "deny")

    def test_follow_up_with_call_ids_compares_them(self):
        self.allowed()
        self.assertEqual(self.pr_verdict(self.pr(self.event(prompt_id="prompt-1", tool_use_id="call-2")))[0], "deny")
        self.assertEqual(self.pr_verdict(self.pr(self.event(prompt_id="prompt-1")))[0], "allow")

    def test_a_grant_used_by_a_parallel_call_is_not_used_twice(self):
        for run in (self.pre, self.pr):
            with self.subTest(run=run.__name__):
                def tick(n):
                    if n == 2:
                        it = self.decide()
                        queue.claim(self.cfg, it["id"], by="pre_tool_use", call="call-2")
                out = json.dumps(run(ft=FakeTime(tick)))
                self.assertIn('"deny"', out)
                self.assertNotIn('"allow"', out)

    def test_an_item_closed_elsewhere_is_not_a_yes(self):
        for run in (self.pre, self.pr):
            with self.subTest(run=run.__name__):
                ft = FakeTime(lambda n: queue.mark_answered_locally(self.cfg, self.items()[-1]["id"]))
                self.assertIn('"deny"', json.dumps(run(ft=ft)))


class OneGrantOneCallTest(EarlyGateBase):
    """Every session kind: a `once` approval serves exactly one call."""

    def each(self, check):
        for kind in ("background", "joined", "tmux"):
            for run in (self.pre, self.pr) if kind == "tmux" else (self.pr,):
                with self.subTest(kind=kind, run=run.__name__):
                    with sessions.registry(self.cfg) as reg:
                        reg[0]["kind"] = kind
                    check(run, self.event(f"touch {kind}-{run.__name__}"))

    def behavior(self, out):
        h = out["hookSpecificOutput"]
        return h.get("permissionDecision") or h["decision"]["behavior"]

    def test_a_grant_used_while_the_judge_runs(self):
        self.offline()

        def judge(cfg, item, timeout=40):  # a parallel identical call gets the approval and uses it
            self.decide()
            self.assertTrue(queue.claim(self.cfg, item["id"]))
            return "allow"
        self.each(lambda run, ev: self.assertEqual(self.behavior(run(ev, judge=judge)), "deny"))

    def test_two_calls_holding_one_request(self):
        def check(run, ev):
            other = []

            def tick(n):  # the second call holds the same request, sees the approval first and uses it
                if not other:
                    other.append(run(dict(ev, tool_use_id="call-2"), ft=self.deciding(at=2)))
            mine = run(ev, ft=FakeTime(tick))
            self.assertEqual([self.behavior(o) for o in (*other, mine)], ["allow", "deny"])
        self.each(check)

    def test_a_session_grant_serves_both(self):
        def check(run, ev):
            other = []

            def tick(n):
                if not other:
                    other.append(run(dict(ev, tool_use_id="call-2"),
                                     ft=self.deciding("allow", "session", "user", at=2)))
            mine = run(ev, ft=FakeTime(tick))
            self.assertEqual([self.behavior(o) for o in (*other, mine)], ["allow", "allow"])
        self.each(check)

    def test_a_request_closed_while_the_judge_runs_is_not_called_queued(self):
        self.offline()
        for close in (queue.mark_prompted, queue.mark_answered_locally):
            def judge(cfg, item, timeout=40):
                close(self.cfg, item["id"])
                return "allow"

            def check(run, ev):
                out = run(ev, judge=judge)
                self.assertEqual(self.behavior(out), "deny")
                self.assertIn("was closed", json.dumps(out))
                self.assertNotIn("queued", json.dumps(out))
            self.each(check)


class LateTest(EarlyGateBase):
    """The hold ends without its answer being used: no decision is lost."""

    def test_a_decision_as_the_hold_ends_is_announced(self):
        real = gate.queued_message

        def message(item, cfg=None):  # after the last look at the item, before the cleanup
            self.decide()
            return real(item, cfg)
        with mock.patch.object(gate, "queued_message", side_effect=message):
            self.assertEqual(self.verdict(self.pre())[0], "deny")
        self.assertEqual(self.notices, [f"[orchAgent] {self.items()[0]['id']} approved (once): retry the same call "
                                        f"from {self.repo} on branch feat"])
        self.assertEqual(self.verdict(self.pre(ft=FakeTime()))[0], "allow")

    def killed(self, sig, decide):
        before = signal.getsignal(sig)

        def tick(n):
            if decide:
                self.decide()
            os.kill(os.getpid(), sig)
        out = self.pre(ft=FakeTime(tick))
        self.assertIs(signal.getsignal(sig), before)
        self.assertEqual(self.verdict(out)[0], "deny")
        return self.items()[-1]

    def test_killed_mid_hold(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                item = self.killed(sig, decide=False)
                self.assertEqual(item["status"], "pending")  # nobody answered it: there was no dialog
                self.assertNotIn("gatePid", item)
        self.assertEqual(self.notices, [])
        item = self.killed(signal.SIGTERM, decide=True)
        self.assertFalse(item.get("consumed"))
        self.assertEqual(self.notices, [f"[orchAgent] {item['id']} approved (once): retry the same call "
                                        f"from {self.repo} on branch feat"])

    def test_killed_during_the_recheck(self):
        real, armed = subprocess.run, []

        def run(argv, *a, **kw):
            if armed and "symbolic-ref" in argv:  # the branch lookup, which catches every Exception
                armed.clear()
                os.kill(os.getpid(), signal.SIGTERM)
            return real(argv, *a, **kw)

        def tick(n):
            self.decide()
            armed.append(1)
        with mock.patch.object(gate.subprocess, "run", side_effect=run):
            self.assertEqual(self.verdict(self.pre(ft=FakeTime(tick)))[0], "deny")
        item = self.items()[0]
        self.assertFalse(item.get("consumed"))
        self.assertEqual(self.notices, [f"[orchAgent] {item['id']} approved (once): retry the same call "
                                        f"from {self.repo} on branch feat"])

    def test_a_finishing_gate_leaves_a_parallel_ones_pid(self):
        other = subprocess.Popen(["sleep", "30"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)

        def tick(n):  # an identical call starts holding the same request
            self.beat(n)
            queue._update(self.cfg, self.items()[0]["id"], lambda it: it.update(gatePid=other.pid))
        real = gate.queued_message
        with mock.patch.object(gate, "queued_message", side_effect=lambda *a: (self.decide(), real(*a))[1]):
            self.assertEqual(self.verdict(self.pre(ft=FakeTime(tick)))[0], "deny")
        self.assertEqual(self.items()[0]["gatePid"], other.pid)
        self.assertEqual(self.notices, [])  # the other gate returns that decision

    def test_sweep_leaves_a_dead_early_gates_item_open(self):
        dead = subprocess.Popen(["true"])
        dead.wait()

        def tick(n):  # as a SIGKILL would leave it
            queue._update(self.cfg, self.items()[0]["id"], lambda it: it.update(gatePid=dead.pid))
            self.assertEqual(queue.sweep_dead_gates(self.cfg), [])
            self.assertEqual(self.items()[0]["status"], "pending")
            self.assertNotIn("gatePid", self.items()[0])
        self.pre(ft=FakeTime(lambda n: tick(n) if n == 1 else self.beat(n)))


class UnchangedTest(EarlyGateBase):
    kind = "background"

    def test_background_unchanged(self):
        self.assertIsNone(self.pre())
        self.assertEqual(self.items(), [])
        self.offline()
        self.assertIsNone(self.pr(judge=judge_says(None)))
        self.assertEqual(self.items()[0]["status"], "prompted")

    def test_other_kinds_unchanged(self):
        for kind in ("background", "desktop", "joined"):
            with self.subTest(kind=kind):
                with sessions.registry(self.cfg) as reg:
                    reg[0]["kind"] = kind
                self.assertIsNone(self.pre())
                self.assertIsNone(self.pre(self.event("rm -rf /")))
                self.assertEqual(self.items(), [])


class HookTest(EarlyGateBase):
    """The real hook process."""

    def start(self, ev):
        p = subprocess.Popen([sys.executable, str(HOOK), "PreToolUse"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, env=dict(os.environ))
        self.addCleanup(p.stdout.close)
        p.stdin.write(json.dumps(ev))
        p.stdin.close()
        return p

    def finish(self, p):
        out = p.stdout.read()
        self.assertEqual(p.wait(timeout=10), 0)
        return json.loads(out)

    def hold(self):
        p = self.start(self.event())
        self.addCleanup(p.kill)
        end = time.time() + 10
        while time.time() < end and not any(i.get("gatePid") for i in self.items()):
            time.sleep(0.02)
        return p

    def live(self):
        return sessions.live_get(self.cfg, "s1")

    def test_hook_failure_denies(self):
        (self.cfg.state_dir / "queue").write_text("")  # not a folder: the request can't be filed
        self.assertEqual(self.verdict(self.finish(self.start(self.event())))[0], "deny")
        self.assertIn("PreToolUse", (self.cfg.state_dir / "hook-errors.log").read_text())

    def test_live_state_while_held_and_after_a_denial(self):
        p = self.hold()
        self.assertEqual((self.live()["state"], self.live()["tool"]), ("busy", "Bash: touch x"))
        self.decide("deny", reason="no")
        self.assertEqual(self.verdict(self.finish(p))[0], "deny")
        self.assertEqual((self.live()["state"], self.live()["tool"], self.live()["turnTools"]), ("busy", "", 1))

    def test_live_state_after_an_approval(self):
        p = self.hold()
        self.decide()
        self.assertEqual(self.verdict(self.finish(p))[0], "allow")
        self.assertEqual((self.live()["tool"], self.live()["turnTools"]), ("Bash: touch x", 1))

    def test_a_killed_hold_denies(self):
        p = self.hold()
        p.send_signal(signal.SIGTERM)
        self.assertEqual(self.verdict(self.finish(p))[0], "deny")
        self.assertEqual(self.items()[0]["status"], "pending")


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS))
        self.addCleanup(sys.path.remove, str(SCRIPTS))
        import hook
        self.hook = hook
        p = mock.patch.dict(hook._state, printed=False, managed=True, background=True, event="PreToolUse")
        p.start()
        self.addCleanup(p.stop)

    def test_hooks_json_outlasts_the_watchdog(self):
        conf = json.loads((SCRIPTS.parent / "hooks" / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(conf[0]["hooks"][0]["timeout"], 90)
        self.assertEqual(self.hook.WATCHDOG["PreToolUse"], 8.0)
        self.assertLess(self.hook.HOLD_WATCHDOG + self.hook.CLEANUP_SECONDS, 90)

    def test_a_hold_rearms_it_to_the_time_since_the_start(self):
        with mock.patch.object(self.hook.signal, "setitimer") as timer, \
                mock.patch.object(self.hook.signal, "signal"), \
                mock.patch.object(self.hook.time, "monotonic", side_effect=[100.0, 106.0]):
            self.hook._arm("PreToolUse")
            self.hook._arm_hold()
        self.assertEqual([c.args[1] for c in timer.call_args_list], [8.0, 79.0])

    def test_running_out_during_a_hold_denies_then_cleans_up(self):
        self.hook._state["holding"] = True
        with mock.patch.object(self.hook.signal, "setitimer") as timer, \
                mock.patch.object(self.hook.os, "_exit", side_effect=SystemExit) as leave, \
                mock.patch.object(sys, "stdout") as so:
            with self.assertRaises(self.hook.HookTimeout):  # unwinds the hold: its cleanup runs
                self.hook._on_alarm(None, None)
            leave.assert_not_called()
            self.assertEqual(timer.call_args.args[1], self.hook.CLEANUP_SECONDS)
            with self.assertRaises(SystemExit):  # and the cleanup has its own limit
                self.hook._on_alarm(None, None)
        self.assertEqual(so.write.call_count, 1)
        written = json.loads(so.write.call_args.args[0])
        self.assertEqual(written["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
