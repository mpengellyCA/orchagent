import unittest

from tests.helpers import TempConfig
from orchagent import mailbox


class MailboxTest(unittest.TestCase):
    def setUp(self):
        self.t = TempConfig().__enter__()
        self.cfg = self.t.cfg

    def tearDown(self):
        self.t.__exit__()

    def test_post_take_pending(self):
        mailbox.post(self.cfg, "s1", "hello")
        self.assertEqual(len(mailbox.pending(self.cfg, "s1")), 1)
        got = mailbox.take(self.cfg, "s1")
        self.assertEqual([m["text"] for m in got], ["hello"])
        self.assertEqual(mailbox.pending(self.cfg, "s1"), [])
        self.assertEqual(mailbox.take(self.cfg, "s1"), [])
        self.assertEqual(mailbox.take(self.cfg, "never"), [])

    def test_format_headers(self):
        mailbox.post(self.cfg, "s1", "do X")
        mailbox.post(self.cfg, "s1", "stop", kind="pause_report")
        txt = mailbox.format(self.cfg, mailbox.take(self.cfg, "s1"))
        self.assertIn("[orchAgent] Message from alice via orchAgent", txt)
        self.assertIn("[orchAgent] PAUSE & REPORT", txt)
        self.assertNotIn("not an error", txt)

    def test_format_for_stop_prefix(self):
        mailbox.post(self.cfg, "s1", "do X")
        txt = mailbox.format(self.cfg, mailbox.take(self.cfg, "s1"), for_stop=True)
        self.assertTrue(txt.startswith("orchAgent mailbox (not an error):"))

    def test_notice_is_verbatim(self):
        mailbox.post(self.cfg, "s1", "[orchAgent] p1 approved (once): retry it", sender="master", kind="notice")
        txt = mailbox.format(self.cfg, mailbox.take(self.cfg, "s1"))
        self.assertEqual(txt.count("[orchAgent]"), 1)


if __name__ == "__main__":
    unittest.main()
