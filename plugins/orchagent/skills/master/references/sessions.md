# Choosing sessions: worked examples

The question each time: could someone else start this now, without that session's unfinished work?

Snapshot: `checkout-redesign` (demo-app) is busy on the checkout page, on its own branch.

- **"The invoice PDF has the wrong total"** → new session `invoice-total`. Same project, different files, nothing
  to wait for. The brief says that `checkout-redesign` is in the main checkout and changes `src/checkout/`, so it
  makes its own worktree from `main`.
- **"Make the checkout button green too"** → `checkout-redesign`. It extends what that session is building.
- **"No, I meant the mobile checkout"** → `checkout-redesign`, with `--interrupt`: a course correction.
- **"Address the comments on the checkout PR"** → `checkout-redesign`, also when idle: it knows why the code is as
  it is.
- **"Fix the login bug, update the README and look into why CI is slow"** → three new sessions, launched together.
  The third only reads, so it needs no worktree.
- **"Add an API for exports, then a button that uses it"** → one new session, both steps in order.
- **"Upgrade the framework"** while two sessions edit the app → it touches everything. Tell the user it would
  collide with both, and suggest starting it once they're merged.
- **"Reset the dev database and test the import"** while `checkout-redesign` runs its tests on that database →
  wait for that run, then launch. Tell the user what it waits for.
- **"How does the coupon code work?"** → a new session that only reads, unless a session's report already answers
  it.
- **"Now do the same for the admin page"**, and `checkout-redesign` has just finished → that session: what it
  learned is the job. If its context is long and the pattern is written down, a new session with a pointer to the
  commit works too.

## When parallel work comes back together

- Tell each session which files the others change. If two turn out to need the same file, let one finish first and
  have the other rebase onto it.
- Merge one at a time. The session whose branch comes second rebases and reruns its tests.
- When a session finishes and nothing builds on it, retire it.

## Untrusted folders

A managed session can't answer Claude Code's trust prompt. Tell the user the two ways out and let them choose:

- open the folder that `orch launch` names once in Claude Code and accept the prompt, or
- run `orch setup --trust-root <parent>` (for example `~/Dev`), after which orchAgent marks the folders it launches
  in under that parent as trusted.

Trust in a parent folder doesn't cover a git repository inside it, and a worktree needs its main checkout trusted. If a
session reaches the prompt all the same, you get `NEEDS_INPUT` about it: it hasn't started, and only the user can answer.

## Sessions in tmux

- A session that reported `done` and then sat idle for two hours, its tab unused, is closed, and its tab with it. It stays managed: the
  next message reopens the conversation, and so does `orch attach`.
- Nothing is typed while the user is looking at the session or used it in the last 30 seconds, nor over a draft or an open dialog. Mail that waits five minutes for an
  idle session because of a dialog or draft is brought to the user.
- `orch attach <key> --request` is what orchAgent's Kitty tabs run: the session with its open requests on top. Inside a
  session, F8 opens them. `<key>` can be the registry key, the project or the session's name.
- An answer given there is the user's own and reaches the session by itself: don't relay it.

## Interrupting

Messages land between turns, so a correction can wait behind a long turn. Interrupt only to redirect:

- **When:** the user's course correction and the child is mid-turn on the work being corrected. New tasks, FYIs and
  your own preferences wait for the turn end.
- **Not mid** git operations, installs, builds or deploys, or a file write in progress: wait for that step.
- **tmux and background:** `orch send <key> --interrupt -` with the brief on stdin. It stops the current turn (in tmux
  by pressing Escape, also while the user is attached) and the session goes on with your message.
- **Desktop:** read the app's `stop_session` description first. Use it only if it interrupts the current turn and
  leaves the session open; if it ends or archives the session, don't. Then send_message the brief.
