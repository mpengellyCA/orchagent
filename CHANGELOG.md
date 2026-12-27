# Changelog

## 0.3.2 (2026-12-27)

### Fixed

- The check of changed code no longer gives up on a repository with large lock files or generated schemas, or on one
  whose first commit came after the session started. It checks a line that occurs many times once, and its second try
  goes on where the first ran out of time. No line is skipped, and a check that doesn't finish still refuses the run.

## 0.3.1 (2026-12-23)

### Changed

- With Kitty, each session opens in a tab when it starts, and when a message reopens it. The focus stays where it is.
  `[terminal] open_tabs = "needed"` keeps the old behaviour: a tab only when a session needs you.
- A request pops up in the session's tab if that is already open in the background.
- An open tab no longer keeps a finished session running. One that is done closes after two hours in which you didn't
  use it, a retired one after ten minutes, and never while you look at it.

- Feedback on what a session proposed is no longer recorded as your answer: the master passes it on and leaves the
  question open until you clearly say yes or no.
- The prompt that confirms what the master records in your name starts with what Yes does. The request follows.

### Fixed

- Setup never asked whether orchAgent may trust your projects, so since 0.3.0 the master couldn't start sessions in
  repositories whose trust question you hadn't accepted yourself. `orchagent setup` now asks, and so does `orchagent`
  if an earlier setup didn't. Your answer is kept. `--trust-root <folder>` and `--no-trust-roots` answer it directly.
- `! orchagent setup …` works inside a Claude session. It was refused there, although the message about an untrusted
  folder told you to run it.
- That message names the folder to allow.
- `orch launch` also takes a project as a path (`~/Dev/my-app`), not only by its name under the workspace root.

## 0.3.0 (2026-12-22)

### Added

- Managed sessions run in tmux (`tmux -L orchagent`). Messages reach them without a restart. Without tmux,
  `claude --bg` is used as before.
- When a session needs you: one desktop notification and a Kitty tab that doesn't take the focus, or
  `p42 needs you: F8` in the status bar if you are looking at it.
- A request screen (F8) to approve, deny or answer, and `orch attach` to open a session.
- The `orchagent` command: starts the master from any folder, and runs `orch` commands from your terminal.
  `orch setup` installs it (`--no-command` to skip).
- Config keys `[sessions] permission`, `[terminal] open_tabs` and `remote_control`.
- `orch user-decide` and `orch user-answer`: the master records your decision or answer with them, after you
  confirm it. They work once, for the request you were shown. This guards against the master's mistakes. It is
  not a barrier against a process that works around it on purpose.
- Event lines and snapshot fields for the master: `CODE_UNCHECKED`, `STALLED` for a session whose process
  ended, `running`, `ended` and `remoteControl`.

### Changed

- New sessions run in Claude Code's auto mode. Its classifier checks ordinary calls; what it blocks goes to
  you, not to the master. Deny and floor rules and changed-code review stay orchAgent's.
- Your approval of a blocked or floor call covers that call from the same folder and branch, with the files it
  names unchanged, for 24 hours.
- Remote Control and push notifications are off by default.
- The master hands all work to sessions and does none itself.
- `orchagent` starts the master with its everyday `orch` commands allowed, so they don't stop at a prompt.
- `orch decide` and `orch answer` are yours in your own terminal and the master's under Claude. `--by user` is
  refused under Claude. Options can't be abbreviated. A request that changed needs `--version <n>`.
- `orch retire` and removing a session on the dashboard end its tmux session, once it is idle and nobody is
  attached.
- A policy deny now applies to every session, in every mode.
- Your `policy.toml` can't remove the deny rules, `floor:orch-control` or `floor:runs-later`.
- Claude can't launch a session in `bypassPermissions` or `dontAsk`.
- `orch setup` lists missing tools and the rules that stay on.
- Requests the master handles in a tmux session are decided before Claude Code raises a prompt.
- New floor rules: a session can't control orchAgent's tmux server or Kitty, or change what instructs the
  master.

### Fixed

- A one-time approval serves exactly one call.
- Trust in a parent folder no longer counts for a git repository inside it. A worktree goes by its main
  checkout. A session that stops at the trust question is reported to you.
