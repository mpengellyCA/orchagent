---
name: setup
description: Use when orchAgent isn't set up on this machine (`orch` says "run `orch setup`"), when the user runs /orchagent:setup, or when installing orchAgent on a new machine.
---

# First-run setup on a machine

1. Ask the user two things (offer the defaults):
   - the name sessions should use for them (e.g. "alice");
   - their workspace roots: the folders that hold their projects (e.g. `~/Projects`). Sessions under these
     report live state to orchAgent.
2. Run:
   ```
   orch setup --user-name "<name>" --workspace <root> [--workspace <root2>] [--state-dir <dir>] [--policy-dir <dir>]
   ```
   It writes `~/.config/orchagent/config.toml` (or `$ORCH_CONFIG`) and a `<policy_dir>/policy.toml` for the
   user's own rules. Re-running it updates the values given and keeps the rest.
3. Explain `policy_dir`: it holds `policy.toml` and `delegations.json`. It defaults to the state directory.
   Pointing it at a private synced folder (Syncthing, a private git repo) shares the user's policy and
   delegations across their machines. Never put it in a public place.
4. Show the policy floor in one line (push, deploy, sudo, secrets, deleting outside the repo, commits to
   main, global config). Their `policy.toml` holds only their changes: the shipped rules are layered
   underneath and update with the plugin. A rule there replaces the shipped rule of the same name and tool,
   adds a new one, or removes one with `disabled = true`.
5. Offer the dashboard: `orch service install` writes and starts systemd user units for it (Linux). Only
   run it if the user agrees.
6. Tell them the next step: run `/orchagent:master` in the session that will be the master, and
   `/orchagent:join` in sessions they want managed.
