"""Open tabs in the user's Kitty, also from the watcher: a service, without a terminal's environment."""
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import sessions, store
from .request_screen import shortened

log = logging.getLogger(__name__)
PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
SOCKET = re.compile(r"(unix|tcp6?):\S+")  # not "fd:…", which only the process it was given to can use
TIMEOUT = 5


def _path(cfg):
    return cfg.state_dir / "kitty.json"


def record_socket(cfg) -> None:
    """Note how to reach the Kitty this process runs in. Outside Kitty nothing changes."""
    socket = os.environ.get("KITTY_LISTEN_ON") or ""
    if not SOCKET.fullmatch(socket):
        return
    path = _path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.tmp_for(path)
    try:
        # whoever can write this decides what the watcher runs and talks to
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            json.dump({"socket": socket, "kitty": shutil.which("kitty")}, fh)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def available(cfg) -> bool:
    """Could a tab be opened? Kitty may still not answer."""
    saved = store.read(_path(cfg), None)
    return cfg.open_tabs != "off" and isinstance(saved, dict) and bool(SOCKET.fullmatch(str(saved.get("socket") or "")))


def open_tab(cfg, entry) -> bool:
    """Open a tab with the session and what it needs, leaving the focus where it is. False if that is turned off,
    or no Kitty answers."""
    if cfg.open_tabs == "off":
        return False
    saved = store.read(_path(cfg), None)
    saved = saved if isinstance(saved, dict) else {}
    socket, exe = str(saved.get("socket") or ""), str(saved.get("kitty") or "")
    exe = exe if os.access(exe, os.X_OK) else shutil.which("kitty")
    try:
        key = sessions.safe_id(entry.get("key"))
    except ValueError:
        return False
    if not exe or not SOCKET.fullmatch(socket):
        return False
    orch = Path(os.path.abspath(cfg.state_dir)) / "current" / "bin" / "orch"
    if not orch.exists():
        orch = PLUGIN_ROOT / "bin" / "orch"
    env = {"ORCH_CONFIG": cfg.path and os.path.abspath(cfg.path), "ORCH_TMUX_SOCKET": os.environ.get("ORCH_TMUX_SOCKET")}
    argv = [exe, "@", "--to", socket, "launch", "--type=tab", "--keep-focus",
            "--tab-title", shortened(entry.get("name") or "", 40).lstrip("- ") or key]
    for name, value in env.items():
        argv += ["--env", f"{name}={value}"] if value else []
    try:
        # no pipes: something that kept one open could make this wait past its timeout
        r = subprocess.run([*argv, str(orch), "attach", key, "--request"], timeout=TIMEOUT, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not open a Kitty tab: %s", type(e).__name__)
        return False
    return r.returncode == 0
