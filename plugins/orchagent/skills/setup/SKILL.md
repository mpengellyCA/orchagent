---
name: setup
description: Use when orchAgent isn't set up on this machine (`orch` says "run `orch setup`"), when the user runs /orchagent:setup, or when installing orchAgent on a new machine.
---

# First-run setup on a machine

1. Ask the user three things (offer the defaults):
   - the name sessions should use for them (e.g. "alice");
   - their workspace roots: the folders that hold their projects (e.g. `~/Projects`). Sessions under these
     report live state to orchAgent;
   - whether orchAgent may trust those folders in Claude Code (`--trust-root <root>`; recommended if the projects
     are their own). Without it, orchAgent can only start sessions where they accepted Claude Code's trust question
     themselves, and each new repository needs that again. Trust lets a project's own settings and hooks run.
     If they say no, pass `--no-trust-roots`.
2. Run:
   ```
   orch setup --user-name "<name>" --workspace <root> --trust-root <root> [--workspace <root2>] [--state-dir <dir>] [--policy-dir <dir>]
   ```
   It writes `~/.config/orchagent/config.toml` (or `$ORCH_CONFIG`) and a `<policy_dir>/policy.toml` for the
   user's own rules, and installs the `orchagent` command in `~/.local/bin` (`--no-command` skips that).
   Re-running it updates the values given and keeps the rest, so an older config keeps `push = true`; push is
   off by default now, so ask whether they want it.
3. Explain `policy_dir`: it holds `policy.toml` and `delegations.json`. It defaults to the state directory.
   Pointing it at a private synced folder (Syncthing, a private git repo) shares the user's policy and
   delegations across their machines. Never put it in a public place.
4. Show the policy floor in one line (push, deploy, sudo, secrets, deleting outside the repo, commits to
   main, global config). Their `policy.toml` holds only their changes: the shipped rules are layered
   underneath and update with the plugin. A rule there replaces the shipped rule of the same name and tool,
   adds a new one, or removes one with `disabled = true`.
5. Offer the services: `orch service install` writes and starts systemd user units (Linux) for the dashboard
   and for the watcher, which delivers messages, sends notifications and opens tabs. Only run it if the user
   agrees.
6. Check the tools: `tmux` (recommended; sessions run in it) and `notify-send` (notifications). For tabs in
   Kitty, `kitty.conf` needs `allow_remote_control socket-only` and `listen_on unix:${XDG_RUNTIME_DIR}/kitty`,
   then a Kitty restart. Tell them; don't edit it yourself.
7. Tell them the next step: type `orchagent` in a terminal (in Kitty, for tabs) to start the master, or run
   `/orchagent:master`; and `/orchagent:join` in sessions they want managed.
