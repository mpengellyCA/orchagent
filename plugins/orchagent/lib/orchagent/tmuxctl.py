"""Commands on orchAgent's own tmux server (`tmux -L orchagent`, or $ORCH_TMUX_SOCKET) and what a pane shows."""
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from . import sessions

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
LINE = "[orchAgent] You have a message."
START_TIMEOUT = 30
TIMED_OUT = 124
log = logging.getLogger(__name__)
PROMPT = "❯"
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")  # hyperlinks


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
    except subprocess.TimeoutExpired as e:
        return TIMED_OUT, str(e)
    except OSError as e:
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


def _scope_prefix(env):
    """(the systemd-run command that starts a process in its own scope, "") or (None, why there is none)."""
    if not shutil.which("systemd-run"):
        return None, "systemd-run not found"
    base = ["systemd-run", "--user", "--scope", "--quiet"]
    # Since systemd 258 a scope's $VARS are replaced unless turned off. Before 254 they never were, and the
    # option is rejected. Probing with `true` also keeps tmux's own failures apart from systemd-run's.
    for prefix in ([*base, "--expand-environment=no"], base):
        code, out = _run([*prefix, "true"], START_TIMEOUT, env)
        if code == 0:
            return prefix, ""
        if code == TIMED_OUT or "expand-environment" not in out:  # a timeout's text quotes the command
            break
    return None, out.strip()


def new_session(name: str, cwd: str, argv: list[str], env: dict[str, str], orch_bin: str | None = None) -> None:
    """Start a detached session running `argv` (no shell) with `env` added to its environment. `orch_bin` is the
    `orch` that the F8 binding runs, if this call starts the server."""
    if not os.path.isdir(cwd):  # tmux would silently start in another directory
        raise RuntimeError(f"no such directory: {cwd}")
    if len(argv) == 1:
        argv = [shlex.quote(argv[0])]  # tmux gives a lone argument to the shell
    args = ["-f", str(PLUGIN_ROOT / "templates" / "tmux.conf"), "new-session", "-d", "-s", name,
            "-c", _arg(str(cwd).replace("#", "##"))]
    for key, value in env.items():
        args += ["-e", _arg(f"{key}={value}")]
    cmd = _command([*args, "--", *map(_arg, argv)])
    # not those that mark what runs inside a Claude session: the user's own windows on this server would have them too
    server_env = sessions.without_claude(os.environ)
    server_env["ORCH_BIN"] = orch_bin or server_env.get("ORCH_BIN") or str(PLUGIN_ROOT / "bin" / "orch")
    if tmux("list-sessions")[0] != 0:  # this call starts the server
        # in its own scope it survives a restart of the service that started it
        prefix, why = _scope_prefix(server_env)
        if prefix:
            cmd = [*prefix, *cmd]
        else:
            log.warning("starting the tmux server without its own systemd scope (%s): restarting the service "
                        "that started it would kill every session in it", why)
    code, out = _run(cmd, START_TIMEOUT, server_env)
    if code != 0 and not (code == TIMED_OUT and exists(name)):
        raise RuntimeError(f"tmux could not start session {name}: {out.strip()}")


def attach_command(name: str, popup: list[str] | None = None) -> list[str]:
    """The command line that attaches this terminal to a session, with `popup` running on top as F8 would."""
    argv = _command(["attach-session", "-t", _session(name)])
    if popup:
        # run-shell -C fills in the client's name, as in tmux.conf
        command = shlex.join(popup).replace("#", "##") + " --client '#{client_name}'"
        argv += [";", "run-shell", "-C",
                 f"display-popup -t {shlex.quote(_pane(name))} -E -w 90% -h 70% {shlex.quote(command)}"]
    return argv


