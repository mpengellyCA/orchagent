"""Policy classifier: allow / floor / deny / judge, plus per-project delegations.

Fast and stdlib-only: it runs in the PreToolUse hook of every managed session.
"""
import glob
import hashlib
import itertools
import json
import os
import re
import shlex
import subprocess
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import store

TEMPLATE = Path(__file__).resolve().parent.parent.parent / "templates" / "policy.default.toml"
SEVERITY = {"allow": 0, "judge": 1, "floor": 2, "deny": 3}
DEFAULT_BRANCHES = ("main", "master")
GIT = (r"^git\s+(?:(?:-C|-c|--git-dir|--work-tree|--namespace|--config-env)(?:\s+|=)"
       r"""(?:(?:"[^"]*"|'[^']*'|\\.|[^\s"'\\])+|\S+)\s+"""
       r"|--?(?!(?:C|c|git-dir|work-tree|namespace|config-env)(?:\s|=))\w[\w-]*(?:=\S+)?\s+)*+")
# for allow rules: git with only harmless global options (no -c/--config-env/--exec-path: a pager, alias, diff
# driver or hook set there runs a command), and none of the options that run a program or write a file
GIT_RO = (r"^git\s+(?:-C\s+\S+\s+"
          r"|(?:--no-pager|-P|--no-optional-locks|--literal-pathspecs|--no-replace-objects)\s+)*+"
          r"(?!.*\s(?:--upload-pack|--receive-pack|--exec|--open-files-in-pager|--ext-diff|--textconv|--output)"
          r"(?![\w-]))(?!.*\s-[a-zA-Z]*O)")
FILE_KEYS = ("file_path", "notebook_path", "path")


@dataclass(frozen=True)
class Verdict:
    category: str
    rule: str
    # every allow rule the command's segments matched (`cd x && pytest` reports allow:nav, but it runs tests)
    allows: tuple = field(default=(), compare=False)


# ---------------------------------------------------------------- command segmentation

def _group_end(s, i):
    """`s[i]` opens a command group: `$(`, `<(`, `>(` (s[i+1] is the paren) or a backtick. The index just past
    its end, honouring quotes and nested groups; len(s) if it never closes. Iterative: deep nesting can't
    exhaust the stack."""
    n = len(s)
    stack = []  # per open group: "`", or a paren depth counter as a list [depth]
    q = None    # the quote inside the innermost paren group
    qs = []     # saved quote state of enclosing groups
    j = i
    while j < n:
        c = s[j]
        top = stack[-1] if stack else None
        if top == "`":
            if c == "\\":
                j += 2
                continue
            if c == "`":
                stack.pop()
                q = qs.pop() if qs else None
                if not stack:
                    return j + 1
            j += 1
            continue
        if top is None:  # at s[i]: open the first group
            if c == "`":
                stack.append("`")
                qs.append(None)
                j += 1
            else:
                stack.append([0])
                qs.append(None)
                j += 1  # now at the paren
            continue
        if q == "'":
            if c == "'":
                q = None
        elif c == "\\":
            j += 2
            continue
        elif s.startswith("$(", j) or c == "`":
            qs.append(q)
            q = None
            if c == "`":
                stack.append("`")
                j += 1
            else:
                stack.append([0])
                j += 1
            continue
        elif q == '"':
            if c == '"':
                q = None
        elif c in "'\"":
            q = c
        elif c == "(":
            top[0] += 1
        elif c == ")":
            top[0] -= 1
            if top[0] == 0:
                stack.pop()
                q = qs.pop() if qs else None
                if not stack:
                    return j + 1
        j += 1
    return n


def _opens_group(s, i, in_dquote=False):
    """Does a command group start at s[i]? Process substitutions don't exist inside double quotes."""
    if s[i] == "`" or s.startswith("$(", i):
        return True
    return not in_dquote and s.startswith(("<(", ">("), i)


def _group_closed(s, i, end):
    return end <= len(s) and s[end - 1] == ("`" if s[i] == "`" else ")") and end - i >= 2


_WORD_BREAK = " \t\n;|&("


def _starts_word(command, i, esc):
    r"""Does position i start a word, for `#`? Not right after an escape (`a\ #` is one word). Line
    continuations are already gone (_join_lines)."""
    return i == 0 or (command[i - 1] in _WORD_BREAK and i != esc)


def _join_lines(command):
    r"""Remove backslash-newline outside single quotes, as bash does before it reads words (`gi\<newline>t` is
    `git`). An escaped backslash (`\\`) is kept, and the newline after it is a real one."""
    if "\\\n" not in command:
        return command
    out, i, n, q = [], 0, len(command), None
    while i < n:
        c = command[i]
        if q == "'":
            q = None if c == "'" else q
            out.append(c)
            i += 1
            continue
        if c == "\\":
            if command[i + 1:i + 2] != "\n":
                out.append(command[i:i + 2])
            i += 2
            continue
        if c == "'" and q is None:
            q = "'"
        elif c == '"':
            q = None if q == '"' else '"'
        out.append(c)
        i += 1
    return "".join(out)


# with one of these before it a # may be text, unless it closes with no quote, escape or nesting in it (the second pattern)
_HOLDS = re.compile(r"\$\{|\$\[|\(\(|\[\[|\w\[|=\(|\$'|\bcase\s")
_HELD = re.compile(r"""\$\{(?:[^{}'"\\`(#]|(?<![\s;&|])#)*\}|\$?\w?\[[^\[\]'"\\`#\s]*\]|\(\([^()'"\\`#]*\)\)"""
                   r"""|\[\[\s(?:[^\[\]'"\\`#]|"[^"\\`({]*"|'[^']*')*\]\]|=\((?:[^()'"\\`#]|"[^"\\`({]*"|'[^']*')*\)""")


def _lex(command):
    """Drop comments (`#` starting a word, to the end of the line) and say whether the command is something
    this parser fully understands: no ANSI-C or locale quoting ($'…', $"…"), every quote and group closed, no
    comment inside a group. Only a command that parses may be allowed without review."""
    out, i, q, n, ok = [], 0, None, len(command), True
    esc = -1  # just after the last backslash escape
    odd = "#" in command and _HOLDS.search(_HELD.sub("", command))  # `${x:-a #}`, `(( 1 #))`: text, and the rest runs
    while i < n:
        c = command[i]
        if q == "'":
            if c == "'":
                q = None
            out.append(c)
            i += 1
            continue
        if c == "\\":
            out.append(command[i:i + 2])
            i += 2
            esc = i
            continue
        if _opens_group(command, i, q == '"'):
            end = _group_end(command, i)
            inner = command[i:end]
            if not _group_closed(command, i, end) or re.search(r"(^|[\s;|&(])#", inner[2:]):
                ok = False
            out.append(inner)
            i = end
            continue
        if q == '"':
            if c == '"':
                q = None
        elif c == "$" and command[i + 1:i + 2] in ("'", '"'):
            ok = False
        elif c in "'\"":
            q = c
        elif c == "#" and command[i - 1:i] == ")" and i != esc:
            ok = False  # a comment after `( … )`, text after `$( … )`
        elif c == "#" and _starts_word(command, i, esc):
            ok = ok and not odd
            j = command.find("\n", i)
            i = n if j < 0 else j
            continue
        out.append(c)
        i += 1
    if q:
        ok = False
    return "".join(out), ok


def _substitutions(command):
    """The commands inside $( … ), ` … `, <( … ) and >( … ) at the top level of `command` (nested ones are
    found when these are segmented in turn). Single quotes are text; $(( … )) is arithmetic, but a
    substitution inside it still counts."""
    out, i, q, n = [], 0, None, len(command)
    while i < n:
        c = command[i]
        if q == "'":
            if c == "'":
                q = None
        elif c == "\\":
            i += 2
            continue
        elif _opens_group(command, i, q == '"'):
            end = _group_end(command, i)
            inner = command[i + 1:end - 1] if c == "`" else command[i + 2:end - 1]
            if c == "$" and inner.startswith("(") and inner.endswith(")"):
                out.extend(_substitutions(inner[1:-1]))  # arithmetic: only what it substitutes
            else:
                out.append(inner)
            i = end
            continue
        elif q == '"':
            if c == '"':
                q = None
        elif c in "'\"":
            q = c
        i += 1
    return out


def _split(command, seps=None):
    """Split on unquoted && || ; | & and newlines. Command groups stay whole, and the & in a redirection
    (2>&1, >&2, &>file) isn't a separator. `seps` collects the separator before each part."""
    out, cur, i, q, before = [], [], 0, None, [""]
    s = command
    while i < len(s):
        c = s[i]
        if q != "'" and c != "\\" and _opens_group(s, i, q == '"'):
            end = _group_end(s, i)
            cur.append(s[i:end])
            i = end
            continue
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
        elif c == "&" and ((cur and cur[-1].endswith(">")) or s.startswith("&>", i)):
            cur.append(c)
        elif c in ";|&\n":
            out.append("".join(cur))
            cur = []
            two = i + 1 < len(s) and s[i + 1] == c and c in "|&"
            # after an empty part (`a |` or `a &` and a newline) the operator before it counts
            before.append(c * (1 + two) if out[-1].strip() or len(out) == 1 else before[-1])
            i += two
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    if seps is not None:
        seps += [b for b, p in zip(before, out) if p.strip()]
    return [p.strip() for p in out if p.strip()]


def _word_end(s, i):
    """The end of the shell word starting at s[i]: unquoted whitespace or an operator ends it."""
    q, n = None, len(s)
    while i < n:
        c = s[i]
        if q == "'":
            if c == "'":
                q = None
        elif c == "\\":
            i += 2
            continue
        elif _opens_group(s, i, q == '"'):
            i = _group_end(s, i)
            continue
        elif q == '"':
            if c == '"':
                q = None
        elif c in "'\"":
            q = c
        elif c.isspace() or c in ";|&<>":
            return i
        i += 1
    return n


_NAME_EQ = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]\s]*\])?\+?=")


def _assignment_end(seg, i=0):
    """If seg[i:] starts with NAME=value, the index past the value; else None."""
    m = _NAME_EQ.match(seg, i)
    return _word_end(seg, m.end()) if m else None


# variables that decide what a later command runs or loads: setting one is never routine
_EXEC_VARS = re.compile(r"(PATH|TMUX|TMUX_TMPDIR|HOME|IFS|ENV|BASH_ENV|BASH_FUNC_\w*|CDPATH|PS4|SHELLOPTS|BASHOPTS|PROMPT_COMMAND|"
                        r"LD_\w*|DYLD_\w*|GIT_\w*|PAGER|MANPAGER|LESS\w*|EDITOR|VISUAL|BROWSER|PYTHON\w*|"
                        r"NODE_\w*|NPM_CONFIG_\w*|PERL\w*|RUBY\w*|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|XDG_\w*|"
                        r"ZDOTDIR|\w*ASKPASS|PHPRC|PHP_INI_SCAN_DIR|SSH_\w*|DOCKER_\w*|TMPDIR|SHELL|BASH_\w*|"
                        r"AWKPATH|RIPGREP_CONFIG_PATH|GREP_\w*|TAR_OPTIONS|GZIP|BZIP2|XZ_\w*|ZSTD_\w*|GH_\w*|GITHUB_\w*|"
                        r"ORCH_\w*|CLAUDE_\w*|ANTHROPIC_\w*|MAKE\w*|GNUMAKEFLAGS|MFLAGS|PYTEST_\w*|CARGO_\w*|RUSTC\w*|GO\w*|COMPOSER\w*|PHP\w*|JQ_\w*)$")


def _sets_exec_var(seg):
    """Does this segment set such a variable: NAME=…, export/local/readonly NAME, for NAME in, read NAME,
    printf -v NAME, getopts … NAME?"""
    names = []
    i = 0
    while True:
        m = _NAME_EQ.match(seg, i)
        if not m:
            break
        names.append(re.match(r"[A-Za-z_]\w*", m.group(0)).group(0))
        i = _word_end(seg, m.end())
        while i < len(seg) and seg[i].isspace():
            i += 1
    words = _words(seg[i:]) or seg[i:].split()
    if words:
        head, rest = words[0], words[1:]
        if head in ("export", "local", "readonly", "declare", "typeset", "unset"):
            names += [w.split("=", 1)[0] for w in rest if not w.startswith("-")]
        elif head in ("for", "select") and rest:
            names.append(rest[0])
        elif head in ("read", "getopts", "mapfile", "readarray"):
            names += [w for w in rest if not w.startswith("-")] + [w[2:] for w in rest if w.startswith("-a")]
        elif head == "printf":
            for k, w in enumerate(rest):
                if w == "-v" and k + 1 < len(rest):
                    names.append(rest[k + 1])
                elif w.startswith("-v") and len(w) > 2:
                    names.append(w[2:])  # printf -vNAME
                elif w == "--" or not w.startswith("-"):
                    break
            if any(not re.fullmatch(r"[A-Za-z_]\w*", n) for n in names):
                return True  # a computed name (printf -v "$n"): can't tell
    return any(_EXEC_VARS.match(n) for n in names)


def _assignments_only(seg):
    """`A=1 B="$(x)"` (optionally after export/local/readonly): sets variables and runs nothing."""
    i = 0
    m = re.match(r"(export|local|readonly)\s+", seg)
    if m:
        i = m.end()
        if not seg[i:].strip():
            return False
    seen = bool(m)
    while i < len(seg):
        end = _assignment_end(seg, i)
        if end is None:
            if not m:
                return False
            n = re.match(r"[A-Za-z_]\w*", seg[i:])  # export NAME
            if not n:
                return False
            end = i + n.end()
        seen = True
        i = end
        while i < len(seg) and seg[i].isspace():
            i += 1
    return seen


_KEYWORDS = re.compile(r"^(?:\(+\s*|(?:\{|!|then|do|else|elif|if|while|until|time|nohup|exec|command|builtin|"
                       r"coproc(?:\s+[A-Za-z_]\w*(?=\s*[{(]))?)(?:\s+|$))")
_CASE_WORD = r"""(?:"[^"]*"|'[^']*'|[^\s;|&()'"]+)"""
_CASE_HEAD = re.compile(r"^case\s+" + _CASE_WORD + r"\s+in\s+(?=\S)")
# a case branch's pattern, only when a command follows it (`(reboot)` stays a subshell)
_CASE_PAT = re.compile(r"^" + _CASE_WORD + r"(?:\s*\|\s*" + _CASE_WORD + r")*\s*\)\s+(?=\S)")
# a function definition: `name () {`, `function name {`. Its body is checked like any command; a command that
# defines a function is never allowed (a later `cat` could be that function)
_FUNC = re.compile(r"^(?:function\s+[^\s(){};|&]+(?:\s*\(\s*\))?|[^\s(){};|&=\"']+\s*\(\s*\))\s*")
_WRAPPERS = [
    re.compile(r"^env(\s+(-u\s*\S+|-[iS0v]+|--(?!c)[\w-]+(=\S+)?))*+\s+(?!-\w*C|--c)"),
    re.compile(r"^nice(\s+(-n\s*-?\d+|-\d+|--adjustment=\S+))*\s+"),
    re.compile(r"^ionice(\s+(-[cnp]\s*\S+|-t))*\s+"),
    re.compile(r"^timeout(\s+(-[sk]\s*\S+|--[\w-]+(=\S+)?|-v))*\s+\S+\s+"),
    re.compile(r"^stdbuf(\s+-\S+)*\s+"),
    re.compile(r"^(?:unbuffer|chronic)\s+"),
    re.compile(r"^flock(?:\s+-[sxeunoFv]*[wE](?:\s+|=)?\S+|\s+--(?:wait|timeout|conflict-exit-code)(?:\s+|=)\S+|\s+-[sxeunoFv]+|\s+--(?:shared|exclusive|unlock|nonblock|nb|close|no-fork|verbose))*+\s+(?!-)\S+\s+(?!-)"),  # an option after the lock file (-c, --comm…): see _segments
]
_XARGS = re.compile(r"^xargs(\s+(-[0rtpx]+|-[nIPLdEsa]\s*\S+|--[\w-]+(=\S+)?))*\s+")
_WATCH = re.compile(r"^watch(\s+(-[ndgq]\s*\S+|-\w+|--[\w-]+(=\S+)?))*\s+")
_TRAILER = re.compile(r"(?:^|\s)(?:\}|fi|done|esac)$")


