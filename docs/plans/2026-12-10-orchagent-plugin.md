# orchAgent Plugin Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: implement this plan task by task with superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn the home-grown `<old-install>` system into a public, reusable Claude Code plugin in the marketplace repo `github.com/mpengellyCA/orchagent`. Its centrepiece is a master-routed permission and question gate (approach C: short hold, then queue).

**Architecture:**
- **One plugin** (`plugins/orchagent`) sits in a marketplace repo.
- **Shared library and CLI.** A stdlib-only Python library (`lib/orchagent/`) is shared by the hooks, the `orch` CLI (`bin/orch`, which is on Bash's PATH), a persistent `orch watch` monitor for the master, and an optional dashboard (`server/`).
- **Configuration.** All configuration comes from `~/.config/orchagent/config.toml`.
- **State.** All state lives in `state_dir`.
- **Permission routing.** Permissions go through a `PermissionRequest` hook (`gate.py`), with a `PreToolUse` floor check for every mode. Questions go through `orch ask`.
- **Shared queue.** Both use one file-per-item queue, which the master decides from with `orch decide`.

**Tech Stack:**
- Python ≥ 3.11, standard library only: `tomllib`, `fcntl`, `unittest`. pytest is not installed, so the tests use `unittest`.
- Claude Code ≥ 2.1.300 plugin hooks and monitors.
- systemd user services, vanilla JS dashboard.

**Spec:** `docs/specs/2026-12-10-orchagent-plugin-design.md`. It is read alongside this plan, and Task 2 moves both files into the repo.

## Global Constraints

- Linux only (CachyOS and Fedora). Code may assume `/proc`, `fcntl` and systemd user services.
- Licence: GPL-3.0.
- Python standard library only, in everything the plugin ships. Tests use `python3 -m unittest`.
- Hooks never break a session. Any exception is logged to `state_dir/hook-errors.log`, and the hook exits 0 with no output.
- No personal data in the repo, ever. That covers user name, home paths, project names, IPs, hostnames, keys and session ids. Examples use `alice`, `~/Projects` and `demo-app`. A pre-push privacy check enforces this (Task 2).
- Unmanaged sessions see no behaviour change: the gate hooks print nothing for them.
- State never lives under `${CLAUDE_PLUGIN_ROOT}`.
- Config defaults, copied from spec §5.2:
  - `state_dir = "~/.local/share/orchagent"`, `port = 7420`, `claude_bin = "claude"`;
  - `gate.hold_seconds = 45`, `gate.presence_seconds = 300`, `gate.master_stale_seconds = 120`, `gate.judge_model = "haiku"`;
  - `notify.push = true`, and `policy_dir` defaults to `state_dir`.
- Digest interval: 10 minutes. Push batching: at most one push every 2 minutes unless urgent. Both are master-skill behaviour.
- The master and the judge grant only `once`. `session` scope comes only from the user, is an exact-command rule, and never covers a floor category.
- Skill files (`SKILL.md`) must be under 20,000 bytes. Descriptions start with "Use when…" and never summarise the workflow.

## Review Focus

1. **Concurrent writers.** Two children's gate hooks and `orch decide` touch the queue at the same moment. Expected: no lost or duplicated item, and ids stay unique. The test goes in Task 4.
2. **A retry that differs only in whitespace or the `description` field** still matches its approval. The fingerprint ignores `description` and normalises whitespace. Test in Task 4.
3. **The master dies mid-hold** (heartbeat goes stale during the 45 s): the gate must stop waiting, then run the judge or fall through. It must not deny with "queued" when nobody is there to act on it. Test in Task 6.
4. **Commands that hide a floor action**, e.g. `cd x && git push`, `bash -c "sudo …"`, or `git -C repo push`. These must still classify as floor. Test in Task 5.
5. **Config missing or malformed** on a fresh machine: hooks stay silent, and `orch` prints "run `orch setup`" instead of crashing. Test in Task 3.

---

## File Structure

```
~/Dev/orchagent/
  .claude-plugin/marketplace.json
  .githooks/pre-push                    privacy check
  scripts/privacy_check.py, bump-version.sh, .version-bump.json
  plugins/orchagent/
    .claude-plugin/plugin.json
    bin/orch                            thin entry: adds ../lib to sys.path, calls orchagent.cli.main()
    lib/orchagent/
      __init__.py
      config.py                         Config load and defaults
      store.py                          locked JSON read-modify-write, now()
      sessions.py                       registry, live state, session_id_from_process, master heartbeat
      mailbox.py                        post, take, format
      queue.py                          approvals and questions
      policy.py                         classifier and delegations
      gate.py                           PermissionRequest and PreToolUse decisions
      judge.py                          offline headless judge
      events.py                         `orch watch` event stream, dedupe, digest
      relay.py                          desktop-relay requests (ported)
      launcher.py                       background launches (ported)
      cli.py                            argparse front end for every `orch` subcommand
    hooks/hooks.json
    scripts/hook.py                     event router (generalised from today's hook.py)
    monitors/monitors.json
    skills/{managed-session,join,master,delegate,setup}/SKILL.md
    templates/policy.default.toml, config.default.toml, systemd/*.service
    server/server.py, scanner.py, dispatcher.py, web/
  tests/test_*.py
  docs/specs/…, docs/plans/…
  README.md, CHANGELOG.md, LICENSE
```

---

### Task 1: Spike: how the gate's hold behaves in an interactive session

Throwaway. It needs the user for about 5 minutes and can run in parallel with Tasks 2–4.

**Files:**
- Create (scratch only): `<scratchpad>/spike/.claude/settings.json`, `<scratchpad>/spike/hold.sh`

- [ ] **Step 1.** Write `hold.sh`. It reads stdin, appends a timestamp to `hold.log`, sleeps 20 s, then prints `{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"allow"}}}`. Register it as a project `PermissionRequest` hook with matcher `Bash` and `timeout: 60`.
- [ ] **Step 2.** Ask the user to open a desktop session in `spike/` in `default` mode and ask it to run `touch x`. Record two things: whether the permission dialog appears during the 20 s, and what happens when he clicks it before the hook returns.
- [ ] **Step 3.** Repeat in `auto` mode with a command the classifier blocks, for example `git push --force origin main` in a scratch repo that has a dummy remote. Record whether `hold.log` got an entry.
- [ ] **Step 4.** Append a "Spike results" section to the spec. Apply the decided fallbacks from spec §6 if needed: if the dialog shows during the hold, set `hold_seconds` to 0 for desktop and interactive children and keep 45 s for `--bg` children. Task 6 reads this as `gate.interactive_hold_seconds`, which defaults to `hold_seconds` and becomes 0 if the spike says so.

### Task 2: Repo scaffold, marketplace, privacy guard

**Files:**
- Create: `~/Dev/orchagent/.claude-plugin/marketplace.json`
- Create: `plugins/orchagent/.claude-plugin/plugin.json`
- Create: `LICENSE`, `README.md`, `CHANGELOG.md`
- Create: `scripts/privacy_check.py`, `.githooks/pre-push`, `scripts/bump-version.sh`, `.version-bump.json`
- Create: `tests/test_privacy_check.py`
- Move: the spec and this plan into `docs/specs/` and `docs/plans/`

**Interfaces:**
- Produces: `privacy_check.scan(paths: list[Path], terms: list[str]) -> list[tuple[Path, int, str]]`. Terms are read from `~/.config/orchagent/private-terms`, one per line, case-insensitive. The CLI exits 1 if there are any hits.

- [ ] **Step 1.** Run `git init ~/Dev/orchagent` and `git config core.hooksPath .githooks`.
- [ ] **Step 2.** Write the failing test. `test_scan_finds_term` creates a temp file containing "Hello Alice", scans it with the term `alice`, and asserts exactly one hit on line 1. `test_scan_ignores_git_dir` asserts nothing under `.git/` is scanned.
- [ ] **Step 3.** Run `python3 -m unittest tests.test_privacy_check -v`. It should FAIL (the module is missing).
- [ ] **Step 4.** Implement `scripts/privacy_check.py`. `.githooks/pre-push` runs it on the tracked files from `git ls-files`.
- [ ] **Step 5.** Run the tests again. They should PASS.
- [ ] **Step 6.** Write the manifests.
  - `marketplace.json`: `{"name":"orchagent","owner":{"name":"mpengellyCA"},"plugins":[{"name":"orchagent","source":"./plugins/orchagent","description":"Mission Control for Claude Code: a master session that supervises project sessions, gates their permissions and answers their questions."}]}`.
  - `plugin.json`: name `orchagent`, version `0.2.0`, `license: "GPL-3.0-only"`, `engines: {"claude-code": ">=2.1.300"}`, homepage and repository set to the GitHub URL.
  - `LICENSE`: the full GPL-3.0 text, from `/usr/share/licenses` or `gh api licenses/gpl-3.0 --jq .body`.
  - `.version-bump.json` lists `plugins/orchagent/.claude-plugin/plugin.json:version`.
  - `bump-version.sh <ver>` updates that field and adds a heading to `CHANGELOG.md`.
- [ ] **Step 7.** Seed `~/.config/orchagent/private-terms` with the user's terms: name, email domain, `~/Dev` project names from `ls ~/Dev`, LAN address prefixes, the master session id prefix and host names. This file lives outside the repo.
- [ ] **Step 8.** Run `claude plugin validate ~/Dev/orchagent`. It should report valid.
- [ ] **Step 9.** Commit with `chore: scaffold orchagent marketplace repo`. Then run `gh repo create mpengellyCA/orchagent --private --source ~/Dev/orchagent --push`.

### Task 3: config.py, store.py

**Files:**
- Create: `lib/orchagent/config.py`, `lib/orchagent/store.py`, `templates/config.default.toml`
- Test: `tests/test_config.py`, `tests/test_store.py`. Tests add `plugins/orchagent/lib` to `sys.path` in `tests/__init__.py`.

**Interfaces:**
- Produces:
  - `config.load(path: Path | None = None) -> Config`. The path comes from `ORCH_CONFIG` or `~/.config/orchagent/config.toml`. A missing file raises `config.NotConfigured`.
  - `Config` is a frozen dataclass with these fields: `user_name: str`, `workspace_roots: list[Path]`, `state_dir: Path`, `policy_dir: Path`, `port: int`, `claude_bin: str`, `hold_seconds: int`, `interactive_hold_seconds: int`, `presence_seconds: int`, `master_stale_seconds: int`, `judge_model: str`, `push: bool`.
  - `Config.in_workspace(cwd: str) -> bool`.
  - `config.write_default(path, **overrides) -> Path`.
  - `store.locked(path: Path, default) -> ContextManager` and `store.read(path, default)`, ported from `orchlib.locked`.
  - `store.now() -> str` (UTC ISO).

- [ ] **Step 1.** Write the failing tests:
  - `test_defaults` writes a config with only `user_name = "alice"` and asserts `state_dir == ~/.local/share/orchagent`, `port == 7420`, `hold_seconds == 45`, `presence_seconds == 300`, `master_stale_seconds == 120`, `judge_model == "haiku"`, and `policy_dir == state_dir`.
  - `test_tilde_expansion`.
  - `test_missing_raises_not_configured`.
  - `test_malformed_raises_not_configured` (Review Focus 5).
  - `test_in_workspace`: `~/Projects/demo-app` is inside `~/Projects`; `~/Projectsx` is not.
  - `test_locked_concurrent_appends`: 20 processes each append once, and the final list has length 20.
- [ ] **Step 2.** Run `python3 -m unittest discover -s tests -v`. It should FAIL.
- [ ] **Step 3.** Implement both modules.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: config and locked store`.

### Task 4: sessions.py, mailbox.py, queue.py

**Files:**
- Create: `lib/orchagent/sessions.py`, `mailbox.py`, `queue.py`
- Test: `tests/test_sessions.py`, `tests/test_mailbox.py`, `tests/test_queue.py`

**Interfaces:**
- Consumes: `config.Config`, `store.locked`.
- Produces:
  - **sessions:**
    - `managed_entry(cfg, session_id) -> dict | None`, ported. It includes the desktop-id lookup through `~/.config/Claude/claude-code-sessions`.
    - `session_id_from_process() -> tuple[str | None, int | None]`, ported.
    - `live_update(cfg, session_id, **fields)`.
    - `live_get(cfg, session_id) -> dict`.
    - `register(cfg, session_id, name, cwd, kind) -> dict` (if an active entry with the same project+name exists under another session id — a resume — it is re-linked: `sessionId` updated, `previousIds` appended; test `test_register_relinks_on_resume`).
    - `unregister(cfg, session_id)`.
    - `master_heartbeat(cfg)`, which writes `state_dir/master.json["heartbeat"]`.
    - `master_alive(cfg, now: float | None = None) -> bool`. It is true when the heartbeat is younger than `master_stale_seconds`.
  - **mailbox:**
    - `post(cfg, session_id, text, sender="user", kind="message")`.
    - `take(cfg, session_id) -> list[dict]`.
    - `pending(cfg, session_id) -> list[dict]`.
    - `format(cfg, msgs, for_stop=False) -> str`. With `for_stop=True` the text starts `orchAgent mailbox (not an error):`. Each message is headed `[orchAgent] Message from {cfg.user_name} via orchAgent` or `[orchAgent] PAUSE & REPORT …`.
  - **queue:**
    - `fingerprint(tool: str, tool_input: dict) -> str`: sha1 of the tool plus a canonical JSON of the input, with the `description` key dropped and whitespace in string values collapsed.
    - `create(cfg, type: Literal["permission","question"], session_id, project, **fields) -> dict`. Ids are `p<n>` or `q<n>`, taken from a locked counter in `queue/.seq`.
    - `get(cfg, id) -> dict | None`.
    - `list(cfg, status: str | None = None) -> list[dict]`.
    - `decide(cfg, id, behavior: Literal["allow","deny"], scope: Literal["once","session"], by: str, reason: str) -> dict`. It raises `ValueError` if `by != "user"` and `scope == "session"`, or if `scope == "session"` and the item's category is floor.
    - `escalate(cfg, id, why: str) -> dict`.
    - `answer(cfg, id, text: str, by: str) -> dict`.
    - `mark_answered_in_session(cfg, session_id, prompt_text) -> list[str]`, which returns the ids it changed.
    - `find_decision(cfg, session_id, fp) -> dict | None`, which returns a decided permission with an unconsumed `once` grant or a `session` grant.
    - `consume(cfg, id)`.
  - Every `decide`, `answer` and `escalate` call appends one JSON line to `state_dir/events.log`, in the form `{"ts","type","id",...}`. `events.append(cfg, type, **fields)` is defined here in `queue.py` as `_log`, and Task 9 moves it to `events.py`.

- [ ] **Step 1.** Write the failing tests:
  - `test_fingerprint_ignores_description_and_whitespace` (Review Focus 2): `{"command":"npm  test","description":"a"}` and `{"command":"npm test","description":"b"}` give the same fingerprint.
  - `test_ids_unique_under_concurrency` (Review Focus 1): 10 processes each call `create`, which gives 10 distinct ids and 10 files.
  - `test_master_cannot_grant_session_scope`.
  - `test_once_consumed`: `find_decision` returns the decision once, and after `consume` it returns `None`.
  - `test_answered_in_session_marks_pending_questions_only`.
  - `test_format_for_stop_prefix`.
  - `test_master_alive_staleness`: a heartbeat 121 s old reads as dead, and one 30 s old reads as alive.
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Implement the three modules, porting from `<old-install>/orchlib.py`.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: sessions, mailbox and pending queue`.

### Task 5: policy.py, the default policy and delegations

**Files:**
- Create: `lib/orchagent/policy.py`, `templates/policy.default.toml`
- Test: `tests/test_policy.py`

**Interfaces:**
- Produces:
  - `Verdict(category: Literal["allow","floor","deny","judge"], rule: str)`. `rule` is the matching rule's `name`, for example `floor:push`.
  - `evaluate(cfg, project: str | None, tool: str, tool_input: dict, cwd: str, branch: str | None) -> Verdict`.
  - `segments(command: str) -> list[str]`: splits on `&&`, `||`, `;`, `|` and newlines, and unwraps `bash -c` and `sh -c` strings plus `sudo`, `env X=…` and `time` prefixes. Each segment is classified, and the most severe wins, in the order deny > floor > judge > allow.
  - Delegations (`policy_dir/delegations.json`) are a list of `{id, project, rule, allow_floor: [str], createdAt}`:
    - `add_delegation(cfg, project, rule, allow_floor=[]) -> dict`;
    - `list_delegations(cfg, project=None)`;
    - `revoke_delegation(cfg, id)`.
  - A delegation whose `allow_floor` contains the verdict's floor name turns `floor` into `allow`, with rule `delegated:<id>`. A delegation's free-text `rule` is for the master and judge only; `evaluate` ignores it.
- **Policy file format:**
  ```toml
  [[rule]]
  name = "floor:push"
  category = "floor"
  tool = "Bash"
  pattern = '\bgit\b.*\bpush\b'
  ```
  `pattern` is matched against each segment for Bash, and against `file_path` for Edit and Write. Optional `when_branch_default = true`. Rules are evaluated in file order within each category. The default is `judge`.
- **Default floor:** `push`, `deploy` (`kubectl|helm|terraform apply|fly deploy|wrangler deploy|rsync .* \S+:|scp .* \S+:|ssh `), `sudo`, `secrets` (reads of `~/.ssh/`, `*.pem`, `.env`, `secret-tool`, `pass `), `delete-outside` (`rm` with a target outside `cwd`'s git toplevel), `default-branch` (a `git commit|merge|rebase|reset` when `branch` is `main` or `master`), and `global-config` (Edit or Write under `~/.claude`, `~/.config/claude`, `~/.claude.json`).
- **Default allow:** test runners (`pytest|unittest|npm (run )?test|cargo test|go test|ctest|make test`), builds (`make|cmake --build|cargo build|npm run build|ninja`), `git status|diff|log|show|add|commit|branch|switch|checkout -b|worktree add|stash` on a non-default branch, dev-dependency installs (`npm i(nstall)? -D|pip install -e|uv add --dev`), and Read, Grep and Glob anywhere.

- [ ] **Step 1.** Write the failing table test `test_table`. Each case is `(command, branch, expected_rule)`:
  - `("git push origin feat", "feat", "floor:push")`
  - `("cd x && git push", "feat", "floor:push")`
  - `('bash -c "sudo pacman -U pkg"', "feat", "floor:sudo")`
  - `("git -C repo push", "feat", "floor:push")`
  - `("pytest -q", "feat", "allow:tests")`
  - `("git commit -m x", "feat", "allow:git-local")`
  - `("git commit -m x", "main", "floor:default-branch")`
  - `("rm -rf build", "feat", "judge")`, run inside a temp git repo
  - `("rm -rf /tmp/outside", "feat", "floor:delete-outside")`
  - `("cat ~/.ssh/id_ed25519", "feat", "floor:secrets")`
  - `("ssh host systemctl restart x", "feat", "floor:deploy")`
  - `("ls", "feat", "judge")`

  The last 4 rows cover Review Focus 4.
- [ ] **Step 2.** Write the remaining failing tests:
  - `test_edit_global_config_is_floor`: `Edit` with `file_path` `~/.claude/settings.json`.
  - `test_delegation_lifts_floor`: `add_delegation(cfg, "demo-app", "merge wip branches", allow_floor=["push"])`, after which `git push` in `demo-app` gives `allow`, `delegated:<id>`. Other projects still get floor.
  - `test_revoke`.
- [ ] **Step 3.** Run the tests. They should FAIL.
- [ ] **Step 4.** Implement the module. `delete-outside` resolves targets with `git -C cwd rev-parse --show-toplevel`, and uses `cwd` when that fails.
- [ ] **Step 5.** Run the tests. They should PASS.
- [ ] **Step 6.** Commit with `feat: policy classifier with hard floor and delegations`.

### Task 6: gate.py and judge.py (approach C)

**Files:**
- Create: `lib/orchagent/gate.py`, `lib/orchagent/judge.py`
- Test: `tests/test_gate.py`

**Interfaces:**
- Consumes: `policy.evaluate`, `queue.*`, `sessions.managed_entry`, `sessions.master_alive`, `sessions.live_get`, `mailbox.post`.
- Produces:
  - `permission_request(cfg, event: dict, *, clock=time.monotonic, sleep=time.sleep, judge=judge.run, interactive: bool) -> dict | None`. It returns the full hook output object, or `None` for "print nothing".
  - `pre_tool_use(cfg, event: dict) -> dict | None`.
  - `judge.run(cfg, item: dict, timeout: int = 40) -> Literal["allow"] | None`. It runs `cfg.claude_bin -p --model cfg.judge_model --permission-mode dontAsk --tools ""` with a prompt containing the policy summary, the project's delegations and the request. It returns `"allow"` only if stdout's last line is exactly `ALLOW`. It never runs on floor items.
- **Decision order** (spec §5.4), in `permission_request`:
  1. Unmanaged → `None`.
  2. `find_decision` hit → return it and `consume` it if it's `once`. A `session` grant also sets `updatedPermissions`: `[{"type":"addRules","rules":[{"toolName":tool,"ruleContent":<exact command or path>}],"behavior":"allow","destination":"session"}]`.
  3. Get the verdict. `deny` → a deny output with the rule in the message. `allow` → allow, logged with `by:"policy"`.
  4. Presence: if the live `lastPromptAt` is younger than `presence_seconds` and the category is `judge`, return `None` so the human sees the normal prompt. Record `live.needs`.
  5. Create a queue item with the category and rule.
  6. Hold. The hold length is `interactive_hold_seconds` if `interactive`, else `hold_seconds`. Poll every 0.5 s for a decision. Break early if `master_alive` turns false (Review Focus 3).
  7. Undecided and the master is dead → if the category is judge, run `judge.run`; `"allow"` means allow with `by:"judge"`. Otherwise return `None`, the fallthrough, and leave the item `pending` with `note:"fell through to prompt"`.
  8. Undecided and the master is alive → deny, `interrupt:false`, with this message, copied verbatim from spec §5.4: "orchAgent is reviewing this as request {id} ({rule}). Don't wait. Carry on with other work or try an alternative approach. You'll get an `[orchAgent]` message when it's decided; then retry the same call."
- `interactive` is true when `event` lacks the background marker. The env var `CLAUDE_CODE_ENTRYPOINT` or the live state `kind` decides it: a registry `kind == "background"` means not interactive.
- `pre_tool_use`, for managed sessions only:
  - If the verdict is `floor` and there is no `find_decision` hit, create the item if no pending item has the same fingerprint, then escalate it with reason `"floor: <rule>"`.
  - Return `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":<the same queued message>}}`.
  - Otherwise return `None`.
  - Floor items are never held: they need the user, so they queue at once.

- [ ] **Step 1.** Write the failing tests, using a fake clock and sleep, a temp `state_dir` and a registered managed session:
  - `test_unmanaged_returns_none`
  - `test_policy_allow_immediate`
  - `test_decision_within_hold_allows`: a fake sleep that calls `queue.decide(... "allow","once","master",…)` on its 3rd tick.
  - `test_hold_expiry_master_alive_denies_with_queued_message`: the output's `decision.message` contains the item id and "Don't wait".
  - `test_master_dies_mid_hold_runs_judge_then_falls_through`: the judge returns None, so the result is `None` and the item note reads "fell through to prompt".
  - `test_retry_after_approval_passes_and_consumes`
  - `test_presence_window_returns_none_for_judge_but_not_floor`
  - `test_pre_tool_use_floor_denied_and_escalated`
  - `test_pre_tool_use_floor_with_user_decision_passes`
  - `test_session_grant_emits_exact_rule`
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Implement `gate.py` and `judge.py`.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: permission gate (short hold, then queue) and offline judge`.

### Task 7: hook router and hooks.json

**Files:**
- Create: `plugins/orchagent/scripts/hook.py`, `plugins/orchagent/hooks/hooks.json`
- Test: `tests/test_hook.py` (runs the script as a subprocess with JSON on stdin and `ORCH_CONFIG` pointing at a temp config)

**Interfaces:**
- Consumes: everything above.
- `hook.py <Event>` handles these events:
  - **SessionStart**: live idle. If the session is managed, inject the protocol text from `skills/managed-session/protocol.md`, with `{user_name}` filled in, plus any pending mail.
  - **UserPromptSubmit**: live busy plus `lastPromptAt`. `queue.mark_answered_in_session`. If managed, inject the mail.
  - **PreToolUse**: live tool, then `gate.pre_tool_use`.
  - **PermissionRequest**: `gate.permission_request`.
  - **PostToolUse** with matcher `AskUserQuestion`: create a `question` item with status `answered_in_session`, taking the question and the chosen answer from `tool_response`.
  - **Notification**: `needs_input` only when `notification_type == "permission_prompt"`. An `idle_prompt` sets the state to idle.
  - **Stop**: if managed and there is mail, `{"decision":"block","reason": mailbox.format(..., for_stop=True)}`. Otherwise idle.
  - **SessionEnd**: ended.
- Any exception is written to `state_dir/hook-errors.log` and the hook exits 0 with no output. A `NotConfigured` error exits silently (Review Focus 5).
- `hooks.json`: the same events as today, plus `PermissionRequest` (timeout 90) and `PostToolUse` with matcher `AskUserQuestion` (timeout 5). All of them run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/hook.py" <Event>`.

- [ ] **Step 1.** Write the failing tests:
  - `test_no_config_silent_exit0`
  - `test_unmanaged_permission_request_prints_nothing`
  - `test_idle_notification_not_needs_input`
  - `test_stop_with_mail_blocks_with_prefix`
  - `test_user_prompt_marks_answered_in_session`
  - `test_session_start_injects_protocol_with_user_name`
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Implement the router and `hooks.json`. Write `skills/managed-session/protocol.md`, the condensed protocol from spec §5.6 of about 15 lines, which the hook injects.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: hook router with gate, presence and question mirroring`.

### Task 8: `orch` CLI, the child and master commands

**Files:**
- Create: `plugins/orchagent/bin/orch` (executable) and `lib/orchagent/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces subcommands. Each one finds the session with `session_id_from_process`; tests override it with `ORCH_SESSION_ID`.
  - **Child:**
    - `status|waiting|blocked|done <text>`
    - `report -`, which reads stdin
    - `ask <q> [--options "A|B"] [--recommend A] [--meanwhile T] [--urgent]`, which prints `orchAgent: question q17 queued. Keep working; the answer arrives as an [orchAgent] message.`
    - `join [name]`, which also prints a title hint, `<project>: <name>`
    - `leave`
    - `whoami`
  - **Master:**
    - `decide <id> allow|deny|escalate [--scope once|session] [--by master|user] <reason>`. On allow or deny it posts the mailbox message `[orchAgent] {id} approved ({scope}): retry it` or `{id} denied: {reason}`, and a desktop child also gets a relay request queued.
    - `answer <id> <text> [--by …]`, which posts the mailbox message `[orchAgent] Answer to {id}: {text}`.
    - `delegate <project> <rule> [--allow-floor cat,…]`, `delegate --list [project]`, `delegate --revoke <id>`.
    - `pending`, a compact table of open queue items.
    - `snapshot`, compact JSON: for each active managed session, `{name, project, state, lastReport, pending:[ids], branch, ahead, dirty, idleFor}`. `branch`, `ahead` and `dirty` come from `git -C cwd`, with a 2 s timeout each.
  - **Setup:** `setup [--user-name N] [--workspace DIR]… [--state-dir DIR] [--policy-dir DIR]` writes the config and copies `policy.default.toml` to `policy_dir/policy.toml` if it isn't there already.
  - When the config is missing, every subcommand except `setup` exits 2 with `orchAgent isn't set up on this machine: run \`orch setup\``.
  - `bin/orch` adds `Path(__file__).resolve().parent.parent / "lib"` to `sys.path`, then calls `orchagent.cli.main()`.

- [ ] **Step 1.** Write the failing tests:
  - `test_ask_creates_question_and_returns_immediately`
  - `test_decide_allow_posts_mail`
  - `test_decide_session_by_master_rejected`: exit 1 with the ValueError text.
  - `test_delegate_roundtrip`
  - `test_snapshot_shape`
  - `test_missing_config_message`
  - `test_setup_writes_config_and_policy`
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Implement the CLI.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: orch CLI (ask, decide, delegate, snapshot, setup)`.

### Task 9: `orch watch` event stream and the monitor

**Files:**
- Create: `lib/orchagent/events.py` and `plugins/orchagent/monitors/monitors.json`
- Modify: `lib/orchagent/queue.py` (replace `_log` with `events.append`) and `cli.py` (add `watch`)
- Test: `tests/test_events.py`

**Interfaces:**
- Produces:
  - `events.append(cfg, type, **fields)`.
  - `events.Watcher(cfg, clock=time.time)`, with `.poll() -> list[str]` returning the lines to print.
  - `orch watch` loops `poll()` every 2 s, calls `sessions.master_heartbeat` on every loop, and prints with `flush=True`. Before it starts, it takes a non-blocking `fcntl` lock on `state_dir/.watch.lock`. If the lock is busy it prints `WATCH_BUSY` and exits 0.
- **Lines.** Each line starts with its type, then the id or session name, then a ≤160-character summary. The types:
  - `APPROVAL p42 demo-app Bash: git push … (floor:push)` for new permission items;
  - `ASK q17 demo-app: <question> [recommend A]`;
  - `BLOCKED`, `DONE` and `NEEDS_INPUT` from live-state changes (`NEEDS_INPUT` only for permission prompts);
  - `ANSWERED_IN_SESSION q17`;
  - `INBOX <id>` and `DELIVER <id>`, ported from `relay.py watch`;
  - `DIGEST` every 600 s, with one line per session that had `status`, `waiting` or turn-end changes since the last digest. Nothing is printed if there were none.
- **Dedupe.** A given `(session, report ts)` or `(item id, status)` is announced once. A turn-end in the same turn as an `orch` report is suppressed. State lives in memory, and a restart re-announces only items still pending.
- `monitors.json`: `[{"name":"orch-events","command":"\"${CLAUDE_PLUGIN_ROOT}/bin/orch\" watch","description":"orchAgent events: approvals, questions, blocked/done, inbox, relay, digests","when":"on-skill-invoke:orchagent:master"}]`.

- [ ] **Step 1.** Write the failing tests, using a fake clock:
  - `test_approval_line_once`
  - `test_turn_end_suppressed_when_orch_report_same_turn`
  - `test_digest_every_600s_and_silent_when_empty`
  - `test_idle_notification_not_reported`
  - `test_second_watch_prints_busy`
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Implement `events.py` and the `watch` subcommand.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: orch watch event stream with dedupe and digests`.

### Task 10: port the relay and the launcher

**Files:**
- Create: `lib/orchagent/relay.py` and `lib/orchagent/launcher.py`, ported from `<old-install>/relay.py` and `launcher.py`
- Modify: `cli.py`, adding `relay show|mark|inbox|reply` and `launch <project> <task> [--name] [--permission] [--model]`
- Test: `tests/test_relay.py`

**Interfaces:**
- Behaviour is the same as today. Differences:
  - Paths come from `cfg`.
  - the hard-coded user name becomes `cfg.user_name`.
  - Project directories are resolved against `cfg.workspace_roots`: the first root that contains the project wins.
  - `LAUNCH_PREAMBLE` points at `orch` on PATH, not an absolute path.
  - `launch` checks folder trust before starting (`~/.claude.json` `projects[<dir>].hasTrustDialogAccepted`). If the folder isn't trusted, it exits 3 with `Folder not trusted yet: open it once in Claude Code (or the desktop app) and accept the trust prompt, then retry.`
  - `relay watch` is removed. `orch watch` replaces it.
  - `cli.apply_decision` and `cli.apply_answer` also wake an idle background child: if the registry `kind == "background"` and the live state is idle, call `launcher.message(key, text)` instead of only posting to the mailbox. Test: `test_decide_wakes_idle_background_child`, with launcher stubbed.

- [ ] **Step 1.** Write the failing tests:
  - `test_show_prints_exact_message`
  - `test_mark_delivered`
  - `test_launch_untrusted_folder_exit3`, which stubs `~/.claude.json` through `HOME`
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Port the code.
- [ ] **Step 4.** Run the tests. They should PASS.
- [ ] **Step 5.** Commit with `feat: port desktop relay and launcher onto config`.

### Task 11: skills

**Files:**
- Create: `skills/managed-session/SKILL.md` (protocol.md already exists from Task 7)
- Create: `skills/join/SKILL.md`, `skills/master/SKILL.md`, `skills/delegate/SKILL.md`, `skills/setup/SKILL.md`
- Create: `skills/master/references/judging.md`
- Test: `tests/test_skills.py`

**Content decisions:**
- **managed-session**, from spec §5.6:
  - Use `orch ask` instead of AskUserQuestion or a question at the end of the turn.
  - After a "queued as pXX" denial or an `ask`, keep working, with a list of concrete alternatives: the next plan task, another approach, preparing both options, writing tests. End the turn only when nothing useful remains.
  - The report verbs: `status`, `waiting`, `blocked`, `done` (per milestone), `report -`.
  - Never SendMessage the master for reports.
  - Before `done`, if `superpowers:verification-before-completion` is available, use it.
  - A red-flag table, with these rows:
    - "I'll just ask the user directly", answered by: `orch ask`; the master may already know.
    - "I'll wait for the approval", answered by: do other work.
    - "This status is too small to report", answered by: report `waiting` and keep going.
- **master**:
  - Startup: claim the master role with `orch setup` if needed, then `orch snapshot`. The monitor starts automatically, so the old re-arm duty is gone.
  - Per event type:
    - `APPROVAL`: apply the delegations, then judge, then `orch decide`. Judging is like auto mode: is it reversible, is it local, is it within the task brief, would the user want it. Floor items without a delegation are escalated.
    - `ASK`: answer from what you know, quoting the source, or escalate.
    - `ANSWERED_IN_SESSION`: don't relay it.
    - `DIGEST`: fold it into the briefing silently.
  - Escalation: run `orch decide <id> escalate`, then push one notification (batched: at most one every 2 minutes unless urgent), with the item id, the project and a one-line question. Add it to the briefing's attention list.
  - When the user says "decide X for project Y", run `orch delegate`.
  - Relay duty for `DELIVER`: unchanged, "deliver exactly as printed".
  - Token hygiene: use `orch snapshot` instead of `list_sessions` or `list_events`; open `list_events` for a single session only when needed.
  - A red-flag table, with these rows:
    - "It's probably fine to approve this push", answered by: floor items need a delegation.
    - "I'll paraphrase the user's message", answered by: forward it verbatim.
    - "I'll re-arm the watcher", answered by: the monitor is persistent.
  - `references/judging.md` holds worked examples drawn from the transcript findings, with private details removed.
- **delegate**: record, list and revoke delegations. Always echo the stored rule back to the user.
- **setup**: first run on a new machine:
  1. ask for the user's name and workspace roots;
  2. run `orch setup`;
  3. explain `policy_dir` syncing;
  4. optionally run `orch service install`;
  5. suggest `/orchagent:master` in the session that will be the master.
- **join**: as today, using the `orch` commands, plus the title hint.
- Every description starts with "Use when". There are no workflow summaries.

- [ ] **Step 1.** Write the failing tests:
  - `test_skill_sizes_under_20000_bytes`.
  - `test_descriptions_start_with_use_when`.
  - `test_no_absolute_home_paths`: no `/home/` and no `<old-install>` in the skills.
- [ ] **Step 2.** Run the tests. They should FAIL until the skills exist.
- [ ] **Step 3.** Write the skills.
- [ ] **Step 4.** Run the tests. They should PASS. Then run `claude plugin validate .`.
- [ ] **Step 5.** Commit with `feat: managed-session, master, delegate, setup and join skills`.

### Task 12: dashboard, Pending tab and service install

**Files:**
- Create: `server/server.py`, `server/scanner.py`, `server/dispatcher.py` and `server/web/*`, copied from `<old-install>`
- Create: `templates/systemd/orchagent.service` and `templates/systemd/orchagent-dispatcher.service`
- Modify: `cli.py` (add `service install|uninstall|status`)
- Test: `tests/test_server_queue_api.py`

**Interfaces:**
- The server and scanner read `config.load()`. Every path comes from `cfg.state_dir`, the workspaces from `cfg.workspace_roots`, the port from `cfg.port`. the hard-coded user name becomes `cfg.user_name`, the old personal sender id becomes `"user"`, and old values are still accepted on read.
- New APIs:
  - `GET /api/queue?status=` returns the list of items.
  - `POST /api/queue/<id>/decide` with `{"behavior","scope","reason"}`, where `by` is always `"user"`.
  - `POST /api/queue/<id>/answer` with `{"text"}`.
  - `GET /api/delegations` and `POST /api/delegations/<id>/revoke`.
  - Each one calls the same library functions as `orch decide` and `orch answer`, mailbox posting included. Factor that out as `cli.apply_decision(cfg, id, behavior, scope, by, reason)` and `cli.apply_answer(cfg, id, text, by)`.
- Web UI:
  - A **Pending** tab with a count badge in the nav. Each card shows the project, the session, the tool or question, the rule or category, and how long it has been waiting. Buttons: Approve once, Approve for session (hidden for floor items), Deny…, and Answer….
  - A **Delegations** section on the Pending tab, each with a Revoke button.
- `orch service install` writes `~/.config/systemd/user/orchagent.service` and `orchagent-dispatcher.service`, with `ExecStart=/usr/bin/python3 <plugin root>/server/server.py` and `Environment=ORCH_CONFIG=<path>`. It then runs `systemctl --user daemon-reload` and `enable --now`. Because `CLAUDE_PLUGIN_ROOT` changes on update, the unit points at a stable symlink, `state_dir/current`, which `orch service install` and the SessionStart hook keep pointing at the plugin root that is running.

- [ ] **Step 1.** Write the failing tests:
  - `test_decide_endpoint_by_user_allows_session_scope`
  - `test_decide_endpoint_floor_session_scope_rejected_400`
  - `test_answer_endpoint_posts_mail`

  Start the server on port 0 in a thread against a temp config.
- [ ] **Step 2.** Run the tests. They should FAIL.
- [ ] **Step 3.** Port the server, add the endpoints and the UI, then write the service templates and the subcommand.
- [ ] **Step 4.** Run the tests. They should PASS. Then use the browser to check that the Pending tab renders a fake item and that Approve once updates it.
- [ ] **Step 5.** Commit with `feat: dashboard Pending tab, delegations and systemd service install`.

### Task 13: end-to-end gate test with a real `claude -p` child

**Files:**
- Create: `tests/e2e/test_gate_e2e.py`. It is skipped unless `ORCH_E2E=1`.

- [ ] **Step 1.** Write the test.
  - In a temp HOME-like layout: a temp config, a temp git repo registered as managed, and the plugin loaded with `claude -p --plugin-dir plugins/orchagent --permission-mode default`.
  - Ask the child to run `touch e2e-marker`, which classifies as `judge`.
  - Three cases:
    - (a) A fake master thread writes heartbeats and runs `decide allow` after 3 s. Expect the marker file to exist.
    - (b) The fake master keeps the heartbeat alive and never decides, with `hold_seconds = 5`. Expect no marker, and the child's output to contain "Don't wait".
    - (c) No heartbeat, and a judge stub via `claude_bin` pointing at a script that prints `NOPE`. Expect a fallthrough, which `-p` turns into a denial, so no marker.
- [ ] **Step 2.** Run `ORCH_E2E=1 python3 -m unittest tests.e2e.test_gate_e2e -v`. All three cases should PASS.
- [ ] **Step 3.** Commit with `test: end-to-end gate scenarios`.

### Task 14: migrate the home machine, README, release

This task touches the live system, so the user gives the go-ahead at Step 1.

**Files:**
- Modify: `README.md`, covering install, setup, the concepts (master and project sessions, gate, ask, delegations), the security model (the floor, once and session scopes), and troubleshooting.
- Modify: `<old-install>/CLAUDE.md`, a slimmed version that points at the plugin's skills.

- [ ] **Step 1.** Ask the user to confirm the switch-over window, because the master and the children will be restarted.
- [ ] **Step 2.** Run `claude plugin marketplace add ~/Dev/orchagent`, then `claude plugin install orchagent@orchagent`, then `claude plugin disable orchagent@orchagent-local`.
- [ ] **Step 3.** Run `orch setup --user-name <name> --workspace ~/Dev --state-dir <old-install>/data`, then `orch service install`. `systemctl --user status orchagent orchagent-dispatcher` should show both active, and `curl -s 127.0.0.1:7420/api/queue` should return `[]`.
- [ ] **Step 4.** In the master session, run `/orchagent:master`. `orch watch` should be running as a monitor, and `orch snapshot` should list the existing managed sessions.
- [ ] **Step 5.** Smoke test. In a managed scratch child, a `judge` command gets approved by the master within the hold. `git push` is denied with "queued", a push reaches the user's phone, approving it on the dashboard sends a message to the child, and the retry passes.
- [ ] **Step 6.** Run the whole suite with `python3 -m unittest discover -s tests -v` and the privacy check with `python3 scripts/privacy_check.py`. Both should be clean. Then run `bump-version.sh 0.2.0`, commit, `git push`, and tag `v0.2.0`.
- [ ] **Step 7.** After a day with no regressions, and with the user's OK, delete the old code in `<old-install>` (`*.py`, `plugins/`, `bin/`), keeping `data/`, `CLAUDE.md` and `prompts/`.
