# orchagent

Mission Control for Claude Code. One **master session** supervises many **project sessions**. It hands them
your work, watches their progress, answers their questions and decides what it may within a policy you
control. What only you can settle is brought to you.

Version 0.3.0. Linux only (systemd user services). GPL-3.0.

## What you need

- Claude Code and Python 3.11 or later.
- tmux, recommended. Without it, sessions run with `claude --bg`.
- `notify-send`, for desktop notifications.
- Kitty, optional, so that each session opens in a tab.

## Install

```
/plugin marketplace add mpengellyCA/orchagent
/plugin install orchagent@orchagent
```

Then, once on each machine:

1. Run `/orchagent:setup`. It writes the config and installs the `orchagent` command in `~/.local/bin`.
2. Let it run `orch service install`. These services run the dashboard (`http://127.0.0.1:7420`), deliver
   messages, send notifications and open tabs.
3. Type `orchagent` in your terminal to start the master. You can also run `/orchagent:master` in a session.

Setup also lists what it doesn't find of tmux, `notify-send`, `systemctl` and Kitty.

For Kitty tabs, put this in `kitty.conf`, restart Kitty and start the master inside it:

```
allow_remote_control socket-only
listen_on unix:${XDG_RUNTIME_DIR}/kitty
```

## Using it

Tell the master what you want done. It does no project work itself: it gives each job to a session, starting
a new one for independent work, follows it and reports back. Run `/orchagent:join` in a session of your own
to have it managed too.

Sessions that orchAgent starts run in its own tmux server and keep running between messages. A message
reaches an idle session at once and a busy one when its turn ends. While you are looking at a session,
nothing is typed into it. With Kitty, each session opens in a tab of its own, which doesn't take the focus. You
can close the tab: the session goes on. A session that reported done and wasn't used for two hours is closed, and
so is its tab; the next message reopens it.

`orch` is on the `PATH` only inside Claude Code. In your terminal, use `orchagent`:

| Command | Does |
|---|---|
| `orchagent` | start the master, from any folder |
| `orchagent --continue` | continue the master's last conversation |
| `orchagent -- --model opus` | pass options to `claude` |
| `orchagent attach <name>` | open a managed session in this terminal (any terminal) |
| `orchagent pending` | list what is waiting |
| `orchagent decide <id> allow` or `deny` | decide a request yourself (`--version <n>` if it changed) |
| `orchagent answer <id> "<text>"` | answer a question yourself |

The master runs in `<state_dir>/master`; Claude Code asks once whether you trust that folder. A second master
isn't started while one runs (`--force` overrides).

## When a session needs you

That is: the master passes something on to you, a call needs your approval and the master hasn't settled it
in a minute, a session reports that it is blocked or stops at Claude Code's trust question, or the master is
offline and something is waiting.

- If you aren't looking at the session, you get one desktop notification, and the request opens in its Kitty tab.
- If you are looking at it, its status bar says `p42 needs you: F8`. If you leave it undone for a minute, you
  get a notification.

The **request screen** shows the full command, the rule and the reason over the session. It opens in the tab,
or with F8 inside the session. `a` approves once (on the last page), `d` denies with a reason, `s` goes to the
session, `q` leaves it for later. A question takes an option number, or `t` to type. The screen ignores keys
for its first second. You can also use the dashboard.

Or tell the master. It records what you said with `orch user-decide` or `orch user-answer`. orchAgent then asks
you to confirm it, in a prompt that says what Yes does and shows the request. Feedback isn't recorded as a decision:
the master passes it on, and the request stays open until you say yes or no. The prompt guards against the
master's mistakes. It is not a barrier against a process that works around it on purpose.

## What gets checked

Sessions that orchAgent starts run in Claude Code's **auto mode**. Its classifier checks ordinary calls.
orchAgent keeps its own rules on top:

- Some calls are never allowed.
- Some need you: pushing, committing to or merging into the default branch, deploying and publishing, sudo,
  reading secrets, deleting outside the repo, changing global configuration.
- Tests and builds that would run flagged changes the session made go to the master for review.

**What the classifier blocks comes to you, not to the master.** The master may only deny it, with advice.

Your approval of such a call, or of one that needs you, covers that one call: from the same folder and branch,
with the files it names unchanged, within 24 hours. Otherwise you are asked again.

A delegation ("for demo-app, merge wip branches yourself") lets the master decide some of these for one
project. Joined and desktop sessions keep the permission mode they have. In a mode other than auto, the master
decides what would go to the classifier.

## Configuration

`~/.config/orchagent/config.toml`, written by `orch setup`. Your own policy rules go in
`<policy_dir>/policy.toml`; the shipped rules apply underneath.

| Key | Default | Meaning |
|---|---|---|
| `user_name` | your login name | how sessions refer to you |
| `workspace_roots` | `["~/Projects"]` | sessions under these report live state |
| `trust_roots` | `[]` | folders under these are marked trusted in Claude Code when a session is started there; `orchagent setup` asks |
| `state_dir` | `~/.local/share/orchagent` | orchAgent's state |
| `policy_dir` | `state_dir` | holds `policy.toml` and `delegations.json` |
| `port` | `7420` | dashboard port |
| `claude_bin` | `claude` | the Claude Code program |
| `remote_control` | `false` | launched sessions turn on Remote Control (`orch launch --rc` for one) |
| `[sessions] permission` | `"auto"` | or `"acceptEdits"`: the master decides commands |
| `[terminal] open_tabs` | `"auto"` | each session opens in a Kitty tab; `"needed"`: only one that needs you; `"off"`: none |
| `[notify] push` | `false` | the master also sends push notifications through the Claude app |
| `[gate] hold_seconds` | `45` | how long a request waits for the master |
| `[gate] interactive_hold_seconds` | `hold_seconds` | the same, in a session you sit at |
| `[gate] presence_seconds` | `300` | if you typed in a session this recently, you get its normal prompt |
| `[gate] master_stale_seconds` | `120` | a master silent this long counts as offline |
| `[gate] rearm_grace_seconds` | `20` | the same, after its event follower ended |
| `[gate] stall_minutes` | `10` | idle with work left this long is reported as stalled |
| `[gate] stall_repeat_minutes` | `30` | how often that is repeated |
| `[gate] checkin_minutes` | `20` | how often the master looks at a long turn |
| `[gate] judge_model` | `"haiku"` | decides routine requests while the master is offline |

The two hold times don't apply to a call that auto mode asks you about, after it has paused. That one is held
for about 70 seconds.

## More

Upgrading: see [CHANGELOG.md](CHANGELOG.md). Designs are in `docs/specs/`; decisions and known limits in
[docs/plans/IMPLEMENTATION-NOTES.md](docs/plans/IMPLEMENTATION-NOTES.md).
