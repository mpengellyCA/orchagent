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
GIT = (r"^git\s+(?:(?:-C|-c|--git-dir|--work-tree|--namespace|--exec-path|--config-env)(?:\s+|=)\S+\s+"
       r"|--?[\w-]+(?:=\S+)?\s+)*")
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
_KEYWORDS = re.compile(r"^(\{|\(|!|then|do|else|elif|if|while|until|time|nohup|exec|command|builtin)(\s+|$)")
_WRAPPERS = [
    re.compile(r"^env(\s+(-u\s*\S+|-[iS0v]+|--[\w-]+(=\S+)?))*\s+"),
    re.compile(r"^nice(\s+(-n\s*-?\d+|-\d+|--adjustment=\S+))*\s+"),
    re.compile(r"^ionice(\s+(-[cnp]\s*\S+|-t))*\s+"),
    re.compile(r"^timeout(\s+(-[sk]\s*\S+|--[\w-]+(=\S+)?|-v))*\s+\S+\s+"),
    re.compile(r"^xargs(\s+(-[0rtpx]+|-[nIPLdEs]\s*\S+|--[\w-]+(=\S+)?))*\s+"),
    re.compile(r"^watch(\s+(-[ndg]\s*\S+|-\w+|--[\w-]+(=\S+)?))*\s+"),
    re.compile(r"^stdbuf(\s+-\S+)*\s+"),
    re.compile(r"^(unbuffer|chronic|flock\s+\S+)\s+"),
]
_TRAILERS = re.compile(r"(\s*(\}|\)|fi|done|esac))+\s*$")
_SHELL_C = re.compile(r"^(?:ba|z|da|k)?sh\s+(?:-\w+\s+)*-\w*c\w*\s+(?:--\s+)?(.+)$", re.S)
_SUDO = re.compile(r"^(sudo|doas|run0)(\s+-\S+(\s+\S+)?)*?\s+(?=[^-\s])")
_SUBST = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


def _first_word(seg):
    """Normalise the command word: strip quotes and a leading backslash, and drop a directory prefix."""
    m = re.match(r"""^(["']?)\\?([^\s"']+)\1(?=\s|$)""", seg)
    if not m:
        return seg
    word = m.group(2)
    if "/" in word and not word.endswith("/"):
        word = word.rsplit("/", 1)[1] or word
    return word + seg[m.end():]


def _strip(seg):
    seg = _TRAILERS.sub("", seg).strip()
    while True:
        new = _first_word(seg)
        new = _ASSIGN.sub("", new, count=1)
        new = _KEYWORDS.sub("", new, count=1)
        for w in _WRAPPERS:
            new = w.sub("", new, count=1)
        new = new.strip()
        if new == seg:
            return seg
        seg = new


# a heredoc: <<WORD, <<-WORD, <<'WORD', <<"WORD"; its body runs to a line holding only WORD
_HEREDOC = re.compile(r"""<<(-?)[ \t]*(['"]?)([A-Za-z_][\w.-]*)\2([^\n]*)\n""")
# commands that only read a heredoc body as text (a report, a message, file contents)
_TEXT_SINKS = {"orch", "cat", "tee", "git", "gh"}


def _drop_text_heredocs(command):
    """Remove heredoc bodies that a text-reading command consumes, so the words in a report or a commit message
    aren't matched as commands. A body stays when it goes to anything else (bash, ssh, python, sudo tee …) or
    when the line pipes onward (`cat <<EOF | bash`). Quoting is tracked the way bash does it: a `<<` inside
    quotes is text (and the lines after it are commands), but one inside `"$( … )"` is a real heredoc."""
    out, last, i, n = [], 0, 0, len(command)
    stack = ["n"]  # n: normal, s: '…', d: "…", c: $( … )
    skip_at = skip_to = None
    while i < n:
        if i == skip_at:  # reached the heredoc's body: jump past its terminator line
            i, skip_at = skip_to, None
            continue
        c, top = command[i], stack[-1]
        if top == "s":
            if c == "'":
                stack.pop()
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if command.startswith("$(", i):
            stack.append("c")
            i += 2
            continue
        if top == "d":
            if c == '"':
                stack.pop()
            i += 1
            continue
        if c in "'\"":
            stack.append("s" if c == "'" else "d")
        elif c == ")" and top == "c":
            stack.pop()
        elif command.startswith("<<<", i):  # a here-string, not a heredoc
            i += 3
            continue
        elif command.startswith("<<", i) and skip_at is None:
            m = _HEREDOC.match(command, i)
            if m:
                dash, word, rest = m.group(1), m.group(3), m.group(4)
                end = re.compile(r"^" + (r"\t*" if dash else "") + re.escape(word) + r"[ \t]*$", re.M) \
                    .search(command, m.end())
                if not end:
                    break  # unterminated: leave it, and everything after, as is
                prefix = command[command.rfind("\n", 0, i) + 1:i]
                words = _strip(re.split(r"\$\(|`|\|\||&&|[;|&(]", prefix)[-1].strip()).split()
                head = words[0].rsplit("/", 1)[-1] if words else ""
                if head in _TEXT_SINKS and "|" not in rest.replace("||", ""):
                    out.append(command[last:m.end()])
                    last = end.start()
                skip_at, skip_to = m.end(), end.end()
            i += 2
            continue
        i += 1
    out.append(command[last:])
    return "".join(out)


