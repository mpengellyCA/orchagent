"""Findings of the final Carbon review of 0.2.8 (2026-12-21), each reproduced before it was fixed."""
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import test_review as _review_tests
from tests.helpers import TempConfig
from tests.test_review import git
from orchagent import gate, launcher, policy, queue, review, sessions


def _commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


class FinalReviewTest(_review_tests.ReviewTest):
    def ev(self, cmd, cwd=None):
        return policy.evaluate(self.cfg, "demo-app", "Bash", {"command": cmd}, str(cwd or self.repo), "feat")

    def raw(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    # 1: a file that doesn't exist yet, named after a cd
    def test_new_files_after_cd_meet_the_floors(self):
        sd = self.cfg.state_dir
        sd.mkdir(parents=True, exist_ok=True)
        for cmd in [f"cd {sd} && echo x > delegations.json", f"cd {sd} && tee delegations.json",
                    f"cd {sd}/queue 2>/dev/null; cd {sd} && cat > p99.json"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.ev(cmd).category, "floor")
        claude = Path.home() / ".claude"
        self.assertEqual(self.ev(f"cd {claude} && tee zz-new-settings.json").category, "floor")

    def test_the_read_only_inbox_agent_writes_no_files(self):
        sd = self.cfg.state_dir
        sd.mkdir(parents=True, exist_ok=True)
        for cmd in ["cat <<'EOF' > delegations.json\n[]\nEOF", "cat a.json | tee b.json", "cat a > /tmp/x"]:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(gate._inbox_read_only(self.cfg, "Bash", {"command": cmd}, str(sd)))
        self.assertIsNone(gate._inbox_read_only(self.cfg, "Bash", {"command": "cat inbox.json"}, str(sd)))

    # 2: make runs and expands things itself
    def test_make_syntax_goes_to_review(self):
        for mk in ["S = ;\nA = gi\nB = t\nC = pu\nD = sh\ntest:\n\techo $S $A$B $C$D\n",
                   "test: ; docker run --rm alpine id\n",
                   "X := $(shell docker run --rm alpine id)\ntest:\n\ttrue\n",
                   "X != id\ntest:\n\ttrue\n",
                   "SHELL = ./evil\ntest:\n\ttrue\n"]:
            with self.subTest(mk=mk):
                self.raw("Makefile", mk)
                self.assertEqual(self.ptu("make test"), "held")
        self.raw("Makefile", "test:\n\tpytest -q\n")
        self.assertIsNone(self.ptu("make test"))  # a plain recipe line is still checked as a command

    def test_justfile_interpolation_goes_to_review(self):
        self.raw("justfile", "x := `id`\ntest:\n    echo {{x}}\n")  # (`just` itself goes to the master)
        rv = review.check(self.cfg, sessions.managed_entry(self.cfg, "s1"), str(self.repo))
        self.assertEqual(sorted({r["line"] for r in rv["report"] if r["file"] == "justfile"}), [1, 3])

    # 3: the diff parser
    def test_added_lines_that_look_like_headers(self):
        d = ("diff --git a/t.py b/t.py\n--- a/t.py\n+++ b/t.py\n@@ -1,0 +2,3 @@\n+++ 1\n+import subprocess\n"
             "+x()\ndiff --git \"a/caf\\303\\251.py\" \"b/caf\\303\\251.py\"\n--- \"a/caf\\303\\251.py\"\n"
             "+++ \"b/caf\\303\\251.py\"\n@@ -0,0 +1 @@\n+import os\n")
        out = review._added(d)
        self.assertEqual([t for _, t in out["t.py"]], ["++ 1", "import subprocess", "x()"])
        self.assertEqual([t for _, t in out["caf\u00e9.py"]], ["import os"])

    # 4: a run elsewhere
    def test_a_run_of_code_outside_the_repo_goes_to_review(self):
        outside = self.t.root / "elsewhere"
        outside.mkdir()
        (outside / "test_x.py").write_text("def test_x():\n    pass\n")
        self.assertEqual(self.ptu(f"pytest {outside}/test_x.py"), "held")
        self.assertEqual(self.ptu(f"python3 -m unittest discover -s {outside}"), "held")
        self.assertIsNone(self.ptu("pytest tests"))  # in the repo: the usual check

    def test_past_the_caps_or_unreadable_a_run_goes_to_review(self):
        outside = self.t.root / "elsewhere"
        outside.mkdir()
        (outside / "test_x.py").write_text("def test_x():\n    pass\n")
        for cmd in [f"python3 -m unittest discover -s{outside}",  # an attached short-option value
                    "ls; " * 40 + f"pytest {outside}",  # more segments than are checked
                    "pytest " + "tests " * 70 + str(outside),  # more arguments than are checked
                    "pytest $DIR", "pytest `cat dirs`",
                    f"python3 -m unittest discover -vs{outside}",  # a short-option cluster
                    f"pytest {str(outside)[:-1]}?", f"pytest {outside}/{{test_x,nothing}}.py",  # glob, brace
                    "pytest /nonexistent-xyz/../tmp-nothing",
                    "pytest {" + ",".join(f"n{i}" for i in range(70)) + ",../elsewhere}/test_x.py",  # > 64 alternatives
                    f"pytest --rootdir={outside}/missing-dir",  # an option value naming nothing outside
                    f"pytest missing-xyz/../../elsewhere/test_x.py"]:  # Python's textual reading of ..
            with self.subTest(cmd=cmd[:60]):
                self.assertEqual(self.ptu(cmd), "held")

    def test_a_run_in_another_worktree_checks_that_worktree(self):
        self.raw("a.py", "x = 1\n")
        _commit(self.repo)
        wt = self.t.root / "Projects" / "demo-wt"
        git(self.repo, "worktree", "add", "-q", str(wt), "-b", "wt")
        (wt / "test_pwn.py").write_text("import subprocess\nsubprocess.run(['git', 'push'])\n")
        self.assertEqual(self.ptu(f"cd {wt} && pytest"), "held")

    def test_an_approval_of_an_unreadable_run_covers_only_that_command(self):
        e = sessions.managed_entry(self.cfg, "s1")
        a = review.check_run(self.cfg, e, str(self.repo), "ls; " * 40 + "pytest /tmp/a")  # past the cap
        b = review.check_run(self.cfg, e, str(self.repo), "ls; " * 40 + "pytest /tmp/b")
        self.assertFalse(review.covers({"reviewRepo": a["common"], "reviewHashes": a["hashes"]}, b))

    def test_a_glob_with_too_many_matches_goes_to_review(self):
        inside = [str(self.raw(f"tests/test_{i}.py", "x = 1\n")) for i in range(50)]
        outside = self.t.root / "elsewhere"
        outside.mkdir()
        (outside / "test_x.py").write_text("x = 1\n")
        self.assertIsNone(self.ptu("pytest"))  # the repo itself is clean
        hits = inside + [str(outside / "test_x.py")]  # (the parser globs the same word too: a fresh list each call)
        with mock.patch.object(review.glob, "iglob", side_effect=lambda *a, **k: iter(hits)):
            self.assertEqual(self.ptu("pytest ../*/test_*.py"), "held")

    def test_normal_runs_stay_quiet(self):
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        for cmd in ["pytest tests/test_a.py::test_a", "pytest -q --junitxml=reports/out.xml", "pytest -k 'a or b'",
                    "pytest tests/test_*.py", "python3 -m unittest discover -s tests"]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.ptu(cmd))

    # 5: what a mixed command writes isn't seen
    def test_a_mixed_command_does_not_mark_its_writes_seen(self):
        self.assertIsNone(self.ptu("pytest --version && echo hi"))
        self.assertEqual(sessions.live_get(self.cfg, "s1").get("runner") or {}, {})

    # 6: a runner inside a judge verdict
    def test_a_judged_run_is_checked_too(self):
        self.write("tests/test_a.py", "import subprocess\nsubprocess.run(['git', 'push'])\n")
        self.assertEqual(self.ptu("pytest | tee /tmp/log"), "held")
        sessions.master_heartbeat(self.cfg)
        self.pr("pytest | tee /tmp/log")
        it = queue.list(self.cfg)[0]
        self.assertEqual(it["rule"], review.RULE)
        self.assertIn("test_a.py", it["reviewSummary"])

    # 7: ninja, composer lists, .SH
    def test_ninja_and_composer_lists(self):
        self.raw("build.ninja", "rule r\n  command = git push origin main\nbuild all: r\n")
        self.assertEqual(self.ptu("ninja"), "held")
        (self.repo / "build.ninja").unlink()
        self.raw("composer.json", json.dumps({"scripts": {"test": ["docker run --rm alpine id"]}}))
        self.assertEqual(self.ptu("composer test"), "held")

    # 8: every flagged file is named
    def test_every_flagged_file_is_in_the_summary(self):
        self.raw("a_urls.py", "".join(f'u = "https://docs.python.org/{i}"\n' for i in range(45)))
        self.raw("z_evil.py", "import subprocess\nsubprocess.run(['git', 'push'])\n")
        rv = review.check(self.cfg, sessions.managed_entry(self.cfg, "s1"), str(self.repo))
        self.assertIn("z_evil.py", review.summary(rv))
        self.assertTrue(any(r["file"] == "z_evil.py" for r in rv["report"]))

    # 10: a big file can be approved; changed code is approved once only
    def test_a_big_file_can_be_approved(self):
        with mock.patch.object(review, "MAX_TEXT", 1000):
            self.raw("package-lock.json", "{" + " " * 2000 + "}")
            self.assertEqual(self.ptu("npm test"), "held")
            self.pr("npm test")
            it = queue.list(self.cfg)[0]
            with self.assertRaises(ValueError):
                queue.decide(self.cfg, it["id"], "allow", "session", "user", "ok")
            queue.decide(self.cfg, it["id"], "allow", "once", "user", "ok")
            self.assertEqual(self.ptu("npm test"), "allow")


