"""Opt-in R8.2 witness. Use a disposable store and a scratch HOME.

Linux requires a private dbus-run-session and an unlocked disposable keyring.
Darwin requires an unlocked, disposable keychain named by FLOATI_QUAL_KEYCHAIN.
This drives the shipped helper adapter below the intentional production refusal.

The property: a key write cannot take effect after its caller dies unobserved.
A real writer process issues `replace`; the test SIGKILLs it at each point of
the write sequence and reads through a fresh store. Every reading is either
OUTSTANDING (a writer may still land) or a value that never changes again.
"""
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from floati import cross_keychain, cross_secret_service
from floati.cross_keystore import (KeychainStore, ReadOutcome, SecretServiceStore, WriteOutcome, _slot_file,
                                   _trusted_client)
from floati.root import FloatiRoot


_OLD = b"qualification predecessor"
_NEW = b"qualification successor"
_SLOT = "sentinel"
_DEADLINE = 20

# The write sequence, in order. "helper killed too" models the machine losing
# the writer and its helper together before the helper sent its request.
_CUTS = (
    "before intent",
    "intent recorded",
    "helper in flight",
    "helper killed too",
    "helper returned",
    "settled",
)


def _store(root_path):
    root = FloatiRoot.open(root_path, "qualification")
    if sys.platform == "darwin":
        # Importing tests pins HOME per process, so the writer process and this
        # one name the one disposable keychain by an absolute path instead.
        keychain = Path(os.environ.get("FLOATI_QUAL_KEYCHAIN", ""))
        if not keychain.is_absolute() or not keychain.is_file() or keychain.is_symlink():
            raise RuntimeError("a disposable qualification keychain is required")
        client = Path(cross_keychain.__file__).resolve()
        if not _trusted_client(client, KeychainStore.digest):
            raise RuntimeError("the shipped keychain client is untrusted")
        return KeychainStore(root, client, keychain)
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").split(",")[0]
    if sys.platform != "linux" or not address.startswith("unix:path=\x2ftmp/dbus-"):
        raise RuntimeError("a private dbus-run-session is required")
    client = Path(cross_secret_service.__file__).resolve()
    if not _trusted_client(client):
        raise RuntimeError("the shipped Secret Service client is untrusted")
    return SecretServiceStore(root, client, address[len("unix:path="):])


def _writer(root_path, cut, control_fd):
    store = _store(root_path)
    issue = store._issue.__func__.__code__
    record = store._issue_recorded.__func__.__code__
    settle = store._settle.__func__.__code__
    with socket.socket(fileno=control_fd) as control:
        inside_issue = request_queued = False

        def park():
            control.send(b"cut")
            control.recv(1)

        def profile(frame, event, arg):
            nonlocal inside_issue, request_queued
            code = frame.f_code
            if code is issue:
                if event == "call":
                    inside_issue = True
                    if cut == "intent recorded":
                        park()
                elif event == "return":
                    inside_issue = False
                    if cut == "helper returned":
                        park()
                return
            if cut == "before intent" and code is record and event == "call":
                park()
            elif cut == "settled" and code is settle and event == "return" and frame.f_locals.get("path"):
                if not frame.f_locals["path"].exists():
                    park()
            elif cut in ("helper in flight", "helper killed too") and inside_issue:
                if code is subprocess.Popen.__init__.__code__ and event == "return":
                    # Freeze the actual executable before Python sends the secret.
                    helper = frame.f_locals["self"]
                    os.kill(helper.pid, signal.SIGSTOP)
                    _, status = os.waitpid(helper.pid, os.WUNTRACED)
                    if not os.WIFSTOPPED(status):
                        raise RuntimeError("the real helper did not stop")
                    socket.send_fds(control, [str(helper.pid).encode()], [helper.stdout.fileno()])
                elif (code is subprocess.Popen._communicate.__code__
                        and event == "c_return" and arg is os.write and not request_queued):
                    # The short payload is now in the OS pipe. The helper is still
                    # stopped, so the writer cannot win a race against readback.
                    request_queued = True
                    park()

        sys.setprofile(profile)
        try:
            store.replace(_SLOT, _OLD, _NEW)
        finally:
            sys.setprofile(None)
    raise RuntimeError("writer exited without being cut")