def segments(command: str) -> list:
    """Every simple command in `command`, looking through bash -c, eval, sudo, env, timeout, xargs, watch,
    nice and time wrappers, shell keywords and command substitutions."""
    out = []
    command = _drop_text_heredocs(command or "")
    for m in _SUBST.finditer(command):
        out.extend(segments(m.group(1) if m.group(1) is not None else m.group(2)))
    for seg in _split(command):
        seg = _strip(seg)
        if not seg:
            continue
        m = _SHELL_C.match(seg)
        if m:
            try:
                inner = shlex.split(m.group(1))[0]
            except (ValueError, IndexError):
                inner = m.group(1).strip("'\"")
            out.extend(segments(inner))
            continue
        if re.match(r"^eval(\s|$)", seg):
            rest = seg[4:].strip()
            try:
                rest = " ".join(shlex.split(rest))
            except ValueError:
                pass
            out.extend(segments(rest))
            continue
        out.append(seg)
        m = _SUDO.match(seg)
        if m:
            out.extend(segments(seg[m.end():]))
    return out


# ---------------------------------------------------------------- policy rules

def _placeholders(cfg):
    esc = lambda p: re.escape(os.path.realpath(str(p)))
    return {"{home}": re.escape(str(Path.home())), "{git}": GIT, "{state_dir}": esc(cfg.state_dir),
            "{policy_dir}": esc(cfg.policy_dir), "{port}": str(cfg.port),
            "{config_path}": esc(cfg.path) if cfg.path else "(?!)"}


def _compile(pattern, ph):
    for k, v in ph.items():
        pattern = pattern.replace(k, v)
    return re.compile(pattern)


