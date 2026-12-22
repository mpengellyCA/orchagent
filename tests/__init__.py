import os
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "plugins" / "orchagent" / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

# A test, or an `orch` it starts, must never reach the user's desktop, Kitty or running sessions.
os.environ.pop("KITTY_LISTEN_ON", None)
os.environ["ORCH_NOTIFY_SEND"] = "/nonexistent/notify-send"
os.environ.setdefault("ORCH_TMUX_SOCKET", f"orchtest-{os.getpid()}")
