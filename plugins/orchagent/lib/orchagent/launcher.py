"""Launch and steer managed sessions: in tmux (see tmux_sessions), or `claude --bg` where tmux is missing."""
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from . import automode, config, mailbox, sessions, store, tmuxctl

log = logging.getLogger(__name__)
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
RC_URL = re.compile(r"https://claude\.ai/code/session_[A-Za-z0-9_-]+")
PERMS = ("auto", "acceptEdits", "plan", "default", "manual", "dontAsk")
# Claude Code's classifier judges ordinary calls, the gate holds the floor, and the user decides what is blocked. The
# config can say otherwise ([sessions] permission).
DEFAULT_PERMISSION = config.Config.session_permission
NOT_TRUSTED = ("Nothing was started: Claude Code doesn't trust {folder} yet, and a session orchAgent starts can't answer "
               "its trust question.{git} In a terminal, run `cd {quoted} && claude` once and accept it. Or let orchAgent trust "
               "folders under a parent you choose: `orchagent setup --trust-root {parent}`. Then retry.")
_agents_cache = {"t": 0, "v": []}

PREAMBLE = """[orchAgent] {user} launched this session from orchAgent Mission Control. You are a MANAGED session.
- Report as you work with `orch` (it is on your PATH):
  - `orch status "<now>"` at each major step; `orch waiting "<what>"` when something is pending
  - `orch ask "<question>"` for decisions (it returns at once; keep working meanwhile)
  - `orch blocked "<need>"` only when fully stopped; `orch done "<outcome>"` when the task is finished
- Later messages that start with "[orchAgent]" come from {user} or the master. "PAUSE & REPORT" means stop safely, report, and wait.
- Don't push, deploy, or delete unmerged work without {user}'s OK; the gate routes those requests. Commit to a feature branch, not main, unless told otherwise.
- You run in Claude Code's auto mode unless you were started in another. A call that its classifier blocks is sent to {user}: don't work around it, carry on with other work. When an "[orchAgent]" message says it was approved, retry the same call, even if Claude Code said that approval can't lift the block.
- Load the orchagent:managed-session skill for the full protocol.

Task from {user}:
"""


class NotTrusted(Exception):
    pass


def preamble(cfg):
    return PREAMBLE.format(user=cfg.user_name)


def _claude(cfg):
    return os.environ.get("ORCH_CLAUDE") or cfg.claude_bin


def env():
    return sessions.without_claude(os.environ)


