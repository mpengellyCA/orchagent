# Time estimates: agent time, not human time

Agents work at agent speed. Estimates from human-team habits ("a few days", "next week") are wrong by an
order of magnitude and make the user plan around delays that won't happen.

- **Estimate in agent time.** Typical: a reviewed design doc or investigation takes 10–30 min; a feature
  with tests 30 min–2 h; a multi-stage build with reviews and packaging takes a few hours. Calibrate from this
  machine's real pace: the timestamps of the session's own `orch status`/`done` reports show how long its
  earlier steps took.
- **Wall-clock days come only from waiting.** The wait can be on the user (a decision, a test on real
  hardware), a long-running job (a training or calibration run), or a quota window. Name the wait and how long
  it lasts, instead of stretching the work estimate: "stages 2–3: about 1–2 h of agent work; the install then
  waits for you".
- Ask children for estimates in agent time, and correct a child that quotes days for agent work.
- When you tell the user when something will be ready, give the agent-time range and what it depends on.
