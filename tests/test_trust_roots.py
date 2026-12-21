"""trust_roots: orchAgent may mark a folder trusted in Claude Code, only under parents the user listed."""
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import config, launcher


class TrustRootsTest(unittest.TestCase):
    def setUp(self):
        self.home = None

    def make(self, t, roots):
        home = t.root / "home"
        (home / "Dev" / "PhpCode" / "Worktrees").mkdir(parents=True)
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}, "projects": {}}))
        cfg = config.load(config.write_default(t.root / "c2.toml", state_dir=str(t.root / "state"),
                                               workspace_roots=[str(home / "Dev")], trust_roots=roots))
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        return home, cfg

    def patched(self, home):
        return mock.patch.multiple(Path, home=mock.Mock(return_value=home)), \
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""})

    def test_a_folder_under_a_trust_root_is_marked_trusted(self):
        with TempConfig() as t:
            home, cfg = self.make(t, [str(t.root / "home" / "Dev")])
            target = home / "Dev" / "PhpCode" / "Worktrees"
            p1, p2 = self.patched(home)
            with p1, p2:
                self.assertFalse(launcher.is_trusted(target))
                self.assertTrue(launcher.ensure_trusted(cfg, target))
                self.assertTrue(launcher.is_trusted(target))
            data = json.loads((home / ".claude.json").read_text())
            self.assertEqual(data["oauthAccount"], {"x": 1})  # the rest is kept
            self.assertEqual(list(data["projects"]), [os.path.realpath(target)])  # that folder only
            self.assertEqual(stat.S_IMODE((home / ".claude.json").stat().st_mode), 0o600)
            self.assertTrue((home / ".claude.json.orchagent-backup").exists())

    def test_nothing_is_marked_without_a_trust_root(self):
        with TempConfig() as t:
            home, cfg = self.make(t, [])
            p1, p2 = self.patched(home)
            with p1, p2:
                self.assertFalse(launcher.ensure_trusted(cfg, home / "Dev" / "PhpCode" / "Worktrees"))
            self.assertEqual(json.loads((home / ".claude.json").read_text())["projects"], {})

    def test_never_home_or_above_and_never_outside_the_root(self):
        with TempConfig() as t:
            home, cfg = self.make(t, [str(t.root / "home"), "/", str(t.root / "home" / "Dev")])
            p1, p2 = self.patched(home)
            with p1, p2:
                self.assertFalse(launcher.may_trust(cfg, home))
                self.assertFalse(launcher.may_trust(cfg, t.root))
                self.assertFalse(launcher.may_trust(cfg, "/etc"))
                self.assertTrue(launcher.may_trust(cfg, home / "Dev" / "x"))

    def test_launch_uses_it(self):
        with TempConfig() as t:
            home, cfg = self.make(t, [str(t.root / "home" / "Dev")])
            (home / "Dev" / "proj").mkdir()
            p1, p2 = self.patched(home)
            with p1, p2, mock.patch.object(launcher, "_start_bg", return_value=("bg1", "s1")):
                e = launcher.launch_bg(cfg, "proj", "go", rc=False)
            self.assertEqual(e["sessionId"], "s1")

    def test_setup_flags_round_trip(self):
        with TempConfig() as t:
            cfg = config.load(config.write_default(t.root / "c3.toml", trust_roots=["~/Dev"]))
            self.assertEqual(cfg.trust_roots, [Path(os.path.expanduser("~/Dev"))])


if __name__ == "__main__":
    unittest.main()
