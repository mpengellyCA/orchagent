import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempConfig
from orchagent import mailbox, queue, sessions, store

HOOK = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "scripts" / "hook.py"


class HookTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()

    def tearDown(self):
        self.t.__exit__()

    def hook(self, event, payload, env=None):
        e = dict(os.environ, ORCH_CONFIG=str(self.t.path))
        e.pop("CLAUDE_CODE_ENTRYPOINT", None)
        e.update(env or {})
        data = {"session_id": "s1", "cwd": str(self.proj), "hook_event_name": event}
        data.update(payload)
        r = subprocess.run([sys.executable, str(HOOK), event], input=json.dumps(data), capture_output=True,
                           text=True, env=e, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def manage(self):
        sessions.register(self.cfg, "s1", "task", str(self.proj), "joined")

    def tool(self, tool="Bash", event="PreToolUse", env=None, **inp):
        """The decision on a call, or None when the hook says nothing."""
        out = self.hook(event, {"tool_name": tool, "tool_input": inp or {"command": "ls"}}, env)
        if not out:
            return None
        o = json.loads(out)["hookSpecificOutput"]
        return (o["permissionDecision"], o["permissionDecisionReason"]) if event == "PreToolUse" else \
            (o["decision"]["behavior"], o["decision"].get("message"))

    def test_a_broken_config_holds_a_managed_session(self):
        good = self.t.path.read_text()
        env = {"HOME": str(self.t.root)}
        self.manage()
        for kind in ("joined", "tmux"):
            with sessions.registry(self.cfg) as reg:
                reg[0]["kind"] = kind
            self.t.path.write_text(good)
            self.hook("SessionStart", {}, env)  # it notes where the state is
            for bad in ("[[[", 'port = "x"\n' + good.replace("port =", "#"), "[gate]\nhold_seconds = []", None):
                with self.subTest(kind, bad=bad and bad[:12]):
                    self.t.path.write_text(bad) if bad else self.t.path.unlink()
                    for tool, inp in (("Bash", {"command": "ls"}), ("Write", {"file_path": "x"}), ("mcp__x__y", {"a": 1})):
                        d, why = self.tool(tool, env=env, **inp)
                        self.assertEqual(d, "deny")
                        self.assertIn("orchAgent's config can't be read: ", why)
                        self.assertIn("the user has to fix it", why)
                    for tool in ("Read", "Grep", "Glob"):
                        self.assertIsNone(self.tool(tool, env=env, file_path="x", pattern="x"))
                    pr = self.tool(event="PermissionRequest", env=env)
                    self.assertEqual(pr and pr[0], "deny" if kind == "tmux" else None)  # else the user is asked
                    out = self.hook("PreToolUse", {"session_id": "other", "tool_name": "Bash",
                                                   "tool_input": {"command": "ls"}}, env)
                    self.assertEqual(out, "")

    def test_the_users_own_verbs_are_asked_about_in_one_form_only(self):
        """The hook and `orch` as Claude runs them, from one process that looks like Claude."""
        it = queue.create(self.cfg, "permission", "s9", "demo-app", tool="Bash", input={"command": "git push origin x"},
                          category="floor", rule="floor:push")["id"]
        orch = HOOK.parent.parent / "bin" / "orch"
        master = self.cfg.state_dir / "master"
        master.mkdir()
        (self.t.root / "bin").mkdir()
        (self.t.root / "bin" / "orch").symlink_to(orch)
        fake = self.t.root / "bin" / "claude"  # runs each call's hook, and then the call if its number is in argv
        fake.write_text(f"""#!{sys.executable}
import json, subprocess, sys
for call in json.load(sys.stdin):
    data = {{"session_id": "s1", "hook_event_name": "PreToolUse", "permission_mode": "auto", "tool_name": "Bash",
            "cwd": call["cwd"], "tool_input": {{"command": call["command"]}}}}
    o = subprocess.run([{sys.executable!r}, {str(HOOK)!r}, "PreToolUse"], input=json.dumps(data), capture_output=True, text=True).stdout
    o = json.loads(o)["hookSpecificOutput"] if o else {{}}
    r = subprocess.run(call["command"], shell=True, capture_output=True, text=True) if call["run"] else None
    print(json.dumps([o.get("permissionDecision"), o.get("permissionDecisionReason"), r and r.returncode, r and r.stderr]))
""")
        fake.chmod(0o755)

        def claude(*calls, cwd=master):
            env = dict(os.environ, ORCH_CONFIG=str(self.t.path), PATH=f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
            r = subprocess.run([str(fake)], input=json.dumps([{"command": c, "run": run, "cwd": str(cwd)} for c, run in calls]),
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return [json.loads(line) for line in r.stdout.splitlines()]
        plain = f"orch user-decide {it} allow 'yes, go'"
        for wrapped in (f"env X=1 {plain}", f"{orch} user-decide {it} allow 'yes, go'", f"bash -c \"{plain}\"", f"{plain} >/dev/null",
                        f"orch $(echo user-decide) {it} allow 'yes, go'", f"cd /tmp && {plain}", f"{plain}; true", f"{plain}\n",
                        f"orch 'user-decide' {it} allow 'yes, go'", f'orch user-decide {it} allow "$HOME"', f"orch user-decide {it} allow ~",
                        f"orch user-decide {it} allow {{a,b}}", f"orch user-decide {it} allow *", f"orch user-decide {it} allow # x"):
            with self.subTest(wrapped):
                asked, other = claude((plain, False), (wrapped, True))  # declined, then tried in another way
                self.assertEqual(asked[0], "ask")
                self.assertIsNone(other[0])
                self.assertIn("the user hasn't been asked: run it alone", other[3])
        self.assertEqual(queue.get(self.cfg, it)["status"], "pending")
        for cwd in (master, self.proj):  # the master's folder is outside the workspace
            queue.revise(self.cfg, it, "again")
            rev = queue.get(self.cfg, it)["rev"]
            now = f"{plain} --version {rev}"
            (d, why, code, err), again = claude((now, True), ("ls", False), cwd=cwd)
            self.assertEqual((d, code), ("ask", 0), err)
            self.assertIn(f"Yes approves p1, in your name: allow 'yes, go' --version {rev}", why)
            self.assertIn("git push origin x", why)
            self.assertIsNone(again[0])
        self.manage()
        [(d, why, *_)] = claude((plain, False))
        self.assertIn("floor:orch-control", why)  # and no record: `orch` would refuse
        self.assertFalse(list((self.cfg.state_dir / "confirm").iterdir()))

    def test_an_error_in_that_check_holds_up_no_call(self):
        self.cfg.state_dir.mkdir(exist_ok=True)
        (self.cfg.state_dir / "confirm").write_text("")  # a file, not a folder
        fake = self.t.root / "claude"
        fake.symlink_to(shutil.which("sh"))
        for command in ("ls", "orch user-decide p1 allow"):
            r = subprocess.run([str(fake), "-c", '"$@"; exit $?', "sh", sys.executable, str(HOOK), "PreToolUse"], text=True,
                               input=self.call("s1", command=command), capture_output=True, env={**os.environ, "ORCH_CONFIG": str(self.t.path)})
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertIn("NotADirectoryError", (self.cfg.state_dir / "hook-errors.log").read_text())

    def test_a_stopped_session_that_runs_again_is_managed_from_its_first_call(self):
        config, path = self.t.path.read_text(), self.cfg.state_dir / "managed.json"
        env = {"HOME": str(self.t.root)}
        for kind in ("background", "tmux"):
            for registry in ("good", "damaged", "missing", "can't be opened", "no config"):
                for event in ("PreToolUse", "SessionStart"):
                    with self.subTest(kind, registry=registry, event=event):
                        shutil.rmtree(self.cfg.state_dir, ignore_errors=True)
                        self.manage()
                        with sessions.registry(self.cfg) as reg:
                            reg[0].update(kind=kind, tmux="orch-none")
                        self.hook("SessionStart", {}, env)
                        with sessions.registry(self.cfg) as reg:
                            reg[0]["status"] = "stopped"
                            sessions.release(self.cfg, reg[0])
                        self.hook("SessionEnd", {}, env)  # a late one doesn't bring it back
                        self.assertEqual(sessions.entries(self.cfg)[0]["status"], "stopped")
                        if registry == "damaged":
                            path.write_text("{broken")
                        elif registry != "good" and registry != "no config":
                            path.unlink()
                            path.mkdir() if registry != "missing" else None
                        elif registry == "no config":
                            self.t.path.write_text("[[[")
                        if event == "SessionStart" and registry != "no config":
                            self.assertIn("MANAGED", self.hook(event, {}, env))
                        self.assertEqual(self.tool(env=env, command="git push origin x")[0], "deny")
                        self.t.path.write_text(config)
        self.manage()
        with sessions.registry(self.cfg) as reg:
            reg[0]["status"] = "retired"
            sessions.release(self.cfg, reg[0])
        self.assertIsNone(self.tool(env=env, command="git push origin x"))

    def test_a_retired_session_keeps_its_mark_while_it_runs(self):
        self.manage()
        self.hook("SessionStart", {})
        with sessions.registry(self.cfg) as reg:
            reg[0].update(status="retired", releasing=True)
        self.assertIsNone(self.tool(command="git push origin x"))  # let go, as before
        self.assertIs(sessions.live_get(self.cfg, "s1")["managed"], True)
        with sessions.registry(self.cfg) as reg:
            reg[0].pop("releasing")
        self.tool(command="ls")
        self.assertIs(sessions.live_get(self.cfg, "s1")["managed"], False)

    def test_a_broken_config_with_the_default_state_folder(self):
        state = self.t.root / ".local" / "share" / "orchagent"
        with TempConfig(state_dir=str(state)) as t:
            sessions.register(t.cfg, "s1", "task", str(self.proj), "tmux")
            env = {"HOME": str(self.t.root), "ORCH_CONFIG": str(t.path)}
            self.hook("SessionStart", {}, env)
            self.assertEqual([p.name for p in t.root.iterdir() if p.name.startswith(".")], [])
            t.path.write_text("[[[")
            self.assertEqual(self.tool(env=env)[0], "deny")

    def test_a_registry_that_is_lost_holds_the_sessions_that_were_in_it(self):
        f = self.cfg.state_dir / "managed.json"
        for kind in ("background", "joined", "tmux"):
            for text in ("", '[{"key":"abc","sess', "\0" * 40, "{}", "null", None):
                with self.subTest(kind=kind, text=text):
                    f.unlink(missing_ok=True)
                    (self.cfg.state_dir / "live" / "s1.json").unlink(missing_ok=True)
                    sessions.register(self.cfg, "s1", "task", str(self.proj), kind)
                    f.unlink() if text is None else f.write_text(text)
                    self.assertEqual(self.tool(command="git push origin feat")[0], "ask" if kind == "joined" else "deny")
                    self.assertEqual(self.hook("PreToolUse", {"session_id": "other", "tool_name": "Bash",
                                                              "tool_input": {"command": "git push"}}), "")

    def test_a_damaged_registry_holds_the_sessions_in_it(self):
        self.manage()
        f = self.cfg.state_dir / "managed.json"
        for text in (f.read_text()[:-3], '[7, {"sessionId": "s1"}]'):
            f.write_text(text)
            self.assertIn(self.tool(command="git push")[0], ("ask", "deny"))  # its live state says it is managed
            live = self.cfg.state_dir / "live" / "s1.json"
            state = live.read_text()
            live.write_text("{}")
            self.assertIn(self.tool()[0], ("ask", "deny"))
            live.write_text(state)
            self.assertEqual(self.hook("PreToolUse", {"session_id": "other", "tool_name": "Bash",
                                                      "tool_input": {"command": "ls"}}), "")

    def raw(self, text, env=None, claude=False):
        """What PreToolUse answers to this input. `claude`: under a stand-in for the Claude that `orch _exec` became."""
        argv = [sys.executable, str(HOOK), "PreToolUse"]
        if claude:
            fake = self.t.root / "claude" / "versions" / "9.9.9"
            if not fake.exists():
                fake.parent.mkdir(parents=True)
                fake.symlink_to(shutil.which("sh"))
            argv = [str(fake), "-c", 'export ORCH_PROCESS="$$ $(cut -d" " -f22 /proc/$$/stat)"; "$@"; exit $?', "sh", *argv]
        r = subprocess.run(argv, input=text if isinstance(text, bytes) else text.encode(), capture_output=True, timeout=30,
                           env={**os.environ, "ORCH_CONFIG": str(self.t.path), "HOME": str(self.t.root), **(env or {})})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]

    def call(self, sid, tool="Bash", **inp):
        return json.dumps({"session_id": sid, "cwd": str(self.proj), "tool_name": tool, "tool_input": inp or {"command": "ls"}})

    def test_a_state_note_that_leads_nowhere(self):
        note = self.t.path.with_name(f".{self.t.path.name}.state")
        default = self.t.root / ".local" / "share" / "orchagent"
        with TempConfig(state_dir=str(default)) as t:
            sessions.register(t.cfg, "s1", "task", str(self.proj), "joined")
        self.t.path.write_text("[[[")
        for bad in (str(self.t.root / "elsewhere"), "", "relative", b"\xff", None):
            with self.subTest(bad=bad):
                if bad is None:
                    note.unlink()
                    note.mkdir()
                else:
                    note.write_bytes(bad if isinstance(bad, bytes) else bad.encode())
                self.assertEqual(self.raw(self.call("s1")), "deny")
                self.assertFalse(self.raw(self.call("other")))

    def test_a_note_that_cannot_be_written_is_logged(self):
        self.manage()
        self.t.path.with_name(f".{self.t.path.name}.state").mkdir()
        self.hook("SessionStart", {}, {"HOME": str(self.t.root)})
        self.assertIn("state", (self.cfg.state_dir / "hook-errors.log").read_text())

    def test_the_process_orch_exec_became_is_managed(self):
        """Also when no registry names it; not a session that was let go."""
        good = self.t.path.read_text()
        for config in ("[[[", good):
            self.t.path.write_text(config)
            self.assertEqual(self.raw(self.call("s1"), claude=True), "deny")
            self.assertFalse(self.raw(self.call("s1"), {"ORCH_PROCESS": "1 1"}))
            self.assertEqual(self.raw("{", claude=True), "deny")
            self.assertFalse(self.raw("{"))
        self.manage()
        with sessions.registry(self.cfg) as reg:
            reg[0]["status"] = "retired"
        self.assertFalse(self.raw(self.call("s1"), claude=True))
        self.assertFalse(self.raw("{" + self.call("s1")))

    def test_a_broken_config_still_guards_what_is_read(self):
        self.manage()
        self.hook("SessionStart", {}, {"HOME": str(self.t.root)})
        self.t.path.write_text("[[[")
        for path, held in ((".env", True), ("~/.ssh/id_rsa", True), ("key.pem", True), ("app.py", False)):
            for tool, inp in (("Read", {"file_path": path}), ("Grep", {"path": path, "pattern": "x"}),
                              ("Glob", {"path": path, "pattern": "*"})):
                inp = {k: os.path.join(self.proj, os.path.expanduser(v)) if "path" in k else v for k, v in inp.items()}
                with self.subTest(tool, path=path):
                    self.assertEqual(self.raw(self.call("s1", tool, **inp)) or None, "deny" if held else None)
                    self.assertFalse(self.raw(self.call("other", tool, **inp)))

    def test_deeply_nested_input_and_other_ids_in_it(self):
        self.manage()
        deep = '{"a":' * 200000
        held = ('{"session_id": "s1", "tool_input": ' + deep, '{"tool_input": {"session_id": "x"}, "session_id": "s1", "b": ' + deep,
                '{"session_id": "s1", "tool_input": {"session_id": "x"}, "b": ' + deep,
                '{"tool_input": {"command": "\\"session_id\\": \\"x\\""}, "session_id": "s1", "b": ' + deep, "[7", )
        for text in held[:-1]:
            self.assertIn(self.raw(text), ("ask", "deny"), text[:80])
        self.assertFalse(self.raw(held[-1]))
        self.assertFalse(self.raw('{"session_id": "other", "tool_input": {"command": "\\"session_id\\": \\"s1\\""}, "b": ' + deep))
        self.assertIn(self.raw('{"tool_input": {"session_id": "x"}, "session_id": "s1"}'), (b"", ""))  # valid: `null` tool
        self.assertFalse(self.raw("[1]"))

    def test_input_that_cannot_be_read(self):
        self.manage()
        for sid, held in (("s1", True), ("other", False)):
            r = subprocess.run([sys.executable, str(HOOK), "PreToolUse"], capture_output=True, timeout=30,
                               input=b'{"session_id": "%s", "tool_name": "Bash", "tool_input": {"command": "\xff' % sid.encode())
            self.assertEqual((r.returncode, bool(r.stdout)), (0, held))

    def test_a_lone_surrogate_is_gated_like_any_text(self):
        sessions.register(self.cfg, "s1", "task", str(self.proj), "tmux")
        sessions.master_heartbeat(self.cfg)
        d, why = self.tool(command="git push origin \ud800")
        self.assertEqual(d, "deny")
        self.assertIn("request p1", why)
        self.assertEqual(queue.get(self.cfg, "p1")["input"]["command"], "git push origin \ud800")
        self.assertFalse((self.cfg.state_dir / "hook-errors.log").exists())
        from orchagent import events
        w = events.Watcher(self.cfg, resume=True)
        w.first = False
        "\n".join(w.poll()).encode()

    def test_no_config_silent_exit0(self):
        out = self.hook("SessionStart", {}, env={"ORCH_CONFIG": str(self.t.root / "missing.toml"), "HOME": str(self.t.root)})
        self.assertEqual(out, "")
        (self.t.root / "bad.toml").write_text("[[[")
        out = self.hook("PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "x"}},
                        env={"ORCH_CONFIG": str(self.t.root / "bad.toml"), "HOME": str(self.t.root)})
        self.assertEqual(out, "")

    def test_garbage_stdin_exit0(self):
        r = subprocess.run([sys.executable, str(HOOK), "Stop"], input="not json", capture_output=True, text=True,
                           env=dict(os.environ, ORCH_CONFIG=str(self.t.path)))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_unmanaged_permission_request_prints_nothing(self):
        out = self.hook("PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": "touch x"}})
        self.assertEqual(out, "")
        out = self.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git push"}})
        self.assertEqual(out, "")
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "busy")

    def test_outside_workspace_writes_nothing(self):
        self.hook("SessionStart", {"cwd": "/"})
        self.assertEqual(sessions.live_get(self.cfg, "s1"), {})

    def test_managed_pre_tool_use_floor_denied(self):
        self.manage()
        sessions.master_heartbeat(self.cfg)
        out = json.loads(self.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git push"}}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_managed_pre_tool_use_floor_master_offline_asks(self):
        self.manage()
        out = json.loads(self.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "git push"}}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_idle_notification_not_needs_input(self):
        self.hook("Notification", {"notification_type": "idle_prompt", "message": "Claude is waiting for your input"})
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "idle")
        self.hook("Notification", {"notification_type": "permission_prompt", "message": "Claude needs your permission"})
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "needs_input")

    def test_stop_with_mail_blocks_with_prefix(self):
        self.manage()
        mailbox.post(self.cfg, "s1", "please rebase")
        out = json.loads(self.hook("Stop", {}))
        self.assertEqual(out["decision"], "block")
        self.assertTrue(out["reason"].startswith("orchAgent mailbox (not an error):"))
        self.assertIn("please rebase", out["reason"])
        self.assertEqual(self.hook("Stop", {}), "")
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "idle")

    def test_user_prompt_marks_answered_in_session(self):
        self.manage()
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?")
        self.hook("UserPromptSubmit", {"prompt": "go with B"})
        self.assertEqual(queue.get(self.cfg, q["id"])["status"], "answered_in_session")
        live = sessions.live_get(self.cfg, "s1")
        self.assertEqual(live["state"], "busy")
        self.assertTrue(live["lastPromptAt"])

    def test_orchagent_prompt_is_not_presence(self):
        self.manage()
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?")
        self.hook("UserPromptSubmit", {"prompt": "[orchAgent] Message from alice via orchAgent: hi"})
        self.assertEqual(queue.get(self.cfg, q["id"])["status"], "pending")
        self.assertFalse(sessions.live_get(self.cfg, "s1").get("lastPromptAt"))

    def test_injected_prompts_are_not_the_human(self):
        """Claude Code injects background-task completions, cross-session messages, monitor events and the like as
        prompts. They must not answer a pending question or count as the human being present."""
        self.manage()
        injected = [
            "<task-notification>\n<task-id>b0oa476e5</task-id>\n<status>completed</status>\n</task-notification>",
            '<cross-session-message from="x" from-name="y">hi</cross-session-message>',
            '  <agent-message from="a1">report</agent-message>',
            "<system-reminder>something</system-reminder>",
            "<webhook-payload>{}</webhook-payload>",
            "<monitor-event>APPROVAL p1</monitor-event>",
            "Another Claude session sent a message:\n<agent-message from=\"a\">x</agent-message>",
        ]
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?")
        for p in injected:
            self.hook("UserPromptSubmit", {"prompt": p})
            self.assertEqual(queue.get(self.cfg, q["id"])["status"], "pending", p)
            self.assertFalse(sessions.live_get(self.cfg, "s1").get("lastPromptAt"), p)

    def test_typed_slash_command_is_the_human(self):
        self.manage()
        q = queue.create(self.cfg, "question", "s1", "demo-app", question="A or B?")
        self.hook("UserPromptSubmit", {"prompt": "<command-name>/compact</command-name>"})
        self.assertEqual(queue.get(self.cfg, q["id"])["status"], "answered_in_session")

    def test_user_prompt_delivers_mail(self):
        self.manage()
        mailbox.post(self.cfg, "s1", "note this")
        out = json.loads(self.hook("UserPromptSubmit", {"prompt": "hello"}))
        self.assertIn("note this", out["hookSpecificOutput"]["additionalContext"])

    def test_session_start_injects_protocol_with_user_name(self):
        self.manage()
        out = json.loads(self.hook("SessionStart", {"source": "startup"}))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("alice", ctx)
        self.assertIn("orch ask", ctx)
        self.assertNotIn("{user_name}", ctx)
        self.assertEqual(self.hook("SessionStart", {"session_id": "other"}), "")

    def test_ask_user_question_mirrored(self):
        self.manage()
        self.hook("PostToolUse", {"tool_name": "AskUserQuestion",
                                  "tool_input": {"questions": [{"question": "Which DB?", "options": [
                                      {"label": "sqlite"}, {"label": "postgres"}]}]},
                                  "tool_response": {"answers": {"Which DB?": "sqlite"}}})
        items = queue.list(self.cfg)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "answered_in_session")
        self.assertEqual(items[0]["question"], "Which DB?")
        self.assertEqual(items[0]["options"], ["sqlite", "postgres"])
        self.assertIn("sqlite", items[0]["answer"])

    def test_post_tool_use_and_stop_sweep_dead_gates(self):
        self.manage()
        dead = subprocess.Popen(["true"])
        dead.wait()
        a = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "a"},
                         category="judge", rule="judge", gatePid=dead.pid)
        self.hook("PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "a"}, "tool_response": {}})
        self.assertEqual(queue.get(self.cfg, a["id"])["status"], "answered_locally")
        b = queue.create(self.cfg, "permission", "s1", "demo-app", tool="Bash", input={"command": "b"},
                         category="judge", rule="judge", gatePid=dead.pid)
        self.hook("Stop", {})
        self.assertEqual(queue.get(self.cfg, b["id"])["status"], "answered_locally")

    def test_session_end(self):
        self.hook("SessionEnd", {"reason": "exit"})
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "ended")


