# Changelog

All notable changes to Floati are recorded here, by hand. The format follows
[Keep a Changelog](https://keepachangelog.com/); versions follow the rules in
[RELEASING.md](RELEASING.md). Every release below names its receipt.

## [0.3.1] — 2026-12-29

Ledger contract: `c7.57`.

- **A wake job kept restarting when its agent program or project folder was gone.** It started about every ten seconds until the program or folder came back. Now it keeps running, says once what is missing and recovers by itself if the same program or folder comes back. Also in 0.2.4 and 0.3.0. [Recovery tests](tests/test_wake_job_recovery.py)
- **Reading a full inbox is faster.** On a shared Linux server, `floati inbox` takes about 1.5 seconds instead of 15 with 500 unread messages. With 10,000 messages already read, one new one takes about 2 seconds instead of 23. We did not time a Mac. A second `floati inbox` now waits its turn. [Measurement](docs/evidence/conformance/inbox-unread-cost-2026-12-27.md) · [Inbox tests](tests/test_cursor_prefix.py)
- `floati wake daemon status`, `stop` and `floati uninstall` work while the agent program is missing. `start` also starts a job that had ended by itself. [Wake command tests](tests/test_wake_job_recovery.py) · [Uninstall tests](tests/test_uninstall.py) · [LaunchAgent tests](tests/test_wake_daemon_launchd.py)
- Doctor warns about a broken or stopped wake job. It called these healthy before. [Doctor tests](tests/test_wake_job_recovery.py)
- Doctor finds a Codex hook that still runs an older copy of Floati and prints the command that renews it. For a demo it says to unwire the demo first. [Doctor tests](tests/test_doctor_scope.py)
- Command-line JSON shows terminal control characters as `\u` codes. [Output tests](tests/test_cli_terminal_json.py)
- **Early, two machines:** silent connections from one address can now take only four of the sixteen places for incoming connections. [Listener tests](tests/test_cross_listen.py)
- **Early, two machines:** a stray connection no longer uses up a pairing. Floati keeps waiting inside the same two minutes. An open pairing no longer tells the first caller where Floati is installed, unless you pair over SSH. [Pairing tests](tests/test_cross_pair_services.py)
- **Early, two machines:** when the other machine can't be reached, Floati says how to check the pair before you end it. [Address tests](tests/test_cross_address.py)

## [0.3.0] — 2026-12-27

Ledger contract: `c7.56`.

<!-- DRAFT-OPUS 2026-12-22 -->

- **Mail could count as read without being shown.** Now it is shown, whatever happens to Floati's own timing file. Also in 0.2.4. [Inbox tests](tests/test_sn_r1.py) <!-- DRAFT-OPUS 2026-12-24 -->
- **The live board froze when a message arrived.** Even `q` did nothing. Now it keeps working. Also in 0.2.4. [Board tests](tests/test_terminal_keys.py) <!-- DRAFT-OPUS 2026-12-24 -->
- **Removing the zcode hook could remove your other hooks.** Now only Floati's own entry goes. Also in 0.2.4. [zcode hook tests](tests/test_zcode_hook_install.py) <!-- DRAFT-OPUS 2026-12-24 -->
- **A broken Cursor seat could start turn after turn.** Now it reports the fault once and stops. Also in 0.2.4. [Cursor tests](tests/test_f2_cursor_claimant.py) <!-- DRAFT-OPUS 2026-12-24 -->
- **The support bundle said it had removed your account name and your home folder, but left the name in, and on Linux the folder too.** Now it removes both. Names shorter than four letters and common ones such as `admin` stay, except in the folder's path. Also in 0.2.4. [Bundle tests](tests/test_support_bundle.py)
- **Early: an agent on one machine can ask an agent on another.** It is off until a person turns it on for one Floati folder on each machine and pairs the two with codes read from their screens. The machines connect directly. Earlier notes called this Floati 2.0. [Guide](docs/CROSS-MACHINE.md) · [Opt-in tests](tests/test_cross_optin.py)
- `floati ask` and `floati send` take `peer:LABEL/NODE` as the address. A message that may not have arrived is reported as `UNKNOWN`. Repeating the command with the same `--idempotency-key` does not send it twice. [Address tests](tests/test_cross_address.py)
- `floati cross unpair` ends one pair. `floati cross disable` ends all of a folder's pairs and removes its background service and keys. The pairing history and one marker stay. `floati uninstall` refuses while cross-machine use is on. [Service tests](tests/test_cross_unit.py)
- `floati setup` on a terminal shows the folders it will write, the hook command and the command that confirms. A pipe gets the same record as before. [Setup screen tests](tests/test_setup_screen.py) <!-- DRAFT-OPUS 2026-12-23 -->
- `floati setup --unwire` also takes out the Codex hook of a demo made before 0.2.4. It shows the hook, asks for a confirmation and names the files it leaves. [Older demo tests](tests/test_setup_screen.py) <!-- DRAFT-OPUS 2026-12-23 -->
- Doctor calls a correct new demo healthy and lists what you can still do, such as trusting the Codex hook. [Doctor tests](tests/test_doctor_fresh_demo.py) <!-- DRAFT-OPUS 2026-12-23 -->
- `floati install` makes missing folders. When another Floati is in the way, install and uninstall name the command that removes it. [Install tests](tests/test_install_side_by_side.py) <!-- DRAFT-OPUS 2026-12-23 -->
- Messages, help and doctor no longer show review stamps or internal names. [Wording tests](tests/test_plain_words.py) <!-- DRAFT-OPUS 2026-12-23 -->
- `floati cross python PATH` saves a Python with TLS 1.3 for this installation. `FLOATI_PYTHON` takes precedence. Upgrades keep the choice and uninstall removes it. [Python choice tests](tests/test_cross_python.py)
- If the running Python fails the reconciliation observer's trust check, Floati tries the system Python under the same rule.
- The board watches for changes and refreshes as they arrive.
- Pairing results explain what happened and how to recover. Shutdown can resume after an interruption.
- `floati cross status` reports when a folder is verifiably off and gives recovery steps for an unfinished start. [Status tests](tests/test_cross_off.py)
- `floati inbox --show-again` shows waiting messages again with new acknowledgment tokens. The old tokens stop working. Agents can also request this over MCP. [Inbox tests](tests/test_cross_showings.py)
- `floati cross prune --withdraw` asks the other machine to close outstanding sends. A message that arrived stays delivered. Withdrawing one that never arrived lets both machines prune past it. [Withdrawal tests](tests/test_cross_withdraw.py)
- On a Mac, `floati wake daemon stop` and `floati uninstall` could report a process as stopped while it was still running. Both now wait for it to end. [Stop tests](tests/test_wake_daemon_launchd.py) <!-- OPUS-RULED 2026-12-24 -->
- Uninstalling one copy of Floati no longer removes the wake service of another. `wake daemon remove` stops the service first. [Uninstall tests](tests/test_wd_2.py) <!-- OPUS-RULED 2026-12-24 -->
- On Linux, `floati wake daemon status` reads a service that is not loaded as stopped, not unknown. [Daemon tests](tests/test_wake_daemon_systemd.py) <!-- OPUS-RULED 2026-12-24 -->

## [0.2.4] — 2026-12-22

Ledger contract: `c7.51`.

Floati 2.0 cross-machine work continues behind the closed production gate: pairing, asks and answers between paired machines with receipts, the LAN listener, history pruning, and history usage in cross status. None of it is enabled in this release.

<!-- DRAFT-OPUS 2026-12-08 -->

### Added

- **`floati node questions` lists open questions, including renewed waits, without acknowledging them.** [Ask tests](tests/test_net_ask_1.py) <!-- DRAFT-OPUS 2026-12-14 -->
- **Remove Codex demo wiring with `floati setup --unwire` and keep your fleet records.** This works for demos created with 0.2.4 or later. [Setup tests](tests/test_net_setup.py) <!-- DRAFT-OPUS 2026-12-14 -->

### Corrected

- **Floati could report a confirmation as missing when it was there.** If Git cannot tell, Floati now says so. [Reconciliation tests](tests/test_effect_reconciliation_observer.py) <!-- DRAFT-OPUS 2026-12-22 -->
- **Floati now keeps the work folder if it cannot check origin.** A failed check could put a clean folder with locally merged but unpushed work on the removal list. The default only lists folders. `--apply` removed them without asking again. [Tree retirement tests](tests/test_f2_row_tree_retire.py) <!-- DRAFT-OPUS 2026-12-22 -->
- **Fleet updates now require Git to confirm that the source is detached.** Any Git error used to pass that check. [Fleet update tests](tests/test_fu1_g0.py) <!-- DRAFT-OPUS 2026-12-22 -->
- **Floati has seven outbound paths, not five.** The 0.2.3 README left out the check of your own Git remote and the direct TCP client for cross-machine work, which installed commands refuse. In a partial clone, Git could also contact your remote during a local check. It no longer does. [Outbound tests](tests/test_truth_pin.py) · [Remote contact tests](tests/test_outbound_promises.py) <!-- DRAFT-OPUS 2026-12-22 -->

### Changed

- **Record validation is organized by record family.** 6,770 sampled cases are accepted or refused exactly as before. [Validator tests](tests/test_validate_record_golden.py) <!-- DRAFT-OPUS 2026-12-22 -->
- **Waiting agents check for mail a little more cheaply.** On one quiet Linux machine, a repeat check took a median 9.81 ms against 11.71 ms for a direct read with Codex. Any code or binding change still forces a fresh read. [Waiter memo tests](tests/test_memo_key_closure.py) <!-- DRAFT-OPUS 2026-12-22 -->
- **Committed wakes and their budget charges survive restarts.** [Wake tests](tests/test_wake_daemon.py) <!-- DRAFT-OPUS 2026-12-14 -->
- **Doctor attributes session activity only to evidence it has validated.** [Doctor tests](tests/test_doctor_scope.py) <!-- DRAFT-OPUS 2026-12-14 -->
- **Archive expiry is described once.** The guide, help and operations docs now agree on expiry and removal. See [how to prevent expiry or back up before removal](docs/AGENT-OPERATIONS.md#archive-retention). [Retention tests](tests/test_archive_retention.py) <!-- DRAFT-OPUS 2026-12-14 -->
- **The quickstart and Linux guides say exactly what to use.** The quickstart names both identities; the Linux guides name the real work folder. [Quickstart tests](tests/test_quickstart_identity.py) <!-- DRAFT-OPUS 2026-12-14 -->

## [0.2.3] — 2026-12-02

Ledger contract: `c7.41`.

<!-- DRAFT-OPUS 2026-12-02 -->

**Cursor keeps receiving Floati mail in long conversations.** [Cursor stop-hook tests](tests/test_cursor_hook_rearm_death_1.py)

### What changed

- **Cursor mail survives the half-hour mark.** The stop hook counts only the current chain of waits against Cursor's time limit. Even with no time left to wait, it checks for mail and shows what's already there. [Cursor stop-hook tests](tests/test_cursor_hook_rearm_death_1.py)
- **Puddle can show activity from the fleet's headless Codex threads.** `floati confluence grant --consumer puddle-codex-activity` lets Puddle show token use and progress. The export starts off, can be revoked, and leaves out conversation text. [Activity export tests](tests/test_native_thread_protocol.py)
- **Doctor reports what it checked.** Plain `floati doctor` checks caches against their sealed records and names that scope in its output. Use `floati doctor --deep` to re-read cached bytes. [Doctor tests](tests/test_doctor_delivery.py)
- **Check a package install without a source checkout.** `floati --version` prints the installed version. On a `pip` or `uv` install, `floati doctor` runs without `--source` and marks checks that need a checkout as unavailable. [Package checks](scripts/check-pypi-package.py)
- **T3 dispatch receipts can follow the work.** `python3 -m floati.t3_gate` adds `work-bind`, `work-gate` and `work-link`. They connect a dispatch to its work item, claim, completion and the gate verdict for the delivered commit. Nested dispatches can get receipts too, and dispatch permission is independent of the parent's ID. On an existing install, remove the Floati `PreToolUse` entry and reinstall the hook to get nested receipts. [Dispatch receipt tests](tests/test_t3_dispatch_gate.py)
- **T3 quota needs a verified account match.** If Floati cannot confirm the instance's account, or the account differs from the one requested, the reading is unavailable. [Quota binding tests](tests/test_net_address_1.py)
- **Mail commands reuse the history they've checked.** `floati send` looks up the selected mail directly in the send index. `floati sent` reuses verified sender order. Warm reads in `replay`, `ask`, `verify` and `doctor` use the records they need. [Send and sent tests](tests/test_send_prefix.py) · [Replay tests](tests/test_message_consumption_command.py) · [Ask tests](tests/test_net_ask_1.py) · [Verify tests](tests/test_verify_receipts.py) · [Doctor tests](tests/test_doctor_delivery.py)
- **The send index is smaller and rebuildable.** Older Floati versions rebuild their own index when they encounter the compact format. After history rolls into archives, a warm send reads the new events. A changed or damaged archive forces it to check the history again. [Index tests](tests/test_send_prefix.py) · [Archive read tests](tests/test_inbox_prefix.py)
- **Deadlines take effect at the recorded instant.** A waiter stamp, send readiness, a dispatch grant, a quota reading, a territory lease and an ad-hoc launch grant can no longer count as current for the rest of the millisecond after expiry. [Waiter stamp](tests/test_confluence_roster.py) · [Send readiness](tests/test_f2_readiness_hold.py) · [Dispatch grant](tests/test_t3_dispatch_gate.py) · [Quota reading](tests/test_net_address_1.py) · [Territory lease](tests/test_lane_workspace_cli.py) · [Launch grant](tests/test_adhoc_worker.py)
- **Three fixes for newer Python versions.** On Python 3.12 and 3.13, Floati reports a deeply nested Cursor file as incomplete and keeps the failure details from parallel selftests. Generated help works on 3.13. [Cursor session tests](tests/test_f2_recent_sessions.py) · [Selftest output tests](tests/test_selftest_parallel.py) · [Generated help tests](tests/test_describe_contract.py)
- **New installs store ledger cuts more compactly.** Every shipped cut still verifies from the installed copy. To upgrade a source install from 0.2.x, use the new checkout's installer (`python3 -B -m floati install --source <new checkout> --destination <install>`) or install the new tag with `uv tool install`. The old `floati update --source` refuses the new layout before writing anything. [Installed ledger tests](tests/test_ledger_contract_freeze.py) · [Upgrade tests](tests/test_deploy.py)
- **A Confluence release names the adoption it ends.** Pass `--adoption-id` to `floati confluence release` so a delayed release cannot close a newer adoption of the same session. [Confluence tests](tests/test_confluence.py)

### What we did not measure

- **Cursor's live timeout across a mail-delivery follow-up.** The stop-hook tests use a fixture clock. Cursor's real timeout across that boundary is still unmeasured. [Stop-hook tests](tests/test_cursor_hook_rearm_death_1.py)
- **Cross-machine operation.** It is still off by default and needs qualification. [Opt-in tests](tests/test_cross_optin.py)
- **A PyPI release.** The wheel has an install check. PyPI publication is still pending, so install from the tagged source. [Package checks](scripts/check-pypi-package.py) · [Install instructions](README.md#start-here)

### Release receipt

<!-- Fill from the qualified run: tag and peeled commit, public bundle manifest SHA-256, harbor source, suite count and duration on each platform, skips. -->

## [0.2.2] — 2026-11-28

Ledger contract: `c7.30`.

<!-- DRAFT-OPUS 2026-11-28 -->

**One command to install, and the quickstart works on both paths.**

### What changed

- **Install with one command.** `uv tool install` takes Floati straight from its Git repository. [Package check](scripts/check-pypi-package.py)
- **Floati is now Apache-2.0.** It was AGPL-3.0. [Licence](LICENSE)
- **Both quickstart paths pass `doctor`.** Running Floati by its full path no longer fails the health check. [Quickstart tests](tests/test_deploy.py)
- **The two-seat example shows its receipts.** The receiving seat drains its inbox, and `receipts` shows delivery and acknowledgment for the sent message. [Quickstart tests](tests/test_deploy.py)
- **A new first screen.** The README now says what Floati does in one sentence, then shows Claude Code handing work to Codex.

### What we did not measure

- **Cross-machine operation.** It is still off by default and not qualified.
- **A PyPI release.** `uv tool install floati` waits for the first PyPI publish.

### Release receipt

<!-- Filled from the qualified run: tag and peeled commit, public bundle manifest SHA-256, harbor source, suite count and duration on each platform, skips. -->

## [0.2.1] — 2026-11-27

Ledger contract: `c7.28`.

<!-- DRAFT-OPUS 2026-11-27 -->

**The quickstart works again.**

### What changed

- **The 0.2.0 quickstart failed on macOS and Linux.** It left the shell outside the clone, so Python could not find Floati. The corrected steps enter the clone first and install with `-B`, so no bytecode is written into it. [Corrected quickstart](README.md#start-here) · [Install test](tests/test_deploy.py)
- **Uninstall can clean up after itself.** A plain uninstall leaves its receipts behind. The uninstall steps now show how to remove them once uninstall succeeds. [Uninstall steps](README.md#how-it-holds-up) · [Cleanup test](tests/test_deploy.py)
- **An opt-in T3 dispatch gate.** For the provider instances you select, it checks grants on calls from Claude Code parents through the installed hooks. It can record the child IDs T3 returns, and hold new load dispatches during a quiet window or for a held node. [T3 dispatch gate](docs/T3-DISPATCH-GATE.md) · [Dispatch tests](tests/test_t3_dispatch_gate.py)
- **Cost and quota receipts.** Ask and replay read version 2 cost receipts. Opted-in role routing can use verified quota for an exact T3 provider instance. [Cost tests](tests/test_net_ask_1.py) · [Quota tests](tests/test_net_address_1.py)
- **Cross-machine code toward Floati 2.0 is included, and off.** Nothing reaches another machine unless you opt in. [Opt-in tests](tests/test_cross_optin.py)

### What we did not measure

- **Cross-machine operation.** It is not qualified. Do not rely on it.
- **Cost and quota routing with live accounts.** Those paths are tested with fixtures only.

### Release receipt

<!-- Filled from the qualified run: tag and peeled commit, public bundle manifest SHA-256, harbor source, suite count and duration on each platform, skips. -->

## [0.2.0] — 2026-11-26

Ledger contract: `c7.24`.

<!-- DRAFT-OPUS 2026-11-26 -->

**One seat can ask another, and the answer has a receipt.**

The first release since 0.1.3 (2026-10-09). The ledger contract is `c7.24`.

### What changed

- **Ask another seat on the same machine.** `floati who` shows the roster. `floati ask` sends one question and waits for an answer, a decline or a timeout, each linked to its own record. Ask from the CLI, from a selected node on the live board with `?`, or over MCP. Replay the thread afterwards. [Ask and replay](tests/test_net_ask_1.py) · [Roster](tests/test_net_who_1.py) · [MCP](tests/test_mcp_tools.py)
- **Set up a seat with a plan you can read first.** `floati setup` prints what it will write, waits for you to confirm, and keeps a receipt for teardown. [Tests](tests/test_net_setup.py)
- **Hold inbound work and call a quiet window.** [Holds](tests/test_net_hold_inbound_1.py) · [quiet windows](tests/test_quiet_window.py)
- **Long-lived ledgers rotate.** Epoch rotation carries live records forward and keeps verifiable archives under your policy. [Tests](tests/test_epoch_rotation.py)
- **More harnesses, with their limits stated.** OpenCode completed governed work across a lease expiry with a free model, and a fresh claim on an expired lease was refused. Claude has an idle doorbell that checks its version and falls back to Stop. [OpenCode](docs/evidence/conformance/C3-opencode-issue16-2026-10-25.md) · [Claude](docs/evidence/claude-inbox-idle-public-2026-10-29.md)
- **Codex workspace skills for seat setup.** The seat command installer writes the boot and teardown skills into the workspace. [Lifecycle prompt tests](tests/test_lifecycle_prompts.py)
- **An update remedy for older installed readers.** A reader gives an update remedy for a newer record version. Corruption at a supported version still fails the integrity check. [Reader tests](tests/test_installed_reader.py)
- **Banked results for ad hoc work.** A completed result is available to replay after its exact commit has been banked. [Ad hoc worker tests](tests/test_adhoc_threads.py)
- **Roster and fleet state in Confluence.** The bundle can show the active roster and available fleet-state receipts. [Confluence tests](tests/test_confluence_roster.py)

### What we did not measure

- **Idle cost with several waiters at once.** [0.1.3 measured one quiet waiter](#013--2026-10-09). Several together are not qualified, and we are not claiming a number.
- **The cost of the first send on a large ledger** against the build before the new send index.
- **Ask latency.** [The instrument exists](tests/test_net_latency_1.py). No figures yet.
- **Across machines.** `ask` is one machine only.
- **Gemini CLI and Copilot CLI.** Their [headless profiles pass fixtures](tests/test_headless_worker_protocol.py). Neither has been run live, and neither is selected or woken in production paths.
- **Worker teardown.** The [README's worker teardown column](README.md#worker-teardown) still says NOT_YET_MEASURED for every Stop-hook harness.
- **Linux.** The suite runs in CI. The platform is not supported.

### Release receipt

<!-- Filled from the qualified run: tag and peeled commit, public bundle manifest SHA-256, harbor source, suite count and duration on each platform, skips. If the whole suite is not green, say so in the first line, as 0.1.3 did. -->

## [0.1.3] — 2026-10-09

### Fixed

- **An idle Codex waiter no longer re-reads the whole ledger on every poll.**
  `floati wake wait --harness codex` now replays the ledger only when the
  ledger or one of the seat's own records changes. On one
  8 MB ledger an idle waiter fell from 37.9 % of a core to 0.55 %, and found
  the ledger lock busy 0 times in 601 probes instead of 21. A ledger that has
  rolled into archives keeps 0.1.2's polling. Measured on macOS, one waiter.

## [0.1.2] — 2026-09-12

### Added

- **A Cursor wake path.** `floati wake wait --harness cursor` is the Codex
  waiter's twin for Cursor's stop hook: it blocks on the seat's inbox and
  answers with a drain follow-up when mail arrives, or a re-arm at its own
  deadline. `floati hook install --harness cursor` writes the seat project's
  `.cursor/hooks.json` with an explicit root and node; the hook is scoped to
  that workspace, and re-rooting the chat leaves it behind. Receipt from a
  clean public clone:
  `docs/evidence/conformance/C4b-cursor-stop-hook-public-clone-2026-09-11.md`.
- **`floati doctor` names a dormant seat that is holding undelivered mail**,
  read from the wake daemon's own holder testimony. A live seat, or an empty
  inbox, adds no line.
- **Three recorded demonstrations under `docs/demo/`**, each with the recipe
  that regenerates it: a handoff with its delivery record, a killed worker as
  the board and the doctor see it, and a session ending mid-slice replayed to
  `REPLAY COMPLETE`. Every frame is a capture, listed with its SHA-256.
- **The README, rewritten around the reader's decisions**: install, first
  record, the board, growing a fleet. Every terminal image on it is a capture
  with a manifest; the drawings illustrate, the captures measure.

### Changed

- **Wake daemon lifecycle receipts live in their own file.**
  `receipts/wake-daemon/<node>.jsonl` keeps the lifecycle rows and rolls under
  the operator's ledger policy, archived whole. A heal after a crash carries
  consent forward, and a migration that carries nothing still records that it
  happened.
- **A paused wake daemon backs off like an idle one** instead of polling at
  the floor. Each cycle's CPU is measured; an over-budget cycle backs off to
  the poll ceiling, and the doctor says so.
- **A participation claim whose holder is dead is released within one
  evaluation.** Liveness is measured by pid and process start time, never by
  name. This is the mechanism behind the known limit
  of the Codex Stop window.
- **`send` refuses an empty `--note` where the note is authored.** The
  durable record validator is unchanged, so every record ever written still
  reads.

### Fixed

- **A Cursor seat no longer stays dormant after a tool-call death.** Cursor
  delivers that death to the stop hook as an abort. The waiter re-arms once,
  with a line a person can answer; only a second consecutive abort in the
  same conversation ends the loop.
- **The wake attempt slot is scoped by the acting session**, so a seat that
  rebinds no longer trips the replay check on legitimate work.
- **`uninstall` removes exactly what it installed and never walks the
  operator's home** from a bare library call. The daemon's terminal refusals
  exit 0 and final, and a stop proves itself before it reports.
- **The test suite pins `HOME` to a scratch directory** before any test runs,
  so `python3 -m floati.selftest` on your machine cannot reach your own
  LaunchAgents or user units.
- Test fixtures that spawned a git child and raced their own temporary
  directory under load now wait for the child, and the suite's pinned scratch
  `HOME` carries a gitconfig that keeps every fixture's git maintenance
  synchronous, so no test can leave a detached git child behind its cleanup.
- `scripts/lease-check.sh` no longer drops every process whose pid is
  narrower than the widest on the box.
- Terminal captures are black in every browser theme.

## [0.1.1] — 2026-09-09

### Fixed

- Keep worker-session mail out of ordinary inbox delivery receipts, including
  when the snapshot reader appends a cached tail.
- Preserve the caller's working directory in the installed launcher so banked
  SHA and workspace identity checks inspect the invoking repository. Isolate
  Python startup and remove PATH-selected launcher helper execution.
- Create uninstall probes and receipts exclusively through the validated
  directory handle, preserving occupied paths and reporting post-removal
  durability failures as degraded.
- Return typed root refusals for symlink loops. Successful status and watch
  queries retain installer observations without contradictory failure exits;
  doctor reports incomplete or shadowed observations as degraded.
- Correct command claims, validation prerequisites, wake examples, and generated
  capability-matrix links.
- **watch, selftest, and supervise honour SIGINT when a parent ignored it.**
  POSIX copies an ignored SIGINT across exec, and CPython's
  `subprocess.restore_signals` restores SIGPIPE/SIGXFZ/SIGXFSZ only, so a
  child launched from a SIGINT-ignoring parent swallowed Ctrl-C. Those three
  verbs now restore the operator interrupt handler at process entry.
  The fix is `floati/operator_interrupt.py`. (This entry first cited a receipt that the public repository
  does not carry; corrected in 0.1.2.)

## [0.1.0] — 2026-08-31

The first public release. Everything here exists because a fleet of coding
agents has been running on it daily — the receipts in `docs/evidence/` are
that fleet's own records.

### Added

- **The bus.** A local, append-only message ledger with separate envelope,
  delivery, and acknowledgment receipts — an append is not a delivery, and a
  delivery is not an acknowledgment. Whole-fleet readers survive records they
  do not recognize: a newer writer cannot blind an older reader.
- **Nodes, roles, and authority.** Registration, six shipped role templates,
  temporary nodes with leases, and architect-gated work authority: exact
  (holder, subject, epoch) grants with revocation that costs no more than the
  grant. Refusals name the coordinate they looked for.
- **Wake.** A consented Stop-hook waiter for Codex sessions with one armed
  acting session per workspace, receipted wakes, and honest trust reporting:
  when your harness un-trusts a modified hook — as it should — the installer
  says `untrusted_pending_user` and tells you the one step to fix it. It
  never trusts itself.
- **Wake daemon.** `wake daemon` supplies consent, binding, installation, start, status, stop, removal, and revocation for one harness coordinate.
- **Context and Tide.** Read-only context status and turnover receipts, and
  tide tables: thresholds over measurable facts only. A policy that names a
  metric without a shipped evaluator is refused with the citation in the
  refusal.
- **Purge.** Explicit preserved-root sanitation through the macOS Trash,
  with digest-bound receipts for every file moved. There is no delete
  primitive in the module — proving otherwise is a security report.
- **Lifecycle round-trip.** Manifest-exact install, update, and uninstall:
  only owned files, foreign files preserved, and a permanent guard that every
  owned path stays uninstallable. Releases are verifiable on disk with
  `install --ref` and `doctor`.
- **The TUI.** Harbor board, live harbor map, and a flight-recorder replay —
  plain-first, keyboard-primary, honest in every color tier, `NO_COLOR`
  respected as policy. Every screenshot and recording in the README is a real
  capture of a real fleet. Each capture directory ships a `manifest.json`
  with a per-file SHA-256. The three diagrams are drawings, and they are the
  only images here that are not captures.
- **Truth guarantees.** `docs/TRUTH-GUARANTEES.md` wires every promise to the
  test or receipt that enforces it, including the promises about what Floati
  refuses to do. `tests/test_no_listener_fence.py` structurally enforces that
  nothing listens and nothing phones home.

### Release receipt

Recorded in the tagged release notes at publication: bundle manifest SHA-256,
full-suite result and platform, and the conformance receipts behind the
README's harness table.
