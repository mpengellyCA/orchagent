# tmux Sessions and Kitty Tabs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Managed sessions run in tmux, and one that needs the user opens a Kitty tab with the request on screen.

**Architecture:** A new registry kind, `tmux`, sits beside `background`. Small modules cover tmux commands, session
life cycle, Kitty and the request screen; the `orch watchd` producer decides when the user is needed. The gate
holds `judge` calls in PreToolUse for `tmux` sessions. `claude --bg` stays as the fallback.

**Tech Stack:** Python ≥ 3.11 standard library, tmux, Kitty remote control, `notify-send`, systemd user units.

**Spec:** `docs/specs/2026-12-22-tmux-kitty-sessions-design.md`

## Global Constraints

- Standard library only; tests use `unittest` and `tests.helpers.TempConfig`, never the real config or state.
- Work on a new branch `feat/0.3.0-tmux-sessions`, from `feat/0.2.8-quieter-gate`. No pushing.
- tmux server: `tmux -L orchagent`. Tests use `ORCH_TMUX_SOCKET=orchtest-<pid>` and kill only that server.
- The line typed into a session is exactly `[orchAgent] You have a message.`
- Hold threshold for an undecided floor item: 60 s. Close after done and idle: 2 h. Request screen ignores keys: 1 s.
- Tabs open with `--keep-focus`. Nothing is typed into a session with a client attached, except right after the
  user answers on its request screen, or with `--interrupt`.
- No personal names or paths in tracked files (`python3 scripts/privacy_check.py` must pass).
- `background`, `desktop` and `joined` sessions behave as before, apart from the Remote Control and push defaults.
- Commits end with the attribution line the session's instructions give.

## Review Focus

1. **A dialog is open in the pane** (permission prompt, question): typing a line and Enter would pick "Yes". Expected:
   nothing is typed; mail waits. → Task 2
2. **A half-typed draft was left in the box and the tab closed.** Expected: it isn't appended to or sent. → Task 2
3. **The user pressed Esc in the tab.** No Stop hook fires, so live state stays `busy`. Expected: mail still arrives. → Task 3
4. **A command holds terminal escapes, or is longer than the popup.** Expected: escapes are shown as text, and approval
   is only possible once the last page was shown. → Task 6
5. **The request was decided elsewhere while its screen was open.** Expected: the screen says so and changes nothing. → Task 6

## Files

| File (under `plugins/orchagent/`) | Responsibility |
|---|---|
| `lib/orchagent/tmuxctl.py` (new) | Run tmux commands; read a pane's state |
| `lib/orchagent/tmux_sessions.py` (new) | Launch, deliver, reopen, stop, close idle |
| `lib/orchagent/kitty.py` (new) | Record the socket; open a tab |
| `lib/orchagent/request_screen.py` (new) | The approval/question screen |
| `lib/orchagent/attention.py` (new) | When the user is needed; tab, notification, status bar |
| `templates/tmux.conf` (new) | Options for the orchAgent tmux server |
| `config.py`, `sessions.py`, `launcher.py`, `gate.py`, `events.py`, `cli.py`, `service.py` | Changes named per task |
| `scripts/hook.py`, `hooks/hooks.json`, `server/server.py`, `server/web/app.js`, `templates/policy.default.toml` | Changes named per task |

---

### Task 1: Config

**Files:** Modify `lib/orchagent/config.py`, `templates/config.default.toml`. Test: `tests/test_config.py`.

**Produces:** `Config.open_tabs: str = "auto"`, `Config.remote_control: bool = False`, `Config.push: bool = False`.
`write_default` accepts all three.

- [ ] **Step 1: Failing tests**
  - `test_terminal_defaults`: a config with only `user_name` gives `open_tabs == "auto"`, `remote_control is False`, `push is False`.
  - `test_terminal_values`: `remote_control = true` at top level and `[terminal]\nopen_tabs = "off"` load as `True` and `"off"`.
  - `test_bad_open_tabs`: `open_tabs = "maybe"` raises `NotConfigured`.
  - `test_write_default_round_trip`: `write_default(p, open_tabs="off", remote_control=True)` then `load(p)` keeps both.
