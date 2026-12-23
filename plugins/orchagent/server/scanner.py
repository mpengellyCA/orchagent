#!/usr/bin/env python3
"""orchAgent scanner: indexes the workspace projects and Claude Code sessions into <state_dir>/inventory.json.

Read-only. Never modifies any project. Transcript stats are cached by file mtime/size
in <state_dir>/cache/transcripts.json so rescans stay fast. `init(cfg)` runs before use.
"""
import json, os, re, subprocess, time, glob, datetime as dt
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

HOME = Path.home()
ROOTS = []          # workspace roots, from the config
DEV = None          # the first workspace root (kept for older callers)
DATA = CACHE = OVERRIDES = None
CFG = None
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CLAUDE_LIVE = HOME / ".claude" / "sessions"
DESKTOP_SESSIONS = HOME / ".config" / "Claude" / "claude-code-sessions"

SKIP_DIRS = {"node_modules", ".git", "target", "build", "dist", ".venv", "venv", "__pycache__",
             ".next", ".nuxt", ".output", "vendor", ".gradle", ".cache", ".claude"}
PLAN_PATTERNS = ["PLAN*.md", "*plan*.md", "KICKOFF*.md", "ROADMAP*.md", "TODO*.md", "BUILD-LOG*.md",
                 "AUDIT*.md", "MILESTONES*.md", "STATUS*.md", "docs/superpowers/plans/*.md",
                 "docs/superpowers/specs/*.md", "docs/plans/*.md", "docs/*.md",
                 "Plans/*.md", "Plans/*/*.md", "plans/*.md", "Management/*.md", "Management/views/*.md"]
STACK_MARKERS = {
    "package.json": "Node", "bun.lockb": "Bun", "bun.lock": "Bun", "Cargo.toml": "Rust",
    "go.mod": "Go", "pyproject.toml": "Python", "requirements.txt": "Python", "setup.py": "Python",
    "CMakeLists.txt": "C++/CMake", "meson.build": "Meson", "build.gradle": "Gradle",
    "build.gradle.kts": "Gradle", "settings.gradle.kts": "Gradle", "pom.xml": "Java/Maven",
    "composer.json": "PHP", "wrangler.toml": "Cloudflare", "wrangler.jsonc": "Cloudflare",
    "wrangler.json": "Cloudflare", "docker-compose.yml": "Docker", "compose.yaml": "Docker",
    "Dockerfile": "Docker", "nuxt.config.ts": "Nuxt", "vite.config.ts": "Vite",
    "next.config.js": "Next.js", "tauri.conf.json": "Tauri", "pubspec.yaml": "Flutter",
    "Package.swift": "Swift", "flake.nix": "Nix", "PKGBUILD": "Arch pkg", "*.pro": "Qt/qmake",
}
FAMILIES = []  # [(regex on name, family)], from <state_dir>/families.json; first match wins


def init(cfg):
    """Point the scanner at the configured state dir and workspace roots."""
    global ROOTS, DEV, DATA, CACHE, OVERRIDES, CFG, FAMILIES
    CFG = cfg
    ROOTS = [Path(r) for r in cfg.workspace_roots]
    DEV = ROOTS[0] if ROOTS else HOME
    DATA = Path(cfg.state_dir)
    CACHE = DATA / "cache"
    OVERRIDES = DATA / "projects.overrides.json"
    try:
        FAMILIES = [tuple(x) for x in json.loads((DATA / "families.json").read_text())]
    except Exception:
        FAMILIES = []



def sh(args, cwd=None, timeout=15):
    try:
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception:
        return ""


def iso(ms_or_s):
    if not ms_or_s:
        return None
    v = ms_or_s / 1000 if ms_or_s > 1e11 else ms_or_s
    return dt.datetime.fromtimestamp(v, dt.timezone.utc).isoformat()


