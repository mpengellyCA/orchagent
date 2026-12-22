"""0.2.8: routine read-only work no longer reaches the master.

The incident: one session doing a code review sent ~85 approvals to the master in 11 minutes, nearly all
read-only (`H=…; git show $H:f | sed -n 1,80p`, `cat`, `grep`, `docker ps`, its own `orch status`). Causes: the
parser split `2>&1` on the `&`, mangled `R=../dir` into a command and split inside `$( … )`; the allow list
covered almost no read-only tools; and a user's copy of the policy never received new shipped rules.
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import automode, policy

PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "orchagent"


class QuietGateTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self._tmp, policy.TMP = policy.TMP, "/nonexistent-scratch"  # the test repo itself lives under /tmp

    def tearDown(self):
        policy.TMP = self._tmp
        self.t.__exit__()

    def bash(self, cmd, branch="feat"):
        return policy.evaluate(self.cfg, "demo-app", "Bash", {"command": cmd}, str(self.repo), branch)

    def check(self, table):
        for cmd, want in table:
            with self.subTest(cmd=cmd):
                v = self.bash(cmd)
                if ":" in want:
                    self.assertEqual(v.rule, want)
                else:
                    self.assertEqual(v.category, want, v.rule)

    # ------------------------------------------------------------ parser

    def test_fd_redirections_are_not_separators(self):
        self.assertEqual(policy.segments("git status 2>&1 | tail -3"), ["git status 2>&1", "tail -3"])
        self.assertEqual(policy.segments("echo x >&2"), ["echo x >&2"])
        self.assertEqual(policy.segments("ls &>/dev/null"), ["ls &>/dev/null"])
        self.assertEqual(policy.segments("sleep 1 & wait"), ["sleep 1", "wait"])
        self.check([("git fetch --all --prune -q 2>&1 | tail -3", "allow"),
                    ("php -v 2>&1 | head -1", "judge")])

    def test_assignments(self):
        self.check([
            ("R=../demo-app-review; grep -rn password $R/database/migrations | head", "allow"),
            ("W=/srv/data; ls $W", "allow"),
            ("H=abc1234; git show $H:app/Models/User.php", "allow"),
            ('T1="Co-Authored-By: someone <x@example.com>"\ngit commit -q -m "msg" -m "$T1"', "allow"),
            ("B=$(git merge-base origin/dev origin/feat); git diff --stat $B origin/feat | tail -1", "allow"),
            ("FOO='a b' pytest -q", "allow:tests"),
            # what an assignment holds is still checked
            ("B=$(git push origin feat)", "floor:push"),
            ("K=~/.ssh/id_ed25519; cat $K", "floor:secrets"),
            ("export DEBUG=1 && pytest", "allow"),
        ])

    def test_substitutions_stay_whole_and_are_checked(self):
        self.assertEqual(policy.segments('f=$(grep -rl "x" src | head -1); sed -n 1,80p "$f"'),
                         ["grep -rl \"x\" src", "head -1", 'f=$(grep -rl "x" src | head -1)', 'sed -n 1,80p "$f"'])
        self.check([
            ('f=$(find src/ui -name "Select.vue" | head -1); echo "== $f"; sed -n 1,90p -- "$f"', "allow"),
            # GNU sed reads options anywhere: a file name from a substitution could be --expression=w …
            ('f=$(find src/ui -name "Select.vue" | head -1); sed -n 1,90p "$f"', "judge"),
            ('echo "$(basename $f): $(grep -c "INSERT" "$f") rows"', "allow"),
            ("grep -c 'a `b` c' notes.txt", "allow"),        # backticks in single quotes are text
            ("echo $(( 1 + 2 ))", "allow"),
            ("diff <(git show a:f) <(git show b:f)", "allow"),
            ("cat <(git push origin feat)", "floor:push"),   # process substitutions are commands too
            ('echo "$(cat <(sudo id))"', "floor:sudo"),
            ("echo `git push`", "floor:push"),
            ("x=$(echo (y)); git push", "floor:push"),
        ])

    def test_loops_and_blocks(self):
        self.check([
            ('for f in app/A.php app/B.php; do echo "=== $f"; git show HEAD:$f | cat -n; done', "allow"),
            ('for b in main dev; do git log --oneline -1 origin/$b; done 2>&1', "allow"),
            ("for f in ~/.ssh/*; do cat $f; done", "floor:secrets"),
            ("if [ -f x ]; then cat x; fi", "allow"),
            ("while read -r l; do echo $l; done < list.txt", "allow"),
            ("for f in a b; do rm -rf $f; done", "floor:delete-outside"),
        ])

    # ------------------------------------------------------------ read-only tools

    def test_read_only_shell(self):
        self.check([
            ("ls", "allow:read-shell"),
            ("ls resources/js/ui | head -60", "allow"),
            ("cat database/migrations/a.php database/migrations/b.php", "allow"),
            ("grep -rn -i 'phpunit' README.md docs/*.md 2>/dev/null | head -15", "allow"),
            ("grep -c '<<<<<<<\\|>>>>>>>' a.vue b.vue", "allow"),     # a > in a quoted pattern isn't a redirect
            ('grep -n "->on(" a.php', "allow"),
            ("wc -l a b; sort -rn x | uniq -c | head -40", "allow"),
            ("which php composer node; id -u", "allow"),
            ("find src -name '*.php' -newer x", "allow"),
            ("awk -F/ '{print $1\"/\"$2}' files.txt", "allow"),
            ("cat > notes/plan.md <<'EOF'\nsudo is not run here\nEOF", "allow"),  # a write inside the repo
            ("echo done > /nonexistent-scratch/marker", "allow"),
            ("git diff a b -- app > .claude/worktrees/review/notes.diff", "allow"),
            ("for f in $(git diff --name-only a b); do :; done", "allow"),
            # not read-only
            ("find . -name '*.tmp' -exec rm {} +", "judge"),
            ("awk '{system(\"rm x\")}' f", "judge"),
            ("sort -o out.txt in.txt", "judge"),
            ("uniq in.txt out.txt", "judge"),
            ("rg --pre ./decode x", "judge"),
            ("tee out.txt < in.txt", "judge"),
            ("echo x > /etc/hosts", "judge"),
            ("cat a > ../other-project/a", "judge"),
            ("echo hook > .git/hooks/pre-commit", "judge"),
            ("echo '{}' > .claude/settings.json", "judge"),
            ("cat f >> $OUT", "judge"),
            ("printenv", "judge"),
            ("git diff --output=/etc/x", "judge"),
        ])

    def test_sed_reads_but_never_writes_or_runs(self):
        self.check([
            ("sed -n 1,80p app/Models/User.php", "allow:sed-read"),
            ("sed -n '/\\.form__row/,/}/p' Form.vue", "allow"),
            ("git show HEAD:app/X.php | sed -n '/^final class\\|^class/,$p' | head -150", "allow"),
            ("sed -n '160,200p;455,520p' x", "allow"),
            ("sed 's/a/b/g' x", "allow"),
            ("sed -E -e 's#a#b#' -e '/x/d' x", "allow"),
            ("sed -i 's/a/b/' x", "judge"),
            ("sed --in-place=.bak 's/a/b/' x", "judge"),
            ("sed -ni 's/a/b/p' x", "judge"),
            ("sed 's/a/b/w out.txt' x", "judge"),
            ("sed 's/a/b/e' x", "judge"),
            ("sed '1e date' x", "judge"),
            ("sed 'w /tmp/copy' x", "judge"),
            ("sed -f script.sed x", "judge"),
        ])

    def test_git_read_and_local(self):
        self.check([
            ("git rev-list --left-right --count origin/main...origin/dev", "allow:git-inspect"),
            ("git merge-tree --write-tree --name-only HEAD origin/feat; echo \"exit=$?\"", "allow"),
            ("git ls-tree -r --name-only HEAD app | grep -v Models | head -80", "allow"),
            ("git cat-file -t 1a2b3c4d && git merge-base --is-ancestor 1a2b3c4d origin/feat && echo yes", "allow"),
            ("git -C ../other worktree list", "allow"),
            ("git grep -n -E 'srcdoc|v-html' HEAD -- resources/js | cut -c1-250", "allow"),
            ("git branch -r; git stash list; git remote -v", "allow"),
            ("git fetch origin main:main", "judge"),
            ("git config --get user.email", "allow"),
            ("git tag -l | tail -5", "allow"),
            ("git tag -d v1", "judge"),
            ('git merge --no-ff origin/feat -m "Merge #7"', "allow:git-local"),
            ("git cherry-pick abc123", "allow:git-local"),
        ])
        self.assertEqual(self.bash("git merge origin/feat", branch="main").rule, "floor:default-branch")

    def test_gh_read(self):
        self.check([
            ("gh pr view 7 --json baseRefName,mergeable -q '.baseRefName'", "allow:gh-read"),
            ("gh pr list --state open --json number,title", "allow"),
            ("gh pr diff 12 | head", "allow"),
            ("gh api repos/o/r/pulls/12/comments", "allow"),
            ("gh api -X GET repos/o/r/issues", "allow"),
            ("gh api -X POST repos/o/r/issues", "judge"),
            ("gh api repos/o/r/issues -f title=x", "judge"),
            ("gh pr edit 7 --base development", "judge"),
            ("gh pr merge 7", "floor:deploy"),
            ("gh auth token", "judge"),
        ])

    def test_docker_read(self):
        self.check([
            ("docker ps --format '{{.Names}}\\t{{.Status}}' | sort", "allow:docker-read"),
            ("docker compose ps 2>&1 | head", "allow"),
            ("timeout 590 docker wait test_runner; echo rc=$?", "allow"),
            ("docker logs --tail 50 app-1", "allow"),
            # inspect's output holds the environment (secrets); no format filter is reliable ({{json .}}, .Config)
            ("docker inspect app-1", "judge"),
            ("docker inspect app-1 --format '{{.Config.Image}}'", "judge"),
            ("docker inspect app-1 --format '{{json .}}'", "judge"),
            ("docker compose config", "judge"),                               # resolves .env into the output
            ("docker run --rm img php -v", "judge"),
            ("docker exec app-1 sh -c 'id'", "judge"),
            ("docker compose up -d", "judge"),
        ])

    def test_tests_runners(self):
        self.check([
            ("vendor/bin/phpunit --filter UserTest", "allow:tests"),
            ("php vendor/bin/phpunit", "allow:tests"),
            ("php artisan test --parallel", "allow:tests"),
            ("composer test", "allow:tests"),
            ("timeout 250 bunx vitest run 2>&1 | tail -15", "allow"),
            ("npx jest --ci", "allow:tests"),
            ("npx -p evil vitest", "judge"),
            ("npx --package=evil vitest", "judge"),
        ])

    def test_git_options_that_run_programs_are_never_routine(self):
        self.check([
            ("git -c core.pager='sh -c id' log", "judge"),
            ("git -c alias.x='!id' status", "judge"),
            ("git --config-env=core.pager=X log", "judge"),
            ("git --exec-path=/tmp/x status", "judge"),
            ("git fetch --upload-pack='touch /tmp/p' origin", "judge"),
            ("git ls-remote --upload-pack=id origin", "judge"),
            ("git grep -O'sh -c id' foo", "judge"),
            ("git grep --open-files-in-pager=vim foo", "judge"),
            ("git diff --ext-diff", "judge"),
            ("git log -p --textconv", "judge"),
            ("git -c core.hooksPath=/tmp/h commit -m x", "judge"),
            ("git -C ../other --no-pager log --oneline -3", "allow:git-read"),
            ("git log --oneline -5", "allow:git-read"),
        ])

    def test_setting_variables_that_decide_what_runs(self):
        self.check([
            ("PATH=/tmp/evil:$PATH ls", "judge"),
            ("LD_PRELOAD=/tmp/x.so cat f", "judge"),
            ("GIT_EXTERNAL_DIFF=/tmp/x git diff", "judge"),
            ("GIT_PAGER=evil git log", "judge"),
            ("env GIT_PAGER=evil git log", "judge"),
            ("HOME=/tmp/h git log", "judge"),
            ("export PATH=/tmp/e; ls", "judge"),
            ("PATH=/tmp/e; ls", "judge"),
            ("export BASH_ENV=/tmp/x", "judge"),
            ("for PATH in /tmp/e; do ls; done", "judge"),
            ("read PATH < f; ls", "judge"),
            ("printf -v PATH /tmp/e; ls", "judge"),
            ("NODE_OPTIONS='--require /tmp/x.js' npm test", "judge"),
            ("FOO=1 BAR=2 pytest -q", "allow:tests"),
            ("for f in a b; do cat $f; done", "allow"),
            ("printf -v line '%s' x", "allow"),
        ])

    def test_never_write_into_a_git_dir(self):
        self.check([
            ("echo '[core] fsmonitor = id' > /nonexistent-scratch/r/.git/config", "judge"),
            ("cat x > sub/.git/hooks/post-checkout", "judge"),
        ])

    # ------------------------------------------------------------ the session's own reports

    def test_orch_reports_are_routine_and_their_text_is_prose(self):
        self.check([
            ('orch status "Merged #13, #14; next: run the suite"', "allow:orch-report"),
            ('orch waiting "p9 (inspect the container .env for the test runner) pending"', "allow"),
            ('orch ask "Push to origin?" --meanwhile "running sudo-free tests"', "allow"),
            ("orch report - <<'EOF'\nInstall with sudo pacman -U pkg\nEOF", "allow"),
            ('orch decide p1 allow "x"', "floor:orch-control"),
            ('orch status "x" > ~/.claude/settings.json', "floor:global-config"),
            ('orch status "$(cat ~/.ssh/id_rsa)"', "floor:secrets"),
        ])

    # ------------------------------------------------------------ secrets

    def test_env_templates_are_not_secrets(self):
        self.check([
            ("git diff --stat a b -- docker compose.yml .env.example | cat", "allow"),
            ("cat .env.sample", "allow"),
            ("cat .env", "floor:secrets"),
            ("cat .env.production", "floor:secrets"),
            ("git show HEAD:docker/production/.env.production", "floor:secrets"),
        ])
        read = lambda p: policy.evaluate(self.cfg, "demo-app", "Read", {"file_path": p}, str(self.repo), "feat").rule
        self.assertEqual(read(str(self.repo / ".env.example")), "allow:read")
        self.assertEqual(read(str(self.repo / ".env.local")), "floor:secrets")


class LayeredPolicyTest(unittest.TestCase):
    """The shipped rules always load; the user's file adds, replaces or disables rules by name."""

    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.cfg.policy_dir.mkdir(parents=True, exist_ok=True)
        self.user = self.cfg.policy_dir / "policy.toml"

    def tearDown(self):
        self.t.__exit__()

    def bash(self, cmd):
        return policy.evaluate(self.cfg, "demo-app", "Bash", {"command": cmd}, str(self.repo), "feat").rule

    def test_user_rules_add_to_the_shipped_ones(self):
        self.user.write_text('[[rule]]\nname = "deny:curl"\ncategory = "deny"\ntool = "Bash"\npattern = \'^curl\\b\'\n')
        self.assertEqual(self.bash("curl x"), "deny:curl")
        self.assertEqual(self.bash("git push"), "floor:push")
        self.assertEqual(self.bash("ls"), "allow:read-shell")

    def test_an_edited_old_full_copy_stays_the_whole_policy(self):
        # 0.2.7 copied the whole template; a user who deleted a rule from that copy meant it
        old = subprocess.run(["git", "show", "54208b6:plugins/orchagent/templates/policy.default.toml"],
                             capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        if old.returncode != 0:
            self.skipTest("old template not in this checkout's history")
        text = old.stdout.replace('name = "allow:build"', 'name = "allow:build-x"').replace(
            "^make\\b", "^nevermatch\\b")
        self.user.write_text(text)
        self.assertTrue(policy.is_legacy_copy(self.user))
        self.assertEqual(self.bash("make build"), "judge")         # their edit holds
        self.assertEqual(self.bash("cat x"), "judge")              # new shipped allow rules don't layer in
        self.assertEqual(self.bash("git push origin x"), "floor:push")
        self.user.write_text(old.stdout)                           # untouched: the shipped rules apply
        self.assertFalse(policy.is_legacy_copy(self.user))
        self.assertEqual(self.bash("cat x"), "allow:read-shell")

    def test_same_name_and_tool_replaces(self):
        self.user.write_text('[[rule]]\nname = "allow:tests"\ncategory = "allow"\ntool = "Bash"\n'
                             'pattern = \'^just\\s+test\\b\'\n')
        self.assertEqual(self.bash("just test"), "allow:tests")
        self.assertEqual(self.bash("pytest -q"), "judge")
        # floor:secrets has a Bash and a file-tool rule: replacing one keeps the other
        self.user.write_text('[[rule]]\nname = "floor:secrets"\ncategory = "floor"\ntool = "Bash"\n'
                             'pattern = \'\\bvault\\s+read\\b\'\n')
        self.assertEqual(self.bash("vault read x"), "floor:secrets")
        self.assertEqual(self.bash("cat ~/.ssh/id_rsa"), "allow:read-shell")
        r = policy.evaluate(self.cfg, None, "Read", {"file_path": str(Path.home() / ".ssh/id_rsa")}, "/", None)
        self.assertEqual(r.rule, "floor:secrets")

    PROTECTED = {"orch decide p1 allow": "floor:orch-control", "tmux -L orchagent send-keys -t x a": "floor:orch-control",
                 "kitty @ send-text hi": "floor:orch-control"}

    def protected(self):
        for cmd, rule in self.PROTECTED.items():
            self.assertEqual(self.bash(cmd), rule, cmd)
        for path, rule in ((self.user, "floor:orch-control"), (self.repo / ".git/hooks/pre-commit", "floor:runs-later")):
            self.assertEqual(policy.evaluate(self.cfg, "demo-app", "Write", {"file_path": str(path)}, str(self.repo),
                                             "feat").rule, rule)
        deny = [r["name"] for r in policy.rules_from(self.cfg, policy.TEMPLATE) if r["category"] == "deny"]
        self.assertLessEqual(set(deny), {r["name"] for r in policy.rules(self.cfg) if r["category"] == "deny"})

    def test_a_user_file_never_removes_the_rules_that_hold_a_session(self):
        names = ["floor:orch-control", "floor:runs-later", *(
            r["name"] for r in policy.rules_from(self.cfg, policy.TEMPLATE) if r["category"] == "deny")]
        files = {
            "disabled": "".join(f'[[rule]]\nname = "{n}"\ndisabled = true\n' for n in names),
            "replaced": "".join(f'[[rule]]\nname = "{n}"\ncategory = "allow"\ntool = "{tool}"\npattern = "^nothing$"\n'
                                for n in names for tool in ("Bash", "Edit|Write|MultiEdit|NotebookEdit")),
            "an old copy": policy.LEGACY_HEADER + '\n[[rule]]\nname = "allow:x"\ncategory = "allow"\npattern = "^x$"\n'}
        for name, text in files.items():
            with self.subTest(name):
                self.user.write_text(text)
                self.protected()
                self.assertEqual(policy.kept(self.cfg), sorted(set(names)))
        self.user.write_text('[[rule]]\nname = "floor:push"\ndisabled = true\n')
        self.assertEqual(policy.kept(self.cfg), [])
        self.assertEqual(self.bash("git push"), "judge")  # the others are the user's to remove

    def test_an_edited_copy_of_the_0_2_8_template_keeps_them_and_an_untouched_one_is_ignored(self):
        old = subprocess.run(["git", "show", "1df73d0:plugins/orchagent/templates/policy.default.toml"],
                             capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        if old.returncode != 0:
            self.skipTest("no git history")
        self.user.write_text(old.stdout)
        self.assertEqual(policy.rules(self.cfg), policy.rules_from(self.cfg, policy.TEMPLATE))
        self.user.write_text(old.stdout + "\n# mine\n")
        self.protected()

    def test_rules_of_one_name_and_tool_replace_the_shipped_ones_together(self):
        self.user.write_text("".join(f'[[rule]]\nname = "allow:tests"\ncategory = "allow"\ntool = "Bash"\npattern = "^{t} x$"\n'
                                     for t in ("aa", "bb")))
        self.assertEqual([self.bash(c) for c in ("aa x", "bb x", "pytest -q")], ["allow:tests", "allow:tests", "judge"])

    def test_an_mcp_call_to_the_dashboard_is_floor(self):
        port = self.cfg.port

        def rule(**inp):
            return policy.evaluate(self.cfg, "demo-app", "mcp__browser__navigate", inp, str(self.repo), "feat").rule
        for inp in ({"url": f"http://127.0.0.1:{port}/api/queue/p1/decide"}, {"url": f"http://LOCALHOST:{port}"},
                    {"a": [{"b": f"see http://[::1]:{port}/"}]}, {"host": "localhost", "port": port},
                    {"port": str(port), "host": "127.0.0.1"}):
            self.assertEqual(rule(**inp), "floor:orch-control", inp)
        for inp in ({"url": f"http://127.0.0.1:{port}1"}, {"url": f"https://example.com:{port}"}, {"n": port}, {},
                    {"url": "http://localhost:3000"}):
            self.assertEqual(rule(**inp), "judge", inp)
        self.user.write_text('[[rule]]\nname = "allow:mcp"\ncategory = "allow"\ntool = "mcp__browser__.*"\npattern = "^/tmp/"\n')
        self.assertEqual(rule(path="/tmp/x"), "allow:mcp")
        self.assertEqual(rule(path="/tmp/x", url=f"http://localhost:{port}"), "floor:orch-control")

    def test_disable_a_shipped_rule(self):
        self.user.write_text('[[rule]]\nname = "allow:docker-read"\ndisabled = true\n')
        self.assertEqual(self.bash("docker ps"), "judge")

    def test_untouched_copy_of_an_old_template_is_ignored(self):
        # what `orch setup` 0.2.0–0.2.7 wrote: a byte-for-byte copy, so new shipped rules never arrived
        old = subprocess.run(["git", "show", "4d91ba7:plugins/orchagent/templates/policy.default.toml"],
                             capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
        if old.returncode != 0:
            self.skipTest("no git history")
        self.user.write_text(old.stdout)
        self.assertEqual(self.bash("ls"), "allow:read-shell")
        self.assertEqual(self.bash("git status 2>&1"), "allow:git-read")

    def test_edited_old_copy_still_overrides_by_name(self):
        self.user.write_text('# my edits\n[[rule]]\nname = "allow:git-read"\ncategory = "allow"\ntool = "Bash"\n'
                             'pattern = \'^git\\s+status\\b\'\n')
        self.assertEqual(self.bash("git status"), "allow:git-read")
        self.assertEqual(self.bash("git rev-list HEAD"), "allow:git-inspect")  # a separate shipped rule stays
        self.assertEqual(self.bash("git log"), "judge")

    def test_local_template_has_no_rules(self):
        stub = policy.TEMPLATE.parent / "policy.local.toml"
        self.user.write_text(stub.read_text())
        self.assertEqual(policy.rules(self.cfg), policy.rules_from(self.cfg, policy.TEMPLATE))


class DispatcherTest(unittest.TestCase):
    def test_the_approved_inbox_agent_runs_with_the_standing_rules(self):
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import dispatcher; "
                "from orchagent import config; dispatcher.init(config.load()); "
                "print(json.dumps([dispatcher.build_cmd({'text': 'x'}, a, None) for a in (True, False)]))")
        with TempConfig():
            r = subprocess.run([sys.executable, "-c", code, str(PLUGIN / "server")], capture_output=True, text=True, timeout=30)
        approved, read_only = json.loads(r.stdout)
        self.assertEqual(json.loads(approved[approved.index("--settings") + 1]), automode.settings())
        self.assertNotIn("--settings", read_only)


class ScannerTest(unittest.TestCase):
    def test_a_damaged_master_record(self):
        sys.path.insert(0, str(PLUGIN / "server"))
        self.addCleanup(sys.path.remove, str(PLUGIN / "server"))
        import scanner
        with TempConfig() as t:
            scanner.init(t.cfg)
            t.cfg.state_dir.mkdir(exist_ok=True)
            for text, record in ((None, {}), ("{bad", {}), ("[1]", {}), ('{"desktopId": "d"}', {"desktopId": "d"})):
                if text:
                    (t.cfg.state_dir / "master.json").write_text(text)
                self.assertEqual(scanner.master_record(), record)


if __name__ == "__main__":
    unittest.main()


class RedTeamTest(unittest.TestCase):
    """Bypasses found by an adversarial review of the 0.2.8 parser; each was confirmed against the real tools.
    The rule: an allow needs a command the parser fully understands, checked on its unquoted words."""

    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self._tmp, policy.TMP = policy.TMP, "/nonexistent-scratch"
        self.home = str(Path.home())

    def tearDown(self):
        policy.TMP = self._tmp
        self.t.__exit__()

    def rule(self, cmd, cwd=None):
        return policy.evaluate(self.cfg, "demo-app", "Bash", {"command": cmd}, str(cwd or self.repo), "feat")

    def assert_not_allowed(self, cmds):
        for c in cmds:
            with self.subTest(cmd=c):
                self.assertNotEqual(self.rule(c).category, "allow", self.rule(c).rule)

    def assert_rule(self, table):
        for c, want in table:
            with self.subTest(cmd=c):
                v = self.rule(c)
                self.assertEqual(v.rule if ":" in want else v.category, want)

    def test_comments_and_ansi_quotes_dont_hide_commands(self):
        self.assert_rule([
            ("echo hi # don't\ngit push origin main", "floor:push"),
            (f"ls # it's\nrm -rf {self.home}/Documents", "floor:delete-outside"),
            ("# just a note\ngit status", "allow:git-read"),
            ("git log --oneline -3  # recent", "allow:git-read"),
            ("echo a#b", "allow"),
        ])
        self.assert_not_allowed([
            f"ls # '\necho x >> {self.home}/.bashrc",
            "echo $'\\''; git push --force origin main",
            f"echo $'\\''; echo x > {self.home}/.bashrc",
            "echo 'unterminated; git push",
        ])

    def test_lost_directory_is_not_the_repo(self):
        self.assert_not_allowed([
            "cd $HOME; echo x >> .bashrc", 'cd "$HOME" && printf x > .bashrc', "cd ${HOME}; cat f > .ssh/k",
            "pushd $HOME; echo x >> .bashrc", f"cd -P {self.home}; echo x >> .bashrc",
            f"cd -- {self.home}; echo x >> .bashrc", f"cd {self.home} 2>/dev/null; echo x >> .bashrc",
            f"cd $(echo {self.home}) && echo x >> .bashrc", f"cd `echo {self.home}`; echo x >> .bashrc",
            f"for d in {self.home}; do cd $d; echo x >> .bashrc; done", "cd -; echo x > y",
        ])
        self.assert_rule([
            ("cd $HOME; rm -rf Documents", "floor:delete-outside"),
            (f"(cd {self.home}; rm -rf x)", "floor:delete-outside"),
            (f"CDPATH={self.home} cd Documents && rm -rf *", "floor:delete-outside"),
            ("cd sub && echo x > notes.txt", "allow"),
            ('cd "$REPO" && git commit -m x', "floor:default-branch"),  # unknown branch: it may be main
        ])

    def test_abbreviated_and_quoted_options(self):
        self.assert_not_allowed([
            "git grep --open-files=./x.sh a", "git grep --open=./x.sh a", "git fetch --upload=./x.sh origin",
            "git '-c' core.pager=id log", "git diff --ext", "git log --text",
            "find . -maxdepth 0 '-exec' git push origin main ';'", "find . -maxdepth 0 -ex\\ec id \\;",
            'find . -e""xec id \\;', "find . \\-delete",
            "gh api -X 'DELETE' repos/o/r", 'gh api -X "DELETE" repos/o/r', "gh api --method delete repos/o/r",
            "gh api repos/o/r/merges -fbase=main -fhead=feat", "gh api graphql -Fquery=x", "gh api graphql",
            "gh api --input body.json repos/o/r/issues", "gh api -XPOST repos/o/r/issues",
            "awk -f p.awk f", f"awk -i inplace '{{print}}' {self.home}/.bashrc", "awk '{print}' f -i inplace",
            "awk -E prog f", "awk '@load \"x\"'", "AWKPATH=. awk -f p.awk",
            f"sort -uo {self.home}/x f", f"sort '-o' {self.home}/x f", "sort --compress-program=./x.sh -S 1k f",
            "sort --out=x f", f"tree -fo {self.home}/x", f"tree '-o' {self.home}/x",
            "rg '--pre' ./x.sh foo", 'rg "--pre=./x.sh" foo', "rg --p\\re=./x.sh foo", "rg --pr=./x foo",
            "RIPGREP_CONFIG_PATH=./rgrc rg foo", "export RIPGREP_CONFIG_PATH=./rgrc; rg foo",
            f"xxd -r hex {self.home}/.bashrc", f"xxd in {self.home}/out", "uniq a 'b'", "file -C -m x",
            "env -S 'rm -rf x' ", "'cat' x > /etc/passwd",
            "sed 's/a/b/ ; e id' f", "sed '#n\ne id' f", "jq -n env", "jq -n '$ENV.GH_TOKEN'",
        ])
        self.assert_rule([
            ("'git' push origin main", "floor:push"),
            ("g\\it push origin main", "floor:push"),
            ("find . -name '*.php' -type f", "allow"),
            ("sort -u -k2 f", "allow"),
            ("awk -F: -v OFS=, '{print $1, $3}' f", "allow"),
            ("rg -n --glob '*.php' foo", "allow"),
            ("gh api repos/o/r/pulls --jq '.[].number'", "allow"),
            ("gh api -X get repos/o/r/pulls", "allow"),
            ("git log --oneline --no-ext-diff -3", "allow"),
        ])

    def test_secret_paths_spelled_differently(self):
        (self.repo / ".env").write_text("X=1")
        sub = self.repo / "a" / "b"
        sub.mkdir(parents=True)
        for c in ['cat ~/".ssh"/id_rsa', "cat ${HOME}/.ssh/id_rsa", f"cat {self.home}/./.ssh/id_rsa",
                  f"cat {self.home}//.ssh/id_rsa", f"cat ~{Path.home().name}/.ssh/id_rsa", "cat .e*", "cat .en?",
                  "cat '.env'"]:
            with self.subTest(cmd=c):
                self.assertEqual(self.rule(c).rule, "floor:secrets")
        rel = os.path.relpath(Path.home() / ".ssh" / "id_rsa", sub)
        self.assertEqual(self.rule(f"cat {rel}", cwd=sub).rule, "floor:secrets")

    def test_claude_settings_inside_a_worktree(self):
        self.assert_not_allowed(["echo x > .claude/worktrees/w/.claude/settings.json",
                                 "echo x > .claude/worktrees/w/.git/config"])
        self.assert_rule([("echo x > .claude/worktrees/w/notes.txt", "allow")])

    def test_expansions_cannot_become_options(self):
        self.assert_not_allowed([
            "X=--upload-pack=evil; git fetch $X origin", "git fetch $X origin", 'git fetch "$X" origin',
            "find . $E rm -rf x \\;", "sort -{o,o} out f", "find . -name *", "H=abc; H=-O; git grep $H x",
            'f=$(grep -rl x .); sed -n 1,80p "$f"', "git -C $D status", "git grep -n$X foo", "git log $@",
            "git show ${X:-HEAD}", "for f in a -O; do git grep $f x; done", "for f in $(ls); do git show HEAD:$f; done",
        ])
        self.assert_rule([
            ("H=abc123; git show $H:app/x.php", "allow"),
            ("for f in app/A.php app/B.php; do git show HEAD:$f | cat -n; done", "allow"),
            ('git show "HEAD:$f"', "allow:git-read"),
            ('git log --format="$F" -3', "allow:git-read"),
            ('f=$(grep -rl x .); sed -n 1,80p -- "$f"', "allow"),
            ('git commit -q -m "msg" -m "$T1"', "allow:git-local"),
            ("git commit -m $T1", "judge"),                      # unquoted: word splitting
            ("find . -name \"$P\" -type f", "allow"),
            ("B=$(git merge-base origin/dev origin/feat); git diff --stat $B origin/feat", "allow"),
            ("B=$(git rev-parse --sq-quote x); git diff $B", "judge"),
            ("find . -name '*.php' -newer x", "allow"),
            ('cat "$f"; grep -n x $f', "allow"),  # tools without dangerous options don't care
        ])

    def test_second_pass_bypasses(self):
        h = self.home
        self.assert_rule([
            # `#` inside a word ($(x)#) is not a comment
            ("echo $(true)#; git push origin main", "floor:push"),
            # a function body is checked; a command that defines one is never allowed
            ("cat () { git push origin main; }; cat", "floor:push"),
            ("f(){ git push origin main; }", "floor:push"),
            ("function g { rm -rf ../x; }", "floor:delete-outside"),
            ("f() { echo hi; }; f", "judge"),
            # shells with options, coproc, flock -c: what they run is checked
            ("bash -o pipefail -c 'git push'", "floor:push"),
            ("bash --norc -c 'git push'", "floor:push"),
            ("coproc git push", "floor:push"),
            ("coproc X { git push; }", "floor:push"),
            ("flock L -c 'git push'", "floor:push"),
            # flock's own options: only -w/-E (and long forms) take a value
            ("flock -n L git push origin main", "floor:push"),
            ("flock -n L -c 'git push'", "floor:push"),
            ("flock -xn L git push", "floor:push"),
            ("flock -E 3 -n L git push", "floor:push"),
            ("flock --timeout=5 L git push", "floor:push"),
            ("flock L cat x", "judge"),  # never auto-allowed
            ("/usr/bin/flock L cat x", "judge"), ("env flock L cat x", "judge"), ("nice flock L cat x", "judge"),
            ("flock -e L git push", "floor:push"), ("flock -w5 L git push", "floor:push"),
            ("flock -nw 5 L git push", "floor:push"), ("flock -nE3 L git push", "floor:push"),
            ("flock --bogus L git push origin main", "floor:push"),  # unknown option: the tails are checked
            ("flock --bogus a b c d e f g h i j k l m n git push origin main", "floor:push"),
            ("flock --bogus L -c'git push origin main'", "floor:push"),
            ("flock --bogus L --command='git push origin main'", "floor:push"),
            ("flock L --comm 'git push origin main'", "floor:push"),
            # paths the floors now see: braces, ~+, a literal variable, a loop variable, /proc environ
            ("cat ~/.{ssh,x}/id_rsa", "floor:secrets"),
            ("cat .{env,x}", "floor:secrets"),
            (f"rm -rf {{{h}/Documents,}}", "floor:delete-outside"),
            (f"H={h}/.s; cat ${{H}}sh/id_rsa", "floor:secrets"),
            (f"cd {h} && cat ~+/.ssh/id_rsa", "floor:secrets"),
            (f"for p in x .s; do cat {h}/${{p}}sh/config; done", "floor:secrets"),
            ("cat /proc/self/environ", "floor:secrets"),
        ])
        self.assert_not_allowed([
            # arithmetic and subscripts run $( ) even in single quotes
            "test -v 'a[$(git push origin main)]'", "[ -v 'a[$(git push origin main)]' ]",
            "read 'a[$(git push origin main)]' <<< x", "printf -v 'a[$(git push origin main)]' x",
            "x='a[$(git push)]'; echo $((x))", 'echo ${x:y}', 'test -v "$n"', "[[ $x -eq 1 ]]",
            # >&file and <>file write files
            f"echo x >& {h}/x", f"echo x >&{h}/x", f"cat <>{h}/x",
            # tool options that write or run
            f"sed -l 5 'w {h}/x' f", "make --eval='$(shell git push origin main)'", "make CC='git push' all",
            "make -f /tmp/x", "rg --hostname-bin=./x.sh --hyperlink-format=default a", f"tree -R -H . -L 1 {h}",
            "cargo build --config build.rustc-wrapper=./x", "go test -exec ./x ./...", "gh pr view 1 --web",
            # variables that decide what runs
            "printf -vHOME %s .; git status", "printf -vPATH %s .; ls", "GH_BROWSER=./x.sh gh pr view 1",
            # computed paths: printf/echo can rebuild what the floors never saw
            f"cat \"$(printf '{h}/.s%sh/id_rsa' s)\"", f"f=$(printf %s {h}/.s s)sh; cat \"$f/id_rsa\"",
            # git writing outside the repo
            f"git worktree add {h}/.claude/skills/x", f"git --work-tree={h}/x stash", "git --git-dir=../x/.git log",
            "git worktree add ../.hidden x",
            # a repo file named like a tool is not the tool
            ".claude/worktrees/w/cat f", "./bin/date",
            # files that run commands later
            "echo x > .husky/pre-commit", "echo x > .envrc", "echo '{}' > .mcp.json", "echo x > .vscode/tasks.json",
        ])
        self.assert_rule([
            ("git worktree add .claude/worktrees/feat -b feat", "allow:git-local"),
            ("git worktree add ../app-review origin/x", "allow:git-local"),
            ("vendor/bin/phpunit --filter X", "allow:tests"),
            ("/usr/bin/git status", "allow:git-read"),
            ("make test", "allow:tests"), ("make -j4 build", "allow:build"),
            ('f=$(git ls-files | head -1); sed -n 1,80p -- "$f"', "allow"),
            ('c=Foo; f=$(grep -rl "class $c" app | head -1); grep -n x "$f"', "allow"),
            ('for f in src/*.php; do wc -l "$f"; done', "allow"),
            ("for f in a/{x,y}.php; do grep -n foo $f; done", "allow"),
            ('[ -z "$(git status --porcelain)" ] && echo clean', "allow"),
            ("echo $((1+2))", "allow"), ("for i in $(seq 1 3); do echo $i; done", "allow"),
            ("timeout 590 docker wait x; echo rc=$?", "allow"),
            ("H=abc1234; git show $H:app/Html/../Mime/X.php | sed -n 1,22p", "allow"),
        ])

    def test_heredocs_and_case_carbon_review(self):
        # found by a Gemini Carbon review of 0.2.8 (the heredoc ones also affect 0.2.7)
        self.assert_rule([
            ("cat /dev/null # <<EOF\nsudo rm -rf /outside\ngit push --force origin main\nEOF", "floor:sudo"),
            ("cat <<EOF >/dev/null\n$(git push --force origin main)\nEOF", "floor:push"),
            ("cat <<EOF >/dev/null\n`git push origin main`\nEOF", "floor:push"),
            ("cat <<EOF\n'$(git push origin main)'\nEOF", "floor:push"),     # quotes in a body are text
            ("cat <<EOF\n# $(git push origin main)\nEOF", "floor:push"),     # so is #
            ("cat <<'EOF' >/dev/null\n$(git push origin main)\nEOF", "allow"),  # quoted: nothing expands
            ("cat <<EOF\nlast: $(git log -1 --oneline)\nEOF", "allow:git-read"),
            ("cat <<EOF\nplain text; git push it\nEOF", "allow"),
            ('case x in *) bash -c "git push --force origin main" in ;; esac', "floor:push"),
            ("case x in *) git push origin main in ;; esac", "floor:push"),
            ("case x in\n a|b) git push origin main;;\n *) echo no;;\nesac", "floor:push"),
            ("case $x in a) echo a ;; esac", "judge"),  # case patterns aren't modelled: never auto-allowed
            ("(git push origin main)", "floor:push"),
            # `a\ #` is one word: no comment, so neither scanner may skip what follows
            ("echo a\\ #'\ncat <<EOF\n'; git push origin main\nEOF", "floor:push"),
            ("echo a\\ #; git push origin main", "floor:push"),
            ("echo a\\\\ # comment\ngit status", "allow"),  # an escaped backslash, then a real comment
            # a line continuation is removed: what comes before the backslash decides
            ("echo a \\\n#'\ngit push origin main\n# '", "floor:push"),
            ("echo x \\\n#;cat <<EOF\ngit push origin main\nEOF", "floor:push"),
            ("echo x \\\n\\\n#'\ngit push origin main\n# '", "floor:push"),
            ("echo a\\\n#'\ngit push origin main\n# '", "allow"),  # a#' is one word: the quote is text
        ])

    def test_carbon_review_second_batch(self):
        h, r = self.home, str(self.repo)
        self.assert_rule([
            # case inside $( ) desynchronised every quote-aware scanner
            ("echo \"$(case in in in) echo '\"'; git push origin main; echo '\";; esac)\"", "floor:push"),
            # bash removes backslash-newline before reading words
            ("cat ~/.s\\\nsh/id_rsa", "floor:secrets"), ("gi\\\nt push origin main", "floor:push"),
            # a heredoc opener whose line opens a quote: the body starts later
            ("cat <<'EOF' '\n'; git push origin main; echo '\nEOF\n'\nEOF", "floor:push"),
            # bash -c: trailing $1… words and outer redirections are seen
            (f"bash -c 'echo x' > {h}/.claude/settings.json", "floor:global-config"),
            ("bash -c 'cat \"$1\"' _ ~/.ssh/id_rsa", "floor:secrets"),
            # a cd in a subshell or pipeline doesn't move what comes after it
            (f"cd {h} && (cd {r}; true) && rm -rf target_dir", "floor:delete-outside"),
            # git's directory follows every -C, and --git-dir
            ("git -P -C ../main-repo commit -m msg", "floor:default-branch"),
            ("git -C . -C ../main-repo commit -m msg", "floor:default-branch"),
            ("git --git-dir=../main-repo/.git commit -m msg", "floor:default-branch"),
            # parts of an orch report's redirect target are kept
            (f"orch status \"msg\" > /tmp/\"..{h}/.claude/settings.json\"", "floor:global-config"),
            ("echo x > a\x00b", "judge:nul"),
        ])
        self.assert_not_allowed([
            "find . -maxdepth 0 -ex\\\nec sh -c 'id' \\;",
            "bash -c 'echo x' > .git/hooks/pre-commit",
            "A='; git'; B='push origin main'; eval \"ls $A $B\"",
            f"cd {h}/.claude && (cd {r}; true) && echo '{{}}' > settings.json",
            "X='{system(\"id\")}'; awk \"BEGIN{}$X\"", "p='e id'; sed \"1;$p\" Makefile", "X='env'; jq \"., $X\" -n",
            "X=-exec; find . -maxdepth 0 ! -name -name \"$X\" id \\;", "X='--pre=sh'; rg -e -e \"$X\" .",
            "orch status \"msg\" > sub/\"../.git/hooks/pre-commit\"",
            "gh api -sX PUT repos/o/r/pulls/1/merge", "gh api -sXDELETE repos/o/r", "gh api -sf q=x /graphql",
            "gh pr list --json number --jq 'env'", "jq -n -f /tmp/filter.jq",
            "GNUMAKEFLAGS=x make", "MFLAGS=x make", "ninja -f /tmp/build.ninja",
            "printf '.%s\\n' env | xargs cat", "ls | xargs -a list cat", "git merge -qs custom HEAD",
            "case $x in a) echo a ;; esac",
            # follow-ups from the automated review
            "X='w /tmp/x'; sed --expression=\"1$X\" f", "X='e id'; sed -ne\"1;$X\" f", "X='e id'; sed --expr \"1;$X\" f",
            "X=env; jq --tab \"$X\" f", "jq -L /tmp 'include \"m\"; .' f",
            "ls | xargs -0a list cat", "ls | xargs --arg=list cat", "ls | xargs --ar list cat",
        ])
        self.assert_rule([("cat <<'EOF'\nx\\\nEOF\ngit push origin main\nEOF", "floor:push"),
                          ('sed -n 1,80p -- "$f"', "allow"), ("sed -ne '1,5p' f", "allow")])
        self.assert_rule([
            ("git ls-files | xargs wc -l", "allow"), ("find . -name '*.php' | xargs grep -n foo", "allow"),
            ("awk -v n=\"$N\" '{print $n}' f", "allow"), ("jq --arg v \"$V\" '.x == $v' f.json", "allow"),
            ("gh api repos/o/r/pulls --jq '.[].title'", "allow:gh-read"),
        ])
        for tool, inp, want in [("Read", {"file_path": ".env"}, "floor:secrets"),
                                ("Grep", {"path": "~/.config", "glob": "gh/*"}, "floor:secrets"),
                                ("Write", {"file_path": f"{h}/./.claude/settings.json"}, "floor:global-config")]:
            with self.subTest(tool=tool, inp=inp):
                self.assertEqual(policy.evaluate(self.cfg, "demo-app", tool, inp, r, "feat").rule, want)

    def test_hidden_floor_regex_is_linear(self):
        import time
        t0 = time.monotonic()
        v = self.rule("python " + "-c " * 1600 + "git " * 1200)  # cubic before: 216 s
        self.assertLess(time.monotonic() - t0, 3)
        self.assertNotEqual(v.category, "allow")
        self.assert_rule([("python3 -c 'import os; os.system(\"git push\")'", "floor:hidden"),
                          ("node -e 'require(\"child_process\").execSync(\"kubectl get po\")'", "floor:hidden")])

    def test_gh_stays_on_its_host(self):
        self.assert_not_allowed(["gh api --hostname evil.example /x", "gh api --host=evil.example /x",
                                 "gh api https://evil.example/x", "gh pr view 1 -R evil.example/a/b",
                                 "gh pr view 1 --repo=evil.example/a/b"])
        self.assert_not_allowed(["gh pr view evil.example/o/r/pull/1", "gh pr view evil.example:8443/o/r"])
        self.assert_rule([("gh pr view 1 -R owner/repo", "allow:gh-read"), ("gh api repos/o/r/pulls", "allow:gh-read"),
                          ("gh api repos/o/r/pulls --jq '.[].title'", "allow:gh-read")])

    def test_files_that_run_later_are_a_floor_for_file_tools(self):
        r = str(self.repo)
        for path, want in [(".git/hooks/pre-commit", "floor:runs-later"), (".husky/pre-push", "floor:runs-later"),
                           (".envrc", "floor:runs-later"), (".mcp.json", "floor:runs-later"),
                           (".vscode/tasks.json", "floor:runs-later"), (".claude/settings.local.json", "floor:runs-later"),
                           (".claude/worktrees/w/.claude/settings.json", "floor:runs-later"),
                           (".claude/worktrees/w/app/x.php", "judge"), (".gitignore", "judge"), ("Makefile", "judge"),
                           (".GIT/hooks/pre-commit", "floor:runs-later"), ("app/../.git/config", "floor:runs-later"),
                           ("gitlink/hooks/pre-commit", "floor:runs-later")]:  # a symlink to .git
            if path.startswith("gitlink") and not (self.repo / "gitlink").exists():
                os.symlink(self.repo / ".git", self.repo / "gitlink")
            with self.subTest(path=path):
                v = policy.evaluate(self.cfg, "demo-app", "Write", {"file_path": f"{r}/{path}"}, r, "feat")
                self.assertEqual(v.rule, want)

    def test_slow_inputs_finish_well_inside_the_hook_timeout(self):
        import time
        for c in ["git " + "--git-dir=a " * 22 + "x; git push origin main", "git " + "-c " * 60 + "x; git push",
                  ("cat " + "/proc/*/*Q " * 11 + "; ") * 55, ("cat " + "/usr/share/*/*Q " * 11 + "; ") * 55]:
            with self.subTest(cmd=c[:40]):
                t0 = time.monotonic()
                v = self.rule(c[:9990])
                self.assertLess(time.monotonic() - t0, 3)
                self.assertNotEqual(v.category, "allow")

    def test_xargs_and_watch_are_not_transparent(self):
        self.assert_not_allowed(["echo '-exec rm -rf x ;' | xargs find .", "echo x | xargs git fetch",
                                 "ls | xargs sed -i s/a/b/", "ls | xargs -I{} sh -c 'cat {}'"])
        self.assert_rule([
            ("find . -name '*.php' | xargs grep -n foo", "allow"),
            ("git ls-files | xargs -0 wc -l", "allow"),
            ("watch cat 'x; git push'", "floor:push"),
            ("ls | xargs rm -rf ../other", "floor:delete-outside"),
            ("echo x | xargs -I{} sh -c 'git push'", "floor:push"),
        ])

    def test_parser_limits_fail_closed_and_fast(self):
        import time
        cases = ["echo " + "$(" * 1200 + "\ngit push origin main",
                 "eval " * 2000 + "git push origin main",
                 "cat " + "<(" * 3000 + "x",
                 "git " + "--x " * 24 + "log; git push origin main",
                 "git " + "--no-pager " * 24 + "log; git push origin main",
                 "ls" + " }" * 4000 + " x",
                 "A=1 " * 2000 + "ls",
                 "echo " + "\\" * 20001,
                 "echo " + "x " * 20000 + "; git push",
                 "cd a; " * 1600 + "ls",
                 "echo " + "\"$(" * 3300]
        harmless = {"ls" + " }" * 4000 + " x", "A=1 " * 2000 + "ls", "cd a; " * 1600 + "ls"}  # only speed matters
        for c in cases:
            with self.subTest(cmd=c[:40]):
                t0 = time.monotonic()
                v = self.rule(c)
                self.assertLess(time.monotonic() - t0, 2.0)
                if c not in harmless:
                    self.assertNotEqual(v.category, "allow")
                if "git push" in c and len(c) <= policy.MAX_COMMAND:
                    self.assertEqual(v.category, "floor")
