"""When the user is needed: a Kitty tab and one notification, or the status bar of a session they are attached to.
Kitty, notify-send and tmux are fakes, and the time is given: nothing is opened, sent or waited for."""
import json
import os
import random
import stat
import string
import threading
import time
import unittest
import warnings
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from tests.test_tmux_sessions import FakeTime, FakeTmux
from orchagent import attention, events, kitty, launcher, mailbox, queue, sessions, store, tmux_sessions, tmuxctl

SOCKET = "unix:@kitty-1"
AWS = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # the example key of its documentation


class Base(unittest.TestCase):
    config = {}

    def setUp(self):
        t = TempConfig(**self.config)
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.cfg = self.t.cfg
        self.tmux = FakeTmux()
        self.tmux.clients = set()  # names of the attached sessions
        self.tmux.focused = set()  # and of those the user looks at
        self.tmux.presence = lambda name: tmuxctl.Presence(name in self.tmux.clients, name in self.tmux.focused, 0,
                                                              self.tmux.popup, self.tmux.known)
        self.statuses = []
        self.tmux.set_status = lambda name, text: self.statuses.append((name, text))
        self.clock = FakeTime()
        self.now = self.clock.now
        self.tabs, self.sent = [], []
        self.tab_works = self.notify_works = True
        for p in (mock.patch.object(tmux_sessions, "tmuxctl", self.tmux),
                  mock.patch.object(attention, "tmuxctl", self.tmux),
                  mock.patch.object(launcher, "tmuxctl", self.tmux),
                  mock.patch.object(tmux_sessions, "time", self.clock),
                  mock.patch.object(attention.kitty, "open_tab", side_effect=self.open_tab),
                  mock.patch.object(attention, "notify", side_effect=self.notify)):
            p.start()
            self.addCleanup(p.stop)
        self.add("k1")
        self.master(True)

    def open_tab(self, cfg, entry):
        self.tabs.append(entry["key"])
        return self.tab_works

    def notify(self, title, body):
        self.sent.append((title, body))
        return self.notify_works

    def look(self, *names):
        """The user looks at these sessions; the ones they looked at before stay attached."""
        self.tmux.focused = set(names)
        self.tmux.clients |= set(names)

    def add(self, key, project="demo-app", kind="tmux", **fields):
        e = {"key": key, "sessionId": f"sid-{key}", "name": f"job {key}", "project": project, "kind": kind,
             "status": "active", "createdAt": store.now(), **fields}
        if kind == "tmux":
            e["tmux"] = f"orch-{key}"
        with sessions.registry(self.cfg) as reg:
            reg.append(e)

    def change(self, key="k1", **fields):
        with sessions.registry(self.cfg) as reg:
            next(x for x in reg if x["key"] == key).update(fields)

    def master(self, alive):
        if alive:
            sessions.master_heartbeat(self.cfg)
            with store.locked(self.cfg.state_dir / "master.json", {}) as d:
                d["heartbeatEpoch"] = self.now + 1e6  # alive for the whole test
        else:
            (self.cfg.state_dir / "master.json").unlink(missing_ok=True)

    def item(self, key="k1", category="judge", command="make deploy", **fields):
        rule = "floor:push" if category == "floor" else "judge"
        it = queue.create(self.cfg, "permission", f"sid-{key}", "demo-app", tool="Bash", input={"command": command},
                          category=category, rule=rule, **fields)
        if category == "floor":
            queue.escalate(self.cfg, it["id"], "floor: floor:push")
        return it["id"]

    def ask(self, text, key="k1"):
        return queue.create(self.cfg, "question", f"sid-{key}", "demo-app", question=text)["id"]

    def escalate(self, item_id):
        with mock.patch.object(events, "held", return_value=True), mock.patch.dict(os.environ, {"ORCH_NOTIFY_SEND": "true"}):
            code, out, err = run_cli("decide", item_id, "escalate", "targets main", sid=None)
        self.assertEqual(code, 0, err)
        return out

    def report(self, kind, text, key="k1"):
        with store.locked(self.cfg.state_dir / "live" / f"sid-{key}.json", {}) as d:
            d.setdefault("reports", []).append({"ts": store.now(), "kind": kind, "text": text})

    def step(self, after=0):
        attention.step(self.cfg, self.now + after)

    def due(self, after=0):
        return [key for key, _, _ in attention.due(self.cfg, self.now + after)]

    def saved(self):
        return json.loads((self.cfg.state_dir / "attention.json").read_text())


