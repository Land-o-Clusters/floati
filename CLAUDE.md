@AGENTS.md

<!-- Claude Code reads this file; Codex reads AGENTS.md directly. Everything that is not
     Claude-specific belongs in AGENTS.md so both tools obey one text. -->

## Claude Code specifics
- The wake machinery described in `AGENTS.md` is installed per seat, not per checkout.
- `.claude/settings.json` denies release tags and pushes, public export, direct bus edits,
  destructive commands targeting the owner's bus, and edits to itself or `scripts/check.sh`
  (ask the owner to change them). Global hooks run `scripts/check.sh` before a session
  that edited files may stop. The full artifact gate is `python3 -m floati.selftest`.
- When a managed gateway refuses with an exit-64 `*_APPROVAL_REQUIRED` line, surface the
  refusal verbatim and stop; never retry through another runtime.
