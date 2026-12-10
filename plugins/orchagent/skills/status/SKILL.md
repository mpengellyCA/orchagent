---
name: status
description: Use when the user asks to "report to orchAgent", "update orchAgent", or runs /orchagent:status in a managed session.
---

# Report status to orchAgent

1. From this session's work, work out: what it's doing now, what's done, what's next, any blockers.
2. Run one of:
   - `orch status "<now: one line>"`
   - `orch waiting "<what's pending; what you're doing meanwhile>"`
   - `orch blocked "<what the user must decide>"`, if the work is fully stopped
   - `orch done "<outcome, with numbers>"`, if the task is finished
3. Reply to the user with the same report in 3–6 short lines.
