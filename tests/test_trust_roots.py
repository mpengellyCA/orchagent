"""trust_roots: orchAgent may mark a folder trusted in Claude Code, only under parents the user listed."""
import contextlib
import io
import json
import os
import stat
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import cli, config, launcher, sessions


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


class OfferTrustTest(unittest.TestCase):
    """Setup, and the start of the master after an older setup, ask once whether orchAgent may trust the projects."""

    def setUp(self):
        t = TempConfig()
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.home = Path(os.path.realpath(self.t.root)) / "home"
        self.dev = self.home / "Dev"
        (self.dev / "app" / ".git").mkdir(parents=True)
        (self.home / ".claude.json").write_text('{"projects": {}}')
        self.path = config.write_default(self.home / "c.toml", state_dir=str(self.home / "state"), port=7777,
                                         workspace_roots=[str(self.dev)], push=True)
        for p in (mock.patch.object(Path, "home", return_value=self.home),
                  mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "", "ORCH_CONFIG": str(self.path)}),
                  mock.patch.object(sessions, "in_claude", side_effect=lambda: self.claude)):
            p.start()
            self.addCleanup(p.stop)
        self.claude = False

    def offer(self, answer, tty=True):
        """(the config after it, was it asked)"""
        with mock.patch("sys.stdin") as i, mock.patch("sys.stdout") as o, mock.patch("builtins.input") as ask:
            i.isatty.return_value = o.isatty.return_value = tty
            ask.side_effect = answer if isinstance(answer, type) else [answer]
            return cli.offer_trust(config.load(self.path)), ask.called

    def test_yes_lets_a_new_repository_start(self):
        with self.assertRaises(launcher.NotTrusted) as e:
            launcher.new_entry(config.load(self.path), "app", "go", None, None, None, False, "tmux")
        self.assertIn(f"--trust-root {self.dev}`", str(e.exception))
        for answer in ("", "Y", "yes"):
            config.write_default(self.path, state_dir=str(self.home / "state"), port=7777,
                                 workspace_roots=[str(self.dev)], push=True)
            cfg, asked = self.offer(answer)
            self.assertTrue(asked)
            self.assertEqual(cfg.trust_roots, [self.dev])
            self.assertEqual((cfg.port, cfg.push), (7777, True))  # the rest is kept
        self.assertEqual(launcher.new_entry(cfg, "app", "go", None, None, None, False, "tmux")["cwd"], str(self.dev / "app"))
        self.assertFalse(self.offer("n")[1])  # answered

    def test_no_is_kept_and_no_answer_is_asked_again(self):
        for silent in (EOFError, KeyboardInterrupt, "what?"):
            cfg, asked = self.offer(silent)
            self.assertTrue(asked)
            self.assertEqual(cfg.trust_roots, [])
        self.assertEqual(self.offer("n")[0].trust_roots, [])
        self.assertFalse(self.offer("y")[1])

    def test_nobody_is_asked_without_a_terminal_or_under_claude(self):
        self.assertFalse(self.offer("y", tty=False)[1])
        self.claude = True
        self.assertFalse(self.offer("y")[1])

    def test_home_itself_is_never_offered(self):
        config.write_default(self.path, state_dir=str(self.home / "state"), workspace_roots=[str(self.home), "/"])
        self.assertFalse(self.offer("y")[1])

    def setup_says(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["setup", "--no-command", *args])
        return out.getvalue(), config.load(self.path)

    def test_setup_says_when_nothing_is_trusted(self):
        out, _ = self.setup_says()
        self.assertIn(f"orchagent setup --trust-root {self.dev}", out)
        self.assertEqual(self.setup_says("--no-trust-roots")[1].trust_roots, [])
        self.assertFalse(self.offer("y")[1])
        out, cfg = self.setup_says("--trust-root", str(self.dev))
        self.assertEqual(cfg.trust_roots, [self.dev])
        self.assertNotIn("trust roots: none", out)

    def test_a_project_given_as_a_path(self):
        cfg, _ = self.offer("y")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            for given in ("app", "~/Dev/app", str(self.dev / "app"), str(self.dev / "app") + "/"):
                e = launcher.new_entry(cfg, given, "go", None, None, None, False, "tmux")
                self.assertEqual((e["project"], e["cwd"], e["name"]), ("app", str(self.dev / "app"), "app task"))
            for given in ("~", "/etc", str(self.dev), str(self.dev / ".." / "state"), str(self.dev / "missing")):
                with self.assertRaises(ValueError):
                    launcher.new_entry(cfg, given, "go", None, None, None, False, "tmux")


