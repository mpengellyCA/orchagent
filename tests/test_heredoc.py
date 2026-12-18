"""Heredoc bodies that a command only reads as text (a report, a commit message) aren't commands. A body fed to
a shell or another interpreter still is. The incident: `orch report - <<'EOF'` with "Install: sudo pacman -U …"
in the text was held as floor:sudo."""
import subprocess
import unittest

from tests.helpers import TempConfig
from orchagent import policy

REPORT = """orch report - <<'EOF'
Prism test package ready (not installed; nothing pushed or merged).
Built from prism-ui dcad39d. Install: sudo pacman -U <path above> (replaces the installed 0.26.12.745).
Correction: the package has main's scene-map code; q123's grid cap doesn't apply | it's fine & done.
EOF"""

COMMIT = """git commit -q -F - <<'EOF'
Note that sudo is never run here; git push stays with the user.
EOF"""

COMMIT_SUBST = '''git commit -m "$(cat <<'EOF'
Fix: the installer no longer calls sudo (it prints the command instead).
EOF
)"'''


class HeredocTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.repo = self.t.root / "Projects" / "demo-app"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def tearDown(self):
        self.t.__exit__()

    def rule(self, cmd):
        v = policy.evaluate(self.cfg, "demo-app", "Bash", {"command": cmd}, str(self.repo), "feat")
        return v.category, v.rule

    def test_text_bodies_are_not_commands(self):
        for cmd in (REPORT, COMMIT, COMMIT_SUBST,
                    "cat > notes.md <<EOF\nrun sudo pacman -U pkg, then git push\nEOF",
                    "orch ask - <<-'END'\n\tMay I run sudo systemctl restart foo?\n\tEND"):
            with self.subTest(cmd=cmd[:30]):
                cat, rule = self.rule(cmd)
                self.assertNotEqual(cat, "floor", rule)

    def test_bodies_fed_to_an_interpreter_are_still_checked(self):
        for cmd in ("bash <<EOF\nsudo pacman -U pkg\nEOF",
                    "cat <<EOF | bash\nsudo pacman -U pkg\nEOF",
                    "ssh box <<'EOF'\nsudo reboot\nEOF",
                    "sudo tee /etc/foo <<EOF\nx\nEOF"):
            with self.subTest(cmd=cmd[:30]):
                self.assertEqual(self.rule(cmd)[0], "floor", cmd)

    def test_interpreter_bodies_are_kept(self):
        segs = policy.segments("python3 - <<EOF\nimport os\nprint('sudo')\nEOF")
        self.assertIn("import os", segs)

    def test_commands_around_a_text_body_are_still_checked(self):
        self.assertEqual(self.rule(REPORT + "\nsudo pacman -U pkg")[1], "floor:sudo")
        self.assertEqual(self.rule("sudo true && " + REPORT)[1], "floor:sudo")
        self.assertEqual(self.rule("orch report - <<'EOF' && git push\ntext\nEOF")[1], "floor:push")

    def test_quoted_heredoc_markers_are_not_heredocs(self):
        """A quoted `<<X` is plain text to bash, so the lines after it run: they must still be checked."""
        for cmd in ('orch report "<<X"\nsudo pacman -U pkg\nX',
                    "orch report '<<X'\nsudo pacman -U pkg\nX",
                    'orch report "a \\" <<X"\nsudo pacman -U pkg\nX',
                    "orch report <<<X\nsudo pacman -U pkg\nX"):
            with self.subTest(cmd=cmd[:24]):
                self.assertEqual(self.rule(cmd)[1], "floor:sudo", cmd)

    def test_unterminated_heredoc_is_left_alone(self):
        self.assertEqual(self.rule("orch report - <<'EOF'\nsudo pacman -U pkg")[0], "floor")


if __name__ == "__main__":
    unittest.main()
