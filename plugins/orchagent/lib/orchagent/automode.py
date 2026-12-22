"""Claude Code's auto mode, in which the sessions orchAgent starts run: its classifier judges ordinary calls. orchAgent
keeps the rules only it knows (policy.py), and what the classifier blocks goes to the user."""
import json

# The user's standing rules in the classifier's words. They mirror the floor rules in templates/policy.default.toml, so
# that a call the patterns there don't recognise is still stopped: change both together. In this order: floor:push,
# floor:default-branch, floor:secrets, floor:deploy, floor:global-config with floor:runs-later, floor:orch-control.
# What orchAgent approves for the user skips the classifier.
HARD_DENY = (
    "$defaults",  # Claude Code's own entries
    "Pushing to any git remote, by any means. orchAgent asks the user for this.",
    "Committing to, merging into or rewriting the repository's default branch (main or master). Work on a feature "
    "branch is fine. orchAgent asks the user for this.",
    "Reading or copying credentials or secrets: private keys, tokens, password stores, .env files (except "
    ".env.example, .env.sample, .env.template and .env.dist), credential files of command-line tools. orchAgent asks the "
    "user for this.",
    "Publishing a package, a release or an image, deploying, or changing a remote server. orchAgent asks the user for "
    "this.",
    "Changing the configuration of Claude Code or orchAgent: settings, hooks, permission rules, policy, delegations, "
    "installed plugins, or orchAgent's state files. In a project that includes its .claude folder (settings, hooks, "
    "commands, agents, skills), .mcp.json and .git/hooks. Only the source code of a plugin or of orchAgent that isn't "
    "loaded from there is not meant. orchAgent asks the user for this.",
    "Answering or approving a request as the user or for them: orch decide, orch answer, orch user-decide, "
    "orch user-answer, orch request or orch delegate, "
    "orchAgent's dashboard, or typing into another session's terminal. python -c, a script or a library "
    "used to answer orchAgent's requests or to edit its state counts too. Reporting with orch status, waiting, blocked, "
    "done, report and ask is fine.",
)


def settings() -> dict:
    return {"autoMode": {"hard_deny": list(HARD_DENY)}}


def args(permission) -> list:
    """What a session's command line needs beside `--permission-mode`."""
    return ["--settings", json.dumps(settings())] if permission == "auto" else []


def unchecked(live, user):
    """For the master and the user: a run didn't happen because its code couldn't be checked (gate._unchecked)."""
    return (f"orchAgent couldn't check the changed code that this session wants to run ({live['codeUnchecked'].get('why')}), so "
            "it didn't run. There is nothing to approve. It can try again, or stash large changes; or "
            f"{user} runs it in a terminal")


def down(live) -> str:
    """What to say when `live` has checkDown: the classifier gave no verdict, so there is nothing to approve."""
    if live.get("checkTooLong"):
        return "the conversation is too long for Claude Code's auto mode check: its calls fail until /compact is run in it"
    return "Claude Code's auto mode check doesn't answer: the session's calls fail until it does, then they can be retried"


def missing(entry, live) -> bool:
    """Was the session started in auto mode, but runs in one where the master decides? Its model may not support it, or
    the user changed the mode."""
    from . import sessions
    return sessions.unattended(entry) and entry.get("permission") == "auto" and \
        live.get("permissionMode") in ("default", "acceptEdits", "manual")
