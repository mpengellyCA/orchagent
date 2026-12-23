import os
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from orchagent import service


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.units = self.t.root / "systemd"
        self.log = self.t.root / "systemctl.log"
        stub = self.t.root / "systemctl"
        stub.write_text(f"#!/bin/sh\necho \"$@\" >> {self.log}\n")
        stub.chmod(0o755)
        self.env = {"ORCH_SYSTEMD_DIR": str(self.units), "ORCH_SYSTEMCTL": str(stub)}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.t.__exit__()

    def test_without_systemctl(self):
        os.environ["ORCH_SYSTEMCTL"] = str(self.t.root / "none")
        for action in ("install", "status", "uninstall"):
            code, out, err = run_cli("service", action, sid=None)
            self.assertIn("orch watchd", out + err)
            self.assertEqual(code, 1 if action == "install" else 0)

    def test_point_current(self):
        root = self.t.root / "plugin-a"
        root.mkdir()
        link = service.point_current(self.cfg, root)
        self.assertEqual(link.resolve(), root.resolve())
        root2 = self.t.root / "plugin-b"
        root2.mkdir()
        service.point_current(self.cfg, root2)
        self.assertEqual((self.cfg.state_dir / "current").resolve(), root2.resolve())

    def test_heal_current_leaves_a_working_link_alone(self):
        cache = self.t.root / "plugins" / "cache"
        live = cache / "m" / "orchagent" / "0.2.0"
        live.mkdir(parents=True)
        service.point_current(self.cfg, live)
        dev = self.t.root / "dev-checkout"
        dev.mkdir()
        self.assertFalse(service.heal_current(self.cfg, dev, cache_root=cache))
        other = cache / "m" / "orchagent" / "0.3.0"
        other.mkdir(parents=True)
        self.assertFalse(service.heal_current(self.cfg, other, cache_root=cache))
        self.assertEqual((self.cfg.state_dir / "current").resolve(), live.resolve())

    def test_heal_current_repairs_a_dangling_link_from_an_installed_copy_only(self):
        cache = self.t.root / "plugins" / "cache"
        gone = cache / "m" / "orchagent" / "0.2.0"
        gone.mkdir(parents=True)
        service.point_current(self.cfg, gone)
        gone.rmdir()
        dev = self.t.root / "dev-checkout"
        dev.mkdir()
        self.assertFalse(service.heal_current(self.cfg, dev, cache_root=cache))
        new = cache / "m" / "orchagent" / "0.3.0"
        new.mkdir(parents=True)
        self.assertTrue(service.heal_current(self.cfg, new, cache_root=cache))
        self.assertEqual((self.cfg.state_dir / "current").resolve(), new.resolve())

    def test_heal_current_does_nothing_without_an_existing_link(self):
        cache = self.t.root / "plugins" / "cache"
        new = cache / "m" / "orchagent" / "0.3.0"
        new.mkdir(parents=True)
        self.assertFalse(service.heal_current(self.cfg, new, cache_root=cache))
        self.assertFalse((self.cfg.state_dir / "current").is_symlink())

    def test_install_writes_units_and_enables(self):
        code, out, err = run_cli("service", "install", sid=None)
        self.assertEqual(code, 0, err)
        main = (self.units / "orchagent.service").read_text()
        disp = (self.units / "orchagent-dispatcher.service").read_text()
        current = self.cfg.state_dir / "current"
        self.assertIn(f"{current}/server/server.py", main)
        self.assertIn(f"Environment=ORCH_CONFIG={self.t.path}", main)
        self.assertRegex(main, r"(?m)^Environment=PATH=.*/usr/bin")  # the dashboard launches sessions too
        self.assertIn(f"{current}/server/dispatcher.py", disp)
        self.assertTrue(current.is_symlink())
        log = self.log.read_text()
        self.assertIn("--user daemon-reload", log)
        self.assertIn("--user enable --now orchagent.service orchagent-dispatcher.service orchagent-watch.service", log)
        # an update re-runs install: running units must pick up the new code
        self.assertIn("--user restart orchagent.service orchagent-dispatcher.service orchagent-watch.service", log)
        watch = (self.units / "orchagent-watch.service").read_text()
        self.assertIn(f"{current}/bin/orch watchd", watch)
        self.assertIn(f"Environment=ORCH_CONFIG={self.t.path}", watch)

    def path_line(self, path, claude="claude"):
        import dataclasses
        with mock.patch.dict(os.environ, {"PATH": path}):
            text = service.render(dataclasses.replace(self.cfg, claude_bin=claude), "orchagent.service")
        return [l for l in text.splitlines() if l.startswith("Environment=PATH=")][0].removeprefix(
            "Environment=PATH=").split(":")

    def test_path_adds_the_installers_directories(self):
        home = self.t.root / "home"
        made = {n: home / n for n in ("claude-dir", "tools", ".claude/plugins/cache/x/1.0/bin")}
        for d in made.values():
            d.mkdir(parents=True)
        claude = made["claude-dir"] / "claude"
        claude.write_text("#!/bin/sh\n")
        claude.chmod(0o755)
        path = ":".join(map(str, (made["tools"], "relative", "", "/no/such/dir", "/usr/bin", made["claude-dir"],
                                  made["tools"], made[".claude/plugins/cache/x/1.0/bin"])))
        with mock.patch.object(Path, "home", return_value=home):
            got = self.path_line(path)
        # not the last one: Claude Code adds folders to PATH that belong to one session or plugin version
        self.assertEqual(got, [str(made["claude-dir"]), "/usr/local/bin", "/usr/bin", "/bin", str(made["tools"])])

    def test_path_skips_what_systemd_would_misread(self):
        dirs = [self.t.root / n for n in ("a b", "50%", 'q"q', "it's", "back\\slash", "new\nline", "caf\u00e9")]
        for d in dirs:
            d.mkdir()
        self.assertEqual(self.path_line(":".join(map(str, dirs)), "no-such-claude"),
                         ["/usr/local/bin", "/usr/bin", "/bin", str(dirs[-1])])

    def test_uninstall(self):
        run_cli("service", "install", sid=None)
        code, _, _ = run_cli("service", "uninstall", sid=None)
        self.assertEqual(code, 0)
        self.assertFalse((self.units / "orchagent.service").exists())
        self.assertIn("--user disable --now orchagent.service orchagent-dispatcher.service orchagent-watch.service", self.log.read_text())

    def test_status(self):
        code, _, _ = run_cli("service", "status", sid=None)
        self.assertEqual(code, 0)
        self.assertIn("--user is-active orchagent.service orchagent-dispatcher.service orchagent-watch.service", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