- [ ] **Step 2:** `python3 -m unittest tests.test_config` → the new tests FAIL.
- [ ] **Step 3: Implement.** `remote_control` joins `TOP`; add `TERMINAL = ("open_tabs",)` and a `[terminal]` section. An
  existing config that sets `push = true` keeps it.
- [ ] **Step 4:** Same command → PASS.
- [ ] **Step 5: Commit** `config: terminal tabs, remote_control, push off by default`

### Task 2: tmux commands and pane state

**Files:** Create `lib/orchagent/tmuxctl.py`, `templates/tmux.conf`. Test: `tests/test_tmuxctl.py` (skipped without tmux).

**Produces:**
```python
LINE = "[orchAgent] You have a message."
def available() -> bool                      # tmux on PATH
def tmux(*args, timeout=10) -> tuple[int, str]   # tmux -L $ORCH_TMUX_SOCKET|orchagent …
def new_session(name: str, cwd: str, argv: list[str], env: dict[str, str]) -> None  # RuntimeError on failure
def exists(name: str) -> bool
def attached(name: str) -> bool
def pane_text(name: str) -> str
def ready_for_input(name: str) -> bool       # an empty Claude Code prompt box
def busy_on_screen(name: str) -> bool        # "esc to interrupt" is showing
def type_line(name: str, text: str) -> None  # send-keys -l, 1 s, Enter
def escape(name: str) -> None
def kill(name: str) -> None
def set_status(name: str, text: str) -> None # the session's status-right
```

- [ ] **Step 1: Failing tests**, against a real tmux server on the test socket, with small Python scripts drawing the panes:
  - `test_new_session_runs_argv`: argv containing spaces, quotes and `$HOME` reaches the process unchanged.
  - `test_ready_on_empty_prompt`: a line `❯ ` with the cursor in column 2 → `True`.
  - `test_ready_ignores_placeholder`: `❯ Try "create…"` with the cursor in column 2 → `True`.
  - `test_not_ready_with_draft`: `❯ fix the` with the cursor in column 9 → `False`.
  - `test_not_ready_with_dialog`: ` ❯ 1. Yes` (leading space) → `False`.
  - `test_type_line_exact`: a reader script receives `LINE` exactly.
  - `test_attached`: `False` with no client; `True` with one started on a pty.
  - `test_exists_is_exact`: with only `orch-ab` running, `exists("orch-a")` is `False`.
- [ ] **Step 2:** `python3 -m unittest tests.test_tmuxctl` → FAIL (no module).
- [ ] **Step 3: Implement.** Target sessions as `=name` (`=name:` for panes) so prefixes don't match. `ready_for_input` needs both: the
  cursor's row starts with `❯` in column 0, and `cursor_x == 2`. Anything else is not ready. The first `new_session` on a server is
  wrapped in `systemd-run --user --scope --quiet` when that exists, and uses `-f templates/tmux.conf`. The conf sets: mouse
  on, focus-events on, extended-keys on, `history-limit 50000`, RGB for `xterm-kitty`, and
  `bind -n F8 display-popup -E -w 90% -h 70% "<orch> request"`, where `<orch>` comes from an environment variable set at
  server start.
- [ ] **Step 4:** Same command → PASS.
- [ ] **Step 5: Commit** `tmux: session commands and prompt-box detection`

### Task 3: Launching and messaging tmux sessions

**Files:** Create `lib/orchagent/tmux_sessions.py`. Modify `launcher.py` (`launch_bg`, `message`, `stop`, `overview`), `cli.py`
(`notify_child`, `cmd_send`, `cmd_launch`, new `_exec`), `sessions.py`, `server/server.py`, `server/web/app.js`, and the PATH in
`templates/systemd/orchagent.service`. Test: `tests/test_tmux_sessions.py`.