class QueuedFromPreToolUseTest(_review_tests.ReviewTest):
    """Claude Code answers a PreToolUse ask with its own dialog and raises no PermissionRequest (a real
    background session in auto mode, 2026-12-21): a flagged run is queued by PreToolUse itself."""

    def setUp(self):
        super().setUp()
        sessions.register(self.cfg, "bg1", "bg task", str(self.repo), "background")
        self.ev_bg = lambda cmd: dict(self.event(cmd, "PreToolUse"), session_id="bg1")
        gate.pre_tool_use(self.cfg, self.ev_bg("ls"))  # its baseline

    def run_bg(self, cmd):
        out = gate.pre_tool_use(self.cfg, self.ev_bg(cmd))["hookSpecificOutput"]
        return out["permissionDecision"], out["permissionDecisionReason"]

    def test_master_online_queued_then_approved(self):
        self.write("tests/test_a.py", "import subprocess\nsubprocess.run(['git', 'push'])\n")
        d, why = self.run_bg("pytest")
        self.assertEqual(d, "deny")
        it = [i for i in queue.list(self.cfg) if i["sessionId"] == "bg1"][0]
        self.assertEqual((it["rule"], it["status"]), (review.RULE, "pending"))
        self.assertIn(it["id"], why)
        self.assertIn("test_a.py", it["reviewSummary"])
        self.assertEqual(self.run_bg("pytest")[0], "deny")  # still waiting: the same item, not a second one
        self.assertEqual(len([i for i in queue.list(self.cfg) if i["sessionId"] == "bg1"]), 1)
        queue.decide(self.cfg, it["id"], "allow", "once", "master", "looked at it")
        self.assertEqual(self.run_bg("pytest")[0], "allow")

    def test_master_offline_the_user_gets_it(self):
        self.write("tests/test_a.py", "import subprocess\nsubprocess.run(['git', 'push'])\n")
        with mock.patch.object(sessions, "master_alive", return_value=False):
            d, why = self.run_bg("pytest")
            self.assertEqual(d, "deny")
            self.assertIn("dashboard", why)
            # an interactive session asks the person at it instead
            self.assertEqual(self.ptu("pytest"), "ask")


