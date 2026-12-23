# Managed sessions in tmux, brought to you in Kitty

Status: approved by the user (2026-12-22)

## Why

When a session needs an approval or an answer, the user has to attach by hand, open the dashboard, or open
Claude Desktop. They want to stay in Kitty and stop depending on Desktop. They also get a claude.ai
notification for nearly every command the master approves by itself: all ten in a sample from 2026-12-22 were
approved by the master within 6–32 s.

## Goals

- A session that needs the user comes to them as a Kitty tab, with the request on screen.
- Requests the master handles make no noise.
- Messages reach a session without restarting it.

Non-goals: moving existing Desktop sessions; a single "needs you" tab for all projects (possible later, with the
same request screen); terminals other than Kitty opening tabs (`orch attach` works in any terminal).

It has failed if a tab steals focus, a stray keystroke approves something, or orchAgent types into the user's
half-written message.

## Approaches

| | Trade-off |
|---|---|
| **tmux session + Kitty tab when needed (chosen)** | Stable tab and session id, no restart to deliver mail. Idle sessions keep about 300 MB each. |
| `claude --bg` + `claude attach` in a tab | Smaller change, but each wake restarts the session, so tabs break and the resume races stay. |
| One permanent "needs you" tab | Tidier with many sessions, but the user has to go and look. |

The user proposed tmux. The request screen and the rest below are proposals.

## Design

**1. Sessions run in tmux.** `orch launch` and the dashboard start `claude --session-id <uuid>` in a dedicated
tmux server (`tmux -L orchagent`), started with `systemd-run --user --scope` so restarting the dashboard can't
kill it. The registry entry gets `kind: "tmux"` and its session name. Without tmux, `--bg` is used as today. If
the tmux session is gone (reboot, crash, closed), the next message reopens it with `--resume`. Sessions that
report done and stay idle for 2 hours with no tab attached are closed; the conversation is kept.

**2. Messages.** Text goes in the mailbox as now. Busy session: the Stop hook delivers it. Idle session:
orchAgent types one short line, `[orchAgent] You have a message.`, and the existing UserPromptSubmit hook
attaches the mail. While the user is looking at the session, nothing is typed; the tmux status bar shows `1 message
waiting`, and it goes out on the user's next prompt or once they leave it. Looking means a client that is focused and
has had input since it attached (the focus coming in counts): tmux flags every new client as focused, a tab opened in
the background too. A request screen that is open, or input in an attached client in the last 30 s, holds the line as
well. `--interrupt` sends Escape first, looked at or not.

**3. Decisions before the prompt.** For tmux sessions the hold for `judge` items moves from PermissionRequest to
PreToolUse, so Claude Code never raises its prompt for something the master answers. PermissionRequest stays as
the backstop. Cost: PreToolUse can't tell whether Claude Code would have prompted, so a `judge` call that the
user's own Claude Code rules allow now also goes to the master.

**4. When a session needs the user.** Triggers: the master escalates an item; a floor item is still undecided
after 60 s (at once if the master is offline); a session reports blocked. Then:
- No tab attached: open a Kitty tab with `--keep-focus`, running `orch attach <session>`, plus one desktop
  notification. The request screen opens on top of the session.
- The user is looking at the session: the status bar shows `p42 needs you: F8`. The screen opens only on that key,
  so typing can't land in it. Still open a minute after they looked away: one notification.
- A tab is attached but nobody looks at it: the status bar and one notification, no second tab.

The request screen is a tmux popup: the full command, the rule, and the reason; `a` approve once, `d` deny with a
reason, `s` go to the session, `q` later. Questions get a text field. It ignores keys for its first second.
Answers are recorded as the user's, as the dashboard's are.

**5. Kitty.** The master session records `KITTY_LISTEN_ON`; the watcher and dashboard use it with
`kitty @ --to`. If the socket doesn't answer, only the desktop notification is sent. Config:
`[terminal] open_tabs = "auto" | "off"`.

**6. Notifications and Remote Control.** Remote Control is off for new launches unless `remote_control = true` or
`orch launch --rc`. orchAgent sends its own desktop notification (`notify-send`), and the master skill stops using
Claude's push tool unless `[notify] push = true`, which becomes off by default. Reason: with "Push when actions
required" off, the user still got a push for each permission prompt while "Push when Claude decides" was on, so that
switch can't be relied on for escalations only. The cost: no phone alerts by default.

**7. Safety.** A managed session must not be able to answer its own request: commands that reach the orchAgent
tmux server or Kitty's remote control (`tmux -L orchagent`, `tmux -S`, `kitty @`, `kitten @`) become a floor.

**8. Auto mode.** Sessions orchAgent starts run in Claude Code's auto mode (`[sessions] permission`, or
`acceptEdits`), because its classifier is better tested than orchAgent's own idea of a harmless command. orchAgent
keeps the rules only it knows: deny, floor and changed-code review don't depend on the classifier, and the floor is
also given to it in words (`autoMode.hard_deny`). Whatever the classifier blocks becomes one item for the user; the
master may only deny it. A floor call that a delegation lifts is the master's. An approval of a floor or blocked call
covers one call: same folder, branch and input, the files it names unchanged, for 24 hours. A model without auto mode
runs in `default`; then the master decides, and is told once. Joined and desktop sessions keep their mode.

**9. The `orchagent` command.** `orch` is on the `PATH` only inside Claude Code. `orch setup` links
`~/.local/bin/orchagent`: alone it starts the master in `<state_dir>/master`, `--continue` carries on its last
conversation, and other arguments are `orch` commands. It won't start a second master (`--force`), and from inside a
Claude session it passes only the session commands.

## What the spike showed (Claude Code 2.1.355, tmux 3.8, Kitty 0.51.1)

- Typed lines of 64 and 660 characters arrived exactly. An 82-line paste arrived wrapped in `<pasted_content>`, so it no
  longer started with `[orchAgent]`; hence the short typed line.
- A PreToolUse hook that waited 12 s and then allowed: no permission prompt seen, no PermissionRequest or Notification
  event. The control command prompted at once and raised its Notification 6 s later.
- A Kitty tab opened without taking focus, showed a tmux popup, and the popup received a keypress. Closing the tab
  left the session running. `kitty @ --to` worked without Kitty's environment variables.

Not tested: phone pushes with Remote Control on; `--interrupt` by Escape; reopening with `--resume` in tmux; the
real orchAgent hooks end to end.

## Left to the builder

Module layout, status bar styling, how attachment is detected, and test structure. Existing tests must pass, and
each trigger, the attached hold and the new floor need tests of their own.
