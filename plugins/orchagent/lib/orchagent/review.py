"""Code a session changed runs when it runs tests, builds or installs dev dependencies.

The policy allows `pytest`, `make`, `npm test`, `pip install -e .` … because the commands themselves are routine.
What they execute is the repo's code, and a managed session may have just written it. So before such a run is
allowed by policy, the code added since the gate first saw the repo must pass the same guards a command does:

- command lines (Makefile recipes, shell scripts, package.json/composer.json scripts) must each be allowed by
  the policy, exactly as if the session had typed them;
- other code must not match a deny or floor rule (in a line, a string, or a list of strings such as
  ["git", "push"]) and must not reach for process execution, the network, dynamic code, obfuscation or paths
  outside the repo.

Anything flagged sends the run to the master with the flagged lines. An approval covers those files' contents
exactly as they were shown; a later change is checked again. Clean files are remembered by content hash.

Static checks raise the bar, they don't prove code safe: the master sees what they flag, nothing else.
"""
import glob
import hashlib
import itertools
import json
import os
import re
import subprocess
import time
from collections import Counter

from . import policy, sessions, store

RUNNER_RULES = {"allow:tests", "allow:build", "allow:dev-deps"}


def runs_code(v):
    """Does a command that may run, at once or when it is approved, run a test or build? Any of its segments may
    (`cd x && pytest`, `pytest && git push`)."""
    return v.category in ("allow", "judge", "floor") and bool(RUNNER_RULES & ({v.rule} | set(v.allows)))


def runner_only(v):
    """Allowed, and nothing in it but runs, cd and shell syntax: what it writes came from checked code.
    (`pytest --version && cat > node_modules/x.js` writes a file that no run produced.)"""
    rules = {v.rule} | set(v.allows)
    return v.category == "allow" and rules <= RUNNER_RULES | {"allow:nav", "allow:shell-syntax"}
RULE = "judge:unreviewed-code"
BUDGET = 3.0            # seconds for one check; past it the run goes to the master
MAX_LINE = 2000         # characters kept of a flagged line
MAX_REPORT = 64 * 1024  # bytes of flagged lines kept for one run
MAX_NAME = 200          # characters of a script or file name in a reason
MAX_ENTRIES, FILE_ENTRIES = 200, 5  # flagged lines listed for one repo, and for one file in it
MAX_TEXT = 2_000_000    # bytes of added code to scan
MAX_COMMANDS = 40       # changed command lines to evaluate
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

CODE = re.compile(
    r"\.(py|pyi|pyx|pth|js|mjs|cjs|jsx|ts|tsx|mts|cts|vue|svelte|go|rs|rb|rake|php|phpt|inc|sh|bash|zsh|fish|pl|pm|"
    r"t|lua|java|kt|kts|scala|groovy|gradle|c|cc|cpp|cxx|h|hh|hpp|cs|fs|swift|m|mm|ex|exs|erl|r|jl|dart|zig|nim|"
    r"ps1|psm1|bat|cmd|mk|cmake|ninja|toml|cfg|ini|json|jsonc|ya?ml|xml|dist|lock|env)$"
    r"|(^|/)(Makefile|GNUmakefile|makefile|Dockerfile|Containerfile|Rakefile|Gemfile|Justfile|justfile|Taskfile|"
    r"CMakeLists\.txt|BUILD|BUILD\.bazel|WORKSPACE|Vagrantfile|\.babelrc|\.npmrc|\.yarnrc|\.envrc|\.pre-commit\S*)$",
    re.I)
MAKE_FILE = re.compile(r"(^|/)(Makefile|GNUmakefile|makefile)$|\.mk$", re.I)
JUST_FILE = re.compile(r"(^|/)(Justfile|justfile|\.justfile)$")
SHELL_FILE = re.compile(r"\.(sh|bash|zsh)$", re.I)
# make/just run or expand these themselves, before any shell sees the line: they can't be read as bash
MAKE_EXPANDS = re.compile(r"\$[^$]|\$$|!=|^\s*(-?include|sinclude|define|export|unexport|vpath|override)\b"
                          r"|^\s*(SHELL|\.SHELLFLAGS|MAKESHELL|\.RECIPEPREFIX|MAKEFLAGS|\.ONESHELL)\b")
JUST_EXPANDS = re.compile(r"\{\{|`|^\s*set\s|^\s*export\s|^\s*import\s|^\s*mod\s|^\s*!include")
COMMAND_FILE = re.compile(r"(^|/)(Makefile|GNUmakefile|makefile|Justfile|justfile)$|\.(mk|sh|bash|zsh)$", re.I)
SCRIPTS_FILE = re.compile(r"(^|/)(package|composer)\.json$")
# loaded or run by a test/build run, and not text the scan can read
BINARY = re.compile(r"\.(pyc|pyo|so|so\.\d[\d.]*|dylib|dll|exe|node|wasm|jar|class|war|egg|whl|a|o|bin|elc|beam)$", re.I)
MAX_IGNORED = 200  # changed files outside git's view per check; more (an install, say) goes to the master once

