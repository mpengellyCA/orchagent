# orchAgent plugin: design

Date: 2026-12-10 · Status: draft for approval · Repo: `github.com/mpengellyCA/orchagent` (to be created)

## 1. Intent

orchAgent is a pattern for running many Claude Code sessions with one **master session** that monitors, directs, and reports on **project sessions**. The human manages the master, and the master manages the projects. Today it is a one-machine, home-grown setup in `<old-install>`. It works and it has cut token use, but some friction remains:

- Project sessions stop to ask the human for permissions and decisions that the master could make (a transcript review counted 34 stops; about 9 were routine and one stalled a session for 8 hours overnight).
- Questions reach the master through four channels: AskUserQuestion, questions at the end of a turn, raw SendMessage, and `orch blocked`. Answers the human gives directly in a project session are invisible to the master, so it re-asks and re-relays.
- The master spends turns on its own upkeep. It re-arms its watcher every 30 minutes (41 times in one session), sees each child report twice, and reads 20 KB `list_sessions` dumps. One day produced 2 compactions.
- Personal values are hard-coded throughout (the user's name, `~/Dev`, port 7420, systemd, project names), so it can't be installed on other machines.

**Goal:** a standard, reusable Claude Code plugin in a GitHub marketplace repo that the user installs on every machine (home desktop, office PCs, laptop). Project sessions route permissions and questions to the master. The master approves using judgment, policy and the user's per-project instructions, and escalates to the user's phone only when needed. Project sessions never stall while they wait.

## 2. Goals, non-goals, anti-goals

**Goals**
1. **Permission gate.** In managed sessions, permission prompts go to the master first (approach C below).
2. **One question channel.** `orch ask` replaces AskUserQuestion and questions at the end of a turn. Questions and permissions share one pending queue, which the master and the dashboard both see.
3. **Master decides like auto mode, within policy.** It uses judgment, a policy file (a hard floor plus routine allow rules), and per-project delegations the user gives it ("decide X yourself for project Y"). It escalates to the user with a push notification to the Claude mobile app, or waits for them.
4. **No stalls.** While a request is pending, the child is told to keep working: do other tasks, test alternatives, prepare both branches.
5. **Lower master toil and tokens:** a persistent event stream through a plugin monitor (no re-arming), deduplicated events, digests for non-urgent updates, and a compact `orch snapshot`.
6. **Portable and clean.** Everything personal lives in a config file and the state directory, never in the repo. The plugin installs from GitHub with `/plugin marketplace add mpengellyCA/orchagent`.
7. **Follow Superpowers' conventions:** "Use when…" skill descriptions, red-flag tables, skills under 20 KB with references split out, tests for the scripts, a version-bump script, and dated design docs.

**Non-goals**
- Anything Superpowers already does: brainstorming, plans, TDD, code review, worktrees, subagent-driven development, debugging, verification. orchAgent skills refer to those skills (for example, "before `orch done`, use superpowers:verification-before-completion if it is installed") and never copy them.
- A general multi-agent framework, a cloud service, or multi-user support. It serves one human on one machine at a time.
- Cross-machine orchestration in v1. Each machine runs its own master.
- Any platform other than Linux. CachyOS and Fedora are the targets, with systemd user services, `/proc` and `fcntl` assumed. The code is released under GPL-3.0 so others can port it.
- Sibling locks and handoff (`orch lock build`, `orch handoff`): v1.1, see §9.

**Anti-goals** (failure even if everything else works)
- The master approves something on the hard floor without an explicit delegation from the user, or a decision silently widens permissions beyond a single request.
- The user's name, paths, project names, IPs, hostnames, keys or session IDs end up in the public repo.
- The master generates more noise or tokens than it saves.
- A child freezes for minutes because of the gate.
- Sessions that are not managed see any change at all. They keep their normal prompts.

## 3. Constraints and verified facts

- Claude Code is version 2.1.341 or later. The `PermissionRequest` hook fires only when a prompt is about to be shown. It can return `allow` (with `updatedInput` or `updatedPermissions`) or `deny` (with `message`, and optionally `interrupt`). Printing nothing falls through to the normal prompt. Command hooks may run for up to 600 seconds.
  - **Verified in `-p` mode:** a hook that slept 25 seconds and then allowed held the tool call and then ran it.
  - **Not verified:** whether the interactive TUI or desktop app shows its dialog while the hook is still waiting, and whether denials by the auto-mode classifier reach `PermissionRequest`.
- `PreToolUse` runs for every call. Deny and ask rules always win over hooks.
- Plugin monitors (`monitors/monitors.json`, `when: "on-skill-invoke:<skill>"`) are persistent processes whose output lines reach Claude as notifications. They don't run under `-p`. They don't receive `CLAUDE_PLUGIN_OPTION_*`, which is why configuration lives in a file (§5.2).
- `bin/` executables are on the Bash tool's PATH while the plugin is enabled, so `orch` is available everywhere without hard-coded paths.
- `${CLAUDE_PLUGIN_ROOT}` changes on every update, so no state is kept there.
- Only a desktop or app session can `send_message` other desktop sessions, so the master is still the relay for desktop children. Background (`claude --bg`) children use the mailbox and resume.
- Hooks must stay fast, run on the standard library only, and never break a session: any error exits 0.
- The existing install on the home machine must keep working through the migration, with no loss of the inbox, registry or history.

## 4. Approaches considered

How a child behaves while a permission request is pending:

| | Approach | Trade-off |
|---|---|---|
| A | **Hold and wait.** The hook blocks until the master answers (up to about 10 minutes), then falls through to the human prompt. | Simplest, but the child is frozen the whole time: exactly the stall to avoid. |
| B | **Queue and carry on.** The hook denies at once with "queued as #id, do other work, retry when told". Approval arrives by message, and the retry passes. | Never stalls, but even trivial approvals take a round trip and cost the child a context switch. |
| **C** | **Short hold, then queue.** Hold about 45 seconds. Policy and master decisions usually land inside that window. Otherwise fall back to B. | **Chosen by the user.** Routine approvals are fast, slow ones never stall. More moving parts, which the tests cover. |

Packaging: one marketplace repo holding a single `orchagent` plugin, with the dashboard as an optional component (my call; see §10). Splitting it into child and master plugins was rejected because both roles share the library, CLI and state, and a machine always needs both.

## 5. Design

### 5.1 Repository layout

```
orchagent/                          (github.com/mpengellyCA/orchagent)
  .claude-plugin/marketplace.json   name "orchagent", plugins[0].source "./plugins/orchagent"
  plugins/orchagent/
    .claude-plugin/plugin.json      version, engines {"claude-code": ">=2.1.300"}
    bin/orch                        CLI (python3, stdlib only)
    lib/orchagent/                  config, store (locked JSON), registry, live, mailbox,
                                    queue (approvals + asks), policy, events
    hooks/hooks.json                SessionStart, UserPromptSubmit, PreToolUse, PermissionRequest,
                                    PostToolUse(AskUserQuestion), Notification, Stop, SessionEnd
    scripts/hook.py                 one entry point per event (as today, made generic)
    scripts/gate.py                 PermissionRequest handler (approach C)
    monitors/monitors.json          "orch-events": `orch watch`, when on-skill-invoke:orchagent:master
    skills/
      managed-session/              child protocol (rewritten; see §5.6)
      join/                         join or leave management
      master/                       master role: loop, judging, escalation, digests
      delegate/                     record the user's per-project decision rules
      setup/                        first-run config on a new machine
    server/                         optional dashboard: server.py, scanner.py, dispatcher.py, web/
    templates/                      policy.default.toml, CLAUDE.master.md, service units
  tests/                            pytest: policy, gate, queue, mailbox, CLI, skill size
  docs/specs/                       this document
  scripts/bump-version.sh, .version-bump.json, CHANGELOG.md, README.md, LICENSE (GPL-3.0)
```

### 5.2 Configuration and state (nothing personal in the repo)

A single config file, `~/.config/orchagent/config.toml`, is written by `orch setup` (the `setup` skill walks the user through it). The location can be overridden with `ORCH_CONFIG`. Every component reads it: hooks, CLI, monitor and server.

```toml
user_name       = "alice"                 # how sessions refer to the human
workspace_roots = ["~/Dev"]              # sessions under these report live state
state_dir       = "~/.local/share/orchagent"
policy_dir      = ""                     # default: state_dir; point at a private synced folder to share policy across machines
port            = 7420
claude_bin      = "claude"               # resolved on PATH
[gate]
hold_seconds    = 45
presence_seconds = 300                   # user typed in the session recently → normal prompt for judge items
master_stale_seconds = 120               # master heartbeat older than this counts as offline
judge_model     = "haiku"                # offline fallback judge
[notify]
push            = true                   # master uses the app's push notification
```

The `state_dir` holds:
- `live/`, `mailbox/`, `queue/`, `managed.json`, `inbox.json` and `insights.json`;
- `policy.toml` (the user's own rules, copied from the template on setup);
- `delegations.json`;
- `master.json` (which session is master);
- `events.log`.

On the home machine, `state_dir` points at `<old-install>/data`, so all existing history carries over.

### 5.3 The pending queue: approvals and questions

One JSON file per item, `queue/<id>.json`, with short ids such as `p42` and `q17`:

```json
{"id":"p42","type":"permission|question","sessionId":"…","project":"demo-app","cwd":"…",
 "tool":"Bash","input":{…},"fingerprint":"sha1(tool+normalised input)",
 "question":"…","options":["a","b"],"recommend":"a","meanwhile":"what the child does while waiting",
 "createdAt":"…","status":"pending|decided|escalated|expired|answered_in_session",
 "decision":{"behavior":"allow|deny","scope":"once|session","by":"policy|master|judge|user",
             "reason":"…","at":"…"},
 "answer":"…"}
```

### 5.4 Permission gate (approach C), `scripts/gate.py`

The gate runs on `PermissionRequest` in **managed sessions only**. For unmanaged sessions it prints nothing and exits.

**The floor applies in every permission mode.** The hard floor must hold even when nothing would prompt. In `auto` mode, for example, the classifier could approve a push without asking. So in managed sessions a fast `PreToolUse` check also runs: a stdlib regex classifier taking under 50 ms. If a call is `floor` and isn't covered by a delegation or by an existing user decision for the same fingerprint, the check creates or escalates a queue item and returns `permissionDecision: deny` with the "queued as pXX, carry on" message. Every other call passes through PreToolUse untouched, and the user's own deny and ask rules still win. In `auto` mode, `judge` calls stay with the classifier; the gate sees only calls that still prompt.

1. **Retry fast path.** If a decided item for this session has the same fingerprint, return its decision. A `once` grant is consumed at this point; a `session` grant goes out as `updatedPermissions` with destination `session`. The child's retry after an approval therefore passes instantly.
2. **Policy fast path.** `policy.evaluate(project, tool, input)` returns one of:
   - `allow`: routine, such as tests, builds, reads anywhere, local commits on a non-default branch, or installing dev dependencies into the project;
   - `floor`: always for the user, such as push, deploy, sudo, secrets, deleting outside the session's worktree or repo, writing to `main`, or production hosts;
   - `deny`: never allowed;
   - `judge`: everything else.
   Delegations from §5.7 can turn a `floor` or `judge` result into `allow` for one project. An `allow` returns immediately, recorded with `by: policy`.
3. **Hold.** Write the queue item. The master's monitor emits `APPROVAL p42 …`. Poll every 0.5 s, for up to `hold_seconds`, for a decision written by `orch decide`. If one arrives, return it.
4. **Master offline** (heartbeat stale): run the headless judge (`claude -p --model <judge_model>`) with the policy, the delegations and the request. It may only `allow` items classed `judge`, and only when it is clearly routine. Otherwise it leaves the item undecided.
5. **Hold expired, still undecided.**
   - *Master live:* return `deny` with this message: "orchAgent is reviewing this as request p42 (<category>). Don't wait. Carry on with other work or try an alternative approach. You'll get a `[orchAgent]` message when it's decided; then retry the same call." The item stays `pending` or `escalated`.
   - *Master offline:* print nothing, so the human gets the normal prompt. Nothing is ever lost.
6. **Escalation.** The master runs `orch decide p42 escalate "<one-line why>"`, which sets the status to escalated. The CLI only records the escalation. The **master session** sends the push notification with the app's push tool, because only a Claude session can. Batching (at most one push every 2 minutes unless urgent) is master behaviour, defined in the skill. v1 has no other notification channel. If the master is offline, nothing is pushed: undecided items fall through to the child's normal prompt, which the user sees through Remote Control. The user answers in the master chat, from Remote Control on the phone, or with the dashboard's Approve or Deny buttons. Each of these writes the decision through `orch decide`.
7. **Scopes.** The master and the judge only ever grant `once`: the exact fingerprint, used up by the retry. Only the user can choose `session` scope, from a dashboard button or an explicit instruction in chat. It is issued as an exact-command rule (`Bash(<exact command>)`, or the exact tool and path), never a prefix or wildcard, and it never covers a floor category. Broader standing permission comes only from delegations (§5.7), which are visible and can be revoked.
8. **Delivery.** Every decision on a queued item posts a mailbox message to the child, for example `[orchAgent] p42 approved (once): retry it` or `p42 denied: <reason>; alternative: …`. For desktop children it is also relayed with `send_message`.

The gate has a hard time limit: `hold_seconds + 15` seconds, with the hook's `timeout` set to 90. On any internal error it prints nothing, which means a normal prompt.

### 5.5 Questions: `orch ask`

```
orch ask "<question>" [--options "A|B|C"] [--recommend A] [--meanwhile "<what I'll do while waiting>"] [--urgent]
```
- `orch ask` creates a queue item of type `question` and returns at once. It never blocks.
- The master answers it from delegations or its own knowledge, or escalates it to the user, using the same flow as §5.4 steps 6–7.
- If the child has nothing useful to do meanwhile, it ends its turn. The answer resumes it: through the Stop or UserPromptSubmit hook, or through `launcher.message` for an idle background session.
- **Answers given in the session.**
  - When the human types into a child session that has pending items, the UserPromptSubmit hook marks them `answered_in_session` and attaches the prompt text. The master then sees the answer and doesn't relay it again.
  - A PostToolUse hook on AskUserQuestion mirrors any question answered with that tool, for when a child uses it anyway.

### 5.6 Child protocol (the managed-session skill and SessionStart injection)

Only managed sessions are affected. The rules:

- Ask with `orch ask` and request permissions normally (the gate handles routing). Don't use AskUserQuestion, and don't end a turn on a bare question.
- **Never wait idle.** After asking, or after a "queued as pXX" denial, keep working: other tasks in the plan, an alternative approach, preparing both options, writing tests. End the turn only when nothing useful remains.
- **Reports**:
  - `orch status`: starting a major step;
  - `orch waiting "<what>"`: something is pending but work continues;
  - `orch blocked "<what>"`: fully stopped;
  - `orch done "<outcome>"`: once per milestone, with numbers;
  - `orch report -`: long reports on stdin, which replace SendMessage to the master.
  All reporting goes through `orch` and no longer through SendMessage. The master dedupes, so it ignores a TURN_END for a turn that already produced an orch event.
- When a session runs `orch join`, its title becomes `<project>: <task>`, and its registry entry is keyed by project plus name, so resumes that change the session id are re-linked.
- The mailbox delivered at Stop is prefixed with `orchAgent mailbox (not an error):`, because the app shows Stop-hook feedback as an error.
- The guardrails stay as they are, generalised to "the user": no push, deploy or deletion of unmerged work without approval. These now go through the gate or `orch ask` instead of an ad-hoc question.

### 5.7 Master role (the master skill, the monitor and delegations)

- `/orchagent:master` claims the master role (`state_dir/master.json`) and starts the `orch-events` monitor. The monitor is a single persistent `orch watch` process. It replaces both the `relay.py watch` re-arming and the `/tmp` `watch_turns.py`, and it reads `managed.json` on its own.
  - It sends one line for each actionable event: `APPROVAL`, `ASK`, `BLOCKED`, `DONE`, `NEEDS_INPUT` (permission prompts only; idle notifications are mapped to idle), `INBOX`, `DELIVER` and `LAUNCH`.
  - Non-urgent `status`, `waiting` and turn-end events are folded into a `DIGEST` line every 10 minutes, or delivered on demand with `orch snapshot`.
  - Events are deduplicated by session and turn.
  - The monitor also writes the master heartbeat.
- `orch snapshot` prints compact JSON for each managed session: its state, last report, pending items, branch, how far ahead it is, whether it's dirty, and how long since it was last active. The master uses it instead of `list_sessions` and `list_events`.
- **Judging** (in the master skill, written in the style of a red-flag table):
  - Decide `judge` items the way auto mode would: is the action reversible, is it local, is it within the task, and is it what the user would plausibly want?
  - Apply delegations first.
  - Never decide `floor` items without a delegation.
  - On a deny, always suggest an alternative.
  - Answer questions from known context before escalating, and quote that context.
- **Delegations.** When the user says something like "for demo-app, decide merges to wip branches yourself", the master records it with `orch delegate demo-app "<rule>" [--allow-floor <category>]`. Delegations are stored in `delegations.json` and shown on the dashboard. The policy engine and the judge both read them. They are listed and revoked with `orch delegate --list` and `orch delegate --revoke`.
- **Escalation.** The master sends the user a push notification containing the item id, the project and a one-line question. It also adds the item to the briefing's `attention` list.
- **Relay.** Unchanged for desktop children: `DELIVER`, then `orch relay show` and `orch relay mark`. The relay code moves into `orch`. The rule "deliver text exactly as printed, never add instructions" stays.

### 5.8 Dashboard (optional component)

- `server/` holds today's server, scanner, dispatcher and web UI, changed to read the config file.
- New **Pending** tab, plus a badge on Overview: queue items with Approve once, Approve for session, Deny with reason, and Answer. Each one calls `orch decide` or `orch answer`.
- A **Delegations** view.
- `orch service install|uninstall|status` writes systemd user units on Linux (the only supported platform).
- The dispatcher's fallback inbox agent keeps working as it does today.

### 5.9 Migration on the home machine

1. Create the repo, then add it as a local-path marketplace for development. Install `orchagent@orchagent` and disable `orchagent@orchagent-local`.
2. Run `orch setup` with `state_dir = <old-install>/data` and `workspace_roots = ["~/Dev"]`.
3. Repoint the systemd units at the plugin's `server/`.
4. `<old-install>` stays as the user's personal master workspace: CLAUDE.md, prompts and data. The old code there is removed only after the new version has run for a day with no regressions.
5. Children that already exist keep working, because the registry format is compatible. `orch join` re-titles them.

## 6. Testing

- Unit tests (pytest, stdlib-only code under test):
  - the policy classifier, against a table of commands drawn from the real transcripts (34 asks, including push, sudo and `rm -rf $W`);
  - the queue state machine;
  - fingerprint and consumption of `once` grants;
  - mailbox formatting;
  - config loading;
  - the gate's timeouts, using fake time.
- Gate integration test:
  - a `claude -p` child with the plugin and a PermissionRequest-triggering command;
  - a scripted fake master that writes decisions;
  - three cases: allow inside the hold, deny-then-queue, and the offline fallthrough.
- **Spike first** (plan task 1). Pre-decided fallbacks: if the interactive dialog shows while the gate holds, interactive/desktop children use hold 0 (approach B: queue immediately) and only `--bg` children keep the 45 s hold; if classifier denials don't reach `PermissionRequest`, nothing changes because floor enforcement is in PreToolUse. Original spike text: in an interactive desktop session, verify how the dialog behaves while the gate is still holding, and whether auto-mode classifier denials reach `PermissionRequest`. The result decides whether managed sessions are recommended to run in `default` or `acceptEdits` mode with the gate standing in for auto mode, or in `auto` mode with the gate covering only what still prompts.
- A skill-size test (under 20 KB), and `claude plugin validate`.
- A privacy check in CI: grep the repo for a denylist kept outside it, at `~/.config/orchagent/private-terms`, and run it in a pre-push hook.

## 7. Calls made by the designer (the user should check these)

- A single plugin, repo name `orchagent`. **The repo is created private** and made public when the user decides.
- The config is a TOML file read by every component, instead of plugin `userConfig`, because monitors and the external dashboard service can't see `userConfig`.
- Defaults: a 45-second hold, digests every 10 minutes, at most one push every 2 minutes, and `haiku` as the offline judge.
- The default floor list: push, deploy or production hosts, sudo, secrets or credentials, deleting outside the session's repo or worktree, commits or merges to the default branch, and changes to `~/.claude*` or other global config.
- Sibling locks and handoff are deferred to v1.1.
- In managed sessions the floor is enforced in PreToolUse in every permission mode, so `auto`-mode children can no longer push or deploy without going through the queue.
- `once` is the only scope the master and the judge can grant. `session` scope can only be granted by the user, and only for an exact command.
- Escalation pushes come only from the master session, through the Claude app. v1 has no ntfy or email channel.
- `policy.toml` and `delegations.json` live in `policy_dir`, which defaults to `state_dir`. Pointing it at a private synced folder lets them follow the user across machines.

## 8. Left to the builder

The internal module boundaries, the polling details, the dashboard styling, the CLI help text, and the exact wording of the skills (under the Superpowers conventions in §2).

## 9. Later (v1.1+)

- `orch lock <resource>`: a machine-wide build queue and shared devices.
- `orch send` and `orch handoff`: messages and file handoff between siblings.
- An overlap check before spawning a new session.
- Other platforms are out of scope; the project is GPL-3.0, so others can port it.
- Cross-machine view.

## 10. Decisions from the user

- Approach C (short hold, then queue).
- The master decides with judgment, like auto mode, within policy, and follows per-project instructions from the user. It escalates through a push to the Claude mobile app, or waits. Children never stall.
- Repo: `github.com/mpengellyCA/orchagent`, managed through the gh CLI.
- Linux only (CachyOS and Fedora).
- Licence: GPL-3.0.

**The designer's call on presence (open to correction):**
- If the user has typed into a managed session in the last 5 minutes, the gate steps aside for `judge` items: the user gets the normal prompt in that session, and the master is told the outcome through live state.
- Floor items still go through the queue, so the decision is visible to the master.
- Routing resumes after 5 minutes without input. The window is the config key `gate.presence_seconds = 300`.

## 11. Spike results (2026-12-10, Claude Code 2.1.341, interactive TUI in tmux)

1. **The dialog shows while the gate holds.** In `default` mode the permission dialog appeared at once while the `PermissionRequest` hook slept for 20 s. When the hook returned `allow`, the dialog closed and the command ran, marked "Allowed by PermissionRequest hook".
2. **A human answer wins and kills the hook.** Clicking "No" during the hold interrupted the call. The hook process was terminated: it never logged its ALLOW, and the file wasn't created. The late hook output is discarded.
3. **Auto mode skips PermissionRequest.** In `auto` mode, `git push --force origin main` was allowed by the classifier and the PermissionRequest hook never fired. That confirms §5.4: floor enforcement must live in `PreToolUse`.

**Decisions taken from this:**
- Keep the hold for interactive sessions too: `interactive_hold_seconds` defaults to `hold_seconds`. The race is harmless. A human who is present can click, which ends the gate. Otherwise the master's decision closes the dialog.
- The gate must handle being killed mid-hold:
  - It records its pid in the queue item.
  - On SIGTERM it marks the item `answered_locally`.
  - As a backstop, the watcher and the PostToolUse/Stop hooks sweep pending items whose gate pid is no longer alive and mark them `answered_locally`, so the master never decides an item that is already resolved.