def run(cfg, args, cwd=None, timeout=60):
    r = subprocess.run([_claude(cfg), *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env(),
                       stdin=subprocess.DEVNULL)
    return r.returncode, ANSI.sub("", (r.stdout or "") + (r.stderr or ""))


def project_dir(cfg, project) -> Path:
    """The project's directory: the first workspace root that holds it."""
    if not project or project.startswith(("/", ".")) or ".." in Path(project).parts:
        raise ValueError(f"no such project: {project}")
    for root in cfg.workspace_roots:
        root = Path(root).resolve()
        d = (root / project).resolve()
        if root in d.parents and d.is_dir():
            return d
    raise ValueError(f"no such project: {project}")


def project_name(cfg, project) -> str:
    """A project given as a path (absolute, or from ~) by its name: the path under its workspace root."""
    if not str(project or "").startswith(("/", "~")):
        return project
    d = Path(os.path.expanduser(project)).resolve()
    for root in cfg.workspace_roots:
        root = Path(root).resolve()
        if root in d.parents and d.is_dir():
            return str(d.relative_to(root))
    raise ValueError(f"no such project: {project} (a folder under {', '.join(map(str, cfg.workspace_roots))})")


def _claude_json() -> Path:
    """Claude Code's global config, where folder trust is kept."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    if d and (Path(d) / ".claude.json").exists():
        return Path(d) / ".claude.json"
    return Path.home() / ".claude.json"


def _git_root(folder):
    """The nearest folder with a `.git`, from this one up, or None. Read here, not asked of git, which would read the
    configuration of a repository that nobody has trusted."""
    return next((p for p in (folder, *folder.parents) if os.path.lexists(p / ".git")), None)


def _main_checkout(root):
    """The main checkout of a git worktree, `root` itself for any other repository. What the folder says of itself proves
    nothing: the main repository has to hold the worktree's entry, and the entry has to name this folder. A bare
    repository's worktree has no main checkout."""
    dot_git = root / ".git"
    try:
        if dot_git.is_symlink() or not dot_git.is_file():
            return root
        prefix, _, path = dot_git.read_text().partition(":")
        if prefix != "gitdir" or not path.strip():
            return root
        entry = Path(os.path.realpath(root / path.strip()))
        # a submodule has no `commondir`
        common = Path(os.path.realpath(entry / (entry / "commondir").read_text().strip()))
        names = os.path.realpath(entry / (entry / "gitdir").read_text().strip())
    except (OSError, ValueError):
        return root
    vouched = common.name == ".git" and entry.parent == common / "worktrees" and names == str(dot_git)
    return common.parent if vouched else root


def trust_folder(directory) -> Path:
    """The folder whose trust decides for this one, which Claude Code's question is about."""
    folder = Path(os.path.realpath(os.path.expanduser(str(directory))))  # it runs in, and records, the real path
    root = _git_root(folder)
    return _main_checkout(root) if root else folder


def is_trusted(directory) -> bool:
    """Won't Claude Code ask? Trust covers the folders below, but not a git repository in them, which has to be trusted
    itself. A worktree goes by its main checkout. (Claude Code's documentation, "Project allow rules and workspace
    trust"; the nested repository also seen in 2.1.356.)"""
    try:
        data = json.loads(_claude_json().read_text())
    except Exception:
        return False
    projects = data.get("projects") or {}
    folder = Path(os.path.realpath(os.path.expanduser(str(directory))))
    root, decides = _git_root(folder), trust_folder(folder)
    if root is None:
        covers = (folder, *folder.parents)
    elif decides != root:
        covers = (decides,)
    else:
        covers = [p for p in (folder, *folder.parents) if p == root or root in p.parents]
    return any((projects.get(str(p)) or {}).get("hasTrustDialogAccepted") for p in covers)


def may_trust(cfg, directory) -> bool:
    """Is the folder inside one of the user's trust_roots (orchAgent's config)? Never home itself or above."""
    p = os.path.realpath(str(directory))
    home = os.path.realpath(str(Path.home()))
    if p == home or home.startswith(p.rstrip("/") + "/") or p == "/":
        return False
    for r in cfg.trust_roots:
        r = os.path.realpath(str(r))
        if r not in ("/", home) and (p == r or p.startswith(r.rstrip("/") + "/")):
            return True
    return False


def untrusted_roots(cfg) -> list:
    """The workspace roots that could be trust roots and aren't: where a launch may be refused."""
    home = os.path.realpath(str(Path.home()))
    out = []
    for r in cfg.workspace_roots:
        real = os.path.realpath(str(r))
        if real != "/" and real != home and not home.startswith(real + "/") and not may_trust(cfg, real):
            out.append(str(r))
    return out


def _trust_parent(cfg, folder):
    """The root to suggest for this folder: its workspace root if that can be one, else the folder itself."""
    return next((r for r in untrusted_roots(cfg) if Path(os.path.realpath(r)) in (folder, *folder.parents)), folder)


def ensure_trusted(cfg, directory) -> bool:
    """Trusted in Claude Code, or made so: a folder under one of the user's trust_roots is marked trusted
    (that folder only, or the repository it belongs to if that is under one too) in Claude Code's config, as accepting
    its trust prompt would. The user opted in by listing the root; a managed session can't (writing orchAgent's config
    is a floor)."""
    if is_trusted(directory):
        return True
    directory = trust_folder(directory)
    if not may_trust(cfg, directory):
        return False
    path = _claude_json()
    import fcntl
    locks = cfg.state_dir / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    with open(locks / "claude-json.lock", "w") as lk:  # one writer at a time (dashboard threads, CLI)
        fcntl.flock(lk, fcntl.LOCK_EX)
        return _mark_trusted(cfg, path, directory)


def _mark_trusted(cfg, path, directory) -> bool:
    if is_trusted(directory):
        return True
    try:
        text = path.read_text()
        data = json.loads(text)
        backup = path.with_name(path.name + ".orchagent-backup")
        if not backup.exists():  # once, before orchAgent first changes it (it holds tokens: owner-only)
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
        key = os.path.realpath(str(directory))
        proj = data.setdefault("projects", {}).setdefault(key, {})
        proj["hasTrustDialogAccepted"] = True
        tmp = path.with_name(f".{path.name}.orchagent.{os.getpid()}.{threading.get_ident()}.{os.urandom(3).hex()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        with open(cfg.state_dir / "trusted.log", "a") as fh:
            fh.write(f"{store.now()} marked trusted in Claude Code: {key}\n")
    except Exception:
        return False
    return is_trusted(directory)


def agents(cfg, max_age=4):
    if time.time() - _agents_cache["t"] > max_age:
        try:
            _, out = run(cfg, ["agents", "--json", "--all"], timeout=20)
            _agents_cache["v"] = json.loads(out[out.index("["):]) if "[" in out else []
        except Exception:
            pass
        _agents_cache["t"] = time.time()
    return _agents_cache["v"]


RC_WINDOW = 180        # how long after a start a Remote Control link is still expected
RC_EVERY = 10          # seconds between two looks at one session's logs
RC_LOGS_TIMEOUT = 8


def rc_pending(e, now) -> bool:
    """Is a Remote Control link still to be expected for this entry: its process was started a moment ago (a
    tmux reopen, a background wake, else the launch), and no link has been read yet."""
    if e.get("kind") not in ("background", "tmux") or not e.get("rc") or e.get("rcUrl") or e.get("status") != "active":
        return False
    # not a tmux entry's wokenAt: a line typed into it sets that too, and starts no new process
    at = e.get("openedAt") if e.get("kind") == "tmux" else e.get("wokenAt")
    return now - (at or store.parse_ts(e.get("createdAt")) or 0) < RC_WINDOW


class RcLinks:
    """The watcher's reading of background sessions' links, which show up in their output shortly after a start.
    Not left to whoever started them: a short `orch` command exits first. (A tmux session's is read off its pane.)"""

    def __init__(self, cfg, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.tried = {}     # entry key -> when its logs were last asked for
        self.looked = {}    # (entry key, wokenAt) -> the link its logs ended with then
        self.thread = None  # `claude logs` may be slow: the watcher doesn't wait for it

    def step(self):
        if self.thread and self.thread.is_alive():
            return
        now = self.clock()
        due = [e for e in sessions.active_entries(self.cfg)
               if e.get("kind") == "background" and e.get("id") and rc_pending(e, now)
               and not 0 <= now - self.tried.get(e["key"], 0) < RC_EVERY]  # (the clock may step back)
        if due:
            self.tried.update({e["key"]: now for e in due})
            self.thread = threading.Thread(target=self._read, args=(due,), daemon=True)
            self.thread.start()

    def _read(self, due):
        for e in due:
            try:
                _, out = run(self.cfg, ["logs", e["id"]], timeout=RC_LOGS_TIMEOUT)
                found = RC_URL.findall(out)  # the last one: the logs can still hold an earlier start's
                # after a wake they may still end with the earlier start's: only once two looks agree
                look = (e["key"], e.get("wokenAt"))
                if found and (not e.get("wokenAt") or self.looked.get(look) == found[-1]):
                    self._store(e, found[-1])
                self.looked[look] = found[-1] if found else None
            except Exception as ex:
                log.warning("Remote Control link of %s: %r", e.get("key"), ex)

    def _store(self, seen, url):
        with sessions.registry(self.cfg) as reg:
            for x in reg:
                # not if it was woken or stopped while its logs were read
                if x.get("key") == seen["key"] and x.get("status") == "active" and not x.get("rcUrl") \
                        and (x.get("id"), x.get("wokenAt")) == (seen["id"], seen.get("wokenAt")):
                    x["rcUrl"] = url


def _start_bg(cfg, cwd, name, prompt, permission, model, rc, resume=None):
    args = ["--bg", "-n", name, "--permission-mode", permission]
    args += automode.args(permission)
    if rc:
        args += ["--remote-control", name]
    if model:
        args += ["--model", model]
    if resume:
        args += ["--resume", resume]
    args.append(prompt)
    code, out = run(cfg, args, cwd=cwd, timeout=90)
    m = re.search(r"backgrounded\s*·\s*([0-9a-f]{6,})", out)
    if not m:
        raise RuntimeError(out.strip()[-600:] or f"claude exited {code}")
    bg = m.group(1)
    sid = None
    for _ in range(20):
        a = next((x for x in agents(cfg, max_age=0) if x.get("id") == bg), None)
        if a and a.get("sessionId"):
            sid = a["sessionId"]
            break
        time.sleep(1)
    return bg, sid


def launch(cfg, project, prompt, name=None, permission=None, model=None, rc=None) -> dict:
    """Start a managed session, in tmux when it is installed. permission and rc None: as the config says."""
    rc = cfg.remote_control if rc is None else bool(rc)
    if tmuxctl.available():
        from . import tmux_sessions
        return tmux_sessions.launch(cfg, project, prompt, name, permission, model, rc)
    return launch_bg(cfg, project, prompt, name, permission, model, rc)


def new_entry(cfg, project, prompt, name, permission, model, rc, kind) -> dict:
    """A registry entry for a session about to start (not registered yet). NotTrusted if it can't run there."""
    project = project_name(cfg, project)
    cwd = project_dir(cfg, project)
    if not ensure_trusted(cfg, cwd):
        folder = trust_folder(cwd)
        raise NotTrusted(NOT_TRUSTED.format(
            folder=folder, quoted=shlex.quote(str(folder)), parent=shlex.quote(str(_trust_parent(cfg, folder))),
            git=" Trust in a parent folder doesn't cover a git repository inside it." if (folder / ".git").exists() else ""))
    permission = permission if permission in PERMS else cfg.session_permission
    name = re.sub(r"[^\w .:-]", "", (name or f"{Path(project).name} task"))[:60] or "orchAgent task"
    return {"key": os.urandom(5).hex(), "id": None, "sessionId": None, "name": name, "project": project,
            "cwd": str(cwd), "kind": kind, "permission": permission, "model": model, "rc": rc,
            "prompt": prompt[:4000], "createdAt": store.now(), "status": "active", "rcUrl": None, "history": []}


def launch_bg(cfg, project, prompt, name=None, permission=None, model=None, rc=True):
    # registered before it starts: its first hook call claims the entry (launchingAt), so it is gated from
    # the start rather than from whenever `claude agents` reports its id
    entry = new_entry(cfg, project, prompt, name, permission, model, rc, "background")
    entry["launchingAt"] = time.time()
    key = entry["key"]
    with sessions.registry(cfg) as reg:
        reg.append(entry)
    try:
        bg, sid = _start_bg(cfg, Path(entry["cwd"]), entry["name"], preamble(cfg) + prompt.strip(),
                            entry["permission"], model, rc)
    except Exception:
        forget(cfg, key)
        raise
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                x["id"] = bg
                if sid:
                    _settle_id(x, sid)
                x["history"].append({"ts": store.now(), "event": "launched", "bg": bg})
                entry = dict(x)
    return entry


def _settle_id(x, sid, old=None):
    """`claude agents` reported the session's id: it wins over an id a hook call adopted by folder (another
    session started in the same folder at the same time could have claimed the entry first). `old` is the
    id it had before a wake: it stays in previousIds."""
    if x.get("sessionId") and x["sessionId"] not in (sid, old):
        x.setdefault("history", []).append({"ts": store.now(), "event": f"id corrected from {x['sessionId']}"})
    if old and old != sid and old not in (x.get("previousIds") or []):
        x.setdefault("previousIds", []).append(old)
    x["sessionId"] = sid
    x.pop("launchingAt", None)
    x.pop("launchingCwd", None)


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _project_key(path) -> str:
    """The name Claude Code gives a folder's directory under ~/.claude/projects."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _recent_cwds(transcript, tail=262144):
    """The working directories a transcript records, most recent first (read from its end)."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - tail))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    seen = []
    for line in reversed(lines):
        try:
            cwd = json.loads(line).get("cwd")
        except (ValueError, AttributeError):
            continue
        if isinstance(cwd, str) and cwd not in seen:
            seen.append(cwd)
    return seen


def resume_dir(session_id, saved_cwd, roots=(), trusted=None):
    """The folder `claude --resume` must run in to find this conversation: the one its transcript is filed
    under. A session that moved into a worktree is filed under the worktree, not the folder it was launched
    from. Only the saved folder or one inside `roots` (the project's directory), and trusted, qualifies: a
    project key is lossy and a transcript records wherever the session went. None when nothing qualifies
    (resuming would start a blank session)."""
    if not session_id or not re.fullmatch(r"[\w-]+", session_id):
        return None
    saved = os.path.realpath(str(saved_cwd))
    bases = [saved] + [os.path.realpath(str(r)) for r in roots]

    def ok(cwd):
        p = os.path.realpath(cwd)
        # where it may resume first; only then trusted (ensure_trusted may write Claude Code's config)
        return os.path.isdir(p) and any(p == b or p.startswith(b.rstrip("/") + "/") for b in bases) \
            and (trusted or is_trusted)(p)
    hits = sorted((_claude_home() / "projects").glob(f"*/{session_id}.jsonl"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for t in hits:
        for cwd in _recent_cwds(t) + [str(saved_cwd)]:
            if _project_key(cwd) == t.parent.name and ok(cwd):
                return os.path.realpath(cwd)
    return None


def _worktrees(repo):
    """The folders of a repo's git worktrees (`git worktree list`), sibling ones included."""
    if not repo or not os.path.isdir(str(repo)):
        return []
    try:
        out = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(l[9:]) for l in out.splitlines() if l.startswith("worktree ")][:50]


def find(cfg, key):
    with sessions.registry(cfg, write=False) as reg:
        return next((e for e in reg if e.get("key") == key), None)


def agent_state(cfg, entry):
    return next((x for x in agents(cfg) if x.get("sessionId") and x.get("sessionId") == entry.get("sessionId")), None) \
        or next((x for x in agents(cfg) if entry.get("id") and x.get("id") == entry.get("id")), None)


def message(cfg, key, text, kind="message", sender="user", interrupt=False):
    """Mailbox delivery. A busy session gets it at the end of its turn. An idle background session is resumed
    with the message, so it starts on it right away. With interrupt=True a busy background session is stopped
    and resumed with the message too (the master redirecting work in progress). A tmux session keeps running
    either way: see tmux_sessions.deliver."""
    e = find(cfg, key)
    if not e or not e.get("sessionId"):
        raise ValueError("unknown or not-yet-started session")
    if kind == "notice":
        sender = "master"
    mailbox.post(cfg, e["sessionId"], text, sender=sender, kind=kind)
    if e.get("kind") == "tmux":
        from . import tmux_sessions
        return tmux_sessions.deliver(cfg, key, interrupt=interrupt)
    if e.get("kind") != "background":
        return {"delivery": "mailbox (next turn boundary)"}
    lock = _wake_lock(cfg, key)
    if lock is None:
        # another process is waking it right now: this message is in the mailbox, delivered at its next turn
        return {"delivery": "queued; the session is being woken already and gets this at its next turn end"}
    try:
        return _deliver(cfg, key, interrupt)
    finally:
        lock.close()


START_GRACE = 60  # `claude agents` may not list a session it just started for a moment
START_WINDOW = 600  # after this, a start that never ran a turn is taken as failed


def _turn_started_since(cfg, e, t):
    """Has any of the session's ids started a turn since time t?"""
    for sid in sessions.lineage(e):
        at = store.parse_ts(sessions.live_get(cfg, sid).get("turnStartedAt"))
        if at and at >= t - 1:
            return True
    return False


def _starting(cfg, e, a):
    """Was it just launched or woken, with its first turn not started yet? Its prompt (a message, if it was
    woken) lives only in that `claude --bg` process until the turn starts: stopping it now loses the message,
    and its hooks still report the old session idle. Running, or too new for `claude agents` to show, counts."""
    t = e.get("wokenAt") or store.parse_ts(e.get("createdAt"))
    if not t or time.time() - t > START_WINDOW or _turn_started_since(cfg, e, t):
        return False
    return bool(a and a.get("pid")) or time.time() - t < START_GRACE


def resume_cwd(cfg, e):
    """The folder to resume a managed session in, or None (see resume_dir)."""
    try:
        roots = [project_dir(cfg, e.get("project"))]
    except ValueError:
        roots = []
    roots += _worktrees(roots[0] if roots else e.get("cwd"))  # a session may have moved into a sibling worktree
    return resume_dir(e["sessionId"], e["cwd"], roots, trusted=lambda p: ensure_trusted(cfg, p))


def _deliver(cfg, key, interrupt):
    e = find(cfg, key)  # again, under the wake lock: a wake that just finished may have changed its id
    a = agent_state(cfg, e)
    if _starting(cfg, e, a):
        mailbox.gather(cfg, sessions.lineage(e), e["sessionId"])
        return {"delivery": "queued; the session was just started or woken and hasn't begun its turn yet. It "
                            "gets this when that turn ends (not restarting it now: that would lose the message "
                            "it was started with)"}
    state = sessions.live_get(cfg, e["sessionId"]).get("state") or (a or {}).get("status")
    if state == "busy" and not interrupt:
        return {"delivery": "queued; delivered when its current turn ends"}
    cwd = resume_cwd(cfg, e)
    if not cwd:
        # resuming from the wrong folder starts a blank session and the message is lost: leave it queued
        return {"delivery": "left in its mailbox: can't find this session's conversation to resume it "
                            "(not starting a blank session)", "resumed": False}
    return _wake(cfg, key, e, cwd, a, state)


def _wake_lock(cfg, key):
    """One wake per session at a time (two would start two `claude --bg` on the same conversation)."""
    import fcntl
    d = cfg.state_dir / "locks"
    d.mkdir(parents=True, exist_ok=True)
    fh = open(d / f"wake-{re.sub(r'[^\w-]', '', key)}.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _wake(cfg, key, e, cwd, a, state):
    if a and a.get("pid"):
        run(cfg, ["stop", a["id"]], timeout=30)
        time.sleep(1.5)
    # mail an earlier wake was started with, if that start never ran a turn (it died or was stopped): sent again
    carried = [] if not e.get("wokenAt") or _turn_started_since(cfg, e, e["wokenAt"]) else e.get("wakeMail") or []
    mail = carried + mailbox.take(cfg, e["sessionId"])
    with sessions.registry(cfg) as reg:  # the resumed session's first hook call claims the entry
        for x in reg:
            if x.get("key") == key:
                x["launchingAt"], x["launchingCwd"] = time.time(), cwd
                x["wokenAt"], x["wakeMail"] = time.time(), mail
    try:
        bg, sid = _start_bg(cfg, cwd, e["name"], mailbox.format(cfg, mail), e.get("permission") or "default",
                            e.get("model"), e.get("rc", True), resume=e["sessionId"])
    except Exception:
        for m in mail:  # the resume failed: the messages go back, undelivered
            mailbox.post(cfg, e["sessionId"], m.get("text", ""), sender=m.get("from") or m.get("sender") or "user",
                         kind=m.get("kind") or "message")
        with sessions.registry(cfg) as reg:
            for x in reg:
                if x.get("key") == key:
                    for f in ("launchingAt", "launchingCwd", "wokenAt", "wakeMail"):
                        x.pop(f, None)
                    x["rcUrl"] = None  # its process was stopped
        raise
    old_ids = set()
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                x["id"] = bg
                if cwd != x.get("cwd"):  # it moved (into a worktree): resume from there next time too
                    x.setdefault("launchCwd", x.get("cwd"))
                    x["cwd"] = cwd
                if sid:
                    # the resumed session may have a new id (or a hook call already adopted it): the registry
                    # follows it, and the gate, mailbox and notices resolve old ids through previousIds
                    _settle_id(x, sid, old=e["sessionId"])
                old_ids = sessions.lineage(x) - {x.get("sessionId")}
                x["rcUrl"] = None
                x["status"] = "active"
                x.setdefault("history", []).append({"ts": store.now(), "event": "woken with message", "bg": bg})
    for old in old_ids:  # mail that reached an old id (a notice addressed by a queue item's sessionId)
        if sid:
            mailbox.move(cfg, old, sid)
    return {"delivery": ("interrupted and " if state == "busy" else "") + "session resumed with your message"}


def stop(cfg, key):
    e = find(cfg, key)
    if not e:
        raise ValueError("unknown session")
    if e.get("kind") == "tmux":
        from . import tmux_sessions
        tmux_sessions.stop(cfg, key)
        return {"ok": True}
    a = agent_state(cfg, e)
    if e.get("kind") == "background" and a:
        run(cfg, ["stop", a["id"]], timeout=30)
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                x["status"] = "stopped"
                sessions.release(cfg, x)
                x.setdefault("history", []).append({"ts": store.now(), "event": "stopped"})
    return {"ok": True}


def forget(cfg, key):
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                x["status"] = "removed"
                x["closing"] = x.get("kind") == "tmux"
                sessions.release(cfg, x)
    from . import tmux_sessions
    tmux_sessions.close_released(cfg, key)
    return {"ok": True}


def overview(cfg):
    """Registry entries enriched with live hook data and `claude agents` state (for the dashboard). Retired ones
    are left out: they are no longer overseen, and show again if they join again."""
    with sessions.registry(cfg, write=False) as reg:
        entries = [dict(e) for e in reg if e.get("status") not in ("removed", "retired")]
    missing = {e["desktopId"]: e for e in entries if e.get("desktopId") and not e.get("sessionId")}
    if missing:
        for cli_id, desk in sessions.desktop_cli_ids(set(missing)).items():
            missing[desk]["sessionId"] = cli_id
    for e in entries:
        a = agent_state(cfg, e) if (e.get("sessionId") or e.get("id")) and e.get("kind") == "background" else None
        e["agent"] = {k: a.get(k) for k in ("id", "status", "state", "pid")} if a else None
        if e.get("kind") == "tmux":
            e["running"] = tmuxctl.exists(e["tmux"])
        e["rcPending"] = rc_pending(e, time.time()) and e.get("running", True)
        e["live"] = sessions.live_get(cfg, e.get("sessionId")) or None
        e["autoOff"] = automode.missing(e, e["live"] or {})
        e["pendingMail"] = len(mailbox.pending(cfg, e["sessionId"])) if e.get("sessionId") else 0
    return entries
