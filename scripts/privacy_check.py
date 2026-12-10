#!/usr/bin/env python3
"""Privacy check: make sure no private term (names, paths, hosts, ids) is in the repo.

The denylist lives OUTSIDE the repo, one term per line (case-insensitive, `#` comments allowed):
    ~/.config/orchagent/private-terms      (override with ORCH_PRIVATE_TERMS)

Usage:
    python3 scripts/privacy_check.py            scan the files tracked by git
    python3 scripts/privacy_check.py PATH...    scan these files or directories
Exit status 1 if any term is found. Hits are printed without the term itself being echoed.
"""
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_TERMS = Path.home() / ".config" / "orchagent" / "private-terms"
SKIP_DIRS = {".git", "__pycache__", ".superpowers"}


def load_terms(path):
    terms = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line.lower())
    return terms


def _files(paths):
    """Yield (file, name-to-check). Names are relative to the directory given, so the scanner's own
    location (e.g. a home directory) never counts as a hit."""
    for p in paths:
        p = Path(p)
        if p.is_dir():
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for f in files:
                    full = Path(root) / f
                    yield full, str(full.relative_to(p))
        elif p.is_file() and not (set(p.parts) & SKIP_DIRS):
            yield p, (p.name if p.is_absolute() else str(p))


def scan(paths, terms):
    """Return [(path, line_number, term)] for every line that contains a term (case-insensitive)."""
    terms = [t.lower() for t in terms if t]
    hits = []
    for f, name in _files(paths):
        try:
            text = f.read_text(errors="ignore")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            low = line.lower()
            for t in terms:
                if t in low:
                    hits.append((f, n, t))
        # the file name itself counts too
        for t in terms:
            if t in name.lower():
                hits.append((f, 0, t))
    return hits


def tracked_files(root):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout
    return [p for p in out.split("\0") if p]


def main(argv):
    terms_path = Path(os.environ.get("ORCH_PRIVATE_TERMS", DEFAULT_TERMS))
    if not terms_path.exists():
        print(f"privacy check: no denylist at {terms_path}; skipping", file=sys.stderr)
        return 0
    terms = load_terms(terms_path)
    root = Path(__file__).resolve().parent.parent
    if not argv:
        os.chdir(root)
    paths = [Path(a) for a in argv] if argv else [Path(p) for p in tracked_files(root)]
    hits = scan(paths, terms)
    for f, n, t in hits:
        # print the term index, not the term, so the log itself stays clean
        print(f"privacy check: {f}:{n}: private term #{terms.index(t) + 1}")
    if hits:
        print(f"privacy check FAILED: {len(hits)} hit(s)", file=sys.stderr)
        return 1
    print(f"privacy check: clean ({len(paths)} files, {len(terms)} terms)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