def _load_rules_file(path, cfg):
    raw = tomllib.loads(Path(path).read_text())
    rules = []
    for r in raw.get("rule", []):
        rules.append({
            "name": r["name"], "category": r["category"],
            "tool": re.compile(r"^(" + r.get("tool", "Bash") + r")$"),
            "pattern": _compile(r.get("pattern", ""), _placeholders(cfg)) if "pattern" in r else None,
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
            key = (str(path), path.stat().st_mtime, tuple(sorted(_placeholders(cfg).items())))
        except OSError:
            continue
        if key not in _cache:
            try:
                _cache[key] = _load_rules_file(path, cfg)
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


def _targets(words):
    """The paths a deleting command touches, or None if it doesn't delete."""
    cmd, args = words[0], words[1:]
    plain = [a for a in args if not a.startswith("-")]
    if cmd in ("rm", "rmdir", "shred", "unlink", "mv"):
        return plain
    if cmd == "truncate":
        out, skip = [], False
        for a in args:
            if skip:
                skip = False
            elif a in ("-s", "--size", "-r", "--reference"):
                skip = True
            elif not a.startswith("-"):
                out.append(a)
        return out
    if cmd == "find":
        if not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args):
            return None
        out = []
        for a in args:
            if a.startswith(("-", "(", "!")):
                break
            out.append(a)
        return out or ["."]
    if cmd == "rsync":
        if not any(a.startswith(("--delete", "--remove-source-files")) for a in args):
            return None
        local = [a for a in plain if not re.match(r"^[^/]*:", a)]
        return local
    return None


def _delete_outside(seg, cwd, top=None):
    """A deleting command with a target outside the session's repo (or the repo root itself, for rm/mv)."""
    try:
        words = shlex.split(seg)
    except ValueError:
        words = seg.split()
    if not words:
        return False
    targets = _targets(words)
    if not targets:
        return False
    top = os.path.realpath(top or _git_toplevel(cwd or "/"))
    root_ok = words[0] in ("find", "rsync")  # `find . -delete` works inside the repo root
    for t in targets:
        if "$" in t or "`" in t:
            return True  # can't tell where it points: treat as outside
        p = os.path.realpath(os.path.join(cwd or "/", os.path.expanduser(t)))
        if (p == top and not root_ok) or (p != top and not p.startswith(top.rstrip("/") + "/")):
            return True
    return False


def _branch_ok(rule, branch):
    w = rule["when_branch_default"]
    if w is None:
        return True
    is_default = branch in DEFAULT_BRANCHES
    return is_default if w else not is_default


def _classify(rs, tool, subject, cwd, branch, top=None):
    """The first matching rule per category for one subject, most severe category first."""
    for cat in ("deny", "floor", "allow"):
        for r in rs:
            if r["category"] != cat or not r["tool"].match(tool) or not _branch_ok(r, branch):
                continue
            if r["check"] == "delete_outside":
                if tool == "Bash" and _delete_outside(subject, cwd, top):
                    return Verdict(cat, r["name"])
                continue
            if r["pattern"] is not None and r["pattern"].search(subject):
                return Verdict(cat, r["name"])
    return Verdict("judge", "judge")


def _file_subjects(tool, tool_input):
    keys = FILE_KEYS + (("pattern",) if tool == "Glob" else ()) + (("glob",) if tool == "Grep" else ())
    subs = [os.path.expanduser(str(tool_input[k])) for k in keys if (tool_input or {}).get(k)]
    return subs or [""]


_CD = re.compile(r"^(cd|pushd)(\s+(\S+))?\s*$")
_GIT_C = re.compile(r"^git\s+(?:-c\s+\S+\s+|--[\w-]+(?:=\S+)?\s+)*-C\s+(\S+)")
_SWITCH_DEFAULT = re.compile(GIT + r"(switch|checkout)\s+(?:-\S+\s+)*(main|master)\b")


def _git_branch(d):
    for args in (["symbolic-ref", "--short", "-q", "HEAD"], ["rev-parse", "--abbrev-ref", "HEAD"]):
        try:
            r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            return None
    return None


def _unquote(s):
    try:
        return shlex.split(s)[0]
    except (ValueError, IndexError):
        return s


def evaluate(cfg, project, tool, tool_input, cwd, branch) -> Verdict:
    rs = rules(cfg)
    deleg_cache = {}

    def delegs(proj):
        if proj not in deleg_cache:
            deleg_cache[proj] = list_delegations(cfg, proj) if proj else []
        return deleg_cache[proj]

    home_real = os.path.realpath(cwd) if cwd else None
    top = _git_toplevel(cwd) if cwd and tool == "Bash" else None
    worst = None
    if tool == "Bash":
        cur_dir, cur_branch = cwd, branch
        items = []
        for seg in segments(str((tool_input or {}).get("command", ""))) or [""]:
            m = _CD.match(seg)
            if m:
                target = _unquote(m.group(3)) if m.group(3) else str(Path.home())
                if "$" in target or "`" in target:
                    cur_dir, cur_branch = None, None  # unknown directory from here on
                elif cur_dir is not None:
                    cur_dir = os.path.realpath(os.path.join(cur_dir, os.path.expanduser(target)))
                    cur_branch = branch if cur_dir == home_real else _git_branch(cur_dir)
                items.append((seg, cur_dir, cur_branch))
                continue
            seg_dir, seg_branch = cur_dir, cur_branch
            g = _GIT_C.match(seg)
            if g:
                d = _unquote(g.group(1))
                seg_dir = None if "$" in d else os.path.realpath(os.path.join(cur_dir or "/", os.path.expanduser(d)))
                seg_branch = _git_branch(seg_dir) if seg_dir else None
            if _SWITCH_DEFAULT.search(seg):
                cur_branch = _SWITCH_DEFAULT.search(seg).group(2)
            items.append((seg, seg_dir, seg_branch))
    else:
        items = [(s, cwd, branch) for s in _file_subjects(tool, tool_input)]
    for subj, d, br in items:
        v = _classify(rs, tool, subj, d or cwd, br, top)
        if v.category == "floor":
            # a delegation applies to the repo the command acts on, not to where the session sits
            if d is None:
                proj = None
            elif home_real and os.path.realpath(d) == home_real:
                proj = project
            else:
                proj = cfg.project_of(d)
            floor_name = v.rule.split(":", 1)[-1]
            dl = next((x for x in delegs(proj) if floor_name in (x.get("allow_floor") or [])), None)
            if dl:
                v = Verdict("allow", f"delegated:{dl['id']}")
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