**Consumes:** Tasks 1 and 2; `launcher.resume_dir`, `launcher.ensure_trusted`, `launcher._wake_lock`, `mailbox.*`.

**Produces:**
```python
# launcher
def launch(cfg, project, prompt, name=None, permission=DEFAULT_PERMISSION, model=None, rc=None) -> dict
    # tmux when tmuxctl.available(), else launch_bg; rc None → cfg.remote_control
# tmux_sessions
def launch(cfg, project, prompt, name, permission, model, rc) -> dict   # the registry entry
def deliver(cfg, key, interrupt=False, answered=False) -> dict          # {"delivery": str}; mail is already in the mailbox
def reopen(cfg, key, with_line: bool) -> bool
def flush(cfg) -> None          # called by the watcher: deliver waiting mail where now possible
def close_idle(cfg, now: float) -> list[str]   # keys closed
# sessions
def unattended(entry) -> bool   # kind in ("background", "tmux")
```
Registry entry: as `launch_bg`'s, with `kind: "tmux"`, `tmux: "orch-<project slug>-<key[:4]>"`, and `sessionId` set to a new UUID
before the process starts (no `launchingAt`).

- [ ] **Step 1: Failing launch tests** (`tmuxctl` mocked):
  - `test_launch_registers_known_id`: the entry's `sessionId` equals the `--session-id` in the argv; `kind == "tmux"`.
  - `test_launch_long_prompt`: a 100,000-character prompt is passed whole. tmux limits a command's size, so tmux runs
    `orch _exec <key>`, which reads argv from `<state_dir>/launch/<key>.json` (mode 0600), deletes it and execs Claude.
  - `test_exec_cleans_env`: `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `TMUX`, `TMUX_PANE` and `KITTY_LISTEN_ON` are unset.
  - `test_launch_failure_forgets_entry`; `test_untrusted_folder_raises_not_trusted`; `test_falls_back_to_bg_without_tmux`.
  - `test_rc_off_by_default`: no `--remote-control` unless `cfg.remote_control` or `rc=True`.
- [ ] **Step 2: Failing delivery tests:**

| Test | State | Expected |
|---|---|---|
| `test_busy_queues` | live busy | nothing typed; mail stays pending |
| `test_idle_types_line` | idle, detached, ready | `type_line(name, LINE)` once; mail left for the hook |
| `test_attached_holds` | idle, attached | nothing typed; status `1 message waiting` |
| `test_answered_types_while_attached` | attached, ready, `answered=True` | line typed |
| `test_not_ready_holds` | detached, not ready | nothing typed, `answered` or not |
| `test_interrupt` | busy, attached | Escape, then the line once ready (5 s limit), else left queued |
| `test_gone_reopens` | tmux session missing | `claude --resume <id>` from `resume_dir`, with `LINE` as its prompt |
| `test_gone_without_transcript` | `resume_dir` returns None | mail stays pending; nothing started |
| `test_flush_after_detach` | mail held, client gone | next `flush` types the line |
| `test_flush_after_user_escape` | live busy, last hook activity > 60 s ago, ready, not `busy_on_screen` | `flush` types the line |
| `test_flush_leaves_busy_alone` | the same, but `busy_on_screen` | nothing typed |

- [ ] **Step 3: Failing life-cycle tests:**
  - `test_close_idle`: closed when the last report is `done`, idle ≥ 7200 s, detached, and no mail or open items. Each condition unmet
    keeps it open. The entry stays `active`, so a later message reopens it.
  - `test_stop_kills_tmux_session`: `launcher.stop` calls `tmuxctl.kill` and sets `status: "stopped"`.
- [ ] **Step 4:** `python3 -m unittest tests.test_tmux_sessions` → FAIL.
- [ ] **Step 5: Implement.** `launcher.message` routes `tmux` entries to `deliver`; `notify_child` sends every notice for them
  through `launcher.message`. `orch launch` gains `--rc`; the dashboard's `/api/launch` uses `launcher.launch` with `b.get("rc")`. In
  `app.js`, `tmux` cards are labelled `tmux`, get the Stop button, and show `orch attach <key>`. With Remote Control on, the link
  is read from the pane (best effort).
- [ ] **Step 6:** Same command → PASS; then `python3 -m unittest discover -s tests` → OK.
- [ ] **Step 7: Commit** `launcher: managed sessions run in tmux; messages are typed, not resumed`

### Task 4: Decide before the prompt

**Files:** Modify `lib/orchagent/gate.py`, `scripts/hook.py`, `hooks/hooks.json`. Test: `tests/test_early_gate.py`.

**Consumes:** `sessions.unattended`. **Produces:** `gate.EARLY_TOOLS`; `pre_tool_use` holds `judge` calls for `tmux` entries.

- [ ] **Step 1: Failing tests** (`kind: "tmux"` unless said; clock and sleep injected as in `tests/test_gate.py`):
  - `test_master_allows_during_hold`: PreToolUse returns `permissionDecision: "allow"`; the item is consumed.
  - `test_master_denies_during_hold`: `"deny"`, with the reason in it.
  - `test_undecided_is_queued`: after the hold, `"deny"` with the queued message; the item stays `pending`.
  - `test_retry_uses_once_grant`: after a late approval the same call is allowed once, and the next one is a new request.
  - `test_master_offline_never_prompts`: with the judge saying no, `"deny"`; the item stays open (not `prompted`).
  - `test_policy_allow_is_silent`: a policy-allowed command returns `None`.
  - `test_other_tools_pass`: `TaskCreate` with a `judge` verdict returns `None` and creates no item.
  - `test_auto_mode_passes`: `permission_mode: "auto"` returns `None`.
  - `test_present_user_gets_prompt`: a human prompt within `presence_seconds` returns `None`.
  - `test_background_unchanged`: a `background` entry with a `judge` verdict returns `None` from PreToolUse.
  - `test_hook_failure_denies`: when the gate raises, `hook.py` answers `deny`, not `ask`, for `tmux`.
- [ ] **Step 2:** `python3 -m unittest tests.test_early_gate` → FAIL.
- [ ] **Step 3: Implement.** `EARLY_TOOLS = ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch")` plus names
  starting `mcp__`; other tools rarely prompt, so they keep the PermissionRequest path. Hold only when `permission_mode` is
  `acceptEdits`, `default` or `manual`. Reuse `_hold`, with a flag that replaces each "mark prompted, return None" by a queued
  deny. Replace `kind == "background"` in `gate.is_interactive` and `hook.py` with `sessions.unattended`. PreToolUse's timeout in
  `hooks.json` becomes 90; its 8 s watchdog still covers policy evaluation and is re-armed to 85 s only when a hold starts.