def _strip_trailers(seg):
    """Drop closing words at the end: `cmd; }`, `cmd )`, `cmd; done`. A lone closing word is kept (it is shell
    syntax). A loop, so it stays linear."""
    while True:
        if seg.endswith(")") and seg.count(")") > seg.count("("):
            seg = seg[:-1].rstrip()
            continue
        m = _TRAILER.search(seg)
        if not m or m.start() == 0:
            return seg
        seg = seg[:m.start()].rstrip()
_SHELL_C = re.compile(r"^(?:(?:ba|z|da|k)?sh\s+(?:(?:[-+]\w*o\s+\w+|[-+]O\s+\w+|--[\w-]+|[-+]\w+)\s+)*-\w*c\w*"
                      r"|flock(?:\s+-[sxeunoFv]*[wE](?:\s+|=)?\S+|\s+--(?:wait|timeout|conflict-exit-code)(?:\s+|=)\S+|\s+-[sxeunoFv]+|\s+--(?:shared|exclusive|unlock|nonblock|nb|close|no-fork|verbose))*+\s+(?!-)\S+\s+(?:-c|--command))\s+(?:--\s+)?(.+)$", re.S)
# env -C DIR: a cd in a child shell, around the command
_ENV_CD = re.compile(r"^(env(?:\s+(?:-u\s*\S+|-[iS0v]+|--(?!c)[\w-]+(?:=\S+)?))*)\s+(?:-[i0v]*C\s*|--c\w*(?:=|\s+))"
                     r"""((?:"[^"]*"|'[^']*'|\\.|[^\s"'\\])+)\s+(?=\S)""")
# trap 'script' EXIT, bash <<< 'script'
_SCRIPT = re.compile(r"""(?:trap\s+(?:--\s+)?|(?:ba|z|da|k)?sh\b[^<]*<<<\s*)((?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|[^\s"'\\])+)""", re.S)
_SUDO = re.compile(r"""^(?:"?\$(?:\w+|\{[^{}\s]*\})"?\s+)++(?=[^-\s])|"""  # $SUDO git push
                   r"^setsid(?:\s+-\S+)*\s+(?=[^-\s])|^(sudo|doas|run0)(\s+-\S+(\s+\S+)?)*?\s+(?=[^-\s])")
# shell syntax that runs nothing by itself: a loop or case header (its words are data), a block's closing word
# with only redirections after it
_REDIR = r"\d*(?:>>?|<|&>>?|>\|)\s*(?:&[\d-]|[^\s;|&<>]+)"
# a redirection before the command, or `>|` (where _split ends a part)
_ODD_REDIR = re.compile(r"^\d*&?[<>]++[&|]?\s*\S+\s+\S|(?<!\\)>$")
_SYNTAX = re.compile(r"^(?:(?:for|select)\s+[A-Za-z_]\w*(?:\s+in(?:\s.*)?)?|case\s+" + _CASE_WORD + r"\s+in|(?:done|fi|esac|\}|\))"
                     r"(?:\s*" + _REDIR + r")*)\s*$", re.S)


_SYS_BIN = re.compile(r"^(?:/usr(?:/local)?)?/s?bin/[^/]+$|^/opt/homebrew/bin/[^/]+$")
# repo tools that run repo code anyway (vendor/bin/phpunit, node_modules/.bin/vitest)
_REPO_RUNNERS = {"phpunit", "pest", "paratest", "artisan", "vitest", "jest", "mocha", "playwright", "pytest"}


# what a managed session itself needs of orch: leave, launch, send, watch, retire, decide … are the master's or the user's
_SESSION_VERB = r"(?:status|waiting|blocked|done|report|ask|whoami|join|pending|snapshot)\b"


def _first_word(seg, notes=None):
    """Normalise the command word: strip quotes and a leading backslash, and drop a directory prefix. A prefix
    other than a system bin directory (`./x/cat`, a repo script named like a tool) makes the command unparsed
    for allow: the file there could be anything."""
    m = re.match(r"""^(["']?)\\?([^\s"']+)\1(?=\s|$)""", seg)
    if not m:
        return seg
    word = m.group(2)
    if "/" in word and not word.endswith("/"):
        base = word.rsplit("/", 1)[1] or word
        if notes is not None and not _SYS_BIN.match(word) and base not in _REPO_RUNNERS:
            notes["held"] = True
            if re.search(_RUNS, seg[m.end():].translate(_UNQUOTE)):
                notes["ok"] = False  # `vendor/bin/sail bash -c 'git push'`
        word = base
    if word == "orchagent" and re.match(r"\s+" + _SESSION_VERB, seg[m.end():]):
        word = "orch"  # which it hands these to
    return word + seg[m.end():]


def _strip(seg, notes=None):
    seg = seg.strip()
    if _assignments_only(seg):
        return seg
    seg = _strip_trailers(seg)
    while True:
        i = 0
        while True:  # every leading VAR=value: the command is what runs (before any path-prefix strip)
            end = _assignment_end(seg, i)
            if end is None or end >= len(seg) or not seg[end].isspace():
                break
            if _sets_exec_var(seg[i:end]):
                return seg  # PATH=… cmd: keep the assignment, so the segment isn't mistaken for plain `cmd`
            i = end
            while i < len(seg) and seg[i].isspace():
                i += 1
        if i:
            new = seg[i:]
        else:
            if notes is not None and _ODD_REDIR.search(seg):
                notes["ok"] = False  # `>"a b" git push`: the floors see _readings
            new = _first_word(seg, notes)
            new = _KEYWORDS.sub("", new, count=1)
            new = _CASE_HEAD.sub("", new, count=1)  # case WORD in PATTERN) cmd: the command is what runs
            new = _CASE_PAT.sub("", new, count=1)
            f = _FUNC.match(new)
            if f and not _assignments_only(new):
                if notes is not None:
                    notes["held"] = True
                new = new[f.end():]
            for w in _WRAPPERS:
                if notes is not None and re.match(r"flock(\s|$)", new):
                    notes["ok"] = False  # flock's own argument parsing is easy to misread: never auto-allowed
                new = w.sub("", new, count=1)
        new = new.strip()
        if new == seg:
            return seg
        seg = new


_SPACE = re.compile(r"\s*")


def _prefix(seg):
    """Where each leading NAME=value word of `seg` starts, then where what follows them does."""
    at = [0]
    while (end := _assignment_end(seg, at[-1])) and end < len(seg) and seg[end].isspace():
        at.append(_SPACE.match(seg, end).end())
    return at


def _behind(seg, notes=None):
    """`seg` as _strip leaves it (an assignment to an _EXEC_VARS variable is kept), then what is behind the kept
    assignments, stripped in turn: the last is the command itself. [] if nothing is left."""
    chain = [_strip(seg, notes)]
    while (i := _prefix(chain[-1])[-1]) and not _assignments_only(chain[-1]):
        rest = _strip(chain[-1][i:], notes)
        if not rest:
            break
        chain.append(rest)
    return chain if chain[0] else []


def is_syntax(seg):
    """A segment that runs nothing itself: assignments, a loop/case header, a block's closing word."""
    return _assignments_only(seg) or bool(_SYNTAX.match(seg))


# a heredoc: <<WORD, <<-WORD, <<'WORD', <<"WORD"; its body runs to a line holding only WORD
_HEREDOC = re.compile(r"""<<(-?)[ \t]*(['"]?)([A-Za-z_][\w.-]*)\2([^\n]*)\n""")
_BLANK_BODY = str.maketrans({"'": " ", '"': " ", "#": " "})
# commands that only read a heredoc body as text (a report, a message, file contents)
_TEXT_SINKS = {"orch", "cat", "tee", "git", "gh"}
# a heredoc these read is a program: the rules marked `programs` see it whole
_INTERP = r"(?:python[\d.]*|node|deno|bun|perl|ruby|php|lua|fish|setsid|systemd-run|script|strace|parallel)"


def _head(seg):
    """The name of the program a simple command runs, behind assignments and wrappers."""
    chain = _behind(seg)
    return chain[-1].split()[0].rsplit("/", 1)[-1] if chain else ""


# simple ${…} and arithmetic, which hold no heredoc; and what may hold a `<<`, quote or `)` this scanner would misread:
# arithmetic, other ${…}, backticks; outside double quotes also $'…', case, functions, a=( … ), @( … ), a[…], [[ … ]]
# the ${…} this parser reads as a value. Not: ${ cmd; } and ${|cmd; } (they run it), ${x:=v} (sets x), ${!x}, ${x@P}
_PARAM = re.compile(r"\$\{#?(?:[A-Za-z_]\w*|\d+|[@*#?$!-])(?:\[(?:[@*]|\$?\w+)\])?(?:\}|:?[-+?]|[#%/^,])")
# …; $\ or <\ and a newline (bash joins them to `${` or `<<` later); whitespace and control characters that bash takes
# for part of a word
_ODD = re.compile(r"\$\{[\s|]|[$<]\\\n|[^\S \t\n]|[\x00-\x08\x0e-\x1b\x7f-\x9f]")
_WORDS = re.compile(r"\(\((?![\s\d+*/%<>=!&|()-]*\)\))|[?*+@!]\(|(?<![^\s;&|()<>=:])~[-+\d]")  # (( x )), @( … ), ~- (a folder cd left)
_COPROC = re.compile(r"(?:[({!\s]|(?:then|do|else|if|elif|while|until|time)\s)*coproc\s")
_PLAIN = re.compile(r"\$\{#?\w+(?:\[[\w@*$]+\])?(?::?[-+?][\w./:@%+, -]*|[%#/^,]{1,2}[\w./*-]*)?\}"
                    r"|\$?\(\([^()<>'\"`\\#\[{]*\)\)")
_UNSURE_DQ = re.compile(r"\$\{|\$\[|\$\(\(|`")
_UNSURE = re.compile(_UNSURE_DQ.pattern + r"|\(\(|\$'|(?<![^\s;&|(])(?:case|function)\s|(?<=[^\s;&|(<>])\(|\(\)|\)#"
                     r"|\w\[(?![^\s\]<]*\])|(?<![^\s;&|(])\[\[\s(?![^\n<]*\s\]\])")


def _drop_text_heredocs(command, programs):
    """Remove heredoc bodies that a text-reading command consumes, so the words in a report or a commit message
    aren't matched as commands. A body stays when it goes to anything else (bash, ssh, python, sudo tee …) or
    when the line pipes onward (`cat <<EOF | bash`). Quoting is tracked the way bash does it: a `<<` inside
    quotes is text (and the lines after it are commands), but one inside `"$( … )"` is a real heredoc.
    The bodies an interpreter reads are added to `programs`.

    Returns (text, sure). Not sure (or a ${…} that isn't a _PARAM): the text is as given, every body in it,
    and the caller must not allow it."""
    here = re.search(r"(?<!<)<<(?!<).*\n", command) is not None
    # bash joins backslash-newline in an unquoted body (and in the terminator search) but not in a quoted
    # one; rather than model that, keep every body as commands
    sure = not here or "\\\n" not in command
    out, last, i, n = [], 0, 0, len(command)
    stack = ["n"]  # n: normal, s: '…', d: "…", c: $( … ) or <( … ), p: ( … )
    start, outer = 0, []  # where the simple command at i starts, and those around it
    skip_at = skip_to = None
    esc = -1  # just after the last backslash escape
    while i < n:
        if i == skip_at:  # reached the heredoc's body: jump past its terminator line
            i, skip_at = skip_to, None
            start = i
            continue
        c, top = command[i], stack[-1]
        if top == "s":
            if c == "'":
                stack.pop()
            i += 1
            continue
        if c == "\\":
            i += 2
            esc = i
            continue
        if top != "d" and _WORDS.match(command, i):
            sure = False
        m = _PLAIN.match(command, i)
        if m:
            i = m.end()
            continue
        if here and (_UNSURE_DQ if top == "d" else _UNSURE).match(command, i) or \
                command.startswith("${", i) and not _PARAM.match(command, i):
            sure = False
        if command.startswith("$(", i) or (top != "d" and command.startswith(("<(", ">("), i)):
            stack.append("c")
            outer.append(start)
            i += 2
            start = i
            continue
        if top == "d":
            if c == '"':
                stack.pop()
            i += 1
            continue
        if c in "'\"":
            stack.append("s" if c == "'" else "d")
        elif c == "(":
            stack.append("p")
            outer.append(start)
            start = i + 1
        elif c == ")" and top in "cp":
            # after $( … ) the command around it goes on; what follows ( … ) feeds the group: never a text reader
            start = outer.pop() if stack.pop() == "c" else (outer.pop(), i)[1]
        elif c in ";|&\n":
            if not (c in "|&" and i > 0 and i != esc and command[i - 1] in "<>") and not command.startswith("&>", i):
                start = i + 1  # not the operator of a redirection (>| >& <& &>)
        elif c == "#" and _starts_word(command, i, esc):
            j = command.find("\n", i)  # a comment: a `<<` in it is no heredoc
            i = n if j < 0 else j
            continue
        elif command.startswith("<<<", i):  # a here-string, not a heredoc
            i += 3
            continue
        elif here and command.startswith("<<", i) and skip_at is None:
            m = _HEREDOC.match(command, i)
            # a delimiter that goes on (<<E'F'), a second heredoc, a group that ends, or a quote that opens on the line
            if not m or not re.match(r"[ \t;|&<>]|$", m.group(4)) or re.search(r"[()`\r]|<<", m.group(4)) or \
                    _words(m.group(4)) is None:
                sure = False
            else:
                dash, word, rest = m.group(1), m.group(3), m.group(4)
                end = re.compile(r"^" + (r"\t*" if dash else "") + re.escape(word) + r"$", re.M) \
                    .search(command, m.end())
                reader, piped = command[start:i], "|" in rest.replace("||", "")
                heads = [_head(reader)] + [_head(x) for x in _split("x" + rest)[1:] if piped]
                if re.match(r"\s*(\)|\}|(done|fi|esac)\b)", reader):  # `(python3 -) <<E`
                    heads += re.findall(r"(?<![\w.-])" + _INTERP + r"(?![\w.-])", command[:i])
                programs += [h + " <<\n" + command[m.end():end.start() if end else n]
                             for h in heads if re.fullmatch(_INTERP, h)][:1]
                if not end:
                    sure = False
                    break  # unterminated: leave it, and everything after, as is
                body = command[m.end():end.start()]
                # only a plain reader: behind a kept assignment it may be any program (PATH=…), >( … ) may run the body,
                # and a case's `)` and backticks aren't tracked
                if heads[0] in _TEXT_SINKS and not piped and len(_behind(reader)) == 1 and \
                        not re.search(r"\bcase\s|[&|`(]", reader) and ">(" not in rest:
                    out.append(command[last:i] + rest + "\n")
                    if not m.group(2) and any(not _PARAM.match(body, x.start()) for x in re.finditer(r"\$\{", body)):
                        sure = False
                    if not m.group(2) and re.search(r"\$\(|`|\$\[", body):
                        # unquoted delimiter: bash runs the body's $( ) and ` ` (quotes in it are just text).
                        # Keep each line as `: line`, quotes and # blanked, so the substitutions are checked
                        lines = [": " + ln.translate(_BLANK_BODY) + "\n" for ln in body.split("\n") if ln.strip()]
                        out.extend(lines)
                        sure = sure and all(_lex(ln)[1] for ln in lines)  # a `$(` that ends on a later line
                    last = end.end()  # the body and its terminator line are text, not commands
                elif not _lex(body)[1]:
                    sure = False  # a quote it opens would swallow the commands after it
                skip_at, skip_to = m.end(), end.end()
            i += 2
            continue
        i += 1
    out.append(command[last:])
    return "".join(out) if sure else command, sure


