"""NET-CROSS-1d: the installed SSH client is bound to a device qualification record (car floati-20-pairing).

The record `<install>/.floati-install/ssh-qualification.json` names the exact client, the
SHA-256 of its bytes, the qualified modes and whether the bootstrap relay is qualified. Floati
never writes it: the attended device check does. With no valid record, every target refuses.
"""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT


_CLIENT = "/usr/bin/ssh"


def _record(executable=_CLIENT, *, modes=("strict", "delegated"), bootstrap=True, digest=None):
    if digest is None:
        digest = hashlib.sha256(Path(executable).read_bytes()).hexdigest()
    body = {"schema_version": 1, "executable": executable, "sha256": digest, "modes": sorted(modes),
            "bootstrap": bootstrap}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"


class SshQualificationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.metadata = self.directory / "install" / ".floati-install"
        self.metadata.mkdir(mode=0o700, parents=True)
        self.spawned = []
        spawn = patch("floati.cross_ssh.SshProcess", side_effect=lambda target, bootstrap: self.spawned.append(
            (target, bootstrap)) or "spawned")
        spawn.start()
        self.addCleanup(spawn.stop)

    def write(self, payload, mode=0o600):
        path = self.metadata / "ssh-qualification.json"
        if path.exists():
            path.unlink()
        path.write_bytes(payload)
        path.chmod(mode)

    def runtime(self):
        from floati.cross_ssh_qualification import installed_ssh_runtime

        return installed_ssh_runtime(self.metadata)

    def targets(self):
        from floati.cross_ssh import SshTarget

        return (SshTarget("me", "192.0.2.10", 22, "/usr/local/bin/floati", None),
                SshTarget("me", "192.0.2.10", 22, "/usr/local/bin/floati", "desk"))

    def opens(self, target, bootstrap):
        try:
            return self.runtime().open(target, bootstrap=bootstrap) == "spawned"
        except ProtocolRefusal as exc:
            self.assertEqual("cross_runtime_unsupported", exc.code)
            return False

    def test_no_record_refuses_every_target_and_mode_before_any_spawn(self):
        strict, delegated = self.targets()
        for target in (strict, delegated):
            for bootstrap in (False, True):
                with self.subTest(alias=target.alias, bootstrap=bootstrap):
                    self.assertIs(False, self.opens(target, bootstrap))
        self.assertEqual([], self.spawned)

    def test_a_record_admits_exactly_its_client_modes_and_bootstrap(self):
        strict, delegated = self.targets()
        self.write(_record(modes=("strict",), bootstrap=False))
        self.assertIs(True, self.opens(strict, False))
        self.assertIs(False, self.opens(strict, True), "an unqualified bootstrap relay was admitted")
        self.assertIs(False, self.opens(delegated, False), "an unqualified delegated mode was admitted")
        self.write(_record(modes=("strict", "delegated"), bootstrap=True))
        self.assertIs(True, self.opens(delegated, True))
        self.assertEqual([(strict, False), (delegated, True)], self.spawned)

    def test_a_changed_client_or_an_untrusted_client_refuses(self):
        strict, _ = self.targets()
        self.write(_record(digest="0" * 64))
        self.assertIs(False, self.opens(strict, False), "a client whose bytes changed since qualification was admitted")
        planted = self.directory / "ssh"
        shutil.copyfile(_CLIENT, planted)
        planted.chmod(0o755)
        self.write(_record(str(planted)))
        with patch("floati.cross_ssh._SSH_EXECUTABLE", str(planted)):
            self.assertIs(False, self.opens(strict, False), "a client not owned by root was admitted")
        self.assertEqual([], self.spawned)

    def test_a_malformed_or_exposed_record_refuses(self):
        strict, _ = self.targets()
        valid = _record()
        body = json.loads(valid)
        cases = {
            "group readable": (valid, 0o640),
            "extra field": (json.dumps(dict(body, note="x"), sort_keys=True, separators=(",", ":")).encode() + b"\n",
                            0o600),
            "unknown mode": (json.dumps(dict(body, modes=["strict", "trusted"]), sort_keys=True,
                                        separators=(",", ":")).encode() + b"\n", 0o600),
            "non-canonical": (json.dumps(body, sort_keys=True, indent=1).encode() + b"\n", 0o600),
            "another client": (_record().replace(_CLIENT.encode(), b"/usr/local/bin/ssh"), 0o600),
        }
        for name, (payload, mode) in cases.items():
            with self.subTest(record=name):
                self.write(payload, mode)
                self.assertIs(False, self.opens(strict, False))
        self.assertEqual([], self.spawned)

    def test_the_installed_peer_and_pair_services_dial_through_the_binding(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.cross_pair_adapter import open_pair_services
        from floati.root import FloatiRoot

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        store = FixtureStore()
        install = self.metadata.parent

        def installed(*_):
            effects = cross_optin.InstalledInventory(root, store, install)
            effects.unit_directories = (self.directory / "units",)
            return store, effects

        strict, _ = self.targets()
        with patch.object(cross_optin, "open_backend", side_effect=installed),\
                patch.object(cross_optin, "_installed_destination", return_value=install),\
                patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()),\
                redirect_stderr(StringIO()):
            self.assertEqual(0, main(["cross", "enable", "--root", str(path)]))
            peer = cross_optin._installed_services()
            services = open_pair_services(root)
        for name, open_ssh in (("peer", lambda: peer.transport._ssh_runtime.open(strict, bootstrap=False)),
                               ("services", lambda: services.open_ssh(strict, bootstrap=False))):
            with self.subTest(dialler=name):
                if (self.metadata / "ssh-qualification.json").exists():
                    (self.metadata / "ssh-qualification.json").unlink()
                with self.assertRaises(ProtocolRefusal):
                    open_ssh()
                self.write(_record(modes=("strict",), bootstrap=False))
                self.assertEqual("spawned", open_ssh())


if __name__ == "__main__":
    unittest.main()