class PausedAndAsleepTest(Base):
    def test_the_pause_the_user_asked_for_is_not_news(self):
        mailbox.post(self.cfg, "sid-k1", "pause", kind="pause_report")
        mailbox.take(self.cfg, "sid-k1")
        self.report("blocked", "Paused: phase 2 is half done")
        self.assertEqual(self.due(), [])
        self.report("blocked", "the database is gone")
        self.assertEqual(len(self.due()), 1)
        mailbox.post(self.cfg, "sid-k1", "go on")
        mailbox.take(self.cfg, "sid-k1")
        self.report("blocked", "Paused: I need a key")
        self.assertEqual(len(self.due()), 1)

    def test_a_suspend_does_not_make_the_master_offline(self):
        self.item()
        with mock.patch.object(sessions, "_asleep", return_value=100.0):
            sessions.master_heartbeat(self.cfg)
        slept = 8 * 3600
        with mock.patch.object(sessions, "_asleep", return_value=100.0 + slept):
            self.assertEqual(self.due(slept + 1), [])
            self.assertEqual(len(self.due(slept + 1e4)), 1)  # it doesn't come back either
        with mock.patch.object(sessions, "_asleep", return_value=0.0):  # the computer was restarted
            self.assertEqual(len(self.due(slept)), 1)


class DueTest(Base):
    def test_master_escalation_is_due(self):
        for item in (self.item(), self.ask("Which DB?"), self.item(category="floor", command="git push")):
            self.assertNotIn(item, self.due())
            self.escalate(item)
            self.assertEqual(queue.get(self.cfg, item)["escalation"]["by"], "master")
            self.assertIn(item, self.due())

    def test_floor_waits_60s(self):
        p = self.item(category="floor")
        self.assertEqual(queue.get(self.cfg, p)["escalation"]["by"], "gate")
        created = store.parse_ts(queue.get(self.cfg, p)["createdAt"]) - self.now
        self.assertEqual(self.due(created + 59), [])
        self.assertEqual(self.due(created + 60), [p])
        self.master(False)
        self.assertEqual(self.due(created), [p])

    def test_floor_decided_in_time_is_silent(self):
        p = self.item(category="floor")
        self.step(30)
        queue.decide(self.cfg, p, "deny", "once", "master", "use a branch")
        self.step(61)
        self.assertEqual((self.tabs, self.sent, self.statuses), ([], [], []))

    def test_judge_item_with_master_alive_is_silent(self):
        self.item()
        self.ask("Which DB?")
        self.step(3000)
        self.assertEqual((self.tabs, self.sent, self.statuses), ([], [], []))

    def test_judge_item_with_master_offline_is_due(self):
        p, q = self.item(), self.ask("Which DB?")
        self.master(False)
        self.assertEqual(self.due(), [p, q])

    def test_not_while_the_offline_judge_is_deciding(self):
        self.master(False)
        p = self.item(gatePid=os.getpid(), gateEarly=True)
        self.assertEqual(self.due(), [])
        queue._update(self.cfg, p, lambda it: it.pop("gatePid"))
        self.assertEqual(self.due(), [p])

    def test_blocked_report_is_due(self):
        self.report("blocked", "need the API key")
        (key, entry, text), = attention.due(self.cfg, self.now)
        self.assertEqual((entry["key"], text), ("k1", "blocked: need the API key"))
        self.step()
        self.step(2)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.report("blocked", "need the other key")
        self.step(100)
        self.assertEqual((self.tabs, len(self.sent)), (["k1", "k1"], 2))

    def test_the_trust_question_is_due(self):
        self.change(trustAsked=self.now)
        (_, entry, text), = attention.due(self.cfg, self.now)
        self.assertEqual(entry["key"], "k1")
        self.assertIn("trust its folder", text)
        self.step()
        self.step(5)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.change(trustAsked=None)
        self.assertEqual(self.due(), [])

    def test_no_longer_blocked(self):
        self.report("blocked", "need a key")
        self.report("status", "going on without it")
        self.assertEqual(self.due(), [])
        self.report("blocked", "need a key")
        sessions.live_update(self.cfg, "sid-k1", turnStartedAt=store.now())  # it got a message
        self.assertEqual(self.due(), [])

    def test_sessions_no_longer_managed(self):
        self.master(False)
        p = self.item()
        self.report("blocked", "x")
        self.change(status="retired")
        self.assertEqual(self.due(), [])
        self.escalate(p)  # the master wants an answer all the same
        self.step()
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))

    def test_item_of_an_unknown_session(self):
        self.escalate(self.item("gone"))
        self.step()
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))

    def test_item_under_an_earlier_id(self):
        p = self.item()
        self.change(sessionId="sid-new", previousIds=["sid-k1"])
        self.escalate(p)
        self.step()
        self.assertEqual(self.tabs, ["k1"])


class MailTest(Base):
    def setUp(self):
        super().setUp()
        mailbox.post(self.cfg, "sid-k1", "hello")
        sessions.live_update(self.cfg, "sid-k1", state="idle")
        self.tmux.ready = False

    def test_mail_behind_a_dialog_is_due_after_5_minutes(self):
        self.step(299)
        self.assertEqual(self.sent, [])
        self.step(302)
        mailbox.post(self.cfg, "sid-k1", "more")
        self.step(304)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.assertIn("1 message waiting", self.sent[0][1])

    def test_not_when_it_can_be_delivered_or_is_being_read(self):
        for change in ({"known": False}, {"ready": True}, {"busy": True}, {"alive": False},
                       {"clients": {"orch-k1"}, "focused": {"orch-k1"}}):
            with self.subTest(change), mock.patch.multiple(self.tmux, **change):
                self.assertEqual(self.due(400), [])
        with mock.patch.multiple(self.tmux, ready=True, popup=True):  # a request screen left open is in the way too
            self.assertEqual(len(self.due(400)), 1)
        self.change(wokenAt=self.now + 390)  # the line was typed a moment ago
        self.assertEqual(self.due(400), [])
        self.assertEqual(len(self.due(460)), 1)

    def test_mail_in_a_background_tab_does_not_wait_silently(self):
        self.look("orch-k1")
        self.step(400)
        self.assertEqual(self.sent, [])
        self.look()
        self.step(402)
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))


