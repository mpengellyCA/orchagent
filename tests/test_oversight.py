"""Oversight: the watcher tells the master when a managed session stops with work left (IDLE, then STALLED),
and gives it regular chances to look at sessions that are working (CHECKIN), on a default timer or at a time the
master set with `orch expect`. The incident behind it: a background session reported "Phase 4 done, next phase 5",
its turn ended (so its process exited), and only a DIGEST said so; the master sat on it for hours."""
import datetime
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from orchagent import events, queue, sessions

HOOK = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts" / "hook.py"
T0 = 1_800_000_000.0


def iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat()


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


class OversightTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        subprocess.run(["git", "init", "-q", str(self.proj)], check=True)
        sessions.register(self.cfg, "s1", "build", str(self.proj), "background")
        self.clock = Clock()
        self.w = events.Watcher(self.cfg, clock=self.clock)

    def tearDown(self):
        self.t.__exit__()

    def live(self, **f):
        sessions.live_update(self.cfg, "s1", **f)

    def report(self, kind, text, at):
        with sessions.store.locked(sessions._live_path(self.cfg, "s1"), {}) as d:
            d.setdefault("reports", []).append({"ts": iso(at), "kind": kind, "text": text})

    def at(self, minutes):
        self.clock.t = T0 + minutes * 60
        return self.w.poll()

    def start_turn(self, at_min=0, by="orch"):
        self.live(state="busy", turnStartedAt=iso(T0 + at_min * 60), turnBy=by)

    def end_turn(self, at_min):
        self.live(state="idle", turnEndedAt=iso(T0 + at_min * 60), tool="")

    def lines(self, out, kind):
        return [l for l in out if l.startswith(kind + " ")]

    # ---------------------------------------------------------------- IDLE / STALLED
    def test_turn_ending_mid_plan_is_idle_then_stalled(self):
        self.start_turn(0)
        self.at(0)  # first poll primes
        self.report("status", "Phase 4 done: Shows E01-E08. Next: phase 5", T0 + 300)
        self.end_turn(6)
        out = self.at(6)
        idle = self.lines(out, "IDLE")
        self.assertEqual(len(idle), 1, out)
        self.assertIn("build (demo-app)", idle[0])
        self.assertIn("Next: phase 5", idle[0])
        self.assertEqual(self.lines(self.at(10), "IDLE"), [])  # once
        self.assertEqual(self.lines(self.at(15), "STALLED"), [])
        stalled = self.lines(self.at(17), "STALLED")  # stall_minutes=10 after the turn end
        self.assertEqual(len(stalled), 1)
        self.assertIn("11m", stalled[0])
        self.assertEqual(self.lines(self.at(30), "STALLED"), [])
        self.assertEqual(len(self.lines(self.at(47), "STALLED")), 1)  # repeats every 30 min

    def test_milestone_done_mid_turn_then_stopping_is_idle(self):
        """The incident: milestone 2 `done`, more work, then "Phase 4 done … next phase 5" and the turn ended."""
        self.start_turn(0)
        self.at(0)
        self.report("done", "Milestone 2 done", T0 + 60)
        self.report("status", "Phase 4 done: Shows E01-E08. Next: phase 5", T0 + 120 * 60)
        self.end_turn(133)
        self.assertEqual(len(self.lines(self.at(133), "IDLE")), 1)

    def test_done_or_blocked_turn_is_not_idle(self):
        for kind in ("done", "blocked"):
            with self.subTest(kind=kind):
                self.start_turn(0)
                self.at(0)
                self.report(kind, "finished", T0 + 60)
                self.end_turn(2)
                out = self.at(2) + self.at(40)
                self.assertEqual(self.lines(out, "IDLE") + self.lines(out, "STALLED"), [], out)
                self.clock.t += 3600
                T = self.clock.t
                self.live(state="busy", turnStartedAt=iso(T), turnBy="orch")
                self.w.poll()

    def test_waiting_on_open_question_is_not_idle(self):
        self.start_turn(0)
        self.at(0)
        queue.create(self.cfg, "question", "s1", "demo-app", question="Which layout?")
        self.end_turn(3)
        out = self.at(3) + self.at(30)
        self.assertEqual(self.lines(out, "IDLE") + self.lines(out, "STALLED"), [], out)

    def test_human_driven_desktop_turn_is_not_idle(self):
        with sessions.registry(self.cfg) as reg:
            reg[0]["kind"] = "joined"
        self.start_turn(0, by="human")
        self.at(0)
        self.end_turn(3)
        out = self.at(3) + self.at(30)
        self.assertEqual(self.lines(out, "IDLE") + self.lines(out, "STALLED"), [], out)
        self.start_turn(31, by="orch")  # a turn the master started does count
        self.end_turn(33)
        self.assertEqual(len(self.lines(self.at(33), "IDLE")), 1)

    def test_new_turn_clears_stall(self):
        self.start_turn(0)
        self.at(0)
        self.end_turn(2)
        self.assertEqual(len(self.lines(self.at(2), "IDLE")), 1)
        self.start_turn(5)
        out = self.at(20) + self.at(40)
        self.assertEqual(self.lines(out, "STALLED"), [], out)

    def test_expect_snoozes_a_known_idle_session(self):
        self.start_turn(0)
        self.at(0)
        self.end_turn(2)
        self.at(2)
        sessions.set_expect(self.cfg, "s1", "the user tests on the TV", T0 + 120 * 60, now=T0 + 3 * 60)
        self.assertEqual(self.lines(self.at(60), "STALLED"), [])
        st = self.lines(self.at(120), "STALLED")
        self.assertEqual(len(st), 1)
        self.assertIn("the user tests on the TV", st[0])

    def test_stalled_session_is_announced_on_fresh_start(self):
        self.start_turn(0)
        self.end_turn(2)
        self.clock.t = T0 + 60 * 60
        w = events.Watcher(self.cfg, clock=self.clock)
        self.assertEqual(len([l for l in w.poll() if l.startswith("STALLED ")]), 1)

    def test_no_checkin_while_waiting_on_an_approval(self):
        self.start_turn(0)
        self.at(0)
        queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push"})
        self.live(state="needs_input")
        self.assertEqual(self.lines(self.at(25), "CHECKIN"), [])

    # ---------------------------------------------------------------- CHECKIN
    def test_working_session_gets_periodic_checkins_with_stats(self):
        self.start_turn(0)
        self.live(turnTools=140, tool="Bash: ctest", toolAt=iso(T0 + 19 * 60),
                  recentTools=["Bash: ctest"] * 6 + ["Edit: a.cpp", "Bash: ctest"])
        self.report("status", "Phase 5a: player OSD", T0 + 120)
        self.at(0)
        self.assertEqual(self.lines(self.at(19), "CHECKIN"), [])
        ck = self.lines(self.at(20), "CHECKIN")  # checkin_minutes=20
        self.assertEqual(len(ck), 1)
        for part in ("build (demo-app)", "20m into turn", "140 tool calls", "Phase 5a", "Bash: ctest", "x7"):
            self.assertIn(part, ck[0])
        self.assertEqual(self.lines(self.at(30), "CHECKIN"), [])
        self.assertEqual(len(self.lines(self.at(40), "CHECKIN")), 1)

    def test_expectation_due_triggers_checkin_once(self):
        self.start_turn(0)
        self.at(0)
        sessions.set_expect(self.cfg, "s1", "phase 5 committed", T0 + 8 * 60, now=T0)
        self.assertEqual(self.lines(self.at(7), "CHECKIN"), [])
        ck = self.lines(self.at(8), "CHECKIN")
        self.assertEqual(len(ck), 1)
        self.assertIn('expected "phase 5 committed"', ck[0])
        self.assertEqual(self.lines(self.at(9), "CHECKIN"), [])

    def test_expectation_met_by_done_report_is_quiet(self):
        self.start_turn(0)
        self.at(0)
        sessions.set_expect(self.cfg, "s1", "phase 5 committed", T0 + 8 * 60, now=T0)
        self.report("done", "phase 5 committed", T0 + 5 * 60)
        self.end_turn(5)
        out = self.at(5) + self.at(8) + self.at(9)
        self.assertEqual(self.lines(out, "CHECKIN"), [], out)

    def test_expect_cli(self):
        code, out, err = run_cli("expect", "build", "45", "phase", "5", "committed", sid=None)
        self.assertEqual(code, 0, err)
        exp = sessions.live_get(self.cfg, "s1")["expect"]
        self.assertEqual(exp["what"], "phase 5 committed")
        self.assertIn("45", out)

    def test_retire_ends_oversight(self):
        self.start_turn(0)
        self.end_turn(2)
        code, out, err = run_cli("retire", "build", "superseded", "by", "build-2", sid=None)
        self.assertEqual(code, 0, err)
        self.assertEqual(sessions.active_entries(self.cfg), [])
        self.clock.t = T0 + 3600
        self.assertEqual([l for l in events.Watcher(self.cfg, clock=self.clock).poll() if l.startswith("STALLED")], [])
        code, out, err = run_cli("retire", "build", sid=None)
        self.assertNotEqual(code, 0)

    # ---------------------------------------------------------------- hook bookkeeping
    def hook(self, event, payload):
        e = dict(os.environ, ORCH_CONFIG=str(self.t.path), ORCH_HEADLESS="0")
        data = {"session_id": "s1", "cwd": str(self.proj), "hook_event_name": event}
        data.update(payload)
        r = subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(data), capture_output=True,
                           text=True, env=e, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_hook_counts_tools_per_turn_and_records_who_started_it(self):
        self.hook("UserPromptSubmit", {"prompt": "[orchAgent] carry on with phase 5"})
        for c in ("ls", "ctest", "ctest"):
            self.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": c}})
        live = sessions.live_get(self.cfg, "s1")
        self.assertEqual(live["turnBy"], "orch")
        self.assertEqual(live["turnTools"], 3)
        self.assertEqual(live["recentTools"][-1], "Bash: ctest")
        self.hook("UserPromptSubmit", {"prompt": "looks good"})
        live = sessions.live_get(self.cfg, "s1")
        self.assertEqual((live["turnBy"], live["turnTools"], live["recentTools"]), ("human", 0, []))


if __name__ == "__main__":
    unittest.main()