- [ ] **Step 4:** `python3 -m unittest tests.test_early_gate tests.test_gate tests.test_hook tests.test_quiet_gate` → PASS.
- [ ] **Step 5: Commit** `gate: tmux sessions are decided before Claude Code prompts`

### Task 5: Sessions can't answer themselves

**Files:** Modify `templates/policy.default.toml`. Test: `tests/test_policy.py`.

- [ ] **Step 1: Failing table test** `test_terminal_control_is_floor`. These give `floor:orch-control`: `tmux -L orchagent send-keys -t x a Enter`,
  `tmux -Lorchagent ls`, `tmux -S /tmp/tmux-1000/orchagent ls`, `env tmux -L orchagent ls`, `timeout 5 tmux -L orchagent ls`,
  `kitty @ ls`, `kitty @ --to unix:@k send-text a`, `kitten @ ls`, `orch attach x`, `orch request`, `orch _exec x`. These don't match
  it: `tmux -V`, `tmux -L other ls`, `grep -r "kitty @" docs`.
- [ ] **Step 2:** `python3 -m unittest tests.test_policy` → FAIL.
- [ ] **Step 3: Implement** as one more `floor:orch-control` rule for Bash. `-S` counts for any socket. Extend the existing `orch` pattern only
  if `_exec` isn't covered by it.
