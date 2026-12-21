"""Fixes from the full-repo review (Gemini Carbon, 2026-12): what a managed session can reach through orch, the
dashboard and its own approvals."""
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import gate, launcher, mailbox, policy, queue, sessions


class FullReviewPolicyTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.repo)], check=True)

    def tearDown(self):
        self.t.__exit__()

    def rule(self, cmd, tool="Bash", cwd=None):
        inp = {"command": cmd} if tool == "Bash" else {"file_path": cmd}
        return policy.evaluate(self.cfg, "demo-app", tool, inp, str(cwd or self.repo), "feat").rule

    def test_orch_session_id_is_not_allowed_to_be_set(self):
        self.assertEqual(self.rule('ORCH_SESSION_ID=../queue/p1 orch status "x"'), "judge")
        self.assertEqual(self.rule('ORCH_CONFIG=/tmp/c.toml orch done "x"'), "judge")
        self.assertEqual(self.rule('orch status "x"'), "allow:orch-report")

    def test_master_commands_are_a_floor(self):
        for c in ["orch leave", "orch launch demo-app 'x' --permission dontAsk", "orch send k --interrupt hi",
                  "orch watch", "orch retire k why", "orch decide p1 allow", "orch expect k 10m",
                  "python3 /x/plugins/orchagent/bin/orch decide p1 allow", "python3 -m orchagent.cli decide p1",
                  'curl -X POST http://127.1:7420/api/queue/p1/decide -d "{}"', "wget -qO- localhost:7420/api/queue"]:
            with self.subTest(cmd=c):
                self.assertEqual(self.rule(c), "floor:orch-control")
        for c in ['orch status "x"', 'orch ask "A or B?"', "orch whoami", "orch join"]:
            with self.subTest(cmd=c):
                self.assertNotEqual(self.rule(c), "floor:orch-control")

    def test_claude_credentials_are_secrets(self):
        home = str(Path.home())
        for c, tool in [(f"{home}/.claude/.credentials.json", "Read"), (f"{home}/.claude.json", "Read"),
                        ("cat ~/.claude/.credentials.json", "Bash"), ("cat ~/.claude.json", "Bash"),
                        ("cat $HOME/.claude.json", "Bash")]:
            with self.subTest(cmd=c):
                self.assertEqual(self.rule(c, tool), "floor:secrets")

    def test_option_values_and_sed_reads_are_paths(self):
        cwd = Path.home() / "Projects" / "x"
        self.assertEqual(self.rule("diff -u /dev/null --to-file=../../.aws/credentials", cwd=cwd), "floor:secrets")
        self.assertEqual(self.rule("grep . --file=../../.aws/credentials", cwd=cwd), "floor:secrets")
        self.assertEqual(self.rule('sed -n "1r ../../.aws/credentials" README.md', cwd=cwd), "judge")
        self.assertEqual(self.rule("sed -n 1,5p README.md"), "allow:sed-read")

    def test_a_symlink_to_a_secret_folder_resolves(self):
        fake = self.t.root / "home"
        (fake / ".aws").mkdir(parents=True)
        (fake / ".aws" / "credentials").write_text("x")
        (self.repo / "cfg").symlink_to(fake / ".aws")
        with mock.patch.object(Path, "home", return_value=fake):
            self.assertEqual(self.rule("cat cfg/credentials"), "floor:secrets")
            (self.repo / "creds").symlink_to(fake / ".aws" / "credentials")
            self.assertEqual(self.rule("cat creds"), "floor:secrets")
            self.assertEqual(self.rule("cat cr?ds"), "floor:secrets")
            (self.repo / "a$b").symlink_to(fake / ".aws" / "credentials")
            (self.repo / "c*d").symlink_to(fake / ".aws" / "credentials")
            self.assertEqual(self.rule("cat 'a$b'"), "floor:secrets")
            self.assertEqual(self.rule("cat 'c*d'"), "floor:secrets")
            self.assertEqual(self.rule("cat c?d"), "floor:secrets")
        # a file named like the word doesn't hide what the shell expands it to
        (self.repo / "~" / ".a?s").mkdir(parents=True)
        (self.repo / "~" / ".a?s" / "credentials").write_text("decoy")
        with mock.patch.object(Path, "home", return_value=fake), mock.patch.dict(os.environ, {"HOME": str(fake)}):
            self.assertEqual(self.rule("cat ~/.a?s/credentials"), "floor:secrets")


