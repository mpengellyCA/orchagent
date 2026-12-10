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
