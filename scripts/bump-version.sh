#!/bin/sh
# Usage: scripts/bump-version.sh <version>
# Sets every version field listed in .version-bump.json and adds a CHANGELOG heading.
set -eu
[ $# -eq 1 ] || { echo "usage: $0 <version>" >&2; exit 2; }
ver=$1
root=$(cd "$(dirname "$0")/.." && pwd)
python3 - "$root" "$ver" <<'PY'
import datetime, json, sys
from pathlib import Path
root, ver = Path(sys.argv[1]), sys.argv[2]
for f in json.loads((root / ".version-bump.json").read_text())["files"]:
    p = root / f["path"]
    d = json.loads(p.read_text())
    d[f["field"]] = ver
    p.write_text(json.dumps(d, indent=2) + "\n")
    print(f"{f['path']}: {f['field']} = {ver}")
cl = root / "CHANGELOG.md"
text = cl.read_text() if cl.exists() else "# Changelog\n"
head = f"## {ver} ({datetime.date.today().isoformat()})"
if head.split(" (")[0] + " " not in text and f"## {ver}\n" not in text:
    lines = text.split("\n", 1)
    text = lines[0] + "\n\n" + head + "\n\n- \n" + ("\n" + lines[1].lstrip("\n") if len(lines) > 1 else "")
    cl.write_text(text)
    print(f"CHANGELOG.md: added {head}")
PY