- A request whose code, files or input changed while it waited is shown to you again. The request screen,
  dashboard and `orch pending` show every field of it.
- A changed-code check that can't finish refuses the call. It can't be approved.
- A config that can't be read no longer switches the checks off: managed sessions can only read until it is
  fixed. A damaged session registry is kept and rebuilt, and you are told.
- A tmux session whose process ended with work left is reported.
- A session doesn't inherit the variables of the Claude session that launched it.
- `orch` says what really happened to a message, refuses a name that fits several sessions, and says when
  nobody can be notified.
- Time the machine was suspended doesn't count as the master being offline.
- More spellings of commands are recognised by the policy rules.
- Text written by sessions can't forge or hide lines in what you and the master read.
- The dashboard hides retired sessions, and no longer waits forever for a Remote Control link.

### Upgrading from 0.2.8

Nobody has tried these steps with a real Claude. They should work. Do them in this order.

1. In the old master, settle open requests and let sessions reach a stopping point.
2. Update the plugin. Leave the old master open, but run nothing from it.
3. If your `policy.toml` is a full copy of a shipped template, cut it down to your own changes. Delete its first
   comment line too, or it is still read as the whole policy. See `templates/policy.local.toml` in the plugin.
4. In the config, set `[notify] push = false` if you don't want phone notifications: a config written by 0.2.8
   says `push = true`. To stay without auto mode, set `[sessions] permission = "acceptEdits"`.
5. Open a **new** Claude session and have it run `orch setup`. It should print a `command:` line without
   "not installed".
6. In that session, run `orch service install`. `<state_dir>/current` should now point at 0.3.0. This restarts
   the dashboard and the watcher.
7. Only if a development build's tmux server runs: `tmux -L orchagent kill-server`.
8. Add the two `kitty.conf` lines from the README, then restart Kitty. That closes what runs in it.
9. Close the old master and wait 20 seconds. Sooner, `orchagent` refuses to start; don't use `--force`.
10. Type `orchagent` in Kitty and accept the trust question. The master now runs in `<state_dir>/master`.
    Neither `orch setup` nor `orchagent` copies the old master's project memory. Claude Code keeps it under
    `~/.claude/projects/`, by folder: copy what you want to keep yourself.
11. Old sessions:
    - An idle background session should load 0.3.0 at its next message.
    - For one in the middle of a turn, the master can use `orch send <key> --interrupt -`.
    - Close and resume joined sessions.
    - For tabs and auto mode, have the master retire old sessions and launch new ones. Old entries keep
      `acceptEdits`. Retiring doesn't stop a background session.
    - Sessions launched with Remote Control on keep it. It is off for new ones unless `remote_control = true`.

Approvals given before the upgrade may not count: you are asked again.

### Going back to 0.2.8

This should work, but hasn't been tried.

1. Settle the open `auto:*` requests: 0.2.8 lets the master approve them.
2. Close the master, and stop the watcher: `systemctl --user stop orchagent-watch`. It would start sessions with
   waiting messages again.
3. Stop all tmux sessions: `tmux -L orchagent kill-server`. Their conversations are kept.
4. Install 0.2.8 again and run its `orch service install`.
5. Delete `~/.local/bin/orchagent`, which then points nowhere.

## 0.2.8 (2026-12-21)

- **Routine work no longer reaches the master.** One review session sent the master about 185 approvals in an
  hour, nearly all read-only. Replaying them, 156 are now allowed by policy; what's left are real decisions
  (`docker run`, scripts that write files, `gh pr edit`, worktrees outside the repo).
- **Parser fixes** (these sent ordinary commands to the master):
  - `2>&1`, `>&2` and `&>file` are redirections, not separators. Before, `git status 2>&1` left a stray `1`
    that matched no rule.
  - `R=../dir; grep x $R` no longer reads as a command called `dir`, and `B=$(git merge-base a b)` no longer
    leaves `merge-base …` behind.
  - `$( … )`, backticks, `<( … )` and `>( … )` stay whole when a command is split, and what runs inside them,
    nested too, is checked as commands of its own. Process substitutions weren't checked before. Backticks
    inside single quotes are text.
  - Assignments, `for`/`case` headers and a block's closing `done`/`fi` run nothing and are allowed; what they
    contain is still checked against deny and floor (`K=~/.ssh/id_rsa` is still floor:secrets).
  - A heredoc's terminator line isn't a command, and the text of `orch status|waiting|blocked|done|ask` messages
    isn't matched against rules (`orch waiting "the .env check is pending"` is not floor:secrets).