def show_popup(name: str, argv: list[str]) -> bool:
    """Open a popup over a session in the terminal that used it last. False if none is attached."""
    code, out = tmux("list-clients", "-t", _session(name), "-F", "#{client_activity} #{client_name}")
    clients = [line.split(" ", 1) for line in out.splitlines() if " " in line] if code == 0 else []
    if not clients:
        return False
    client = max(clients, key=lambda c: int(c[0]))[1]
    command = shlex.join([*argv, "--client", client])
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    # tmux answers when the popup is closed, so nobody waits for it
    subprocess.Popen(_command(["display-popup", "-c", client, "-t", _pane(name), "-E", "-w", "90%", "-h", "70%", command]),
                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True


def current_session() -> str | None:
    """The session this process runs in, a popup over it included; None outside orchAgent's server. Its id is in
    $TMUX: without a target, tmux would name whichever session was used last."""
    _, pid, number = ([None] * 3 + os.environ.get("TMUX", "").rsplit(",", 2))[-3:]
    code, out = tmux("display-message", "-p", "-t", f"${number}:", "#{pid} #{session_name}")
    server, _, name = out.strip().partition(" ")
    return name if code == 0 and server == pid else None


def exists(name: str) -> bool:
    return tmux("has-session", "-t", _session(name))[0] == 0


NO_SESSION = re.compile(r"can't find session|no server running|error connecting")


def gone(name: str) -> bool:
    """Is it certain that there is no such session? tmux can also time out, or be missing."""
    code, out = tmux("has-session", "-t", _session(name))
    return code == 1 and NO_SESSION.match(out) is not None


class Presence(NamedTuple):
    attached: bool
    focused: bool        # the user looks at it
    input_at: float      # the latest input of any attached client: a key, the mouse, or the focus coming or going
    popup: bool = False  # a request screen is open over it
    known: bool = True   # False: tmux didn't say, so somebody may be there


def presence(name: str) -> Presence:
    """Who is at a session. tmux flags every client as focused from the moment it attaches (seen in 3.8), a tab opened
    in the background too. The flag counts once the client has had input, which the focus coming in is as well; the
    terminal's own answers to tmux aren't. While a popup is open tmux notes no input: then @looked-<client> says so,
    set by the focus hooks in tmux.conf and by the request screen. Times are in whole seconds."""
    code, out = tmux("list-clients", "-t", _session(name), "-F",
                     "client #{client_created} #{client_activity} #{client_flags} #{client_name}", ";",
                     "show-options", "-t", _pane(name), ";", "show-options", "-s")
    if code == 1 and NO_SESSION.match(out):
        return Presence(False, False, 0)
    clients, looked, popup = [], set(), False
    try:
        if code != 0 or not re.search("^focus-events ", out, re.M):  # one of the server's options: the last part is there
            raise ValueError(out)
        for line in out.splitlines():
            first, _, rest = line.partition(" ")
            if first == "client":
                created, activity, flags, client = rest.split(" ", 3)
                clients.append((int(created), int(activity), "focused" in flags.split(","), client))
            elif first.startswith("@looked-"):
                looked.add(first.removeprefix("@looked-"))
            elif first.startswith("@request-"):
                popup |= sessions.is_running(int(first.removeprefix("@request-")), int(rest))
    except ValueError:
        return Presence(True, False, 0, known=False)
    return Presence(bool(clients), any(flag and (activity > created or client in looked)
                                       for created, activity, flag, client in clients),
                    max((activity for _, activity, _, _ in clients), default=0), popup)


def attached(name: str) -> bool:
    """Is a terminal attached? True also when tmux doesn't say."""
    return presence(name).attached


def request_screen_opened(name: str) -> None:
    """Note that this process is a popup over the session. If it is killed, its start time tells."""
    tmux("set-option", "-t", _pane(name), f"@request-{os.getpid()}", str(sessions.process_started(os.getpid())))


def request_screen_closed(name: str) -> None:
    tmux("set-option", "-u", "-t", _pane(name), f"@request-{os.getpid()}")


def looked(client: str) -> None:
    """Note that the user is at this client (its name). tmux.conf takes the note away when the client goes."""
    tmux("set-option", "-s", f"@looked-{client}", "1")


def pane_text(name: str) -> str:
    code, out = tmux("capture-pane", "-p", "-t", _pane(name))
    return out if code == 0 else ""


def trust_question(name: str) -> bool:
    """Does Claude Code ask whether to trust the folder? It does before it runs any hook."""
    return re.search(r"^[ \xa0❯]*(?:\d\. ?)?Yes, I trust this folder\s*$", pane_text(name), re.M) is not None


def _styled(rows):
    """The last of `rows` (from `capture-pane -e`) as (char, faint, styled otherwise) triples. tmux carries
    attributes over from one row to the next, so all the rows above are read too."""
    faint = other = False
    for row in rows:
        chars = []
        for i, part in enumerate(SGR.split(OSC.sub("", row))):
            if not i % 2:
                chars += [(c, faint, other) for c in part]
                continue
            params = iter(part.split(";"))
            for param in params:
                if param in ("", "0"):
                    faint = other = False
                elif param == "2":
                    faint = True
                elif param == "22":
                    faint = False
                elif param in ("39", "49"):
                    other = False
                else:
                    other = True
                    if param in ("38", "48", "58"):  # a colour: its numbers are not attributes
                        for _ in range({"5": 1, "2": 3}.get(next(params, ""), 0)):
                            next(params, None)
    return chars


def _prompt_row(name):
    """(cursor column, what follows the prompt mark as _styled triples) when the cursor's row starts with the
    mark in column 0 and the box's bottom rule is the next row, so the box holds one line; None otherwise, and on
    any doubt."""
    # one tmux command, so the cursor and the text belong to the same moment
    code, out = tmux("display-message", "-p", "-t", _pane(name), "#{cursor_x} #{cursor_y} #{pane_in_mode}", ";",
                     "capture-pane", "-p", "-e", "-t", _pane(name))
    if code != 0:
        return None
    cursor, *rows = out.split("\n")
    try:
        x, y, in_mode = map(int, cursor.split())
        chars = _styled(rows[:y + 1])
        below = SGR.sub("", OSC.sub("", rows[y + 1])).rstrip()
    except (ValueError, IndexError):
        return None
    if in_mode or not chars or chars[0][0] != PROMPT or set(below) != {"─"}:
        return None
    return x, chars[1:]


def ready_for_input(name: str) -> bool:
    """True only for an empty Claude Code prompt box. A dialog shows " ❯ 1. Yes", where typing would approve
    something, so anything unexpected is False. A draft looks like the placeholder when the cursor is moved back
    to its start, except that the placeholder is faint."""
    row = _prompt_row(name)
    if not row or row[0] != 2:
        return False
    return all(c.isspace() or (faint and not other and c.isprintable()) for c, faint, other in row[1])


def busy_on_screen(name: str) -> bool:
    return "esc to interrupt" in pane_text(name)


def _holds(row, text):
    """Does the prompt row hold exactly `text`?"""
    shown = "".join(c for c, _, _ in row[1]) if row else ""
    return shown[:1] in (" ", "\xa0") and shown[1:].rstrip(" ") == text.rstrip(" ")


def submit_unsent_line(name: str) -> bool:
    """Press Enter if the box holds exactly LINE, left there by a type_line that returned False. A faint one is
    Claude Code's own suggestion."""
    row = _prompt_row(name)
    if not _holds(row, LINE) or any(faint for c, faint, _ in row[1] if not c.isspace()):
        return False
    return tmux("send-keys", "-t", _pane(name), "Enter")[0] == 0


def type_line(name: str, text: str) -> bool:
    """Type one line and submit it. The pause keeps Enter from being read as part of a paste. Enter is pressed
    only if the prompt then shows exactly `text`, so it can't land on a dialog that appeared meanwhile.

    Call ready_for_input immediately before: this does not check what is on screen before typing. False can
    mean the typed text was left in the box."""
    if tmux("send-keys", "-t", _pane(name), "-l", "--", _arg(text))[0] != 0:
        return False
    time.sleep(1)
    if not _holds(_prompt_row(name), text):
        return False
    return tmux("send-keys", "-t", _pane(name), "Enter")[0] == 0


def escape(name: str) -> None:
    tmux("send-keys", "-t", _pane(name), "Escape")


def kill(name: str) -> None:
    tmux("kill-session", "-t", _session(name))


def set_status(name: str, text: str) -> None:
    """Set the session's status-right to `text`, shown as it is."""
    literal = text.replace("#", "##").replace("%", "%%")  # status-right is a format and a strftime string
    tmux("set-option", "-t", _pane(name), "status-right", _arg(literal))
