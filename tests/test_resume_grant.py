"""A background session resumed to deliver a message comes back under a new Claude session id.

Its `once` grants, open requests, mailbox and notices must follow it (seen 2026-12-12: the same write was requested
as p6..p9 under three session ids, each allowed, none used)."""
import subprocess
import unittest
from unittest import mock

from tests.helpers import TempConfig
from orchagent import cli, gate, launcher, mailbox, queue, sessions


def no_judge(cfg, item, timeout=40):
    raise AssertionError("judge must not run")


class ResumeGrantTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig(hold_seconds=45).__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "bg1", "sessionId": "s-old", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.repo), "status": "active", "rc": False})
        sessions.live_update(self.cfg, "s-old", state="idle")
        sessions.master_heartbeat(self.cfg)

    def tearDown(self):
        self.t.__exit__()

    def event(self, sid, cmd="touch x", hook="PermissionRequest"):
        return {"session_id": sid, "cwd": str(self.repo), "tool_name": "Bash", "tool_input": {"command": cmd},
                "hook_event_name": hook}

    def gate(self, sid, cmd="touch x"):
        t = [0.0]

        def clock():
            return t[0]

        def sleep(s):
            t[0] += s
        return gate.permission_request(self.cfg, self.event(sid, cmd), clock=clock, sleep=sleep, judge=no_judge,
                                       interactive=False)

    def resume(self, new_sid, text="[orchAgent] notice"):
        """launcher.message() on an idle background session whose resume returns a new session id."""
        with mock.patch.object(launcher, "agents", return_value=[]), \
                mock.patch.object(launcher, "run", return_value=(0, "")), \
                mock.patch.object(launcher, "resume_dir", return_value=str(self.repo)), \
                mock.patch.object(launcher, "_start_bg", return_value=("bg-" + new_sid, new_sid)) as start:
            out = launcher.message(self.cfg, "bgkey", text, kind="notice")
        return out, start

    # ------------------------------------------------------------------ the reported loop
    def test_once_grant_survives_resume_and_is_consumed_once(self):
        out = self.gate("s-old")
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")  # queued
        item = queue.list(self.cfg)[0]
        queue.decide(self.cfg, item["id"], "allow", "once", "user", "ok")

        self.resume("s-new")  # the decision notice wakes the session under a new id

        out = self.gate("s-new")  # the retry
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "allow")
        self.assertTrue(queue.get(self.cfg, item["id"])["consumed"])
        self.assertEqual(len(queue.list(self.cfg)), 1, "no fresh request filed")

        # once means once: a second identical call is a new request
        out = self.gate("s-new")
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertEqual(len(queue.list(self.cfg)), 2)

    def test_floor_once_grant_survives_resume(self):
        cmd = "git push origin feat"
        out = gate.pre_tool_use(self.cfg, self.event("s-old", cmd, "PreToolUse"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        item = queue.list(self.cfg)[0]
        queue.decide(self.cfg, item["id"], "allow", "once", "user", "ok")
        self.resume("s-new")
        out = gate.pre_tool_use(self.cfg, self.event("s-new", cmd, "PreToolUse"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "allow")
        out = gate.pre_tool_use(self.cfg, self.event("s-new", cmd, "PreToolUse"))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_open_request_is_not_refiled_after_resume(self):
        self.gate("s-old")
        self.resume("s-new")
        self.gate("s-new")
        self.assertEqual(len(queue.list(self.cfg)), 1)

    def test_grant_does_not_cross_to_another_session(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "other", "id": "o", "sessionId": "s-other", "name": "o", "kind": "background",
                        "project": "demo-app", "cwd": str(self.repo), "status": "active"})
        self.gate("s-old")
        queue.decide(self.cfg, queue.list(self.cfg)[0]["id"], "allow", "once", "user", "ok")
        out = self.gate("s-other")
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertFalse(queue.list(self.cfg)[0].get("consumed"))

    def test_session_grant_is_not_widened_across_resume(self):
        self.gate("s-old")
        queue.decide(self.cfg, queue.list(self.cfg)[0]["id"], "allow", "session", "user", "ok")
        self.resume("s-new")
        out = self.gate("s-new")
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")

    def test_consume_is_exactly_once(self):
        self.gate("s-old")
        item = queue.list(self.cfg)[0]
        queue.decide(self.cfg, item["id"], "allow", "once", "user", "ok")
        self.assertTrue(queue.claim(self.cfg, item["id"]))
        self.assertFalse(queue.claim(self.cfg, item["id"]))

    # ------------------------------------------------------------------ registry, mailbox, notices follow it
    def test_message_moves_registry_and_leftover_mail(self):
        out, start = self.resume("s-new", "hello")
        self.assertEqual(start.call_args.kwargs["resume"], "s-old")
        e = launcher.find(self.cfg, "bgkey")
        self.assertEqual(e["sessionId"], "s-new")
        self.assertEqual(e["previousIds"], ["s-old"])
        self.assertEqual(e["id"], "bg-s-new")
        self.assertEqual(sessions.managed_entry(self.cfg, "s-old")["key"], "bgkey")  # old id still resolves
        # mail that reached the old id after the resume started moves to the new id
        mailbox.post(self.cfg, "s-old", "late", sender="master", kind="notice")
        self.resume("s-newer", "again")
        self.assertEqual(mailbox.pending(self.cfg, "s-old"), [])

    def test_notice_for_old_id_reaches_the_resumed_session(self):
        self.resume("s-new")
        sessions.live_update(self.cfg, "s-new", state="busy")
        cli.notify_child(self.cfg, "s-old", "[orchAgent] p1 approved (once): retry it")
        self.assertEqual(mailbox.pending(self.cfg, "s-new")[-1]["text"], "[orchAgent] p1 approved (once): retry it")
        self.assertEqual(mailbox.pending(self.cfg, "s-old"), [])


if __name__ == "__main__":
    unittest.main()
