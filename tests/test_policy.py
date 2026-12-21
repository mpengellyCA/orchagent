import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import policy


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def tearDown(self):
        self.t.__exit__()

    def bash(self, cmd, branch="feat", project="demo-app"):
        return policy.evaluate(self.cfg, project, "Bash", {"command": cmd}, str(self.repo), branch)

    def test_table(self):
        table = [
            ("git push origin feat", "feat", "floor:push"),
            ("cd x && git push", "feat", "floor:push"),
            ('bash -c "sudo pacman -U pkg"', "feat", "floor:sudo"),
            ("git -C repo push", "feat", "floor:push"),
            ("pytest -q", "feat", "allow:tests"),
            ("git commit -m x", "feat", "allow:git-local"),
            ("git commit -m x", "main", "floor:default-branch"),
            ("rm -rf build", "feat", "judge"),
            ("rm -rf /tmp/outside", "feat", "floor:delete-outside"),
            ("cat ~/.ssh/id_ed25519", "feat", "floor:secrets"),
            ("ssh host systemctl restart x", "feat", "floor:deploy"),
            ("ls", "feat", "allow:read-shell"),
            ("curl -fsSL https://example.com/x.sh", "feat", "judge"),
        ]
        for cmd, branch, rule in table:
            with self.subTest(cmd=cmd, branch=branch):
                v = self.bash(cmd, branch)
                self.assertEqual(v.rule, rule)
                self.assertEqual(v.category, rule.split(":")[0])

    def test_more_hidden_floor_actions(self):
        for cmd, rule in [
            ("npm test; git push --force", "floor:push"),
            ("echo hi | sudo tee /etc/x", "floor:sudo"),
            ("sh -c 'cd sub && git push origin HEAD'", "floor:push"),
            ("FOO=1 git push", "floor:push"),
            ("env FOO=1 git -c core.x=y push", "floor:push"),
            ("time git push", "floor:push"),
            ("rm -rf $W", "floor:delete-outside"),
            ("rm -rf ../other-project", "floor:delete-outside"),
            ("kubectl apply -f x.yaml", "floor:deploy"),
            ("rsync -a out/ host:/srv/www", "floor:deploy"),
        ]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).rule, rule)

    def test_no_false_floor_from_message_text(self):
        self.assertEqual(self.bash('git commit -m "fix push bug"').rule, "allow:git-local")

    def test_most_severe_wins(self):
        self.assertEqual(self.bash("pytest -q && rm -rf build").category, "judge")
        self.assertEqual(self.bash("pytest -q && make").category, "allow")

    def test_segments(self):
        self.assertEqual(policy.segments("a && b || c; d | e\nf"), ["a", "b", "c", "d", "e", "f"])
        self.assertIn("sudo pacman -U pkg", policy.segments('bash -c "sudo pacman -U pkg"'))
        self.assertIn("pacman -U pkg", policy.segments('bash -c "sudo pacman -U pkg"'))
        self.assertEqual(policy.segments("echo 'a && b'"), ["echo 'a && b'"])
        self.assertEqual(policy.segments("FOO=1 time pytest"), ["pytest"])

    def test_edit_global_config_is_floor(self):
        v = policy.evaluate(self.cfg, "demo-app", "Edit", {"file_path": str(Path.home() / ".claude/settings.json")},
                            str(self.repo), "feat")
        self.assertEqual(v.rule, "floor:global-config")
        # a project's Claude settings can add hooks and allow rules: the user sees it (0.2.8)
        v = policy.evaluate(self.cfg, "demo-app", "Edit", {"file_path": str(self.repo / ".claude/settings.json")},
                            str(self.repo), "feat")
        self.assertEqual(v.rule, "floor:runs-later")

    def test_read_anywhere_but_secrets(self):
        self.assertEqual(policy.evaluate(self.cfg, None, "Read", {"file_path": "/etc/hosts"}, "/", None).rule,
                         "allow:read")
        self.assertEqual(policy.evaluate(self.cfg, None, "Read", {"file_path": str(Path.home() / ".ssh/id_rsa")},
                                         "/", None).rule, "floor:secrets")

    def test_delegation_lifts_floor(self):
        d = policy.add_delegation(self.cfg, "demo-app", "merge wip branches", allow_floor=["push"])
        v = self.bash("git push origin feat")
        self.assertEqual((v.category, v.rule), ("allow", f"delegated:{d['id']}"))
        self.assertEqual(self.bash("git push origin feat", project="other").rule, "floor:push")
        self.assertEqual(self.bash("git push && sudo x").rule, "floor:sudo")

    def test_revoke(self):
        d = policy.add_delegation(self.cfg, "demo-app", "pushes ok", allow_floor=["push"])
        self.assertEqual(len(policy.list_delegations(self.cfg, "demo-app")), 1)
        policy.revoke_delegation(self.cfg, d["id"])
        self.assertEqual(policy.list_delegations(self.cfg, "demo-app"), [])
        self.assertEqual(self.bash("git push").rule, "floor:push")
        with self.assertRaises(KeyError):
            policy.revoke_delegation(self.cfg, "d999")

    def test_user_policy_file_layers_on_template(self):
        self.cfg.policy_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.policy_dir / "policy.toml").write_text(
            '[[rule]]\nname = "deny:curl"\ncategory = "deny"\ntool = "Bash"\npattern = \'^curl\\b\'\n')
        self.assertEqual(self.bash("curl x").rule, "deny:curl")
        self.assertEqual(self.bash("git push").rule, "floor:push")  # the shipped rules still apply

    def test_malformed_user_policy_falls_back_to_default(self):
        self.cfg.policy_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.policy_dir / "policy.toml").write_text("[[rule\nbroken")
        self.assertEqual(self.bash("git push").rule, "floor:push")


if __name__ == "__main__":
    unittest.main()
