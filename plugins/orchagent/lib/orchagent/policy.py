"""Policy classifier: allow / floor / deny / judge, plus per-project delegations.

Fast and stdlib-only: it runs in the PreToolUse hook of every managed session.
"""
import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import store

TEMPLATE = Path(__file__).resolve().parent.parent.parent / "templates" / "policy.default.toml"
SEVERITY = {"allow": 0, "judge": 1, "floor": 2, "deny": 3}
DEFAULT_BRANCHES = ("main", "master")
GIT = r"^git\s+(?:-[Cc]\s+\S+\s+|--[\w-]+(?:=\S+)?\s+)*"
FILE_KEYS = ("file_path", "notebook_path", "path")


@dataclass(frozen=True)
class Verdict:
    category: str
    rule: str


# ---------------------------------------------------------------- command segmentation

def _split(command):
    """Split on unquoted && || ; | & and newlines."""
    out, cur, i, q = [], [], 0, None
    s = command
    while i < len(s):
        c = s[i]
        if q:
            cur.append(c)
            if c == "\\" and q == '"' and i + 1 < len(s):
                cur.append(s[i + 1])
                i += 1
            elif c == q:
                q = None
        elif c in "'\"":
            q = c
            cur.append(c)
        elif c == "\\" and i + 1 < len(s):
            cur.append(c + s[i + 1])
            i += 1
        elif c in ";|&\n":
            out.append("".join(cur))
            cur = []
            if i + 1 < len(s) and s[i + 1] == c and c in "|&":
                i += 1
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return [p.strip() for p in out if p.strip()]


_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+")
_WRAPPERS = re.compile(r"^(time|nohup|exec|command|builtin|nice(\s+-n\s*-?\d+)?|stdbuf(\s+-\S+)*)\s+")
_ENV = re.compile(r"^env(\s+-\S+)*\s+")
_SHELL_C = re.compile(r"^(?:/\S*/)?(?:ba|z|da)?sh\s+(?:-\w+\s+)*-\w*c\w*\s+(.+)$", re.S)
_SUDO = re.compile(r"^(sudo|doas|run0)(\s+-\S+(\s+\S+)?)*?\s+(?=[^-\s])")


def _strip(seg):
    while True:
        new = _ASSIGN.sub("", seg, count=1)
        new = _WRAPPERS.sub("", new, count=1)
        new = _ENV.sub("", new, count=1)
        new = new.lstrip("( ").rstrip(") ") if new.startswith("(") else new
        if new == seg:
            return seg
        seg = new


def segments(command: str) -> list:
    """Every simple command in `command`, looking through bash -c, sudo, env and time wrappers."""
    out = []
    for seg in _split(command or ""):
        seg = _strip(seg)
        m = _SHELL_C.match(seg)
        if m:
            try:
                inner = shlex.split(m.group(1))[0]
            except (ValueError, IndexError):
                inner = m.group(1).strip("'\"")
            out.extend(segments(inner))
            continue
        out.append(seg)
        m = _SUDO.match(seg)
        if m:
            out.extend(segments(seg[m.end():]))
    return out


# ---------------------------------------------------------------- policy rules

def _compile(pattern):
    home = re.escape(str(Path.home()))
    return re.compile(pattern.replace("{home}", home).replace("{git}", GIT))


def _load_rules_file(path):
    raw = tomllib.loads(Path(path).read_text())
    rules = []
    for r in raw.get("rule", []):
        rules.append({
            "name": r["name"], "category": r["category"],
            "tool": re.compile(r"^(" + r.get("tool", "Bash") + r")$"),
            "pattern": _compile(r.get("pattern", "")) if "pattern" in r else None,
            "check": r.get("check"),
            "when_branch_default": r.get("when_branch_default"),
        })
        if r["category"] not in SEVERITY:
            raise ValueError(f"bad category {r['category']!r}")
    return rules


_cache = {}


def rules(cfg):
    user = cfg.policy_dir / "policy.toml"
    for path in (user, TEMPLATE):
        try:
            key = (str(path), path.stat().st_mtime)
        except OSError:
            continue
        if key not in _cache:
            try:
                _cache[key] = _load_rules_file(path)
            except Exception:
                continue  # a broken user policy falls back to the shipped default
        return _cache[key]
    return []


