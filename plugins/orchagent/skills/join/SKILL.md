---
name: join
description: Use when the user says "join orchAgent", "let orchAgent manage this session", runs /orchagent:join, or asks to stop orchAgent managing this session.
---

# Join (or leave) orchAgent

0. **Acknowledge first, before any tool call:** one line, "Joining orchAgent…". The user typed the
   command and should see at once that it took.
1. Pick a 2–5 word name for this session's task, from the work in progress or the name the user gave.
2. Run `orch join "<name>"`. It prints a title hint, `<project>: <name>`; rename the session to it if
   you can (otherwise tell the user the hint).
3. Run `orch status "<what this session is doing now>"`.
4. Load the `orchagent:managed-session` skill and follow it from now on.
5. If `orch join` printed a `Permission mode:` line, pass it on. Then tell the user in one line that the session is managed: questions and permission prompts now go to the
   master first (in auto mode, what it blocks goes to the user), and messages arrive at turn boundaries.

If `orch` says orchAgent isn't set up, use the `orchagent:setup` skill first.

To leave: ask the user to type `! orch leave` themselves (a session can't unenroll itself: `orch leave` from a tool call is a floor, so it goes to the master). Then tell the user the session is no longer managed (normal prompts again).