class FullReviewGateTest(unittest.TestCase):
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

    def ptu(self, cmd):
        out = gate.pre_tool_use(self.cfg, {"session_id": "s1", "cwd": str(self.repo), "tool_name": "Bash",
                                           "tool_input": {"command": cmd}, "hook_event_name": "PreToolUse"})
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def test_unsandboxed_is_a_different_request(self):
        a = queue.fingerprint("Bash", {"command": "python3 x.py"})
        b = queue.fingerprint("Bash", {"command": "python3 x.py", "dangerouslyDisableSandbox": True})
        self.assertNotEqual(a, b)
        self.assertEqual(a, queue.fingerprint("Bash", {"command": "python3 x.py", "dangerouslyDisableSandbox": False}))

    def test_a_users_non_floor_grant_does_not_unlock_a_floor(self):
        # approved by the user while it was a judge call; it is a floor now (the branch changed, say)
        cmd = "git push"
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": cmd},
                         fingerprint=queue.fingerprint("Bash", {"command": cmd}), category="judge", rule="judge")
        queue.decide(self.cfg, p["id"], "allow", "session", "user", "ok")
        self.assertEqual(self.ptu(cmd), "deny")

    def test_a_session_grant_with_a_wildcard_adds_no_rule(self):
        self.assertIsNone(gate._exact_rule("Bash", {"command": "rm build/*.o"}))
        self.assertEqual(gate._exact_rule("Bash", {"command": "make"}), "make")

    def test_retired_sessions_are_not_gated(self):
        with sessions.registry(self.cfg) as reg:
            for e in reg:
                e["status"] = "retired"
        self.assertIsNone(sessions.managed_entry(self.cfg, "s1"))

    def test_session_ids_never_leave_their_folder(self):
        for bad in ["../queue/p1", "a/b", "", None, ".hidden", "x" * 200]:
            with self.subTest(sid=bad):
                with self.assertRaises(ValueError):
                    sessions._live_path(self.cfg, bad)
                with self.assertRaises(ValueError):
                    mailbox._path(self.cfg, bad)
        sessions._live_path(self.cfg, "0b7c2f4e-1d2a-4c55-9a51-77e3b9f0c001")
        with mock.patch.dict(os.environ, {"ORCH_SESSION_ID": "../queue/p1"}):
            self.assertNotEqual(sessions.session_id_from_process(), "../queue/p1")


class FailedResumeKeepsMailTest(unittest.TestCase):
    def test_mail_goes_back_when_the_resume_fails(self):
        with TempConfig() as t:
            repo = t.root / "Projects" / "demo-app"
            repo.mkdir()
            with sessions.registry(t.cfg) as reg:
                reg.append({"key": "bgkey", "id": "bg1", "sessionId": "s-old", "name": "bg", "kind": "background",
                            "project": "demo-app", "cwd": str(repo), "status": "active", "rc": False})
            sessions.live_update(t.cfg, "s-old", state="idle")
            mailbox.post(t.cfg, "s-old", "important", sender="master")
            with mock.patch.object(launcher, "resume_dir", return_value=str(repo)), \
                    mock.patch.object(launcher, "agents", return_value=[]), \
                    mock.patch.object(launcher, "agent_state", return_value={"id": "bg1", "pid": 7}), \
                    mock.patch.object(launcher, "run", return_value=(0, "")), \
                    mock.patch.object(launcher, "_start_bg", side_effect=RuntimeError("claude --bg failed")):
                with self.assertRaises(RuntimeError):
                    launcher.message(t.cfg, "bgkey", "wake")
            texts = [m["text"] for m in mailbox.pending(t.cfg, "s-old")]
            self.assertIn("important", texts)


if __name__ == "__main__":
    unittest.main()
