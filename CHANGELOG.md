# Changelog

## 0.2.4 (2026-12-12)

- **Bug fix:** prompts that Claude Code injects are no longer treated as the human: background-task completions,
  cross-session and agent messages, monitor events, reminders and webhook payloads. Before this, a
  `<task-notification>` could mark a pending `orch ask` question "answered in session" and open the presence
  window. Typed slash commands still count as the human.
- Time estimates are in agent time. The master and the project sessions estimate minutes to hours from
  measured pace, and name waits on the user, hardware or long jobs separately, instead of "a few days".

## 0.2.3 (2026-12-12)

- **The master briefs messages instead of forwarding them bare.** It quotes the user's words exactly, then adds their
  intent, the context the session lacks, and a concrete ask, with no added scope or permissions. `orch relay show` returns
  `userText` and `compose`. `orch relay mark … --sent -` records what was actually sent, and the dashboard shows it
  under the delivered request. Children treat the quote as the source of truth.

## 0.2.2 (2026-12-12)

- A `once` grant follows a background session across a resume. Resuming a `claude --bg` session to deliver mail
  gives it a new session id; the gate's decision lookup, open-request dedup and child notices now match the
  session's earlier ids too, so the child's retry uses the grant instead of filing a new request in a loop.

## 0.2.1 (2026-12-11)

- The event producer is now a systemd service, `orchagent-watch.service` (`orch watchd`), writing
  `events.stream`. The master's `orch watch` follows the stream from a cursor. In the desktop app it runs under
  the Monitor tool and is re-armed with `--resume`, losing and repeating nothing.
- A re-arm gap of up to 20 s doesn't count as the master being offline (`gate.rearm_grace_seconds`).
- `orch service install` restarts the units, so updates take effect.
- SessionStart only repairs a dangling `state_dir/current` link, and only from an installed copy.

## 0.2.0 (unreleased)

- First release as a standalone marketplace plugin: permission gate (short hold, then queue), `orch ask`,
  delegations, `orch watch` event stream, `orch snapshot`, dashboard Pending tab, config file instead of
  hard-coded paths.