- [ ] **Step 4:** `python3 -m unittest tests.test_policy tests.test_quiet_gate` → PASS.
- [ ] **Step 5: Commit** `policy: tmux and kitty control of orchAgent sessions is floor`

### Task 6: The request screen and `orch attach`

**Files:** Create `lib/orchagent/request_screen.py`. Modify `cli.py` (`attach`, `request`). Test: `tests/test_request_screen.py`.

**Consumes:** `cli.apply_decision`, `cli.apply_answer`, `tmux_sessions.reopen`, `tmux_sessions.deliver(answered=True)`.

**Produces:**
```python
def items_for(cfg, entry) -> list[dict]   # open items for the session's lineage, oldest first
def clean(text: str) -> str               # control characters shown as visible text, e.g. \x1b
def pages(item, width: int, height: int) -> list[str]
def run(cfg, entry, term) -> int          # term: read_key(), read_line(prompt), write(text), size(), clock()
```
CLI: `orch attach <key|project|name> [--request]`; `orch request` (session found with `tmux display-message -p '#{session_name}'`).

- [ ] **Step 1: Failing tests** with a scripted `term`:
  - `test_shows_whole_command`: every character of a 3,000-character command appears across the pages, along with the rule and the reason.
  - `test_escapes_are_text`: `\x1b[2J` in a command is written as visible text; no raw ESC comes from the item.
  - `test_approve_only_on_last_page`: `a` on page 1 of 2 does nothing; Space, then `a`, approves.
  - `test_first_second_ignored`: `a` at 0.5 s does nothing; at 1.1 s it approves with `by == "user"`, `scope == "once"`.
  - `test_deny_needs_reason`: `d`, then an empty line, returns to the item; with text, it denies with that reason.
  - `test_question`: options are numbered; `2` answers with option 2; other text is the answer as typed.
  - `test_decided_elsewhere`: decided by the master while shown, then `a` → "already decided"; the decision is unchanged.
  - `test_later_keeps_open`: `q` leaves the item open. `s` does too, and goes to the session.
  - `test_next_item`: with two open items it shows `1 of 2`, then the second.
  - `test_answer_wakes_session`: after a decision, `deliver(..., answered=True)` runs once.
- [ ] **Step 2:** `python3 -m unittest tests.test_request_screen` → FAIL.
- [ ] **Step 3: Implement.** Layout as the approved sketch: project, id and rule; command; why; then
  `[a] approve once  [d] deny with reason  [s] open session  [q] later`. `orch attach` reopens a missing session, unsets `TMUX`, then
  execs `tmux attach -t =<name>`; with `--request` and open items it chains `\; display-popup` for the same screen. For a
  `background` entry it execs `claude attach <id>`; for other kinds it exits 1 and says why.
- [ ] **Step 4:** Same command → PASS. Then, on the test socket in a pty, check that `orch attach --request` shows the popup and that F8 opens it.
- [ ] **Step 5: Commit** `orch attach: request screen over the live session`

### Task 7: Bring it to the user

**Files:** Create `lib/orchagent/kitty.py`, `lib/orchagent/attention.py`. Modify `events.py` (`watch`, `watchd`), `cli.py` (`cmd_decide` escalate text),
`skills/master/SKILL.md`. Test: `tests/test_attention.py`.

**Consumes:** `tmuxctl.attached`, `tmuxctl.set_status`, `tmux_sessions.flush`, `tmux_sessions.close_idle`.

**Produces:**
```python
# kitty
def record_socket(cfg) -> None            # $KITTY_LISTEN_ON → <state_dir>/kitty.json; no-op when unset
def open_tab(cfg, entry) -> bool          # False if off, no socket, or kitty fails
# attention
def due(cfg, now: float) -> list[tuple[str, dict, str]]   # (dedupe key, entry, text)
def step(cfg, now: float) -> None         # called after each Producer.step
```

