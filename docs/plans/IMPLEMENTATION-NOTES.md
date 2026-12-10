# Implementation notes

Decisions taken while implementing `2026-12-10-orchagent-plugin.md`, where the plan was silent,
ambiguous or wrong. Each entry: what was decided, and why.

## Task 1 (spike)

- Not run by the implementer; it needs a human. `gate.interactive_hold_seconds` defaults to
  `gate.hold_seconds` until the spike result says otherwise.

## Task 2

- The spec and plan are **copied** into `docs/` (originals stay in the old install) and the copies are
  scrubbed of personal details (user name, old install path, project names), since the repo must hold
  no personal data. The old install path is written `<old-install>`.
- `scripts/privacy_check.py` with no arguments scans `git ls-files`; it also checks file *names*
  (relative to the repo). It never echoes a term, only its index in the denylist, so CI logs stay clean.
  A missing denylist is a warning (exit 0), so contributors without one can still push.
- The marketplace manifest got a `metadata.description` and the plugin an `author`, to silence
  `claude plugin validate` warnings.

## Spike results (spec §11) folded in

- `interactive_hold_seconds` stays defaulting to `hold_seconds`.
- The gate stores its pid in the queue item (`gatePid`) for the length of the hold and clears it on any
  normal exit. SIGTERM/SIGHUP during the hold mark the item `answered_locally`.
  `queue.sweep_dead_gates(cfg, session_id=None)` catches gates that died without a signal handler
  running (SIGKILL); it runs from `orch watch` each poll and from the PostToolUse and Stop hooks.
- PostToolUse is therefore registered for **all** tools (not only AskUserQuestion); AskUserQuestion
  mirroring is a branch inside it. Unmanaged sessions return before doing any work.
- `queue.decide` refuses items already `answered_locally` / `answered_in_session`.

## Task 3-8

- `Config` also has `path` and `project_of(cwd)` (the first path component under the workspace root
  holding `cwd`). `store` also has `parse_ts` and atomic `write`.
- `queue` logs a `created` event too, and has `note`, `find_open` (reuse one open item per
  fingerprint instead of piling up duplicates on retries) and `list(cfg, "open")`.
- Mailbox messages of kind `notice` are delivered verbatim (decision/answer notices already start with
  `[orchAgent]`). Legacy sender ids are read as "the user" (anything that isn't master/agent).
- Policy: git rules parse the git subcommand (`{git}` placeholder: `git` plus `-C dir`/`-c k=v`/`--x`
  options), so `git commit -m "fix push"` is not a push. Extra rules beyond the plan: `allow:git-read`
  (status/diff/log/show on any branch), `deny:rm-root`, publish commands and `docker push` under
  `floor:deploy`, reads of secret files are `floor:secrets`. `rm` targets that can't be resolved
  (`$VAR`, backticks) count as outside the repo. A broken user `policy.toml` falls back to the default.
- Gate: a floor item reaching PermissionRequest is escalated and denied at once when the master is live
  (never held) and falls through to the prompt when it is offline. `pre_tool_use` with a user decision
  returns an explicit PreToolUse `allow` and consumes a `once` grant.
- Hooks: prompts starting with `[orchAgent]` (launch preamble, a background session resumed with its
  mail) are not human presence and don't mark questions answered. PreToolUse timeout is 10 s. Hooks do
  nothing when `ORCH_JUDGE` is set (the judge's own `claude -p`).
- CLI: `delegate --allow-floor` rejects names that aren't floor categories in the active policy.
  `orch setup` merges into an existing config instead of overwriting it, and never overwrites an
  existing `policy.toml`. `orch decide <id> escalate` only records; the master pushes.

## Task 9

- `REPORT <session>: …` is an extra line type, for `orch report -` (it replaces SendMessage to the
  master, so it can't wait for a digest). `DIGEST` is one line per session: `DIGEST <name> (<project>): …`.
- `orch watch` also writes `state_dir/relay.json` (the old dashboard's "relay live" heartbeat).
- `claude plugin validate` warns that claude.ai refuses plugins with a `bin/` folder; Claude Code loads
  it, and the spec relies on `bin/orch` being on PATH, so it stays.

## Task 10-12

- Relay requests of kind `notice` (decision and answer notices for desktop children) are delivered
  verbatim. `orch relay show` resolves `launch_desktop` cwd through the workspace roots.
- `launch` trust check accepts a trusted parent directory too. `ORCH_CLAUDE` still overrides `claude_bin`.
- A decision/answer for a background child whose live state is idle, ended or unknown resumes it
  through `launcher.message`; a busy one gets the mailbox (delivered at its turn end).
- Skills: a small `status` skill is kept (the existing install has `/orchagent:status`). There is no
  `LAUNCH` event line: desktop launch requests arrive as `DELIVER` (as before).
- Dashboard: `server/store.py` is the old inbox/request store on top of the configured state dir;
  `server.py`, `scanner.py`, `dispatcher.py` take the config through `init(cfg)`. The scanner indexes
  every workspace root (a project name found under an earlier root shadows later ones). Project
  families are no longer hard-coded: `<state_dir>/families.json` holds `[[regex, family], …]`, and the
  web UI orders families by that file. The dispatcher runs its agents in the state directory (so a
  `CLAUDE.md` in a parent folder still applies) with `--add-dir` for each root. Inbox entries from the
  dashboard use the sender `user`; any sender that isn't `agent`/`master`/`orchAgent` is read as the user.
- New endpoints also include `GET /api/config` (user name, port, floor categories).
- `orch service install` writes `orchagent.service` and `orchagent-dispatcher.service` to
  `~/.config/systemd/user` (`$ORCH_SYSTEMD_DIR` and `$ORCH_SYSTEMCTL` override for tests), pointing
  at `<state_dir>/current`. The dispatcher unit sets `PATH` so `claude` resolves.
- Browser check (Task 12 step 4) used Playwright's headless Chromium in a scratch dir: the Pending tab
  rendered three fake items (no "Approve for session" on the floor item), the delegation list showed,
  and "Approve once" decided the item by `user`, posted the mail notice and updated the badge.

## Task 13 (end-to-end) and the headless-presence fix it found

- The first e2e run found a real bug: a `claude -p` prompt went through UserPromptSubmit as if a human
  had typed it, so the presence window (`gate.presence_seconds`) handed every `judge` request to the
  normal prompt, which `-p` turns into a denial. Fix: hooks detect a headless run by walking the
  process tree for a `claude -p`/`--print` ancestor (`sessions.headless_claude_ancestor`; hooks get no
  reliable env marker, and `CLAUDE_CODE_ENTRYPOINT` is `sdk-cli` for Agent-SDK hosts too, which may
  include the desktop app). Headless prompts are not presence, and headless children are not
  "interactive" for the hold length. `ORCH_HEADLESS=0|1` overrides the check (the unit tests set 0,
  because the test runner itself may run under `claude -p`).
- `tests/e2e/test_gate_e2e.py` runs with `ORCH_E2E=1` (skipped otherwise). It uses the real `claude`
  binary with `--plugin-dir plugins/orchagent`, `--session-id` (so the session can be registered as
  managed before it starts), `--model haiku` (override with `ORCH_E2E_MODEL`), in a temp workspace
  outside the real projects, with the real HOME (a temp HOME would lose the CLI login). All three
  scenarios passed on 2026-12-10 (about 28 s, a few cents).
