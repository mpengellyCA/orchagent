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

## Final review fix pass

A fresh whole-branch review found one critical and seven important issues. All were fixed test-first
(`tests/test_review_fixes.py`):

- **Floor bypasses (C1).** The segmenter now sees through path-qualified or quoted `git`,
  `--git-dir x`, `timeout`/`env -u`/`xargs`/`watch`/`nice`/`ionice`, `bash -c --`, `eval`, `$(…)` and
  backticks, `{ …; }`, and `if`/`for`/`while` bodies. New floor patterns: `git subtree push`,
  `git send-pack`, `twine upload`, `uv|poetry|… publish`, destructive `gh` commands, and
  `floor:hidden` (interpreter `-c`/`-e` strings that mention push/sudo/publish/ssh…). `delete-outside`
  also covers `find -delete|-exec`, `rsync --delete`, `mv` and `truncate`. `git switch main && git commit`
  is floored. Floor denials say "don't try to get the same effect another way".
- **Self-approval (I1).** `queue.decide` refuses `allow` on a floor item unless `by == "user"`.
  New `floor:orch-control` rules: a managed session running `orch decide|answer|delegate|setup|service|relay`,
  curling the dashboard API, or writing into state_dir, policy_dir or the config file. Dashboard POSTs
  now require a same-origin `Origin` header (browsers always send one; curl doesn't).
- **Dead master (I2).** `master_alive` also needs the watcher pid in master.json to be alive. A floor
  call with the master offline is `ask` in an interactive session (the human decides; the item becomes
  `prompted`), and an honest "master is offline, waits for the user on the dashboard" denial otherwise.
- **Fell-through items (I3).** A new closed status, `prompted`, is used when a request goes to the
  session's own prompt. It is never announced or decided later.
- **Double delivery (I4).** `apply_decision` skips the "retry it" notice while the holding gate is alive.
  The gate sends the notice itself if a decision lands after it stopped looking.
- **Fingerprint (I5).** For Bash, only `command` counts. Runs of spaces and tabs collapse, newlines
  don't. A master or judge approval of a non-floor item never unlocks a floor call in PreToolUse.
- **Secrets (I6).** The secrets floor covers Grep, Glob and LS, plus `.aws`, `.netrc`,
  `.git-credentials`, `gh`/`docker`/`kube` configs, `.pgpass` and `id_*` keys.
- **Delegation target (I7).** A delegation applies to the repo the command acts on (`cd X &&`,
  `git -C X`), not to the session's project. `cd`/`pushd`/`popd` are `allow:nav`.
- **Signal deadlock (M1, re-graded Important).** The SIGTERM handler only raises `GateKilled`. The item
  is marked `answered_locally` after the lock has unwound. The hold loop also stops when its item is
  closed (fixes M4).

Deferred minors are listed in the final report: M2 (once grant race), M3 (find_open/create race),
M5 (seq loss), M6 (judge time budget), M7 (silent policy fallback), M8 (setup over a malformed config),
M9 (pid reuse), M10 (more global-config paths), M11 (dev runs repoint `current`), M12 (no retention).

## 0.2.1: event producer as a systemd service (2026-12-11)
- Plugin monitors start in terminal sessions, but not in desktop app sessions, which run Claude Code non-interactively. The Monitor tool caps a watch at 30 minutes.
- The work is now split into two processes:
  - `orch watchd` (systemd unit `orchagent-watch.service`, `Restart=always`) polls the state, sweeps dead gates, dedupes, writes digests and appends lines to `state_dir/events.stream`, which rotates at 4 MB. It keeps the set of announced items in `.watch-seen.json`, so a restart doesn't repeat them.
  - `orch watch` is now only the master's follower. It prints new stream lines from a cursor (`.watch-cursor`: byte offset plus inode) and writes the master heartbeat. `--resume` continues from the cursor and is used when re-arming the Monitor tool. `--check` reports whether a follower is running.
- `master_alive` gives a dead follower pid 20 s of grace (`gate.rearm_grace_seconds`), so a re-arm doesn't count as the master going offline.
- `orch service install` now also restarts the units, so a plugin update takes effect.

## 0.3.0: tmux sessions, auto mode (2026-12-22)

Design: `docs/specs/2026-12-22-tmux-kitty-sessions-design.md`.

### Decisions

- **Processes.** `orch watchd` delivers waiting mail, notifies, opens tabs and closes idle sessions, in one
  thread beside its loop (`attention.Background`). `orch watch` only records Kitty's socket (`kitty.json`,
  0600) and the master's Claude process (`master.json`).
- **Typing.** Only the fixed line `[orchAgent] You have a message.` is typed; the hook attaches the mail. A
  long paste arrives wrapped and loses the prefix, and a wrapped line isn't submitted.
- **Looking at a session** (`tmuxctl.presence`): focused, with input since attaching, or marked by the focus
  hooks or the request screen. tmux flags every new client as focused. `tmux.conf` is read when the server
  starts, so a change needs a server restart.
- **Once.** `attention.json` is written before anything is sent: a crash loses one notification, the other
  order could repeat it at every poll.
