"""One fixture per numbered runs-on shape the projection detector must handle.

Shapes 1-12 are the ruled shape list; the verdicts are OUR allowlist's, which
admits only hosted Linux and refuses self-hosted. RED-first: every one of these
failed with ModuleNotFoundError before floati/workflow_runner_fence.py existed.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from floati.workflow_runner_fence import (
    ALLOWED_RUNNER_LABELS,
    REFUSAL_CODE,
    load_workflow,
    scan_tree,
    scan_workflow_source,
)
from tests.private_artifacts import require_private_artifact


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/probe.yml"
HOSTED_SHARDS = 14
MODERN_SELFTEST_TRIGGERS = {
    "schedule": [{"cron": "17 6 * * *"}],
    "push": {"tags": ["v*"]},
    "workflow_dispatch": None,
}


def harbor_runner_label():
    from floati.tenant_fence import load_pinned_operator_declaration

    runner_pin = "78dccc1ec29722c9306b0c161b160fdb61758fa6b288ae9350cd90f817c0b2c1"
    declaration = load_pinned_operator_declaration(REPOSITORY_ROOT)
    return next(entry["token"] for entry in declaration["forbidden_tokens"]
                if entry["digest"] == runner_pin)


# The harbor's own CI at 481afae4, verbatim, before it was renamed out of the
# projection. It is the reason this fence exists, so it is pinned as bytes here
# rather than read from a path the public projection deliberately does not carry.
HARBOR_SELFTEST_481AFAE4 = r"""name: selftest

# 2026-09-02 (org incident): the [ubuntu, macos] matrix on every push to every
# branch burned the enterprise's whole monthly Actions pool in two days (macOS
# minutes bill at 10x). HOSTED macOS is BANNED in this org. Runner labels are
# repository VARIABLES so a flip is a settings change, not a workflow edit (the
# org push ruleset blocks workflow edits): FLOATI_CI_RUNNER_LINUX (default
# hosted ubuntu; the on-prem box once its org runners appear) and
# FLOATI_CI_RUNNER_MACOS, whose DEFAULT is the self-hosted Mac and can never
# resolve to hosted macOS. The self-hosted default is a deliberate TRADE: it
# fails into a queue, never into spend, and because a job's timeout starts only
# when the job STARTS, a job aimed at an offline Mac would sit the full 24 h
# queue looking like a slow run. The `preflight` job is the instrument: ~10 s of
# Linux that refuses to queue when the Mac runner is not online, failing CLOSED
# and SAYING WHY (absent secret / API failure / offline are three different lines).
on:
  push:
    branches: [main]
  pull_request:
  workflow_dispatch:

concurrency:
  group: selftest-${{ github.ref }}
  cancel-in-progress: true   # a superseded run renders as CANCELLED, not failed: two landings in a row run the suite once

permissions:
  contents: read

