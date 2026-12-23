"""Configuration: one TOML file read by every component (hooks, CLI, monitor, dashboard).

Location: $ORCH_CONFIG, else ~/.config/orchagent/config.toml. Nothing personal lives in the plugin.
"""
import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


class NotConfigured(Exception):
    """The config file is missing or unreadable: run `orch setup`."""


def default_path() -> Path:
    env = os.environ.get("ORCH_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".config" / "orchagent" / "config.toml"


def _p(v) -> Path:
    return Path(os.path.expanduser(str(v)))


@dataclass(frozen=True)
class Config:
    user_name: str = "the user"
    workspace_roots: list = field(default_factory=list)
    trust_roots: list = field(default_factory=list)  # folders under these may be marked trusted in Claude Code
    state_dir: Path = Path.home() / ".local" / "share" / "orchagent"
    policy_dir: Path = Path.home() / ".local" / "share" / "orchagent"
    port: int = 7420
    claude_bin: str = "claude"
    hold_seconds: int = 45
    interactive_hold_seconds: int = 45
    presence_seconds: int = 300
    master_stale_seconds: int = 120
    rearm_grace_seconds: int = 20
    stall_minutes: int = 10
    stall_repeat_minutes: int = 30
    checkin_minutes: int = 20
    judge_model: str = "haiku"
    push: bool = False
    open_tabs: str = "auto"  # "auto": a Kitty tab for each session; "needed": when it needs the user; "off": never
    remote_control: bool = False
    session_permission: str = "auto"  # the permission mode of the sessions orchAgent starts
    warnings: list = field(default_factory=list)  # settings that were not valid, and what is used instead
    path: Path | None = None

    def in_workspace(self, cwd: str) -> bool:
        if not cwd:
            return False
        c = os.path.realpath(os.path.expanduser(str(cwd)))
        for root in self.workspace_roots:
            r = os.path.realpath(str(root))
            if c == r or c.startswith(r.rstrip("/") + "/"):
                return True
        return False

    def project_of(self, cwd: str, _depth=0) -> str | None:
        """The project a directory belongs to, named as the scanner and launcher name it: the folder under a
        workspace root, or `group/repo` for a git repo inside a folder that isn't one. A linked worktree (its
        .git is a file pointing into another repo) belongs to that repo's project."""
        if not cwd:
            return None
        c = os.path.realpath(os.path.expanduser(str(cwd)))
        for root in self.workspace_roots:
            r = os.path.realpath(str(root)).rstrip("/")
            if not c.startswith(r + "/"):
                continue
            parts = c[len(r) + 1:].split("/")
            top = os.path.join(r, parts[0])
            name, repo = parts[0], top
            if not os.path.exists(os.path.join(top, ".git")) and len(parts) > 1 and \
                    os.path.exists(os.path.join(top, parts[1], ".git")):
                name, repo = f"{parts[0]}/{parts[1]}", os.path.join(top, parts[1])
            main = _worktree_main(repo) if _depth == 0 else None
            if main and os.path.realpath(main) != os.path.realpath(repo):
                return self.project_of(main, _depth=1) or name
            return name
        return None


def _worktree_main(repo):
    """For a linked worktree (`git worktree add`), the main worktree's folder; else None."""
    g = os.path.join(repo, ".git")
    if not os.path.isfile(g):
        return None
    try:
        with open(g) as fh:
            line = fh.readline().strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.normpath(os.path.join(repo, line[7:].strip()))
    parts = gitdir.split(os.sep)
    if "worktrees" in parts:  # <main>/.git/worktrees/<name>
        i = len(parts) - 1 - parts[::-1].index("worktrees")
        if i >= 1 and parts[i - 1] == ".git":
            return os.sep.join(parts[:i - 1]) or os.sep
    return None


def _int(v, name):
    if isinstance(v, bool) or not isinstance(v, int):
        raise NotConfigured(f"config: {name} must be an integer")
    return v


def session_permission(raw):
    """([sessions] permission, a warning or None). A bad value doesn't make the config invalid: without a config the hooks
    don't check anything."""
    table = raw.get("sessions", {})
    v = table.get("permission", "auto") if isinstance(table, dict) else table
    if v in ("auto", "acceptEdits") and isinstance(table, dict):
        return v, None
    return "auto", f'config: sessions.permission must be "auto" or "acceptEdits", not {v!r}; "auto" is used'


def load(path: Path | None = None) -> Config:
    path = Path(path) if path else default_path()
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise NotConfigured(f"no config at {path}")
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise NotConfigured(f"config at {path} is unreadable: {e}")
    try:
        gate = raw.get("gate") or {}
        notify = raw.get("notify") or {}
        terminal = raw.get("terminal") or {}
        open_tabs = terminal.get("open_tabs", "auto")
        if open_tabs not in ("auto", "needed", "off"):
            raise NotConfigured('config: terminal.open_tabs must be "auto", "needed" or "off"')
        permission, warning = session_permission(raw)
        state = _p(raw.get("state_dir") or "~/.local/share/orchagent")
        hold = _int(gate.get("hold_seconds", 45), "gate.hold_seconds")
        roots = raw.get("workspace_roots", [])
        if not isinstance(roots, list):
            raise NotConfigured("config: workspace_roots must be a list")
        trust = raw.get("trust_roots", [])
        if not isinstance(trust, list):
            raise NotConfigured("config: trust_roots must be a list")
        return Config(
            user_name=str(raw.get("user_name") or "the user"),
            workspace_roots=[_p(r) for r in roots],
            trust_roots=[_p(r) for r in trust],
            state_dir=state,
            policy_dir=_p(raw["policy_dir"]) if raw.get("policy_dir") else state,
            port=_int(raw.get("port", 7420), "port"),
            claude_bin=str(raw.get("claude_bin") or "claude"),
            hold_seconds=hold,
            interactive_hold_seconds=_int(gate.get("interactive_hold_seconds", hold), "gate.interactive_hold_seconds"),
            presence_seconds=_int(gate.get("presence_seconds", 300), "gate.presence_seconds"),
            master_stale_seconds=_int(gate.get("master_stale_seconds", 120), "gate.master_stale_seconds"),
            rearm_grace_seconds=_int(gate.get("rearm_grace_seconds", 20), "gate.rearm_grace_seconds"),
            stall_minutes=_int(gate.get("stall_minutes", 10), "gate.stall_minutes"),
            stall_repeat_minutes=_int(gate.get("stall_repeat_minutes", 30), "gate.stall_repeat_minutes"),
            checkin_minutes=_int(gate.get("checkin_minutes", 20), "gate.checkin_minutes"),
            judge_model=str(gate.get("judge_model") or "haiku"),
            push=bool(notify.get("push", False)),
            open_tabs=open_tabs,
            remote_control=bool(raw.get("remote_control", False)),
            session_permission=permission,
            warnings=[warning] if warning else [],
            path=path,
        )
    except NotConfigured:
        raise
    except Exception as e:  # wrong types anywhere
        raise NotConfigured(f"config at {path} is invalid: {e}")


def _state_note(path) -> Path:
    return path.with_name(f".{path.name}.state")


def last_state(path=None) -> Path:
    """The state folder of the config when it could last be read (see note_state)."""
    try:
        noted = Path(_state_note(path or default_path()).read_text())
        if noted.is_absolute():
            return noted
    except (OSError, ValueError):
        pass
    return default_state()


def default_state() -> Path:
    return _p("~/.local/share/orchagent")


def note_state(cfg):
    """Keep the state folder beside the config, if it isn't the default: when the config can't be read, the hooks still
    find out which sessions are managed. OSError if it can't be written."""
    if last_state(cfg.path) != cfg.state_dir:
        tmp = cfg.path.with_name(f".{cfg.path.name}.{os.getpid()}.state")
        try:
            tmp.write_text(str(cfg.state_dir))
            tmp.replace(_state_note(cfg.path))
        finally:
            tmp.unlink(missing_ok=True)


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(str(v))  # a JSON string is a valid TOML basic string


TOP = ("user_name", "workspace_roots", "trust_roots", "state_dir", "policy_dir", "port", "claude_bin",
       "remote_control")
GATE = ("hold_seconds", "interactive_hold_seconds", "presence_seconds", "master_stale_seconds", "rearm_grace_seconds",
        "stall_minutes", "stall_repeat_minutes", "checkin_minutes", "judge_model")
NOTIFY = ("push",)
TERMINAL = ("open_tabs",)
SESSIONS = ("permission",)


def write_default(path, **overrides) -> Path:
    """Write a config file from the defaults plus overrides (top-level or gate/notify/terminal/sessions keys)."""
    path = Path(path).expanduser()
    vals = {"user_name": "the user", "workspace_roots": [], "trust_roots": [], "state_dir": "~/.local/share/orchagent",
            "policy_dir": "", "port": 7420, "claude_bin": "claude",
            "hold_seconds": 45, "presence_seconds": 300, "master_stale_seconds": 120,
            "judge_model": "haiku", "push": False, "open_tabs": "auto", "remote_control": False,
            "permission": "auto"}
    unknown = set(overrides) - set(TOP + GATE + NOTIFY + TERMINAL + SESSIONS)
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    vals.update({k: (str(v) if isinstance(v, Path) else v) for k, v in overrides.items()})
    if isinstance(vals["workspace_roots"], (str, Path)):
        vals["workspace_roots"] = [vals["workspace_roots"]]
    vals["workspace_roots"] = [str(r) for r in vals["workspace_roots"]]
    if isinstance(vals["trust_roots"], (str, Path)):
        vals["trust_roots"] = [vals["trust_roots"]]
    vals["trust_roots"] = [str(r) for r in vals["trust_roots"]]
    lines = ["# orchAgent configuration (written by `orchagent setup`)."]
    lines += [f"{k} = {_toml_value(vals[k])}" for k in TOP]
    lines.append("\n[gate]")
    lines += [f"{k} = {_toml_value(vals[k])}" for k in GATE if k in vals]
    lines.append("\n[notify]")
    lines += [f"{k} = {_toml_value(vals[k])}" for k in NOTIFY]
    lines.append("\n[terminal]")
    lines += [f"{k} = {_toml_value(vals[k])}" for k in TERMINAL]
    lines.append("\n[sessions]")
    lines += [f"{k} = {_toml_value(vals[k])}" for k in SESSIONS]
    path.parent.mkdir(parents=True, exist_ok=True)
    # atomically: a hook reading it mid-write would find no config and skip the gate
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(path)
    return path