class BringTest(Base):
    def test_once_per_item(self):
        self.escalate(self.item())
        self.step()
        self.step(2)
        code = ("import sys; from unittest import mock; from orchagent import attention, config\n"
                "with mock.patch.object(attention, 'notify') as n, mock.patch.object(attention.kitty, 'open_tab') as t:\n"
                "    attention.step(config.load(), float(sys.argv[1]))\n"
                "print(n.call_count, t.call_count)")
        import subprocess
        import sys
        import tests
        r = subprocess.run([sys.executable, "-c", code, str(self.now + 20)], capture_output=True, text=True,
                           env=dict(os.environ, PYTHONPATH=str(tests.LIB)), timeout=20)
        self.assertEqual(r.stdout.strip(), "0 0", r.stderr)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))

    def test_detached_opens_tab_and_notifies(self):
        p = self.item(category="floor")
        self.step(61)
        self.assertEqual((self.tabs, self.statuses), (["k1"], []))
        self.assertEqual(self.sent, [("demo-app needs you", f"{p}: Bash needs your approval (floor:push)")])

    def test_attached_sets_status_only(self):
        self.look("orch-k1")
        p = self.item()
        self.escalate(p)
        self.step()
        self.step(2)
        self.assertEqual(self.statuses, [("orch-k1", f"{p} needs you: F8")])
        self.assertEqual((self.tabs, self.sent), ([], []))

    def test_a_request_opens_on_top_of_a_tab_in_the_background(self):
        self.tmux.clients.add("orch-k1")
        self.escalate(self.ask("red or blue?"))
        self.step()
        self.step(5)
        self.assertEqual([(a[1], a[2][-1]) for a in self.tmux.did("popup")], [("orch-k1", "request")])  # once
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))
        self.report("blocked", "need a key")  # nothing to answer in a request screen
        self.step(100)
        self.assertEqual((len(self.tmux.did("popup")), len(self.sent)), (1, 2))

    def test_no_popup_where_one_is_open_or_the_user_looks(self):
        self.tmux.clients.add("orch-k1")
        self.tmux.popup = True
        self.escalate(self.ask("red or blue?"))
        self.step()
        self.tmux.popup = False
        self.look("orch-k1")
        self.escalate(self.ask("one or two?"))
        self.step(10)
        self.tmux.focused = set()
        for later in (20, 200):  # they saw it in the status bar and left: a notification, nothing on top
            self.step(later)
        self.assertEqual((self.tmux.did("popup"), len(self.sent)), ([], 2))

    def test_status_after_the_tab_is_attached_and_for_several(self):
        p = self.item()
        self.escalate(p)
        self.step()
        self.look("orch-k1")
        self.step(2)
        self.report("blocked", "no key")
        self.escalate(self.ask("Which DB?"))
        self.step(4)
        self.step(6)
        self.assertEqual([s for _, s in self.statuses], [f"{p} needs you: F8", "2 requests need you: F8"])
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))

    def test_a_background_tab_gets_the_status_and_a_notification(self):
        self.tmux.clients.add("orch-k1")
        p = self.item()
        self.escalate(p)
        self.step()
        self.step(70)
        self.assertEqual(self.statuses, [("orch-k1", f"{p} needs you: F8")])
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))

    def test_unknown_presence_still_notifies(self):
        self.tmux.clients.add("orch-k1")
        self.tmux.known = False
        self.escalate(self.item())
        self.step()
        self.step(20)
        self.assertEqual((self.tabs, len(self.sent)), ([], 1))

    def test_a_failed_notification_for_something_seen_opens_no_tab_later(self):
        self.notify_works = False
        self.look("orch-k1")
        self.escalate(self.item())
        self.step()
        self.look()
        self.tmux.clients.clear()
        for t in (2, 62, 92, 212):
            self.step(t)
        self.assertEqual((self.tabs, len(self.sent)), ([], 3))
        self.notify_works = True
        self.step(812)
        self.assertEqual((self.saved()["seen"], self.saved()["failed"], self.tabs), ({}, {}, []))

    def test_seen_but_left_open(self):
        for stays_attached in (True, False):
            with self.subTest(stays_attached):
                self.sent.clear()
                self.look("orch-k1")
                p = self.item(command=f"x {stays_attached}")
                self.escalate(p)
                self.step()
                self.look()
                if not stays_attached:
                    self.tmux.clients.clear()
                self.step(100)     # the focus is found gone
                self.step(159)
                self.assertEqual(self.sent, [])
                self.look("orch-k1")
                self.step(165)     # back for a moment: the minute starts again
                self.look()
                self.step(170)
                self.step(229)
                self.assertEqual(self.sent, [])
                self.step(230)
                self.step(400)
                self.assertEqual((self.tabs, len(self.sent)), ([], 1))
                queue.decide(self.cfg, p, "deny", "once", "user", "no")

    def test_answered_while_seen(self):
        self.look("orch-k1")
        p = self.item()
        self.escalate(p)
        self.step()
        queue.decide(self.cfg, p, "deny", "once", "user", "no")
        self.look()
        self.step(2)
        self.step(100)
        self.assertEqual((self.tabs, self.sent), ([], []))

    def test_retries_when_neither_channel_worked(self):
        self.tab_works = self.notify_works = False
        p = self.item()
        self.escalate(p)
        at = []
        for t in range(0, 6000, 10):
            n = len(self.sent)
            self.step(t)
            at += [t] * (len(self.sent) - n)
        self.assertEqual(at, [0, 30, 150, 750, 2550, 4350])
        self.notify_works = True
        self.step(6150)
        for t in (6200, 9000, 99000):
            self.step(t)
        self.assertEqual(len(self.sent), 7)

    def test_no_retry_once_it_is_closed_or_a_tab_opened(self):
        self.notify_works = False
        self.escalate(self.item())  # its tab opens
        self.add("k2", kind="desktop")
        p = self.item("k2")
        self.escalate(p)
        self.step()
        queue.decide(self.cfg, p, "deny", "once", "user", "no")
        self.step(40)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        self.assertEqual(self.saved()["failed"], {})

    def test_no_retry_without_notify_send(self):
        self.tab_works, self.notify_works = False, None
        self.escalate(self.item())
        for t in (0, 40, 4000):
            self.step(t)
        self.assertEqual(len(self.sent), 1)

    def test_blocked_status(self):
        self.tmux.clients.add("orch-k1")
        self.report("blocked", "no key")
        self.step()
        self.assertEqual(self.statuses[-1][1], "blocked: needs you")

    def test_status_clears(self):
        self.tmux.clients.add("orch-k1")
        for mail, shown in ((0, ""), (2, "2 messages waiting")):
            with self.subTest(mail):
                p = self.item(command=f"x{mail}")
                self.escalate(p)
                self.step()
                for _ in range(mail):
                    mailbox.post(self.cfg, "sid-k1", "hello")
                tmux_sessions.flush(self.cfg)  # the item's text stays while the number of messages changes
                self.step()
                self.assertEqual(self.statuses[-1][1], f"{p} needs you: F8")
                queue.decide(self.cfg, p, "deny", "once", "user", "no")
                tmux_sessions.flush(self.cfg)
                self.step()
                self.assertEqual(self.statuses[-1][1], shown)
                n = len(self.statuses)
                tmux_sessions.flush(self.cfg)
                self.step()
                self.assertEqual(len(self.statuses), n)
        mailbox.take(self.cfg, "sid-k1")
        tmux_sessions.flush(self.cfg)
        self.assertEqual(self.statuses[-1][1], "")

    def test_status_of_a_detached_session_is_not_left_wrong(self):
        self.tmux.clients.add("orch-k1")
        p = self.item()
        self.escalate(p)
        self.step()
        self.tmux.clients.clear()
        queue.decide(self.cfg, p, "deny", "once", "user", "no")
        self.step(4)
        self.assertEqual(self.statuses[-1][1], "")

    def test_tab_failure_still_notifies(self):
        self.tab_works = False
        self.escalate(self.item())
        self.step()
        self.escalate(self.item(command="another"))  # no tab is on its way, so it is tried again
        self.step(2)
        self.assertEqual((self.tabs, len(self.sent)), (["k1", "k1"], 2))

    def test_tab_error_still_notifies(self):
        with mock.patch.object(attention.kitty, "open_tab", side_effect=OSError("boom")):
            self.escalate(self.item())
            with self.assertLogs("orchagent.attention", "WARNING"):
                self.step()
            self.step(2)
        self.assertEqual(len(self.sent), 1)

    def test_non_tmux_session_only_notifies(self):
        for kind in ("background", "desktop", "joined"):
            self.add(kind, kind=kind)
            self.escalate(self.item(kind))
        self.step()
        self.assertEqual((self.tabs, self.statuses, len(self.sent)), ([], [], 1))

    def test_no_second_tab_while_the_first_is_attaching(self):
        self.escalate(self.item())
        self.step()
        self.escalate(self.item(command="two"))
        self.step(14)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 2))
        self.escalate(self.item(command="three"))
        self.step(16)
        self.assertEqual((self.tabs, len(self.sent)), (["k1", "k1"], 3))

    def test_several_for_one_session(self):
        a, b = self.item(), self.item(command="two")
        self.escalate(a)
        self.escalate(b)
        self.step()
        self.assertEqual(self.tabs, ["k1"])
        self.assertEqual(self.sent, [("demo-app needs you", f"2 things need you: {a}, {b}")])

    def test_several_sessions(self):
        self.add("k2", project="shop")
        self.add("k3")
        self.look("orch-k3")
        a, b, c = self.item(), self.item("k2"), self.item("k3")
        for p in (a, b, c):
            self.escalate(p)
        self.step()
        self.assertEqual(self.tabs, ["k1", "k2"])
        (title, body), = self.sent
        self.assertEqual(title, "2 sessions need you")
        self.assertEqual(body.split("\n"), [f"demo-app (job k1): {a}: Bash needs your approval (judge)",
                                            f"shop (job k2): {b}: Bash needs your approval (judge)"])
        self.assertEqual(self.statuses, [("orch-k3", f"{c} needs you: F8")])