def find_projects():
    """(root, dir) for the top-level dirs of each workspace root, plus nested git repos one level down when
    the parent isn't a repo. A project name found under an earlier root shadows the same name later."""
    out, seen = [], set()
    for root in ROOTS:
        if not root.is_dir():
            continue
        for p in sorted(root.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_dir() or p.name.startswith(".") or p.name in seen:
                continue
            seen.add(p.name)
            out.append((root, p))
            if not (p / ".git").exists():
                try:
                    kids = sorted(p.iterdir())
                except OSError:
                    kids = []
                for c in kids:
                    if c.is_dir() and (c / ".git").exists():
                        out.append((root, c))
    return out


def stacks(p):
    found = []
    names = set(os.listdir(p)) if p.is_dir() else set()
    for marker, label in STACK_MARKERS.items():
        hit = any(Path(n).match(marker) for n in names) if "*" in marker else marker in names
        if hit and label not in found:
            found.append(label)
    return found


def git_info(p):
    if not (p / ".git").exists():
        return None
    g = lambda *a: sh(["git", *a], cwd=p)
    status = g("status", "--porcelain=v1", "-b")
    lines = status.splitlines()
    head = lines[0] if lines else ""
    ahead = re.search(r"ahead (\d+)", head)
    behind = re.search(r"behind (\d+)", head)
    changes = [l for l in lines[1:] if l]
    days = g("log", "--since=90.days", "--format=%cs", "--all").splitlines()
    hist = {}
    for d in days:
        hist[d] = hist.get(d, 0) + 1
    last = g("log", "-1", "--format=%cI%x1f%s%x1f%an").split("\x1f")
    recent = []
    for l in g("log", "-8", "--format=%cI%x1f%h%x1f%s").splitlines():
        parts = l.split("\x1f")
        if len(parts) == 3:
            recent.append({"date": parts[0], "hash": parts[1], "subject": parts[2][:140]})
    wts = []
    for block in g("worktree", "list", "--porcelain").split("\n\n"):
        wt = dict(l.split(" ", 1) for l in block.splitlines() if " " in l)
        if wt.get("worktree"):
            wts.append({"path": wt["worktree"], "branch": wt.get("branch", "").replace("refs/heads/", "")})
    branches = g("branch", "--format=%(refname:short)").splitlines()
    remote = g("remote", "get-url", "origin")
    remote = re.sub(r"^(git@github\.com:|https://github\.com/)", "", remote).removesuffix(".git") if remote else None
    return {
        "branch": head.removeprefix("## ").split("...")[0] if head else None,
        "dirty": len(changes),
        "untracked": sum(1 for c in changes if c.startswith("??")),
        "ahead": int(ahead.group(1)) if ahead else 0,
        "behind": int(behind.group(1)) if behind else 0,
        "lastCommit": {"date": last[0], "subject": last[1][:140], "author": last[2]} if len(last) == 3 else None,
        "recentCommits": recent,
        "commits90d": len(days),
        "commitsByDay": hist,
        "worktrees": len(wts),
        "worktreeList": wts[:40],
        "branches": len(branches),
        "remote": remote,
    }


def plan_docs(p):
    seen, docs = set(), []
    for pat in PLAN_PATTERNS:
        for f in p.glob(pat):
            if not f.is_file() or f in seen or f.stat().st_size > 2_000_000:
                continue
            if "plan" in pat and pat.startswith("*") and "plan" not in f.name.lower():
                continue
            seen.add(f)
            try:
                txt = f.read_text(errors="ignore")
            except Exception:
                continue
            done = len(re.findall(r"^\s*[-*] \[[xX]\]", txt, re.M))
            todo = len(re.findall(r"^\s*[-*] \[ \]", txt, re.M))
            title = next((l.lstrip("# ").strip() for l in txt.splitlines() if l.startswith("#")), f.stem)
            docs.append({"path": str(f.relative_to(p)), "title": title[:120], "done": done, "todo": todo,
                         "mtime": iso(f.stat().st_mtime), "bytes": f.stat().st_size})
    docs.sort(key=lambda d: d["mtime"], reverse=True)
    return docs[:25]


def readme_summary(p):
    for n in ("CLAUDE.md", "README.md", "readme.md", "README", "AGENTS.md"):
        f = p / n
        if f.is_file():
            try:
                for para in f.read_text(errors="ignore").split("\n\n"):
                    s = para.strip()
                    if s and not s.startswith(("#", "<", "!", "[", "```", "|", "---")):
                        s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
                        s = re.sub(r"[*_`>]+", "", s)
                        return re.sub(r"\s+", " ", s).strip()[:320]
            except Exception:
                pass
    return None


def last_file_mtime(p, limit=4000):
    newest, n = 0, 0
    for root, dirs, files in os.walk(p):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            n += 1
            try:
                m = os.stat(os.path.join(root, fn)).st_mtime
                newest = max(newest, m)
            except OSError:
                pass
            if n > limit:
                return iso(newest)
    return iso(newest) if newest else None


def family_of(name, overrides):
    o = overrides.get(name, {})
    if "family" in o:
        return o["family"]
    for rx, fam in FAMILIES:
        if re.search(rx, name, re.I):
            return fam
    return "Other"


# ---------------- Claude sessions ----------------

XMSG = re.compile(r'<cross-session-message from="([^"]+)" from-name="([^"]*)">\s*(.*?)\s*</cross-session-message>', re.S)


def load_cache():
    try:
        return json.loads((CACHE / "transcripts.json").read_text())
    except Exception:
        return {}


def transcript_stats(path, cache):
    st = path.stat()
    key = str(path)
    c = cache.get(key)
    if c and c.get("v") == 3 and c.get("mtime") == st.st_mtime and c.get("size") == st.st_size:
        return c["stats"]
    stats = {"title": None, "lastPrompt": None, "cost": None, "linesAdded": None, "linesRemoved": None,
             "models": [], "userTurns": 0, "assistantTurns": 0, "firstTs": None, "lastTs": None,
             "subagents": 0, "toolCounts": {}, "lastAssistantText": None, "branch": None, "cwd": None,
             "tokensOut": 0, "turnsByDay": {}, "comms": []}
    try:
        with open(path, "r", errors="ignore") as fh:
            for line in fh:
                head = line[:60]
                if any(k in head for k in ("data-flow", "api-request", "queue-operation", "file-history", "atis-latch", "relocated", "bridge-session", "agent-name")):
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                typ = o.get("type")
                ts = o.get("timestamp")
                if ts:
                    stats["firstTs"] = stats["firstTs"] or ts
                    stats["lastTs"] = ts
                if o.get("cwd"):
                    stats["cwd"] = o["cwd"]
                if o.get("gitBranch"):
                    stats["branch"] = o["gitBranch"]
                if typ == "custom-title":
                    stats["title"] = o.get("customTitle")
                elif typ == "last-prompt":
                    stats["lastPrompt"] = (o.get("lastPrompt") or "")[:400]
                elif typ == "cost-state":
                    stats["cost"] = o.get("totalCostUSD")
                    stats["linesAdded"] = o.get("totalLinesAdded")
                    stats["linesRemoved"] = o.get("totalLinesRemoved")
                    stats["models"] = list((o.get("modelUsage") or {}).keys())
                    stats["tokensOut"] = sum((m or {}).get("outputTokens", 0) for m in (o.get("modelUsage") or {}).values())
                elif typ == "user" and not o.get("isSidechain"):
                    msg = o.get("message") or {}
                    content = msg.get("content")
                    raw = content if isinstance(content, str) else " ".join(
                        b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text")
                    if "<cross-session-message" in raw:
                        for mm in XMSG.finditer(raw):
                            stats["comms"].append({"ts": ts, "from": mm.group(1), "fromName": mm.group(2),
                                                   "text": mm.group(3).strip()[:2000]})
                        stats["comms"] = stats["comms"][-80:]
                    if isinstance(content, str) or (isinstance(content, list) and any(
                            isinstance(b, dict) and b.get("type") == "text" for b in content)):
                        stats["userTurns"] += 1
                        if ts:
                            day = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().date().isoformat()
                            stats["turnsByDay"][day] = stats["turnsByDay"].get(day, 0) + 1
                elif typ == "assistant":
                    if o.get("isSidechain"):
                        continue
                    stats["assistantTurns"] += 1
                    msg = o.get("message") or {}
                    for b in msg.get("content") or []:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_use":
                            n = b.get("name", "?")
                            stats["toolCounts"][n] = stats["toolCounts"].get(n, 0) + 1
                            if n in ("Agent", "Task"):
                                stats["subagents"] += 1
                        elif b.get("type") == "text" and b.get("text", "").strip():
                            stats["lastAssistantText"] = b["text"].strip()[:600]
    except Exception as e:
        stats["error"] = str(e)
    top = sorted(stats["toolCounts"].items(), key=lambda kv: -kv[1])[:8]
    stats["toolCounts"] = dict(top)
    cache[key] = {"v": 3, "mtime": st.st_mtime, "size": st.st_size, "stats": stats}
    return stats


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def collect_sessions():
    cache = load_cache()
    live = {}
    for f in CLAUDE_LIVE.glob("*.json"):
        try:
            d = json.loads(f.read_text())
            if pid_alive(d.get("pid")):
                live[d["sessionId"]] = d
        except Exception:
            pass

    desktop = {}
    for f in DESKTOP_SESSIONS.glob("*/*/local_*.json"):
        try:
            d = json.loads(f.read_text())
            desktop[d.get("cliSessionId") or d["sessionId"]] = d
        except Exception:
            pass

    live_hooks = {}
    for f in (DATA / "live").glob("*.json"):
        try:
            d = json.loads(f.read_text())
            live_hooks[d.get("sessionId") or f.stem] = d
        except Exception:
            pass
    try:
        from orchagent import launcher
        agent_rows = {a.get("sessionId"): a for a in launcher.agents(CFG, max_age=10) if a.get("sessionId")}
    except Exception:
        agent_rows = {}
    sessions, seen_cli = [], set()
    transcripts = {p.stem: p for p in CLAUDE_PROJECTS.glob("*/*.jsonl")}

    def build(cli_id, meta):
        tpath = transcripts.get(cli_id)
        ts = transcript_stats(tpath, cache) if tpath else {}
        lv = live.get(cli_id)
        cwd = (meta or {}).get("cwd") or ts.get("cwd") or (lv or {}).get("cwd")
        last_act = (meta or {}).get("lastActivityAt")
        last_iso = iso(last_act) if last_act else ts.get("lastTs")
        running = False
        if lv:
            # live process + very recent transcript write = actively working
            age = time.time() - (tpath.stat().st_mtime if tpath else 0)
            running = age < 90
        state = "working" if running else ("open" if lv else ("archived" if (meta or {}).get("isArchived") else "idle"))
        hk, ag = live_hooks.get(cli_id), agent_rows.get(cli_id)
        if ag and not lv:  # background sessions aren't in ~/.claude/sessions
            lv = {"pid": ag.get("pid"), "entrypoint": ag.get("kind")}
        if hk and hk.get("state") and (lv or ag):
            state = {"busy": "working", "needs_input": "needs_input", "idle": "open", "ended": "idle"}.get(hk["state"], state)
        elif ag:
            state = {"busy": "working", "blocked": "needs_input"}.get(ag.get("status") or ag.get("state"), "open")
        if (meta or {}).get("interruptedAwaitingPerson"):
            state = "needs_input"
        return {
            "id": (meta or {}).get("sessionId") or cli_id,
            "cliId": cli_id,
            "title": (meta or {}).get("title") or ts.get("title") or (ts.get("lastPrompt") or "")[:80] or "(untitled)",
            "cwd": cwd,
            "branch": ts.get("branch"),
            "model": (meta or {}).get("model") or (ts.get("models") or [None])[0],
            "effort": (meta or {}).get("effort"),
            "permissionMode": (meta or {}).get("permissionMode"),
            "createdAt": iso((meta or {}).get("createdAt")) or ts.get("firstTs"),
            "lastActivityAt": last_iso,
            "completedTurns": (meta or {}).get("completedTurns"),
            "userTurns": ts.get("userTurns"),
            "assistantTurns": ts.get("assistantTurns"),
            "cost": ts.get("cost"),
            "tokensOut": ts.get("tokensOut"),
            "linesAdded": ts.get("linesAdded"),
            "linesRemoved": ts.get("linesRemoved"),
            "subagents": ts.get("subagents"),
            "tools": ts.get("toolCounts"),
            "turnsByDay": ts.get("turnsByDay") or {},
            "comms": ts.get("comms") or [],
            "lastPrompt": ts.get("lastPrompt"),
            "lastAssistantText": ts.get("lastAssistantText"),
            "live": bool(lv) and state != "idle" or bool(lv and not hk), "pid": (lv or {}).get("pid"), "state": state,
            "archived": bool((meta or {}).get("isArchived")),
            "parent": ((meta or {}).get("spawnSeed") or {}).get("parentSessionId"),
            "entrypoint": (lv or {}).get("entrypoint") or ("claude-desktop" if meta else "cli"),
            "link": f"claude://claude.ai/epitaxy/{meta['sessionId']}" if meta else None,
            "kind": (ag or {}).get("kind") or ("desktop" if meta else "cli"),
            "bgId": (ag or {}).get("id") if (ag or {}).get("kind") == "background" else None,
            "nowTool": (hk or {}).get("tool") or None,
            "needs": (hk or {}).get("needs") or None,
            "managed": bool((hk or {}).get("managed")),
            "orchStatus": (hk or {}).get("orchStatus"), "orchState": (hk or {}).get("orchState"),
            "orchStatusAt": (hk or {}).get("orchStatusAt"),
        }

    for cli_id, meta in desktop.items():
        seen_cli.add(cli_id)
        sessions.append(build(cli_id, meta))
    for cli_id, p in transcripts.items():  # CLI-only sessions without desktop metadata
        if cli_id in seen_cli:
            continue
        sessions.append(build(cli_id, None))

    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / "transcripts.json").write_text(json.dumps(cache))
    sessions.sort(key=lambda s: s.get("lastActivityAt") or "", reverse=True)
    return sessions


def project_for_cwd(cwd, projects):
    if not cwd:
        return None
    cwd = cwd.split("/.claude/worktrees/")[0]
    best = None
    for p in projects:
        if cwd == p["path"] or cwd.startswith(p["path"] + "/"):
            if not best or len(p["path"]) > len(best["path"]):
                best = p
    return best


def master_record():
    try:
        d = json.loads((DATA / "master.json").read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def main():
    t0 = time.time()
    if CFG is None:
        from orchagent import config
        init(config.load())
    DATA.mkdir(parents=True, exist_ok=True)
    overrides = json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}
    projects = []
    for root, p in find_projects():
        rel = str(p.relative_to(root))
        o = overrides.get(rel, {})
        gi = git_info(p)
        projects.append({
            "name": rel, "path": str(p), "family": family_of(rel, overrides),
            "stacks": stacks(p), "git": gi, "summary": o.get("summary") or readme_summary(p),
            "hasClaudeMd": (p / "CLAUDE.md").exists(), "plans": plan_docs(p),
            "lastTouched": last_file_mtime(p), "priority": o.get("priority"), "status": o.get("status"),
            "notes": o.get("notes"),
        })
    sessions = collect_sessions()
    dev_sessions, other_sessions = [], []
    for s in sessions:
        pr = project_for_cwd(s["cwd"], projects)
        s["project"] = pr["name"] if pr else None
        (dev_sessions if pr else other_sessions).append(s)
    for pr in projects:
        mine = [s for s in dev_sessions if s["project"] == pr["name"]]
        pr["sessions"] = len(mine)
        pr["liveSessions"] = sum(1 for s in mine if s["live"])
        pr["claudeCost"] = round(sum(s["cost"] or 0 for s in mine), 2)
        pr["lastSession"] = max((s["lastActivityAt"] or "" for s in mine), default=None) or None
        cands = [pr["lastTouched"], pr["lastSession"], (pr["git"] or {}).get("lastCommit", {}) and pr["git"]["lastCommit"]["date"]]
        pr["lastActivity"] = max((c for c in cands if c), default=None,
                                 key=lambda c: dt.datetime.fromisoformat(c.replace("Z", "+00:00")).timestamp())
    mid = master_record().get("desktopId")
    everyone = dev_sessions + other_sessions
    by_id = {s["id"]: s for s in everyone}
    comms = []
    for s_ in everyone:
        for c in s_.pop("comms", []):
            comms.append({**c, "to": s_["id"], "toName": s_["title"], "toProject": s_.get("project")})
    comms.sort(key=lambda c: c.get("ts") or "", reverse=True)
    team = {}
    for c in comms:
        if mid and c["from"] == mid:
            t = team.setdefault(c["to"], {"fromMaster": 0, "toMaster": 0})
            t["fromMaster"] += 1
            t.setdefault("lastFromMaster", c)
        elif mid and c["to"] == mid:
            t = team.setdefault(c["from"], {"fromMaster": 0, "toMaster": 0})
            t["toMaster"] += 1
            t.setdefault("lastToMaster", c)
    for sid_, t in team.items():
        if sid_ in by_id:
            by_id[sid_]["managedBy"] = mid
            by_id[sid_]["team"] = {k: (v if not isinstance(v, dict) else {"ts": v["ts"], "text": v["text"][:600]}) for k, v in t.items()}
    for c in comms:
        c["fromProject"] = (by_id.get(c["from"]) or {}).get("project")
        c["fromName"] = c.get("fromName") or (by_id.get(c["from"]) or {}).get("title")
    master = by_id.get(mid)
    inv = {
        "master": master, "masterId": mid,
        "comms": comms[:400],
        "generatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "scanSeconds": round(time.time() - t0, 2),
        "root": str(DEV),
        "roots": [str(r) for r in ROOTS],
        "familyOrder": list(dict.fromkeys(f for _, f in FAMILIES)),
        "userName": CFG.user_name,
        "projects": projects,
        "sessions": dev_sessions,
        "otherSessions": other_sessions,
    }
    from orchagent import store as _st
    _st.replace_json(DATA / "inventory.json", inv)  # unique temp name: a rescan and a scan can overlap
    return inv


if __name__ == "__main__":
    inv = main()
    print(f"{len(inv['projects'])} projects, {len(inv['sessions'])} dev sessions, "
          f"{len(inv['otherSessions'])} other sessions in {inv['scanSeconds']}s")
