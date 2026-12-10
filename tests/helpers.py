"""Shared test fixtures: a temp config + state dir, never the real ~/.config/orchagent."""
import os
import tempfile
from pathlib import Path

import tests  # noqa: F401  (adds lib to sys.path)
from orchagent import config


class TempConfig:
    """Context manager: writes a config in a temp dir, points ORCH_CONFIG at it, yields the Config."""

    def __init__(self, **overrides):
        self.overrides = overrides

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ov = {"user_name": "alice", "state_dir": str(self.root / "state"),
              "workspace_roots": [str(self.root / "Projects")]}
        ov.update(self.overrides)
        (self.root / "Projects").mkdir()
        self.path = config.write_default(self.root / "config.toml", **ov)
        self._old = os.environ.get("ORCH_CONFIG")
        self._old_headless = os.environ.get("ORCH_HEADLESS")
        os.environ["ORCH_CONFIG"] = str(self.path)
        os.environ["ORCH_HEADLESS"] = "0"  # the test runner may itself run under `claude -p`
        self.cfg = config.load(self.path)
        return self

    def __exit__(self, *exc):
        if self._old is None:
            os.environ.pop("ORCH_CONFIG", None)
        else:
            os.environ["ORCH_CONFIG"] = self._old
        if self._old_headless is None:
            os.environ.pop("ORCH_HEADLESS", None)
        else:
            os.environ["ORCH_HEADLESS"] = self._old_headless
        self.tmp.cleanup()