class RebuiltTest(Base):
    def test_a_rebuilt_registry_is_told_once(self):
        (self.cfg.state_dir / "managed.json").write_text("[")
        sessions.live_update(self.cfg, "sid-k1", managed=True)
        sessions.register(self.cfg, "s9", "new", "/w", "joined")
        self.notify_works = False
        self.step()
        self.notify_works = True
        self.step()
        self.step()
        self.assertEqual(len(self.sent), 2)  # the first failed
        self.assertIn("damaged", self.sent[1][0])
        self.assertIn("1 session(s)", self.sent[1][1])


class StateFileTest(Base):
    def test_pruned(self):
        a, b, c = self.item(), self.item(command="two"), self.item(command="three")
        for p in (a, b, c):
            self.escalate(p)
        self.report("blocked", "x")
        self.step()
        self.assertEqual(len(self.saved()["announced"]), 4)
        queue.decide(self.cfg, a, "deny", "once", "user", "no")
        (self.cfg.state_dir / "queue" / f"{b}.json").unlink()
        self.report("status", "going on")
        self.step(2)
        kept = self.saved()["announced"]
        self.assertEqual((a in kept, b in kept, c in kept, len(kept)), (False, False, True, 2))
        self.step(8 * 86400)
        self.assertEqual(list(self.saved()["announced"]), [c])

    def test_an_open_item_is_not_forgotten_when_the_master_comes_back(self):
        self.master(False)
        self.item()
        self.step()
        self.master(True)
        self.step(2)
        self.master(False)
        self.step(4)
        self.assertEqual(len(self.sent), 1)

    def test_damaged_file(self):
        path = self.cfg.state_dir / "attention.json"
        for text in ("{", "[]", "{}", '{"announced": {}, "failed": {"p1": 3}}', '{"announced": 3}', '{"announced": {"p1": "x"}}', "\0"):
            with self.subTest(text):
                self.escalate(self.item(command="old " + text))
                self.sent.clear()
                path.write_text(text)
                new = self.item(command="new " + text)
                self.escalate(new)
                # everything up to here was announced before the last write, except `new`
                at = store.parse_ts(queue.get(self.cfg, new)["escalation"]["at"])
                os.utime(path, (at - 0.0005, at - 0.0005))
                self.step()
                self.assertEqual([body.split(":")[0] for _, body in self.sent], [new])
                self.step(2)
                self.assertEqual(len(self.sent), 1)

    def test_damaged_file_and_an_old_item_that_waited_for_the_master(self):
        path = self.cfg.state_dir / "attention.json"
        p = self.item()
        path.write_text("{")
        created = store.parse_ts(queue.get(self.cfg, p)["createdAt"])
        os.utime(path, (created + 500, created + 500))
        sessions.master_heartbeat(self.cfg)
        with store.locked(self.cfg.state_dir / "master.json", {}) as d:
            d["heartbeatEpoch"] = created + 450  # offline 120 s later: after the last write
        self.step(500)
        self.assertEqual(self.sent, [])
        path.write_text("{")
        os.utime(path, (created + 500, created + 500))
        self.step(600)
        self.assertEqual(len(self.sent), 1)

    def test_nothing_is_sent_when_it_cannot_be_recorded(self):
        self.escalate(self.item())
        with mock.patch.object(attention.store, "write", side_effect=OSError("disk full")):
            for _ in range(3):
                with self.assertRaises(OSError):
                    self.step()
        self.assertEqual((self.tabs, self.sent), ([], []))
        self.step()
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))