jobs:
  linux-selftest:
    runs-on: ${{ fromJSON(vars.FLOATI_CI_RUNNER_LINUX || '["ubuntu-latest"]') }}
    timeout-minutes: 40
    steps:
      # The selftest installs the repository into a destination through the
      # product's own committed-tree writer, and that writer REFUSES a shallow
      # source (`deployment_shallow_repository`) because a truncated history
      # cannot answer "is this working tree current with its commit". A default
      # actions/checkout is depth 1, so the runner handed the product exactly
      # the repository shape it is built to refuse. Fetch the whole history;
      # the refusal is correct and stays.
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      # CI-GREEN-18: a branch run checks out that branch only - the landing
      # classifier (tests/test_landing_classify.py) diffs this tree against
      # refs/remotes/origin/main, which a branch checkout never carries, so
      # the suite died in ExportRefusal on every non-main run. Fetch main
      # explicitly; the classifier's refusal is correct once main is here.
      - name: Fetch origin/main for the landing classifier
        shell: bash
        run: git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main
      - uses: actions/setup-python@v5
        with:
          python-version: "3.9"
      # The suite is an artifact selftest, not a unit-test run: several of its
      # constants are only meaningful against the real tools. minisign in
      # particular is asserted present on purpose - a signing constant
      # "verified" by a mock is not verified - so these are installed rather
      # than skipped around.
      - name: Install the real tools the selftest asserts against
        shell: bash
        run: |
          set -euo pipefail
          python3 -m pip install --disable-pip-version-check --quiet pillow jsonschema
          if [ "${RUNNER_OS}" = "Linux" ]; then
            sudo apt-get update -qq
            sudo apt-get install -y -qq minisign
          else
            brew install minisign
          fi
          minisign -v
      - name: Run full artifact selftest
        run: python3 -m floati.selftest

  preflight:
    # Mac runner online, or refuse to queue. Not on pull_request: the Mac leg never runs fork or branch code.
    if: github.event_name != 'pull_request'
    # Pinned to hosted ubuntu ON PURPOSE (~10 s, cents): the observer stays outside the system it observes. On the
    # box's runner class it would share the box's failure modes (no `gh` binary -> rc=127 reads like a token problem).
    runs-on: ubuntu-latest
    timeout-minutes: 2
    steps:
      - name: Read the runners API (fail closed on any failure, and say which failure)
        env:
          # GITHUB_TOKEN cannot read the runners endpoint (Administration: read, which it can never carry).
          # RUNNER_STATUS_TOKEN is a fine-grained PAT the OWNER created with exactly that permission on this repo.
          GH_TOKEN: ${{ secrets.RUNNER_STATUS_TOKEN }}
        shell: bash
        run: |
          set +e   # NOT -e: a failing $(...) assignment under bash -e exits BEFORE the verdict line prints (Puddle run 33644994593)
          set -u
          if [ -z "${GH_TOKEN:-}" ]; then echo "runner-api=skipped(secret RUNNER_STATUS_TOKEN absent) verdict=refusing-to-queue"; exit 1; fi
          out=$(gh api "repos/${GITHUB_REPOSITORY}/actions/runners" --jq '.runners[] | select(.name=="floati-mac") | .status' 2>&1); rc=$?
          if [ $rc -ne 0 ]; then echo "runner-api=failed(rc=$rc) verdict=refusing-to-queue: $out"; exit 1; fi
          case "$out" in
            online) echo "runner-api=ok runner=floati-mac status=online verdict=runner-online";;
            *) echo "runner-api=ok runner=floati-mac status=${out:-absent} verdict=runner-offline: refusing to queue"; exit 1;;
          esac

  macos-selftest:
    # Self-hosted Mac only (the variable's default); the runner's pre-job hook queues behind the build seat's lock.
    needs: preflight
    runs-on: ${{ fromJSON(vars.FLOATI_CI_RUNNER_MACOS || '["self-hosted","macOS","floati-mac"]') }}
    timeout-minutes: 40
    steps:
      - name: First line - load average (a red under contention carries its own control)
        run: echo "loadavg=$(sysctl -n vm.loadavg)"
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - name: Fetch origin/main for the landing classifier
        shell: bash
        run: git fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main
      - name: Tools the selftest asserts against (assert only - this job mutates nothing on the Mac)
        shell: bash
        run: |
          set -euo pipefail
          python3 -m pip install --disable-pip-version-check --quiet --user pillow jsonschema
          command -v minisign >/dev/null || { echo "minisign ABSENT on the self-hosted Mac: install it by hand (measured present 2026-09-02)"; exit 1; }
          minisign -v
      - name: Run full artifact selftest
        run: python3 -m floati.selftest
"""

# The live harbor CI is the 481afae4 bytes above under EXACTLY FOUR named
# substitutions, and the pin below names all four rather than tolerating a
# diff. Two are the rename out of the projection. The other two are the
# fixture-runner-8 (run 33653526683) remedy: `pip install … --user`, and the Linux
# step that stopped running `sudo apt-get` as the first act. A default-context
# unified diff collapses those last two into one hunk, which is how this pin
# once named three. SequenceMatcher (and unified diff at context 0) sees four.
# A PIN THAT IGNORES A CHANGED STEP IS A LOOSENING, so each new text is pinned
# as an exact literal and the old one is asserted ABSENT — a substitution that
# stops matching must red, not quietly no-op.
HARBOR_NAME_481AFAE4 = "name: selftest\n"
HARBOR_NAME_LIVE = "name: harbor-selftest\n"

HARBOR_CONCURRENCY_481AFAE4 = "group: selftest-${{ github.ref }}"
HARBOR_CONCURRENCY_LIVE = "group: harbor-selftest-${{ github.ref }}"

HARBOR_PIP_481AFAE4 = (
    "          python3 -m pip install --disable-pip-version-check --quiet pillow jsonschema\n"
)
HARBOR_PIP_LIVE = r"""          # fixture-runner-8, run 33653526683: this step assumed hosted ubuntu and ran
          # `sudo apt-get`, which on the self-hosted box died with "sudo: a
          # terminal is required to read the password". The install was never
          # the point - the ASSERTION was - so assert first and install only
          # where installing is possible, and when it is not, say which runner
          # is missing what rather than failing as a password prompt.
          python3 -m pip install --disable-pip-version-check --quiet --user pillow jsonschema
"""

HARBOR_LINUX_STEP_481AFAE4 = (
    "            sudo apt-get update -qq\n"
    "            sudo apt-get install -y -qq minisign\n"
)
HARBOR_LINUX_STEP_LIVE = r"""            if command -v minisign >/dev/null 2>&1; then
              echo "minisign present on ${RUNNER_NAME:-unknown}: nothing to install"
            elif sudo -n true 2>/dev/null; then
              sudo apt-get update -qq
              sudo apt-get install -y -qq minisign
            else
              echo "minisign ABSENT on ${RUNNER_NAME:-unknown} and no passwordless sudo: install it on the runner by hand (measured 2026-09-02, run 33653526683)"
              exit 1
            fi
