---
name: delegate
description: Use when the user tells the master to decide something by itself for a project ("for demo-app, merge wip branches yourself", "you can approve pushes to feature branches in X"), asks what standing permissions exist, or wants one revoked.
---

# Delegations: the user's standing decisions, per project

A delegation records something the user lets the master decide without asking. The master and the
offline judge read every delegation's text; a delegation can also lift named **floor** categories for one
project, which is the only way the floor ever opens.

## Record

```
orch delegate <project> "<rule, in the user's words>" [--allow-floor push,deploy]
```

- Use the user's own words for the rule. Don't widen it ("pushes to wip branches" is not "pushes").
- Add `--allow-floor <category>` only when the user clearly meant to let the master approve that floor
  category for this project. Categories: push, deploy, sudo, secrets, delete-outside, default-branch,
  global-config (as named in the active policy). If unsure, record without it and ask.
- A delegation that lifts the floor applies to every matching request in that project, so restate the
  scope back to the user and suggest a narrower rule if theirs is broad.

**Always echo the stored rule back**, e.g.: "Stored d3 for demo-app: 'merge wip branches yourself'
(lifts: none). Revoke any time with `orch delegate --revoke d3`."

## List and revoke

- `orch delegate --list [project]`: show them (also on the dashboard's Pending tab).
- `orch delegate --revoke <id>`: remove one, then confirm which rule is gone.

## Red flags

| Thought | Reality |
|---|---|
| "They said 'handle it', I'll lift the push floor" | Lift a floor category only when the user named that kind of action. |
| "I'll phrase the rule more generally" | Store the user's words. Broader rules are the user's call. |
| "No need to confirm" | Always echo the stored rule and its id. |
