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

    def test_terminal_control_is_floor(self):
        # a managed session that can type into orchAgent's tmux server, or drive Kitty, can answer its own request
        for cmd in ("tmux -L orchagent send-keys -t x a Enter", "tmux -Lorchagent ls",
                    "tmux -S /tmp/tmux-1000/orchagent ls", "tmux -S/tmp/other ls", "tmux -uL orchagent ls",
                    "env tmux -L orchagent ls", "timeout 5 tmux -L orchagent ls", "tmux -f x -L orchagent ls",
                    "/usr/bin/tmux -L orchagent ls", 'tmux -L "orchagent" ls', 'bash -c "tmux -L orchagent ls"',
                    "HOME=/tmp tmux -L orchagent ls",
                    "kitty @ ls", "kitty @ --to unix:@k send-text a", "kitty @send-text a", "kitten @ ls",
                    "kitty +kitten @ ls", "echo $(kitty @ ls)", "PATH=/usr/bin kitten @ ls",
                    "orch attach x", "orch request", "orch _exec x", "ORCH_TMUX_SOCKET=x orch attach y",
                    "env ORCH_CONFIG='a b' orch attach y"):
            with self.subTest(cmd=cmd):
                v = self.bash(cmd)
                self.assertEqual((v.category, v.rule), ("floor", "floor:orch-control"))
        for cmd in ("tmux -V", "tmux -L other ls", "tmux -L orchagent-test ls", "tmux capture-pane -p -S -100",
                    'grep -r "kitty @" docs', "kitty --version", "kitten icat a@b.png",
                    "ORCH_CONFIG=x orch status working", 'echo "tmux -L orchagent ls"'):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.bash(cmd).rule, "floor:orch-control")

    def test_terminal_control_other_spellings_are_floor(self):
        for cmd in (
                # a kept assignment keeps the path to the binary too
                "HOME=/tmp /usr/bin/tmux -L orchagent ls", "PATH=x /usr/bin/kitty @ ls",
                "ORCH_CONFIG=/x /p/bin/orch decide p1 approve", "ORCH_TMUX_SOCKET=x bin/orch attach y",
                "ORCH_CONFIG=x python3 -m orchagent attach y", "HOME=x python3 /p/bin/orch attach y",
                # -L fails closed: anything but a plain literal other name
                "tmux -L ../tmux-1000/orchagent ls", "tmux -L ./orchagent ls", 'tmux -L "$ORCH_TMUX_SOCKET" ls',
                "tmux -L ${ORCH_TMUX_SOCKET:-orchagent} ls", "S=orchagent; tmux -L $S ls", "tmux -L $'orchagent' ls",
                "tmux -L orch* ls", "tmux -L {orchagent,} ls", 'tmux -L "o x" -L orchagent ls',
                'tmux -L "" -L orchagent ls', "tmux -f a\\ b -L orchagent ls", 'tmux -f a"b c" -L orchagent ls',
                "tmux -L other -L orchagent ls",
                # launchers and interpreter one-liners
                "setsid tmux -L orchagent ls", "systemd-run --user tmux -L orchagent ls",
                'script -qc "tmux -L orchagent attach" /dev/null', "find . -exec kitty @ ls \\;",
                "strace tmux -L orchagent ls", 'fish -c "tmux -L orchagent ls"',
                "setsid tmux -S /tmp/tmux-1000/orchagent ls", "setsid tmux -Lorchagent ls",
                """python3 -c "import subprocess as s; s.run(['tmux','-L','orchagent','ls'])\"""",
                """python3 -c "import subprocess as s; s.run(['kitty','@','ls'])\"""",
                # typing into other Kitty windows
                "kitten broadcast", "kitty +kitten broadcast",
                # TMUX picks the server without -L
                "TMUX=/tmp/tmux-1000/orchagent,1,0 tmux send-keys a Enter",
                "export TMUX=/tmp/tmux-1000/orchagent,1,0; tmux send-keys a",
                "env TMUX=/tmp/x,1,0 tmux send-keys a", "TMUX_TMPDIR=/tmp/x tmux ls", "export TMUX_TMPDIR=/tmp/x"):
            with self.subTest(cmd=cmd):
                v = self.bash(cmd)
                self.assertEqual((v.category, v.rule), ("floor", "floor:orch-control"))

    def test_ordinary_commands_are_not_terminal_control(self):
        # in a repo named like the socket: the expanded words then carry that name in their paths
        repo = self.t.root / "Projects" / "orchagent"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for cmd in (
                "tmux -V", "tmux -L other ls", 'tmux -L "my-test_1" ls', "tmux -Lother ls 2>/dev/null",
                "tmux -L orchagent-test ls", "tmux ls", "man tmux", "which kitty kitten tmux",
                'grep -r "tmux -L orchagent" docs', 'grep -rn "kitty @" .', "rg 'kitten broadcast' lib",
                "sed -n '/tmux -L orchagent/p' README.md", 'git commit -m "tmux -L orchagent is floor"',
                'git commit -m "block kitty @ and TMUX= tricks"', 'git log -S "tmux -L"', "git diff -- lib/tmuxctl.py",
                "cat <<'EOF' > notes.md\nsetsid tmux -L orchagent ls\nkitty @ ls\nEOF",
                'orch report "tried tmux -L orchagent ls"', 'echo "export TMUX=x"', "cat kitty.conf tmux.conf",
                "python3 tests/test_tmuxctl.py", "python3 -m unittest tests.test_tmux_sessions",
                "python3 -m pytest -k tmux", "python3 -m pytest -k tmux tests/", 'find . -name "*kitty*"',
                'find . -name "*tmux*" -path "*/orchagent/*"', "export TMUXP_CONFIGDIR=/tmp/x", "unset TMUX",
                "ORCH_CONFIG=x bin/orch status working", "HOME=/tmp /usr/bin/tmux -V"):
            with self.subTest(cmd=cmd):
                v = policy.evaluate(self.cfg, "orchagent", "Bash", {"command": cmd}, str(repo), "feat")
                self.assertNotEqual(v.rule, "floor:orch-control")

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