class MasterReminderTest(unittest.TestCase):
    """The master is reminded, with each prompt of the user's, that sessions do the work."""
    setUp, tearDown, hook, manage = HookTest.setUp, HookTest.tearDown, HookTest.hook, HookTest.manage

    def prompt(self, text="add a dark mode", **kw):
        return self.hook("UserPromptSubmit", {"prompt": text}, **kw)

    def master(self, **fields):
        sessions.master_heartbeat(self.cfg, {"title": "m", "sessionId": "s1", **fields})

    def test_master_is_reminded(self):
        self.master()
        text = json.loads(self.prompt())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("new one", text)
        self.assertIn("only when the user asks you to do it yourself", text)
        self.assertLessEqual(len(text.split()), 60)
        self.assertNotIn("\n", text)
        self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "busy")

    def test_also_outside_the_workspace(self):
        self.master()
        out = self.hook("UserPromptSubmit", {"prompt": "hi", "cwd": "/"})
        self.assertIn("additionalContext", out)

    def test_not_on_automatic_prompts(self):
        self.master()
        for text in ("APPROVAL p42 demo-app Bash: ls (judge)", "WATCH_ERROR x", "CODE_UNCHECKED task (demo-app): x", "[orchAgent] You have a message.",
                     "<task-notification>\nDONE x\n</task-notification>", "Another Claude session sent a message"):
            with self.subTest(text):
                self.assertEqual(self.prompt(text), "")
        self.assertEqual(self.prompt(env={"ORCH_HEADLESS": "1"}), "")

    def test_not_for_other_or_managed_sessions(self):
        self.master(sessionId="another")
        self.assertEqual(self.prompt(), "")
        self.master()
        self.manage()
        self.assertEqual(self.prompt(), "")

    def test_not_once_the_follower_is_gone(self):
        self.master()
        with store.locked(self.cfg.state_dir / "master.json", {}) as d:
            d["heartbeatEpoch"] -= 1000
        self.assertEqual(self.prompt(), "")

    def test_damaged_master_file(self):
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        for text in ("{", "[]"):
            (self.cfg.state_dir / "master.json").write_text(text)
            self.assertEqual(self.prompt(), "")
            self.assertEqual(sessions.live_get(self.cfg, "s1")["state"], "busy")


class IsMasterTest(unittest.TestCase):
    def test_the_same_process_after_clear(self):
        with TempConfig() as t:
            me = {"sessionId": "old", "claudePid": os.getpid(), "claudeStarted": sessions.process_started(os.getpid())}
            sessions.master_heartbeat(t.cfg, me)
            for pid, expected in ((os.getpid(), True), (os.getppid(), False), (None, False)):
                with mock.patch.object(sessions, "claude_ancestor_pid", return_value=pid):
                    self.assertEqual(sessions.is_master(t.cfg, "new"), expected)
            self.assertTrue(sessions.is_master(t.cfg, "old"))
            sessions.master_heartbeat(t.cfg, {**me, "claudeStarted": 1})  # the pid was used again
            with mock.patch.object(sessions, "claude_ancestor_pid", return_value=os.getpid()):
                self.assertFalse(sessions.is_master(t.cfg, "new"))


if __name__ == "__main__":
    unittest.main()
