# Permission modes

orchAgent starts sessions in Claude Code's **auto mode**, unless the config (`[sessions] permission = "acceptEdits"`)
or `orch launch --permission` says otherwise. Joined and desktop sessions keep the mode they have. `orch snapshot`
shows each session's `permissionMode`.

| | In auto mode | In `acceptEdits` or `default` |
|---|---|---|
| Floor (push, deploy, secrets, the default branch …) | the user | the user |
| Floor that a delegation lifts for this project | you (`APPROVAL … (delegated:d3)`) | policy allows it |
| Changed code that a test or build would run | you (`APPROVAL … judge:unreviewed-code`) | you |
| Other commands | the classifier; what it blocks goes to the user (`BLOCKED_AUTO`) | you (`APPROVAL`) |

- **`BLOCKED_AUTO` is information.** `orch decide <id> allow` refuses, and no delegation covers it.
  Until the user decides, each retry is refused; after a denial, a retry asks the user again. Deny it with advice
  when you know a better way. When the user tells you their decision, record it with
  `orch user-decide`; they are asked to confirm it. Only the plain
  command works, alone in its call, with their words in quotes and no `$`, backtick or backslash. Never pass `--by user`: it is refused.
- **`APPROVAL … (delegated:d3)`**: without that delegation it would be the user's. Read its words (`orch delegate --list
  <project>`) and approve only what they cover; escalate the rest. Approve once. If the delegation is revoked before the
  retry, the call is the user's again. A command that mixes such a part with one that isn't plainly allowed is refused:
  the session is told to run the delegated command by itself.
- The user's approval lets that exact call through once, within a day, from the same folder and branch and with the
  files it names unchanged; else the user is asked again. If a file changes while the request is open, `orch pending`
  shows a new version and why: tell the user, then approve with
  `orch user-decide <id> allow --version <n>`. The session is told to retry it. Don't tell it to try
  something equivalent, and don't pass on an approval in a message: only the recorded decision counts.
- Your approval of changed code says that the code is fine. The classifier still judges the call.
- `AUTO_OFF`: the session was started in auto mode but runs in another one, as its model doesn't support auto mode or
  the user changed it, for more than a minute or a turn. Its commands come to you. Or auto mode's check doesn't answer,
  or the conversation is too long for it (somebody must run /compact there): calls fail meanwhile, and nobody has to
  approve them.
- Never switch a session's mode yourself. A call that auto mode blocked stays the user's in any mode.