"""

HARBOR_PARALLEL_NOTE_481AFAE4 = (
    "# and SAYING WHY (absent secret / API failure / offline are three different lines).\n"
)
HARBOR_PARALLEL_NOTE_LIVE = (
    "# and SAYING WHY (absent secret, API failure, and offline are three different lines).\n"
    "# Each selftest leg runs the governed parallel runner through\n"
    "# `floati.selftest --workers`. The Mac leg passes 8. The Linux leg passes\n"
    "# `nproc`, capped at 8 because that is the runner's explicit maximum. Neither\n"
    "# `--profile` nor `--reference` is set, so the runner schedules by test counts.\n"
    "# Output is a new directory under `realpath` of `RUNNER_TEMP`: the runner\n"
    "# refuses a path whose ancestors are not ordinary directories. Omitting\n"
    "# `--workers` keeps the serial suite. Triggers are unchanged.\n"
)

HARBOR_SELFTEST_RUN_481AFAE4 = "        run: python3 -m floati.selftest\n"
HARBOR_LINUX_PARALLEL_LIVE = (
    "        shell: bash\n"
    "        run: |\n"
    "          set -euo pipefail\n"
    "          workers=\"$(nproc)\"\n"
    "          if [ \"$workers\" -gt 8 ]; then\n"
    "            workers=8\n"
    "          fi\n"
    "          output=\"$(realpath \"$RUNNER_TEMP\")/floati-selftest-parallel\"\n"
    "          python3 -m floati.selftest --workers \"$workers\" --output \"$output\"\n"
)
HARBOR_MAC_PARALLEL_LIVE = (
    "        shell: bash\n"
    "        run: |\n"
    "          set -euo pipefail\n"
    "          output=\"$(realpath \"$RUNNER_TEMP\")/floati-selftest-parallel\"\n"
    "          python3 -m floati.selftest --workers 4 --output \"$output\"\n"
)

HARBOR_HISTORY_STEP = """      - name: Require full history for the deployment writer
        shell: bash
        run: |
          set -euo pipefail
          test "$(git rev-parse --is-shallow-repository)" = false || { echo "Full Git history required. Use fetch-depth 0." >&2; exit 1; }