- **Auto mode.** PreToolUse returns "allow" only for a call that somebody approved; an allow from a hook skips
  the classifier. `automode.HARD_DENY` mirrors the floor rules: change both together.
- **Same call** (`gate._compare`): folder, branch, full input, a digest of the files the command names, and 24
  hours for floor and auto items. An item without a folder, or a Bash item without a branch, matches no call.
  An approval of one filed without the digest doesn't count; the user is asked again. An open request whose
  code, files or input changed becomes a new version (`rev`), and an allow must name it.
- **Unreadable config**: a managed session may only read (Read, Grep, Glob on what the shipped policy allows).
  It is found through the noted state folder, the registry's text and `ORCH_PROCESS`.
- **A redirection before a command** is never allowed; the floors find the command behind it.
- **The user's verbs** (`confirm.py`): the PreToolUse hook asks and writes a one-time record; under Claude the
  command needs it. No ask rule, which would hide the hook's text.
- **A blocked call stays the user's** in every mode, while the item is open and after a denial, so a session
  can't retry until the classifier or the master lets it through.
- **A doubtful parse** is read a second way (`policy._readings`), for floors and denies only, instead of one
  special case per spelling.
- **A delegation in auto mode** makes the call the master's, and its approval returns "allow": `hard_deny`
  would otherwise make delegations useless. A command mixing such a part with one not plainly allowed is
  refused.
- **A classifier that gives no verdict** files nothing. Its message is matched in full against the texts of
  Claude Code 2.1.356; any other reason counts as a block.

### Known limits

**The confirmation of the user's verbs** guards against an unmanaged session, such as the master, recording the
user's word by mistake. It doesn't stop a process that works around it on purpose: one that writes the record
or the queue file itself, detaches from Claude and unsets `CLAUDECODE`, or uses the record from the background
while the prompt is open. All of these run as the user. Managed sessions are held by the floor on the verbs and
the state folder. `orchagent -- --settings …` may replace the master's rules (not tested).

**Policy.** The floors look at the text of a command. They don't find:

- what a script or tool does inside (`make deploy`, `npm run deploy`, `bash scripts/push.sh`), or text typed
  into another terminal with `tmux send-keys`;
- commands put together while running: `bash <(echo git push)`, `cat a | sh`, `base64 -d | sh`, `$CMD push`,
  an alias, a program that builds the word, `uv run python - <<E`;
- release tools without a rule (`npx npm publish`, `npx semantic-release`, `npx np`, `cargo release`,
  `mvn deploy`, `serverless deploy`, `pulumi up`, `aws s3 sync`, `ansible-playbook`, `terraform destroy`), and
  git behind `strace` or `systemd-run`;
- some ways to write configuration: `sponge`, unpacking an archive into the home folder, `cp bin/. ~/.local/bin/`
  from inside the plugin folder;
- `sh -c` scripts that build the command from their arguments, `$SUDO` with options, `trap 'rm -rf $HOME'`,
  vercel subcommands that start like a harmless one, `firebase deploy` with `--help` in its message;
- loopback addresses in odd spellings for browser tools, and `-X GET` inside a field of an implicit POST.

These get the normal review (the classifier in auto mode, else the master), not the user.

The floors also ask when it isn't needed: for a message that names such a command beside shell syntax the
parser isn't sure of; for a Python program that reads `~/.claude/settings.json` or the master's CLAUDE.md and
writes another file; and for a commit after a `cd` into a folder that doesn't exist yet, or after a checkout
whose target can't be read from the command. An MCP call that only mentions the dashboard's address in its text
(a note about `localhost:7420`) is asked about too.

**Approvals.**

- The file check doesn't see code that a named script or module loads (a `package.json`'s main file too), what
  is in a named folder, globs, other shell variables, or programs found through `PATH`.
- Only the first 64 names of a command are compared by content. Further ones, and files over 8 MB, are compared
  by inode, size and times. A command naming more than 5,000 files is refused in auto mode, even if the policy
  allows it.
- A named file that changes by itself makes the approval stale. A retry from another folder files a new request.
- Outside auto mode, an approval of a `judge` item still matches by the call's text alone.
- While an item is open, the same text is held in every folder.
- Two parallel identical calls can both be served by one approval, when Claude Code raises a prompt after
  PreToolUse allowed one.
- Delegations don't expire. Outside auto mode, the policy allows a call that a delegation lifts.

**Elsewhere.**

- A focused tab counts as looked at also when the user has walked away: no notification. A session attached by
  hand and only read, without a key or focus change, counts as not looked at.
- A tab left open keeps a finished session from closing. Old queue files are never removed.
- A retired background session that still runs has no dashboard card, so no Stop button there.
- A model without auto mode runs in `default`, where the master decides.
- A session that ended before its first turn can't be reopened: retire it and launch again.
- If `systemd-run` is missing or fails, the tmux server starts without its own scope (a warning is logged), and
  restarting the service that started it ends its sessions.
- Not tried with a real Claude: background sessions under the plugin's hooks, a classifier outage, a
  `systemMessage` beside Claude's own prompt, Kitty tabs in a real window.
