# Contributing

Floati is maintained by one person, so intake is narrow on purpose. Here is
what that means honestly.

## Now

- **Bug reports and questions:** open an issue. A report that includes the
  exact command, the full JSON artifact it printed, and your platform is the
  most useful thing you can send. Security reports go through
  [SECURITY.md](SECURITY.md), never a public issue.
- **Pull requests: by invitation.** An unsolicited one will sit unreviewed, and
  that is worse for you than a plain no. Raise an issue first; you will get a
  scope and a review path, or a straight refusal.
- **Features:** open an issue. This project moves on written contracts — a
  feature lands with its tests, its receipts, and its documented refusals,
  which usually means a design conversation before code.

This is where the project is today, not a permanent policy. Review capacity is
the constraint; when there is more of it, this page changes and says so.

## The ground rules

- The full verification suite uses unittest, Minisign on `PATH`, and the
  test environment below. Floati itself runs on Python 3.9 or newer with
  zero third-party runtime dependencies.
- `python3 -m floati.selftest` must pass, including manifest verification.
  Run it from the source checkout. It runs the whole suite one test at a time,
  so it takes a long while. <!-- DRAFT-OPUS 2026-12-23 -->
- Every invited commit needs a DCO sign-off (the Developer Certificate of
  Origin): `git commit -s` adds the `Signed-off-by:` line, and the certificate
  you are signing is <https://developercertificate.org/>.
- New user-visible strings ship with tests that pin their properties, never
  their exact wording. If changing a string changes what a reader understands,
  it is copy; if it changes what the code means, it is an identifier.

Install verification tools before running the suite. On macOS, install Minisign
with `brew install minisign`; on Debian/Ubuntu, use `sudo apt-get install minisign`.
Install uv, then provision the pinned worktree environment and use it for
tests and captures:

```sh
uv python install 3.12.13
scripts/agent-bootstrap.sh
.venv/bin/python -B -m unittest discover
```

Bootstrap selects the installed uv-managed Python 3.12.13 and creates an
isolated `.venv` from `scripts/agent-test-requirements.txt`. If Doctor finds
an older environment, move `.venv` aside and run bootstrap again.

### Durable record changes

Every change to `floati/records.py` must pass the full validator
differential on Linux before review. Run it from the worktree root with
the base and candidate commits available locally.

```sh
.venv/bin/python -B scripts/validate_record_differential.py --base BASE_SHA --tip TIP_SHA
```

The tool records inputs from the base tests and fixtures, adds one-field
mutations in both integrity modes, and checks canonical accepted values
and exact refusal types and messages on both commits. Keep its commit
IDs, outcome count, and exit status with the change evidence. An
input-only capture may be replayed with `--seed-file` for an exact
comparison across retries. The repository's sampled golden runs in
unittest. Run the full comparison as a separate gate.

### T3 worktrees on the Harbor Mac

Repository setup takes its test packages from the worktree lock. The host
also needs Node 26 for the OpenCode bridge tests, Git, and Minisign. The
bridge uses Node's built-ins and requires no npm install.

Run `scripts/agent-bootstrap.sh doctor` (the `doctor` Make target) to check the
test tools, free disk space, and installed Codex project-job profile. The
gateway uses its registered interpreter and tools. Doctor reports the exact
registry field and canonical Homebrew replacement when an upgrade moves a
pinned executable.

For focused local checks use the virtual environment's Python. For the two
managed batteries use the gateway from the worktree root.

```sh
.venv/bin/python -B -m unittest tests.test_managed_test_tools tests.test_opencode_host_bridge
~/.codex/bin/codex-project-job floati-harbor selftest
~/.codex/bin/codex-project-job floati-harbor unittest
```

Register this shell command as T3's `runOnWorktreeCreate` in the project.
It skips branches predating bootstrap and leaves a worktree open for diagnosis
if setup fails.

```sh
if [ -f scripts/agent-bootstrap.sh ]; then
    scripts/agent-bootstrap.sh || printf '%s\n' 'Floati bootstrap failed. Run scripts/agent-bootstrap.sh doctor.' >&2
fi
exit 0
```

## Why the docs folder looks like that

See [docs/CASE-LAW.md](docs/CASE-LAW.md). Short version: the receipts are the
product, so the project keeps its own.