CAPS = [
    ("runs a process", re.compile(
        r"\bsubprocess\b|\bos\.(system|popen|exec\w*|spawn\w*|fork\w*|posix_spawn\w*)\b|\bpty\.|\bcommands\.get"
        r"|\bchild_process\b|\bexec(File)?Sync\b|\bspawn(Sync)?\s*\(|\bexeca\b|\bshelljs\b|\bzx\b"
        r"|\bDeno\.(run|Command)\b|\bBun\.(spawn\w*|\$)|\bexec\.Command\b|\bos/exec\b|\bsyscall\.Exec\b"
        r"|\bstd::process\b|\bCommand::new\b|\bRuntime\.getRuntime\b|\bProcessBuilder\b"
        r"|\b(shell_exec|passthru|proc_open|popen|pcntl_exec|system|exec)\s*\(|\bIO\.popen\b|\bOpen3\b|%x[{(\[]"
        r"|\bProcess\.Start\b|\bStart-Process\b|\bInvoke-Expression\b|\biex\b")),
    ("network", re.compile(
        r"\bsocket\b|\burllib\d?\b|\bhttp\.client\b|\brequests\.\w+\s*\(|\bhttpx\b|\baiohttp\b|\bpycurl\b"
        r"|\bfetch\s*\(|\bXMLHttpRequest\b|\bWebSocket\b|\baxios\b|\bgot\s*\(|\bundici\b"
        r"|['\"](node:)?(net|http|https|http2|dgram|tls|dns)['\"]|\bnet/http\b|\bnet\.Dial\w*\b|\bTcpStream\b"
        r"|\breqwest\b|\bcurl_(init|exec)\b|\bfsockopen\b|\bfile_get_contents\s*\(\s*['\"]https?:|\bNet::HTTP\b"
        r"|\bOpen-?URI\b|\bInvoke-WebRequest\b|\bhttps?://(?!(localhost|127\.0\.0\.1|example\.(com|org)))")),
    ("dynamic code", re.compile(
        r"\b(eval|exec|compile|__import__|execfile)\s*\(|\bimportlib\b|\bnew\s+Function\b|\bFunction\s*\(\s*['\"`]"
        r"|\bvm\.(run\w*|Script|compileFunction)\b|\bctypes\b|\bcffi\b|\bdlopen\b|\bpickle\.loads?\b|\bmarshal\b"
        r"|\b__builtins__\b|\bbuiltins\b|\bsys\.modules\b|\bglobals\(\)\s*\[|\bsetattr\s*\(\s*(os|sys|builtins)\b"
        r"|\bgetattr\s*\(\s*(os|sys|subprocess|builtins|__builtins__|importlib)\b"
        r"|\brequire\s*\(\s*[^'\"\s)]|\bimport\s*\(\s*[^'\"\s)]|\bcreate_function\b|\bassert\s*\(\s*\$"
        r"|\binstance_eval\b|\bclass_eval\b|\bsend\s*\(\s*:(system|exec|eval)\b")),
    ("hidden text", re.compile(
        r"\bb(64|32|16|85)decode\b|\bbase64\b|\batob\s*\(|['\"](base64|hex)['\"]|\bbytes\.fromhex\b"
        r"|\bcodecs\.decode\b|\bfromCharCode\b|\bchr\s*\(\s*\d+\s*\)\s*\+|(\\x[0-9a-fA-F]{2}){4}|(\\u[0-9a-fA-F]{4}){4}"
        r"|\brot_?13\b|\bzlib\.decompress\b|\bgzip\.decompress\b|\bunhexlify\b|\[::-1\]")),
    ("outside the repo", re.compile(
        r"~/|\$HOME\b|\$\{HOME\}|\bexpanduser\b|\bPath\.home\b|\bos\.homedir\b|\bhomedir\(\)|\bgetenv\(\s*['\"]HOME"
        r"|\benviron\[\s*['\"]HOME|['\"`]/(etc|home|root|Users|var|usr|opt|proc|dev|sys|mnt|media|srv|boot)/"
        r"|\.git/(hooks|config)\b|\bcore\.hooksPath\b|\.husky/|\.claude/|\.mcp\.json|\.envrc|\.vscode/|\.idea/"
        r"|\bsite-packages\b|\bnode_modules/")),
]

# Comment text can't run, but code after a comment on the same line can: comments are removed, never whole lines
# skipped. Each form counts only in the languages where it is a comment (`#` in C is a directive, `#[` in PHP an
# attribute, `//` in a shell script a path).
_SLASH_LANGS = re.compile(r"\.(js|mjs|cjs|jsx|ts|tsx|mts|cts|vue|svelte|go|rs|php|phpt|inc|java|kt|kts|scala|groovy|"
                          r"gradle|c|cc|cpp|cxx|h|hh|hpp|cs|fs|swift|m|mm|dart|zig|jsonc)$", re.I)
_HASH_LANGS = re.compile(r"\.(py|pyi|sh|bash|zsh|rb|pl|pm|ya?ml|toml|cfg|ini|php|r|ex|exs|jl|nim|mk|cmake|ps1)$|"
                         r"(^|/)(Makefile|GNUmakefile|makefile|Justfile|justfile|Dockerfile|Gemfile|Rakefile)$", re.I)


_MARKUP = re.compile(r"\.(html?|xml|xhtml|svg|md|markdown|vue|svelte|xsl|plist)$|phpunit\.xml", re.I)


def _strip_leading(t, open_, close, search_from):
    """Remove comments that open the line, one at a time from the left: `/* a */ code()` keeps `code()`.
    A comment that doesn't close on this line leaves the line as it is (scanned whole: safe, if noisier)."""
    while t.startswith(open_):
        end = t.find(close, search_from)
        if end < 0:
            return t
        t = t[end + len(close):].lstrip()
    return t


