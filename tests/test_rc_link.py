"""The dashboard's managed cards. Retired sessions aren't among them, and "getting Remote Control link…" ends.

A background session's link was read by a thread of whatever process started it: a short `orch` command exits and
takes the thread with it, so the link was never stored and the spinner never ended. The watcher reads it now."""
import datetime as dt
import threading
import time
import unittest
import warnings
from unittest import mock

from tests.helpers import TempConfig
from tests.test_cli import run_cli
from orchagent import events, launcher, sessions, store

URL = "https://claude.ai/code/session_New123"
OLD = "https://claude.ai/code/session_Old999"


def iso(age):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age)).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        t = TempConfig()
        self.t = t.__enter__()
        self.addCleanup(t.__exit__)
        self.cfg = self.t.cfg
        self.proj = self.t.root / "Projects" / "demo-app"
        self.proj.mkdir()
        for p in (mock.patch.object(launcher, "agents", return_value=[]),
                  mock.patch.object(launcher, "is_trusted", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def add(self, key="bgkey", age=20, **fields):
        e = {"key": key, "id": f"{key}-id", "sessionId": f"s-{key}", "name": key, "kind": "background",
             "project": "demo-app", "cwd": str(self.proj), "status": "active", "rc": True, "rcUrl": None,
             "createdAt": iso(age), **fields}
        with sessions.registry(self.cfg) as reg:
            reg.append(e)

    def change(self, key="bgkey", **fields):
        with sessions.registry(self.cfg) as reg:
            next(x for x in reg if x["key"] == key).update(fields)

    def card(self, key="bgkey"):
        return next((e for e in launcher.overview(self.cfg) if e["key"] == key), None)


class RetiredTest(Base):
    def test_retired_sessions_are_not_shown_and_come_back_when_they_join_again(self):
        sessions.register(self.cfg, "sid-1", "fix login", str(self.proj), "joined")
        key = launcher.overview(self.cfg)[0]["key"]
        code, _, err = run_cli("retire", key, "finished", sid=None)
        self.assertEqual(code, 0, err)
        self.assertEqual(launcher.overview(self.cfg), [])
        self.assertEqual(launcher.find(self.cfg, key)["status"], "retired")  # still in the registry
        sessions.register(self.cfg, "sid-1", "fix login", str(self.proj), "joined")
        self.assertEqual([e["key"] for e in launcher.overview(self.cfg)], [key])

    def test_stopped_sessions_are_still_shown(self):
        self.add(status="stopped")
        self.assertIsNotNone(self.card())


class PendingTest(Base):
    def test_pending_for_three_minutes_after_the_start(self):
        for kind in ("background", "tmux"):
            with self.subTest(kind):
                self.add(kind, kind=kind, tmux="orch-x", age=20)
                with mock.patch.object(launcher.tmuxctl, "exists", return_value=True):
                    self.assertTrue(self.card(kind)["rcPending"])
                    self.change(kind, createdAt=iso(181))
                    self.assertFalse(self.card(kind)["rcPending"])

    def test_a_wake_or_reopen_starts_the_three_minutes_again(self):
        self.add(age=4000, wokenAt=time.time() - 20)
        self.add("tm", kind="tmux", tmux="orch-x", age=4000, openedAt=time.time() - 20)
        with mock.patch.object(launcher.tmuxctl, "exists", return_value=True):
            self.assertTrue(self.card()["rcPending"])
            self.assertTrue(self.card("tm")["rcPending"])
            # a line typed into a tmux session sets wokenAt, but starts no new process: no new link is coming
            self.change("tm", openedAt=None, wokenAt=time.time())
            self.assertFalse(self.card("tm")["rcPending"])

    def test_nothing_pending_without_remote_control_or_with_a_link_or_when_not_running(self):
        cases = {"off": {"rc": False}, "has": {"rcUrl": URL}, "stopped": {"status": "stopped"},
                 "joined": {"kind": "joined"}, "closed": {"kind": "tmux", "tmux": "orch-x"}}
        for key, fields in cases.items():
            self.add(key, **fields)
        with mock.patch.object(launcher.tmuxctl, "exists", return_value=False):
            for key in cases:
                with self.subTest(key):
                    self.assertFalse(self.card(key)["rcPending"])


class WatcherReadsTheLinkTest(Base):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.links = launcher.RcLinks(self.cfg, clock=lambda: self.now)
        self.logs = f"old: {OLD}\n/remote-control is active: {URL}\n"
        self.calls = []
        p = mock.patch.object(launcher, "run", side_effect=self.run_claude)
        p.start()
        self.addCleanup(p.stop)

    def run_claude(self, cfg, args, cwd=None, timeout=60):
        self.calls.append((args, timeout))
        return 0, self.logs

    def step(self):
        self.links.step()
        if self.links.thread:
            self.links.thread.join(10)

    def url(self, key="bgkey"):
        return launcher.find(self.cfg, key).get("rcUrl")

    def test_the_last_link_in_the_logs_is_stored(self):
        self.add()
        self.step()
        self.assertEqual(self.url(), URL)
        self.assertEqual([a for a, _ in self.calls], [["logs", "bgkey-id"]])
        self.assertLessEqual(self.calls[0][1], 10)

    def test_after_a_wake_two_looks_must_agree(self):
        self.add(wokenAt=time.time())
        for logs, stored in ((OLD, None), (URL, None), (URL, URL)):  # the first look saw the earlier start's
            self.logs = logs
            self.step()
            self.assertEqual(self.url(), stored)
            self.now += 10

    def test_the_clock_steps_back(self):
        self.add()
        self.logs = "starting…"
        self.step()
        self.now -= 100
        self.step()
        self.assertEqual(len(self.calls), 2)

    def test_a_failed_wake_clears_the_link(self):
        self.add(sessionId="s-1", rcUrl=OLD)
        with mock.patch.object(launcher, "resume_cwd", return_value=str(self.proj)), \
                mock.patch.object(launcher, "agent_state", return_value=None), \
                mock.patch.object(launcher, "_start_bg", side_effect=RuntimeError("no")):
            with self.assertRaises(RuntimeError):
                launcher._wake(self.cfg, "bgkey", launcher.find(self.cfg, "bgkey"), str(self.proj), None, "idle")
        self.assertIsNone(self.url())

    def test_at_most_one_call_every_ten_seconds(self):
        self.add()
        self.logs = "starting…"
        for seconds in (0, 2, 4, 4):
            self.now += seconds
            self.step()
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.url())

    def test_only_entries_that_wait_for_a_link(self):
        for key, fields in {"tm": {"kind": "tmux"}, "off": {"rc": False}, "has": {"rcUrl": OLD},
                            "stopped": {"status": "stopped"}, "retired": {"status": "retired"},
                            "late": {"age": 181}, "unstarted": {"id": None}}.items():
            self.add(key, **fields)
        self.step()
        self.assertEqual(self.calls, [])

    def test_a_link_read_from_before_a_wake_is_not_stored(self):
        for change in ({"id": "new-id"}, {"wokenAt": time.time()}):
            with self.subTest(change=change):
                key = next(iter(change))
                self.add(key)

                def woken_meanwhile(cfg, args, cwd=None, timeout=60):
                    self.change(key, **change)
                    return 0, OLD
                with mock.patch.object(launcher, "run", side_effect=woken_meanwhile):
                    self.step()
                self.assertIsNone(self.url(key))
                self.change(key, rc=False)

    def test_a_slow_or_failing_call_holds_up_nothing(self):
        self.add()
        release = threading.Event()

        def slow(cfg, args, cwd=None, timeout=60):
            self.calls.append((args, timeout))
            release.wait(10)
            raise OSError("claude is gone")
        with mock.patch.object(launcher, "run", side_effect=slow), \
                self.assertLogs("orchagent.launcher", "WARNING"):
            began = time.monotonic()
            self.links.step()
            self.now += 30
            self.links.step()  # the first is still running: no second one beside it
            self.assertLess(time.monotonic() - began, 5)
            release.set()
            self.links.thread.join(10)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.url())

    def test_the_watcher_calls_it_and_survives_its_errors(self):
        class Stop(BaseException):
            pass
        with mock.patch.object(launcher.RcLinks, "step", side_effect=[RuntimeError("boom"), None]) as step, \
                mock.patch.object(events.time, "sleep", side_effect=[None, Stop]), \
                mock.patch("builtins.print"), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)  # watchd's lock file: it normally never returns
            with self.assertRaises(Stop):
                events.watchd(self.cfg)
        self.assertEqual(step.call_count, 2)


class NoThreadTest(Base):
    """The thread that read the link outlived its caller: in the tests it ran a later test's fake `claude`."""

    def test_starting_and_waking_a_background_session_leave_no_thread(self):
        before = set(threading.enumerate())
        with mock.patch.object(launcher, "_start_bg", return_value=("bg1", "s-1")):
            e = launcher.launch_bg(self.cfg, "demo-app", "go", rc=True)
        sessions.live_update(self.cfg, "s-1", state="idle", turnStartedAt=store.now())
        with mock.patch.object(launcher, "resume_cwd", return_value=str(self.proj)), \
                mock.patch.object(launcher, "_start_bg", return_value=("bg2", "s-1")) as start:
            launcher.message(self.cfg, e["key"], "go on")
        start.assert_called_once()
        self.assertEqual(set(threading.enumerate()) - before, set())


if __name__ == "__main__":
    unittest.main()
