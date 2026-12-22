import re
import unittest
from pathlib import Path

SKILLS = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "skills"
EXPECTED = {"managed-session", "join", "master", "delegate", "setup", "status"}
OLD_INSTALL = "~/Dev/" + ".orch" + "Agent"  # built up so this file doesn't contain the private path


def frontmatter(text):
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


class SkillsTest(unittest.TestCase):
    def skill_files(self):
        return sorted(SKILLS.glob("*/SKILL.md"))

    def test_expected_skills_exist(self):
        self.assertEqual({p.parent.name for p in self.skill_files()}, EXPECTED)

    def test_skill_sizes_under_20000_bytes(self):
        for p in self.skill_files():
            with self.subTest(skill=p.parent.name):
                self.assertLess(p.stat().st_size, 20000)

    def test_descriptions_start_with_use_when(self):
        for p in self.skill_files():
            fm = frontmatter(p.read_text())
            with self.subTest(skill=p.parent.name):
                self.assertEqual(fm.get("name"), p.parent.name)
                self.assertTrue(fm.get("description", "").startswith("Use when"), fm.get("description"))

    def test_no_absolute_home_paths(self):
        for p in SKILLS.rglob("*.md"):
            text = p.read_text()
            with self.subTest(file=str(p.relative_to(SKILLS))):
                self.assertNotIn("/home/", text)
                self.assertNotIn(OLD_INSTALL, text)

    def test_skills_mention_only_real_orch_commands(self):
        import sys
        sys.path.insert(0, str(SKILLS.parent / "lib"))
        from orchagent import cli
        known = set(cli.COMMANDS) | {"setup", "service"}
        for p in SKILLS.rglob("*.md"):
            for cmd in re.findall(r"`orch ([a-z-]+)", p.read_text()):
                with self.subTest(file=p.name, cmd=cmd):
                    self.assertIn(cmd, known)


if __name__ == "__main__":
    unittest.main()