class TextTest(Base):
    def body(self):
        (_, body), = self.sent
        return body

    def test_no_command_and_no_secret(self):
        p = self.item(command="curl -H 'X: hunter2' https://x")
        self.escalate(p)
        self.step()
        self.assertEqual(self.body(), f"{p}: Bash needs your approval (judge)")

    def test_secrets_in_a_question_are_masked(self):
        for secret in ("ghp_a1B2c3D4e5F6g7H8i9J0k1L2", "password=hunter2", "API key: hunter2", "token is hunter2",
                       "https://bob:hunter2@host/x", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "Bearer hunter2",
                       "AKIAIOSFODNN7EXAMPLE", "DB_PASSWORD='hunter2 x'", "password: Secret-hunter2", "password = Password:hunter2",
                       "token: token-hunter2", "password: token hunter2", "secret: token: hunter2", '"password": "hunter2"',
                       "password: bearer hunter2", "3f786850e387550fdab836ed7e6dc881de23001b",
                       "550e8400-e29b-41d4-a716-446655440000", "aB3-xY9_kL2-pQ7rT", "x/aB3xY9kL2pQ7/y",
                       f"NAME={AWS}", f"key={AWS}", f"--key={AWS}", f"{AWS}.", f"{AWS}, or not", "qWeRtYuIoPaSdFgHjK7l",
                       "q83vEjRWeJCrzeSNFZkA==", "dQw4WgXcQabcdefghijk", "abcdefgh3jklmnopqrst"):
            with self.subTest(secret):
                self.ask(f"Use {secret} for it?")
                self.master(False)
                text = attention.due(self.cfg, self.now)[-1][2]
                self.assertNotIn("hunter2", text)
                self.assertNotIn(secret, text)
                self.assertNotIn(AWS, text)
                self.assertIn("***", text)

    def test_random_keys_are_masked(self):
        rng = random.Random(1)
        for chars, length, most in (("+/", 20, 5), ("+/", 32, 1.5), ("+/", 40, 0.5), ("-_", 20, 5), ("", 20, 5)):
            keys = ["".join(rng.choices(string.ascii_letters + string.digits + chars, k=length)) for _ in range(2000)]
            for text in ("Use %s now", "Use %s.", "key=%s"):
                shown = sum(k in attention._said(text % k) for k in keys) / 20
                self.assertLessEqual(shown, most, (chars, length, text))

    def test_a_huge_text_costs_nothing(self):
        for text in ("token" * 8_000, "password" * 5_000, "secret-" * 6_000, "token: " * 6_000, "token=token " * 4_000,
                     "a" * 300_000, "a1" * 150_000, "token " * 50_000, "://" * 100_000, "- " * 150_000):
            began = time.monotonic()
            attention._said(text)
            self.assertLess(time.monotonic() - began, 0.2, text[:10])

    def test_a_secret_across_the_cut_is_not_half_shown(self):
        for secret in ("password=hunter2hunter2", "ghp_a1B2c3D4e5F6g7H8i9J0k1L2", "token is 'hunter2 and more'"):
            for before in range(70, 330):
                for filler in ("x", "password=y ", " "):
                    text = (filler * before)[:before] + " " + secret + " end"
                    shown = attention._said(text)
                    self.assertNotIn("hunt", shown)
                    self.assertNotIn("ghp_", shown)

    def test_ordinary_words_are_not_masked(self):
        for text in ("src/checkout/components/PaymentButton2.tsx", "database/migrations/2026_12_22_101500_create_x.php",
                     "tests/e2e/checkout.spec.ts", "resources/js/i18n/en.json", "public/images/hero-1920x1080.png",
                     "app/Http/Controllers/Api/V2Controller.php", "kubernetes/v1beta1/deployment.yaml",
                     "tests/e2e/login-v2-e2e.spec.ts", "backup-20261222T101500Z.sql", "fix/i18n-e2e-tests",
                     "src/components/Base64EncoderV2Test.php", "docs/README-for-Laravel13.md",
                     "app/Http/Controllers/Api/V2/ReportV2Controllers.php", "k8s/overlays/prod/deployment-v1beta1.yaml",
                     "feature/2026-fix-checkout-flow", "docs/specs/2026-12-22-tmux-kitty-sessions-design.md"):
            self.assertEqual(attention._said(f"Delete {text}?"), f"Delete {text}?")

    def test_a_question_keeps_its_typography(self):
        self.escalate(self.ask("Use \u201cmain\u201d \u2014 or a branch? <b>"))
        self.step()
        self.assertTrue(self.body().endswith("Use \u201cmain\u201d \u2014 or a branch? <b>"))

    def test_a_value_that_begins_with_a_keyword_is_masked(self):
        for text in ("password: Secret123!", "password = Password123!", "token: token-abc1", "secret=token123",
                     "password: token abc123", "token: secret: abc123"):
            self.assertEqual(attention._said(text), "***")

    def test_session_text_is_cleaned_and_cut(self):
        self.escalate(self.ask("a\x1b[31m\nb\u202e " + "c" * 500))
        self.step()
        self.assertIn("a\\x1b[31m\\nb\\u202e ccc", self.body())
        self.assertLess(len(self.body()), 130)
        self.assertTrue(self.body().endswith("\u2026"))


