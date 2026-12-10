import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("privacy_check", ROOT / "scripts" / "privacy_check.py")
privacy_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(privacy_check)


class PrivacyCheckTest(unittest.TestCase):
    def test_scan_finds_term(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.txt"
            f.write_text("Hello Alice\nnothing here\n")
            hits = privacy_check.scan([f], ["alice"])
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][0], f)
            self.assertEqual(hits[0][1], 1)

    def test_scan_ignores_git_dir(self):
        with tempfile.TemporaryDirectory() as d:
            g = Path(d) / ".git"
            g.mkdir()
            (g / "config").write_text("alice")
            ok = Path(d) / "b.txt"
            ok.write_text("clean")
            self.assertEqual(privacy_check.scan([Path(d)], ["alice"]), [])

    def test_load_terms_skips_blank_and_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "terms"
            p.write_text("# comment\n\nAlice\n  bob  \n")
            self.assertEqual(privacy_check.load_terms(p), ["alice", "bob"])


if __name__ == "__main__":
    unittest.main()
