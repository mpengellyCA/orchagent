"""`orchagent`: the command the user types in their own terminal to start the master, and the link to it that
`orch setup` installs.

~/.local/bin/orchagent -> <state_dir>/current/bin/orchagent, so it follows the plugin's updates as the systemd
units do. Everything that isn't starting the master is `orch`'s.
"""
import json
import os
import shutil
import sys
from pathlib import Path

from . import cli, config, events, launcher, policy, queue, service, sessions, store

PROMPT = "/orchagent:master"
# In its own folder the master has none of a project's allow rules, and at a prompt nobody answers it decides nothing.
# These are the commands it works with. Not `delegate`, `service` and `setup`; and what it approves in the user's name
# (--by user, all that a floor request takes) and a session without permission checks are always theirs to confirm.
PERMISSIONS = {"allow": ["Bash(orch snapshot)", "Bash(orch pending)", "Bash(orch watch --check)"] +
               [f"Bash(orch {verb} *)" for verb in ("send", "decide", "answer", "launch", "expect", "retire", "relay")],
               "ask": ["Bash(orch decide *--b*)", "Bash(orch launch *bypassPermissions*)"]}
# what a managed session does with `orch`: these pass through from inside one too
SESSION_COMMANDS = ("status", "waiting", "blocked", "done", "report", "ask", "whoami", "join", "pending", "snapshot")
NOT_SET_UP = "orchAgent isn't set up on this machine: run `orchagent setup`"
HELP = """usage: orchagent [--continue] [--force] [-- CLAUDE_OPTIONS...]
       orchagent COMMAND [ARGS...]

  orchagent              start the orchAgent master: a new Claude conversation, from any folder
  orchagent --continue   the same, continuing the master's last conversation
  orchagent COMMAND      run that `orch` command, e.g. orchagent setup, orchagent attach NAME,
                         orchagent pending (`orchagent COMMAND --help` describes it)

  --force                start even though a master is, or may be, running
  -- CLAUDE_OPTIONS      pass these to claude, e.g. orchagent -- --model opus

The master runs in <state_dir>/master. Claude Code asks once whether you trust that folder."""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] and argv[0] in SESSION_COMMANDS:
        return _passthrough(argv)
    if _in_claude():
        print("orchagent: this shell belongs to a Claude session; run it in your own terminal.", file=sys.stderr)
        return 1
    if argv[:1] in (["-h"], ["--help"]):
        print(HELP)
        return 0
    if argv and argv[0] not in ("--continue", "--force", "--"):
        if argv[0].startswith("-"):
            return _usage(argv[0])
        return _passthrough(argv)
    split = argv.index("--") if "--" in argv else len(argv)
    flags, extra = argv[:split], argv[split + 1:]
    if "--help" in flags or "-h" in flags:
        print(HELP)
        return 0
    unknown = [a for a in flags if a not in ("--continue", "--force")]
    if unknown:
        return _usage(unknown[0])
    cfg = _config()
    return 2 if cfg is None else start(cfg, "--continue" in flags, "--force" in flags, extra)


def _in_claude() -> bool:
    """Run by Claude? Its variable can be unset by the caller, so the parent processes count too, all of them. A
    process detached from them isn't seen: the permission gate is what holds a managed session."""
    return bool(os.environ.get("CLAUDECODE")) or sessions.claude_ancestor_pid(max_depth=64) is not None


def _passthrough(argv):
    if argv[0] != "setup" and _config() is None:
        return 2
    return cli.main(argv, prog="orchagent")


def _usage(arg):
    print(f"orchagent: unexpected argument {arg}. Options for claude go after `--`; see `orchagent --help`.",
          file=sys.stderr)
    return 2


def _config():
    try:
        cfg = config.load()
        for warning in cfg.warnings:
            print(f"orchagent: {warning}", file=sys.stderr)
        return cfg
    except config.NotConfigured as e:
        print(NOT_SET_UP + (f" ({e})" if config.default_path().exists() else ""), file=sys.stderr)
        return None


# ---------------------------------------------------------------- starting the master