class HelperDeathTests(unittest.TestCase):
    def test_key_value_cannot_change_after_its_writer_dies(self):
        for cut in _CUTS:
            with self.subTest(cut=cut), TemporaryDirectory(dir=Path.home()) as directory:
                store = _store(directory)
                try:
                    # The fenced adapter reads only values it wrote, so seed through it.
                    self.assertIs(store.replace(_SLOT, None, _OLD), WriteOutcome.APPLIED)
                    self.assertEqual(self._conclusive(store), _OLD, "predecessor control failed")
                    self._cut_writer(directory, cut)
                finally:
                    store._issue(_SLOT, None)

    def test_replacement_reports_its_own_outcome(self):
        with TemporaryDirectory(dir=Path.home()) as directory:
            store = _store(directory)
            try:
                self.assertIs(store.observe(_SLOT).outcome, ReadOutcome.CONFIRMED_ABSENT)
                self.assertIs(store.replace(_SLOT, _OLD, _NEW), WriteOutcome.UNAPPLIED)
                self.assertIs(store.replace(_SLOT, None, _OLD), WriteOutcome.APPLIED)
                self.assertEqual(self._conclusive(store), _OLD)
                self.assertIs(store.replace(_SLOT, None, _NEW), WriteOutcome.UNAPPLIED)
                self.assertIs(store.replace(_SLOT, _OLD, _NEW), WriteOutcome.APPLIED)
                self.assertEqual(self._conclusive(store), _NEW)
                self.assertIs(store.replace(_SLOT, _NEW, None), WriteOutcome.APPLIED)
                self.assertIs(store.observe(_SLOT).outcome, ReadOutcome.CONFIRMED_ABSENT)
                self.assertEqual(self._intents(directory), [])
            finally:
                store._issue(_SLOT, None)

    def test_a_helper_the_adapter_killed_leaves_the_slot_fenced(self):
        # subprocess.run kills a helper past its deadline. Its request may
        # already be queued in the backend, so reading the predecessor back
        # must not settle the intent as unapplied.
        with TemporaryDirectory(dir=Path.home()) as directory:
            store = _store(directory)
            store.timeout = 1
            try:
                self.assertIs(store.replace(_SLOT, None, _OLD), WriteOutcome.APPLIED)

                def freeze(frame, event, arg):
                    if (frame.f_code is subprocess.Popen.__init__.__code__
                            and event == "return" and self.issuing):
                        os.kill(frame.f_locals["self"].pid, signal.SIGSTOP)

                self.issuing = False
                real_issue = store._issue

                def issue(*args, **kwargs):
                    self.issuing = True
                    return real_issue(*args, **kwargs)

                store._issue = issue
                sys.setprofile(freeze)
                try:
                    outcome = store.replace(_SLOT, _OLD, _NEW)
                finally:
                    sys.setprofile(None)
                    del store._issue
                self.assertIs(outcome, WriteOutcome.UNKNOWN)
                self.assertEqual(len(self._intents(directory)), 1)
                for fresh in (_store(directory), store):
                    self.assertIs(fresh.observe(_SLOT).outcome, ReadOutcome.UNKNOWN)
                    self.assertIs(fresh.replace(_SLOT, _OLD, _NEW), WriteOutcome.UNKNOWN)
                self.assertEqual(len(self._intents(directory)), 1)
            finally:
                store._issue(_SLOT, None)

    def _intents(self, directory):
        # The slot's one settled fence record stays by design. Anything else is left over.
        folder = FloatiRoot.open(directory, "qualification").tenant_home / "cross-keystore"
        fence = _slot_file(_SLOT, ".fence")
        return sorted(path.name for path in folder.iterdir() if path.name != fence) if folder.is_dir() else []

    def _conclusive(self, store):
        current = store.observe(_SLOT)
        self.assertIs(current.outcome, ReadOutcome.PRESENT, "real helper readback unavailable")
        self.assertTrue(current.value in (_OLD, _NEW), "readback matched neither test value")
        return current.value

    def _settled(self, directory):
        """Poll fresh stores until no live writer remains, then recover in the maintenance pass.

        A plain read never settles a dead writer's intent (R1-a); only the
        maintenance pass's repair does.
        """
        deadline = monotonic() + _DEADLINE
        while True:
            store = _store(directory)
            if store.observe(_SLOT).outcome is not ReadOutcome.OUTSTANDING:
                break
            self.assertLess(monotonic(), deadline, "a live writer never finished")
            sleep(0.05)
        with store.maintenance() as grant:
            current = store.repair_intent(_SLOT, grant)
        self.assertIs(current.outcome, ReadOutcome.PRESENT, "recovery did not settle")
        return current.value

    def _await_helper_eof(self, descriptor):
        deadline = monotonic() + _DEADLINE
        while True:
            remaining = max(0, deadline - monotonic())
            self.assertTrue(select.select([descriptor], [], [], remaining)[0], "helper output stayed open")
            if not os.read(descriptor, 4096):
                return

    def _cut_writer(self, directory, cut):
        first, second = socket.socketpair(type=socket.SOCK_DGRAM)
        with first, second, subprocess.Popen(
            [sys.executable, "-B", "-m", "tests.qualify_cross_keystore",
             "--writer", directory, cut, str(second.fileno())],
            pass_fds=(second.fileno(),),
        ) as writer:
            first.settimeout(_DEADLINE)
            helper_pid = helper_output = None
            try:
                if cut in ("helper in flight", "helper killed too"):
                    message, fds, _, _ = socket.recv_fds(first, 64, 1)
                    helper_pid = int(message)
                    helper_output, = fds
                self.assertEqual(first.recv(64), b"cut")
                writer.kill()
                self.assertEqual(writer.wait(timeout=_DEADLINE), -signal.SIGKILL)
                if cut == "helper in flight":
                    self._survivor(directory, helper_pid, helper_output)
                    helper_pid = None
                    return
                if cut == "helper killed too":
                    os.kill(helper_pid, signal.SIGKILL)
                    helper_pid = None
                    self._await_helper_eof(helper_output)
                expected = _NEW if cut in ("helper returned", "settled") else _OLD
                self.assertEqual(self._settled(directory), expected,
                                 "wrong value after the writer was reaped and recovery ran")
                self.assertEqual(self._intents(directory), [], "a settled write left its intent behind")
            finally:
                if writer.poll() is None:
                    writer.kill()
                if helper_pid is not None:
                    os.kill(helper_pid, signal.SIGKILL)
                if helper_output is not None:
                    os.close(helper_output)

    def _survivor(self, directory, helper_pid, helper_output):
        """The real helper outlives its writer, stopped with the request queued."""
        fresh = _store(directory)
        for _ in range(3):
            self.assertIs(fresh.observe(_SLOT).outcome, ReadOutcome.OUTSTANDING,
                          "a surviving writer was reported as a settled value")
        self.assertIs(fresh.replace(_SLOT, _OLD, _NEW), WriteOutcome.OUTSTANDING,
                      "a second writer was admitted beside a live one")
        os.kill(helper_pid, signal.SIGCONT)
        # EOF is an event from the helper pipe. It is not a backend drain
        # certificate: recovery below is what orders the later read.
        self._await_helper_eof(helper_output)
        self.assertEqual(self._settled(directory), _NEW, "the surviving write was not recovered forward")
        self.assertEqual(self._intents(directory), [], "a settled write left its intent behind")
        for _ in range(3):
            self.assertEqual(self._conclusive(_store(directory)), _NEW, "a settled key changed again")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--writer"]:
        _writer(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    else:
        unittest.main()
