# orchagent

Mission Control for Claude Code. One **master session** supervises many **project sessions**: it
watches their progress, answers their questions, and decides their permission prompts within a policy
you control, escalating to you only when it should.

Status: under construction (v0.2.0). Linux only (systemd user services). GPL-3.0.

## Install

```
/plugin marketplace add mpengellyCA/orchagent
/plugin install orchagent@orchagent
```

Then run `/orchagent:setup` once on each machine, and `/orchagent:master` in the session that will be
the master.

Full documentation lands with the first release; the design is in `docs/specs/`.