def git(*args):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "protocol.file.allow=always", *map(str, args)],
                   check=True, capture_output=True)


class TrustRuleTest(unittest.TestCase):
    """Which folders an accepted trust question covers: Claude Code's rule, in its permissions documentation under
    "Project allow rules and workspace trust"."""

    def setUp(self):
        t = TempConfig()
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.home = Path(os.path.realpath(self.t.root)) / "home"
        self.dev = self.home / "Dev"
        self.dev.mkdir(parents=True)
        for p in (mock.patch.object(Path, "home", return_value=self.home),
                  mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": ""})):
            p.start()
            self.addCleanup(p.stop)

    def trust(self, *folders):
        (self.home / ".claude.json").write_text(json.dumps(
            {"projects": {str(f): {"hasTrustDialogAccepted": True} for f in folders}}))

    def repo(self, path):
        git("init", "-q", "-b", "main", path)
        git("-C", path, "commit", "-q", "--allow-empty", "-m", "a")
        (path / "src").mkdir()
        return path

    def folder(self, path):
        path.mkdir(parents=True)
        return path

    def config(self, *roots):
        return config.load(config.write_default(self.t.root / "c2.toml", state_dir=str(self.t.root / "state"),
                                                workspace_roots=[str(self.dev)], trust_roots=list(map(str, roots))))

    def test_without_git_a_parent_counts(self):
        plain = self.folder(self.dev / "notes" / "2026")
        self.trust(self.dev)
        self.assertTrue(launcher.is_trusted(plain))
        self.trust(plain)
        self.assertFalse(launcher.is_trusted(plain.parent))

    def test_a_repository_in_a_trusted_folder_is_not_trusted(self):
        app = self.repo(self.dev / "app")
        self.trust(self.dev)
        self.assertFalse(launcher.is_trusted(app))
        self.assertFalse(launcher.is_trusted(app / "src"))
        self.trust(app)
        self.assertTrue(launcher.is_trusted(app))
        self.assertTrue(launcher.is_trusted(app / "src"))

    def test_a_repository_in_a_trusted_repository(self):
        app = self.repo(self.dev / "app")
        inner = self.repo(app / "vendor" / "lib")
        self.trust(app)
        self.assertTrue(launcher.is_trusted(app / "vendor"))
        self.assertFalse(launcher.is_trusted(inner / "src"))

    def test_a_submodule(self):
        app, lib = self.repo(self.dev / "app"), self.repo(self.dev / "lib")
        git("-C", app, "submodule", "add", "-q", lib, "sub")
        self.trust(app)
        self.assertFalse(launcher.is_trusted(app / "sub"))
        self.trust(app / "sub")
        self.assertTrue(launcher.is_trusted(app / "sub"))

    def test_a_worktree_goes_by_the_main_checkout(self):
        app = self.repo(self.dev / "app")
        for wt in (self.home / "elsewhere" / "wt", app / ".worktrees" / "wt"):
            with self.subTest(wt=wt.parent.name):
                git("-C", app, "worktree", "add", "-q", wt, "-b", wt.parent.name.strip("."))
                (wt / "deep").mkdir()
                self.trust(wt.parent, wt)
                self.assertFalse(launcher.is_trusted(wt))
                self.trust(app)
                self.assertTrue(launcher.is_trusted(wt))
                self.assertTrue(launcher.is_trusted(wt / "deep"))

    def test_a_git_file_that_only_claims_to_be_a_worktree(self):
        app, fake = self.repo(self.dev / "app"), self.folder(self.dev / "fake")
        git("-C", app, "worktree", "add", "-q", self.dev / "wt", "-b", "wt")
        (fake / ".git").write_text((self.dev / "wt" / ".git").read_text())
        self.trust(app)
        self.assertTrue(launcher.is_trusted(self.dev / "wt"))
        self.assertFalse(launcher.is_trusted(fake))
        (fake / ".git").write_bytes(b"\xff\x00")
        self.assertFalse(launcher.is_trusted(fake))

    def test_only_the_main_repository_vouches_for_a_worktree(self):
        app = self.repo(self.dev / "app")
        git("-C", app, "worktree", "add", "-q", self.dev / "wt", "-b", "wt")
        self.trust(app)
        real = (self.dev / "wt" / ".git").read_text()

        def fake(name, git_dir, text=None):
            folder = self.folder(self.dev / name)
            (folder / ".git").write_text(text or f"gitdir: {git_dir}\n")
            if git_dir:
                self.folder(git_dir)
                (git_dir / "commondir").write_text(f"{app / '.git'}\n")
                (git_dir / "gitdir").write_text(f"{folder / '.git'}\n")
                (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
            return folder
        folders = [fake("own-git-dir", self.dev / "made-up"),
                   fake("own-worktrees", self.dev / "other" / "worktrees" / "x"),
                   fake("no-prefix", self.dev / "made-up-2", str(self.dev / "made-up-2"))]
        bare = fake("no-prefix-for-a-real-one", None, "x")
        entry = app / ".git" / "worktrees" / "wt"
        (bare / ".git").write_text(str(entry))
        folders.append(bare)
        linked = self.folder(self.dev / "linked")
        (linked / ".git").symlink_to(self.dev / "wt" / ".git")
        folders.append(linked)
        for folder in folders:
            with self.subTest(folder.name):
                self.assertFalse(launcher.is_trusted(folder))
                self.assertEqual(launcher.trust_folder(folder), folder)
        self.assertTrue(launcher.is_trusted(self.dev / "wt"))
        for name in ("gitdir", "commondir"):
            good = (entry / name).read_bytes()
            for odd in (b"", b"\xff\x00", b"a\x00b", None):
                with self.subTest(name, odd=odd):
                    (entry / name).unlink(missing_ok=True)
                    if odd is None:
                        (entry / name).mkdir()
                    else:
                        (entry / name).write_bytes(odd)
                    self.assertFalse(launcher.is_trusted(self.dev / "wt"))
            (entry / name).rmdir()
            (entry / name).write_bytes(good)
        self.assertEqual((self.dev / "wt" / ".git").read_text(), real)
        self.assertTrue(launcher.is_trusted(self.dev / "wt"))
        (self.dev / "wt" / ".git").chmod(0)
        if os.geteuid():
            self.assertFalse(launcher.is_trusted(self.dev / "wt"))

    def test_a_worktree_of_a_bare_repository(self):
        app = self.repo(self.dev / "app")
        git("clone", "-q", "--bare", app, self.dev / "bare.git")
        git("-C", self.dev / "bare.git", "worktree", "add", "-q", self.dev / "wt", "-b", "wt")
        self.trust(self.dev)
        self.assertFalse(launcher.is_trusted(self.dev / "wt"))
        self.trust(self.dev / "wt")
        self.assertTrue(launcher.is_trusted(self.dev / "wt"))

    def test_what_a_trust_root_marks(self):
        """The folder that Claude Code looks up, and only if that one is under a trust root."""
        app = self.repo(self.dev / "app")
        git("-C", app, "worktree", "add", "-q", self.dev / "wts" / "wt", "-b", "wt")
        self.trust(self.dev)
        self.assertFalse(launcher.ensure_trusted(self.config(self.dev / "wts"), self.dev / "wts" / "wt"))
        self.assertFalse(launcher.ensure_trusted(self.config(app / "src"), app / "src"))
        cfg = self.config(self.dev)
        self.assertTrue(launcher.ensure_trusted(cfg, self.dev / "wts" / "wt"))
        projects = json.loads((self.home / ".claude.json").read_text())["projects"]
        self.assertEqual(set(projects), {str(self.dev), str(app)})

    def test_launch_says_what_to_do_before_it_starts(self):
        app = self.repo(self.dev / "my app")
        self.trust(self.dev)
        cfg = self.config()
        with mock.patch.object(launcher.tmuxctl, "new_session") as start, \
                self.assertRaises(launcher.NotTrusted) as caught:
            launcher.launch(cfg, "my app", "go")
        start.assert_not_called()
        self.assertEqual(sessions.active_entries(cfg), [])
        self.assertIn(f"`cd '{app}' && claude`", str(caught.exception))
        self.assertIn("parent folder doesn't cover", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
