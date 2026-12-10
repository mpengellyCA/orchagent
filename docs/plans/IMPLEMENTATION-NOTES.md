# Implementation notes

Decisions taken while implementing `2026-12-10-orchagent-plugin.md`, where the plan was silent,
ambiguous or wrong. Each entry: what was decided, and why.

## Task 1 (spike)

- Not run by the implementer; it needs a human. `gate.interactive_hold_seconds` defaults to
  `gate.hold_seconds` until the spike result says otherwise.

## Task 2

- The spec and plan are **copied** into `docs/` (originals stay in the old install) and the copies are
  scrubbed of personal details (user name, old install path, project names), since the repo must hold
  no personal data. The old install path is written `<old-install>`.
- `scripts/privacy_check.py` with no arguments scans `git ls-files`; it also checks file *names*
  (relative to the repo). It never echoes a term, only its index in the denylist, so CI logs stay clean.
  A missing denylist is a warning (exit 0), so contributors without one can still push.
- The marketplace manifest got a `metadata.description` and the plugin an `author`, to silence
  `claude plugin validate` warnings.
