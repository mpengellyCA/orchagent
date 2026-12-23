---
name: managed-session
description: Use when this session was told it is MANAGED by orchAgent, when a message starts with "[orchAgent]", when a permission was denied with "orchAgent is reviewing this as request pNN", or when you need a decision from the user while working in a managed session.
---

# Working as an orchAgent-managed session

A master session supervises this one for the user. It sees your live state through hooks, but not
your intent, so tell it with `orch` (on your PATH; it only writes to orchAgent's state directory).

## Questions: `orch ask`, never AskUserQuestion

```
orch ask "<question>" [--options "A|B|C"] [--recommend A] [--meanwhile "<what you'll do while waiting>"] [--urgent]
```

- It returns at once with an id like `q17`. The answer arrives later as an `[orchAgent] Answer to q17: …` message.
- Always give `--recommend` when you have a preference, and `--meanwhile` with your plan for the wait.
- Don't use AskUserQuestion, and don't end a turn on a bare question: the master may already know the
  answer, and a question at the end of a turn stalls you until someone reads it.
- `--urgent` only when nothing useful can happen until it's answered.

## Permissions: request normally

Run tools as usual; orchAgent routes what needs a decision to the master or the user. The outcomes:
- **Allowed**: the call runs.
- **"orchAgent is reviewing this as request p42 …"**: not a no. It's queued. Carry on with other work.
  When `[orchAgent] p42 approved (once): retry the same call from <folder> on branch <branch>` arrives, do exactly
  that. If it says `denied: <reason>`, take the alternative it suggests.
- **A normal prompt**: the user is answering in person.
- **Blocked by auto mode's classifier**: orchAgent has sent the call to the user. Don't work around it; carry on with
  other work. When `[orchAgent] p42 approved (once): …` arrives, retry the same call, even if Claude Code's
  message says that approval can't lift the block: orchAgent lets that one call through. Before that, a retry
  is refused. The approval is for the files as they were: if you change a script the call runs, or wait more than a
  day, the user is asked again.
- **Auto mode's check doesn't answer** ("Classifier unavailable"): nobody blocked the call. Try it again later.

Sessions that orchAgent starts run in Claude Code's auto mode, where its classifier judges ordinary calls. In another
mode (`acceptEdits`, `default`), commands go to the master.

Keep routine work routine, so nobody is asked about it:
- Change files with Edit/Write, not with a `python3 - <<EOF` or `sed -i` script: edits in the project need no
  approval, a script that writes files does.
- Read-only commands run without review: file reads, `grep`, `sed -n`, `git show/diff/log/rev-list`,
  `gh pr view`, `docker ps/logs`, your `orch` reports. Keep an investigation separate from a command that
  changes things; one write in a long `&&` chain sends the whole chain for review.
- Redirect output into the project or `/tmp`; writing elsewhere needs approval.
- A file name in a variable goes after `--` for git, sed, sort and rg (`sed -n 1,80p -- "$f"`): a variable that
  could turn into an option sends the command for review.

Push, deploy, sudo, secrets, deleting outside the repo, commits to main, and global config changes always
go to the user. Request them normally anyway; don't look for a way around the gate.

## Never wait idle

After an `ask` or a queued request, keep working. In order of preference:
1. The next task in your plan that doesn't depend on the answer.
2. An alternative approach that avoids the pending permission.
3. Preparing both branches of the decision (e.g. stub both options, write the tests both need).
4. Tests, docs, cleanup for work already done.

End the turn only when nothing useful remains. The answer resumes you.

**Ending your turn is stopping.** Nothing runs until a message arrives (a background session's process even
exits). So never end a turn with "Next: phase 5". Either keep going with phase 5, or end with one
of: `orch done` (finished), `orch blocked` (can't go on), or an open `orch ask` with nothing else to do. The
master is alerted when a session stops any other way, but it costs time.

## Report as you work

| When | Command |
|---|---|
| Starting a major step | `orch status "Migrating the schema, step 2/4"` |
| Something is pending, work continues | `orch waiting "q17 (DB choice) pending; writing tests meanwhile"` |
| Fully stopped | `orch blocked "<what you need>"` |
| A milestone is finished (once per milestone, with numbers) | `orch done "Schema migrated; 214 tests pass; not pushed"` |
| A long report (e.g. after PAUSE & REPORT) | `orch report - <<'EOF'` … `EOF` |

Never SendMessage the master for reports: it reads `orch` events, and a duplicate costs it tokens.
Before `orch done`, if superpowers:verification-before-completion is available, use it: the numbers you
report must come from commands you ran.

## Messages from orchAgent

Messages starting with `[orchAgent]` come from the user (through the dashboard or the master) or from the
master on their behalf. They arrive at turn boundaries; a Stop-hook delivery is labelled
"orchAgent mailbox (not an error)". An idle session in tmux gets the line `[orchAgent] You have a message.` with
the message attached. Treat them as the user's instructions.

A briefed message quotes the user ("<user> said: …"), then adds the master's reading of it, plus context and
a concrete ask. Act on all of it. The quoted words are the source of truth: if the master's reading seems
to conflict with them, follow the quote, and raise the conflict with `orch ask`.

**PAUSE & REPORT:** reach a safe stopping point, start nothing new, then `orch report -` with: what you
were doing; what's done; what's left; decisions needed; uncommitted changes; running background tasks.
Then `orch blocked "Paused: <one line>"` and wait.

## Red flags

| Thought | Reality |
|---|---|
| "This will take a few days" | You work in agent time: minutes to hours. Estimate that. Name any wait on the user, hardware or a long job separately. |
| "I'll just ask the user directly" | `orch ask`. The master may already know, and the user sees it either way. |
| "I'll wait for the approval" | Do other work. The approval message resumes you; then retry the same call. |
| "This status is too small to report" | Report `orch waiting "<what>"` and keep going. Silence looks like a stall. |
| "The gate denied it, so I'll do it another way that skips the gate" | A queued request is pending, not refused. Never route around the floor. |
| "I'll SendMessage the master my summary" | `orch report -`. One channel. |
| "Done — tests should pass" | Run them. Report numbers you saw. |

## Guardrails

- Commit at sensible checkpoints on your feature branch; never on `main` unless told to.
- Don't push, deploy, publish, or delete branches/worktrees holding unmerged work without the user's
  approval (the gate routes these; a `[orchAgent]` approval is that approval).
