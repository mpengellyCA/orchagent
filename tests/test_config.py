import os
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from orchagent import config


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, text):
        p = self.dir / "config.toml"
        p.write_text(text)
        return p

    def test_defaults(self):
        cfg = config.load(self.write('user_name = "alice"\n'))
        self.assertEqual(cfg.user_name, "alice")
        self.assertEqual(cfg.state_dir, Path.home() / ".local/share/orchagent")
        self.assertEqual(cfg.port, 7420)
        self.assertEqual(cfg.claude_bin, "claude")
        self.assertEqual(cfg.hold_seconds, 45)
        self.assertEqual(cfg.interactive_hold_seconds, 45)
        self.assertEqual(cfg.presence_seconds, 300)
        self.assertEqual(cfg.master_stale_seconds, 120)
        self.assertEqual(cfg.judge_model, "haiku")
        self.assertEqual(cfg.policy_dir, cfg.state_dir)

    def test_terminal_defaults(self):
        cfg = config.load(self.write('user_name = "alice"\n'))
        self.assertEqual(cfg.open_tabs, "auto")
        self.assertIs(cfg.remote_control, False)
        self.assertIs(cfg.push, False)

    def test_terminal_values(self):
        cfg = config.load(self.write('user_name = "alice"\nremote_control = true\n[terminal]\nopen_tabs = "off"\n'))
        self.assertIs(cfg.remote_control, True)
        self.assertEqual(cfg.open_tabs, "off")

    def test_existing_push_true_is_kept(self):
        cfg = config.load(self.write('user_name = "alice"\n[notify]\npush = true\n'))
        self.assertIs(cfg.push, True)

    def test_open_tabs_needed(self):
        cfg = config.load(self.write('user_name = "alice"\n[terminal]\nopen_tabs = "needed"\n'))
        self.assertEqual(cfg.open_tabs, "needed")

    def test_bad_open_tabs(self):
        with self.assertRaises(config.NotConfigured):
            config.load(self.write('user_name = "alice"\n[terminal]\nopen_tabs = "maybe"\n'))

    def test_write_default_round_trip(self):
        p = config.write_default(self.dir / "config.toml", open_tabs="off", remote_control=True)
        cfg = config.load(p)
        self.assertEqual(cfg.open_tabs, "off")
        self.assertIs(cfg.remote_control, True)

    def test_interactive_hold_follows_hold_unless_set(self):
        cfg = config.load(self.write('user_name = "alice"\n[gate]\nhold_seconds = 10\n'))
        self.assertEqual(cfg.interactive_hold_seconds, 10)
        cfg = config.load(self.write('user_name = "alice"\n[gate]\nhold_seconds = 10\ninteractive_hold_seconds = 0\n'))
        self.assertEqual(cfg.interactive_hold_seconds, 0)

    def test_tilde_expansion(self):
        cfg = config.load(self.write('user_name = "alice"\nworkspace_roots = ["~/Projects"]\nstate_dir = "~/st"\npolicy_dir = "~/pol"\n'))
        self.assertEqual(cfg.workspace_roots, [Path.home() / "Projects"])
        self.assertEqual(cfg.state_dir, Path.home() / "st")
        self.assertEqual(cfg.policy_dir, Path.home() / "pol")

    def test_missing_raises_not_configured(self):
        with self.assertRaises(config.NotConfigured):
            config.load(self.dir / "nope.toml")

    def test_env_var_selects_file(self):
        p = self.write('user_name = "bob"\n')
        old = os.environ.get("ORCH_CONFIG")
        os.environ["ORCH_CONFIG"] = str(p)
        try:
            self.assertEqual(config.load().user_name, "bob")
        finally:
            if old is None:
                del os.environ["ORCH_CONFIG"]
            else:
                os.environ["ORCH_CONFIG"] = old

    def test_malformed_raises_not_configured(self):
        with self.assertRaises(config.NotConfigured):
            config.load(self.write("user_name = = broken [[\n"))
        with self.assertRaises(config.NotConfigured):
            config.load(self.write('port = "not a number"\n'))

    def test_in_workspace(self):
        cfg = config.load(self.write('user_name = "alice"\nworkspace_roots = ["~/Projects"]\n'))
        home = Path.home()
        self.assertTrue(cfg.in_workspace(str(home / "Projects" / "demo-app")))
        self.assertTrue(cfg.in_workspace(str(home / "Projects")))
        self.assertFalse(cfg.in_workspace(str(home / "Projectsx")))
        self.assertFalse(cfg.in_workspace(""))

    def test_write_default_roundtrip(self):
        p = config.write_default(self.dir / "sub" / "config.toml", user_name="alice",
                                 workspace_roots=["~/Projects", "~/Work"], port=7999)
        cfg = config.load(p)
        self.assertEqual(cfg.user_name, "alice")
        self.assertEqual(cfg.port, 7999)
        self.assertEqual(len(cfg.workspace_roots), 2)
        self.assertEqual(cfg.hold_seconds, 45)


if __name__ == "__main__":
    unittest.main()