"""

# (from-481afae4, to-live, what it is) — the whole substitution set, in one
# place, so the pin cannot name a subset of the cold diff.
HARBOR_SUBSTITUTION_COUNT = 9
HARBOR_SUBSTITUTIONS = (
    (HARBOR_NAME_481AFAE4, HARBOR_NAME_LIVE, "the workflow name"),
    (
        "          fetch-depth: 0\n      # CI-GREEN-18:",
        "          fetch-depth: 0\n" + HARBOR_HISTORY_STEP + "      # CI-GREEN-18:",
        "the Linux deployment history check",
    ),
    (
        "          fetch-depth: 0\n      - name: Fetch origin/main",
        "          fetch-depth: 0\n" + HARBOR_HISTORY_STEP + "      - name: Fetch origin/main",
        "the Mac deployment history check",
    ),
    (
        HARBOR_CONCURRENCY_481AFAE4,
        HARBOR_CONCURRENCY_LIVE,
        "the concurrency group prefix",
    ),
    (
        HARBOR_PIP_481AFAE4,
        HARBOR_PIP_LIVE,
        "pip install --user (linux job; the Mac job already had --user at 481afae4)",
    ),
    (
        HARBOR_LINUX_STEP_481AFAE4,
        HARBOR_LINUX_STEP_LIVE,
        "the Linux install step (fixture-runner-8 assert-first remedy, run 33653526683)",
    ),
    (
        HARBOR_PARALLEL_NOTE_481AFAE4,
        HARBOR_PARALLEL_NOTE_LIVE,
        "the parallel-runner note in the workflow header",
    ),
    (
        HARBOR_SELFTEST_RUN_481AFAE4,
        HARBOR_LINUX_PARALLEL_LIVE,
        "the Linux selftest leg (nproc workers, capped at 8)",
    ),
    (
        HARBOR_SELFTEST_RUN_481AFAE4,
        HARBOR_MAC_PARALLEL_LIVE,
        "the Mac selftest leg (8 workers)",
    ),
)


def harbor_differing_hunks(before: str, after: str) -> list[tuple[str, int, int, int, int]]:
    """Return SequenceMatcher opcodes that are not equal — the cold-diff hunks.

    Unified diff with default context collapses adjacent edits into one hunk;
    that is how this pin named three substitutions where the delta had four.
    """

    left = before.splitlines(True)
    right = after.splitlines(True)
    matcher = difflib.SequenceMatcher(a=left, b=right)
    return [opcode for opcode in matcher.get_opcodes() if opcode[0] != "equal"]


def one_job(runs_on: str, *, extra: str = "") -> str:
    """A minimal single-job workflow whose runs-on is the shape under test."""

    return (
        "name: probe\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "jobs:\n"
        "  probe-job:\n"
        f"{extra}"
        f"    runs-on: {runs_on}\n"
        "    steps:\n"
        "      - run: echo hello\n"
    )


class WorkflowRunnerFenceTests(unittest.TestCase):
    def scan(self, text: str, *, path: str = WORKFLOW, **kwargs) -> list[dict]:
        return scan_workflow_source(path, text, **kwargs)

    def reasons(self, findings) -> list[str]:
        return sorted(finding["reason"] for finding in findings)

    def assertAccepted(self, text: str, **kwargs) -> None:
        findings = self.scan(text, **kwargs)
        self.assertEqual([], findings, json.dumps(findings, indent=2, sort_keys=True))

    def assertRefused(self, text: str, reason: str, **kwargs) -> list[dict]:
        findings = self.scan(text, **kwargs)
        self.assertTrue(findings, "an unresolvable or unhosted runner was accepted")
        self.assertIn(reason, self.reasons(findings))
        for finding in findings:
            self.assertEqual(WORKFLOW, finding["path"])
            self.assertIn("job", finding)
            self.assertIn("runs_on", finding)
            self.assertIn("detail", finding)
        return findings

    # ---- the allowlist itself -------------------------------------------

    def test_allowlist_is_exactly_the_three_known_hosted_linux_images(self) -> None:
        """Widening the allowlist by one label is rejected."""

        self.assertEqual(
            ("ubuntu-22.04", "ubuntu-24.04", "ubuntu-latest"),
            tuple(sorted(ALLOWED_RUNNER_LABELS)),
        )
        self.assertEqual("public_workflow_runner_unhosted", REFUSAL_CODE)

    # ---- shape 1: literal scalar ----------------------------------------

    def test_shape_01_literal_scalar_label_is_checked(self) -> None:
        """A bare label is read as a label: allowlisted passes, macos-14 refuses."""

        for label in ALLOWED_RUNNER_LABELS:
            with self.subTest(label=label):
                self.assertAccepted(one_job(label))
        refused = self.assertRefused(one_job("macos-14"), "runner_hosted_macos")
        self.assertEqual(["macos-14"], [finding["label"] for finding in refused])
        self.assertEqual(["probe-job"], [finding["job"] for finding in refused])
        self.assertRefused(one_job("floati-mac"), "runner_label_unknown")
        self.assertRefused(one_job("windows-latest"), "runner_hosted_windows")
        self.assertRefused(one_job("self-hosted"), "runner_self_hosted")
        self.assertRefused(one_job("Ubuntu-Latest"), "runner_label_unknown")

    # ---- shape 2: YAML sequence -----------------------------------------

    def test_shape_02_sequence_runs_on_checks_every_item(self) -> None:
        """A label set is checked item by item, not waved through or refused wholesale."""

        self.assertAccepted(one_job("[ubuntu-latest]"))
        refused = self.assertRefused(one_job("[self-hosted, Linux]"), "runner_self_hosted")
        self.assertEqual(
            ["Linux", "self-hosted"],
            sorted(finding["label"] for finding in refused),
        )
        self.assertRefused(one_job("[ubuntu-latest, macos-latest]"), "runner_hosted_macos")

    # ---- shape 3: mapping group/labels form ------------------------------

    def test_shape_03_mapping_group_labels_form(self) -> None:
        """group+labels resolves through labels; a group with no labels is unresolved."""

        self.assertAccepted(
            one_job("")
            .replace(
                "    runs-on: \n",
                "    runs-on:\n      group: hosted\n      labels: [ubuntu-latest]\n",
            )
        )
        self.assertAccepted(
            one_job("")
            .replace(
                "    runs-on: \n",
                '    runs-on:\n      group: hosted\n      labels: "ubuntu-24.04"\n',
            )
        )
        self.assertRefused(
            one_job("").replace("    runs-on: \n", "    runs-on:\n      group: hosted\n"),
            "runner_unresolved",
        )
        self.assertRefused(
            one_job("")
            .replace(
                "    runs-on: \n",
                "    runs-on:\n      group: hosted\n      labels: [self-hosted]\n",
            ),
            "runner_self_hosted",
        )

    # ---- shape 4: matrix -------------------------------------------------

    def test_shape_04_matrix_key_resolves_through_matrix_and_include(self) -> None:
        """The top-level list AND every include entry carrying the key are checked."""

        def with_matrix(matrix: str) -> str:
            return one_job("${{ matrix.os }}", extra=f"    strategy:\n      matrix:\n{matrix}")

        self.assertAccepted(with_matrix("        os: [ubuntu-latest]\n"))
        self.assertAccepted(with_matrix("        os: [ubuntu-22.04, ubuntu-24.04]\n"))

        refused = self.assertRefused(
            with_matrix("        os: [ubuntu-latest, macos-latest]\n"),
            "runner_hosted_macos",
        )
        self.assertEqual(["macos-latest"], [finding["label"] for finding in refused])
        self.assertEqual(["${{ matrix.os }}"], [finding["runs_on"] for finding in refused])

        include_refused = self.assertRefused(
            with_matrix(
                "        os: [ubuntu-latest]\n"
                "        include:\n"
                "          - os: macos-14\n"
                "            flavour: fruit\n"
            ),
            "runner_hosted_macos",
        )
        self.assertEqual(["macos-14"], [finding["label"] for finding in include_refused])

        # No matrix at all, and a matrix that is itself an expression: UNRESOLVED.
        self.assertRefused(one_job("${{ matrix.os }}"), "runner_unresolved")
        self.assertRefused(
            with_matrix("        os: ${{ fromJSON(vars.OS_MATRIX) }}\n"),
            "runner_unresolved",
        )
        self.assertRefused(with_matrix("        arch: [x64]\n"), "runner_unresolved")

    # ---- shape 5: expression carrying a JSON array literal ---------------

    def test_shape_05_expression_json_array_literals_are_extracted(self) -> None:
        """An inline default IS in the file, so its labels are read and checked."""

        self.assertAccepted(one_job("${{ fromJSON('[\"ubuntu-latest\"]') }}"))
        self.assertAccepted(
            one_job("${{ fromJSON(vars.RUNNER_LINUX || '[\"ubuntu-latest\"]') }}")
        )
        refused = self.assertRefused(
            one_job(
                "${{ fromJSON(vars.RUNNER_MACOS || "
                "'[\"self-hosted\",\"macOS\",\"floati-mac\"]') }}"
            ),
            "runner_self_hosted",
        )
        self.assertEqual(
            ["floati-mac", "macOS", "self-hosted"],
            sorted(finding["label"] for finding in refused),
        )

    # ---- shape 6: a variable with no inline default ----------------------

    def test_shape_06_fromjson_variable_without_inline_default_is_unresolved(self) -> None:
        """The value lives in repository settings, not in the file: refuse."""

        refused = self.assertRefused(
            one_job("${{ fromJSON(vars.FLOATI_CI_RUNNER_LINUX) }}"), "runner_unresolved"
        )
        self.assertEqual(1, len(refused))
        self.assertIn("vars.FLOATI_CI_RUNNER_LINUX", refused[0]["runs_on"])
        self.assertRefused(one_job("${{ vars.RUNNER }}"), "runner_unresolved")
        self.assertRefused(one_job("${{ env.RUNNER }}"), "runner_unresolved")

    # ---- shape 7: event-split expression ---------------------------------

    def test_shape_07_event_split_expression_checks_both_branches(self) -> None:
        """Both arms of a cond && A || B expression are labels, and both are read."""

        self.assertAccepted(
            one_job(
                "${{ github.event_name == 'pull_request' "
                "&& fromJSON('[\"ubuntu-latest\"]') "
                "|| fromJSON('[\"ubuntu-24.04\"]') }}"
            )
        )
        refused = self.assertRefused(
            one_job(
                "${{ github.event_name == 'pull_request' "
                "&& fromJSON('[\"ubuntu-latest\"]') "
                "|| fromJSON('[\"self-hosted\",\"macOS\"]') }}"
            ),
            "runner_self_hosted",
        )
        self.assertEqual(
            ["macOS", "self-hosted"],
            sorted(finding["label"] for finding in refused),
        )

    # ---- shape 8: a bare quoted label inside an expression ---------------

    def test_shape_08_bare_quoted_label_inside_expression_is_checked(self) -> None:
        """The round-1 bypass: a label need not be wrapped in fromJSON to be a label."""

        self.assertAccepted(
            one_job("${{ github.event_name == 'push' && 'ubuntu-latest' || 'ubuntu-22.04' }}")
        )
        refused = self.assertRefused(
            one_job("${{ github.event_name == 'push' && 'ubuntu-latest' || 'macos-latest' }}"),
            "runner_hosted_macos",
        )
        self.assertEqual(["macos-latest"], [finding["label"] for finding in refused])

    # ---- shape 9: quoted event tokens vs other quoted tokens -------------

    def test_shape_09_known_event_tokens_ignored_other_tokens_unresolved(self) -> None:
        """Exactly the five event names are non-labels; anything else is unresolved."""

        for event in (
            "merge_group",
            "pull_request",
            "push",
            "schedule",
            "workflow_dispatch",
        ):
            with self.subTest(event=event):
                self.assertAccepted(
                    one_job(
                        f"${{{{ github.event_name == '{event}' "
                        "&& 'ubuntu-latest' || 'ubuntu-latest' }}"
                    )
                )
        self.assertRefused(
            one_job(
                "${{ github.ref == 'refs/heads/main' && 'ubuntu-latest' || 'ubuntu-latest' }}"
            ),
            "runner_unresolved",
        )
        self.assertRefused(
            one_job("${{ github.event_name == 'release' && 'ubuntu-latest' || 'ubuntu-latest' }}"),
            "runner_label_unknown",
        )

    # ---- shape 10: reusable-workflow caller jobs -------------------------

    def test_shape_10_reusable_workflow_caller_jobs(self) -> None:
        """A local callee is scanned on its own; an EXTERNAL callee is refused."""

        caller = (
            "name: probe\n"
            "on:\n"
            "  push:\n"
            "    branches: [main]\n"
            "jobs:\n"
            "  probe-job:\n"
            "    uses: {target}\n"
        )
        self.assertAccepted(
            caller.format(target="./.github/workflows/release-gate.yml"),
            local_workflows=frozenset({".github/workflows/release-gate.yml"}),
        )
        self.assertRefused(
            caller.format(target="./.github/workflows/absent.yml"),
            "runner_unresolved",
            local_workflows=frozenset({".github/workflows/release-gate.yml"}),
        )
        self.assertRefused(
            caller.format(target="other-org/other-repo/.github/workflows/ci.yml@v1"),
            "runner_external_reusable_workflow",
        )
        self.assertRefused(
            one_job("").replace("    runs-on: \n", ""), "runner_absent"
        )

    # ---- shape 11: unparseable, non-mapping, empty population ------------

    def test_shape_11_unparseable_nonmapping_and_empty_population_refuse(self) -> None:
        """An empty population satisfies every must-be-zero, so it is a refusal."""

        self.assertRefused("name: probe\n\tjobs: broken\n", "workflow_unparsed")
        self.assertRefused("", "workflow_not_a_mapping")
        self.assertRefused("# only a comment\n", "workflow_not_a_mapping")
        self.assertRefused("- a\n- b\n", "workflow_not_a_mapping")
        self.assertRefused("name: probe\non:\n  push:\n", "workflow_jobs_invalid")

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self.assertEqual(
                ["workflows_directory_empty"],
                self.reasons(scan_tree(root)),
                "a projection with no workflows directory must refuse, not pass",
            )
            (root / ".github" / "workflows").mkdir(parents=True)
            self.assertEqual(
                ["workflows_directory_empty"], self.reasons(scan_tree(root))
            )
            (root / ".github" / "workflows" / "ok.yml").write_text(
                one_job("ubuntu-latest"), encoding="utf-8"
            )
            self.assertEqual([], scan_tree(root))

    # ---- shape 12: a double-quoted literal inside an expression ----------

    def test_shape_12_double_quoted_literal_in_expression_is_refused(self) -> None:
        """GitHub's grammar rejects it and the extractor cannot see it: refuse outright."""

        refused = self.assertRefused(
            one_job('${{ github.event_name == "push" && \'ubuntu-latest\' || \'ubuntu-latest\' }}'),
            "runner_expression_double_quoted_literal",
        )
        self.assertEqual(1, len(refused))

    # ---- the two files this row exists for -------------------------------

    def test_the_481afae4_harbor_selftest_is_refused_by_name(self) -> None:
        """The projection that carried a self-hosted macOS runner into a fork-PR repo."""

        findings = scan_workflow_source(
            ".github/workflows/selftest.yml", HARBOR_SELFTEST_481AFAE4
        )
        self.assertTrue(findings, "the harbor's own CI must not pass the public fence")
        self.assertEqual(
            ["macos-selftest"], sorted({finding["job"] for finding in findings})
        )
        self.assertEqual(
            ["floati-mac", "macOS", "self-hosted"],
            sorted(finding["label"] for finding in findings),
        )
        self.assertIn("runner_self_hosted", self.reasons(findings))

    def test_the_projected_public_selftest_is_accepted(self) -> None:
        """The inert public workflow this repository authors must pass its own fence."""

        relative = ".github/workflows/selftest.yml"
        text = (REPOSITORY_ROOT / relative).read_text(encoding="utf-8")
        self.assertEqual([], scan_workflow_source(relative, text))
        self.assertIn("AUTHORED ON THE HARBOR", text)
        self.assertIn("github.repository == 'Land-o-Clusters/floati'", text)
        modern = ".github/workflows/selftest-modern.yml"
        modern_text = (REPOSITORY_ROOT / modern).read_text(encoding="utf-8")
        self.assertEqual([], scan_workflow_source(modern, modern_text))
        workflow = load_workflow(modern_text)
        self.assertEqual(MODERN_SELFTEST_TRIGGERS, workflow["on"])
        self.assertEqual(
            "github.repository == 'Land-o-Clusters/floati'",
            workflow["jobs"]["full-selftest"]["if"],
        )

    def test_pypi_workflow_has_only_hosted_linux_and_tag_pushes(self) -> None:
        relative = ".github/workflows/publish-pypi.yml"
        path = REPOSITORY_ROOT / relative
        self.assertTrue(path.is_file(), "The reviewed PyPI workflow must exist.")
        source = path.read_text(encoding="utf-8")
        self.assertEqual([], scan_workflow_source(relative, source))
        workflow = load_workflow(source)
        self.assertEqual({"push": {"tags": ["v*"]}}, workflow["on"])
        self.assertEqual({"contents": "read"}, workflow["permissions"])
        build, publish = (workflow["jobs"][job] for job in ("build", "publish"))
        self.assertNotIn("permissions", build)
        self.assertEqual("build", publish["needs"])
        self.assertEqual("pypi", publish["environment"]["name"])
        self.assertEqual({"id-token": "write"}, publish["permissions"])
        for job in workflow["jobs"].values():
            self.assertIn(job["runs-on"], ALLOWED_RUNNER_LABELS)
            for step in job["steps"]:
                if "uses" in step:
                    self.assertRegex(step["uses"], r"^[^@]+@[0-9a-f]{40}$")

    def test_pypi_workflow_rejects_a_tag_that_disagrees_with_the_package(self) -> None:
        path = REPOSITORY_ROOT / ".github/workflows/publish-pypi.yml"
        self.assertTrue(path.is_file(), "The tag check must run in the PyPI workflow.")
        steps = load_workflow(path.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
        first_shell_step = next(step for step in steps if "run" in step)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pyproject.toml").write_text(
                '[project]\nname = "floati"\nversion = "7.8.9"\n', encoding="utf-8"
            )
            python = root / "python"
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
            python.chmod(0o700)
            for tag, expected_exit in (("v7.8.9", 0), ("v7.8.8", 1)):
                with self.subTest(tag=tag):
                    result = subprocess.run(
                        ["/bin/bash", "-eo", "pipefail", "-c", first_shell_step["run"]],
                        cwd=root,
                        env=dict(os.environ, GITHUB_REF_NAME=tag, PATH=f"{root}:/usr/bin:/bin",
                                 PYTHONPATH=str(REPOSITORY_ROOT)),
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(expected_exit, result.returncode, result.stderr)
                    if expected_exit:
                        self.assertIn("v7.8.9", result.stderr)
                        self.assertIn(tag, result.stderr)

    def test_pypi_workflow_installs_exact_build_tool_versions(self) -> None:
        path = REPOSITORY_ROOT / ".github/workflows/publish-pypi.yml"
        steps = load_workflow(path.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
        install, = [
            line for step in steps for line in step.get("run", "").splitlines()
            if "pip install" in line
        ]
        self.assertRegex(
            install,
            r"^python -m pip install build==[0-9]+\.[0-9]+\.[0-9]+ "
            r"twine==[0-9]+\.[0-9]+\.[0-9]+ packaging==[0-9]+\.[0-9]+$",
        )

    def test_every_workflow_in_this_tree_passes_or_is_private(self) -> None:
        """The harbor's own tree is scanned, so a new unhosted workflow reds here."""

        findings = scan_tree(REPOSITORY_ROOT)
        private = {".github/workflows/harbor-selftest.yml"}
        self.assertEqual(
            [],
            [finding for finding in findings if finding["path"] not in private],
        )

    def test_the_renamed_harbor_workflow_is_the_481afae4_bytes(self) -> None:
        """Only the reviewed historical substitutions and Linux shard changes are admitted."""

        relative = ".github/workflows/harbor-selftest.yml"
        require_private_artifact(self, relative)
        live = (REPOSITORY_ROOT / relative).read_text(encoding="utf-8")

        # Restore the historical comment only in this private byte comparison.
        historical_label = harbor_runner_label()
        substitutions = [
            (old, new.replace("fixture-runner-8", f"{historical_label}-8"), what)
            for old, new, what in HARBOR_SUBSTITUTIONS
        ]

        # Reconstruct the reviewed pre-sharding workflow from the historical fixture.
        baseline = HARBOR_SELFTEST_481AFAE4
        self.assertEqual(HARBOR_SUBSTITUTION_COUNT, len(substitutions))
        for old, new, what in substitutions:
            self.assertIn(old, baseline, what)
            baseline = baseline.replace(old, new, 1)
        self.assertEqual(HARBOR_SUBSTITUTION_COUNT,
                         len(harbor_differing_hunks(HARBOR_SELFTEST_481AFAE4, baseline)))

        for job, following in (("preflight", "\n  macos-selftest:"), ("macos-selftest", None)):
            with self.subTest(job=job):
                marker = f"\n  {job}:\n"
                expected = baseline.split(marker, 1)[1]
                actual = live.split(marker, 1)[1]
                if following is not None:
                    expected = expected.split(following, 1)[0]
                    actual = actual.split(following, 1)[0]
                self.assertEqual(expected, actual)

        # Pin the exact Linux matrix, single-runner check, and hosted verdict.
        # The historical fixture still drives the projection's runner-label controls.
        diff = "".join(difflib.unified_diff(
            baseline.splitlines(keepends=True), live.splitlines(keepends=True), n=0,
        ))
        self.assertEqual(
            "3b1b77c21ba3373f8056a9d1a16d356ba925a614f1882c1c526d303c69606ddf",
            hashlib.sha256(diff.encode()).hexdigest(),
            "harbor workflow moved beyond the reviewed hosted Linux changes",
        )
        modern = REPOSITORY_ROOT / ".github/workflows/harbor-selftest-modern.yml"
        self.assertEqual(
            "ee45c41efea401d6353eb556c7225f0cedf71edda8883bf3166f3f53a28d2817",
            hashlib.sha256(modern.read_bytes()).hexdigest(),
            "modern Harbor workflow moved beyond the reviewed standalone definition",
        )

    def test_hosted_linux_shards_and_verdict_are_reserved_for_main_pushes(self) -> None:
        relative = ".github/workflows/harbor-selftest.yml"
        require_private_artifact(self, relative)
        workflow = load_workflow((REPOSITORY_ROOT / relative).read_text())
        jobs = workflow["jobs"]
        main_push = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
        linux = jobs["linux-selftest"]
        verdict = jobs["linux-selftest-verdict"]
        shards = list(range(1, HOSTED_SHARDS + 1))
        encoded = json.dumps(shards, separators=(",", ":"))
        expected_matrix = "${{ fromJSON((" + main_push + ") && '" + encoded + "' || '[0]') }}"
        expected_verdict = "${{ !cancelled() && (" + main_push + ") }}"
        with self.subTest(route="linux matrix"):
            self.assertEqual({"shard": expected_matrix}, linux["strategy"]["matrix"])
        with self.subTest(route="runner selection"):
            labels = json.dumps(["self-hosted", "Linux", "X64", harbor_runner_label()],
                                separators=(",", ":"))
            self.assertEqual(
                "${{ matrix.shard != 0 && 'ubuntu-24.04' || "
                f"fromJSON('{labels}') }}}}",
                linux["runs-on"],
            )
        with self.subTest(route="verdict"):
            self.assertEqual(expected_verdict, verdict["if"])
            self.assertEqual("ubuntu-24.04", verdict["runs-on"])
        with self.subTest(route="single-runner receipt"):
            step, = [step for step in linux["steps"] if step.get("if") == "matrix.shard == 0"]
            self.assertIn("scripts/verify-ci-shards.py --shards 1", step["run"])

        modern_path = REPOSITORY_ROOT / ".github/workflows/harbor-selftest-modern.yml"
        modern = load_workflow(modern_path.read_text(encoding="utf-8"))
        with self.subTest(route="modern trigger excludes branch pushes"):
            self.assertEqual(MODERN_SELFTEST_TRIGGERS, modern["on"])
        modern_linux = modern["jobs"]["linux-selftest"]
        modern_verdict = modern["jobs"]["linux-selftest-verdict"]
        self.assertEqual("ubuntu-24.04", modern_linux["runs-on"])
        self.assertEqual("ubuntu-24.04", modern_verdict["runs-on"])
        with self.subTest(route="modern matrix"):
            self.assertEqual(
                {"shard": shards, "python": ["3.12.13", "3.13.18"]},
                modern_linux["strategy"]["matrix"],
            )
        for runner, check, version in ((linux, verdict, "3.9"),
                                       (modern_linux, modern_verdict, "${{ matrix.python }}")):
            with self.subTest(runner=version):
                step, = [s for s in runner["steps"] if s.get("if") == "matrix.shard != 0"]
                self.assertIn("scripts/test-parallel.py run --workers 2 ", step["run"])
                self.assertIn(f'--shard-count {HOSTED_SHARDS} --shard-index "$SHARD"', step["run"])
            with self.subTest(verifier=version):
                verify, = [s["run"] for s in check["steps"] if "verify-ci-shards.py" in s.get("run", "")]
                self.assertIn(f'--shards {HOSTED_SHARDS} --python-version {version} --head "$GITHUB_SHA"', verify)
        self.assertEqual(
            {"python": ["3.12.13", "3.13.18"]}, modern_verdict["strategy"]["matrix"]
        )
        self.assertEqual("linux-selftest", modern_verdict["needs"])
        self.assertEqual("${{ !cancelled() }}", modern_verdict["if"])

    def test_harbor_selftest_legs_pass_worker_counts_on_the_same_runners(self) -> None:
        """Both artifact legs call the parallel selftest; hosted macOS stays refused.

        The 481afae4 bytes remain the RED fixture for self-hosted labels. This
        checks the live harbor file's worker invocation without relaxing that
        fixture's runs-on refusals.
        """

        relative = ".github/workflows/harbor-selftest.yml"
        require_private_artifact(self, relative)
        text = (REPOSITORY_ROOT / relative).read_text(encoding="utf-8")
        self.assertIn("branches: [main]", text)
        self.assertIn("pull_request:", text)
        self.assertIn("workflow_dispatch:", text)
        self.assertIn(
            "${{ fromJSON(vars.FLOATI_CI_RUNNER_MACOS || '[\"self-hosted\",\"macOS\",\"floati-mac\"]') }}",
            text,
        )
        self.assertNotIn("macos-latest", text)
        self.assertNotIn("macos-14", text)
        findings = scan_workflow_source(
            ".github/workflows/selftest.yml", HARBOR_SELFTEST_481AFAE4
        )
        self.assertIn("runner_self_hosted", self.reasons(findings))

        linux, _marker, mac = text.partition("\n  macos-selftest:")
        linux_step = linux.split("name: Run full artifact selftest", 1)[1]
        mac_step = mac.split("name: Run full artifact selftest", 1)[1]
        for step in (linux_step, mac_step):
            self.assertIn("python3 -m floati.selftest", step)
            self.assertIn("--workers", step)
            self.assertIn('realpath "$RUNNER_TEMP"', step)
            self.assertLess(
                step.index('realpath "$RUNNER_TEMP"'),
                step.index("python3 -m floati.selftest"),
            )
        self.assertLess(linux_step.index("nproc"), linux_step.index("-gt 8"))
        self.assertLess(
            linux_step.index("-gt 8"),
            linux_step.index("python3 -m floati.selftest"),
        )
        self.assertRegex(mac_step, r"--workers\s+4\b")
        self.assertNotIn("nproc", mac_step)


if __name__ == "__main__":
    unittest.main()