def _git_toplevel(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           timeout=2)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return cwd


def _delete_outside(seg, cwd):
    try:
        words = shlex.split(seg)
    except ValueError:
        words = seg.split()
    if not words or words[0] not in ("rm", "rmdir", "shred", "unlink"):
        return False
    targets = [w for w in words[1:] if not w.startswith("-")]
    if not targets:
        return False
    top = os.path.realpath(_git_toplevel(cwd or "/"))
    for t in targets:
        if "$" in t or "`" in t:
            return True  # can't tell where it points: treat as outside
        p = os.path.expanduser(t)
        p = os.path.realpath(os.path.join(cwd or "/", p))
        if p != top and not p.startswith(top.rstrip("/") + "/"):
            return True
        if p == top:
            return True  # deleting the whole repo
    return False


def _branch_ok(rule, branch):
    w = rule["when_branch_default"]
    if w is None:
        return True
    is_default = branch in DEFAULT_BRANCHES
    return is_default if w else not is_default


def _classify(rs, tool, subject, cwd, branch):
    """The first matching rule per category for one subject, most severe category first."""
    for cat in ("deny", "floor", "allow"):
        for r in rs:
            if r["category"] != cat or not r["tool"].match(tool) or not _branch_ok(r, branch):
                continue
            if r["check"] == "delete_outside":
                if tool == "Bash" and _delete_outside(subject, cwd):
                    return Verdict(cat, r["name"])
                continue
            if r["pattern"] is not None and r["pattern"].search(subject):
                return Verdict(cat, r["name"])
    return Verdict("judge", "judge")


def _subjects(tool, tool_input):
    if tool == "Bash":
        return segments(str((tool_input or {}).get("command", ""))) or [""]
    for k in FILE_KEYS:
        if (tool_input or {}).get(k):
            return [os.path.expanduser(str(tool_input[k]))]
    return [""]


def evaluate(cfg, project, tool, tool_input, cwd, branch) -> Verdict:
    rs = rules(cfg)
    delegs = list_delegations(cfg, project) if project else []
    worst = None
    for subj in _subjects(tool, tool_input):
        v = _classify(rs, tool, subj, cwd, branch)
        if v.category == "floor":
            floor_name = v.rule.split(":", 1)[-1]
            d = next((d for d in delegs if floor_name in (d.get("allow_floor") or [])), None)
            if d:
                v = Verdict("allow", f"delegated:{d['id']}")
        if worst is None or SEVERITY[v.category] > SEVERITY[worst.category]:
            worst = v
    return worst


def floor_names(cfg):
    return sorted({r["name"].split(":", 1)[-1] for r in rules(cfg) if r["category"] == "floor"})


def summary(cfg) -> str:
    """One line per rule, for the judge's prompt."""
    return "\n".join(f"- {r['name']} ({r['category']}, tool {r['tool'].pattern[2:-2]})" for r in rules(cfg))


# ---------------------------------------------------------------- delegations

def _deleg_path(cfg):
    return cfg.policy_dir / "delegations.json"


def add_delegation(cfg, project, rule, allow_floor=()) -> dict:
    allow_floor = [a.strip().removeprefix("floor:") for a in (allow_floor or []) if a.strip()]
    with store.locked(_deleg_path(cfg), []) as ds:
        n = max([int(d["id"][1:]) for d in ds if str(d.get("id", ""))[1:].isdigit()] or [0]) + 1
        d = {"id": f"d{n}", "project": project, "rule": rule, "allow_floor": allow_floor, "createdAt": store.now()}
        ds.append(d)
        return dict(d)


def list_delegations(cfg, project=None) -> list:
    ds = store.read(_deleg_path(cfg), [])
    return [d for d in ds if not d.get("revoked") and (project is None or d.get("project") == project)]


def revoke_delegation(cfg, id) -> dict:
    with store.locked(_deleg_path(cfg), []) as ds:
        for d in ds:
            if d.get("id") == id and not d.get("revoked"):
                d["revoked"] = True
                d["revokedAt"] = store.now()
                return dict(d)
    raise KeyError(f"no active delegation {id}")