_ORCH_REPORT = re.compile(r"^orch\s+(status|waiting|blocked|done|report|ask)\b")


def _blank_quoted(seg):
    """Replace quoted strings with "" (not a redirection's target): what's inside is prose, not commands."""
    out, i, n = [], 0, len(seg)
    while i < n:
        c = seg[i]
        if c == "\\":
            out.append(seg[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            j = i + 1
            while j < n and seg[j] != c:
                j += 2 if (seg[j] == "\\" and c == '"') else 1
            # a redirection's target (also a quoted part of one: > /tmp/"../x") or a heredoc marker
            keep = re.search(r"[<>]\s*[^\s<>;|&]*$", "".join(out))
            out.append(seg[i:j + 1] if keep else '""')
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


MAX_DEPTH = 16       # nested substitutions / bash -c / eval deeper than this: no allow, flat split for floors
MAX_SECONDS = 4.0    # checking a command takes longer than this: the master sees it (the hook times out at 10)
MAX_COMMAND = 10000  # longer commands aren't parsed: the master sees them (Claude Code itself always asks)
MAX_CLASSIFY = 2.0   # of those seconds, how long the commands are checked one by one before _every_command
# nested wrappers make one text be read many ways. Past these it isn't parsed: judge:too-slow, or the floor or deny
# that _every_command finds
MAX_WORK = 150_000   # characters parsed, over all nested parses
MAX_SEGMENTS = 6000  # that one text may give
MAX_FLOCK = 64       # words of a flock command with unknown options


class _Aside(str):
    """An item among the segments that isn't a command: a mark below, or a program an interpreter reads."""


_ENTER = _Aside()  # a child shell starts (bash -c, $( … )): its `cd` ends with it, its branch switch doesn't
_AGAIN = _Aside()  # as _ENTER, for a $( … ) that is read once more: its variables are already known
_LEAVE = _Aside()  # the end of either


class _TooMuch(Exception):
    """Past a limit above."""


_UNQUOTE = str.maketrans("", "", "'\"\\")
_MOVES = re.compile(r"\b(cd|pushd|popd|switch|checkout|stash|rebase|branch|symbolic-ref)\b")  # may change the folder or the branch
# what runs a command given as arguments or a string, at a place only its own option parsing tells
_RUNS = r"(?:^|[\s/])(?:(?:ba|z|da|k)?sh|eval|flock|watch|xargs|sudo|doas|run0|timeout|env|setsid|nohup)\s"
_RUNNER = re.compile(_RUNS + r"|^\s*(?:(?:\w+=\S*|then|do|else|if|while|until|!|time)\s+)*+\d*[<>]")  # or a redirection before it


def _readings(command):
    """The backstop for a command the parser may misread: simple readings of its text, whatever the quotes seem to say.
    Each is every piece of every line, quotes gone, also behind `sh -c`, timeout …; comments kept and removed, a
    backslash at a line's end joining and not. For floors and denies only: there may be too many."""
    split, whole = (command.replace("\\\n", x).translate(_UNQUOTE) for x in ("\n", ""))
    texts = [command, split, whole, re.sub(r"(^|[\s;&|()])#.*", r"\1", split)]
    for _ in range(MAX_DEPTH):  # each substitution as one word, for `TMUX=$(a $(b)) tmux`
        whole = re.sub(r"\$\([^()]*\)|`[^`]*`", "x", whole)
    for text in dict.fromkeys(texts + [whole]):
        out = []
        text = re.sub(r"&>|[<>]&|>\|", ">", re.sub(r"((?<!\S)\d+)?[<>]&[\d-]+", " ", text))
        for part in re.sub(r"(\{[^\s{},;&|()`]*,[^\s{};&|()`]*\})|[;&|\n()`{}]+|\$\(|[<>]\(", lambda m: m[1] or "\n", text).split("\n"):
            chain = _behind(part)
            out += dict.fromkeys(chain[-1:] + chain[:1])
            w = part.split() if _RUNNER.search(part) else ()
            for k in range(1, len(w)):
                tail = re.sub(r"^(-c|--com\w*=)(?=\S)", "", " ".join(w[k:k + 16]))  # flock -c'script'
                out += _behind(tail)[-1:]
        yield out


def _every_command(command):
    """For a command past a limit: its _readings, shortest first in case time runs out, and the programs in it."""
    first = {}
    text = _join_lines(command).translate(_UNQUOTE)
    for m in re.finditer(r"(?<![\w.-])" + _INTERP + r"(?![\w.-])", text):
        first.setdefault(m.group(0), text[m.start():])
    return sorted(dict.fromkeys(itertools.chain(*_readings(command))), key=len) + list(first.values()) + \
        [_Aside(x) for x in first.values()]


def _commands(segs):
    """The commands among `segs`, each as often as it is run."""
    out, again = [], 0
    for s in segs:
        if s is _AGAIN or (again and s is _ENTER):
            again += 1
        elif again:
            again -= s is _LEAVE
        elif not isinstance(s, _Aside):
            out.append(s)
    return out


class _Cd(str):
    """A cd as the parser saw it. `holds`: this shell moves, if the folder exists; `sure`: what follows runs only then;
    `top`: not in a group."""
    holds = sure = top = False


_LOST = _Cd("cd -")  # from here on the folder isn't known


def _moved(segs):
    """`segs` of a text run by eval, sudo, xargs …: a cd in it may or may not move this shell."""
    return segs + [_LOST] if any(isinstance(x, _Cd) for x in segs) else segs


class _Xargs(str):
    """An xargs command. `source`: the commands piped into it, or None if its input may be anything else."""


def _pipe_source(fed, seg):
    """The pipeline `fed` as text; None without one, when it is the end of a group (`(a; b) | xargs`: only b is known
    here), or when the input of one of them or of the xargs `seg` is redirected."""
    plain = all(_strip_trailers(p) == p and not _SYNTAX.match(p) for p in fed)
    return " | ".join(fed) if fed and plain and "<" not in "".join(fed) + seg else None


def segments(command: str) -> list:
    """Every simple command in `command`, looking through bash -c, eval, sudo, env, timeout, xargs, watch,
    nice and time wrappers, shell keywords, and command and process substitutions."""
    return [s for s in _segments(command, 0, {"ok": True}) if not isinstance(s, _Aside)]


def _segments(command, depth, notes):
    """The segments of `command` and the _Asides between them. Each text is parsed once per depth. In `notes`, "ok" False:
    it may be misparsed (no allow, and the floors also see _readings); "held": parsed, but no allow. Past a limit,
    notes["slow"] is set and the outermost call returns _every_command."""
    if "memo" not in notes:
        notes.update(memo={}, work=0)
        try:
            return _segments(command, depth, notes)
        except _TooMuch:
            notes.update(ok=False, slow=True)
            return _every_command(command)
    key = (command, depth)
    if key not in notes["memo"]:
        notes["work"] += len(command or "") + 20
        if depth > MAX_DEPTH or (notes["work"] > MAX_WORK and depth):
            raise _TooMuch
        notes["memo"][key] = _parse(command, depth, notes)
        if len(notes["memo"][key]) > MAX_SEGMENTS:
            raise _TooMuch
    return notes["memo"][key]


def _parse(command, depth, notes):
    out, programs, moved = [], [], False
    # heredocs first, on the text as written: a body is dropped only when no line continuation is anywhere
    command, sure = _drop_text_heredocs(command or "", programs)
    if re.search(r"(^|[\s;|&()])#.*\\\n", command):
        notes["ok"] = False  # a backslash that ends a comment joins nothing
    command, ok = _lex(_join_lines(command))
    out.extend(map(_Aside, programs))
    if re.search(r"(^|[\s;&|(`])case\s", command):
        ok = False  # a case pattern's `)` isn't modelled where groups are matched
    if not (ok and sure) or _ODD.search(command):
        notes["ok"] = False  # no allow, and the floors also see _readings
    for inner in _substitutions(command):
        out += [_ENTER, *_segments(inner, depth + 1, notes), _LEAVE]
    seps, pipe = [], []  # `pipe`: the commands whose output reaches this one
    parts = _split(command, seps)
    last_cd = max((k for k, x in enumerate(parts) if re.search(r"\b(cd|pushd|popd|switch|checkout)\b",
                                                               x.translate(_UNQUOTE))), default=-1)
    loop = group = 0
    went = doubt = False  # this and-or list has a cd; one that may be skipped (`a && cd x`)
    for k, (seg, sep) in enumerate(zip(parts, seps)):
        fed = pipe if sep == "|" else []
        pipe = fed + [seg]
        # after `cd x && a &` this shell never moved, after `a && cd x;` perhaps not; a loop's later rounds start
        # where its cd or git switch went
        if went and sep == "&" or doubt and sep not in ("&&", "|") or re.match(r"do(\s|$)", seg) and k < last_cd:
            out.append(_LOST)
            doubt = False
        went = went and sep in ("&&", "||", "|")
        loop += bool(re.match(r"do(\s|$)", seg)) - bool(re.match(r"done\b", seg))
        raw, prose = seg, _blank_quoted(seg)
        within = group
        group = max(0, group + (prose[0] == "{") - (prose[0] == "}") + prose.count("(") - prose.count(")"))
        if _COPROC.match(seg):
            notes["ok"] = False
        for inner in _substitutions(seg) if moved else ():  # it runs in the new folder or on the new branch
            out += [_AGAIN, *_segments(inner, depth + 1, notes), _LEAVE]
        moved = moved or bool(_MOVES.search(seg.translate(_UNQUOTE)))
        seg = _strip(seg, notes)
        if not seg:
            continue
        if re.match(r"(cd|pushd|popd)(\s|$)", seg):
            # only a plain cd in this shell moves it: not `env cd`, `cd x |`, `( cd x )`, `if …; then cd x`
            seg = _Cd(seg)
            seg.holds = loop < 1 and sep not in ("|", "||") and seps[k + 1:k + 2] != ["|"] and re.match(r"(cd|pushd)(\s|$)", raw) \
                and not re.search("[<>]", re.sub(r"\d*>>?\s*(/dev/null(?=\s|$)|&\d)|&>\s*/dev/null(?=\s|$)", "", raw))
            # its folder may not exist (yet), unless all that follows needs it to
            seg.sure = all(x == "&&" for x in seps[k + 1:])
            seg.top = not (within or group)
            went, doubt = True, doubt or sep == "&&"
        behind = _behind(seg)[1:]
        if behind:
            # `HOME=x git push`: the segment stays as written (never allowed; rules on the assignment see it),
            # and what it runs is checked like any command, so the assignment hides it from no floor or deny
            out += _moved(_segments(behind[-1], depth + 1, notes))
        m = _SHELL_C.match(seg)
        if m:
            try:
                inner = shlex.split(m.group(1))[0]
            except (ValueError, IndexError):
                inner = m.group(1).strip("'\"")
            out += [_ENTER, *_segments(inner, depth + 1, notes), _LEAVE]
            rest = m.group(1)[_word_end(m.group(1), 0):]
            if rest.strip():
                # $0/$1… arguments or an outer redirection: the floors see them (as `: …`), no allow
                notes["held"] = True
                if re.search(r"\$\{?!?[\d@*]", inner):
                    notes["ok"] = False  # `sh -c '"$@"' x git push`
                out.append(": " + rest.strip())
            continue
        if re.fullmatch(r"(ba|z|da|k)?sh(\s+-\S*)*", seg) and fed:
            w = _words(_strip(fed[-1])) or [""]
            if w[0] in ("echo", "printf"):  # echo 'git push' | bash
                script = re.sub(r"^(-\w+\s+)*", "", " ".join(w[1:])).replace("\\n", "\n")
                out += [_ENTER, *_segments(script, depth + 1, notes), _LEAVE]
        if re.match(r"^eval(\s|$)", seg):
            rest = seg[4:].strip()
            if "$" in rest or "`" in rest:
                notes["held"] = True  # eval re-reads what its variables expand to: can't be known here
            try:
                rest = " ".join(shlex.split(rest))
            except ValueError:
                pass
            out.extend(_moved(_segments(rest, depth + 1, notes)))
            continue
        m = _XARGS.match(seg) or _WATCH.match(seg)
        if m:
            # the segment stays (it is judged as itself); what it runs is also checked, for floors. watch runs
            # its arguments through sh -c, so they are a script
            inner = seg[m.end():]
            if seg.startswith("watch"):
                w = _words(inner)
                inner = " ".join(w) if w else inner
            else:
                seg = _Xargs(seg)
                seg.source = _pipe_source(fed, seg)
            out.append(seg)
            out.extend(_moved(_segments(inner, depth + 1, notes)))
            continue
        if re.match(r"flock(\s|$)", seg):
            # flock with options this parser doesn't know: show the floors every tail of its words, so the
            # command it runs is seen wherever it starts
            notes["ok"] = False
            w = _words(seg) or seg.split()
            if len(w) > MAX_FLOCK:
                raise _TooMuch
            out.append(seg)
            out.extend(" ".join(w[k:]) for k in range(1, len(w)))
            for x in w[1:]:  # -c'script' / --command=script: the attached script runs too
                script = x[2:] if x.startswith("-c") and len(x) > 2 else x.split("=", 1)[1] \
                    if x.startswith("--com") and "=" in x else None
                if script:
                    out.extend(_moved(_segments(script, depth + 1, notes)))
            continue
        if _ORCH_REPORT.match(seg):
            seg = _blank_quoted(seg)  # a status message is prose; its substitutions were checked above
        out.append(seg)
        m = _ENV_CD.match(seg)
        if m:
            cd = _Cd("cd -- " + m[2])
            cd.holds = cd.sure = cd.top = True
            out += [_ENTER, cd, *_segments(f"{m[1]} {seg[m.end():]}", depth + 1, notes), _LEAVE]
            continue
        m = _SCRIPT.match(seg)
        if m:
            script = _segments((_words(m.group(1)) or [""])[0], depth + 1, notes)
            # (`trap 'rm -rf "$T"' EXIT` is everyone's clean-up)
            out += [_ENTER, *(x for x in script if not (seg[0] == "t" and re.match(r"rm\b.*\$", x))), _LEAVE]
        for m in re.finditer(r"\s-(?:exec|ok)(?:dir)?\s+", seg) if seg.startswith("find ") else ():
            m = _SHELL_C.match(seg[m.end():])  # find -exec sh -c '…'
            if m:
                out += [_ENTER, *_segments((_words(m.group(1)) or [m.group(1)])[0], depth + 1, notes), _LEAVE]
        m = _SUDO.match(seg)
        if m:
            out.extend(_moved(_segments(seg[m.end():], depth + 1, notes)))
    return out


# ---------------------------------------------------------------- policy rules

# orch's controls; `orchagent` starts the master or passes on to orch, so all of it but a session's own verbs
_ORCH_CONTROL = rf"(?:orch\s+(?!{_SESSION_VERB})[\w-]|orchagent(?![\w./-])(?!\s+{_SESSION_VERB}))"
# the same behind a launcher or `find -exec`: orchagent only where a command starts, as it is also this repo's name
_RUNS_ORCH = (rf"""(?:.*(?<![\w.-])orch\s+(?!{_SESSION_VERB})[a-z_]|(?:.*[;&|(\n])?"""
              r"""(?:\s*(?:-\S+(?:\s+(?!\S*orchagent)[^\s-]\S*)?|\w+=\S*|\d\S*|(?:[^\s"']*/)?(?:env|nohup|timeout|nice|ionice|"""
              r"""stdbuf|exec|command|time|setsid|script|strace|(?:ba|z|da|k)?sh))(?=\s))*+"""
              rf"""\s*["']?(?:[^\s"'=]*/)?orchagent(?![\w./-])(?!\s+{_SESSION_VERB}))""")
# a program that drives orchAgent's tmux server (it names the socket, or tmux, a control and the quoted name) or Kitty
_DRIVES = r"""(?:(?=.*\btmux\b)(?:.*(?:(?<![\w-])-[2CDhlNuUvV]*L[\s"',]{0,40}orchagent(?![\w./-])|(?<![\w-])-S[\s"',]{0,40}[^\s"',]{0,200}orchagent(?![\w.-])|TMUX(?:_TMPDIR)?(?:["']?\]?\s{0,9}[=:]|["']\s{0,9},)[\s"'`bfru]{0,9}[^\s"']{0,200}orchagent(?![\w.-])|tmux-(?:\d|[^\w\s/])[^/\n]{0,40}/orchagent(?![\w.-]))|(?=.*["'`]orchagent["'`]).*(?:(?<![\w-])-[2CDhlNuUvV]*[LS](?![\w-])|\b(?:send-(?:keys|prefix)|(?:paste|load|set)-buffer|display-popup|run-shell|if-shell|pipe-pane|respawn-(?:pane|window)|new-(?:session|window)|split-window|kill-(?:pane|window|session|server)|attach-session|source-file|set-hook|bind-key)\b))|.*\bkitt(?:y|en)\b[\s"',]+@)"""


def _placeholders(cfg):
    esc = lambda p: re.escape(os.path.realpath(str(p)))
    home, state = str(Path.home()), os.path.realpath(str(cfg.state_dir))
    above, d = {re.escape(home), re.escape(os.path.realpath(home))}, state  # the folders whose CLAUDE.md the master loads
    while d not in (os.path.realpath(home), "/"):
        above.add(re.escape(d))
        d = os.path.dirname(d)
    config_path = "(?!)"
    if cfg.path:  # with config.note_state's file beside it; `path` itself may be a link
        name = re.escape(cfg.path.name)
        config_path = rf"(?:{esc(cfg.path)}|{esc(cfg.path.parent)}/(?:{name}|\.{name}\.state))"
    files = [esc(cfg.state_dir), esc(cfg.policy_dir), config_path]
    for p in (cfg.state_dir, cfg.policy_dir):  # as a program spells them: '~/.config/x', home / '.config' / 'x', join(home, '.config/x')
        if Path(p).is_relative_to(home):
            files.append(r"""(?:~/|[\w)\]"']\s*[/+,]\s*f?["']/?|\}/)""" + r"""(?:/|["']\s*[/,]\s*["'])""".join(
                map(re.escape, Path(p).relative_to(home).parts)))
    return {"{orch}": _ORCH_CONTROL, "{runs_orch}": _RUNS_ORCH, "{drives}": _DRIVES, "{above}": f"(?:{'|'.join(sorted(above))})",
            "{orch_files}": f"(?:{'|'.join(files)})", "{home}": re.escape(home), "{git}": GIT, "{git_ro}": GIT_RO, "{state_dir}": esc(cfg.state_dir),
            "{policy_dir}": esc(cfg.policy_dir), "{port}": str(cfg.port),
            "{config_path}": config_path}


def _compile(pattern, ph):
    for k, v in ph.items():
        pattern = pattern.replace(k, v)
    return re.compile(pattern)


def _load_rules_file(path, cfg, layer=False):
    """The rules in one policy file. In a user layer, a rule may be just `name` (+ `tool`) and `disabled = true`."""
    raw = tomllib.loads(Path(path).read_text())
    rules = []
    for r in raw.get("rule", []):
        if layer and r.get("disabled"):
            rules.append({"name": r["name"], "disabled": True, "tool_src": r.get("tool")})
            continue
        if r["category"] not in SEVERITY:
            raise ValueError(f"bad category {r['category']!r}")
        if r.get("check") and r["check"] not in CHECKS:
            raise ValueError(f"unknown check {r['check']!r}")
        rules.append({
            "name": r["name"], "category": r["category"], "tool_src": r.get("tool", "Bash"),
            "tool": re.compile(r"^(" + r.get("tool", "Bash") + r")$"),
            "pattern": _compile(r.get("pattern", ""), _placeholders(cfg)) if "pattern" in r else None,
            "check": r.get("check"),
            "when_branch_default": r.get("when_branch_default"),
            "local_only": bool(r.get("local_only")),
            "programs": bool(r.get("programs")),
        })
    return rules


# Byte-for-byte copies of earlier templates, as `orch setup` 0.2.0–0.2.7 wrote as the user's policy.toml. An untouched
# copy holds no choices of the user's, so it's ignored and the current shipped rules apply.
SHIPPED_COPIES = {
    "9b229bfceaeb9c618abd6d8f03267988cbc0e144aaf8642ba3faa355291b77ae",
    "96850f4be44c81790a0dd25465937a2c61391e826262dffaf4ee5995ec14e0d5",
    "4b5b82b1b70cec815c066b2f7472d9d493e0d9ef357b00a7accf9d78530dc00e",  # the 0.2.8 template, copied by hand
}



def is_untouched_copy(path):
    """True for a policy.toml that an older `orch setup` copied from the template and nobody edited."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest() in SHIPPED_COPIES
    except OSError:
        return False


_cache = {}


def _key(path):
    try:
        return (str(path), path.stat().st_mtime_ns, path.stat().st_size)
    except OSError:
        return None


def rules_from(cfg, path, layer=False):
    """One file's rules, cached by mtime; None if it's missing or broken."""
    k = _key(Path(path))
    if k is None:
        return None
    k = k + (layer, tuple(sorted(_placeholders(cfg).items())))
    if k not in _cache:
        try:
            if layer and is_untouched_copy(path):
                _cache[k] = []
            else:
                _cache[k] = _load_rules_file(path, cfg, layer)
        except Exception:
            _cache[k] = None  # a broken user policy: the shipped rules alone apply
    return _cache[k]


def _layer(base, over):
    """The shipped rules with the user's on top. The user's rules replace the shipped ones with their name and tool,
    or are added; `disabled = true` removes the shipped rules with its name (and tool, if given). The rules that hold a
    session (_protected) stay in any case."""
    gone = [r for r in over if not _protected(r)]
    own = [r for r in over if not r.get("disabled")]
    return [b for b in base if not any(_same_rule(b, r) for r in gone)] + own


def _same_rule(b, r):
    return b["name"] == r["name"] and (r["tool_src"] is None and r.get("disabled") or b["tool_src"] == r["tool_src"])


def _protected(r):
    """Rules without which a session could decide its own requests, or run something later that nobody sees."""
    return r["name"] in ("floor:orch-control", "floor:runs-later") or r["name"].startswith("deny:")


# the first line of the template that `orch setup` 0.2.0–0.2.7 copied whole into the user's policy.toml
LEGACY_HEADER = "# orchAgent policy. `orch setup` copies this to <policy_dir>/policy.toml"


def is_legacy_copy(path):
    """An edited full copy of an old template: the user may have removed shipped rules on purpose, and layering
    would bring them back. Such a file stays the whole policy, as before 0.2.8, until the user migrates it."""
    try:
        with open(path) as f:
            return f.readline().startswith(LEGACY_HEADER) and not is_untouched_copy(path)
    except OSError:
        return False


def kept(cfg):
    """The names of the shipped rules that the user's file would remove or replace, and that stay (_protected)."""
    path, base = cfg.policy_dir / "policy.toml", [r for r in rules_from(cfg, TEMPLATE) or [] if _protected(r)]
    if is_legacy_copy(path):
        own = [(r["name"], r["pattern"], r["check"]) for r in rules_from(cfg, path) or []]
        lost = [r for r in base if own and (r["name"], r["pattern"], r["check"]) not in own]
    else:
        lost = [b for b in base if any(_same_rule(b, r) for r in rules_from(cfg, path, layer=True) or [])]
    return sorted({r["name"] for r in lost})


def kept_text(cfg):
    names = kept(cfg)
    return names and (f"{cfg.policy_dir / 'policy.toml'} removes, replaces or lacks shipped rules that always stay on: "
                      f"{', '.join(names)}. Your rules of these names only add to them.")


def rules(cfg):
    """The shipped policy, layered with the user's <policy_dir>/policy.toml (or, for an edited full copy of an
    old template, that file and the shipped rules that always stay)."""
    path = cfg.policy_dir / "policy.toml"
    if is_legacy_copy(path):
        own = rules_from(cfg, path)
        if own:
            return [r for r in rules_from(cfg, TEMPLATE) or [] if _protected(r)] + own
    base = rules_from(cfg, TEMPLATE) or []
    over = rules_from(cfg, path, layer=True)
    return _layer(base, over) if over else base


def _git_left(cap=2.0):
    """Seconds a git call may take: what's left of this check's budget (it runs before the deadline test)."""
    d = _budget.get("deadline")
    return cap if d is None else min(cap, d - time.monotonic())


def _git_toplevel(cwd):
    try:
        if _git_left() <= 0.05:
            return cwd  # out of time: the folder itself (narrower than the repo, never wider)
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           timeout=_git_left())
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
    """`branch` None means unknown (a `cd $X` earlier): it may be main, so a main-only rule applies and a
    not-main rule doesn't."""
    w = rule["when_branch_default"]
    if w is None:
        return True
    if branch is None:
        return bool(w)
    is_default = branch in DEFAULT_BRANCHES
    return is_default if w else not is_default


def _redirect_targets(seg):
    """The files a segment writes through output redirections (>, >>, &>, >|, 2> …), outside quotes and
    command groups. Duplicating a descriptor (2>&1, >&2, >&-) writes no file."""
    out, i, q, n = [], 0, None, len(seg)
    while i < n:
        c = seg[i]
        if q == "'":
            if c == "'":
                q = None
        elif c == "\\":
            i += 2
            continue
        elif _opens_group(seg, i, q == '"'):
            i = _group_end(seg, i)
            continue
        elif q == '"':
            if c == '"':
                q = None
        elif c in "'\"":
            q = c
        elif c == ">" or (c == "<" and seg[i + 1:i + 2] == ">"):
            j = i + 1 + (c == "<")
            if c == ">" and j < n and seg[j] in ">|":
                j += 1
            if j < n and seg[j] == "&":
                k = j + 1
                while k < n and seg[k] in " \t":
                    k += 1
                end = _word_end(seg, k)
                if re.fullmatch(r"\d*-?", seg[k:end]):
                    i = end  # fd duplication (2>&1, >&-)
                    continue
                j = k  # >&file is &>file
            while j < n and seg[j] in " \t":
                j += 1
            end = _word_end(seg, j)
            out.append(_unquote(seg[j:end]) if end > j else "")
            i = end
            continue
        i += 1
    return out


_SCRATCH = ("/dev/null", "/dev/stdout", "/dev/stderr")
# never written by an allowed command: git internals, hook managers, configs that run commands
_PROTECTED = {".git", ".husky", ".githooks", ".envrc", ".mcp.json", ".pre-commit-config.yaml", ".vscode", ".idea"}
TMP = "/tmp"


def _redirects_local(seg, cwd, top):
    """Every file the segment writes by redirection is in the session's repo (not its .git or .claude) or /tmp."""
    return all(_path_local(t, cwd, top) for t in _redirect_targets(seg))


_SED_OPTS = re.compile(r"^-[nErusz]+$|^-[nErusz]*l\d+$|^--(quiet|silent|regexp-extended|unbuffered|separate|null-data|posix|"
                       r"debug|sandbox)$|^--line-length=\d+$")


def _sed_script_ok(script):
    """True if a sed script only prints, deletes, substitutes and moves text: no w/W (write a file), e (run a
    command), s///w or s///e, or anything this reader doesn't know."""
    i, n = 0, len(script)

    def past(i, d):  # i is just after an opening delimiter d: the index just after the closing one
        while i < n and script[i] != d:
            i += 2 if script[i] == "\\" else 1
        return i + 1

    while i < n:
        c = script[i]
        if c in " \t\n;{}!,$~+" or c.isdigit():
            i += 1
        elif c == "/":
            i = past(i + 1, "/")
        elif c == "\\" and i + 1 < n:
            i = past(i + 2, script[i + 1])
        elif c in "sy":
            if i + 1 >= n or script[i + 1] in "\\\n":
                return False
            d = script[i + 1]
            i = past(past(i + 2, d), d)
            if c == "s":
                j = i
                while j < n and script[j] not in ";}\n":
                    j += 1
                if not re.fullmatch(r"[gpiImM0-9 \t]*", script[i:j]):
                    return False  # w (write a file), e (run the result) or unknown
                i = j
        elif c in "pPdDnNgGhHxlqQz=F":
            i += 1
        elif c in "rR":
            return False  # read a file into the output: a path the floors don't see
        elif c in "aic#:btT":  # text, a comment, a label: to the end of the command
            while i < n and script[i] != "\n" and not (c in ":btT" and script[i] == ";"):
                i += 1
        else:
            return False
    return True


def _sed_read_only(seg, cwd=None, top=None):
    try:
        words = shlex.split(seg)
    except ValueError:
        return False
    if not words or words[0] != "sed":
        return False
    scripts, i = [], 1
    while i < len(words):
        w = words[i]
        m = re.fullmatch(r"-[nErusz]*e(.*)", w, re.S)
        if w == "--expression" or m:
            if m and m.group(1):
                scripts.append(m.group(1))  # -ne'p' / -e'p': the script is attached
                i += 1
                continue
            if i + 1 >= len(words):
                return False
            scripts.append(words[i + 1])
            i += 2
            continue
        if re.fullmatch(r"-[nErusz]*l", w) or w == "--line-length":
            if i + 1 >= len(words) or not words[i + 1].isdigit():
                return False
            i += 2  # -l N: the number is the option's, not the script
            continue
        if w.startswith("--expression="):
            scripts.append(w.split("=", 1)[1])
        elif w == "--":
            if not scripts and i + 1 < len(words):
                scripts.append(words[i + 1])
            break
        elif w.startswith("-") and w != "-":
            if not _SED_OPTS.match(w):
                return False  # -i/--in-place, -f (a script we can't see), anything unknown
        elif not scripts:
            scripts.append(w)  # the script, when no -e was given; the rest are input files
        i += 1
    return bool(scripts) and all(_sed_script_ok(x) for x in scripts)


_TMUX_VAR = re.compile(r"TMUX(_TMPDIR)?(\+?=|$)")
_RUNS_TMUX = re.compile(r"""(?s)(?:[^\s"'=]*/)?tmux(?![\w.-])|(?:env|timeout|nice|ionice|nohup|command|exec|builtin|time|"""
                        r"stdbuf|flock|unbuffer|chronic|xargs|watch|sudo|eval|(?:ba|z|da|k)?sh|fish|setsid|systemd-run|"
                        r"script|strace|parallel)\b.*(?<![\w.-])tmux(?![\w.-])")


def _tmux_server(seg, cwd=None, top=None):
    """TMUX or TMUX_TMPDIR (they pick tmux's server without -L) set for a command that runs tmux, or exported."""
    *kept, cmd = _behind(seg) or [""]
    w = _words(cmd) or cmd.split() or [""]
    if w[0] == "export":
        return not re.match(r"-[a-zA-Z]*n", (w + [""])[1]) and any(map(_TMUX_VAR.match, w[1:]))
    if w[0] in ("declare", "typeset"):
        return any(re.match(r"-\w*x", x) for x in w) and any(map(_TMUX_VAR.match, w[1:]))
    return bool(_RUNS_TMUX.match(cmd)) and any(re.match(r"TMUX(_TMPDIR)?\+?=", x[i:i + 14]) for x in kept
                                               for i in _prefix(x)[:-1])


_READERS = {"grep", "egrep", "fgrep", "rg", "cat", "head", "tail", "wc", "ls", "file", "stat"}


def _find_runs(seg, cwd=None, top=None):
    """A `find` whose -exec runs anything but a plain text reader."""
    w = _words(seg) or seg.split()
    for k, x in enumerate(w):
        if x in ("-exec", "-execdir", "-ok", "-okdir"):
            args = list(itertools.takewhile(lambda a: a not in (";", "+"), w[k + 1:])) or [""]
            name = args[0].rsplit("/", 1)[-1]
            if name == "sed" and _sed_read_only(shlex.join([name, *args[1:]])):
                continue
            if name not in _READERS or not ARGV_CHECKS.get(name, lambda a: True)(args[1:]):
                return True
    return False


_PLAIN_READS = _READERS | {"cd", "pushd", "popd", "echo", "printf", "test", "[", "[[", ":", "true", "false", "sleep", "exit", "set",
                           "read", "diff", "cmp", "less", "more", "find", "sort", "awk", "jq", "cut", "tr", "uniq", "tree", "du",
                           "realpath", "readlink", "basename", "dirname", "md5sum", "sha256sum", "xxd", "nl", "pwd", "which",
                           "type", "orch"}
_GIT_READS = re.compile(GIT_RO + r"(?:status|diff|log|show|grep|blame|ls-files|ls-tree|rev-parse|rev-list|cat-file)(?![\w-])")
_MASTER_FILE = re.compile(r"/(master|\.claude)(/|$)|/(CLAUDE(\.local)?\.md|orch(agent)?)$")


def _writes(seg, cwd=None, top=None):
    """Anything but a command that plainly only reads the files it names."""
    w = _words(seg) or seg.split() or [""]
    if any(re.search(r"[$`*?\[{]", t) or _MASTER_FILE.search(os.path.normpath(os.path.join(cwd or "/", os.path.expanduser(t))))
           for t in _redirect_targets(seg)):
        return True
    if w[0] == "sed":
        return not _sed_read_only(seg)
    if w[0] == "git":
        return not (_GIT_READS.match(" ".join(w)) and _git_ok(w[1:]))
    return not is_syntax(seg) and not (w[0] in _PLAIN_READS and ARGV_CHECKS.get(w[0], lambda a: True)(w[1:]))


CHECKS = {
    "writes": _writes,
    "delete_outside": lambda seg, cwd, top: _delete_outside(seg, cwd or "/", top),
    "sed_read_only": _sed_read_only,
    "tmux_server": _tmux_server,
    "find_runs": _find_runs,
}


# ---------------------------------------------------------------- argument checks for allow
# Allow rules match the unquoted words, and these checks look at options the way the tool reads them: a long
# option may be abbreviated to any unique prefix (git, GNU tools), short options combine (-uo), and quoting or
# escaping (`'-exec'`, `-ex\ec`) is already gone.

def _long_hit(args, names):
    for w in args:
        if w == "--":
            return False
        if w.startswith("--") and len(w) > 2:
            n = w[2:].split("=", 1)[0]
            if any(x.startswith(n) for x in names):
                return True
    return False


def _short_hit(args, letters):
    for w in args:
        if w == "--":
            return False
        if len(w) > 1 and w[0] == "-" and w[1] != "-" and any(ch in letters for ch in w[1:]):
            return True
    return False


def _positionals(args):
    return [w for w in args if not w.startswith("-") or w == "-"]


_GIT_GLOBAL_VALUE = ("-C",)  # not --git-dir/--work-tree: those point git's writes anywhere
_GIT_GLOBAL_FLAG = ("--no-pager", "-P", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects")
# options that run a program or write a file
_GIT_DANGER = ("upload-pack", "receive-pack", "exec", "open-files-in-pager", "ext-diff", "textconv", "output",
               "output-directory", "config-env", "exec-path")
_MERGE_STRATEGIES = ("ort", "recursive", "resolve", "octopus", "ours", "subtree")


def _git_ok(args):
    i = 0
    while i < len(args):  # global options: only harmless ones (no -c: a pager, alias or hook set there runs)
        w = args[i]
        if w in _GIT_GLOBAL_FLAG:
            i += 1
        elif w in _GIT_GLOBAL_VALUE:
            i += 2
        elif any(w.startswith(o + "=") for o in _GIT_GLOBAL_VALUE if o.startswith("--")):
            i += 1
        elif w.startswith("-"):
            return False
        else:
            break
    sub, rest = (args[i], args[i + 1:]) if i < len(args) else ("", [])
    if _long_hit(rest, _GIT_DANGER) or _short_hit(rest, "O"):
        return False
    if sub in ("merge", "cherry-pick", "revert", "rebase", "pull"):
        for k, w in enumerate(rest):
            cl = re.match(r"-[a-zA-Z]*s", w) if not w.startswith("--") else None  # -s, -qs, -qsours
            v = rest[k + 1] if (w in ("-s", "--strategy") or (cl and cl.end() == len(w))) and k + 1 < len(rest) \
                else w.split("=", 1)[1] if w.startswith("--strategy=") else w[cl.end():] if cl else None
            if v is not None and v not in _MERGE_STRATEGIES:
                return False  # a strategy is a program git-merge-<name>
    return True


_FIND_DANGER = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
_AWK_UNSAFE = re.compile(r"system|getline|close|fflush|ENVIRON|PROCINFO|[|>@]")


def _awk_ok(args):
    prog, i = None, 0
    while i < len(args):
        w = args[i]
        if prog is None and w in ("-F", "-v"):
            i += 2
            continue
        if prog is None and (w.startswith("-F") or w.startswith("-v")) and len(w) > 2:
            i += 1
            continue
        if w.startswith("-"):
            return False  # -f (a program file), -i inplace, -E, --anything
        if prog is None:
            prog = w
        i += 1
    return prog is not None and not _AWK_UNSAFE.search(prog)


def _make_ok(args):
    """make with only targets and harmless flags: no --eval, -f, -C, -I, -E or VAR=value (a variable can be a
    command: make CC='…')."""
    i = 0
    while i < len(args):
        w = args[i]
        if w in ("-j", "-l") and i + 1 < len(args) and args[i + 1].isdigit():
            i += 2
            continue
        if not (re.fullmatch(r"-j\d*|-l\d*|-[ksBniwq]+|--(keep-going|silent|quiet|always-make|dry-run|just-print|"
                             r"print-directory|no-print-directory|question|jobs(=\d+)?)", w)
                or re.fullmatch(r"[\w][\w./+-]*", w)):
            return False
        i += 1
    return True


def _gh_ok(args):
    for k, w in enumerate(args):  # --jq runs gojq: `env` / $ENV print the environment
        v = args[k + 1] if w in ("--jq", "-q") and k + 1 < len(args) else w.split("=", 1)[1] \
            if w.startswith("--jq=") else w[2:] if w.startswith("-q") and len(w) > 2 else None
        if v is not None and re.search(r"\benv\b|\$ENV\b|\$__prog_args|\binput_filename\b", v):
            return False
    if _short_hit(args, "w") or _long_hit(args, ("web",)):
        return False  # opens a browser: a program from the environment
    if _long_hit(args, ("hostname",)) or any("://" in w or re.match(r"[\w-]+(\.[\w-]+)+(:\d+)?/", w) for w in args):
        return False  # another host (a URL, or host.name/… without a scheme): the request goes there
    for k, w in enumerate(args):
        repo = args[k + 1] if w in ("-R", "--repo") and k + 1 < len(args) else w[2:] if w.startswith("-R") and \
            len(w) > 2 else w.split("=", 1)[1] if w.startswith("--repo=") else None
        if repo is not None and repo.count("/") > 1:
            return False  # HOST/OWNER/REPO
    if not args or args[0] != "api":
        return True
    rest = args[1:]
    if any(p.strip("/").endswith("graphql") for p in _positionals(rest)):
        return False  # always a POST, mutations included
    for k, w in enumerate(rest):
        if w == "--":
            break
        if re.match(r"-[a-zA-Z]{2,}", w):  # a cluster (-sX PUT, -sf k=v): gh reads it letter by letter
            for j, ch in enumerate(w[1:], 1):
                if ch in "fF":
                    return False
                if ch == "X":
                    m_ = w[j + 1:] or (rest[k + 1] if k + 1 < len(rest) else "")
                    if m_.upper() != "GET":
                        return False
                    break
                if ch in "Hqtp":
                    break  # the rest is this option's value
        method = None
        if w in ("-X", "--method") and k + 1 < len(rest):
            method = rest[k + 1]
        elif w.startswith("-X") and len(w) > 2:
            method = w[2:]
        elif w.startswith("--method="):
            method = w.split("=", 1)[1]
        if method is not None and method.upper() != "GET":
            return False
        if (w.startswith(("-f", "-F")) and not w.startswith("--")) or _long_hit([w], ("field", "raw-field", "input")):
            return False  # a request body: gh switches to POST
    return True


ARGV_CHECKS = {
    "git": _git_ok,
    "find": lambda a: not (_FIND_DANGER & set(a)) and not any(w.startswith("-exec") for w in a),
    "sort": lambda a: not (_long_hit(a, ("output", "compress-program")) or _short_hit(a, "o")),
    # tree -R -H writes 00Tree.html into every directory
    "tree": lambda a: not (_short_hit(a, "o") or _short_hit(a, "R") or _long_hit(a, ("output",))),
    "rg": lambda a: not _long_hit(a, ("pre", "pre-glob", "hostname-bin")),
    "make": lambda a: _make_ok(a),
    "ninja": lambda a: not (_short_hit(a, "f") or _short_hit(a, "C") or _short_hit(a, "t")),
    "cargo": lambda a: not any(w == "--config" or w.startswith(("--config=", "-Z")) for w in a),
    "go": lambda a: not _long_hit([w.replace("-", "--", 1) if w.startswith("-") and not w.startswith("--") else w
                                   for w in a], ("exec", "toolexec", "overlay", "modfile")),
    "ctest": lambda a: not (_short_hit(a, "S") or _long_hit(a, ("build-and-test", "test-command", "script"))),
    "xxd": lambda a: not _short_hit(a, "r") and len(_positionals(a)) < 2,
    "uniq": lambda a: len(_positionals(a)) < 2,
    "file": lambda a: not (_short_hit(a, "C") or _long_hit(a, ("compile",))),
    "date": lambda a: not (_short_hit(a, "s") or _long_hit(a, ("set",))),
    "awk": _awk_ok, "gawk": _awk_ok, "mawk": _awk_ok, "nawk": _awk_ok,
    "gh": _gh_ok,
    # jq's env / $ENV print the environment (tokens live there)
    "jq": lambda a: not any(re.search(r"\benv\b|\$ENV\b|\$__prog_args", w) for w in a)
    and not (_short_hit(a, "f") or _short_hit(a, "L") or _long_hit(a, ("from-file", "library-path")))
    and not any(re.search(r"\b(import|include)\b", w) for w in a),  # a filter or module we can't see
    "xargs": lambda a: _xargs_ok(a),  # defined below
}
# tools whose options can write a file or run a program: their expanding arguments are checked too
OPTION_SENSITIVE = set(ARGV_CHECKS) | {"sed"}


def _words(seg):
    try:
        return shlex.split(seg)
    except ValueError:
        return None


_budget = {"globs": 0, "over": False, "deadline": 0.0}
MAX_GLOBS = 24  # globs expanded per command; past that (or any under /proc, /sys) the command goes to the master


def _braces(w, limit=64):
    """Brace expansion: a{b,c}d -> abd acd, {1..3} -> 1 2 3. At most `limit` results."""
    m = re.search(r"\{([^{}]*)\}", w)
    if not m:
        return [w]
    body = m.group(1)
    r = re.fullmatch(r"(-?\d+)\.\.(-?\d+)|([a-zA-Z])\.\.([a-zA-Z])", body)
    if "," in body:
        alts = body.split(",")
    elif r and r.group(1):
        a, b = int(r.group(1)), int(r.group(2))
        alts = [str(x) for x in (range(a, b + 1) if a <= b else range(a, b - 1, -1))][:limit]
    elif r:
        a, b = ord(r.group(3)), ord(r.group(4))
        alts = [chr(x) for x in (range(a, b + 1) if a <= b else range(a, b - 1, -1))]
    else:
        # not an expansion here ({} or {x}): keep it and look further on
        rest = _braces(w[m.end():], limit)
        return [w[:m.end()] + x for x in rest][:limit]
    out = []
    for alt in alts:
        out.extend(_braces(w[:m.start()] + alt + w[m.end():], limit))
        if len(out) >= limit:
            break
    return out[:limit]


def _expand(w, cwd):
    """A word as the shell would hand it over, for floor matching: braces, $HOME / ${HOME} / ~ / ~user / ~+
    expanded, a glob expanded against the directory it runs in, a path normalised (`//`, `/./`, `..`). What it would
    be as a file in the current folder is added between NULs."""
    if "{" in w and len(w) <= 512:
        alts = _braces(w)
        if len(alts) > 1:
            return " ".join(_expand1(x, cwd) for x in alts)
    return _expand1(w, cwd)


def _literal(p):
    """An existing path as the floors should see it: as written (normalised) and, if it differs, where it leads."""
    p = os.path.normpath(p)
    real = os.path.realpath(p) if len(p) < 4096 else p
    return p if real == p else p + " " + real


def _expand1(w, cwd):
    """The word as the shell will expand it and, when a file by this exact name exists (`cat 'a$b'`), that file
    too: the floors see every reading, never one in place of another."""
    out = _expand1_shell(w, cwd)
    if len(w) < 4096 and (os.path.isabs(w) or cwd) and os.path.lexists(os.path.join(cwd or "/", w)):
        lit = _literal(os.path.join(cwd or "/", w))
        if lit not in out.replace("\0", "").split(" "):
            out += "\0 " + lit + "\0"
    return out


def _expand1_shell(w, cwd):
    m = re.match(r"(-[\w-]*=|@)(.+)", w)
    if m:  # --to-file=../x, --file=~/y, @file: the value is a path too
        return w + " " + _expand1(m.group(2), cwd)
    home = str(Path.home())
    if w.startswith("~+") and cwd:
        w = cwd + w[2:]
    if w.startswith("${HOME}"):
        w = home + w[7:]
    elif w.startswith("$HOME"):
        w = home + w[5:]
    elif w.startswith("~"):
        w = os.path.expanduser(w)
    if "$" in w or "`" in w:
        return w
    if any(ch in w for ch in "*?["):
        parts = w.split("/")
        if "**" in w or len(w) > 512 or len(parts) > 12 or sum(any(c in x for c in "*?[") for x in parts) > 2:
            return w  # secret paths need one or two wildcards (~/.s?h/id_rsa, /home/*/.ssh); don't walk the disk
        pat = w if os.path.isabs(w) else os.path.join(cwd, w) if cwd else None
        if pat and (_budget["globs"] >= MAX_GLOBS or re.match(r"/+(proc|sys|dev)(/|$)", os.path.normpath(pat))):
            _budget["over"] = True  # not expanded: the command can't be checked fully
            return w
        _budget["globs"] += 1
        try:
            hits = list(itertools.islice(glob.iglob(pat), 50)) if pat else []
        except (OSError, RecursionError, ValueError):
            hits = []
        return " ".join(_literal(h) for h in hits) if hits else w  # hits are literal paths, not patterns
    if os.path.isabs(w) or (cwd and ("/" in w or w.startswith("."))):
        return _literal(os.path.join(cwd or "/", w))  # a symlink to a secret directory resolves too
    if w and not w.startswith("-") and len(w) < 4096:
        if len(cwd or "") > 1024:  # `cd a; cd a; …` thousands deep: no real folder; don't build huge paths
            _budget["over"] = True
            return w
        # a bare name is a file in the current folder too, whether or not it exists yet (`cd ~/.claude &&
        # tee settings.json`). An unknown folder may be home, where secrets are
        return w + "\0 " + os.path.normpath(os.path.join(cwd or home, w)) + "\0"
    return w


# ---------------------------------------------------------------- expansions in arguments
# The shell expands $VAR, $( … ), globs and braces after this gate has looked, so for a tool whose options can
# write or run something, an argument that expands must not be able to turn into an option.

def _word_info(w):
    """What a raw shell word does: its literal prefix (before the first expansion), the variables it expands
    (quoted and unquoted), and whether it has a substitution, an unquoted glob or a brace expansion."""
    info = {"lit": "", "uvars": set(), "qvars": set(), "usub": False, "qsub": False, "glob": False,
            "brace": False, "exp": False}
    i, n, q = 0, len(w), None
    def mark():
        info["exp"] = True
    while i < n:
        c = w[i]
        if q == "'":
            if c == "'":
                q = None
            elif not info["exp"]:
                info["lit"] += c
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if not info["exp"]:
                info["lit"] += w[i + 1]
            i += 2
            continue
        if c == "$" or c == "`":
            key = "q" if q == '"' else "u"
            if c == "`" or w.startswith("$(", i):
                info[key + "sub"] = True
                mark()
                i = _group_end(w, i)
                continue
            m = re.match(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*)|([?#$!]))", w[i:])
            if m and (m.group(1) or m.group(2)):
                info[key + "vars"].add(m.group(1) or m.group(2))
                mark()
                i += m.end()
                continue
            if m and m.group(3):  # $? $# $$ $!: numbers
                mark()
                i += m.end()
                continue
            if i + 1 < n and w[i + 1] in "{@*-0123456789":
                info[key + "sub"] = True  # ${x:-…}, $@, $1 …: can't tell
                mark()
                i += 2
                continue
            if not info["exp"]:
                info["lit"] += c
            i += 1
            continue
        if q == '"':
            if c == '"':
                q = None
            elif not info["exp"]:
                info["lit"] += c
            i += 1
            continue
        if c in "'\"":
            q = c
            i += 1
            continue
        if c in "*?[":
            info["glob"] = True
            mark()
        elif c == "{":
            j = w.find("}", i)
            if j > i and ("," in w[i:j] or ".." in w[i:j]):
                info["brace"] = True
                mark()
        if not info["exp"]:
            info["lit"] += c
        i += 1
    return info


def _raw_args(seg):
    """The raw words of a segment after its command word, without redirections and their targets."""
    out, i, n = [], 0, len(seg)
    while i < n:
        if seg[i].isspace():
            i += 1
            continue
        m = re.match(r"\d*(?:>>?|<<?<?|&>>?|>\|)\s*(?:&[\d-])?", seg[i:])
        if m and m.end() > 0 and not seg[i].isalpha():
            i += m.end()
            if not re.search(r"&[\d-]$", m.group(0)):
                while i < n and seg[i].isspace():
                    i += 1
                i = _word_end(seg, i) if i < n else i
            continue
        end = _word_end(seg, i)
        if end == i:
            i += 1
            continue
        out.append(seg[i:end])
        i = end
    return out[1:]


_SAFE_VALUE = re.compile(r"[\w./:@^~+%,=][\w./:@^~+%,=-]*")
# tools that treat `--` as the end of options
_DASHDASH = {"git", "sort", "sed", "rg", "uniq", "file", "xxd", "jq", "tree", "awk", "gawk", "mawk", "nawk"}


# options whose next word is their value, so that word can't be read as an option
_VALUE_OPTS = {
    "git": {"-m", "--message", "-F", "--file", "-C", "-c", "--author", "--date", "-n", "--max-count", "--format",
            "--pretty", "-S", "-G", "--grep", "-L", "--since", "--until", "--after", "--before", "-e"},
    "find": {"-name", "-iname", "-path", "-ipath", "-wholename", "-newer", "-type", "-maxdepth", "-mindepth",
             "-mtime", "-mmin", "-size", "-regex", "-iregex", "-user", "-group", "-perm", "-printf"},
    "sort": {"-k", "--key", "-t", "--field-separator", "-S", "--buffer-size"},
    "rg": {"-g", "--glob", "-t", "--type", "-e", "--regexp", "-m", "--max-count", "-A", "-B", "-C", "-r",
           "--replace"},
    "jq": {"--arg", "--argjson", "--slurpfile", "--rawfile"},
    "awk": {"-v", "-F"}, "gawk": {"-v", "-F"},
    "gh": {"--jq", "-q", "--json", "--template", "-t", "-H", "--header", "--repo", "-R"},
    "sed": set(),
}


_SCRIPT_TOOLS = {"awk", "gawk", "mawk", "nawk", "sed", "jq"}  # (see _program_words)


def _program_words(cmd, args):
    """The raw words awk, sed or jq read as program text (not option values, not input files)."""
    progs, i = [], 0
    while i < len(args):
        w = _unquote(args[i])
        if w == "--":
            if not progs and cmd != "sed" or (cmd == "sed" and not progs):
                progs += args[i + 1:i + 2]
            break
        if w.startswith("--"):
            name, eq, val = w[2:].partition("=")
            if cmd == "sed" and "expression".startswith(name) and name:
                progs.append(val if eq else (args[i + 1] if i + 1 < len(args) else ""))
                i += 1 if eq else 2
                continue
            two = cmd == "jq" and name in ("arg", "argjson", "slurpfile", "rawfile")
            one = (cmd == "jq" and name in ("indent", "library-path")) or (cmd == "sed" and name == "line-length")
            i += 1 + (0 if eq else 2 if two else 1 if one else 0)
            continue
        if w.startswith("-") and w != "-":
            j = 1
            while j < len(w):  # a cluster: letters until one that takes a value
                ch = w[j]
                if (cmd == "sed" and ch in "efl") or (cmd != "sed" and cmd != "jq" and ch in "Fvf") or \
                        (cmd == "jq" and ch in "L"):
                    val = w[j + 1:]
                    if cmd == "sed" and ch == "e":
                        progs.append(val if val else (args[i + 1] if i + 1 < len(args) else ""))
                    i += 1 if val else 2
                    break
                j += 1
            else:
                i += 1
            continue
        if not progs:
            progs.append(args[i])
        break
    return progs


def _script_expands(seg, cmd):
    """awk/sed/jq: does the program text contain an expansion? Their checks read the program as written,
    and `awk "BEGIN{}$X"` runs whatever X holds."""
    return any("$" in _unsingle(x) or "`" in _unsingle(x) for x in _program_words(cmd, _raw_args(seg)))


def _args_expand_safely(seg, cmd, safe_vars):
    """No argument can become an option (or a different option) once the shell expands it."""
    after_dd, pending = False, 0
    for w in _raw_args(seg):
        cur = _words(w)
        cur = cur[0] if cur and len(cur) == 1 else None
        is_value = pending > 0
        if is_value:
            pending -= 1  # `-e -e "$X"`: the second -e is the first one's value, and X is free
        elif cur in _VALUE_OPTS.get(cmd, ()):
            pending = 2 if cmd == "jq" and cur in ("--arg", "--argjson", "--slurpfile", "--rawfile") else 1
        if w == "--" and cmd in _DASHDASH:
            after_dd = True
            continue
        info = _word_info(w)
        if not info["exp"] or after_dd:
            continue
        if is_value and not info["brace"] and not info["usub"] and not info["glob"] and \
                not any(not safe_vars.get(v) for v in info["uvars"]):
            continue  # an option's value: quoted, it's one word whatever it holds
        if info["brace"]:
            return False
        unknown_u = {v for v in info["uvars"] if not safe_vars.get(v)}
        unknown_q = {v for v in info["qvars"] if not safe_vars.get(v)}
        if unknown_u or info["usub"]:
            return False  # unquoted: word splitting can make new arguments
        lit = info["lit"]
        if lit.startswith("-") and "=" not in lit:
            return False  # -$X, -n$X: the expansion becomes option letters
        if (unknown_q or info["qsub"] or info["glob"]) and not lit:
            return False  # "$f", *.php: whatever it expands to starts the argument
    return True


_LISTERS = {"find", "git", "grep", "egrep", "fgrep", "rg", "ls", "head", "tail", "cat", "sort", "uniq",
            "basename", "dirname", "wc", "seq", "jq", "realpath"}


_FORMAT = re.compile(r"--(format|pretty)=(t?format:)?((%[a-zA-Z]{1,2}|[\s,:|])*|\w+)")


def _repo_lister(text, vs=None):
    """A substitution whose output is file names or text from the repo: listing and reading tools only, with no
    absolute, home or parent path and nothing expanded. Unlike printf, echo, sed or tr, these can't spell out a
    path the floors never saw."""
    notes = {"ok": True}
    segs = _commands(_segments(text, MAX_DEPTH - 2, notes))
    if not notes["ok"] or notes.get("held") or not segs:
        return False
    for seg in segs:
        w = _words(seg)
        if not w or w[0] not in _LISTERS:
            return False
        if any('"' in x if w[0] == "jq" else re.match(r"--?(format|pretty|printf)", x) and not _FORMAT.fullmatch(x)
               for x in w):
            return False  # a jq string or a format spells out anything ("\\u002e", %x2e)
        for x in w[1:]:
            if x.startswith(("/", "~")) or ".." in x.split("/") or "`" in x:
                return False
            if "$" in x and not _vars_visible(x, vs):
                return False
    return True


def _vars_visible(w, vs):
    """Every variable in `w` holds something the floors saw: a literal, or a loop over literals."""
    refs = _VAR_REF.findall(w)
    if re.search(r"\$[^A-Za-z_{]|\$\{(?!#?[A-Za-z_]\w*\})", w) or not refs:
        return False
    return all((vs or {}).get(a or b, ("other",))[0] in ("lit", "text", "safe") for a, b in refs)


def _whole_sub(val):
    """The command of a value that is exactly one substitution: $(…) or "$(…)"."""
    v = val[1:-1] if len(val) > 1 and val[0] == val[-1] == '"' else val
    subs = _substitutions(v)
    return subs[0] if len(subs) == 1 and v in ("$(" + subs[0] + ")", "`" + subs[0] + "`") else None


def var_sources(segs):
    """What each variable this command sets holds: ("lit", value) set once to a plain literal; ("text", value)
    any other literal; ("safe", None)
    something that can't become an option (a loop over literals, a merge-base hash); ("repo", None) file names
    or text from listing the repo; ("other", None) anything else. A variable set twice is "other"."""
    seen, src = {}, {}
    for seg in segs:
        names = []
        if _assignments_only(seg) and not re.match(r"(export|local|readonly)\s", seg):
            i = 0
            while i < len(seg):
                end = _assignment_end(seg, i)
                if end is None:
                    break
                name, val = seg[i:end].split("=", 1)
                info = _word_info(val)
                lit = _words(val)
                inner = _whole_sub(val)
                if not info["exp"] and lit is not None and len(lit) <= 1 and \
                        (not lit or _SAFE_VALUE.fullmatch(lit[0]) is not None):
                    kind = ("lit", lit[0] if lit else "")
                elif not info["exp"] and lit is not None and len(lit) == 1:
                    kind = ("text", lit[0])  # a literal the floors can read, but it could start with -
                elif re.fullmatch(r"\$\(\s*git\s+merge-base(\s+[\w./^~@{}:-]+)+\s*\)", val):
                    kind = ("safe", None)  # git merge-base prints only commit hashes
                elif inner is not None and _repo_lister(inner, src):
                    kind = ("repo", None)
                else:
                    home = re.fullmatch(r'"?\$(?:HOME|\{HOME\})(/[\w./-]*)?"?', val)
                    kind = ("other", str(Path.home()) + (home.group(1) or "") if home else None)
                if name[-1] == "+" and seen.get(name[:-1]):
                    kind = ("other", None)
                names.append((name.rstrip("+"), kind))
                i = end
                while i < len(seg) and seg[i].isspace():
                    i += 1
        else:
            m = re.match(r"(for|select)\s+([A-Za-z_]\w*)(?:\s+in\s+(.*))?$", seg, re.S)
            if m:
                items = _raw_args("x " + m.group(3)) if m.group(3) is not None else None
                if items is None:
                    kind = ("other", None)
                elif all(not _word_info(x)["exp"] and _SAFE_VALUE.fullmatch(x.strip("'\"")) for x in items):
                    kind = ("safe", [_unquote(x) for x in items][:16])  # the values, for floor matching
                elif all(_repo_word(x, src) for x in items):
                    kind = ("repo", None)
                else:
                    kind = ("other", None)
                names.append((m.group(2), kind))
            else:
                w = seg.split()
                if w and w[0] in ("read", "mapfile", "readarray", "getopts", "export", "local", "readonly",
                                  "declare", "typeset", "printf", "unset"):
                    names += [(re.match(r"-?\w?([A-Za-z_]\w*)", x).group(1), ("other", None)) for x in w[1:]
                              if re.fullmatch(r"(-[av])?[A-Za-z_]\w*(=.*)?", x)]
        for name, val in re.findall(r"\$\{([A-Za-z_]\w*):?=([^}]*)\}", seg):  # sets it, if it isn't set
            val = _unquote(val)
            kind = ("lit" if _SAFE_VALUE.fullmatch(val) else "text", val) if val and not re.search(r"[$`\\]", val) else \
                ("other", None)
            if src.get(name) != kind:
                names.append((name, kind))
        for name, kind in names:
            seen[name] = seen.get(name, 0) + 1
            # set twice: only the floors may use it, if it is the same text
            src[name] = kind if seen[name] == 1 else ("other", kind[1] if kind[1] == src[name][1] else None)
    return src


def _repo_word(x, vs=None):
    """A loop item whose values the floors can see: a literal, a glob or brace pattern (expanded for the floors
    on the loop's own line), or a repo-listing substitution."""
    info = _word_info(x)
    if not info["exp"]:
        return True
    inner = _whole_sub(x)
    if inner is not None:
        return _repo_lister(inner, vs)
    return not (info["uvars"] or info["qvars"] or info["usub"] or info["qsub"])


def known_vars(segs):
    """Variables that can't become an option (kept for callers): name -> True."""
    return {k: True for k, (kind, _) in var_sources(segs).items() if kind in ("lit", "safe")}


_VAR_REF = re.compile(r"\$\{#?([A-Za-z_]\w*)|\$([A-Za-z_]\w*)")
# arithmetic evaluates a variable's value as an expression, and a[$(cmd)] in it runs cmd
_SUBSCRIPT_CMD = re.compile(r"[A-Za-z_]\w*\[[^\]]*(?:\$\(|`|\$\[)")
_ARITH_PARAM = re.compile(r"\$\{#?[A-Za-z_]\w*(?:\[(?![@*]\]|\d+\])|:(?![-=+?]))")


def _arith_safe(seg):
    """No arithmetic that could evaluate a command: no subscript holding $( or `, no $(( )), $[ ] or (( ))
    over anything but numbers, no ${x:offset} or ${a[i]}, no `test -v "$n"`, no [[ … -eq … ]]."""
    if _SUBSCRIPT_CMD.search(seg) or _ARITH_PARAM.search(seg):
        return False
    for m in re.finditer(r"\$\(\(|\$\[|(?:^|[\s;&|(])\(\(", seg):
        close = "]" if m.group(0).endswith("[") else "))"
        j = seg.find(close, m.end())
        if j < 0 or re.search(r"[A-Za-z_$`'\"\\]", seg[m.end():j]):
            return False
    w = seg.split()
    if w and w[0] in ("test", "[", "[[", "let"):
        if w[0] == "let" or (w[0] == "[[" and re.search(r"\s-(eq|ne|lt|le|gt|ge)\s", seg)):
            return False
        if any(x == "-v" and k + 1 < len(w) and not re.fullmatch(r"[A-Za-z_]\w*", w[k + 1])
               for k, x in enumerate(w)):
            return False
    return True


def _unsingle(w):
    """A raw word without its single-quoted parts (they expand nothing)."""
    out, q = [], None
    for c in w:
        if q == "'":
            q = None if c == "'" else q
            continue
        if c == "'" and q is None:
            q = "'"
            continue
        if c == '"':
            q = None if q == '"' else '"'
        out.append(c)
    return "".join(out)


# commands that never open their arguments as files
_NO_FILE_ARGS = {"echo", "printf", "test", "[", ":", "true", "false", "sleep", "seq", "basename", "dirname", "expr"}


def _args_sourced(seg, vs):
    """Every argument the shell computes comes from a literal, the environment or a listing of the repo (see
    _repo_lister): not from printf, echo, sed … that could rebuild a secret's path out of pieces."""
    words = seg.split(None, 1)
    if words and words[0] in _NO_FILE_ARGS:
        return True
    for raw in _raw_args(seg):
        if raw.startswith("~") and not re.match(r"~(/|$)", raw):
            return False  # ~+, ~-, ~1, ~user
        w = _unsingle(raw)
        if "$" not in w and "`" not in w:
            continue
        if re.search(r"\$\{(?!#?[A-Za-z_]\w*(?:%%?[^}]*)?\})", w):
            return False  # ${x:-…}, ${x/a/b}, ${x#prefix}: can rebuild a path
        if re.search(r"(^|/)\.\.(/|$|\")", w) and not _vars_visible(w, vs):
            return False  # `..` after a computed part
        for inner in _substitutions(raw):
            if not _repo_lister(inner):
                return False
        for a, b in _VAR_REF.findall(w):
            if vs.get(a or b, ("env", None))[0] == "other":
                return False
    return True


_XARGS_SAFE = {"cat", "grep", "egrep", "fgrep", "head", "tail", "wc", "ls", "stat", "basename", "dirname",
               "realpath", "readlink", "md5sum", "sha1sum", "sha256sum", "du", "echo", "printf"}


def _xargs_ok(args):
    i = 0
    while i < len(args):
        w = args[i]
        if _long_hit([w], ("arg-file",)) or (re.match(r"-[^-]", w) and re.match(r"-[0oprtx]*a", w)):
            return False  # arguments from a file (-a, -0a, --arg=…): not what the floors saw
        if w in ("-I", "-L", "-n", "-P", "-s", "-d", "-E", "--delimiter", "--max-args", "--max-procs",
                 "--max-lines"):
            i += 2
        elif w.startswith("-"):
            i += 1
        else:
            return w in _XARGS_SAFE  # it gets arguments from stdin: only tools no argument can make dangerous
    return False


def _path_local(t, cwd, top):
    """A path this command writes is in the session's repo (not its .git, .claude settings or tool configs)
    or under TMP."""
    if t in _SCRATCH:
        return True
    if not t or "$" in t or "`" in t or not cwd:
        return False
    p = os.path.realpath(os.path.join(cwd, os.path.expanduser(t)))
    if _PROTECTED & set(p.split(os.sep)):
        return False  # any repo's internals, hooks and tool configs: they run commands later
    root = os.path.realpath(top or cwd)
    if p.startswith(root.rstrip("/") + "/") or p == root:
        parts = os.path.relpath(p, root).split(os.sep)
        # Claude settings, also a worktree's own; .claude/worktrees itself is repo work
        return not any(x == ".claude" and parts[k + 1:k + 2] != ["worktrees"] for k, x in enumerate(parts))
    return p == TMP or p.startswith(TMP.rstrip("/") + "/")


def _git_local(words, cwd, top):
    """git writes only inside the session's repo: it runs there (cwd already follows -C), and a new worktree
    goes inside the repo or TMP."""
    if not cwd or not top:
        return False
    c, t = os.path.realpath(cwd), os.path.realpath(top)
    if not (c == t or c.startswith(t.rstrip("/") + "/")):
        return False
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] == "-C" else 1
    if words[i:i + 2] == ["worktree", "add"]:
        rest, k = words[i + 2:], 0
        while k < len(rest) and rest[k].startswith("-"):
            k += 2 if rest[k] in ("-b", "-B", "--reason", "--orphan") else 1
        if k >= len(rest):
            return False
        if _path_local(rest[k], cwd, top):
            return True
        # a sibling of the repo (../app-review): a new directory next to it, not a hidden one
        p = os.path.realpath(os.path.join(cwd, rest[k]))
        return "$" not in rest[k] and os.path.dirname(p) == os.path.dirname(t) and \
            not os.path.basename(p).startswith(".") and not os.path.lexists(p)
    return True


_VAR_PLAIN = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)")


def _subst_vars(w, vs):
    """For floor matching: $NAME / ${NAME} replaced by the literal this command set it to."""
    if "$" not in w:
        return w
    def f(m):
        k = vs.get(m.group(1) or m.group(2))
        return k[1] if k and isinstance(k[1], str) else m.group(0)
    w = _VAR_PLAIN.sub(f, w)
    m = next((m for m in _VAR_PLAIN.finditer(w)
              if isinstance(vs.get(m.group(1) or m.group(2), (None, None))[1], list)), None)
    if m:  # a loop variable: the word once per item
        return " ".join(_subst_vars(w[:m.start()] + v + w[m.end():], vs)
                        for v in vs[m.group(1) or m.group(2)][1])[:4096]
    return w


def _classify(rs, tool, subject, cwd, branch, top=None, parsed=True, vs=None):
    """The first matching rule per category for one subject, most severe category first.

    Bash: deny and floor rules see the text as written, its unquoted words and the words as the shell expands
    them (so `'git' push`, `~/".ssh"` and `cat .e*` are caught). An allow needs a command the parser fully
    understands; its rules match the unquoted words, the tool's options pass ARGV_CHECKS, every redirection writes
    inside the repo (or /tmp), and no variable that decides what runs is set. `cwd` None means the directory is
    unknown (a `cd $X` earlier): relative paths are then treated as outside the repo."""
    bash = tool == "Bash"
    program = isinstance(subject, _Aside)
    if program:
        # another language, where `->`, `publish` or `~/.claude` say nothing about what a shell would do: only the
        # rules made for it. Its lines are checked as commands besides
        rs = [r for r in rs if r["programs"]]
    words = _words(subject) if bash and not program else None
    subjects = [subject]
    vs = vs or {}
    plain = {k: v for k, v in vs.items() if not re.search(r"['\"\\\\]", str(v[1]))}  # what can't change the quoting
    if not bash and subject.startswith("/"):
        # symlinks, `..` and case-insensitive file systems: floors see the path every way it could resolve
        real = os.path.realpath(subject)
        subjects += [os.path.normpath(subject), real, subject.lower(), real.lower()]
    if words:
        subjects.append(" ".join(words))
        if len(words) > 256:
            _budget["over"] = True  # too many to expand: not allowed
        exp = [_expand(_subst_vars(w, vs), cwd) for w in words[:256]] + words[256:]
        exp = " ".join(exp)
        subjects += [re.sub("\0[^\0]*\0", "", exp), exp.replace("\0", "")]
    for cat in ("deny", "floor", "allow"):
        if cat == "allow" and bash:
            if not parsed or not words or not _redirects_local(subject, cwd, top) or _sets_exec_var(subject) \
                    or not _arith_safe(subject):
                break
            if is_syntax(subject):
                return Verdict("allow", "allow:shell-syntax")
            cmd = words[0]
            if not re.fullmatch(r"[\w.+:@\[-]+", cmd) or not ARGV_CHECKS.get(cmd, lambda a: True)(words[1:]):
                break
            safe = {k: True for k, (kind, _) in vs.items() if kind in ("lit", "safe")}
            if cmd in OPTION_SENSITIVE and not _args_expand_safely(subject, cmd, safe):
                break
            if cmd in _SCRIPT_TOOLS and _script_expands(subject, cmd):
                break
            if not _args_sourced(subject, vs):
                break
            git_local = cmd != "git" or _git_local(words, cwd, top)
            subjects = [" ".join(words)]
        elif cat == "allow":
            subjects = [subject]  # file tools: an allow matches the path as given
        for r in rs:
            if r["category"] != cat or not r["tool"].match(tool) or not _branch_ok(r, branch):
                continue
            if cat == "allow" and bash and r.get("local_only") and not git_local:
                continue
            if r["check"]:
                # an allow check reads the segment as written (it parses quoting itself); a floor check also
                # looks at the unquoted and the expanded words
                own = cat == "allow" or r["check"] == "writes"
                seen = [subject if cat == "allow" else _subst_vars(subject, plain)] if own else [subject] + subjects[1:3]
                # `cd $X; touch CLAUDE.md` is a project's, as far as anyone can tell: not home's
                names = subjects[:3] if r["check"] == "writes" and cwd is None else subjects
                if bash and any(CHECKS[r["check"]](x, cwd, top) for x in seen) and \
                        (r["pattern"] is None or any(r["pattern"].search(x) for x in names)):
                    return Verdict(cat, r["name"])
                continue
            if r["pattern"] is not None and any(r["pattern"].search(x) for x in subjects):
                return Verdict(cat, r["name"])
    return Verdict("judge", "judge")


def _file_subjects(tool, tool_input, cwd=None):
    """The paths a file tool touches: each key as given (home expanded), a relative one also joined to the
    session's directory, and Grep/Glob's path joined with its pattern."""
    ti = tool_input or {}
    keys = FILE_KEYS + (("pattern",) if tool == "Glob" else ()) + (("glob",) if tool == "Grep" else ())
    subs = [os.path.expanduser(str(ti[k])) for k in keys if ti.get(k)]
    base = os.path.expanduser(str(ti.get("path") or "")) or cwd or ""
    extra = []
    for k in ("pattern", "glob"):
        if ti.get(k) and tool in ("Glob", "Grep") and base:
            extra.append(os.path.join(base, str(ti[k])))
    for x in subs + extra:
        if x and not x.startswith("/") and cwd:
            extra.append(os.path.normpath(os.path.join(cwd, x)))
    return (subs + [x for x in extra if x not in subs]) or [""]


_CD_WORDS = ("cd", "pushd", "popd")
_REDIR_WORD = re.compile(r"^\d*(>>?|<|&>>?|>\|)")
_SWITCH_DEFAULT = re.compile(GIT + r"(switch|checkout)\s+(?:-\S+\s+)*(main|master)\b")


# git subcommands that leave the current branch what it is
_STAYS = set("""add am annotate apply archive blame bundle cat-file check-attr check-ignore cherry cherry-pick clean clone
    commit commit-graph commit-tree config count-objects describe diff diff-files diff-index diff-tree difftool fetch
    for-each-ref format-patch fsck gc grep hash-object help init lfs log ls-files ls-remote ls-tree maintenance merge
    merge-base merge-file merge-tree mergetool mv name-rev notes prune pull push range-diff reflog remote repack replace
    reset restore rev-list rev-parse revert rm shortlog show show-branch show-ref sparse-checkout status submodule tag
    update-index update-ref var verify-commit verify-tag version whatchanged worktree write-tree""".split())
_SWITCH_OPTS = {"--quiet", "--force", "--create", "--force-create", "--track", "--no-track", "--detach", "--merge", "--guess",
                "--no-guess", "--progress", "--no-progress", "--ours", "--theirs", "--patch"}


def _may_switch(seg, vs):
    """May this git command leave the repo on main, or on a branch it doesn't name? `git switch -`, `git stash branch x`,
    an alias …: only what is understood doesn't."""
    w = _words(seg)
    if w is None:
        return bool(re.match(r"git\s", seg))
    w = _subst_all(w, vs)
    if _SWITCH_DEFAULT.search(seg) or _SWITCH_DEFAULT.search(" ".join(w)):
        return True  # (also `git checkout main -- file`, as ever)
    if not w or w[0] != "git":
        return False
    i = 1
    while i < len(w) and w[i].startswith("-"):
        i += 2 if w[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env") else 1
    sub, args = "".join(w[i:i + 1]), w[i + 1:]
    names = [x for x in args if not x.startswith("-")]
    if sub in ("switch", "checkout"):
        end = args.index("--") if "--" in args else len(args)
        if sub == "checkout" and args[end + 1:]:
            return False  # `git checkout [<tree>] -- <path>…`: files
        args = args[:end]
        names = [x for x in args if not x.startswith("-") or x == "-"]
        to = names[0] if names else ""
        opts = {x for x in args if x.startswith("--")} | {c for x in args if re.match(r"-\w", x) for c in x[1:]}
        new = opts & {"b", "c", "--create"}  # git refuses it for a branch that exists, main included
        if opts & {"t", "--track"} and not opts & {"b", "c", "B", "C", "--create", "--force-create"}:
            to = to.rsplit("/", 1)[-1]  # `git switch -t origin/main` makes and enters main
        return bool(opts - _SWITCH_OPTS - set("bBcCqftmdp")) or to in DEFAULT_BRANCHES or \
            bool(names) and not new and not re.fullmatch(r"\w[\w./+-]*|\.[\w./-]*|HEAD[~^\d]*", to)
    if sub == "stash":
        return names[:1] == ["branch"]
    if sub == "rebase":
        return len(names) > 1  # `git rebase main other` ends on other
    if sub == "branch":
        return any(re.match(r"-\w*[mM]|--move", x) for x in args) and (
            not names or names[-1] in DEFAULT_BRANCHES or not re.fullmatch(r"[\w./+-]+", names[-1]) and
            any(re.match(r"-\w*[Mf]|--force", x) for x in args))
    return bool(sub) and sub not in _STAYS


def _subst_all(words, vs):
    return [_subst_vars(x, vs) for x in words]


def _git_dir(seg, cur_dir):
    """(does git run somewhere else?, where: None when unknown). Every -C applies in order, each relative to
    the last; --git-dir / --work-tree make it unknown."""
    words = _words(seg)
    if not words or words[0] != "git":
        return False, cur_dir
    i, d, moved = 1, cur_dir, False
    while i < len(words) and words[i].startswith("-"):
        w = words[i]
        if w == "-C":
            x = words[i + 1] if i + 1 < len(words) else ""
            d = None if d is None or "$" in x or "`" in x or not x else \
                os.path.realpath(os.path.join(d, os.path.expanduser(x)))
            moved, i = True, i + 2
        elif w in ("--git-dir", "--work-tree") or w.startswith(("--git-dir=", "--work-tree=")):
            d, moved = None, True
            i += 1 if "=" in w else 2
        elif w in ("-c", "--config-env", "--namespace", "--exec-path") and "=" not in w and w != "--exec-path":
            i += 2
        else:
            i += 1
    return moved, d


def _git_branch(d):
    """The branch at d, or None (unknown: a main-only floor still applies)."""
    for args in (["symbolic-ref", "--short", "-q", "HEAD"], ["rev-parse", "--abbrev-ref", "HEAD"]):
        try:
            if _git_left() <= 0.05:
                return None
            r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=_git_left())
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        except Exception:
            return None
    return None


def _shell(mark, outer, place, n_cd):
    """What _ENTER, _AGAIN and _LEAVE do to where the next command runs: (folder, branch), number of cd's so far.
    `outer` holds what the open ones started with."""
    if mark is _ENTER or mark is _AGAIN:
        outer.append((place, n_cd))
    elif mark is _LEAVE:
        place, n_cd = outer.pop()
    return place, n_cd


def segment_dirs(command, cwd):
    """[(segment, the folder it runs in)] the way evaluate() tracks `cd` and `git -C`; None: unknown."""
    notes = {"ok": True}
    try:
        segs = _segments(command, 0, notes) or []
    except RecursionError:
        return [(command, None)]
    if notes.get("slow"):
        return [(command, None)]
    sub_or_pipe = re.search(r"(^|[^$<>(])\(|(?<![|>&])\|(?![|&])", command) is not None
    lead_cd = re.match(r"\s*(cd|pushd)\s", command) is not None
    out, cur, n_cd, outer = [], cwd, 0, []
    for seg in segs:
        if isinstance(seg, _Aside):
            (cur, _), n_cd = _shell(seg, outer, (cur, None), n_cd)
            continue
        is_cd, new_dir = _cd_target(seg, cur)
        if is_cd:
            n_cd += 1
            cur = None if sub_or_pipe and not (lead_cd and n_cd == 1) else new_dir
            continue
        moved, gd = _git_dir(seg, cur)
        out.append((seg, gd if moved else cur))
    return out


def _cd_target(seg, cur_dir):
    """(changes directory?, the new directory or None when it can't be known)."""
    words = _words(seg)
    first = (words or seg.split() or [""])[0]
    if first not in _CD_WORDS:
        # cd inside something else (CDPATH=… cd x, a function, a quoted script): where it lands is unknown
        return (True, None) if re.search(r"(^|[\s;&|(])(cd|pushd|popd)(\s|$)", seg) else (False, cur_dir)
    if words is None or first == "popd" or isinstance(seg, _Cd) and not seg.holds:
        return True, None
    args = [w for w in words[1:] if not _REDIR_WORD.match(w)]
    while args and args[0] in ("-P", "-L"):
        args = args[1:]
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        target = str(Path.home())
    elif len(args) > 1 or args[0].startswith("-") or any(ch in args[0] for ch in "$`*?[{"):
        return True, None  # cd -, options, variables, globs: unknown
    else:
        target = os.path.expanduser(args[0])
    if cur_dir is None and not os.path.isabs(target):
        return True, None
    new = os.path.normpath(os.path.join(cur_dir or "/", target))
    # resolve symlinks only where they can exist (cur_dir is already resolved): keeps a long cd chain linear
    if isinstance(seg, _Cd) and not seg.sure and not (os.path.isdir(new) and os.access(new, os.X_OK)):
        return True, None  # it fails: what follows runs where it was
    return True, os.path.realpath(new) if os.path.lexists(new) else new


def _unquote(s):
    try:
        return shlex.split(s)[0]
    except (ValueError, IndexError):
        return s


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


def evaluate(cfg, project, tool, tool_input, cwd, branch) -> Verdict:
    """The verdict for one tool call. Never raises: a command this can't check goes to the master."""
    if any("\x00" in v for v in _strings(tool_input)):
        return Verdict("judge", "judge:nul")  # bash and the OS cut a string at NUL: not what was checked
    try:
        return _evaluate(cfg, project, tool, tool_input, cwd, branch)
    except (re.error, tomllib.TOMLDecodeError):
        raise  # a broken policy file: say so loudly
    except Exception:
        return Verdict("judge", "judge:error")


def _in_time(items, command, notes, cwd, branch):
    """`items` for MAX_CLASSIFY seconds. If that isn't all, or the command was past a limit, then every text in it
    that may be a command, for floors and denies: where it runs is unknown if anything moves."""
    for item in items:
        if time.monotonic() > _budget["deadline"] - MAX_SECONDS + MAX_CLASSIFY:
            notes["slow"] = True
            break
        yield item
    if notes.get("slow"):
        at = (None, None) if _MOVES.search(command.translate(_UNQUOTE)) else (cwd, branch)
        yield from ((x, *at) for x in _every_command(command))


# orch by any name, then its verb: one of the user's own, or one that only the shell knows
_USER_VERB = re.compile(r"""(?:(?<![\w-])orch(?:agent)?(?:\.(?:master_)?cli)?|\bcli\.py)["']?[\s"',\])]+(?:-\S+\s+)*"""
                        r"""(?:user-(?:decide|answer)(?![\w-])|[^\s"',]*[$`*?{\[])""")


class _ForUserVerb:
    """A rule's pattern, only where the user's verbs are run."""

    def __init__(self, pattern):
        self.pattern = pattern

    def search(self, text):
        direct = re.match(r"""(?:[^\s"'=]*/)?(?=orch(?:agent)?\s)""", text)  # then what follows its verb is only text
        return self.pattern.search(text) and (_USER_VERB.match(text, direct.end()) if direct else _USER_VERB.search(text))


def runs_user_verb(cfg, command, cwd) -> bool:
    """Does this command run `orch user-decide` or `user-answer`, in any spelling floor:orch-control knows? Also True if
    that can't be told. For a command that names one of them: a mere mention is False."""
    rs = [{**r, "pattern": _ForUserVerb(r["pattern"])} for r in rules_from(cfg, TEMPLATE)
          if r["name"] == "floor:orch-control" and r["tool"].match("Bash") and r["pattern"]
          and r["check"] != "writes"]  # (that one is about files)
    # a program that hands it over as a list: subprocess.run(["orch", "user-decide", …])
    rs.append({**rs[0], "check": None, "programs": True, "pattern": _ForUserVerb(re.compile(
        r"^(?:[^\s\"'=]*/)?(?:python[\d.]*|node|deno|bun|perl|ruby|php|lua)\s(?:.*\s)?(?:-\w*[ceEr]\b|<<)", re.S))})
    try:
        v = _evaluate(cfg, None, "Bash", {"command": command}, cwd, None, rs)
    except Exception:
        return True
    return "\x00" in command or v is not None and (v.category == "floor" or v.rule.startswith("judge:"))


def _evaluate(cfg, project, tool, tool_input, cwd, branch, only=None) -> Verdict:
    """`only`: these rules instead of the policy's, and no delegation."""
    rs = rules(cfg) if only is None else only
    deleg_cache = {}

    def delegs(proj):
        if only is not None:
            return []
        if proj not in deleg_cache:
            deleg_cache[proj] = list_delegations(cfg, proj) if proj else []
        return deleg_cache[proj]

    _budget.update(globs=0, over=False, deadline=time.monotonic() + MAX_SECONDS)
    home_real = os.path.realpath(cwd) if cwd else None
    top = _git_toplevel(cwd) if cwd and tool == "Bash" else None
    worst = None
    parsed = True
    command, notes = "", {"ok": True}
    if tool == "Bash":
        command = str((tool_input or {}).get("command", ""))
        if len(command) > MAX_COMMAND:
            return Verdict("judge", "judge:too-long")
        segs = _segments(command, 0, notes)
        segs = segs if any(segs) else [""]  # (only marks: comments)
        parsed = notes["ok"] and not notes.get("held")
        if notes.get("slow"):
            segs = []  # (_in_time looks at every command)
        readings = [] if notes["ok"] or notes.get("slow") else list(_readings(command))
        vs = {**var_sources(itertools.chain(*readings)), **var_sources(_commands(segs))}
        branches = {}

        def branch_of(d):  # at most a few git calls per command, however many cd's it has
            if d not in branches:
                branches[d] = _git_branch(d) if len(branches) < 8 else None
            return branches[d]

        # a cd inside ( … ) or a pipeline runs in a child shell and moves nothing after it; when the command
        # has either, only a leading cd is known to hold
        sub_or_pipe = re.search(r"(^|[^$<>(])\(|(?<![|>&])\|(?![|&])", command) is not None
        lead_cd = re.match(r"\s*(cd|pushd)\s", command) is not None

        def placed(segs):
            """(command, the folder and the branch it runs in)"""
            cur_dir, cur_branch, n_cd, outer = cwd, branch, 0, []
            switched = False  # to main, in any shell or folder: the branch is unknown from then on, so main's floors apply
            for seg in segs:
                if isinstance(seg, _Aside):
                    (cur_dir, cur_branch), n_cd = _shell(seg, outer, (cur_dir, cur_branch), n_cd)
                    yield seg, cur_dir, cur_branch
                    continue
                is_cd, new_dir = _cd_target(seg, cur_dir)
                if is_cd:
                    n_cd += 1
                    if sub_or_pipe and not (lead_cd and n_cd == 1):
                        new_dir = None
                    if new_dir is None and getattr(seg, "holds", False) and seg.top:
                        # a cd to the master's folder, one above it, or Claude's: known, for the floors on what is there
                        to = _subst_vars((_words(seg) or [""])[-1], vs).replace("${HOME}", "~").replace("$HOME", "~")
                        to = os.path.realpath(os.path.expanduser(to)) if to[:1] in ("/", "~") else str(Path.home()) \
                            if to == "cd" else ""
                        if to and any((x + "/").startswith(to.rstrip("/") + "/") or (to + "/").startswith(x + "/") for x in (
                                os.path.realpath(cfg.state_dir), os.path.realpath(cfg.policy_dir), str(Path.home() / ".claude"))):
                            new_dir = to
                    cur_dir = new_dir  # None: unknown from here on
                    cur_branch = None if new_dir is None else branch if new_dir == home_real else branch_of(new_dir)
                    yield seg, cur_dir, None if switched else cur_branch
                    continue
                seg_dir, seg_branch = cur_dir, cur_branch
                moved, gd = _git_dir(seg, cur_dir)
                if moved:
                    seg_dir = gd
                    seg_branch = branch_of(seg_dir) if seg_dir else None
                yield seg, seg_dir, None if switched else seg_branch
                switched = switched or _may_switch(seg, vs)

        items = [x for y in (segs, *readings) for x in placed(y)]
    else:
        items = [(s, cwd, branch) for s in _file_subjects(tool, tool_input, cwd)]
        if tool.startswith("mcp__"):
            whole = json.dumps(tool_input or {}, ensure_ascii=False)
            v = _classify(rs, tool, whole, cwd, branch)  # an allow rule is for a path (_file_subjects), not for this
            if v.category in ("floor", "deny"):
                items.append((whole, cwd, branch))
        vs = {}
    allow_rules = set()
    # commands that write a file, which a later cat may feed to xargs
    writers = [s for s, _, _ in items if tool == "Bash" and any(t not in _SCRATCH for t in _redirect_targets(s))]
    for subj, d, br in _in_time(items, command, notes, cwd, branch):
        if isinstance(subj, _Aside) and not subj:
            continue  # a mark
        if time.monotonic() > _budget["deadline"]:
            # the hook's own timeout would let the command through unchecked: send it to the master instead
            notes["slow"] = True
            break
        v = _classify(rs, tool, subj, d if tool == "Bash" else (d or cwd), br, top, parsed, vs)
        if v.category == "allow" and tool == "Bash" and re.match(r"xargs(\s|$)", subj) and \
                not (getattr(subj, "source", None) and _repo_lister(subj.source, vs)
                     and all(subj.endswith(s) for s in writers)):
            # its arguments come from its input: printf/echo, or a file just written, could spell out a secret's path
            v = Verdict("judge", "judge:xargs-input")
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
        if v.category == "allow":
            allow_rules.add(v.rule)
        if worst is None or SEVERITY[v.category] > SEVERITY[worst.category]:
            worst = v
    if notes.get("slow") and (worst is None or SEVERITY[worst.category] <= SEVERITY["judge"]):
        worst = Verdict("judge", "judge:too-slow")  # not all of it was checked
    if _budget["over"] and worst is not None and worst.category == "allow":
        worst = Verdict("judge", "judge:too-many-globs")  # some paths weren't expanded for the floors
    if worst is not None and allow_rules:
        worst = Verdict(worst.category, worst.rule, tuple(sorted(allow_rules)))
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
