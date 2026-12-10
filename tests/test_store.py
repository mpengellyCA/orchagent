import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from orchagent import store


def _append(path, n):
    import sys
    sys.path.insert(0, str(tests.LIB))
    from orchagent import store as s
    with s.locked(Path(path), []) as items:
        items.append(n)


class StoreTest(unittest.TestCase):
    def test_locked_concurrent_appends(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "list.json"
            ctx = multiprocessing.get_context("fork")
            procs = [ctx.Process(target=_append, args=(str(p), i)) for i in range(20)]
            for pr in procs:
                pr.start()
            for pr in procs:
                pr.join()
            self.assertEqual(sorted(json.loads(p.read_text())), list(range(20)))

    def test_read_default_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            self.assertEqual(store.read(p, {"a": 1}), {"a": 1})
            p.write_text("{not json")
            self.assertEqual(store.read(p, []), [])

    def test_locked_read_only_does_not_write(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            with store.locked(p, [], write=False) as items:
                items.append(1)
            self.assertFalse(p.exists())

    def test_now_is_utc_iso(self):
        self.assertTrue(store.now().endswith("+00:00"))


if __name__ == "__main__":
    unittest.main()