def start(cfg, resume, force, extra):
    """Become the master's Claude, in its own folder. Returns only when it can't."""
    claude = shutil.which(launcher._claude(cfg))
    if not claude:
        print(f"orchagent: can't find `{launcher._claude(cfg)}`. Install Claude Code, or set claude_bin in "
              f"{cfg.path}.", file=sys.stderr)
        return 2
    if policy.kept(cfg):
        print(f"orchagent: note: {policy.kept_text(cfg)}", file=sys.stderr)
    folder = Path(cfg.state_dir) / "master"
    try:
        # relative paths, before the folder changes under them
        if not os.path.isabs(claude):
            claude = os.path.abspath(claude)
        if os.environ.get("ORCH_CONFIG"):
            os.environ["ORCH_CONFIG"] = os.path.abspath(os.path.expanduser(os.environ["ORCH_CONFIG"]))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
        folder = folder.resolve()
        record = folder.parent / "master-start.json"
        blocked = _claim(cfg, record, force)
        if blocked:
            print(blocked, file=sys.stderr)
            return 1
        os.chdir(folder)
    except OSError as e:
        print(f"orchagent: can't use {folder}: {e.strerror}", file=sys.stderr)
        return 2
    args = ["--settings", json.dumps({"permissions": PERMISSIONS})]
    if resume:
        if _has_conversation(folder):
            args.append("--continue")
        else:
            print(f"orchagent: no earlier master conversation in {folder}; starting a new one.")
    # The prompt on a resume too: monitors aren't restored with a conversation, and invoking the skill is what
    # starts the event follower. Before `extra`: an option taking several values would swallow it.
    args += [PROMPT, *extra]
    sys.stdout.flush()
    os.environ["PWD"] = str(folder)
    try:
        os.execv(claude, [claude, *args])
    except OSError as e:
        record.unlink(missing_ok=True)
        print(f"orchagent: can't run {claude}: {e.strerror}", file=sys.stderr)
        return 2


def _claim(cfg, record, force):
    """Record this process as the master being started, unless there is one: why not, else None. The new master
    writes master.json only when its `orch watch` runs (after the trust question, say). exec keeps the pid and
    start time recorded here. The lock is gone before the exec."""
    with store.locked(record, {}, write=False) as last:
        last, master = last if isinstance(last, dict) else {}, _master_record(cfg)
        others = last.get("others") if isinstance(last.get("others"), list) else []
        running = []  # earlier starts; with --force they stay on record
        for d in (last, {"pid": master.get("claudePid"), "started": master.get("claudeStarted")}, *others):
            d = {k: d.get(k) for k in ("pid", "started")} if isinstance(d, dict) else {}
            if all(type(v) is int for v in d.values()) and d and _alive(**d) and d not in running:
                running.append(d)
        if not force:
            blocked = _other_master(cfg)
            if blocked or running:
                return blocked or _running_message(running[0]["pid"])
        with store.locked(cfg.state_dir / "master.json", {}, write=False) as d:  # else the skill has the master write it
            if not isinstance(d, dict) or not d.get("title"):
                store.write(cfg.state_dir / "master.json", {**(d if isinstance(d, dict) else {}), "title": "orchAgent master"})
        store.write(record, {"pid": os.getpid(), "started": sessions.process_started(os.getpid()),
                             **({"others": running} if running else {})})
    dead = _dead_master_with_follower(cfg)
    if dead:
        print(dead, file=sys.stderr)


def _alive(pid, started) -> bool:
    return sessions.is_running(pid, started) and queue.pid_alive(pid)


def _running_message(pid) -> str:
    return (f"orchagent: a master is already running: {_where(pid)}. Use it there, or close it first "
            "(`orchagent --force` starts another anyway).")


def _master_record(cfg) -> dict:
    d = store.read(cfg.state_dir / "master.json", {})
    return d if isinstance(d, dict) else {}


def _dead_master_with_follower(cfg):
    """A warning when the recorded master's Claude is gone but an `orch watch` still holds the event stream."""
    d = _master_record(cfg)
    pid, started = d.get("claudePid"), d.get("claudeStarted")
    if type(pid) is int and type(started) is int and not _alive(pid, started) and events.check(cfg):
        return (f"orchagent: warning: an earlier master's `orch watch` (process {d.get('pid')}) still runs; the new "
                "master gets no events until it is stopped.")


