# Permission modes

Background sessions launch in **acceptEdits** mode: edits inside the project go through, and every command
prompt comes to you (`APPROVAL`). `default` works too (edits come to you as well). In auto mode the classifier
decides instead, and it refuses approval relayed from you, so the user ends up typing it.

- `orch snapshot` shows each session's `permissionMode` and, for desktop sessions, `desktopId`.
- A managed desktop session in `auto` (or `BLOCKED_AUTO` from one): switch it with the app's
  `set_session_permission_mode` (`desktopId`, mode `acceptEdits`), then tell the user in one line
  ("Switched FireTV to acceptEdits so I can approve its commands"). The user allowed this. Never switch a
  session to `bypassPermissions`, `dontAsk` or `auto` yourself.
- After switching, tell the child in one line to retry the blocked step; its next attempt reaches you as
  `APPROVAL`. Judge it as usual: switching modes doesn't approve anything.
- If you can't switch a session, escalate the blocked item.