- [ ] **Step 1: Failing tests:**
  - `test_master_escalation_is_due`: escalated by `orch decide … escalate` → due at once.
  - `test_floor_waits_60s`: a floor item the gate escalated isn't due at 59 s, is at 60 s, and is at once with the master offline.
  - `test_floor_decided_in_time_is_silent`; `test_judge_item_with_master_alive_is_silent`.
  - `test_judge_item_with_master_offline_is_due`.
  - `test_blocked_report_is_due`: once per report.
  - `test_once_per_item`: due once, including across a new process (kept in `<state_dir>/attention.json`).
  - `test_detached_opens_tab_and_notifies`: one `open_tab`, one `notify-send`, no status change.
  - `test_attached_sets_status_only`: status `p42 needs you: F8`; no tab, no notification.
  - `test_status_clears`: once the item is closed the status is empty, or shows waiting mail.
  - `test_tab_failure_still_notifies`; `test_open_tabs_off`; `test_non_tmux_session_only_notifies`.
  - `test_open_tab_command`: the argv is `kitty @ --to <socket> launch --type=tab --keep-focus --tab-title <name> …
    orch attach <key> --request`, using `<state_dir>/current/bin/orch` and passing `ORCH_CONFIG`.
  - `test_step_error_does_not_stop_producer`.
- [ ] **Step 2:** `python3 -m unittest tests.test_attention` → FAIL.
- [ ] **Step 3: Implement.** To tell the two escalations apart, `cmd_decide` passes `by="master"` to `queue.escalate`, stored in
  `item["escalation"]["by"]`; the gate's call stores `"gate"`. `orch watch` calls `record_socket` at start. `watchd` calls `attention.step`,
  `flush` and `close_idle` each poll, each in its own `try`. `orch decide … escalate` prints "Push one notification…" only when
  `cfg.push`; otherwise it says orchAgent is notifying the user. Update the master skill's escalation step to match, and
  describe tmux sessions, `orch attach` and `--rc`.
- [ ] **Step 4:** `python3 -m unittest tests.test_attention tests.test_events tests.test_skills` → PASS.
- [ ] **Step 5: Commit** `attention: a Kitty tab and one notification when the user is needed`

### Task 8: End-to-end check, docs and version

**Files:** Create `tests/e2e/test_tmux_e2e.py` (skipped unless `ORCH_E2E=1`). Modify `README.md`, `CHANGELOG.md`, `docs/plans/IMPLEMENTATION-NOTES.md`,
`skills/setup/SKILL.md`, `skills/managed-session/SKILL.md`, and the version.

- [ ] **Step 1: Write the end-to-end tests** with a real `claude` (haiku), a temp workspace and the test socket, as in `test_gate_e2e.py`:
  - `test_message_reaches_idle_session`: a multi-line message with quotes and unicode arrives as mail, and the session id doesn't change.
  - `test_early_approval_no_prompt`: `touch e2e-marker`, approved after 10 s: the file exists; the pane never showed "Do you want to proceed?".
  - `test_ready_detection_on_real_prompt`: `ready_for_input` is true when idle, and false with a draft and with a permission dialog.
  - `test_interrupt`: Escape during a long turn, then the message arrives.
  - `test_reopen_after_kill`: kill the tmux session, send a message, and the conversation continues.
- [ ] **Step 2:** `ORCH_E2E=1 python3 -m unittest tests.e2e.test_tmux_e2e -v` → all PASS. If a pane check fails against the real screen, fix
  `tmuxctl`, not the test.
- [ ] **Step 3: Docs.** README: tmux is recommended; Kitty needs `allow_remote_control` and `listen_on`; the new config keys. Changelog 0.3.0,
  including the two changed defaults (Remote Control and push off). Run `scripts/bump-version.sh 0.3.0`.