def _code_part(path, line):
    """The line without the comments that open it ("" when it is all comment). Lines inside a block comment
    (` * text`) are scanned as they are: a diff hunk doesn't show whether a comment is open, and `* x` can be
    code."""
    t = line.strip()
    if _SLASH_LANGS.search(path):
        t = _strip_leading(t, "/*", "*/", 2)
        if t.startswith("//"):
            return ""
    if _HASH_LANGS.search(path) and t.startswith("#") and not t.startswith(("#!", "#[")):
        return ""
    if _MARKUP.search(path):
        t = _strip_leading(t, "<!--", "-->", 2)  # from 2: `<!-->` and `<!--->` are whole comments
    return t
_STR = re.compile(r'"((?:[^"\\\n]|\\.){1,2000})"|\'((?:[^\'\\\n]|\\.){1,2000})\'|`([^`\n]{1,2000})`')


def _git(top, *args, timeout=2.0, check=True):
    r = subprocess.run(["git", "-C", top, *args], capture_output=True, timeout=max(0.2, timeout))
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed")
    return r.stdout


def _repo(path):
    """(common git dir, top, HEAD or the empty tree) for a folder inside a work tree, else None."""
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir",
                              "--show-toplevel"], capture_output=True, text=True, timeout=2)
        if out.returncode != 0:
            return None
        common, top = out.stdout.split("\n")[:2]
        head = subprocess.run(["git", "-C", top, "rev-parse", "-q", "--verify", "HEAD"], capture_output=True,
                              text=True, timeout=2).stdout.strip() or EMPTY_TREE
        return common, top, head
    except Exception:
        return None


def _entry_review(cfg, entry):
    """The entry's review state, read fresh from the registry (another hook may have updated it)."""
    key = (entry or {}).get("key")
    for e in sessions.entries(cfg):
        if e.get("key") == key:
            return e.get("review") or {}
    return {}


def _lost(cfg, entry):
    """Was this session's entry rebuilt without what it had reviewed? Then its first look at a repo is no baseline."""
    return any(e.get("reviewLost") for e in sessions.entries(cfg) if e.get("key") == (entry or {}).get("key"))


def _save(cfg, entry, common, base=None, ok=None, seen=None):
    key = (entry or {}).get("key")
    if not key:
        return
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                r = x.setdefault("review", {}).setdefault(common, {})
                new = base and not r.get("base")
                if base and not r.get("base"):
                    r["base"] = base
                    r.setdefault("since", time.time())
                if seen:
                    r["seen"] = max(seen, r.get("seen") or 0)
                if ok:
                    r.setdefault("ok", {}).update(ok)
                    if len(r["ok"]) > 2000:  # keep the newest
                        r["ok"] = dict(list(r["ok"].items())[-2000:])
                if new:  # for a registry that is lost (sessions._from_live)
                    sessions.live_update(cfg, x.get("sessionId"), reviewBases=sessions.for_live(x)["review"])


def note(cfg, sid, entry, cwd, tool, inp):
    """Called for every tool call of a managed session (PreToolUse, before the call runs): the first time the
    session touches a repo, its HEAD becomes the baseline; files written with file tools are remembered (a git
    ignored path, such as node_modules, wouldn't show in git status)."""
    live = sessions.live_get(cfg, sid)
    tops = list(live.get("reviewTops") or [])
    dirs = [cwd]
    path = next((inp.get(k) for k in policy.FILE_KEYS if isinstance(inp.get(k), str)), None) \
        if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit") else None
    if path:
        path = os.path.normpath(os.path.join(cwd or "/", os.path.expanduser(path)))
        dirs.append(os.path.dirname(path))
    changed = {}
    for d in dirs:
        if not d or any(d == t or d.startswith(t.rstrip("/") + "/") for t in tops):
            continue
        r = _repo(d) if os.path.isdir(d) else None
        if not r:
            continue
        common, top, head = r
        if common not in _entry_review(cfg, entry) and not _lost(cfg, entry):
            _save(cfg, entry, common, base=head)
        tops.append(top)
        changed["reviewTops"] = tops[-50:]
    if path:
        edited = list(live.get("editedFiles") or [])
        if path not in edited:
            changed["editedFiles"] = (edited + [path])[-500:]
    if changed:
        sessions.live_update(cfg, sid, **changed)


