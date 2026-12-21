"""The dashboard's scripts must parse: a syntax error leaves the page blank (it still serves 200).
Found in the final review pass (2026-12-21): dfa90c8 left a `map` callback unclosed in app.js."""
import shutil
import subprocess
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "server" / "web"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class DashboardScriptTest(unittest.TestCase):
    def test_scripts_parse(self):
        for js in sorted(WEB.glob("*.js")):
            with self.subTest(js=js.name):
                r = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr[-800:])
