import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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

    KEPT_VARS = ("PATH TMUX TMUX_TMPDIR HOME IFS ENV BASH_ENV BASH_FUNC_x CDPATH PS4 SHELLOPTS BASHOPTS "
                 "PROMPT_COMMAND LD_PRELOAD DYLD_LIBRARY_PATH GIT_DIR PAGER MANPAGER LESS EDITOR VISUAL BROWSER "
                 "PYTHONPATH NODE_OPTIONS NPM_CONFIG_X PERL5LIB RUBYOPT JAVA_TOOL_OPTIONS _JAVA_OPTIONS "
                 "XDG_CONFIG_HOME ZDOTDIR SUDO_ASKPASS PHPRC PHP_INI_SCAN_DIR SSH_AUTH_SOCK DOCKER_HOST TMPDIR "
                 "SHELL BASH_X AWKPATH RIPGREP_CONFIG_PATH GREP_OPTIONS TAR_OPTIONS GZIP BZIP2 XZ_OPT ZSTD_X GH_TOKEN "
                 "GITHUB_TOKEN ORCH_CONFIG CLAUDE_X ANTHROPIC_X MAKEFLAGS GNUMAKEFLAGS MFLAGS PYTEST_ADDOPTS "
                 "CARGO_HOME RUSTC_X GOFLAGS COMPOSER_X PHP_X JQ_X").split()

    def test_kept_assignment_never_hides_a_command(self):
        for cmd, rule in [
            ("TMUX= rm -rf ~/Documents", "floor:delete-outside"), ("TMUX= git push origin main", "floor:push"),
            ("TMUX= ssh host ls", "floor:deploy"), ("TMUX= npm publish", "floor:deploy"),
            ("TMUX= cp x ~/.claude/settings.json", "floor:global-config"),
            ('TMUX= bash -c "rm -rf ~/x"', "floor:delete-outside"),
            ("TMUX= env orch decide p1 approve", "floor:orch-control"),
            ("TMUX= timeout 5 tmux -L orchagent ls", "floor:orch-control"),
            ("TMUX= nohup tmux -L orchagent ls", "floor:orch-control"),
            ("TMUX= command tmux -L orchagent ls", "floor:orch-control"),
            ("TMUX= env tmux -L orchagent ls", "floor:orch-control"),
            ('TMUX= bash -c "tmux -L orchagent ls"', "floor:orch-control"),
            ("TMUX= rm -rf /", "deny:rm-root"), ("HOME=x git push", "floor:push"),
            ("HOME=x timeout 5 tmux -L orchagent ls", "floor:orch-control"),
            ("ORCH_CONFIG=x timeout 5 orch attach y", "floor:orch-control"),
            ("HOME=x nohup kitty @ ls", "floor:orch-control"), ("HOME=x env TMUX= git push", "floor:push"),
            ("FOO=1 HOME=x env BAR=2 PATH=y git push", "floor:push"), ("HOME=x " + "env HOME=x " * 30 + "git push",
                                                                        "floor:push"),
            # TMUX picks the server for whatever the wrapper runs
            ("TMUX=/tmp/tmux-1000/orchagent,1,0 timeout 5 tmux send-keys a Enter", "floor:orch-control"),
            ("TMUX=/tmp/x,1,0 nice tmux send-keys a", "floor:orch-control"),
            ("TMUX=/tmp/x,1,0 env tmux send-keys a", "floor:orch-control"),
            ('TMUX=/tmp/x,1,0 bash -c "tmux send-keys a"', "floor:orch-control"),
            ('HOME=x env TMUX_TMPDIR=/tmp/x /usr/bin/timeout 5 tmux ls', "floor:orch-control"),
        ]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).rule, rule)

    def test_kept_assignment_is_never_less_strict(self):
        severity = policy.SEVERITY
        bare = [("rm -rf /", "feat"), ("rm -rf ~/Documents", "feat"), ("git push origin main", "feat"),
                ("git commit -m x", "main"), ("ssh host ls", "feat"), ("npm publish", "feat"),
                ("sudo ls", "feat"), ("cp x ~/.claude/settings.json", "feat"), ("cat ~/.ssh/id_rsa", "feat"),
                ('bash -c "rm -rf ~/x"', "feat"), ("timeout 5 git push", "feat"), ("nohup kitty @ ls", "feat"),
                ("tmux -L orchagent ls", "feat"), ("orch decide p1 approve", "feat"),
                ("env orch attach y", "feat"), ("eval 'git push'", "feat"), ("cd /tmp && rm -rf x", "feat")]
        with mock.patch.object(policy, "_git_toplevel", lambda cwd: str(self.repo)):
            for cmd, branch in bare:
                want = severity[self.bash(cmd, branch).category]
                self.assertGreaterEqual(want, severity["floor"], cmd)
                for var in self.KEPT_VARS:
                    with self.subTest(var=var, cmd=cmd):
                        self.assertTrue(policy._sets_exec_var(f"{var}=x"))
                        self.assertGreaterEqual(severity[self.bash(f"{var}=x {cmd}", branch).category], want)
            for cmd in ("ls", "cat a", "git status", "pytest -q", "cd sub", "echo hi", "orch status working"):
                for var in self.KEPT_VARS:
                    with self.subTest(var=var, cmd=cmd):
                        self.assertNotEqual(self.bash(f"{var}=x {cmd}").category, "allow")
                        self.assertNotEqual(self.bash(f"{var}=x env {cmd}").category, "allow")

    def test_launcher_bodies_across_lines(self):
        tmux = "import subprocess as s\ns.run(['tmux',\n  '-L',\n  'orchagent',\n  'ls'])\n"
        kitty = "import subprocess as s\ns.run(['kitty',\n  '@', 'ls'])\n"
        for cmd in (f'python3 -c "\n{tmux}"', f'python3 -c "\n{kitty}"', f"python3 - <<'E'\n{tmux}E",
                    f"python3 <<E\n{kitty}E", f"HOME=x /usr/bin/python3 - <<'E'\n{tmux}E",
                    f"cat <<'E' | python3 -\n{tmux}E", f"setsid python3 - <<'E'\n{tmux}E",
                    f"python3 - <<'E'\n{tmux}", f"cd x && python3 - <<'E'\nx = 1 \\\n  + 2\n{tmux}E",
                    "node - <<'E'\nrun(['tmux',\n'-S', '/tmp/tmux-501/orchagent'])\nE",
                    "python3 -c \"run('tmux -S /tmp/tmux-123456/orchagent ls')\"",
                    "setsid orch attach x", "systemd-run --user orch decide p1 approve",
                    'script -qc "orch attach x" /dev/null', "find . -exec setsid orch attach x \\;",
                    'find . -exec sh -c "tmux -L orchagent ls" \\;'):
            with self.subTest(cmd=cmd):
                v = self.bash(cmd)
                self.assertEqual((v.category, v.rule), ("floor", "floor:orch-control"))

    def test_text_about_terminal_control_is_not_floor(self):
        body = "setsid tmux\n-L orchagent ls\nkitty @ ls\n"
        for cmd in ("export -n TMUX", "export -n TMUX=x", 'find . -exec grep -n "tmux -L orchagent" {} +',
                    'find . -exec grep -n "orch attach" {} +', f"cat <<'E' > notes.md\n{body}E",
                    f"git commit -F - <<'E'\n{body}E", f'git commit -m "{body}"',
                    f"git commit -m \"$(cat <<'E'\n{body}E\n)\"", "python3 - <<'E'\nprint('tmux')\nE",
                    "setsid orch status working", "systemd-run --user sleep 5"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.bash(cmd).rule, "floor:orch-control")

    def test_long_launcher_input_is_quick(self):
        for cmd in ("python3 " + "tmux " * 1900, 'python3 -c "' + "tmux\n" * 1900 + '"',
                    "python3 - <<'E'\n" + "tmux\n" * 1900 + "E"):
            start = time.monotonic()
            self.bash(cmd)
            self.assertLess(time.monotonic() - start, policy.MAX_SECONDS / 2)

    def test_long_chain_of_assignments_still_floors(self):
        self.assertEqual(self.bash("HOME=x env " * 800 + "git push").rule, "floor:push")

    def assert_floor_control(self, *cmds):
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                v = self.bash(cmd)
                self.assertEqual((v.category, v.rule), ("floor", "floor:orch-control"))

    def test_heredoc_program_behind_assignment_and_wrappers(self):
        body = "import subprocess as s\ns.run(['tmux','-L','orchagent','ls'])\n"
        self.assert_floor_control(*(f"{head} - <<'E'\n{body}E" for head in (
            "PYTHONPATH=src timeout 60 python3", "PYTHONPATH=src env A=1 python3", "PYTHONPATH=src nohup python3",
            "PYTHONPATH=src time python3", "PYTHONPATH=src exec python3", "PYTHONPATH=src /usr/bin/env python3",
            "env PYTHONPATH=src timeout 60 python3", "HOME=x env PATH=y nice python3",
            "PYTHONPATH=$(pwd) timeout 5 python3")))

    def test_text_sink_behind_kept_assignment_keeps_its_body(self):
        body = "kitty @ ls\n"
        self.assert_floor_control(*(f"{head} <<E\n{body}E" for head in (
            "PATH=/x cat", "HOME=x cat", "GIT_DIR=x git commit -F -", "env PATH=/x cat", "PATH=/x timeout 5 cat")))
        for head in ("cat", "FOO=1 cat", "git commit -F -"):
            with self.subTest(head=head):
                self.assertNotEqual(self.bash(f"{head} <<E\n{body}E").rule, "floor:orch-control")

    def test_export_n_only_as_leading_option(self):
        self.assert_floor_control("export A=' -n ' TMUX=/x", "export A=1 -n TMUX=/x", "export TMUX=/x")
        for cmd in ("export -n TMUX", "export -n TMUX=x", "export -fn TMUX"):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.bash(cmd).rule, "floor:orch-control")

    def test_find_exec_of_anything_but_a_reader(self):
        self.assert_floor_control(
            *(f"find . -exec {w} tmux -L orchagent ls \\;" for w in (
                "stdbuf -o0", "xargs", "ionice", "flock /tmp/l", "watch", "sed -i s/a/b/")),
            "find . -execdir kitty @ ls \\;", "find . -ok stdbuf -o0 kitten @ ls \\;",
            'find . -exec grep -q x {} \\; -exec foo "tmux -L orchagent ls" \\;',
            'find . -exec sed -n -i "s/tmux -L orchagent//" {} +')
        for cmd in ('find . -exec grep -n "tmux -L orchagent" {} +', 'find . -exec  rg "kitty @" {} \\;',
                    'find . -exec /usr/bin/egrep "tmux.*orchagent" {} +', 'find . -exec sed -n "/kitty @/p" {} +',
                    'find . -exec cat {} + -name "kitty @"', "find . -name '*.py' -exec python3 -m py_compile {} +",
                    'find . -name "*tmux*" -path "*/orchagent/*" -exec rm {} +'):
            with self.subTest(cmd=cmd):
                self.assertNotEqual(self.bash(cmd).rule, "floor:orch-control")

    def test_substitution_as_tmux_value(self):
        self.assert_floor_control("TMUX=$(cat f) tmux send-keys a", "TMUX=`cat f` tmux send-keys a",
                                  "TMUX=$(cat f) timeout 5 tmux send-keys a", "TMUX=`cat f` timeout 5 tmux ls",
                                  'TMUX=$(head -n1 "$(ls f)"),1,0 tmux send-keys a', "export TMUX=$(cat f)")

    def test_heredoc_programs_only_meet_launcher_rules(self):
        state = os.path.realpath(self.cfg.state_dir)
        for body in ("def f(x) -> int:\n    return x\nopen('~/.claude/projects')\n",
                     "cmd = 'bash -c ls'\nprint('publish')\n", f"print(open('{state}/queue.json').read())\n"):
            with self.subTest(body=body):
                self.assertEqual(self.bash(f"python3 - <<'E'\n{body}E").category, "judge")
        # each body line is still checked as before
        self.assertEqual(self.bash("python3 - <<'E'\ngit push\nE").rule, "floor:push")

    def nest(self, shape, inner, depth=20):
        for _ in range(depth):
            inner = shape.format(inner)
        return inner

    def test_nested_shapes_are_quick(self):
        for shape in ('HOME=x sudo echo "$({})"', 'HOME=x env HOME=y echo "$({})"', 'sudo sudo sudo echo "$({})"',
                      'eval "$({})"', 'HOME=x xargs echo "$({})"', 'HOME=x bash -c "$({})"',
                      'HOME=x sudo eval echo "$({})"', 'HOME=x sudo cd "$({})"'):
            for inner, floor in (("echo hi", False), ("git push", True)):
                cmd = self.nest(shape, inner)
                with self.subTest(shape=shape, inner=inner):
                    start = time.monotonic()
                    v = self.bash(cmd)
                    self.assertLess(time.monotonic() - start, 3)
                    self.assertNotEqual(v.category, "allow")
                    if floor:
                        self.assertIn(v.category, ("floor",))

    def test_out_of_parsing_work(self):
        with mock.patch.object(policy, "MAX_WORK", 60):
            self.assertEqual(self.bash('echo "$(echo "$(echo "$(ls)")")" && ls').rule, "judge:too-slow")
            self.assertEqual(self.bash('echo "$(echo "$(echo "$(git push)")")"').rule, "floor:push")

    def test_cd_in_a_child_shell_does_not_move(self):
        for cmd in ("HOME=x bash -c 'cd sub'; rm -rf ../a", "bash -c 'cd sub'; rm -rf ../a",
                    "bash -c 'cd / && rm -rf x'", "cd /etc && HOME=x echo \"$(rm -rf x)\"",
                    "HOME=x rm -rf a; cd /etc; HOME=x rm -rf a", "bash -c \"bash -c 'rm -rf a'; cd /; bash -c 'rm -rf a'\""):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd).rule, "floor:delete-outside")
        self.assertEqual(self.bash("bash -c 'cd /'; rm -rf build").category, "judge")
        self.assertEqual(policy.segments("bash -c 'cd sub'; ls"), ["cd sub", "ls"])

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
