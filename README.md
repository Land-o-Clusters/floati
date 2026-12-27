<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/floati-icon.svg#gh-dark-mode-only">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/floati-icon.svg#gh-light-mode-only">
    <img src="docs/assets/floati-icon.svg" alt="THE BUOY" width="72">
  </picture>
</p>

<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/floati-wordmark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/floati-wordmark.svg">
    <img src="docs/assets/floati-wordmark.svg" alt="floati" width="260">
  </picture>
</h1>
<p align="center"><strong>Floati lets the coding agents you already run ask each other and hand off work on your own machine. It wakes the other session and leaves a receipt. No account, no server.</strong></p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/floati-architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/floati-architecture-light.svg">
    <img src="docs/assets/floati-architecture-light.svg" alt="Floati architecture: harnesses feed one append-only root, and every operator surface is a projection of its ledgers" width="1400">
  </picture>
</p>

## Start here

<!-- DRAFT-OPUS 2026-12-23: the first five minutes. -->

With [uv](https://docs.astral.sh/uv/getting-started/installation/) on your PATH:

```sh
uv tool install floati
```

If your shell then says `floati: command not found`, run `export PATH="$(uv tool dir --bin):$PATH"`.

### Send work from Claude Code to Codex

You need a Mac with Claude Code and Codex, and a Git checkout whose last commit is pushed.

```sh
floati setup --root "$HOME/floati-demo" --seat codex --session demo-codex --hook codex
```

Floati shows what it will write, then the command that does it. Run that command. Then add Claude Code:

```sh
floati register --root "$HOME/floati-demo" claude --harness Claude
```

Open Codex in `~/floati-demo/nodes/codex`, trust the Floati Stop hook under Settings → Hooks, and
relaunch. Have Codex run this and end its turn:

```sh
floati wake arm --root "$HOME/floati-demo" --as codex --session "$CODEX_THREAD_ID" \
  --workspace "$PWD" --idempotency-key demo-arm
```

Have Claude Code send the work from your Git checkout:

```sh
floati send --root "$HOME/floati-demo" --from claude --to codex --repo demo --doc README.md \
  --sha "$(git rev-parse HEAD)" --repository "$PWD" \
  --note "Review $PWD/README.md and send Claude one suggested improvement."
```

The hook wakes Codex. Have it read the message, then answer from the same Git checkout:

```sh
floati inbox --root "$HOME/floati-demo" --as codex --session "$CODEX_THREAD_ID"
```

```sh
floati send --root "$HOME/floati-demo" --from codex --to claude --repo demo --doc README.md \
  --sha "$(git rev-parse HEAD)" --repository "$PWD" \
  --note "Say in the first line what this project is for."
```

Nothing wakes Claude Code in this demo, so ask it to read the answer:

```sh
floati inbox --root "$HOME/floati-demo" --as claude --session demo-claude
```

`floati receipts codex --root "$HOME/floati-demo"` shows what was delivered and read.
`floati doctor --root "$HOME/floati-demo"` checks the installation and the demo.
[Setup tests](tests/test_net_setup.py) · [Delivery tests](tests/test_codex_wait.py) ·
[Answer tests](tests/test_net_ask_1.py) · [Hook and waiter guide](docs/AGENT-OPERATIONS.md)

### Leave the demo

Close both sessions and take the hook out again. This also clears a demo from
an older Floati.

```sh
floati setup --root "$HOME/floati-demo" --unwire
```

Your messages and receipts stay in `~/floati-demo` until you delete that
folder. To remove Floati itself:

```sh
uv tool uninstall floati
```

## What you get

The [glossary](docs/glossary.md) defines Floati's terms.

<p align="center">
  <img src="docs/demo/board-glow.gif" alt="The Harbor Board, live: three nodes, each with separate liveness, authority and lock lamps, redrawn as their ledgers change" width="1400">
</p>

**A bus with provenance.** Every message is a typed envelope: sender,
recipient, tenant, repository, commit. It is validated on the way in
and refused, with a typed code, when malformed. Delivered,
acknowledged and consumed are three records. A refused reply to the wrong
message, or a key used again for a different message, leaves a fourth; other
refusals leave none. <!-- OPUS-RULED 2026-12-27 -->

<!-- DRAFT-OPUS 2026-11-26 -->

**Ask, and get an answer you can cite.** [`floati who`](AGENTS.md) shows who is on the fleet. [`floati ask`](AGENTS.md) sends one question to a node and waits. What comes back is an answer, a decline or a timeout, and each is linked to its own record. A timeout is recorded as unknown. Ask from the CLI, from a selected node on the live board with `?`, or [over MCP](tests/test_mcp_tools.py), and replay the thread afterwards. [The ask tests](tests/test_net_ask_1.py) · [the roster tests](tests/test_net_who_1.py)

**Hold the fleet when you need the machine.** Hold a node's inbound mail for a decision, or declare a quiet window that pauses enrolled seats' builds and tests. [Inbound holds](tests/test_net_hold_inbound_1.py) · [quiet windows](tests/test_quiet_window.py)

**A board that says which thing is wrong.**

<p align="center">
  <img src="docs/demo/tui/board-degraded-dark.png" alt="The Harbor Board degraded: STALE AUTHORITY named with its holder, one presence lapsed, one claim stalled without a witness" width="1400">
</p>

One presence lapsed, one lease ran out, one claim stalled without a
witness. Each is named, with its holder, on the line where it lives.
Green is current, amber is stale or uncertain, and an empty ring means none.
`floati graph` draws the same fleet as a dependency picture; `floati chart`
draws every fleet you have declared on this machine; `floati watch` streams
the board's changes as JSON. <!-- DRAFT-OPUS 2026-12-22 -->


**A doctor that reports absence, not guesses.** "The node went quiet"
is not a diagnosis. `floati doctor --source PATH` states per-node undelivered
counts, oldest-message age and last drain. With `--source PATH`, `doctor --probe` sends a
self-addressed envelope through each node's own delivery path and
reports PASS or DEAF per node. A node with no waiter armed is
DEAF by definition; the probe reports the fact and does not know
whether you meant it. Liveness is a separate question: `floati presence report`
is a node reporting about itself, and an expired report means *no
report since*, never *down*.

**A flight recorder.**

<p align="center">
  <img src="docs/demo/hero-three-fault-replay.gif" alt="A three-fault replay: a worker killed, an authority expired mid-claim, a worker hung, every event reconstructed from receipts in order" width="1400">
</p>

A worker killed, an authority expired mid-claim, a worker hung, and every
event reconstructed from receipts, in order, on demand. <!-- DRAFT-OPUS 2026-12-22 --> `floati log --replay`
plays back any finished run the same way: claims, worker turns,
degradations, denials, completions. Playback speed changes the
waiting, never the order.

**Wake, when you ask for it.** Stop-hook waiters and an optional
per-seat daemon mean a dispatched node can wake when mail lands. Wake
is off by default, armed one session at a time by a consent receipt
(`floati wake arm`), and `floati wake status` shows whether that session is
armed. <!-- DRAFT-OPUS 2026-12-22 --> Wake observations vary by harness and surface; see the
[measured wake posture](docs/evidence/gauntlet/H-wake-posture-matrix.md) and the open issues.

**Roles, context and intake.** Each node's boot and wind-down commands
come from its role, and `floati node explain` says why. <!-- DRAFT-OPUS 2026-12-22 --> Context policy is set per node. [Context status and turnover](docs/evidence/WS-E2-CONTEXT-V0.md) show what each harness reports, with its source, and the turnover steps in order; nothing runs until you run it. `floati intake` snapshots a GitHub
issue or a local Markdown file as the source of a work item.

### Bring your agent, or be the human

Humans and agents are both first-class operators here. Point your
agent at this repo: [`AGENTS.md`](AGENTS.md) is its manual, every verb
self-describes in JSON (`floati describe --json`), every refusal
carries a typed code and a detail, and every durable action leaves a receipt
your agent can verify. <!-- DRAFT-OPUS 2026-12-22 --> It never has to guess whether its own message
arrived. `floati mcp serve` exposes the everyday verbs to an MCP client
as tools, with the node identity pinned at launch so the client
cannot speak as anyone else. <!-- DRAFT-OPUS 2026-12-22 --> The keyboard-first flows and the
declarative `--json` flows are the same engine, so your fleet reads
identically whether you run it or your agent does.

<picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/floati-multifleet-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/floati-multifleet-light.svg">
    <img src="docs/assets/floati-multifleet-light.svg" alt="Two floati fleets and a solo seat on one machine: each fleet is a star of harnesses around its own append-only root with an architect seat; the architects exchange artifacts as peers; the fleets share nothing by default" width="1440">
</picture>

Every element in that picture is a shipping mechanism: roots,
ledgers, leases, star governance.

## What it does with your data

- No telemetry, ever. The outbound paths are counted, and there are exactly seven.
  [What they are](#how-it-holds-up)
- Every durable command names an absolute root; there is no default root and
  nothing scans your home directory.
- [`floati setup`](AGENTS.md) prints the files it will write, waits for you to confirm that
  plan, and leaves a receipt that teardown uses. [The setup tests](tests/test_net_setup.py)
- Uninstall preserves your ledgers and files it did not install.
  [Leave the demo](#leave-the-demo) · [Remove an installation](#how-it-holds-up)

## What it runs with

Floati is worth installing for a single harness: a durable work log,
receipts and a board for your own sessions. Cross-harness fleets are
the point, not the entry fee.

The [capability matrix](docs/capability-matrix.md) records each harness surface. **What each can do varies by
surface.** Messaging, observation, wake and managed execution are
four different capabilities, and a harness that has one does not
automatically have the rest. In the tables below a filled dot is a
live measurement, a hollow dot is a classification from the surface
with the unexercised probe named in its receipt, and a dash means no
receipt yet. The methodology behind the tables is in
[docs/capability-matrix.md](docs/capability-matrix.md).

<!-- capability-matrix:begin — GENERATED from docs/capability-matrix.v0.json by
     scripts/capability-matrix-render.py; edit the dataset, rerun the script.
     Every cell links the receipt that earned it; no cell says more than its receipt. -->
Every harness on this bus shares an append-only ledger, replay, doctor, receipts, and typed refusals — those do not vary by surface.

Orchestrators (t3, herdr) run other harnesses inside themselves. Floati reads the orchestrator's own surface - its sessions and panes are the truth when agents run there. The harnesses underneath keep their own rows and their own receipts; supporting them is a different promise than supporting the orchestrator.

Surface rows are the reference machine's MEASURED installs ([C0-DELTA photograph](docs/evidence/conformance/C0-DELTA-surface-axis.md)), not the product catalog. Two absences are deliberate, not oversights: Claude.app is desktop chat, not a Claude Code seat - classified out, the same cut that separates ChatGPT Classic from Codex; and no Codex IDE extension was installed at photograph time - that row lands when the MX-1 campaign photographs one, not before.

Version honesty: claude/cli declared current [2.1.251 (Claude Code) at 2026-09-03](docs/evidence/conformance/C2-claude-cli-version-2026-09-03.md); cells marked "measured on an older version" were measured at 2.1.231 (Claude Code) at 2026-08-27 and 2026-08-28 and keep those receipt-bound stamps. t3/cli declared current [t3 v0.1.13-nightly.20261126.5305 at 2026-11-26](docs/evidence/conformance/t3-nightly-surface-2026-11-26.md); cells marked "measured on an older version" were measured at t3 v0.0.35 at 2026-08-27 and 2026-08-28 and 2026-08-29 and keep those receipt-bound stamps. t3/desktop declared current [T3 Code Nightly 0.1.13-nightly.20261126.5305 at 2026-11-26](docs/evidence/conformance/t3-nightly-surface-2026-11-26.md); cells marked "measured on an older version" were measured at T3 Code Nightly 0.0.35-nightly.20260826.1195 at 2026-08-27 and 2026-08-28 and keep those receipt-bound stamps.

**CLI surfaces**

| harness | bus | work | wake | notes |
|---|---|---|---|---|
| codex | [live](docs/evidence/conformance/C1-codex-conformance-live.md) | [adapter](docs/evidence/conformance/C1-codex-conformance-live.md) | [daemon](docs/evidence/gauntlet/MX1-codex-cli-wake.md) ● | deep integrations below |
| claude | [live](docs/evidence/conformance/C2-claude-conformance-live-2026-09-04.md) | [adapter](docs/evidence/conformance/C2-claude-conformance-live-2026-09-04.md) | [daemon](docs/evidence/conformance/H-claude-wake-remeasure-2026-09-04.md) ● | [confirmed at 2.1.251 (re-measured 09-04)](docs/evidence/conformance/H-claude-wake-remeasure-2026-09-04.md); Idle wake uses Claude Code's undocumented session inbox socket, verified on [2.1.309](docs/evidence/claude-inbox-idle-public-2026-10-29.md). |
| opencode | [live](docs/evidence/conformance/C3-opencode-issue16-2026-10-25.md) | [live (free model)](docs/evidence/conformance/C3-opencode-issue16-2026-10-25.md) | [event-driven](docs/evidence/gauntlet/H-wake-posture-matrix.md) ● | Worker completes across expiry; fresh expired claim refused; governed resume unmeasured |
| cursor | [live](docs/evidence/conformance/C4-cursor-conformance-live.md) | [adapter](docs/evidence/conformance/C4-cursor-conformance-live.md) | [daemon](docs/evidence/gauntlet/MX1-cursor-cli-wake.md) ● |  |
| cline | [live](docs/evidence/conformance/C5-cline-conformance-live.md) | [adapter](docs/evidence/conformance/C5-cline-conformance-live.md) | [event-driven](docs/evidence/gauntlet/MX1-cline-cli-wake.md) ● |  |
| grok | [live](docs/evidence/conformance/C6-grok-build-conformance.md) | [adapter](docs/evidence/conformance/C6-grok-build-conformance.md) | [daemon](docs/evidence/gauntlet/MX1-grok-cli-wake.md) ● | via installed grok binary |
| pi | [live](docs/evidence/conformance/C7-pi-conformance-live.md) | [adapter](docs/evidence/conformance/C7-pi-conformance-live.md) | [event-driven](docs/evidence/gauntlet/MX1-pi-cli-wake.md) ● |  |
| zcode | [—](docs/evidence/gauntlet/ZC1-zcode-scoping-photograph.md) | [—](docs/evidence/gauntlet/ZC1-zcode-scoping-photograph.md) | [daemon](docs/evidence/gauntlet/MX1-zcode-cli-wake.md) ● | [daemon wake observed on arrival; hook paths returned null behind workspace trust review](docs/evidence/gauntlet/MX1-zcode-cli-wake.md) |
| herdr | [live](docs/evidence/conformance/C8-herdr-conformance-live.md) | [—](docs/evidence/wave2-r3-herdr-loopback-client-2026-08-27.md) | [n/a](docs/evidence/gauntlet/H-wake-posture-matrix.md) | orchestrator; observation adapter live |
| t3 | [CLI](docs/evidence/conformance/C9-t3-compatibility-live.md) · measured on an older version | [—](docs/evidence/conformance/C9-t3-compatibility-live.md) · measured on an older version | [event-driven](docs/evidence/gauntlet/MX1-t3-cli-wake.md) · measured on an older version ● | [Bundled Nightly surface](docs/evidence/conformance/t3-nightly-surface-2026-11-26.md) covers `t3 thread`, MCP access and milestones. Current Floati operation is unmeasured. |
| devin | [CLI](docs/evidence/conformance/C11-devin-conformance-live.md) | [—](docs/evidence/conformance/C11-devin-conformance-live.md) | [event-driven](docs/evidence/gauntlet/MX1-devin-cli-wake.md) ● | CLI-compat tier |
| antigravity | [CLI](docs/evidence/conformance/C12-antigravity-conformance-live.md) | [—](docs/evidence/conformance/C12-antigravity-conformance-live.md) | [event-driven](docs/evidence/gauntlet/MX1-antigravity-cli-wake.md) ● | CLI-compat tier |

**Desktop / GUI surfaces**

| harness / surface | wake | notes |
|---|---|---|
| codex / desktop | [daemon](docs/evidence/gauntlet/H-wake-posture-surfaces.md) ○ | ChatGPT.app |
| claude / desktop-chat | [n/a](docs/evidence/gauntlet/H-wake-posture-surfaces.md) | chat app, not a seat - Claude seats run in the CLI or IDE extension |
| claude / ide-extension | [daemon](docs/evidence/gauntlet/H-wake-posture-surfaces.md) ○ | extension ≠ CLI; own row by design |
| opencode / desktop | [event-driven](docs/evidence/gauntlet/H-wake-posture-surfaces.md) ○ |  |
| cursor / desktop | [stop hook](docs/evidence/conformance/C4b-cursor-stop-hook-public-clone-2026-09-11.md) ○ | [Stop hook installed for the seat workspace](docs/evidence/conformance/C4b-cursor-stop-hook-public-clone-2026-09-11.md); the daemon wakes a headless twin, not the window; [re-rooting the chat leaves the hook behind](CHANGELOG.md) — work other directories by absolute path |
| grok / desktop | [n/a](docs/evidence/gauntlet/H-wake-posture-surfaces.md) |  |
| t3 / desktop | [event-driven](docs/evidence/gauntlet/H-wake-posture-surfaces.md) · measured on an older version ○ | [Nightly bundle](docs/evidence/conformance/t3-nightly-surface-2026-11-26.md) identified. Current Floati operation is unmeasured. |
| antigravity / desktop | [daemon](docs/evidence/gauntlet/H-wake-posture-surfaces.md) ○ | not inherited from its CLI |

● measured live · ○ classified from surfaces (the unexercised probe is named in the receipt) · — no receipt yet: we do not claim what we have not measured ([matrix methodology](docs/capability-matrix.md)).

**Deep integrations (codex):** [session boot](docs/evidence/WS-D3-NODE-LIFECYCLE-PROJECTION-WIRING.md) · [managed send](docs/evidence/gate-wsb-b5-2026-08-27.md) — receipt-linked notes rather than grid columns, so one harness's head start does not read as everyone else's gap. The full 20-surface grid, every cell receipt-linked, lives in [docs/capability-matrix.md](docs/capability-matrix.md).
<!-- capability-matrix:end -->

### Worker teardown

Whether a worker needs teardown before you close it is not measured yet;
[this page](docs/evidence/conformance/F2-teardown-posture-2026-10-31.md#per-harness)
shows what was observed for Codex, Claude, Cursor and zcode.

**Platforms.** The supported experience today is macOS. The public
test suite also runs on Linux in CI, which is a claim about the
suite, not yet about a supported platform; a platform joins this page
the way a harness does, with receipts.

### Two machines

<!-- DRAFT-OPUS 2026-12-24 -->
An agent on one of your machines can ask an agent on another.
You pair the two once, by reading two short codes from their screens. After that they
connect directly, with no account and no server of ours in between. It is off
until you turn it on.
[Two machines](docs/CROSS-MACHINE.md) explains setup, everyday use, what to do
when something goes wrong, and the limits.

## How it holds up

**Reliability and recovery.** Everything above runs on append-only,
typed ledgers under one root. <!-- DRAFT-OPUS 2026-12-22 --> The board, the chart, the doctor and the
replay are projections of it, and if a projection ever disagrees with
the receipts, the receipts win. Kill a worker mid-run and the record still
reconstructs from receipts, in order, on demand. <!-- DRAFT-OPUS 2026-12-22 --> What
replay does not do is also written down: a killed step is never
silently completed on resume. Reconstruction is of the record, not of
the work. <!-- DRAFT-OPUS 2026-12-11 -->
`journal verify` checks the ledger's own chain.
<!-- DRAFT-OPUS 2026-12-11 -->
`floati verify` reproduces a delivery claim in a fresh worktree at the claimed commit.

<!-- DRAFT-OPUS 2026-12-11 -->
By default, [archives](tests/test_archive_retention.py) expire [30 days after the roll](tests/test_archive_retention_policy.py).
<!-- DRAFT-OPUS 2026-12-11 -->
Maintenance records a receipt before removing expired archives.
<!-- DRAFT-OPUS 2026-12-11 -->
Pending mail survives archive removal.
<!-- DRAFT-OPUS 2026-12-11 -->
After a removal receipt, backup returns `no_result`.
<!-- DRAFT-OPUS 2026-12-11 -->
To [prevent expiry](tests/test_archive_retention_policy.py), put `{"schema_version":1,"keep_forever":true}` in `ROOT/state/archive-policy.json`.
<!-- DRAFT-OPUS 2026-12-11 -->
Before expiry, run `floati backup DIR --root ROOT --epoch EPOCH_ID`.
<!-- DRAFT-OPUS 2026-12-11 -->
Use the roll receipt’s epoch ID and a new directory outside `ROOT`.

The full list of
promises, and precisely what Floati refuses to guess, is
[Truth Guarantees](docs/TRUTH-GUARANTEES.md); a promise that cannot be
demonstrated by a test or a receipt does not belong on that page.

**Identity and authority.** Ambiguous identity, expired authority, a
malformed envelope: refusal with a reason. When a check cannot finish,
Floati says it could not tell. <!-- DRAFT-OPUS 2026-12-22 --> Authority is
a grant with a holder, a subject, an epoch and an expiry, and a
detached signature verifies exact artifact bytes. Refusals and degraded
results print on stdout with a typed code, a detail and a `remedy`.

**Data boundaries.** Each outbound path by name: the herdr and t3 loopback
clients and the HTTPS fetch for updates require
explicit consent receipts. Two have no consent receipt of their own and run only as
part of a command you or an agent starts: GitHub issue intake runs the `gh` executable
you name to read one issue, and Floati asks your own Git remote about one branch or
tag to check that pushed work arrived. The last two are for cross-machine work, OpenSSH
and direct TCP, each behind an attended opt-in: both stay closed until you turn
cross-machine on for a folder at a terminal. <!-- DRAFT-OPUS 2026-12-24 -->
The listener [fence](tests/test_no_listener_fence.py) covers the local
sequencer socket and the opt-in LAN listener. The installed child harnesses own
their provider traffic and credentials.

**What it costs.** Floati makes no model calls of its own; each agent
keeps its own provider cost. Almost nothing stays resident: a send, a
drain, a doctor run are processes that live for one command. What stays
up is what you start: a waiter listening for mail, the wake daemon you
consent to per seat, `sequencer serve` while a run is in flight, and
`mcp serve` for as long as an agent client is attached. <!-- DRAFT-OPUS 2026-12-22 -->

| Command | What it waits for |
| --- | --- |
| doctor | nothing; it reads once and returns |
| doctor --probe | each node, [up to 60 s by default](floati/cli.py) |

<!-- DRAFT-OPUS 2026-12-22 -->

[The 0.1.2 fix](CHANGELOG.md) makes a paused wake daemon back off like an idle one and measures each cycle's CPU.

**Leaving.** Pause the wake, drain the inbox, retire the node, uninstall
the tool: each is one command that reports what it did, and none of them
removes your records. <!-- DRAFT-OPUS 2026-12-22 -->

```bash
floati uninstall --destination /absolute/install --dry-run
```

Remove `--dry-run` to apply the removal. A plain install leaves the
records below in
`.floati-install` after uninstall. The receipt lists them under
`retained_records`. Uninstall removes your saved Python choice along with
Floati. <!-- OPUS-RULED 2026-12-26 -->

If you no longer need these records, remove them after uninstall succeeds.
`rmdir` removes the directories only when they are empty.

```bash
rm -f /absolute/install/.floati-install/host-photograph.taken \
  /absolute/install/.floati-install/host-wiring.v0.json \
  /absolute/install/.floati-install/wiring-journal.v1.jsonl
rmdir /absolute/install/.floati-install /absolute/install
```

**Composing with it.** `floati status --root /absolute/fleet --json` is
the stable version-zero machine contract, and `floati graph --json`
returns the same fleet as nodes and edges. [`docs/CONFLUENCE-v0.md`](docs/CONFLUENCE-v0.md)
and its JSON Schemas define the read-only seam for a GUI, a dashboard
or anything else that wants to draw your harbor. `floati confluence
adopt` and `release` are the recorded way a downstream consumer takes
over, and hands back, a managed session.

**Verifying.** `floati doctor` checks your installation.
CI runs the full suite on every push to `main`; the commands for the
full local run, and the tools it needs, are in
[Contributing](CONTRIBUTING.md#the-ground-rules). [The capture
inventory](docs/demo/CAPTURE-INVENTORY.md) lists the recordings on this
page with their hashes. <!-- DRAFT-OPUS 2026-12-22 -->

## More ways to set up

### Install from a source checkout

Floati is one Python package with no third-party runtime dependencies.
`pyproject.toml` sets the floor: Python 3.9 or newer.
Clone it and let it install itself into a directory you choose:

```bash
git clone https://github.com/Land-o-Clusters/floati.git /absolute/floati
git -C /absolute/floati checkout v0.3.0
cd /absolute/floati
python3 -B -m floati install --source /absolute/floati --destination /absolute/install --ref v0.3.0
```

`/absolute/install/scripts/floati` is the installed launcher. To use
the short commands below, put its directory first on this shell's PATH.

```bash
export PATH="/absolute/install/scripts:$PATH"
```

You can also substitute `/absolute/install/scripts/floati` for `floati`
in the commands below. Follow the separate `doctor` command for that
option. Leave out `checkout` and `--ref` to install whatever `main` is today.

Now make your first record.

```bash
floati init --root /absolute/my-sessions --solo me --harness Codex
floati work add --root /absolute/my-sessions --title "Record this session"
floati work show --root /absolute/my-sessions
floati board --root /absolute/my-sessions
```

`work show` lists "Record this session". That is your first durable
record, and no agent process or wake hook was needed to make it.
`doctor` checks the manifest file by file and reports findings with
remedies. If you added the launcher to PATH, run:

```bash
floati doctor --root /absolute/my-sessions --source /absolute/floati --destination /absolute/install
```

If you invoke the launcher by path, set PATH for this command so
`doctor` can also verify what the shell would find under the name `floati`.

```bash
PATH="/absolute/install/scripts:$PATH" /absolute/install/scripts/floati doctor --root /absolute/my-sessions --source /absolute/floati --destination /absolute/install
```

To grow past one seat, add a node and send it a message from the
Floati checkout you cloned above. Drain the inbox as `builder-a`
using a sample session ID, then inspect the receipts.

```bash
floati node add --root /absolute/my-sessions --node builder-a --harness Codex --lifetime permanent
floati send --root /absolute/my-sessions --from me --to builder-a \
  --repo Land-o-Clusters/floati --sha "$(git rev-parse HEAD)" --doc README.md --note "Row 1 is yours."
floati inbox --root /absolute/my-sessions --as builder-a --session quickstart-builder-a
floati receipts builder-a --root /absolute/my-sessions
```

`node add` returns the exact records it wrote. <!-- DRAFT-OPUS 2026-12-22 -->
`inbox` presents and acknowledges the message for `builder-a`.
`receipts` shows both records. The consumption history starts empty.
Consumption records the recipient's explicit attestation that it acted on an
acknowledged message. Author it with `floati consume ID --root ROOT --as NODE
--session SESSION --idempotency-key KEY`, or name the envelope with
`work complete --consume ID --session SESSION`. Delivery and ACK alone leave
consumption absent. Consumption is recorded before work completion; a retry
can finish completion without duplicating the consumption receipt.
Plans with dependency edges across several workers are
`floati orchestrate`; today it takes one adapter, `codex`, while the
fleet underneath it can be any mix.

### Upgrade

<!-- DRAFT-OPUS 2026-12-23 -->
Your fleets and their records stay where they are. With uv:

```sh
uv tool upgrade floati
```

If you installed from a Git tag, uv says "Nothing to upgrade". Run
`uv tool uninstall floati`, then `uv tool install floati`.

With a source checkout, use your own paths:

```bash
git -C /absolute/floati fetch --tags origin
git -C /absolute/floati checkout v0.3.0
floati update --source /absolute/floati --destination /absolute/install --ref v0.3.0
```

### Cursor Remote Control beside a Floati seat

Use **Cursor Cloud by default** for phone work. For local Remote Control on
the same Mac, give its one worker a separate, unregistered clone outside the
Floati seat home and every leased worktree. Keep exactly one Git remote in
that clone. Replace both absolute paths below; the destination must be absent
or empty, and its parent must already exist.

<!-- floati-phone-checkout-recipe -->
```sh
git clone --no-local --no-hardlinks --origin seat --config remote.seat.pushurl=file:///dev/null -- "/absolute/seat/repo" "/absolute/sibling-phone-clone"
```

This copies committed history into independent Git storage. It does not copy
dirty or untracked seat work, or the source repository's remote configuration.
Its only remote, `seat`, fetches from the local seat repository; ordinary pushes
to that remote fail at `file:///dev/null`. Run `git fetch seat` inside the phone
clone to read newer committed history; fetching leaves its checkout unchanged.
Phone edits, checkout and reset stay in that clone. Changes are proposals to
review through your normal fleet workflow, not writes back to the leased seat.

Keep the phone clone outside Floati registration and leases, and do not install
a Floati seat hook there. The clone still carries committed project files and
configuration. The recipe prepares a checkout; it does not start a worker or
verify a phone connection.

Cursor can start an automatic Remote Control worker for every open Cursor
window. Open only the phone clone in windows eligible for those workers; keep
leased seats in another harness or CLI. A separate clone cannot protect a
leased tree that is also open in such a Cursor window. Local support is bounded
to **one phone worker and one Git remote**, with no automatic worker bound to
a leased tree. Keep Remote Control available; choose Cloud when this local
topology does not fit.

The fetch-only remote is Git configuration, not access control: it can be
changed or bypassed with an explicit push URL, and processes running as your
user can still access the seat's files. Floati does not add a filesystem lock,
change Cursor settings or stop Cursor workers for this workflow.

## What is still wrong

<!-- DRAFT-OPUS 2026-12-11 -->

See the [roadmap](docs/ROADMAP.md) for what works in this version and
what still needs testing.

<!-- DRAFT-OPUS 2026-11-26 -->

- When the Codex Stop window closes, the daemon cannot re-arm it.
  Start a new turn to wait for mail again. This is a known limit.
- The Cursor hook is scoped to the workspace it was installed in. A chat
  re-rooted to another directory leaves the hook behind; work other
  directories by absolute path.
- `floati inbox` is slow when a lot of mail is waiting. On one busy Linux machine,
  [50 unread messages took about 2 seconds and 500 took about 18](docs/evidence/conformance/inbox-unread-cost-2026-12-22.md).
  During a long read, another command can be refused with `ledger_lock_timeout`. Run it again. <!-- DRAFT-OPUS 2026-12-22 -->
- `ask` works between seats on one machine. Cross-machine use is off until you turn it on. [Cross-machine opt-in tests](tests/test_cross_optin.py)
- OpenCode has a headless adapter. Direct CLI resume retained its conversation
  after a Floati node lease expired. With an explicit free model, a governed
  worker completed across lease expiry; a fresh expired-node claim was refused
  before spawn. Governed native-session resume remains unmeasured.
  [Read the OpenCode results](docs/evidence/conformance/C3-opencode-issue16-2026-10-25.md).
- `floati orchestrate` takes one adapter, `codex`.
- `effect compensate` refuses; it records side effects and does not
  undo them.
- Idle cost with several waiters at once is not qualified. One quiet waiter is
  [measured](CHANGELOG.md#013--2026-10-09) in v0.1.3.
- Linux runs the suite in CI and is not yet a supported platform. From a
  fresh clone on Ubuntu the suite needs `umask 022` and a box where no other
  user owns the default work directory. From the filesystem root (`/`),
  look for `tmp/floati-work`. [`AGENTS.md`](AGENTS.md) explains why.
  <!-- DRAFT-OPUS 2026-12-12 -->
- A Cursor seat was [reported to stop waking after about 28 minutes of idle](docs/evidence/gauntlet/QUIRKS.md).
  A controlled soak did not reproduce that. The stop we reproduced was the hook's own wait
  deadline, and since 0.1.2 the waiter re-arms instead
  ([receipt](docs/evidence/conformance/C4b-cursor-stop-hook-public-clone-2026-09-11.md)).
  If you see it, open an issue with your idle time.

See the [operator’s manual](AGENTS.md), [design](docs/DESIGN.md) and
[case law](docs/CASE-LAW.md) for details.

## License

Floati is licensed under [Apache-2.0](LICENSE).