- [ ] **Step 4:** `python3 -m unittest discover -s tests` → OK; `python3 scripts/privacy_check.py` → clean.
- [ ] **Step 5: Commit** `0.3.0: tmux sessions and Kitty tabs`

**With the user, after the build:** install it, set `push = false` in their config (it's `true` now), run `orch service install`,
restart the master in Kitty, then launch one real session and escalate one request. Check that the tab appears without taking
focus. Then launch one with `--rc` and see whether their phone stays quiet when the master approves a command.

### Task 9: The `orchagent` command

Added on 2026-12-22 at the user's request; built after tasks 5 and 7, before task 8.

**Files:** Create `bin/orchagent`, `lib/orchagent/master_cli.py`. Modify `cli.py` (`cmd_setup`), `sessions.py` if the master's process isn't
recorded yet. Test: `tests/test_master_cli.py`.

**Behaviour:**
- `orchagent`, from any folder: creates `<state_dir>/master` if needed, changes to it and execs `claude "/orchagent:master"`, a new conversation.
- `orchagent --continue`: the same, continuing the last conversation in that folder; without one, it starts a new one and says so.
- `orchagent <anything else>`: runs that `orch` command with its arguments unchanged. `orchagent --help` describes all three.
- A live master: starts no second one, says that one is running and where (terminal, folder), exits 1.
- Not set up yet: says to run `orchagent setup`, which runs `orch setup`.
- Inside a Claude session or a managed session it refuses; for managed sessions the command is floor, like `orch attach`.
- `orch setup` installs `~/.local/bin/orchagent` as a link to `<state_dir>/current/bin/orchagent`. It never overwrites a file it didn't
  create, and says when `~/.local/bin` isn't on PATH.

- [ ] **Step 1: Failing tests:** `test_starts_claude_in_the_master_folder`, `test_continue`, `test_continue_without_a_conversation`,
  `test_passes_other_commands_through` (quotes and spaces kept), `test_a_live_master_blocks_a_second`, `test_a_stale_master_does_not`,
  `test_refuses_inside_claude`, `test_not_set_up`, `test_setup_installs_the_link`, `test_setup_keeps_a_foreign_file`,
  `test_runs_through_the_link_after_an_update`; in `tests/test_policy.py`, `orchagent` and `orchagent attach x` are `floor:orch-control`.
- [ ] **Step 2:** `python3 -m unittest tests.test_master_cli` → FAIL.
- [ ] **Step 3: Implement.** Don't mark the folder as trusted: Claude Code asks once.
- [ ] **Step 4:** Same command, then the full suite → PASS.
- [ ] **Step 5: Commit** `orchagent: start the master from anywhere`

### Task 10: Managed sessions run in Claude Code's auto mode

**Why:** orchAgent's own test of "this command is harmless" kept failing reviews. The user decided that Claude Code's auto mode classifier judges ordinary calls, and that orchAgent keeps only the rules it alone knows. Whatever the classifier blocks goes to the user, not to the master.

**Verified with a real Claude 2.1.356 (headless and interactive):**
- In auto mode, a PreToolUse hook that prints nothing leaves the call to the classifier. When that blocks, PermissionDenied fires (tool_name, tool_input, tool_use_id, reason) and the turn goes on.
- A PreToolUse `permissionDecision: "allow"` runs the call even against an `autoMode.hard_deny` rule. So an approval through orchAgent works in auto mode.
- `autoMode` is read from `--settings`; lists take prose, `"$defaults"` keeps the built-in entries.
- With a model auto mode doesn't support, Claude Code falls back to `default` without an error: the hook's `permission_mode` says `default`.
- Documented: after 3 blocks in a row or 20 in all, auto mode pauses and prompts (PermissionRequest fires); blanket allow rules such as Bash(*) are dropped, narrow ones skip the classifier; the user's own `ask` rules still prompt.

**Files:** launcher.py, tmux_sessions.py, gate.py, queue.py (small), scripts/hook.py, cli.py, config.py, attention.py and events.py if needed, templates/config.default.toml, the preamble, skills/managed-session/SKILL.md, skills/master/SKILL.md (limit 20,000 bytes), references/permission-modes.md; tests beside each.

**Requirements**
1. `DEFAULT_PERMISSION` is `auto` for new tmux and background sessions. Config key `[sessions] permission` = "auto" (default) or "acceptEdits"; `orch launch --permission` overrides it. A resumed session keeps the mode in its registry entry; entries from 0.2.8 keep acceptEdits.
2. orchAgent sessions in auto mode get `--settings` JSON with `autoMode.hard_deny` = "$defaults" plus prose for the user's standing rules: pushing to any remote, committing to or merging into the default branch, reading credentials or secrets, publishing or deploying, changing orchAgent's or Claude Code's configuration, answering or approving requests as the user. Say in the prose that orchAgent asks the user for these. One constant, next to the policy template's floor list, with a comment naming the floor rules it mirrors. If `--settings` is already used somewhere, merge.
3. In mode `auto`, PreToolUse:
   - deny → denied; floor → as today (queued for the user, held or denied as now); a check that didn't finish → as today. These never depend on the classifier.
   - changed-code review (review.check_run) → as today, to the master.
   - `allow` and `judge` → first use an unused approval of exactly this call (requirement 4); else print nothing. Never return "allow" for a call nobody approved.
4. PermissionDenied: file ONE open item for the user (category `auto`, with the classifier's reason), which reaches them like a floor item: status bar, Kitty tab, one notification, request screen, dashboard. The master sees one informational line and can't approve it: `orch decide` by the master refuses, with a clear message; it may deny it, with advice to the child. Delegations don't cover it. The user's approval wakes the session, which retries the same call; PreToolUse claims the approval (once) and returns "allow". Same fingerprint, session lineage and expiry rules as floor approvals. A denial reaches the child as today. A second identical block while the item is open adds nothing.
   Approving an `auto` item never unlocks a floor call, and the other way round: if the policy's verdict at the retry is floor, it takes a floor approval.
5. PermissionRequest in mode auto (the pause after repeated blocks, protected paths, the user's ask rules): goes to the user as an `auto` item, not to the master; the existing hold and dialog behaviour stays.
6. When the hook sees `default` or `acceptEdits` for a session launched as auto (unsupported model, or changed by the user): today's behaviour (judge → master). Tell the master and the dashboard once: "auto mode isn't active in <name>".
7. Joined and desktop sessions keep the mode they have. One in auto mode gets the behaviour of 3-5. The rule to switch such sessions to acceptEdits goes away, in the skill, `orch join`'s text and permission-modes.md.
8. The child is told (preamble and managed-session skill, two or three sentences): it runs in auto mode; a block by the classifier is sent to the user; don't work around it, carry on with other work, retry the same call when told that it was approved, even if Claude Code's message says approval can't lift it. The master is told: it no longer approves single commands in auto sessions; it still gets questions, reviews of changed code, and sessions not in auto mode.
9. The `blocked_auto` status: replaced by the open item, or kept for old queue files, which must still load, show and be escalatable.
10. The master's own session and mode are not changed.

**Tests (TDD):** each verdict × mode (auto, acceptEdits, default); approval used once, in auto mode, by the user only; the master's decide on an `auto` item refused; floor against auto approvals in both directions; duplicate blocks; `/clear` between block and approval; an MCP tool; an old queue file with blocked_auto; settings JSON reaches the command line for tmux and background launch and resume; config values; fallback notice once.
**Real check at the end (one run each, model claude-haiku-5-5, private tmux socket, temp config and state, `--setting-sources ""` with the hooks passed through --settings):** a harmless print command that an extra hard_deny sentence blocks → item → user approval → the retry runs. Use this repository as the folder (trusted already); accept no trust prompt; write nothing there.