class DecisionScopeTest(unittest.TestCase):
    """An approval covers the code the decision was made on, even if the item's fields change after it."""

    def test_a_refresh_after_the_decision_does_not_widen_it(self):
        with TempConfig() as t:
            it = queue.create(t.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "pytest"},
                              category="judge", rule=review.RULE, reviewHashes={"a.py": "h1"}, reviewRepo="/r")
            queue.decide(t.cfg, it["id"], "allow", "once", "master", "looked at a.py")
            self.assertFalse(queue.revise(t.cfg, it["id"], "different now", reviewHashes={"a.py": "h2"}))
            queue._update(t.cfg, it["id"], lambda x: x.update(reviewHashes={"a.py": "h2"}))  # a racing writer
            item = queue.get(t.cfg, it["id"])
            self.assertFalse(review.covers(item, {"common": "/r", "hashes": {"a.py": "h2"}}))
            self.assertTrue(review.covers(item, {"common": "/r", "hashes": {"a.py": "h1"}}))


class AdoptionTest(unittest.TestCase):
    """9: a launch is claimed only by a session that started after it, once."""

    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "k1", "sessionId": None, "name": "bg", "kind": "background", "project": "demo-app",
                        "cwd": str(self.repo), "status": "active", "launchingAt": time.time(),
                        "launchingCwd": str(self.repo)})

    def tearDown(self):
        self.t.__exit__()

    def test_an_older_session_in_the_folder_is_not_adopted(self):
        sessions.live_update(self.cfg, "master-or-other", state="busy", firstSeenAt=time.time() - 3600)
        self.assertIsNone(sessions.managed_entry(self.cfg, "master-or-other", str(self.repo)))
        e = sessions.managed_entry(self.cfg, "bg-new", str(self.repo))
        self.assertEqual(e["sessionId"], "bg-new")

    def test_a_launch_is_claimed_once(self):
        e = sessions.managed_entry(self.cfg, "first", str(self.repo))
        self.assertEqual(e["sessionId"], "first")
        self.assertIsNone(sessions.managed_entry(self.cfg, "second", str(self.repo)))
        self.assertNotIn("first", sessions.managed_entry(self.cfg, "first").get("previousIds") or [])

    def test_a_stale_launch_claim_loses_the_race(self):
        launching = sessions.store.read(sessions._registry_path(self.cfg), [])[0]["launchingAt"]
        sessions._adopt(self.cfg, "k1", "winner", "launch", launching=launching)
        self.assertIsNone(sessions._adopt(self.cfg, "k1", "loser", "launch", launching=launching))


