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
import hashlib
import json
import os
import re
import subprocess
import time

from . import policy, sessions, store

RUNNER_RULES = {"allow:tests", "allow:build", "allow:dev-deps"}
RULE = "judge:unreviewed-code"
BUDGET = 3.0            # seconds for one check; past it the run goes to the master
MAX_TEXT = 2_000_000    # bytes of added code to scan
MAX_COMMANDS = 40       # changed command lines to evaluate
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

CODE = re.compile(
    r"\.(py|pyi|pyx|pth|js|mjs|cjs|jsx|ts|tsx|mts|cts|vue|svelte|go|rs|rb|rake|php|phpt|inc|sh|bash|zsh|fish|pl|pm|"
    r"t|lua|java|kt|kts|scala|groovy|gradle|c|cc|cpp|cxx|h|hh|hpp|cs|fs|swift|m|mm|ex|exs|erl|r|jl|dart|zig|nim|"
    r"ps1|psm1|bat|cmd|mk|cmake|toml|cfg|ini|json|jsonc|ya?ml|xml|dist|lock|env)$"
    r"|(^|/)(Makefile|GNUmakefile|makefile|Dockerfile|Containerfile|Rakefile|Gemfile|Justfile|justfile|Taskfile|"
    r"CMakeLists\.txt|BUILD|BUILD\.bazel|WORKSPACE|Vagrantfile|\.babelrc|\.npmrc|\.yarnrc|\.envrc|\.pre-commit\S*)$",
    re.I)
COMMAND_FILE = re.compile(r"(^|/)(Makefile|GNUmakefile|makefile|Justfile|justfile)$|\.(mk|sh|bash|zsh)$", re.I)
SCRIPTS_FILE = re.compile(r"(^|/)(package|composer)\.json$")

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

# whole-line comments can't run. `#` only where it starts a comment (in C it's a directive)
_COMMENT = re.compile(r"\s*(//|/\*|\*(?![*\w(])|<!--)")
_HASH_COMMENT = re.compile(r"\.(py|pyi|sh|bash|zsh|rb|pl|pm|ya?ml|toml|cfg|ini|php|r|ex|exs|jl|nim|mk|cmake|ps1)$|"
                           r"(^|/)(Makefile|GNUmakefile|makefile|Justfile|justfile|Dockerfile|Gemfile|Rakefile)$", re.I)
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
    for e in store.read(sessions._registry_path(cfg), []):
        if e.get("key") == key:
            return e.get("review") or {}
    return {}


def _save(cfg, entry, common, base=None, ok=None):
    key = (entry or {}).get("key")
    if not key:
        return
    with sessions.registry(cfg) as reg:
        for x in reg:
            if x.get("key") == key:
                r = x.setdefault("review", {}).setdefault(common, {})
                if base and not r.get("base"):
                    r["base"] = base
                if ok:
                    r.setdefault("ok", {}).update(ok)
                    if len(r["ok"]) > 2000:  # keep the newest
                        r["ok"] = dict(list(r["ok"].items())[-2000:])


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
        if common not in _entry_review(cfg, entry):
            _save(cfg, entry, common, base=head)
        tops.append(top)
        changed["reviewTops"] = tops[-50:]
    if path:
        edited = list(live.get("editedFiles") or [])
        if path not in edited:
            changed["editedFiles"] = (edited + [path])[-500:]
    if changed:
        sessions.live_update(cfg, sid, **changed)


def _added(diff_text):
    """{path: [(line number, text)]} from `git diff -U0` output."""
    out, cur, n = {}, None, 0
    for line in diff_text.split("\n"):
        if line.startswith("+++ "):
            p = line[4:]
            cur = p[2:] if p.startswith("b/") else None
            if cur is not None:
                out.setdefault(cur, [])
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            n = int(m.group(1)) if m else 0
        elif line.startswith("+") and cur is not None:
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