- **New allow rules:** read-only shell tools (`cat`, `grep`, `ls`, `head`, `wc`, `find` without
  `-delete`/`-exec`, `awk` without `system`/`getline`/redirects…), `sed` that can't write or run anything
  (built-in check `sed_read_only`: no `-i`, `w`, `e`, `s///w`, `s///e` or `-f`), read-only git
  (`allow:git-inspect`: `rev-list`, `merge-base`, `merge-tree`, `ls-tree`, `cat-file`, `grep`, `fetch` without a
  refspec…), `gh` reads (`pr view|list|diff|checks`, `api` GETs), docker reads (`ps`, `logs`, `wait`, `inspect`
  with a `--format` that leaves out the environment) and the session's own `orch` reports. Test runners now
  include `phpunit`, `pest`, `artisan test` and `composer test`. `git merge`, `cherry-pick` and `revert` on a
  non-default branch are `allow:git-local`.
- **An allow needs a command the parser fully understands.** Allow rules match the command's unquoted words,
  not its text, so quoting or escaping an option (`'-exec'`, `-ex\ec`, `-X 'DELETE'`) changes nothing. Then:
  - Comments are dropped. A command with `$'…'`, `$"…"`, an unclosed quote or group, more than 16 levels of
    nesting, or over 10,000 characters is never allowed. Floor rules still see a flat split of it.
  - Allowed tools have their options checked the way the tool reads them (`ARGV_CHECKS`): abbreviated long
    options (`git fetch --upload=…`, `git grep --open=…`, `sort --out=`), combined short ones (`sort -uo`) and
    anything that writes or runs a program. The checks cover `find -exec`, `awk -f`/`-i inplace`/`system`,
    `sort --compress-program`, `rg --pre`/`--hostname-bin`, `tree -o`/`-R`, `xxd -r`, `sed -l N`, `gh api` with
    a body or a non-GET method, `gh --web`, `jq env`, a `git` merge strategy that isn't built in, git's global
    options (only `-C`, `--no-pager` and the like; never `-c`, `--git-dir` or `--work-tree`), `make` (targets
    and `-j`/`-k`/`-s` only: no `--eval`, `-f`, `-C` or `VAR=value`), `cargo --config`, and `go test -exec`.
  - For those tools an argument that the shell expands can't turn into an option: a variable must be set once
    in the same command to a plain literal (`H=abc; git show $H:f`), or be quoted after a literal prefix
    (`"HEAD:$f"`, `--format="$F"`), or be an option's value (`-m "$msg"`), or come after `--`. Unquoted unknown
    variables, brace expansion, and a glob or `"$f"` at the start of an argument go to the master. `xargs` may
    only feed tools no argument can make dangerous (cat, grep, head, wc …); `watch`'s arguments are checked as
    the script it runs.
  - A path the shell computes must come from something the floors can see: a literal, the environment, a loop
    over literals or globs, or a substitution that only lists or reads the repo (`find`, `git ls-files`,
    `grep -l`, `head` … with no absolute or parent path). `cat "$(printf '~/.s%sh/id_rsa' s)"` goes to the
    master: printf, echo, sed or tr could rebuild a secret's path out of pieces.
  - No arithmetic that could run a command: bash evaluates `a[$(cmd)]` inside `$(( ))`, `test -v`, `read`,
    `printf -v` and `${x:offset}`, even from single quotes or a variable's value. Those forms go to the master,
    except arithmetic over plain numbers.
  - A command that defines a function is never allowed (a later `cat` could be the function); its body is
    checked like any command. A command word with a directory (`./bin/date`, `.claude/worktrees/w/cat`) is not
    the tool of that name, except system bin directories and repo test runners (`vendor/bin/phpunit`).
  - No variable that decides what runs is set (`PATH`, `LD_*`, `GIT_*`, `GH_*`, `HOME`, `PAGER`, `BASH_ENV`,
    `MAKEFLAGS`, `RIPGREP_CONFIG_PATH` …), whether by assignment, `export`, `for VAR in`, `read VAR` or
    `printf -v VAR` / `-vVAR`.
  - Every output redirection stays local: inside the session's repo or `/tmp`. Never into a `.git/`
    directory, and never into `.claude/` except `.claude/worktrees/` (and not a worktree's own `.claude/`).
    Never into files that run commands later: `.husky/`, `.githooks/`, `.envrc`, `.mcp.json`,
    `.pre-commit-config.yaml`, `.vscode/`, `.idea/`. `>&file` and `<>file` count as writes.
    `echo x > /etc/hosts` or `cat a > ../other/a` goes to the master.
  - `gh` stays on its host: no `--hostname`, URL (with or without a scheme) or `-R HOST/OWNER/REPO`.
  - `allow:git-local` only covers the session's repo (`local_only = true`): a `git -C` elsewhere, or a worktree
    outside the repo, `/tmp` and a new sibling directory (`../app-review`), goes to the master.
- **Floors see through spelling.** Deny and floor rules also match the unquoted words and the words as the
  shell would expand them (`$HOME`, `${HOME}`, `~user`, `~+`, braces, short globs, `//`, `/./`, `..`, and
  variables the command sets to literals or loops over). So `'git' push`, `cat ~/".ssh"/id_rsa`,
  `cat ../../.ssh/id_rsa`, `cat ~/.{ssh,x}/id_rsa`, `H=~/.s; cat ${H}sh/id_rsa` and `cat .e*` are floor items.
  Function bodies, `coproc`, `flock -c` and `bash -o … -c` are looked through. Private keys (`id_rsa` …) and
  `/proc/*/environ` are secrets wherever they are.
- **Fixes to `cd` tracking** (some predate 0.2.8): a directory the gate can't know (`cd $X`, `cd -`,
  `cd -P x`, `pushd`, `(cd x; …)`, `CDPATH=… cd`) stays unknown instead of falling back to the session's
  directory. Relative deletes there count as outside the repo, and relative redirects as not local. An unknown
  branch counts as main, so `cd "$X" && git commit` is floor:default-branch, not allowed.
