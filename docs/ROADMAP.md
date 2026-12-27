# Roadmap

What you can do with Floati 0.3.0, and what is open.

## On one machine

- **Five faults of 0.2.4 are repaired,** in mail, the live board, two hooks and the
  support bundle. The [changelog](../CHANGELOG.md) says what went wrong.
- **Hand work to another agent.** Send it a commit. Receipts show what was
  delivered and read. [Start here](../README.md#start-here)
- **Ask a question.** You get an answer, a decline or a timeout. [Ask tests](../tests/test_net_ask_1.py)
- **Wake an agent when mail arrives.** You turn this on for each session. What works
  depends on the tool: see the [capability matrix](capability-matrix.md).
- **Keep a work log** and look at it on the board. This needs no agent and no hook.
  [First record](../README.md#install-from-a-source-checkout)
- **Take back the last signed update** with `floati update rollback`. It needs your
  active consent for the channel, `--destination`, `--channel`, `--idempotency-key`, and
  `--to` with the `previous_source_sha` from the update's receipt. [Rollback tests](../tests/test_u1_rb.py)
- **Remove Floati.** Your messages and receipts stay. [How to leave](../README.md#leave-the-demo)

## Early: between two machines

An agent on one machine can ask an agent on another and get the answer back. It is off
until a person turns it on for one Floati folder on each machine and pairs the two. Both
need macOS or Linux and an install from a source checkout. The [guide](CROSS-MACHINE.md)
has the setup, and its [limits](CROSS-MACHINE.md#limits) say what has been tried.

## What needs proof, and known limits

- **Linux** runs the test suite. macOS is the supported platform.
- **Codex** needs a new turn when its time to wait for mail is over. [Known limits](../README.md#what-is-still-wrong)
- **The Cursor hook** works only in the workspace where you installed it.
- **OpenCode:** resuming its own session under Floati after a lease has ended is not measured. [Results](evidence/conformance/C3-opencode-issue16-2026-10-25.md)
- **A full inbox is slow.** 500 unread messages took about 18 seconds on one busy Linux machine. [Measurement](evidence/conformance/inbox-unread-cost-2026-12-22.md)
- **Not measured:** what several waiting agents cost while nothing happens, the first send after a very long history, and Cursor's time limit when more mail arrives.

The README has [the full list](../README.md#what-is-still-wrong).
