"""Pin public selftest dependencies for each Python version.

CI-GREEN-12 also rejects the orphan requirements-selftest.txt and its
install command. The modern Pillow pin is scoped to the matrix steps.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from floati.workflow_runner_fence import load_workflow


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
UNPINNED_INSTALL = (
    "python3 -m pip install --disable-pip-version-check --quiet pillow jsonschema"
)
MODERN_INSTALL = (
    "python3 -m pip install --disable-pip-version-check --quiet pillow==13.0.0 jsonschema"
)
SUITE = "python3 -m floati.selftest"
PUBLIC_SELFTEST = ".github/workflows/selftest.yml"
MODERN_SELFTEST = ".github/workflows/selftest-modern.yml"
RELEASE_GATE = ".github/workflows/release-gate.yml"
PUBLIC_WORKFLOWS = (PUBLIC_SELFTEST, RELEASE_GATE, MODERN_SELFTEST)
PINNED_REQUIREMENTS = "requirements-selftest.txt"
ORPHAN_INSTALL = "python3 -m pip install --requirement requirements-selftest.txt"


def pinned_requirements_findings(root: Path) -> list[str]:
    """Return paths that still carry the orphan's pin file or install line."""

    findings: list[str] = []
    pin = root / PINNED_REQUIREMENTS
    if pin.is_file():
        findings.append(PINNED_REQUIREMENTS)
    for relative in PUBLIC_WORKFLOWS:
        path = root / relative
        if not path.is_file():
            findings.append(f"{relative}::<missing>")
            continue
        text = path.read_text(encoding="utf-8")
        if ORPHAN_INSTALL in text:
            findings.append(f"{relative}::requirement-install")
        if PINNED_REQUIREMENTS in text:
            findings.append(f"{relative}::pin-file-named")
    return findings


class RuntimeDependencyFenceTests(unittest.TestCase):
    def test_orphan_pin_file_is_absent(self) -> None:
        self.assertEqual([], pinned_requirements_findings(REPOSITORY_ROOT))
        self.assertFalse((REPOSITORY_ROOT / PINNED_REQUIREMENTS).exists())

    def test_public_workflows_install_version_scoped_dependencies_before_selftest(
        self,
    ) -> None:
        expected_by_workflow = {
            PUBLIC_SELFTEST: [(None, UNPINNED_INSTALL)],
            MODERN_SELFTEST: [("matrix.python != '3.9'", MODERN_INSTALL)],
            RELEASE_GATE: [(None, UNPINNED_INSTALL)],
        }
        for relative, expected_installs in expected_by_workflow.items():
            with self.subTest(workflow=relative):
                text = (REPOSITORY_ROOT / relative).read_text(encoding="utf-8")
                job = load_workflow(text)["jobs"]["full-selftest"]
                steps = job["steps"]
                suite_index, = [i for i, step in enumerate(steps) if step.get("run") == SUITE]
                installs = [
                    (i, step.get("if"), line)
                    for i, step in enumerate(steps)
                    for line in step.get("run", "").splitlines()
                    if "pip install" in line
                ]
                self.assertEqual(
                    expected_installs, [(condition, line) for _, condition, line in installs]
                )
                self.assertTrue(all(i < suite_index for i, _, _ in installs))
                self.assertNotIn("jsonschema==", text.lower())
                if relative == MODERN_SELFTEST:
                    self.assertEqual(
                        {"python": ["3.12.13", "3.13.18"]},
                        job["strategy"]["matrix"],
                    )
                    setup, = [
                        step for step in steps
                        if step.get("uses", "").startswith("actions/setup-python@")
                    ]
                    self.assertEqual("${{ matrix.python }}", setup["with"]["python-version"])

    def test_control_orphan_pin_file_and_requirement_install_are_findings(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / PINNED_REQUIREMENTS).write_text(
                "jsonschema==4.25.1\nPillow==11.3.0\n",
                encoding="utf-8",
            )
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "selftest.yml").write_text(
                f"run: {ORPHAN_INSTALL}\nrun: {SUITE}\n",
                encoding="utf-8",
            )
            (workflows / "release-gate.yml").write_text(
                f"{UNPINNED_INSTALL}\n{SUITE}\n",
                encoding="utf-8",
            )
            (workflows / "selftest-modern.yml").write_text(
                f"{MODERN_INSTALL}\n{SUITE}\n", encoding="utf-8"
            )
            self.assertEqual(
                [
                    PINNED_REQUIREMENTS,
                    ".github/workflows/selftest.yml::requirement-install",
                    ".github/workflows/selftest.yml::pin-file-named",
                ],
                pinned_requirements_findings(root),
            )

    def test_control_unpinned_install_before_suite_is_not_a_finding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            body = f"{UNPINNED_INSTALL}\n{SUITE}\n"
            (workflows / "selftest.yml").write_text(body, encoding="utf-8")
            (workflows / "release-gate.yml").write_text(body, encoding="utf-8")
            (workflows / "selftest-modern.yml").write_text(
                f"run: {MODERN_INSTALL}\nrun: {SUITE}\n", encoding="utf-8"
            )
            self.assertEqual([], pinned_requirements_findings(root))


if __name__ == "__main__":
    unittest.main()
