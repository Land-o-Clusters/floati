# Roadmap

<!-- DRAFT-OPUS 2026-12-11 -->

## Floati 0.2.3 · 2026-12-11

### What you can do on macOS

- **Keep a local work log.** [Install from the tagged source](../README.md#start-here),
  create a solo fleet, add work and inspect it on the board. No wake hook is required.
- **Hand work to another seat on this machine.** Send a commit, read the
  inbox and check the receipts. Acknowledgment means the recipient saw the
  message. Recording that they acted takes a separate step.
  [Ask a question](../tests/test_net_ask_1.py) when you need a reply.
- **Wake a waiting seat.** Enable the hook for its workspace, trust it and
  arm the waiter. Check the [capability matrix](capability-matrix.md) for
  your harness and the [known limits](../README.md#what-is-still-wrong).
- **Reverse a signed update.** With active channel consent, use
  `update rollback --to SHA` with `--destination`, `--channel` and
  `--idempotency-key`. Use the last apply receipt’s `previous_source_sha`.
  The [updater](../tests/test_u1_rb.py) checks that the signed index lists it.
- **Remove the tool.** Preview the [uninstall](../README.md#how-it-holds-up)
  before applying it. Floati keeps your ledgers, unrelated files and the
  records listed in the receipt.

### What still needs proof

- A timed, unaided quickstart and a full uninstall check from the published
  release on clean macOS and Linux accounts. Linux runs in CI. macOS is the
  supported platform. [Package checks](../scripts/check-pypi-package.py)
  cover a wheel. PyPI publication is pending.
- Cursor’s live timeout across a mail follow-up and
  [OpenCode session resume under Floati after lease expiry](evidence/conformance/C3-opencode-issue16-2026-10-25.md).
  Codex has a known limit. Once the Stop window closes,
  [another turn is required](https://github.com/Land-o-Clusters/floati/issues/15).
  [Worker teardown](../README.md#worker-teardown) still needs a comparison
  with a fresh session after skipping teardown.
- Idle cost with several waiters and the first send after a long history.
  [Earlier measurements](../CHANGELOG.md#020--2026-11-26) cover narrower cases.
- [Cross-machine operation](../tests/test_cross_optin.py) remains off by
  default while the installed peer connection awaits qualification.

## History · September 2026

The [September plan](https://github.com/Land-o-Clusters/floati/blob/v0.2.3/docs/ROADMAP.md)
proposed rollback and investigation of a missed Ctrl-C
in `watch`. Rollback now ships. [Watch tests](../tests/test_watch.py)
cover a parent process that ignored the interrupt.

That plan also called for hook trust and confinement checks, an operator’s
scan before each publication, Linux qualification and a possible move to
public development. The [Codex MCP run on September 5](evidence/conformance/M4-codex-mcp-leg-2026-09-05.md)
exercised five operations and left Doctor health unmeasured.

For commands available then, including node drain, role transfer, seat
boarding and chart timings, see the [command index](../AGENTS.md) and
`floati describe --json`. The [capture manifest](demo/tui/manifest.json)
records the board examples.
