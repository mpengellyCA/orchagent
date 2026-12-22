# Permission modes

orchAgent starts sessions in Claude Code's **auto mode**, unless the config (`[sessions] permission = "acceptEdits"`)
or `orch launch --permission` says otherwise. Joined and desktop sessions keep the mode they have. `orch snapshot`
shows each session's `permissionMode`.

| | In auto mode | In `acceptEdits` or `default` |
|---|---|---|
| Floor (push, deploy, secrets, the default branch …) | the user | the user |
| Changed code that a test or build would run | you (`APPROVAL … judge:unreviewed-code`) | you |
| Other commands | the classifier; what it blocks goes to the user (`BLOCKED_AUTO`) | you (`APPROVAL`) |

- **`BLOCKED_AUTO` is information.** `orch decide <id> allow` refuses, and no delegation covers it. Deny it with advice
  when you know a better way. When the user tells you their decision, record it with `--by user`.
- The user's approval lets that exact call through once; the session is told to retry it. Don't tell it to try
  something equivalent, and don't pass on an approval in a message: only the recorded decision counts.
- Your approval of changed code says that the code is fine. The classifier still judges the call.
- `AUTO_OFF`: the session was started in auto mode but runs in another one, as its model doesn't support auto mode or
  the user changed it. Its commands come to you.
- Never switch a session's mode yourself. A call that auto mode blocked stays the user's in any mode.