def _scripts(text):
    try:
        s = json.loads(text).get("scripts") or {}
        return {k: v for k, v in s.items() if isinstance(v, str)} if isinstance(s, dict) else {}
    except Exception:
        return None


def check(cfg, entry, cwd, project=None, branch=None):
    """None when the code this run would execute passes the guards; else a dict with what was flagged
    (report), the content hashes an approval would cover (hashes) and the repo (common)."""
    deadline = time.monotonic() + BUDGET
    left = lambda: deadline - time.monotonic()  # noqa: E731
    r = _repo(cwd) if cwd and os.path.isdir(cwd) else None
    if not r:
        return None  # not a git work tree: nothing to compare with
    common, top, head = r
    state = _entry_review(cfg, entry).get(common) or {}
    base = state.get("base")
    if not base:
        _save(cfg, entry, common, base=head)  # first sight: what's committed now is the starting point
        base = head
    ok = state.get("ok") or {}
    report, hashes, clean = [], {}, {}

    def flag(path, why, line=None, text=""):
        report.append({"file": path, "line": line, "why": why, "text": text.strip()[:160]})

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
        names = sorted({n for n in names + list(live_files) if n and CODE.search(n)})
        texts = {}
        for n in names:
            p = os.path.join(top, n)
            if not os.path.isfile(p):
                continue  # deleted: nothing runs
            if os.path.getsize(p) > MAX_TEXT:
                flag(n, "too large to check")
                hashes[n] = None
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
                        flag(n, f"script {k}: not allowed as a command ({v.rule})", None, cmd)
            for ln, t in lines:
                if left() <= 0:
                    raise TimeoutError
                if _COMMENT.match(t) or (_HASH_COMMENT.search(n) and t.lstrip().startswith("#")
                                         and not t.lstrip().startswith("#!")):
                    continue
                if COMMAND_FILE.search(n):
                    cmd = t.strip()
                    if n.endswith((".sh", ".bash", ".zsh")) or t.startswith(("\t", " ")):
                        cmd = cmd.lstrip("@+-").strip() if not n.endswith((".sh", ".bash", ".zsh")) else cmd
                        if cmd and not cmd.startswith("#"):
                            commands += 1
                            if commands > MAX_COMMANDS:
                                flag(n, "too many changed commands to check")
                                break
                            v = policy.evaluate(cfg, project, "Bash", {"command": cmd}, top, branch)
                            if v.category != "allow":
                                flag(n, f"command not allowed ({v.rule})", ln, t)
                                continue
                for name in _floor_hits(rules, t):
                    flag(n, name, ln, t)
                    break
                for why, rx in CAPS:
                    if rx.search(t):
                        flag(n, why, ln, t)
                        break
            if len(report) == before:
                clean[n] = hashes.pop(n)
    except (subprocess.TimeoutExpired, TimeoutError):
        flag(".", "couldn't check the changed code in time")
    except Exception as e:
        flag(".", f"couldn't check the changed code ({type(e).__name__})")
    if clean:
        _save(cfg, entry, common, ok=clean)
    if not report:
        return None
    return {"report": report[:40], "flagged": len(report), "hashes": hashes, "common": common}


def accept(cfg, item):
    """The master or the user approved a run for these files' contents: remember them as reviewed."""
    hashes = {k: v for k, v in (item.get("reviewHashes") or {}).items() if v}
    common = item.get("reviewRepo")
    entry = sessions.managed_entry(cfg, item.get("sessionId"))
    if hashes and common and entry:
        _save(cfg, entry, common, ok=hashes)


def summary(rv):
    """One line for the queue item and the master."""
    files = sorted({r["file"] for r in rv["report"]})
    whys = sorted({r["why"].split(" (")[0] for r in rv["report"]})
    return f"{rv['flagged']} flagged line(s) in {', '.join(files[:5])}{' …' if len(files) > 5 else ''}: " \
           f"{'; '.join(whys[:4])}"
