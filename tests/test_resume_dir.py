"""Waking a background session resumes it from the folder its conversation is filed under.

Reported by the orchAgent master (2026-12-21): a session that had moved into a worktree was resumed from the
folder saved at launch; `claude --resume` couldn't find the conversation there, started a blank session and the
message was lost."""
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import launcher, mailbox, sessions


class ResumeDirTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.wt = self.repo / ".claude" / "worktrees" / "feat"
        self.wt.mkdir(parents=True)
        self.home = self.t.root / "claude-home"
        self._env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home)})
        self._env.start()
        self._trust = mock.patch.object(launcher, "is_trusted", return_value=True)
        self._trust.start()
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "bgkey", "id": "bg1", "sessionId": "s-1", "name": "bg", "kind": "background",
                        "project": "demo-app", "cwd": str(self.repo), "status": "active", "rc": False})
        sessions.live_update(self.cfg, "s-1", state="idle")

    def tearDown(self):
        self._trust.stop()
        self._env.stop()
        self.t.__exit__()

    def transcript(self, folder, sid="s-1", cwds=None):
        d = self.home / "projects" / launcher._project_key(folder)
        d.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "user", "cwd": str(c), "sessionId": sid}) for c in (cwds or [folder])]
        (d / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")

    def wake(self):
        with mock.patch.object(launcher, "agents", return_value=[]), \
                mock.patch.object(launcher, "agent_state", return_value={"id": "bg1", "pid": 7}), \
                mock.patch.object(launcher, "run", return_value=(0, "")) as run, \
                mock.patch.object(launcher, "_start_bg", return_value=("bg2", "s-1")) as start:
            out = launcher.message(self.cfg, "bgkey", "[orchAgent] go on")
        return out, start, run

    def test_project_key_matches_claude_code(self):
        self.assertEqual(launcher._project_key("/home/u/Dev/App/.claude/worktrees/x"),
                         "-home-u-Dev-App--claude-worktrees-x")

    def test_moved_into_a_worktree_resumes_from_the_worktree(self):
        self.transcript(self.wt, cwds=[self.repo, self.wt])
        out, start, run = self.wake()
        self.assertEqual(start.call_args[0][1], os.path.realpath(self.wt))
        self.assertEqual(start.call_args.kwargs["resume"], "s-1")
        e = launcher.find(self.cfg, "bgkey")
        self.assertEqual((e["cwd"], e["launchCwd"]), (os.path.realpath(self.wt), str(self.repo)))

    def test_unmoved_session_resumes_from_its_folder(self):
        self.transcript(self.repo)
        out, start, _ = self.wake()
        self.assertEqual(start.call_args[0][1], os.path.realpath(self.repo))

    def test_no_transcript_gives_up_and_keeps_the_message(self):
        out, start, run = self.wake()
        start.assert_not_called()
        run.assert_not_called()  # nor is the running session stopped
        self.assertFalse(out["resumed"])
        self.assertIn("mailbox", out["delivery"])
        self.assertTrue(any("go on" in m.get("text", "") for m in mailbox.take(self.cfg, "s-1")))

    def test_a_recorded_folder_outside_the_project_is_not_used(self):
        outside = self.t.root / "elsewhere"
        outside.mkdir()
        self.transcript(outside)  # filed under a folder that isn't the saved one nor inside the project
        out, start, run = self.wake()
        start.assert_not_called()
        self.assertFalse(out["resumed"])

    def test_an_untrusted_folder_is_not_used(self):
        self.transcript(self.wt, cwds=[self.wt])
        with mock.patch.object(launcher, "is_trusted", return_value=False):
            out, start, _ = self.wake()
        start.assert_not_called()

    def test_trust_is_asked_only_for_a_folder_that_qualifies(self):
        outside = self.t.root / "elsewhere"
        outside.mkdir()
        self.transcript(outside)
        asked = []
        launcher.resume_dir("s-1", self.repo, [], trusted=lambda p: asked.append(p) or True)
        self.assertNotIn(os.path.realpath(outside), asked)

    def test_odd_session_ids_are_not_globbed(self):
        self.assertIsNone(launcher.resume_dir("../*", self.repo))
        self.assertIsNone(launcher.resume_dir("", self.repo))


if __name__ == "__main__":
    unittest.main()
