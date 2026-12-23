"""The dashboard's scripts must parse: a syntax error leaves the page blank (it still serves 200).
Found in the final review pass (2026-12-21): dfa90c8 left a `map` callback unclosed in app.js."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.helpers import TempConfig
from orchagent import queue, request_screen

WEB = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "server" / "web"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DashboardScriptTest(unittest.TestCase):
    def test_scripts_parse(self):
        for js in sorted(WEB.glob("*.js")):
            with self.subTest(js=js.name):
                r = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr[-800:])


class WhatIsApprovedTest(unittest.TestCase):
    """The dashboard and `orch pending` show all that an approval covers."""

    def setUp(self):
        t = TempConfig()
        self.cfg = t.__enter__().cfg
        self.addCleanup(t.__exit__)

    def item(self, tool="Bash", **inp):
        return queue.create(self.cfg, "permission", "s1", "demo-app", tool=tool, input=inp, cwd="/w/demo\u202e", branch="feat",
                            category="floor", rule="floor:push")

    def test_plain_has_every_field_with_codes(self):
        text = request_screen.plain(self.item(command="git push\n\u202erm", dangerouslyDisableSandbox=True, x="a\u200bb"))
        for part in ("git push\n\u23ce\\u202erm", "- dangerouslyDisableSandbox: true", "- x: a\\u200bb", "Folder: /w/demo\\u202e",
                     "Branch: feat"):
            self.assertIn(part, text)
        self.assertNotIn("\x1b", text)

    def test_pending_lists_every_field(self):
        from tests.test_cli import run_cli
        self.item(command="git push", dangerouslyDisableSandbox=True)
        self.item(tool="Write", file_path="/w/a", content="x\ny" + "z" * 5000)
        out = run_cli("pending", sid=None)[1]
        for part in ("Bash: git push", "- dangerouslyDisableSandbox: true", "Folder: /w/demo\\u202e", "Branch: feat", "Write: /w/a",
                     "- content: x\\nyzz", "\u2026 (cut; full text: "):
            self.assertIn(part, out)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_a_card_approves_only_what_was_shown(self):
        js = (WEB / "app.js").read_text()
        code = "const esc = (s) => String(s); const ago = () => ''; const sessName = () => 's';\n" + \
            re.search(r"^const VIEW_CHARS.*?^function pendingCard\(.*?^}", js, re.M | re.S).group()
        short, long = "\n git push", "y" * 5000 + "END"
        for view, opened, whole, disabled in ((short, False, True, False), (long, False, False, True), (long, True, True, False),
                                              (None, False, False, True)):
            item = {"id": "p1", "type": "permission", "rev": 2, "category": "judge", "view": view}
            with self.subTest(view=view and view[:9], opened=opened):
                setup = 'OPENED.add("p1@2");' if opened else 'OPENED.add("p1@1");'
                r = subprocess.run(["node", "-e", f"{code}\n{setup}\nconsole.log(pendingCard({json.dumps(item)}))"],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual((view or "\0").strip()[-8:] in r.stdout, whole)
                for button in re.findall(r"<button[^>]*data-qa=.(?:once|session)[^>]*>", r.stdout):
                    self.assertEqual("disabled" in button, disabled)
                self.assertEqual("data-open" in r.stdout, view == long and not opened)
