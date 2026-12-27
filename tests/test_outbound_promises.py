"""The README's outbound promises, checked by watching a real local listener.

tests/test_no_listener_fence.py counts the outbound paths in the source. These
tests run the product and look at what arrives.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from floati import cross_optin
from floati.cli import _require_banked_sha, main
from floati.cross_keystore import FixtureStore
from floati.errors import ProtocolRefusal
from floati.ids import uuid7_hex
from tests.temp_roots import REAL_TEMP_ROOT


class _Listener:
    """A loopback server that records the first bytes of each connection."""

    def __init__(self):
        self.seen: list[bytes] = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        while True:
            try:
                peer, _ = self._server.accept()
            except OSError:
                return
            with peer:
                peer.settimeout(2)
                data = None
                try:
                    data = peer.recv(64)
                    self.seen.append(data)
                    peer.sendall(b"HTTP/1.0 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    self.seen.append(b"")
                if data == b"marker":
                    return

    def __enter__(self):
        try:
            self._thread.start()
        except BaseException:
            self._server.close()
            raise
        return self

    def __exit__(self, *_):
        # The marker follows every earlier connection. Stop before closing so
        # an old accept cannot consume a connection on a reused descriptor.
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as marker:
                marker.sendall(b"marker")
                marker.recv(16)
        except BaseException:
            with contextlib.suppress(OSError):
                self._server.shutdown(socket.SHUT_RDWR)
            raise
        finally:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise AssertionError("listener did not stop")
            self._server.close()
        assert self.seen and self.seen[-1] == b"marker", self.seen
        self.seen.pop()


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["/usr/bin/git", "-C", str(repository), *arguments], check=True, capture_output=True,
                   env={"PATH": "/usr/bin:/bin", "HOME": str(repository), "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_CONFIG_NOSYSTEM": "1"})


class OutboundPromiseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()

    def test_reconciliation_asks_the_named_git_remote(self) -> None:
        """The counted Git path is real, and this listener can see it."""
        from floati.effect_reconciliation_observer import _remote_result
        from floati.effect_reconciliation_protocol import build_request

        with _Listener() as listener:
            coordinate = f"https://127.0.0.1:{listener.port}/owner/repository.git"
            suffix = uuid7_hex()
            result = _remote_result(build_request(
                operation_id="effect-op-" + suffix, current_evidence_id="effect-unknown-" + suffix,
                adapter="git_remote_explicit",
                target={"kind": "git_remote_ref", "coordinate": coordinate,
                        "identity_digest": hashlib.sha256(coordinate.encode()).hexdigest()},
                expected_confirmation={"kind": "git_remote_ref_equals", "locator": "refs/heads/main",
                                       "expected_digest": "a" * 40},
                budget_claim={"git": 1}, local_repository_identity=None, request_id=suffix), None)
        self.assertEqual("unknown", result.outcome)
        self.assertTrue(listener.seen, "the listener must be able to see a Git connection")
        self.assertTrue(all(first.startswith(b"\x16\x03") for first in listener.seen), listener.seen)

    def test_send_check_reads_a_partial_clone_without_contacting_its_remote(self) -> None:
        """An absent commit is a local answer, even where Git could fetch it."""
        with _Listener() as listener:
            _git(self.directory, "init", "-q")
            _git(self.directory, "remote", "add", "origin", f"http://127.0.0.1:{listener.port}/owner/repository.git")
            for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                               ("remote.origin.promisor", "true"), ("remote.origin.partialclonefilter", "blob:none")):
                _git(self.directory, "config", key, value)
            with self.assertRaises(ProtocolRefusal) as refused:
                _require_banked_sha("a" * 40, repository=str(self.directory))
        self.assertEqual([], listener.seen, "a local check contacted the repository's remote")
        self.assertEqual("sha_absent", refused.exception.code)

    def test_cross_machine_commands_connect_to_nothing_before_the_folder_is_on(self) -> None:
        """README, Data boundaries: both cross-machine paths stay closed until a person turns the folder on.

        First this checkout as it is, then an installation whose key store works. If a command here
        connects, change that README sentence and docs/TRUTH-GUARANTEES.md in the same commit.
        """
        root = self.directory / "fleet"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, main(["init", "--root", str(root), "--solo", "me", "--harness", "Codex"]))
        project = self.directory / "project"
        project.mkdir()
        _git(project, "init", "-q")
        _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "banked")
        _git(project, "update-ref", "refs/remotes/origin/main", "HEAD")
        sha = subprocess.run(["/usr/bin/git", "-C", str(project), "rev-parse", "HEAD"], check=True,
                             capture_output=True, text=True).stdout.strip()
        message = ["--root", str(root), "--from", "me", "--to", "peer:desk/builder-a", "--repo", "demo",
                   "--sha", sha, "--repository", str(project), "--doc", "README.md", "--note", "Is it ready?"]
        before = sorted(path.relative_to(root) for path in root.rglob("*"))
        with _Listener() as listener:
            address = f"127.0.0.1:{listener.port}"
            commands = (
                ["cross", "pair", "join", "--root", str(root), "--address", address],
                ["cross", "pair", "show", "--root", str(root), "--address", address],
                ["send", *message, "--idempotency-key", "one"],
                ["ask", *message, "--idempotency-key", "two", "--session", "session-one",
                 "--wait-seconds", "0"],
            )

            def refused(arguments) -> str:
                output = io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    code = main(arguments)
                self.assertNotEqual(0, code, output.getvalue())
                return json.loads(output.getvalue())["evidence"]["code"]

            for arguments in commands:
                with self.subTest(command=arguments[:3], installed=False):
                    self.assertEqual("cross_key_store_unavailable", refused(arguments))

            install = self.directory / "install"
            (install / ".floati-install").mkdir(mode=0o700, parents=True)
            store = FixtureStore()
            with mock.patch.object(cross_optin, "open_backend", side_effect=lambda opened, *_: (
                    store, cross_optin.InstalledInventory(opened, store, install))):
                for arguments in commands:
                    with self.subTest(command=arguments[:3], installed=True):
                        self.assertNotEqual("cross_key_store_unavailable", refused(arguments))
            self.assertEqual({}, store._items)
        self.assertEqual([], listener.seen)
        self.assertEqual(before, sorted(path.relative_to(root) for path in root.rglob("*")))


if __name__ == "__main__":
    unittest.main()
