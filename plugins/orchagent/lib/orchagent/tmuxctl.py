"""Commands on orchAgent's own tmux server (`tmux -L orchagent`, or $ORCH_TMUX_SOCKET) and what a pane shows."""
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
LINE = "[orchAgent] You have a message."
PROMPT = "❯"


def available() -> bool:
    return shutil.which("tmux") is not None


def _command(args):
    # -u: a caller without a UTF-8 locale (a service) would otherwise get "_" for the prompt character
    return ["tmux", "-u", "-L", os.environ.get("ORCH_TMUX_SOCKET") or "orchagent", *args]


def _run(cmd, timeout, env=None):
    env = dict(os.environ if env is None else env)
    env.pop("TMUX", None)  # the caller may itself run inside another tmux server
    env.pop("TMUX_PANE", None)
    try:
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return r.returncode, r.stdout if r.returncode == 0 else r.stderr


def tmux(*args, timeout=10) -> tuple[int, str]:
    """Run one tmux command: (exit code, stdout, or stderr when it failed)."""
    return _run(_command(args), timeout)


def _arg(value):
    """tmux reads an argument ending in ";" as the end of a command; "\\;" is a literal one."""
    return value[:-1] + "\\;" if value.endswith(";") else value


def _session(name):
    return f"={name}"  # "=": the exact name, never a prefix of another


def _pane(name):
    return f"={name}:"


def new_session(name: str, cwd: str, argv: list[str], env: dict[str, str]) -> None:
    """Start a detached session running `argv` (no shell) with `env` added to its environment."""
    if not os.path.isdir(cwd):  # tmux would silently start in another directory
        raise RuntimeError(f"no such directory: {cwd}")
    if len(argv) == 1:
        argv = [shlex.quote(argv[0])]  # tmux gives a lone argument to the shell
    args = ["-f", str(PLUGIN_ROOT / "templates" / "tmux.conf"), "new-session", "-d", "-s", name,
            "-c", _arg(str(cwd).replace("#", "##"))]
    for key, value in env.items():
        args += ["-e", _arg(f"{key}={value}")]
    cmd = _command([*args, "--", *map(_arg, argv)])
    server_env = dict(os.environ)
    server_env.setdefault("ORCH_BIN", str(PLUGIN_ROOT / "bin" / "orch"))  # for the F8 binding
    code = None
    if tmux("list-sessions")[0] != 0 and shutil.which("systemd-run"):
        # A server started in its own scope survives a restart of the service that started it. Without
        # --expand-environment=no, systemd-run would replace $VARS in argv.
        code, out = _run(["systemd-run", "--user", "--scope", "--quiet", "--expand-environment=no", *cmd], 30,
                         server_env)
    if code != 0:
        code, out = _run(cmd, 30, server_env)
    if code != 0:
        raise RuntimeError(f"tmux could not start session {name}: {out.strip()}")


def exists(name: str) -> bool:
    return tmux("has-session", "-t", _session(name))[0] == 0


def attached(name: str) -> bool:
    code, out = tmux("list-clients", "-t", _session(name))
    return code == 0 and bool(out.strip())


def pane_text(name: str) -> str:
    code, out = tmux("capture-pane", "-p", "-t", _pane(name))
    return out if code == 0 else ""


def ready_for_input(name: str) -> bool:
    """True only for an empty Claude Code prompt box. A dialog shows " ❯ 1. Yes", where typing would approve
    something, so anything unexpected is False."""
    # one tmux command, so the cursor and the text belong to the same moment
    code, out = tmux("display-message", "-p", "-t", _pane(name), "#{cursor_x} #{cursor_y} #{pane_in_mode}", ";",
                     "capture-pane", "-p", "-t", _pane(name))
    if code != 0:
        return False
    cursor, *rows = out.split("\n")
    try:
        x, y, in_mode = map(int, cursor.split())
        row = rows[y]
    except (ValueError, IndexError):
        return False
    return in_mode == 0 and x == 2 and row.startswith(PROMPT)


def busy_on_screen(name: str) -> bool:
    return "esc to interrupt" in pane_text(name)


def type_line(name: str, text: str) -> None:
    """Type one line and submit it. The pause keeps Enter from being read as part of a paste."""
    if tmux("send-keys", "-t", _pane(name), "-l", "--", _arg(text))[0] != 0:
        return
    time.sleep(1)
    tmux("send-keys", "-t", _pane(name), "Enter")


def escape(name: str) -> None:
    tmux("send-keys", "-t", _pane(name), "Escape")


def kill(name: str) -> None:
    tmux("kill-session", "-t", _session(name))


def set_status(name: str, text: str) -> None:
    """Set the session's status-right to `text`, shown as it is."""
    literal = text.replace("#", "##").replace("%", "%%")  # status-right is a format and a strftime string
    tmux("set-option", "-t", _pane(name), "status-right", _arg(literal))