- **Parser limits:** nesting no longer exhausts Python's stack (a RecursionError used to skip the gate). The git
  prefix pattern no longer backtracks exponentially (`git --x --x … log` and `git -c -c … push` took over 10 s,
  past the hook's timeout, which lets a command through unchecked). Long assignment, trailer and `cd` chains
  stay linear. At most 24 globs are expanded per command and none under `/proc`, `/sys` or `/dev`; past that,
  or if checking takes over 4 s, the command goes to the master instead of being allowed.
- `.env.example`, `.env.sample`, `.env.template` and `.env.dist` aren't secrets. Every other `.env*` still is.
- **Heredoc and `case` fixes** (the heredoc ones also affect 0.2.7): a `<<` inside a comment is no heredoc, so
  the lines after it are checked as commands; an unquoted heredoc's `$( )` and backticks run in bash, so they
  are checked (quotes and `#` in the body are text); a `case` branch's command is checked, and `case x in …)
  cmd … in` is no longer mistaken for a bare case header.
- **More parser fixes from a Gemini Carbon review:** backslash-newline is removed before parsing, as bash does
  (`gi\⏎t push` is a push); a `case` statement is never auto-allowed (its `)` patterns aren't modelled where
  groups are matched) and floors see its flat split; `bash -c '…' args > file` shows its arguments and
  redirection to the floors; `eval` over variables is never allowed; a `cd` inside `( … )` or a pipeline no
  longer moves the commands after it; git's directory follows every `-C` (and `--git-dir`); awk, sed and jq
  programs built from variables go to the master; `xargs` takes its arguments only from a repo listing;
  `gh api -sX PUT`, `/graphql`, `--jq env` and `jq -f` are caught; every argument is expanded for the
  floors, not the first eleven; file tools' relative paths and Grep's path + glob are checked.
- **The gate can't crash or stall:** a NUL byte (which made `evaluate()` raise, skipping the gate) or any
  parser error now goes to the master. `floor:hidden` no longer backtracks cubically (216 s on a 9.6 KB
  command, far past the hook's timeout); every shipped pattern was fuzzed.
- **New floor `runs-later`** for file tools: edits to files that make something run later (`.git/`, `.husky/`,
  `.githooks/`, `.envrc`, `.mcp.json`, `.pre-commit-config.yaml`, `.vscode/`, `.idea/`, and a project's or
  worktree's `.claude/settings*.json`, hooks, commands, agents and skills). It holds in every mode, so
  acceptEdits can't write these without the user. File-tool floors also match the normalised, resolved
  (symlinks) and lowercased path.
- **The shipped policy is layered under yours.** Before, `orch setup` copied the template to
  `<policy_dir>/policy.toml` and only that copy was read, so upgrades never brought new rules. Now the shipped
  rules always load, and your file holds only your changes: same name and tool replaces, a new name adds,
  `disabled = true` removes. An untouched copy written by an earlier setup is ignored, and `orch setup` replaces
  it with the override stub. An edited full copy of an old template stays the whole policy, as before (you may
  have removed shipped rules on purpose); `orch setup` says so, and keeping only your changes in it switches
  it to layering.
- **Bug fix:** waking a background session with a message resumes it from the folder its conversation is
  filed under. A session that had moved into a worktree was resumed from the folder saved at launch, where
  `claude --resume` couldn't find the conversation: it started a blank session and the message was lost. If
  the conversation can't be found, the message now stays in the session's mailbox and nothing is restarted.
  (Reported by the orchAgent master.)
- **Fixes from a full-repo review (Gemini Carbon):**
  - A managed session can't act as the master. `orch leave`, `launch`, `send`, `watch`, `retire`, `expect`,
    `decide` and the rest are a floor; only `status`, `waiting`, `blocked`, `done`, `report`, `ask`, `whoami`,
    `join`, `pending` and `snapshot` aren't. `orch` run as a python script, and anything that talks to the
    dashboard's port, is a floor too. To stop managing a session, the user types `! orch leave`.
  - Setting `ORCH_*`, `CLAUDE_*` or `ANTHROPIC_*` in front of a command blocks an allow
    (`ORCH_SESSION_ID=../queue/p1 orch status` rewrote a queue file). Session ids that aren't plain names
    are refused as file names in `live/` and `mailbox/`.
  - Claude Code's credentials (`~/.claude/.credentials.json`, `~/.claude.json`, `~/.config/claude/`) are a
    `floor:secrets` for reads, as `~/.aws` is. Option values (`--to-file=../../.aws/credentials`) and
    symlinks (a bare name, a glob hit or a path) resolve to the path they name. `sed` `r`/`R` (read a file) no longer allows.
  - A user's approval only unlocks a floor call if it was given for a floor. Approving `git push` on a
    feature branch doesn't carry over once the session is on `main`. Running a command outside the sandbox
    is a different request from running it inside. A session grant for a command containing `*` adds no
    Claude Code rule, because `*` is a wildcard there.
  - The dashboard refuses a GET whose Host isn't `127.0.0.1` or `localhost` on its port, so DNS rebinding
    can't read it. Tooltips and attention severities can't carry markup (a session title could run script).
  - A retired session is no longer gated. A failed wake puts the messages it took back in the mailbox.
- **Changed code is checked before tests run it.** A test, build or dev-install run (`allow:tests`, `allow:build`,
  `allow:dev-deps`) executes the repo's code, and the session may have just written it. Code added since the gate
  first saw the repo (committed, uncommitted, untracked, or written with a file tool into an ignored folder such as
  `node_modules`) must pass the same guards as a command:
  - command lines in Makefiles, justfiles, shell scripts and package.json/composer.json scripts must each be
    allowed by the policy;
  - other code may not match a deny or floor rule, and may not run processes, use the network or dynamic code,
    decode hidden text, or reach outside the repo. Comment lines are skipped.

  Anything flagged sends the run to the master (`judge:unreviewed-code`), and `orch pending` lists the flagged
  lines. An approval covers those files as they are; a later change is checked again, and an approval doesn't
  count if the files changed after it was given. Clean files are remembered, so a normal edit-and-test loop
  doesn't reach the master. Comments are stripped, not skipped (code after `/* … */` is checked). Files that
  git doesn't list (ignored folders such as `node_modules`, a venv) are found by inode change time, and binaries
  a run may load (`.pyc`, `.so`, `.node` …) are flagged. More than 200 such files (an install, say) go to the
  master once. What a run the gate let through writes (bytecode caches, build outputs) counts as seen when it
  ends.

  It's a static check: it raises the bar, it can't prove code safe. Known gaps: obfuscation the patterns don't
  know, and files written by another call while an allowed run is still going.
- **The gate holds when it runs out of time.** A check that doesn't finish (too slow, a parser error, too many
  globs) is never let through: an interactive session asks the person at it, and a background session's call is
  refused with a retry hint. A watchdog does the same if the hook nears Claude Code's 10 s
  limit (a stalled git call or a held lock used to let a floor command run unchecked). The gate answers before it
  writes live state. Git calls share the check's 4 s budget, and the offline judge gets only what's left of the
  permission hook's 90 s. `orch setup` writes the config atomically.
- **Background sessions are gated from their first call.** The launcher registers a session before starting it,
  and the session's first hook call claims the entry. Before, it ran ungated until `claude agents` reported its id,
  or for good if that never happened. A session is woken by one process at a time, and `orch` finds a background
  session through the process tree.
- **Flagged runs are queued for the master by PreToolUse itself.** Tested in a real background session in auto
  mode: Claude Code answers a PreToolUse `ask` with its own confirmation dialog and raises no PermissionRequest
  (`claude -p` refuses it outright). So asking left a background session waiting on a prompt nobody sees, and
  the master was never told. A run of flagged code is now filed in the queue and refused, as a floor request is.
  The master decides, and the session's retry goes through if the approval covers the code as it is then. With
  the master offline, an interactive session asks the person at it; a background session's request waits for
  you on the dashboard.
- **Fixes from the final review of 0.2.8:**
  - **A new file named after a `cd` meets the floors.** `cd ~/.local/share/orchagent && echo x > delegations.json`
    was allowed, because a bare name was only resolved when the file already existed. Bare names are now read
    in the current folder either way. The read-only inbox agent, which runs in the state folder, writes no files
    at all (no redirection, `tee`, `cp` …).
  - **The dashboard works again.** `dfa90c8` left a callback unclosed in app.js, so its script didn't load. A
    test now parses the dashboard's scripts.
  - **More of what a test or build run executes is checked:**
    - Changed Makefile lines that make itself expands or runs (variables, `$(shell …)`, `!=`, inline recipes,
      `SHELL`, `include`) go to review: they can't be read as shell commands. So do justfile interpolations
      and build.ninja commands. Composer's list-form scripts are checked like package.json scripts.
    - A run is checked in every folder it executes code in: after `cd`, in another worktree, or a path it is
      given. Code outside any git repo (`pytest /tmp/x.py`) goes to review.
    - A run inside a command the master or judge decides (`pytest | tee log`) is checked too; flagged code
      skips the offline judge.
    - A file over 2 MB can be approved (it's fingerprinted by size and times); changed code can only be
      approved once (the dashboard no longer offers "for session" there, and shows what was flagged); every
      flagged file is named in the request, not just the first 40 lines.
    - Only a command made of runs alone marks what it wrote as seen.
    - The diff reader no longer mistakes an added `++ 1` line, or a quoted path, for a file header.
  - **A launched or woken session's entry is claimed only by a session that started after it**, once: not by
    the master or another session working in the same folder.
  - `orch join` takes over a namesake's entry only when that session has ended (or been quiet for 10 minutes).
  - A background session whose permission request times out gets a deny to retry later, not a dialog nobody sees.
  - Trust is checked by real path (as Claude Code records it); marking a folder trusted is locked against
    concurrent writes; a session that moved into a sibling worktree can be woken.
  - Interpreter one-liners naming orchAgent's files, and `nc` to the dashboard's port, are floors.
- **Quick messages to an idle background session no longer cancel each other.** Each message to an idle
  session restarted it with that message, and a session restarted seconds earlier still looked idle (its
  turn hadn't started), so the next message stopped it and its message was lost. A session that was just
  started or woken, and hasn't begun its turn, now counts as busy: later messages wait in its mailbox for the
  end of that turn. If that start dies before its turn, the next wake sends its messages again. Mail sent to
  a session's old id follows it to its new one.
- **The dashboard's fallback inbox agent is gated.** It ran with no orchAgent hooks at all: its read-only mode
  could write files (`git log --output=…`) and delete branches, and its approved mode had no floors. The
  dispatcher now marks its runs, and the gate treats them as an inbox agent. In read-only mode only read-only
  commands run (the policy decides, not the tool list's prefixes), and only its own `insights.json`, `reports/`
  and `projects.overrides.json` can be written. In approved mode the floors hold.
- **A test run behind another command is checked too.** A command reports its most severe rule, and when every
  segment was allowed that was the first one: `cd x && pytest` and `ls && pytest` read as `allow:nav` and
  skipped the changed-code check. Verdicts now carry every allow rule the command matched.
- **Smaller fixes from the review:**
  - Atomic writes use a temp file unique to each thread. Two writers used to collide, crash a request, or
    drop an edit. Dashboard project edits are locked, a rescan can't start twice, and the dispatcher stops an
    agent it started if anything fails after the start (and stops all of them on shutdown, even if one has
    already exited).
  - A bad `Content-Length` or body gets a 400 instead of crashing the request.
  - `orch decide` refuses a question, `orch answer` refuses a permission request, and neither can overturn
    your own decision. A decision that a retry has already used can't be changed.
  - A repo inside a folder that isn't one is its own project (`group/repo`), as the dashboard names it. A
    delegation for `group` no longer covers every repo under it, and a linked worktree belongs to its repo's
    project.
  - A resumed background session waiting on a question it asked under its old id is no longer reported IDLE
    or STALLED.
  - If you have your own `ask` rule, a one-time approval no longer files a duplicate request (the PreToolUse
    and PermissionRequest of the same call share it).
  - A prompt that starts with markup (`<div>`, `<Button …>`) counts as you; Claude Code's injected tags are
    hyphenated. Your presence window applies only to turns you started, not ones the master relayed.
  - The master can't reply to an inbox thread while the fallback agent is answering it. A fresh master is
    told about STALLED sessions too.
- **`trust_roots`: orchAgent can launch in folders Claude Code hasn't trusted yet.** A background session can't
  answer the trust prompt, so launching in an untrusted folder was refused. Run `orch setup --trust-root ~/Dev`
  (or list folders in `trust_roots` in the config), and a launch or wake in a folder under one of them marks
  *that folder* trusted in Claude Code's `~/.claude.json`, as accepting its prompt would. The file is written
  atomically, a backup is made the first time, and each folder is logged in `trusted.log`. Never home itself or a
  parent of home. Only you can add a root: writing orchAgent's config is a floor for managed sessions. Trusting a
  folder lets Claude Code load that folder's own settings, hooks and MCP servers without asking.
- **Desktop sessions launched from the dashboard record their session id** at their first hook call (and the
  watcher and `orch` look it up too). They used to stay invisible to oversight; `orch retire` retired every such
  session at once, and `orch send` wrote to a mailbox nobody read.
- **Background sessions launch in `acceptEdits`** (CLI, dashboard, `orch launch`). Edits inside the project go
  through, every command still reaches the gate, and the floor still holds secrets and global config. The
  master switches a desktop session out of auto mode to `acceptEdits`.
- Managed sessions are told to change files with Edit/Write rather than python or `sed -i` scripts, and to keep
  read-only investigation apart from commands that change things. The master proposes a policy rule to the user
  when it keeps approving the same routine call.

## 0.2.7 (2026-12-18)

- **Bug fix:** heredoc text is no longer matched as commands. An `orch report - <<'EOF'` whose text said
  "Install: sudo pacman -U …" was held as floor:sudo; commit messages written with `-F - <<EOF` or
  `-m "$(cat <<'EOF' …)"` had the same problem. Bodies read as text by `orch`, `cat`, `tee`, `git` or `gh` are
  skipped; bodies fed to a shell or another interpreter (`bash <<EOF`, `cat <<EOF | bash`, `ssh host <<EOF`,
  `sudo tee …`) are still checked. Quoting is tracked like bash: a quoted `<<X` is text, so the lines after it
  are still checked as commands.

## 0.2.6 (2026-12-18)

- **Oversight lines.** The watcher now tells the master when work stops or needs a look, instead of folding it
  into digests:
  - `IDLE`: a managed session's turn ended with work left (no done/blocked report, no open question). For a
    background session that means its process exited. Desktop turns the user drove don't count.
  - `STALLED`: still idle after 10 min, repeated every 30 min. Announced on a fresh start too.
  - `CHECKIN`: every 20 min of a working session's turn, with turn length, tool calls, last update, the current
    call and repeated calls, so the master can spot loops, hangs and drift. Not while it waits on an approval.
- `orch expect <key> <minutes> "<what>"`: the master sets when it wants to look again and what should be done by
  then. A due expectation gives a `CHECKIN`; for an idle session it snoozes `STALLED` until then.
- `orch retire <key> "<why>"`: stop overseeing a finished or superseded session (it is never stopped).
- The master skill opens with its responsibility: every session is working, waiting on a named item, or done;
  quiet is not fine. Background sessions are told that ending a turn is stopping.
- Config (`[gate]`): `stall_minutes`, `stall_repeat_minutes`, `checkin_minutes`.

## 0.2.5 (2026-12-12)

- **Managed sessions run in default mode.** Background launches (CLI and dashboard) now default to `default`, so
  permission prompts reach the master. Auto mode's classifier ignores approval relayed from the master, which
  left the user typing approvals by hand.
- New `PermissionDenied` hook: when the classifier blocks a managed session, the master gets a `BLOCKED_AUTO`
  line. It can switch a desktop session to default mode itself (`set_session_permission_mode`) and tells the user.
- `orch snapshot` shows each session's `permissionMode` and desktop `desktopId`. `orch join` warns when the
  session is in auto mode.
- `orch send <key> [--interrupt] -`: the master messages a managed session. With `--interrupt` a busy
  background session stops its current step and resumes with the message (course corrections only; never
  mid git, install, build or deploy; the session itself is never stopped).
- `/orchagent:join` acknowledges in one line before doing anything else.

## 0.2.4 (2026-12-12)

- **Bug fix:** prompts that Claude Code injects are no longer treated as the human: background-task completions,
  cross-session and agent messages, monitor events, reminders and webhook payloads. Before this, a
  `<task-notification>` could mark a pending `orch ask` question "answered in session" and open the presence
  window. Typed slash commands still count as the human.
- Time estimates are in agent time. The master and the project sessions estimate minutes to hours from
  measured pace, and name waits on the user, hardware or long jobs separately, instead of "a few days".

## 0.2.3 (2026-12-12)

- **The master briefs messages instead of forwarding them bare.** It quotes the user's words exactly, then adds their
  intent, the context the session lacks, and a concrete ask, with no added scope or permissions. `orch relay show` returns
  `userText` and `compose`. `orch relay mark … --sent -` records what was actually sent, and the dashboard shows it
  under the delivered request. Children treat the quote as the source of truth.

## 0.2.2 (2026-12-12)

- A `once` grant follows a background session across a resume. Resuming a `claude --bg` session to deliver mail
  gives it a new session id; the gate's decision lookup, open-request dedup and child notices now match the
  session's earlier ids too, so the child's retry uses the grant instead of filing a new request in a loop.

## 0.2.1 (2026-12-11)

- The event producer is now a systemd service, `orchagent-watch.service` (`orch watchd`), writing
  `events.stream`. The master's `orch watch` follows the stream from a cursor. In the desktop app it runs under
  the Monitor tool and is re-armed with `--resume`, losing and repeating nothing.
- A re-arm gap of up to 20 s doesn't count as the master being offline (`gate.rearm_grace_seconds`).
- `orch service install` restarts the units, so updates take effect.
- SessionStart only repairs a dangling `state_dir/current` link, and only from an installed copy.

## 0.2.0 (unreleased)

- First release as a standalone marketplace plugin: permission gate (short hold, then queue), `orch ask`,
  delegations, `orch watch` event stream, `orch snapshot`, dashboard Pending tab, config file instead of
  hard-coded paths.
