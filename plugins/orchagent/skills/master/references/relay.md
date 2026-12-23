# Delivering dashboard requests (`DELIVER <id>`)

1. `orch relay show <id>`. Skip anything not `queued`.
2. If `compose` is true, write a **briefed message** (see "Messages to children" in the skill) around `userText` and
   send it to `sessionId` with send_message. Otherwise (Pause & report, notices) send `message` as printed.
3. Run `orch relay mark <id> delivered <how> --sent -` with exactly what you sent on stdin, or `failed <error>`.

For `launch_desktop`, follow the `how` steps it prints.