def _has_conversation(folder) -> bool:
    key = launcher._project_key(os.path.realpath(folder))
    if len(key) > 200:  # Claude Code cuts a long name and appends a hash
        key = key[:200] + "*"
    return any((launcher._claude_home() / "projects").glob(f"{key}/*.jsonl"))


def _other_master(cfg):
    """Why the recorded master stops another from starting, or None. Its Claude process decides, not the
    heartbeat: its follower may have died a moment ago, or be between two runs."""
    d = _master_record(cfg)
    pid, started = d.get("claudePid"), d.get("claudeStarted")
    if type(pid) is int and type(started) is int and os.path.isdir("/proc/self"):
        return _running_message(pid) if _alive(pid, started) else None
    if events.check(cfg):
        found = "an event follower (`orch watch`) is running"
    elif sessions.master_alive(cfg):
        found = "a master reported in moments ago"
    else:
        return None
    return (f"orchagent: can't tell whether a master is still running: {found}, but {cfg.state_dir / 'master.json'} "
            "doesn't say which Claude process it is. If no master is open, run `orchagent --force`.")


def _where(pid) -> str:
    """A process as the user would look for it: its terminal and folder."""
    proc = Path(f"/proc/{pid}")
    terminal = "no terminal (the desktop app?)"
    try:
        tty = os.readlink(proc / "fd" / "0")
        if tty.startswith(("/dev/pts/", "/dev/tty")):
            terminal = f"terminal {tty}{_window(proc)}"
    except OSError:
        pass
    try:
        folder = os.readlink(proc / "cwd")
    except OSError:
        folder = "an unknown folder"
    return f"Claude process {pid} in {folder}, {terminal}"


def _window(proc) -> str:
    """Which tmux or Kitty window the process's terminal is, from its environment."""
    try:
        env = dict(v.split("=", 1) for v in (proc / "environ").read_bytes().decode(errors="replace").split("\0")
                   if "=" in v)
    except OSError:
        return ""
    if env.get("TMUX"):
        return " (in tmux)"
    return f" (Kitty window {env['KITTY_WINDOW_ID']})" if env.get("KITTY_WINDOW_ID") else ""


# ---------------------------------------------------------------- installing the command

def install_command(cfg, old_state_dir=None, root=service.PLUGIN_ROOT) -> str:
    """For `orch setup`: link ~/.local/bin/orchagent to <state_dir>/current/bin/orchagent. Returns the summary
    lines. A file there that setup didn't create stays; `old_state_dir`: where a link of ours pointed before."""
    link = Path.home() / ".local" / "bin" / "orchagent"

    def target(state):
        return os.path.abspath(Path(state) / "current" / "bin" / "orchagent")

    want = target(cfg.state_dir)
    try:
        had = os.readlink(link) if link.is_symlink() else None
        ours = [want] + ([target(old_state_dir)] if old_state_dir else [])
        if os.path.lexists(link) and had not in ours:
            return (f"  command: not installed: {link} exists and orch setup didn't create it. Move it away and "
                    "run setup again (or use --no-command).")
        if not os.path.exists(want):
            # `current` is missing, dangling, or an older version without the command. A working one moves only
            # to an installed copy of the plugin, never to a checkout: the dashboard runs from it
            current = Path(cfg.state_dir) / "current"
            if current.exists() and not Path(root).resolve().is_relative_to(service.CACHE_ROOT.resolve()):
                return (f"  command: not installed: {current} is a version without it. Run `orch service install`, "
                        "then setup again.")
            service.point_current(cfg, root)
        if had != want:
            link.parent.mkdir(parents=True, exist_ok=True)
            tmp = link.with_name(f".orchagent.{os.getpid()}")
            tmp.unlink(missing_ok=True)
            tmp.symlink_to(want)
            tmp.replace(link)
    except OSError as e:
        return f"  command: not installed: {e}"
    line = f"  command: {link} (type `orchagent` in any folder to start the master)"
    on_path = {os.path.realpath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d}
    if os.path.realpath(link.parent) not in on_path:
        line += f"\n  note: {link.parent} isn't on your PATH; add it in your shell's startup file."
    return line