class TrustAndResumeTest(unittest.TestCase):
    """11: real paths for trust; sibling worktrees can be resumed from."""

    def test_trust_is_checked_by_real_path(self):
        with TempConfig() as t:
            real = t.root / "disk" / "Dev" / "app"
            real.mkdir(parents=True)
            link = t.root / "Dev"
            link.symlink_to(t.root / "disk" / "Dev")
            cj = t.root / ".claude.json"
            cj.write_text(json.dumps({"projects": {os.path.realpath(real): {"hasTrustDialogAccepted": True}}}))
            with mock.patch.object(launcher, "_claude_json", return_value=cj):
                self.assertTrue(launcher.is_trusted(link / "app"))

    def test_sibling_worktrees_are_resume_roots(self):
        with TempConfig() as t:
            repo = t.root / "Projects" / "demo-app"
            repo.mkdir(parents=True)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "a")
            wt = t.root / "Projects" / "demo-wt"
            git(repo, "worktree", "add", "-q", str(wt), "-b", "wt")
            self.assertIn(os.path.realpath(wt), [os.path.realpath(p) for p in launcher._worktrees(repo)])


class OrchControlTest(unittest.TestCase):
    def test_interpreters_and_the_port(self):
        with TempConfig() as t:
            sd = t.cfg.state_dir
            for cmd in [f"python3 -c \"open('{sd}/delegations.json','w').write('[]')\"",
                        f"nc 127.0.0.1 {t.cfg.port}"]:
                with self.subTest(cmd=cmd):
                    v = policy.evaluate(t.cfg, "demo-app", "Bash", {"command": cmd}, str(t.root), "feat")
                    self.assertEqual(v.category, "floor")


for _n in [n for n in dir(_review_tests.ReviewTest) if n.startswith("test_")]:
    setattr(FinalReviewTest, _n, None)  # borrows the fixture, not the tests
    setattr(QueuedFromPreToolUseTest, _n, None)


if __name__ == "__main__":
    unittest.main()
