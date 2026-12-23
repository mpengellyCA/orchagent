import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import cli, config, mailbox, policy, queue, sessions, store

ORCH = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "bin" / "orch"


def run_cli(*argv, stdin=None, sid="s1", claude=True):
    """`claude`: run by Claude, or by the user in a terminal, wherever these tests run."""
    out, err = io.StringIO(), io.StringIO()
    old_sid = os.environ.get("ORCH_SESSION_ID")
    if sid:
        os.environ["ORCH_SESSION_ID"] = sid
    old_in = sys.stdin
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sessions, "in_claude", return_value=claude):
            try:
                code = cli.main(list(argv)) or 0
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
                if isinstance(e.code, str):
                    err.write(e.code)
    finally:
        sys.stdin = old_in
        if old_sid is None:
            os.environ.pop("ORCH_SESSION_ID", None)
        else:
            os.environ["ORCH_SESSION_ID"] = old_sid
    return code, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.proj)], check=True)
        self.old_cwd = os.getcwd()
        os.chdir(self.proj)

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.t.__exit__()

    def test_join_and_whoami(self):
        code, out, _ = run_cli("join", "fix login")
        self.assertEqual(code, 0)
        self.assertIn("demo-app: fix login", out)
        self.assertEqual(sessions.managed_entry(self.cfg, "s1")["name"], "fix login")
        code, out, _ = run_cli("whoami")
        self.assertTrue(json.loads(out)["managed"])
        run_cli("leave")
        self.assertIsNone(sessions.managed_entry(self.cfg, "s1"))

    def test_reports(self):
        run_cli("join", "t")
        for verb in ("status", "waiting", "blocked", "done"):
            code, out, _ = run_cli(verb, f"{verb} text")
            self.assertEqual(code, 0)
        run_cli("report", "-", stdin="long\nreport")
        live = sessions.live_get(self.cfg, "s1")
        self.assertEqual([r["kind"] for r in live["reports"]], ["status", "waiting", "blocked", "done", "report"])
        self.assertEqual(live["reports"][-1]["text"], "long\nreport")
        self.assertEqual(live["orchState"], "done")
        code, _, err = run_cli("status")
        self.assertEqual(code, 2)

    def test_ask_creates_question_and_returns_immediately(self):
        run_cli("join", "t")
        t0 = time.time()
        code, out, _ = run_cli("ask", "Which DB?", "--options", "sqlite|postgres", "--recommend", "sqlite",
                               "--meanwhile", "write the schema tests", "--urgent")
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(code, 0)
        q = queue.list(self.cfg)[0]
        self.assertEqual((q["type"], q["question"], q["options"], q["recommend"], q["urgent"]),
                         ("question", "Which DB?", ["sqlite", "postgres"], "sqlite", True))
        self.assertEqual(q["project"], "demo-app")
        self.assertEqual(out.strip(), f"orchAgent: question {q['id']} queued. Keep working; the answer arrives "
                                      "as an [orchAgent] message.")

    def perm(self, category="judge"):
        sessions.register(self.cfg, "s1", "t", str(self.proj), "joined")
        return queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "touch x"},
                            category=category, rule=category)

    def test_decide_allow_posts_mail(self):
        p = self.perm()
        code, out, _ = run_cli("decide", p["id"], "allow", "routine", "local", sid=None)
        self.assertEqual(code, 0)
        item = queue.get(self.cfg, p["id"])
        self.assertEqual(item["decision"], {**item["decision"], "behavior": "allow", "scope": "once",
                                            "by": "master", "reason": "routine local"})
        mail = mailbox.pending(self.cfg, "s1")
        self.assertEqual(mail[-1]["text"], f"[orchAgent] {p['id']} approved (once): retry the same call")
        p2 = self.perm()
        run_cli("decide", p2["id"], "deny", "use make", sid=None)
        self.assertEqual(mailbox.pending(self.cfg, "s1")[-1]["text"], f"[orchAgent] {p2['id']} denied: use make")

    def test_decide_session_by_master_rejected(self):
        p = self.perm()
        code, _, err = run_cli("decide", p["id"], "allow", "--scope", "session", "x", sid=None)
        self.assertEqual(code, 1)
        self.assertIn("only the user can grant session scope", err)
        code, _, _ = run_cli("decide", p["id"], "allow", "--scope", "session", "x", sid=None, claude=False)
        self.assertEqual(code, 0)

    def test_decide_escalate(self):
        p = self.perm()
        code, out, _ = run_cli("decide", p["id"], "escalate", "needs", "the", "user", sid=None)
        self.assertEqual(code, 0)
        self.assertEqual(queue.get(self.cfg, p["id"])["status"], "escalated")
        self.assertEqual(mailbox.pending(self.cfg, "s1"), [])

    def test_decide_desktop_child_queues_relay(self):
        with sessions.registry(self.cfg) as reg:
            reg.append({"key": "k1", "desktopId": "local_x", "sessionId": "s9", "name": "d", "kind": "desktop",
                        "project": "demo-app", "status": "active"})
        p = queue.create(self.cfg, "permission", "s9", "demo-app", tool="Bash", input={"command": "x"},
                         category="judge", rule="judge")
        run_cli("decide", p["id"], "allow", "ok", sid=None)
        reqs = store.read(self.cfg.state_dir / "session-requests.json", [])
        self.assertEqual(len(reqs), 1)
        self.assertEqual((reqs[0]["sessionId"], reqs[0]["status"], reqs[0]["kind"]), ("local_x", "queued", "notice"))

    def test_answer_posts_mail(self):
        sessions.register(self.cfg, "s1", "t", str(self.proj), "joined")
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A?")
        code, _, _ = run_cli("answer", q["id"], "use", "A", sid=None)
        self.assertEqual(code, 0)
        self.assertEqual(queue.get(self.cfg, q["id"])["status"], "answered")
        self.assertEqual(mailbox.pending(self.cfg, "s1")[-1]["text"], f"[orchAgent] Answer to {q['id']}: use A")

    def test_delegate_roundtrip(self):
        code, out, _ = run_cli("delegate", "demo-app", "pushes to wip branches are fine", "--allow-floor", "push",
                               sid=None)
        self.assertEqual(code, 0)
        self.assertIn("pushes to wip branches are fine", out)
        d = policy.list_delegations(self.cfg, "demo-app")[0]
        self.assertEqual(d["allow_floor"], ["push"])
        code, out, _ = run_cli("delegate", "--list", sid=None)
        self.assertIn(d["id"], out)
        code, out, _ = run_cli("delegate", "--revoke", d["id"], sid=None)
        self.assertEqual(code, 0)
        self.assertEqual(policy.list_delegations(self.cfg), [])
        code, _, err = run_cli("delegate", "demo-app", "x", "--allow-floor", "nonsense", sid=None)
        self.assertEqual(code, 1)

    def test_pending_prints_no_line_a_session_wrote(self):
        bad = "x\np99    pending     1s  demo\r\x1b[2J\u2028\u202e y"
        flagged = {"file": bad, "line": 3, "why": bad, "text": bad}
        queue.create(self.cfg, "permission", "s1", bad, tool=bad, input={"command": bad}, rule=bad, review=[flagged],
                     reviewLeftOut={bad: 2})
        queue.create(self.cfg, "permission", "s1", "demo-app", tool="mcp__x", input={bad: bad}, rule="r")
        queue.create(self.cfg, "question", "s1", bad, question=bad + " \u2014 \u0434\u0430?")
        queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", rule="r",
                     input={"command": "cd  a # x\n  rm b"})
        _, out, _ = run_cli("pending", sid=None)
        self.assertNotRegex(out, "[\r\x1b\u2028\u202e]")
        self.assertEqual([line[:6].strip() for line in out.splitlines()], ["p1", "", "", "p2", "q3", "p4"])
        self.assertIn("\u2014 \u0434\u0430?", out)  # a question may be in any language
        self.assertIn("Bash: cd a # x\\n rm b", out)

    def test_pending(self):
        p = self.perm()
        code, out, _ = run_cli("pending", sid=None)
        self.assertIn(p["id"], out)
        self.assertIn("touch x", out)

    def test_a_name_that_fits_several_sessions_is_refused(self):
        for sid, name in (("s1", "old-job"), ("s2", "new-job")):
            sessions.register(self.cfg, sid, name, str(self.proj), "joined")
        code, _, err = run_cli("send", "demo-app", "hi", sid=None)
        self.assertEqual(code, 1)
        for text in ("2 sessions", "s1  old-job (demo-app)", "s2  new-job (demo-app)"):
            self.assertIn(text, err)
        self.assertEqual(mailbox.pending(self.cfg, "s1") + mailbox.pending(self.cfg, "s2"), [])
        self.assertEqual(run_cli("send", "new-job", "hi", sid=None)[0], 0)
        self.assertEqual(len(mailbox.pending(self.cfg, "s2")), 1)

    def test_decide_says_how_the_session_was_told(self):
        sessions.register(self.cfg, "s1", "job", str(self.proj), "joined")
        for fails in (False, True):
            it = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"}, category="judge",
                              rule="judge")
            with mock.patch.object(cli, "notify_child", return_value={"delivery": "left in its mailbox: gone"}) if fails else \
                    contextlib.nullcontext():
                out = run_cli("decide", it["id"], "allow", "ok", sid=None)[1]
            self.assertIn("session: left in its mailbox: gone" if fails else "session: mailbox", out)
            self.assertNotIn("notified", out)

    def confirmed(self, *argv):
        """The user was asked about this call, as the hook does it."""
        import shlex
        from orchagent import confirm
        return confirm.ask(self.cfg, {"tool_name": "Bash", "tool_input": {"command": shlex.join(["orch", *argv])}})

    def test_only_its_own_verb_records_the_users_decision_for_claude(self):
        def item(kind="permission", **kw):
            kw = {"tool": "Bash", "input": {"command": "git push"}, "category": "floor", "rule": "floor:push", **kw}
            return queue.create(self.cfg, kind, "s1", "demo-app", **kw)["id"]
        p, q = item(), item("question", question="which?")
        for argv in (("decide", p, "allow", "--by", "user", "yes"), ("decide", "--by=user", p, "allow"), ("decide", p, "--by", "user", "allow"),
                     ("decide", p, "allow", "--b", "user"), ("decide", p, "allow", "--b=user"), ("answer", q, "--by", "user", "yes"),
                     ("answer", "--by=user", q, "yes"), ("answer", q, "yes", "--b", "user"), ("decide", p, "allow", "yes"),
                     ("user-decide", p, "allow", "--by", "user")):
            with self.subTest(argv):
                code, _, err = run_cli(*argv, sid=None)
                self.assertNotEqual(code, 0)
                if "--by" in " ".join(argv) and argv[0] != "user-decide":
                    self.assertIn(f"orch user-{argv[0]}", err)
                self.assertEqual([queue.get(self.cfg, i)["status"] for i in (p, q)], ["pending", "pending"])
        for claude, prefix in ((True, "user-"), (False, "")):
            p, q = item(), item("question", question="which?")
            with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
                for argv in ((prefix + "decide", p, "allow", "yes"), (prefix + "answer", q, "this")):
                    self.confirmed(*argv)
                    self.assertEqual(run_cli(*argv, sid=None, claude=claude)[0], 0)
            self.assertEqual(queue.get(self.cfg, p)["decision"]["by"], "user")
        p = item(category="judge", rule="judge")
        self.assertIn("by master", run_cli("decide", p, "allow", "routine", sid=None)[1])

    def test_the_users_verbs_work_once_for_what_was_asked(self):
        from orchagent import confirm

        def item():
            return queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push"},
                                category="floor", rule="floor:push")["id"]
        p, other = item(), item()
        call = ("user-decide", p, "allow", "it's fine")

        def refused(*argv, says="the user hasn't been asked: run it alone, as `orch user-decide"):
            code, _, err = run_cli(*argv, sid=None)
            self.assertEqual(code, 1)
            self.assertIn(says, err)
            self.assertEqual({queue.get(self.cfg, i)["status"] for i in (p, other)}, {"pending"})
        with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
            refused(*call)
            for argv in (("user-decide", other, "allow", "it's fine"), ("user-decide", p, "deny", "it's fine"),
                         ("user-decide", p, "allow", "fine"), (*call, "--scope", "session"), ("user-answer", p, "allow", "it's fine")):
                self.assertIn("git push", self.confirmed(*call))
                refused(*argv, says="hasn't been asked")
                refused(*call)  # used up
            self.confirmed(*call)
            with mock.patch.object(confirm.time, "time", return_value=time.time() + 901):
                refused(*call)
            self.confirmed(*call)
            with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getppid()):
                refused(*call)  # another session
            with mock.patch.object(sessions, "claude_ancestor_pid", return_value=None):
                refused(*call)
            confirm.forget(self.cfg)
            refused(*call)
            self.confirmed(*call)
            self.confirmed("user-decide", other, "allow")  # two calls at once: neither
            refused(*call)
            refused("user-decide", other, "allow")
            self.confirmed(*call)
            queue.revise(self.cfg, p, "its code changed")
            refused(*call)
            self.confirmed(*call)
            refused(*call, says="--version 1")
            self.confirmed(*call, "--version", "1")
            self.assertEqual(run_cli(*call, "--version", "1", sid=None)[0], 0)
            self.assertEqual(queue.get(self.cfg, p)["decision"]["by"], "user")
            self.assertEqual(run_cli(*call, "--version", "1", sid=None)[0], 1)
        self.assertEqual(list((self.cfg.state_dir / "confirm").iterdir()), [])
        self.assertEqual(run_cli("user-decide", other, "allow", sid=None, claude=False)[0], 0)  # the user's terminal

    def test_the_recorded_words_cannot_pass_for_the_request(self):
        p = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "git push"}, category="floor",
                         rule="floor:push")["id"]
        with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
            text = self.confirmed("user-decide", p, "allow", "yes\n\nRequest p1:\nmake docs" + "\n" * 50)
            first, second, blank, *request = text.split("\n")  # what Yes does can't be folded away, nor the request pushed out
            self.assertTrue(first.startswith(rf"Yes approves {p}, in your name: allow 'yes\n\nRequest p1:\nmake docs\n"), first)
            self.assertEqual((second, blank, *request[:2]), ("No records nothing.", "", f"Request {p}:", "git push"))
            self.assertEqual(text.count("Request p1:\n"), 1)
            q = queue.create(self.cfg, "question", "s1", "demo-app", question="OK to build it?")["id"]
            self.assertTrue(self.confirmed("user-answer", q, "looks good, but").startswith(
                f"Yes settles {q}: the session takes this as your answer and goes on with it: 'looks good, but'\n"))
            self.assertTrue(self.confirmed("user-decide", p, "deny", "no").startswith(f"Yes refuses {p}, in your name: deny no\n"))
            # never cut: that could hide an option
            room = 500 - len("allow  --scope session")
            shown = ("user-decide", p, "allow", "x" * room, "--scope", "session")
            self.assertIn("x --scope session\n", self.confirmed(*shown))
            for long in ("x" * (room + 1), "x" * 5000, "\n" * 300):
                argv = ("user-decide", p, "allow", long, "--scope", "session")
                self.assertIsNone(self.confirmed(*argv))
                code, _, err = run_cli(*argv, sid=None)
                self.assertEqual(code, 1)
                self.assertIn("too long to show the user when they are asked: at most 500 characters", err)
            self.assertEqual(queue.get(self.cfg, p)["status"], "pending")

    def test_claude_launches_no_session_that_asks_nobody(self):
        from orchagent import launcher
        with mock.patch.object(launcher, "launch", return_value={}) as launch:
            for mode in ("bypassPermissions", "dontAsk"):
                code, _, err = run_cli("launch", "demo-app", "x", "--permission", mode, sid=None)
                self.assertEqual(code, 1)
                self.assertIn("orchagent launch", err)
            launch.assert_not_called()
            self.assertEqual(run_cli("launch", "demo-app", "x", "--permission", "dontAsk", sid=None, claude=False)[0], 0)
            self.assertEqual(run_cli("launch", "demo-app", "x", sid=None)[0], 0)
        self.assertEqual(launch.call_count, 2)

    def test_no_option_is_abbreviated(self):
        for argv in (("launch", "demo-app", "x", "--perm", "plan"), ("setup", "--no-com"), ("send", "k", "x", "--inter")):
            self.assertEqual(run_cli(*argv, sid=None)[0], 2)

    def test_escalating_says_when_the_user_cannot_be_notified(self):
        for producer, tool, said in ((False, "true", "the watcher isn't running"), (True, "/none", "neither notify-send nor"),
                                     (True, "true", "orchAgent is notifying")):
            it = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "x"}, category="judge")
            with mock.patch.dict(os.environ, {"ORCH_NOTIFY_SEND": tool}), \
                    mock.patch("orchagent.events.held", return_value=producer):
                self.assertIn(said, run_cli("decide", it["id"], "escalate", "x", sid=None)[1])

    def test_snapshot_says_who_has_remote_control(self):
        sessions.register(self.cfg, "s1", "job", str(self.proj), "background")
        with sessions.registry(self.cfg) as reg:
            reg[0]["rc"] = True
        snap = json.loads(run_cli("snapshot", sid=None)[1])[0]
        self.assertEqual((snap["remoteControl"], snap["running"], snap["ended"]), (True, None, None))

    def test_setup_says_what_is_missing_and_which_rules_stay(self):
        self.cfg.policy_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.policy_dir / "policy.toml").write_text('[[rule]]\nname = "floor:orch-control"\ndisabled = true\n')
        with mock.patch.object(cli.shutil, "which", return_value=None):
            out = run_cli("setup", "--no-command", sid=None)[1]
        for text in ("not found: tmux:", "not found: notify-send:", "not found: systemctl:", "not found: Kitty:",
                     "always stay on: floor:orch-control"):
            self.assertIn(text, out)
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertNotIn("not found", run_cli("setup", "--no-command", sid=None)[1])

    def test_snapshot_shape(self):
        run_cli("join", "fix login")
        run_cli("status", "working on it")
        p = self.perm()
        code, out, _ = run_cli("snapshot", sid=None)
        self.assertEqual(code, 0)
        snap = json.loads(out)
        self.assertEqual(len(snap), 1)
        s = snap[0]
        for k in ("name", "project", "state", "lastReport", "pending", "branch", "ahead", "dirty", "idleFor"):
            self.assertIn(k, s)
        self.assertEqual(s["pending"], [p["id"]])
        self.assertEqual(s["branch"], "feat")
        self.assertEqual(s["lastReport"]["text"], "working on it")

    def test_missing_config_message(self):
        os.environ["ORCH_CONFIG"] = str(self.t.root / "missing.toml")
        code, _, err = run_cli("pending", sid=None)
        self.assertEqual(code, 2)
        self.assertIn("orchAgent isn't set up on this machine: run `orch setup`", err)

    def test_setup_writes_config_and_policy(self):
        # a temp HOME: setup installs the `orchagent` command under it
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HOME": d}):
            os.environ["ORCH_CONFIG"] = str(Path(d) / "cfg" / "config.toml")
            code, out, _ = run_cli("setup", "--user-name", "bob", "--workspace", str(Path(d) / "ws"),
                                   "--state-dir", str(Path(d) / "state"), sid=None)
            self.assertEqual(code, 0)
            cfg = config.load()
            self.assertEqual(cfg.user_name, "bob")
            self.assertEqual(cfg.workspace_roots, [Path(d) / "ws"])
            pol = cfg.policy_dir / "policy.toml"
            self.assertTrue(pol.exists())
            self.assertIn("changes on top of the shipped rules", pol.read_text())  # not a copy of them
            # an untouched copy from an older setup becomes the override stub
            old = subprocess.run(["git", "show", "4d91ba7:plugins/orchagent/templates/policy.default.toml"],
                                 capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent)
            if old.returncode == 0:
                pol.write_text(old.stdout)
                run_cli("setup", sid=None)
                self.assertIn("changes on top of the shipped rules", pol.read_text())
            pol.write_text("# mine\n")
            run_cli("setup", "--user-name", "carol", sid=None)
            self.assertEqual(pol.read_text(), "# mine\n")
            cfg = config.load()
            self.assertEqual((cfg.user_name, cfg.state_dir), ("carol", Path(d) / "state"))
            # a rerun keeps the terminal settings
            config.write_default(cfg.path, open_tabs="off", remote_control=True, push=True)
            run_cli("setup", sid=None)
            cfg = config.load()
            self.assertEqual((cfg.open_tabs, cfg.remote_control, cfg.push), ("off", True, True))

    def test_bin_orch_runs(self):
        env = dict(os.environ, ORCH_CONFIG=str(self.t.path))
        r = subprocess.run([sys.executable, str(ORCH), "pending"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.access(ORCH, os.X_OK))


if __name__ == "__main__":
    unittest.main()