def _unquote(p):
    """A path as git prints it in a diff header: C-quoted ("b/caf\\303\\251.py") when it has odd bytes."""
    if not (len(p) >= 2 and p[0] == p[-1] == '"'):
        return p
    try:
        raw = p[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1")
        return raw.decode("utf-8", "surrogateescape")
    except (UnicodeError, ValueError):
        return None


def _added(diff_text):
    """{path: [(line number, text)]} from `git diff -U0` output. A `+++` line is a file header only in a
    header (after `diff --git`, before the first hunk): inside a hunk, `+++ 1` is an added line `++ 1`."""
    out, cur, n, header = {}, None, 0, False
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            header, cur = True, None
        elif header and line.startswith("+++ "):
            p = _unquote(line[4:].rstrip("\t"))
            cur = p[2:] if p and p.startswith("b/") else None
            if cur is not None:
                out.setdefault(cur, [])
        elif line.startswith("@@"):
            header = False
            m = re.search(r"\+(\d+)", line)
            n = int(m.group(1)) if m else 0
        elif not header and line.startswith("+") and cur is not None:
            out[cur].append((n, line[1:]))
            n += 1
    return out


def _candidates(text):
    yield text.strip()
    strs = [a or b or c for a, b, c in _STR.findall(text)]
    yield from strs
    if len(strs) > 1:
        yield " ".join(strs)  # ["git", "push"], exec.Command("git", "push")


def _floor_hits(rules, text):
    """Deny and floor rules that match a line, a string in it, or its strings joined."""
    hits = []
    for c in _candidates(text):
        if not c or len(c) > 4000:
            continue
        forms = {c, os.path.expanduser(c.replace("$HOME", "~").replace("${HOME}", "~"))}
        try:
            forms.update(policy._segments(c, 0, {"ok": True}) or [])
        except Exception:
            pass
        for r in rules:
            if any(r["pattern"].search(f) for f in forms):
                hits.append(r["name"])
    return hits


def _line_reasons(rules, text, known):
    """(the first floor or deny rule, the first of CAPS) that a line matches, or None for each. `known` remembers them
    by the line's whole text: lock files and generated schemas repeat most of their lines."""
    if text not in known:
        known[text] = (next(iter(_floor_hits(rules, text)), None), next((w for w, rx in CAPS if rx.search(text)), None))
    return known[text]


def _scripts(text):
    try:
        s = json.loads(text).get("scripts") or {}
        if not isinstance(s, dict):
            return {}
        out = {}
        for k, v in s.items():
            if isinstance(v, list):  # composer: a list of commands
                if not all(isinstance(x, str) for x in v):
                    return None
                v = " && ".join(v)
            if not isinstance(v, str):
                return None
            out[k] = v
        return out
    except Exception:
        return None


def _name(name):
    """A name for a reason: the session chose it, so its length too."""
    return name if len(name) <= MAX_NAME else f"{name[:MAX_NAME]}[{len(name) - MAX_NAME} more characters cut]"


def _tail(name, size=60):
    """A path for the summary; its end says the most."""
    return name if len(name) <= size else "..." + name[3 - size:]


def _flagged(path, line, why, text):
    """A line of the report; `length` is there when its text was cut."""
    text = text.strip()
    return {"file": path, "line": line, "why": why, "text": text[:MAX_LINE],
            **({"length": len(text)} if len(text) > MAX_LINE else {})}


def _listed(report):
    """The flagged lines to list, in their order. Harmless ones must not push others out, so first comes a line for
    each reason, then for each file, then for each reason in each file; then up to FILE_ENTRIES a file."""
    chosen = set()
    for key in (lambda r: r["why"], lambda r: r["file"], lambda r: (r["file"], r["why"])):
        have = {key(report[i]) for i in chosen}
        for i, r in enumerate(report):
            if key(r) not in have and len(chosen) < MAX_ENTRIES:
                have.add(key(r))
                chosen.add(i)
    per = Counter(report[i]["file"] for i in chosen)
    for i, r in enumerate(report):
        if i not in chosen and per[r["file"]] < FILE_ENTRIES and len(chosen) < MAX_ENTRIES:
            per[r["file"]] += 1
            chosen.add(i)
    return [report[i] for i in sorted(chosen)]


def _reasons(report):
    """The different reasons in a report, shortened for the summary."""
    whys = {r["why"].split(" (")[0] for r in report}
    return sorted({w if w.startswith(("floor:", "deny:")) else w.split(":")[0] for w in whys})


def check(cfg, entry, cwd, project=None, branch=None, reasons=None):
    """None when the code this run would execute passes the guards; else a dict with what was flagged
    (report), the content hashes an approval would cover (hashes), the repo (common), and the commit that an approval
    makes the starting point there, if that was lost (baselines). Only "incomplete", why, if the check didn't finish.
    `reasons`: what an earlier try found for each line (_line_reasons), so that this one gets further."""
    reasons = {} if reasons is None else reasons
    deadline = time.monotonic() + BUDGET
    left = lambda: deadline - time.monotonic()  # noqa: E731
    r = _repo(cwd) if cwd and os.path.isdir(cwd) else None
    if not r:
        return None  # not a git work tree: nothing to compare with
    common, top, head = r
    state = _entry_review(cfg, entry).get(common) or {}
    base = state.get("base")
    started = time.time()
    lost = not base and _lost(cfg, entry)
    if lost:
        base = head
    elif not base:
        _save(cfg, entry, common, base=head)  # first sight: what's committed now is the starting point
        base = head
    since = state.get("seen") or state.get("since") or started  # changes after this time count
    ok = state.get("ok") or {}
    report, hashes, clean = [], {}, {}

    def flag(path, why, line=None, text=""):
        report.append(_flagged(path, line, why, text))

    if lost:
        flag(".", "it isn't known what this session had changed before orchAgent's list of sessions was rebuilt: read what "
                  "it committed. An approval makes this commit the starting point")
    try:
        names = _git(top, "diff", "--name-only", "-z", "--no-renames", base, "--", timeout=left()).decode(
            "utf-8", "surrogateescape").split("\0")
        names += _git(top, "ls-files", "-o", "--exclude-standard", "-z", timeout=left()).decode(
            "utf-8", "surrogateescape").split("\0")
        live_files = set()
        for sid in sessions.lineage(entry):
            for f in sessions.live_get(cfg, sid).get("editedFiles") or []:
                rel = os.path.relpath(f, top)
                if not rel.startswith(".."):
                    live_files.add(rel)
        names = {n for n in names + list(live_files) if n}
        # files changed since the baseline that git doesn't list (ignored folders such as node_modules, a venv,
        # __pycache__): by inode change time, which a session can't set back
        known = set(names)
        found = subprocess.run(["find", top, "-path", os.path.join(top, ".git"), "-prune", "-o", "-type", "f",
                                "-newerct", f"@{int(since)}", "-print0"], capture_output=True,
                               timeout=max(0.2, min(left(), 2.5))).stdout.decode("utf-8", "surrogateescape")
        def changed_since(p):  # find's cutoff is whole seconds: the exact inode change time decides
            try:
                return os.stat(p).st_ctime > since
            except OSError:
                return False
        outside = sorted({os.path.relpath(p, top) for p in found.split("\0") if p and changed_since(p)} - known)
        if len(outside) > MAX_IGNORED:
            flag(outside[0], f"{len(outside)} files changed outside git's view (an install?), e.g. "
                             + ", ".join(map(_name, outside[:3])))
            # an approval covers exactly these files as they are (not a later batch)
            dig = hashlib.sha1()
            for o in outside:
                try:
                    st = os.stat(os.path.join(top, o))
                    dig.update(f"{o}\0{st.st_ctime_ns}\0{st.st_size}\n".encode("utf-8", "surrogateescape"))
                except OSError:
                    dig.update(f"{o}\0gone\n".encode("utf-8", "surrogateescape"))
            hashes["@outside"] = dig.hexdigest()
        else:
            names |= set(outside)
        for n in sorted(names):
            p = os.path.join(top, n)
            # a binary already there at a check that passed (or written by a run the gate let through) is seen
            if os.path.isfile(p) and not CODE.search(n) and (BINARY.search(n) or os.access(p, os.X_OK)) \
                    and changed_since(p):
                with open(p, "rb") as fh:
                    data = fh.read(MAX_TEXT)
                h = hashlib.sha1(data).hexdigest()
                if ok.get(n) != h:
                    is_text = b"\0" not in data[:8192]
                    if is_text and os.access(p, os.X_OK) and not BINARY.search(n):
                        names.add(n + "\0sh")  # an executable script: checked as commands below
                    else:
                        flag(n, "a binary a run may load (can't be checked)")
                        hashes[n] = h
        names = sorted(n for n in names if CODE.search(n) or n.endswith("\0sh"))
        texts = {}
        for n in names:
            n = n[:-3] if n.endswith("\0sh") else n
            p = os.path.join(top, n)
            if not os.path.isfile(p):
                continue  # deleted: nothing runs
            if os.path.getsize(p) > MAX_TEXT:
                flag(n, "too large to check")
                st = os.stat(p)  # an approval covers it as it is now (never remembered: see accept)
                hashes["@big:" + n] = f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
                continue
            with open(p, "rb") as fh:
                data = fh.read()
            h = hashlib.sha1(data).hexdigest()
            if ok.get(n) == h:
                continue
            hashes[n] = h
            texts[n] = data.decode("utf-8", "replace")
        if not texts and not report:
            return None
        tracked = set(_git(top, "ls-tree", "-r", "--name-only", "-z", base, "--", *texts, timeout=left()).decode(
            "utf-8", "surrogateescape").split("\0")) - {""} if texts and base != EMPTY_TREE else set()
        diff = _added(_git(top, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames", base, "--",
                           *sorted(tracked), timeout=left()).decode("utf-8", "replace")) if tracked else {}
        rules = [x for x in policy.rules(cfg) if x["category"] in ("deny", "floor") and x["pattern"] is not None]
        size, commands = 0, 0
        scripts_x = {n for n in texts if not CODE.search(n)}  # executable scripts without a known extension
        for n, text in texts.items():
            lines = diff.get(n, []) if n in tracked else list(enumerate(text.split("\n"), 1))
            size += sum(len(t) for _, t in lines)
            if size > MAX_TEXT:
                flag(n, "too much changed code to check")
                continue
            before = len(report)
            if SCRIPTS_FILE.search(n):
                new = _scripts(text)
                old = _scripts(_git(top, "show", f"{base}:{n}", timeout=left(), check=False).decode(
                    "utf-8", "replace")) if n in tracked else {}
                if new is None:
                    flag(n, "can't read its scripts")
                for k, cmd in (new or {}).items():
                    if (old or {}).get(k) == cmd:
                        continue
                    commands += 1
                    if commands > MAX_COMMANDS:
                        flag(n, "too many changed commands to check")
                        break
                    v = policy.evaluate(cfg, project, "Bash", {"command": cmd}, top, branch)
                    if v.category != "allow":
                        flag(n, f"script {_name(k)}: not allowed as a command ({v.rule})", None, cmd)
            for ln, t in lines:
                if left() <= 0:
                    raise TimeoutError
                indented = t.startswith(("\t", " "))  # a recipe line in a Makefile/justfile: before stripping
                t = _code_part(n, t)
                if not t.strip():
                    continue
                if MAKE_FILE.search(n) and (MAKE_EXPANDS.search(t.replace("$$", "")) or
                                            (not indented and re.match(r"[^#=]*?(?<!:):(?![=:])[^=]*;", t))):
                    flag(n, "make expands or runs this itself (variables, $(shell), inline recipes): "
                            "can't be checked as a command", ln, t)
                    continue
                if JUST_FILE.search(n) and JUST_EXPANDS.search(t):
                    flag(n, "just expands or runs this itself: can't be checked as a command", ln, t)
                    continue
                if n.lower().endswith(".ninja") and re.match(r"\s*(command|rspfile_content|generator)\b", t):
                    flag(n, "a ninja build command (can't be checked)", ln, t)
                    continue
                if COMMAND_FILE.search(n) or n in scripts_x:
                    cmd = t.strip()
                    shell = bool(SHELL_FILE.search(n)) or n in scripts_x
                    if shell or indented:
                        cmd = cmd.lstrip("@+-").strip() if not shell else cmd
                        if cmd and not cmd.startswith("#"):
                            commands += 1
                            if commands > MAX_COMMANDS:
                                flag(n, "too many changed commands to check")
                                break
                            v = policy.evaluate(cfg, project, "Bash", {"command": cmd}, top, branch)
                            if v.category != "allow":
                                flag(n, f"command not allowed ({v.rule})", ln, t)
                                continue
                for why in _line_reasons(rules, t, reasons):
                    if why:
                        flag(n, why, ln, t)
            if len(report) == before:
                clean[n] = hashes.pop(n)
        incomplete = None
    except (subprocess.TimeoutExpired, TimeoutError):
        incomplete = "it took too long"
    except Exception as e:
        incomplete = type(e).__name__
    if clean:  # also of a check that didn't finish: each of these was read to its end, and the next check has less to do
        _save(cfg, entry, common, ok=clean)
    if incomplete:
        return {"incomplete": incomplete}
    if not report:
        _save(cfg, entry, common, seen=started)  # everything changed before this was checked
        return None
    shown = _listed(report)
    left_out = Counter(r["file"] for r in report) - Counter(r["file"] for r in shown)
    return {"report": shown, "leftOut": dict(left_out), "flagged": len(report), "hashes": hashes,
            "files": sorted({r["file"] for r in report}), "reasons": _reasons(report), "common": common, "at": started,
            "baselines": {common: head} if lost else {}}


RUN_CODE = re.compile(r"\.(py|pyx|js|mjs|cjs|jsx|ts|tsx|mts|cts|rb|php|go|rs|java|kt|scala|sh|bash|zsh|pl|"
                      r"lua|ex|exs|jl|dart|swift|c|cc|cpp)$", re.I)
MAX_OUTSIDE_FILES = 2000
MAX_RUN_SEGMENTS, MAX_RUN_WORDS, MAX_RUN_REPOS, MAX_RUN_OUTSIDE = 32, 64, 3, 10


def _digest_tree(path):
    """A fingerprint of a file or folder outside any repo, as it is now (paths, sizes, change times)."""
    dig, n = hashlib.sha1(), 0
    walk = [(path, [], [os.path.basename(path)])] if os.path.isfile(path) else os.walk(path)
    for d, dirs, files in walk:
        dirs[:] = sorted(x for x in dirs if x not in (".git", "node_modules", "__pycache__"))
        for f in sorted(files):
            fp = os.path.join(os.path.dirname(path), f) if os.path.isfile(path) else os.path.join(d, f)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            dig.update(f"{fp}\0{st.st_size}\0{st.st_ctime_ns}\n".encode("utf-8", "surrogateescape"))
            n += 1
            if n > MAX_OUTSIDE_FILES:
                return dig.hexdigest() + ":big"
    return dig.hexdigest()


def _under(p, base):
    p, base = os.path.normpath(str(p)), os.path.normpath(str(base))
    return p == base or p.startswith(base.rstrip("/") + "/")


def run_targets(cfg, cwd, command, project=None, branch=None):
    """Where a command's test/build runs execute code: (repo folders other than cwd's checkout, folders or
    files outside any repo, segments whose folder is unknown). From each runner segment's folder (after `cd`,
    `git -C`) and the code files or folders its arguments name."""
    here = _repo(cwd) if cwd and os.path.isdir(cwd) else None
    repos, outside, unknown = {}, set(), []
    segs = policy.segment_dirs(command, cwd)
    if len(segs) > MAX_RUN_SEGMENTS:  # past the caps nothing is skipped: the run goes to review
        return [], [], [f"{len(segs)} commands in one call (too many to check where each runs)"]
    for seg, d in segs:
        v = policy.evaluate(cfg, project, "Bash", {"command": seg}, d or cwd, branch)
        if not RUNNER_RULES & ({v.rule} | set(v.allows)):
            continue
        if d is None:
            unknown.append(seg)
            continue
        words = policy._words(seg) or []
        if len(words) > MAX_RUN_WORDS:
            unknown.append(f"{seg[:120]} … ({len(words)} arguments)")
            continue
        places = [d]
        for w in words[1:]:
            if "$" in w or "`" in w:
                unknown.append(f"{seg[:120]} (an argument the shell expands: {w[:40]})")
                break
            cands = [w]
            if w.startswith("--"):
                cands = [w.split("=", 1)[1]] if "=" in w else []
            elif w.startswith("-"):
                # `-s/tmp`, `-vs/tmp`, `-s=/tmp`: any tail of a short-option cluster may be a value
                cands = [w.split("=", 1)[1]] if "=" in w else [w[i:] for i in range(2, len(w))]
            for c in cands:
                if not c:
                    continue
                c = c.split("::", 1)[0]  # a pytest node id: tests/test_a.py::test_x
                if "{" in c and (len(c) > 512 or len(policy._braces(c, limit=65)) > 64):
                    unknown.append(f"{seg[:120]} (a brace expansion too large to check)")
                    continue
                for alt in (policy._braces(c) if "{" in c else [c]):
                    alt = os.path.expanduser(alt)  # ~ and ~user
                    joined = os.path.join(d, alt)
                    hits = []
                    if any(ch in alt for ch in "*?["):
                        found = list(itertools.islice(glob.iglob(joined), 51))
                        if len(found) > 50:
                            unknown.append(f"{seg[:120]} (a glob with more matches than are checked)")
                        hits = [os.path.realpath(h) for h in found[:50]]
                    else:
                        # the kernel's reading and a runner's textual one (`missing/../x` is x to Python)
                        for cand in {joined, os.path.normpath(joined)}:
                            if os.path.lexists(cand):
                                hits.append(os.path.realpath(cand))
                    for pth in hits:
                        if os.path.isdir(pth) or (os.path.isfile(pth) and RUN_CODE.search(pth)):
                            places.append(pth)
                    escapes = os.path.isabs(alt) or ".." in alt.split("/") or \
                        not _under(os.path.normpath(joined), (here or (None, d))[1])
                    if not hits and escapes:
                        # names a place outside the repo that can't be found as written: not taken on trust
                        unknown.append(f"{seg[:120]} (a path outside the repo that resolves to nothing: {alt[:60]})")
        for pl in places:
            base = pl if os.path.isdir(pl) else os.path.dirname(pl)
            r = _repo(base)
            if not r:
                outside.add(pl)
            elif not here or r[1] != here[1]:
                repos[r[1]] = base
    if len(repos) > MAX_RUN_REPOS:
        unknown.append(f"runs in {len(repos)} other repos (more than {MAX_RUN_REPOS} to check)")
    if len(outside) > MAX_RUN_OUTSIDE:
        unknown.append(f"runs code in {len(outside)} places outside any repo")
    return list(repos.values())[:MAX_RUN_REPOS], sorted(outside)[:MAX_RUN_OUTSIDE], unknown


def check_run(cfg, entry, cwd, command, project=None, branch=None):
    """check() for every place this command's runs execute code (see run_targets), merged. One that doesn't finish is
    tried once more, if the hook has the time (its watchdog waits 8 s)."""
    began, reasons = time.monotonic(), {}
    rv = _check_run(cfg, entry, cwd, command, project, branch, reasons)
    if rv and "incomplete" in rv and time.monotonic() - began <= BUDGET + 1:
        rv = _check_run(cfg, entry, cwd, command, project, branch, reasons)
    return rv


def _check_run(cfg, entry, cwd, command, project, branch, reasons):
    try:
        others, outside, unknown = run_targets(cfg, cwd, command, project, branch)
    except Exception as e:
        return {"incomplete": type(e).__name__}
    rv = check(cfg, entry, cwd, project, branch, reasons)
    if rv and "incomplete" in rv:
        return rv
    extra = []
    for d in others:
        sub = check(cfg, entry, d, project, branch, reasons)
        if sub and "incomplete" in sub:
            return sub
        if sub:
            rel = os.path.relpath(_repo(d)[1], (_repo(cwd) or (None, cwd))[1]) if cwd else d
            for r in sub["report"]:
                extra.append(dict(r, file=f"{rel}/{r['file']}"))
            rv = rv or {"report": [], "leftOut": {}, "flagged": 0, "files": [], "reasons": [], "hashes": {},
                        "common": sub["common"], "at": sub["at"], "baselines": {}}
            rv["baselines"].update(sub["baselines"])
            rv["files"] = rv["files"] + [f"{rel}/{f}" for f in sub["files"]]
            rv["reasons"] = rv["reasons"] + sub["reasons"]
            rv["hashes"].update({f"{rel}/{k}": v for k, v in sub["hashes"].items()})
            rv["leftOut"].update({f"{rel}/{k}": n for k, n in sub["leftOut"].items()})
            rv["flagged"] += sub["flagged"]
    for pl in outside:
        extra.append({"file": pl, "line": None, "why": "a run executes code outside any git repo (can't be "
                      "checked against a baseline)", "text": ""})
    for seg in unknown:
        extra.append(_flagged(".", None, "a run in a folder that can't be known (cd $X)", seg))
    if not extra:
        return rv and {**rv, "report": _shortened(rv["report"])}
    r0 = _repo(cwd) if cwd and os.path.isdir(cwd) else None
    rv = rv or {"report": [], "leftOut": {}, "flagged": 0, "files": [], "reasons": [], "hashes": {},
                "common": r0[0] if r0 else None, "at": time.time(), "baselines": {}}
    rv["report"] = _shortened(rv["report"] + extra)
    rv["reasons"] = sorted({*rv["reasons"], *_reasons(extra)})
    rv["flagged"] += len(extra)
    rv["files"] = sorted(set(rv.get("files") or []) | {x["file"] for x in extra})
    for pl in outside:
        rv["hashes"]["@outside-run:" + pl] = _digest_tree(pl)
    # an approval covers exactly this command, from this folder (the places it names derive from both)
    whole = hashlib.sha1(f"{cwd}\0{command}".encode("utf-8", "surrogateescape")).hexdigest()
    for seg in unknown:
        rv["hashes"]["@unknown-run:" + seg[:200]] = whole
    return rv


def _shortened(report):
    """The report with its texts cut to MAX_REPORT bytes together, the longest first: long lines take no space from
    the others, and no line is dropped."""
    texts = [r["text"].encode("utf-8", "surrogatepass") for r in report]
    out, left = list(report), MAX_REPORT
    for n, i in enumerate(sorted(range(len(report)), key=lambda i: len(texts[i]))):
        text, size = texts[i], min(len(texts[i]), left // (len(report) - n))
        if size < len(text):
            while size and text[size] & 0xC0 == 0x80:  # not inside a character
                size -= 1
            r = report[i]
            out[i] = {**r, "text": text[:size].decode("utf-8", "surrogatepass"),
                      "length": r.get("length", len(r["text"]))}
        left -= size
    return out


def started(cfg, sid, cwd, fp, call_id=None):
    """A run the gate let through is starting: when it ends (PostToolUse), what it wrote (bytecode caches, build
    outputs, an install's packages) came from checked code and counts as seen."""
    r = _repo(cwd) if cwd and os.path.isdir(cwd) else None
    if r:
        sessions.live_update(cfg, sid, runner={"fp": fp, "common": r[0], "at": time.time(), "call": call_id})


def forget_run(cfg, sid):
    """A check of this session was flagged: no earlier clean check may stand in for a new one."""
    sessions.live_update(cfg, sid, runner={})


def just_checked(cfg, sid, fp, call_id=None, ttl=10):
    """PreToolUse checked this very call clean a moment ago (PermissionRequest follows it): don't walk the repo
    twice. The same tool call (by its id, when both hooks get one) and within a few seconds."""
    run = sessions.live_get(cfg, sid).get("runner") or {}
    if run.get("fp") != fp or not 0 <= time.time() - float(run.get("at") or 0) < ttl:
        return False
    return not (call_id or run.get("call")) or call_id == run.get("call")


def finished(cfg, sid, entry, fp):
    """PostToolUse of a run that started(): its outputs are seen (only for the same call)."""
    run = sessions.live_get(cfg, sid).get("runner") or {}
    if run.get("fp") == fp and run.get("common"):
        _save(cfg, entry, run["common"], seen=time.time())
        sessions.live_update(cfg, sid, runner={})


def _decided(item):
    """The fingerprints the decision was made on (copied into it at decide time; the item's own fields may
    have been refreshed since). Nothing for an item decided without them."""
    d = item.get("decision") or {}
    if "reviewHashes" in d:
        return d.get("reviewHashes") or {}, d.get("reviewRepo"), d.get("reviewAt")
    return {}, None, None


def accept(cfg, item):
    """The master or the user approved a run for these files' contents: remember them as reviewed."""
    approved, common, at = _decided(item)
    hashes = {k: v for k, v in approved.items() if v and not k.startswith("@")}
    if any(v is None for v in approved.values()):
        hashes = {}  # something couldn't be fingerprinted (too large): nothing is remembered as reviewed
    entry = sessions.managed_entry(cfg, item.get("sessionId"))
    for repo, head in ((item.get("decision") or {}).get("reviewBaselines") or {}).items() if entry else ():
        _save(cfg, entry, repo, base=head, seen=at)
    if common and entry and (hashes or at):
        # files outside git's view that changed before the check were part of what was approved
        _save(cfg, entry, common, ok=hashes, seen=at)


def covers(item, rv):
    """Does an approval given for `item` cover the code as it is now (rv: a fresh check, None when clean)?
    Only if every file flagged now was approved with exactly this content, on the same lost baselines. A check that
    didn't finish doesn't say what the code is: nothing covers it."""
    if rv is None:
        return True
    baselines = rv.get("baselines") or {}
    if "incomplete" in rv or rv.get("report") and not (rv["hashes"] or baselines) or \
            baselines and baselines != (item.get("decision") or {}).get("reviewBaselines"):
        return False
    approved, common, _ = _decided(item)
    return common == rv["common"] and all(v is not None and approved.get(k) == v for k, v in rv["hashes"].items())


def summary(rv):
    """One line for the queue item and the master: the reasons first, as readers cut it. The ones the session can't
    word itself come before script names."""
    files = rv.get("files") or sorted({r["file"] for r in rv["report"]})
    whys = sorted(rv.get("reasons") or _reasons(rv["report"]),
                  key=lambda w: (not w.startswith(("floor:", "deny:")), w.startswith("script ")))
    text = "; ".join(w if len(w) <= 60 else w[:57] + "..." for w in whys[:5]) + (f" and {len(whys) - 5} more reason(s)" if len(whys) > 5 else "")
    unlisted = set(files) - {r["file"] for r in rv["report"]}
    if unlisted:
        text += f"; {len(unlisted)} flagged file(s) are not listed"
    named = ", ".join(map(_tail, files[:12])) + (f" and {len(files) - 12} more file(s): see `orchagent pending`"
                                                 if len(files) > 12 else "")
    return f"{rv['flagged']} flagged line(s) in {len(files)} file(s): {text} ({named})"
