"""systemd user units for the dashboard and the dispatcher (Linux only).

The units point at <state_dir>/current, a symlink to the running plugin root: ${CLAUDE_PLUGIN_ROOT} changes
on every plugin update. `orch service install` sets the link; the SessionStart hook only repairs it when it dangles.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
UNITS = ("orchagent.service", "orchagent-dispatcher.service", "orchagent-watch.service")


def unit_dir() -> Path:
    return Path(os.environ.get("ORCH_SYSTEMD_DIR") or Path.home() / ".config" / "systemd" / "user")


def systemctl(*args):
    exe = os.environ.get("ORCH_SYSTEMCTL") or "systemctl"
    try:
        r = subprocess.run([exe, "--user", *args], capture_output=True, text=True)
    except OSError as e:
        return 127, (f"can't run {exe} ({e.strerror}). Without systemd, keep `orch watchd` and the dashboard "
                     "(server/server.py) running yourself.")
    return r.returncode, (r.stdout + r.stderr).strip()


def point_current(cfg, root=PLUGIN_ROOT) -> Path:
    """Make <state_dir>/current point at `root` (atomically, only when it differs)."""
    link = Path(cfg.state_dir) / "current"
    root = Path(root).resolve()
    try:
        if link.is_symlink() and Path(os.readlink(link)) == root:
            return link
    except OSError:
        pass
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(f".current.{os.getpid()}")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    tmp.symlink_to(root)
    tmp.replace(link)
    return link


CACHE_ROOT = Path.home() / ".claude" / "plugins" / "cache"


def heal_current(cfg, root=PLUGIN_ROOT, cache_root=CACHE_ROOT) -> bool:
    """Repoint <state_dir>/current at `root` only when the link exists but is dangling (a plugin update removed the
    version it named) and `root` is an installed copy under the plugin cache, never a dev checkout. A working link
    is only ever changed by `orch service install`, so a test session can't move the production dashboard."""
    link = Path(cfg.state_dir) / "current"
    if not link.is_symlink() or link.exists():
        return False
    try:
        Path(root).resolve().relative_to(Path(cache_root).resolve())
    except ValueError:
        return False
    point_current(cfg, root)
    return True


def _unit_path(cfg) -> str:
    """PATH for the units: Claude's folder and the system's first, then the installing user's own, for the tools
    that sessions started from the dashboard need."""
    dirs = [str(Path(shutil.which(cfg.claude_bin) or cfg.claude_bin).parent), "/usr/local/bin", "/usr/bin", "/bin"]
    # what Claude Code adds to PATH belongs to one session or plugin version
    temporary = str(Path.home() / ".claude") + "/"
    dirs += [d for d in os.environ.get("PATH", "").split(os.pathsep)
             if os.path.isdir(d) and not d.startswith(temporary)]
    # in Environment=, systemd splits at spaces and reads %, quotes and backslashes
    return os.pathsep.join(d for d in dict.fromkeys(dirs)
                           if os.path.isabs(d) and d.isprintable() and not re.search(r"""[\s%"'\\]""", d))


def render(cfg, name) -> str:
    text = (PLUGIN_ROOT / "templates" / "systemd" / name).read_text()
    python = shutil.which("python3") or "/usr/bin/python3"
    config_path = cfg.path or Path.home() / ".config" / "orchagent" / "config.toml"
    return (text.replace("{python}", python).replace("{current}", str(Path(cfg.state_dir) / "current"))
            .replace("{config}", str(Path(config_path).resolve())).replace("{path}", _unit_path(cfg)))


def install(cfg):
    point_current(cfg)
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    for u in UNITS:
        (d / u).write_text(render(cfg, u))
    out = [systemctl("daemon-reload"), systemctl("enable", "--now", *UNITS), systemctl("restart", *UNITS)]
    return [str(d / u) for u in UNITS], out


def uninstall(cfg):
    out = [systemctl("disable", "--now", *UNITS)]
    d = unit_dir()
    for u in UNITS:
        try:
            (d / u).unlink()
        except FileNotFoundError:
            pass
    out.append(systemctl("daemon-reload"))
    return out


def status(cfg):
    return systemctl("is-active", *UNITS)
