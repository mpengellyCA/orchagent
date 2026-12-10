"""Offline judge: when the master is offline, a headless Claude may allow clearly routine `judge` items."""
import json
import os
import subprocess

from . import policy

PROMPT = """You are the offline permission judge for orchAgent. A Claude Code session working on project
"{project}" asks to run a tool call that the policy could not classify. The supervising master session
is offline. Decide like Claude Code's auto mode, but stricter: allow only if the action is clearly
routine, local, reversible and within normal development work on this project. When in doubt, do not
allow: the user will be asked instead.

Policy rules (for context; this call matched none of them):
{policy}

The user's standing delegations for this project:
{delegations}

Request {id}: tool {tool}
{input}

Answer with one short sentence of reasoning, then a final line that is exactly ALLOW or ASK."""


def run(cfg, item, timeout=40):
    """'allow' if the judge's last stdout line is exactly ALLOW; None otherwise (never for floor items)."""
    if item.get("category") != "judge":
        return None
    delegs = policy.list_delegations(cfg, item.get("project")) if item.get("project") else []
    prompt = PROMPT.format(
        project=item.get("project") or "unknown", policy=policy.summary(cfg),
        delegations="\n".join(f"- {d['rule']}" for d in delegs) or "(none)",
        id=item.get("id"), tool=item.get("tool"),
        input=json.dumps(item.get("input") or {}, ensure_ascii=False)[:4000])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))}
    env["ORCH_JUDGE"] = "1"
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run([cfg.claude_bin, "-p", "--model", cfg.judge_model, "--permission-mode", "dontAsk",
                            "--tools", "", prompt], capture_output=True, text=True, timeout=timeout,
                           cwd=str(cfg.state_dir), env=env, stdin=subprocess.DEVNULL)
    except Exception:
        return None
    lines = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
    return "allow" if r.returncode == 0 and lines and lines[-1] == "ALLOW" else None