class NotifyTest(unittest.TestCase):
    def send(self, title, body):
        with mock.patch.dict(os.environ, {"ORCH_NOTIFY_SEND": "notify-send"}), \
                mock.patch.object(attention.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertIs(attention.notify(title, body), True)
        (argv,), kw = run.call_args
        self.assertFalse(kw.get("shell"))
        self.assertLessEqual(kw["timeout"], 5)
        return argv

    def test_arguments(self):
        self.assertEqual(self.send("demo-app needs you", "p1: x"),
                         ["notify-send", "--app-name=orchAgent", "--", "demo-app needs you", "p1: x"])
        argv = self.send("--icon=x", "-u critical")
        self.assertEqual(argv[-3:], ["--", "--icon=x", "-u critical"])

    def test_markup(self):
        title, body = self.send("<b>a&b</b>", "<a href='x'>&amp;\n")[-2:]
        self.assertNotRegex(title, "[<>&]")
        self.assertEqual(body, "&lt;a href='x'&gt;&amp;amp;\n")

    def test_backslashes_stay_text(self):
        # notify-send turns \074 in the body, but not in the title, into "<"
        self.assertEqual(self.send(r"\074b", r"\074b\076 \x1b")[-2:], [r"\074b", r"\\074b\\076 \\x1b"])

    def test_failure_is_survived(self):
        import subprocess
        failed = subprocess.CompletedProcess([], 1)
        for result, expected in ((FileNotFoundError("notify-send"), None), (OSError("x"), False), (failed, False),
                                 (subprocess.TimeoutExpired("notify-send", 5), False)):
            with mock.patch.object(attention.subprocess, "run", side_effect=[result]), \
                    self.assertLogs("orchagent.attention", "WARNING"):
                self.assertIs(attention.notify("t", "b"), expected)


class KittyTest(unittest.TestCase):
    config = {}

    def setUp(self):
        t = TempConfig(**self.config)
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.cfg = self.t.cfg
        self.bin = self.t.root / "bin"
        self.bin.mkdir()
        self.kitty = self.bin / "kitty"
        self.kitty.write_text("#!/bin/sh\n")
        self.kitty.chmod(0o755)
        self.entry = {"key": "k1", "name": "fix login", "kind": "tmux", "tmux": "orch-k1"}
        self.path = self.cfg.state_dir / "kitty.json"

    def record(self, socket=SOCKET):
        with mock.patch.dict(os.environ, {"KITTY_LISTEN_ON": socket, "PATH": str(self.bin)}):
            kitty.record_socket(self.cfg)

    def open(self, code=0, **entry):
        with mock.patch.object(kitty.subprocess, "run") as run:
            run.return_value.returncode = code
            self.opened = kitty.open_tab(self.cfg, {**self.entry, **entry})
        self.run_args = run.call_args
        return run.call_args.args[0] if run.called else None

    def test_record_socket(self):
        kitty.record_socket(self.cfg)
        self.assertFalse(self.path.exists())
        self.record()
        self.assertEqual(json.loads(self.path.read_text()), {"socket": SOCKET, "kitty": str(self.kitty)})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        kitty.record_socket(self.cfg)  # a master outside Kitty keeps the one that is known
        self.record("fd:5")            # only the process it was given to can use that
        self.assertEqual(json.loads(self.path.read_text())["socket"], SOCKET)
        self.record("unix:/run/user/1/k")
        self.assertEqual(json.loads(self.path.read_text())["socket"], "unix:/run/user/1/k")

    def test_open_tab_command(self):
        (self.cfg.state_dir / "current" / "bin").mkdir(parents=True)
        orch = self.cfg.state_dir / "current" / "bin" / "orch"
        orch.touch()
        self.record()
        argv = self.open()
        self.assertTrue(self.opened)
        self.assertEqual(argv, [str(self.kitty), "@", "--to", SOCKET, "launch", "--type=tab", "--keep-focus",
                                "--tab-title", "fix login", "--env", f"ORCH_CONFIG={self.t.path}",
                                "--env", f"ORCH_TMUX_SOCKET={os.environ['ORCH_TMUX_SOCKET']}",
                                str(orch), "attach", "k1", "--request"])
        self.assertFalse(self.run_args.kwargs.get("shell"))
        self.assertLessEqual(self.run_args.kwargs["timeout"], 5)

    def test_title_and_key(self):
        self.record()
        for name, title in (("--hold", "hold"), ("a\x1b]0;b", "a\\x1b]0;b"), ("-", "k1"), (None, "k1")):
            argv = self.open(name=name)
            self.assertEqual(argv[argv.index("--tab-title") + 1], title)
        for key in ("--hold", "a b", "", None, "../x"):
            self.assertIsNone(self.open(key=key))
            self.assertFalse(self.opened)

    def test_no_tab(self):
        self.assertIsNone(self.open())  # no socket known
        self.path.parent.mkdir(parents=True)
        for text in ("{", "[]", '{"socket": 3}', '{"socket": "--x"}'):
            self.path.write_text(text)
            self.assertIsNone(self.open())
            self.assertFalse(self.opened)
        self.record()
        self.open(code=1)  # that Kitty is closed
        self.assertFalse(self.opened)
        import subprocess
        for error in (OSError("x"), subprocess.TimeoutExpired("kitty", 5)):
            with mock.patch.object(kitty.subprocess, "run", side_effect=error):
                self.assertFalse(kitty.open_tab(self.cfg, self.entry))

    def test_open_tabs_off(self):
        self.record()
        self.cfg = type(self.cfg)(**{**vars(self.cfg), "open_tabs": "off"})
        self.assertIsNone(self.open())
        self.assertFalse(self.opened)


class WatcherTest(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.finish)  # before the state folder goes

    def finish(self):
        for t in threading.enumerate():
            if t.name == "orch-attention":
                t.join(10)

    def watchd(self, polls, **patches):
        class Stop(BaseException):
            pass
        order = []

        def during(_):
            order.append("poll")
            if len([o for o in order if o == "poll"]) >= polls:
                raise Stop
            for t in threading.enumerate():
                if t.name == "orch-attention":
                    t.join(0.5)
        with mock.patch.object(events.time, "sleep", side_effect=during), mock.patch("builtins.print") as out, \
                mock.patch.multiple(tmux_sessions, flush=patches.get("flush", lambda c: order.append("flush")),
                                    note_ended=lambda c, n: order.append("note_ended"),
                                    close_idle=lambda c, n: order.append("close_idle")), \
                mock.patch.object(attention, "step", patches.get("step", lambda c, n: order.append("step"))), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with self.assertRaises(Stop):
                events.watchd(self.cfg)
        return order, [str(c.args[0]) for c in out.call_args_list]

    def stream(self):
        return (self.cfg.state_dir / events.STREAM).read_text()

    def test_order(self):
        order, _ = self.watchd(3)
        self.assertEqual(order[:4], ["flush", "note_ended", "step", "close_idle"])

    def test_step_error_does_not_stop_producer(self):
        def boom(cfg, now):
            boom.calls += 1
            self.item(command=f"after {boom.calls}")
            raise RuntimeError("boom")
        boom.calls = 0
        order, printed = self.watchd(3, step=boom)
        self.assertIn("after 1", self.stream())
        self.assertGreaterEqual(boom.calls, 2)
        self.assertIn("close_idle", order)
        self.assertTrue(any("boom" in line for line in printed), printed)

    def test_a_slow_flush_does_not_delay_events(self):
        release, started = threading.Event(), []
        self.addCleanup(release.set)  # before finish()

        def slow(cfg):
            started.append(1)
            release.wait(20)
        self.item(command="make it")
        began = time.monotonic()
        with mock.patch.object(threading.Thread, "join"):
            self.watchd(4, flush=slow)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(len(started), 1)  # no second one beside it
        self.assertIn("make it", self.stream())

    def test_watch_records_the_socket(self):
        class Stop(BaseException):
            pass
        with mock.patch.dict(os.environ, {"KITTY_LISTEN_ON": SOCKET, "ORCH_SESSION_ID": "the-master"}), \
                mock.patch.object(events.time, "sleep", side_effect=Stop), mock.patch("builtins.print"), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            with self.assertRaises(Stop):
                events.watch(self.cfg)
        self.assertEqual(store.read(self.cfg.state_dir / "kitty.json", {})["socket"], SOCKET)
        self.assertTrue(sessions.is_master(self.cfg, "the-master"))


class EscalateTest(Base):
    def blocked_auto(self):
        return self.item(status="blocked_auto")

    def test_blocked_auto_reaches_the_user_once(self):
        p = self.blocked_auto()
        self.step()
        self.assertEqual(self.sent, [])
        self.assertIn("is notifying", self.escalate(p))
        self.step()
        self.step(2)
        self.assertEqual((self.tabs, len(self.sent)), (["k1"], 1))
        code, _, err = run_cli("decide", p, "allow", "yes", sid=None, claude=False)
        self.assertEqual(code, 0, err)

    def test_the_master_gets_no_second_line_for_it(self):
        w = events.Watcher(self.cfg)
        w.poll()
        p = self.blocked_auto()
        self.assertEqual([l.split()[:2] for l in w.poll()], [["BLOCKED_AUTO", p]])
        self.escalate(p)
        self.assertEqual(w.poll(), [])
        self.assertEqual(events.Watcher(self.cfg, resume=True).poll(), [])

    def test_a_settled_item_is_refused(self):
        def refused(item, says):
            before = queue.get(self.cfg, item)
            code, out, err = run_cli("decide", item, "escalate", "x", sid=None)
            self.assertEqual((code, out), (1, ""))
            self.assertIn(says, err)
            self.assertEqual(queue.get(self.cfg, item), before)
        p = self.item()
        self.escalate(p)
        queue.decide(self.cfg, p, "deny", "once", "user", "no")
        refused(p, "already decided")
        q = self.ask("Which DB?")
        queue.answer(self.cfg, q, "sqlite", "master")
        refused(q, "already answered")
        p = self.item(command="two")
        queue.mark_prompted(self.cfg, p)
        refused(p, "already prompted")
        self.step()
        self.assertEqual((self.tabs, self.sent), ([], []))

    def test_the_gate_leaves_a_settled_item_alone(self):
        p = self.item()
        queue.decide(self.cfg, p, "deny", "once", "user", "no")
        before = queue.get(self.cfg, p)
        self.assertEqual(queue.escalate(self.cfg, p, "floor: x"), before)


class DecideTextTest(Base):
    def test_orchagent_notifies(self):
        out = self.escalate(self.item())
        self.assertIn("orchAgent is notifying alice", out)
        self.assertNotIn("Push", out)


class DecidePushTest(Base):
    config = {"push": True}

    def test_push(self):
        self.assertIn("Push one notification to alice", self.escalate(self.item()))


if __name__ == "__main__":
    unittest.main()
