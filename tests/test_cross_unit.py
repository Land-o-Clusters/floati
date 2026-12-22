"""NET-LAN-1b-ii: the listener's unit, its start and C3 readback, its removal, the orphan unit and uninstall.

Dark behind the closed production gate. No test here runs the real launchctl or systemctl: a fixture
runner stands in for the unit manager. No test opens a socket: the LISTEN measurement is injected, and
the measurement's own logic is tested over a live child process that listens on nothing.
"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT


_UNIT = {"darwin": "launchd", "linux": "systemd-user"}.get(sys.platform)
_SYSTEMCTL = "/usr/bin/systemctl"
_ADDRESS = "127.0.0.1:47211"


class FakeUnitManager:
    """launchctl and systemctl over a dictionary: what the fixed vectors would do, and a record of them."""

    def __init__(self, directory, pid=4242):
        self.directory, self.pid = Path(directory), pid
        self.calls, self.loaded, self.stuck, self.fail_load = [], set(), False, False

    def __call__(self, argv):
        self.calls.append(tuple(argv))
        out, code = "", 0
        if argv[0] == "/bin/launchctl":
            verb, target = argv[1], argv[-1]
            label = Path(target).name.removesuffix(".plist") if verb == "bootstrap" else target.rsplit("/", 1)[-1]
            if verb == "bootstrap" and self.fail_load:
                code = 5
            elif verb == "bootstrap":
                self.loaded.add(label)
            elif verb == "print":
                if label in self.loaded:
                    out = f"{target} = {{\n\tstate = running\n\tPID = {self.pid}\n}}\n" if self.pid else "state = waiting\n"
                else:
                    code = 113
            elif verb == "bootout" and not self.stuck:
                self.loaded.discard(label)
        else:
            verb, label = argv[2], argv[-1]
            if verb == "enable" and self.fail_load:
                code = 1
            elif verb == "enable":
                self.loaded.add(label)
            elif verb == "disable" and not self.stuck:
                self.loaded.discard(label)
            elif verb == "is-active":
                out, code = ("active\n", 0) if label in self.loaded else ("inactive\n", 3)
            elif argv[3:5] == ("-p", "MainPID"):
                out = f"{self.pid if label in self.loaded and self.pid else 0}\n"
            elif argv[3:5] == ("-p", "LoadState"):
                out = "loaded\n" if label in self.loaded or (self.directory / label).exists() else "not-found\n"
        return subprocess.CompletedProcess(argv, code, out, "")


class UnitDocumentTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def document(self, unit):
        from floati.cross_listen import unit_label
        from floati.cross_unit import unit_document

        root, launcher = str(self.directory / "fleet"), str(self.directory / "install" / "scripts" / "floati")
        label = unit_label(root, unit)
        return label, root, launcher, unit_document(unit, label, launcher, "d" * 32, root)

    def test_the_written_unit_carries_exactly_the_ruled_restart_keys(self):
        from floati.cross_unit import unit_identity

        label, root, launcher, payload = self.document("launchd")
        self.assertEqual({"Label": label, "ProgramArguments": [launcher, "cross", "listen"], "RunAtLoad": True,
                          "KeepAlive": True, "ThrottleInterval": 30}, plistlib.loads(payload))
        self.assertEqual({"label": label, "launcher": launcher, "token": "d" * 32, "root": root},
                         unit_identity("launchd", payload))
        label, root, launcher, payload = self.document("systemd-user")
        sections, current = {}, None
        for line in payload.decode("utf-8").splitlines():
            if line.startswith("[") and line.endswith("]"):
                current = sections.setdefault(line[1:-1], {})
            elif line and not line.startswith("#"):
                key, _, value = line.partition("=")
                current[key] = value
        self.assertEqual({"Unit": {"Description": "Floati cross-machine listener"},
                          "Service": {"Type": "simple", "ExecStart": f'"{launcher}" "cross" "listen"',
                                      "Restart": "always", "RestartSec": "30"},
                          "Install": {"WantedBy": "default.target"}}, sections)
        self.assertEqual({"label": label, "launcher": launcher, "token": "d" * 32, "root": root},
                         unit_identity("systemd-user", payload))

    def test_a_changed_byte_is_not_this_products_unit(self):
        from floati.cross_unit import unit_identity

        for unit in ("launchd", "systemd-user"):
            _, _, _, payload = self.document(unit)
            for changed in (payload.replace(b"30", b"10"), payload + b"\n", payload.replace(b"listen", b"listen2"),
                            payload[:-2] + payload[-1:]):
                with self.subTest(unit=unit, changed=changed[-40:]):
                    self.assertNotEqual(payload, changed)
                    self.assertIsNone(unit_identity(unit, changed))


class ListenerUnitTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.units = self.directory / "units"

    def unit(self, kind, manager):
        from floati.cross_listen import unit_label
        from floati.cross_unit import ListenerUnit, unit_document

        label = unit_label(str(self.directory / "fleet"), kind)
        unit = ListenerUnit(kind, label, self.units, runner=manager, uid=501, systemctl=_SYSTEMCTL)
        return unit, unit_document(kind, label, str(self.directory / "floati"), "d" * 32, str(self.directory / "fleet"))

    def test_load_and_remove_speak_only_the_fixed_vectors_and_prove_the_unload(self):
        import stat

        for kind in ("launchd", "systemd-user"):
            with self.subTest(unit=kind):
                manager = FakeUnitManager(self.units)
                unit, payload = self.unit(kind, manager)
                self.assertEqual(("absent", None, None), (unit.state(), unit.read(), unit.pid()))
                unit.write(payload)
                self.assertEqual((payload, 0o600), (unit.read(), stat.S_IMODE(unit.path.lstat().st_mode)))
                self.assertTrue(unit.load())
                self.assertEqual(("loaded", 4242), (unit.state(), unit.pid()))
                self.assertTrue(unit.remove())
                self.assertEqual(("absent", None), (unit.state(), unit.read()))
                self.assertFalse(unit.path.exists())
                label, path = unit.label, str(unit.path)
                if kind == "launchd":
                    target = f"gui/501/{label}"
                    expected = [("/bin/launchctl", "print", target), ("/bin/launchctl", "print", target),
                                ("/bin/launchctl", "bootstrap", "gui/501", path),
                                ("/bin/launchctl", "print", target), ("/bin/launchctl", "print", target),
                                ("/bin/launchctl", "print", target), ("/bin/launchctl", "bootout", target),
                                ("/bin/launchctl", "print", target), ("/bin/launchctl", "print", target)]
                else:
                    show = (_SYSTEMCTL, "--user", "show", "-p")
                    expected = [(*show, "LoadState", "--value", label), (*show, "MainPID", "--value", label),
                                (_SYSTEMCTL, "--user", "daemon-reload"),
                                (_SYSTEMCTL, "--user", "enable", "--now", label),
                                (*show, "LoadState", "--value", label), (*show, "MainPID", "--value", label),
                                (_SYSTEMCTL, "--user", "disable", "--now", label),
                                (_SYSTEMCTL, "--user", "is-active", label),
                                (_SYSTEMCTL, "--user", "daemon-reload"),
                                (*show, "LoadState", "--value", label), (*show, "LoadState", "--value", label)]
                self.assertEqual(expected, manager.calls)
                self.units.rmdir()

    def test_a_unit_the_manager_will_not_unload_keeps_its_file(self):
        for kind in ("launchd", "systemd-user"):
            with self.subTest(unit=kind):
                manager = FakeUnitManager(self.units)
                unit, payload = self.unit(kind, manager)
                unit.write(payload)
                unit.load()
                manager.stuck = True
                self.assertFalse(unit.remove())
                self.assertEqual(payload, unit.read(), "the file went while its unit stayed loaded")
                manager.stuck = False
                self.assertTrue(unit.remove())
                self.units.rmdir()

    def test_the_measurement_needs_a_registration_a_live_process_and_a_listen_together(self):
        from floati.cross_unit import listening_addresses
        from floati.quiet_window import NativeHost

        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
            try:
                record = dict(kind="remote_endpoint_registered", schema_version=1, enable_id="c" * 32,
                              pid=child.pid, start_token=NativeHost().identity(child.pid),
                              approved={"host": "127.0.0.1", "port": 47211}, bound={"host": "127.0.0.1", "port": 47211})
                listen = [_ADDRESS, "any:47210"]
                self.assertEqual([_ADDRESS], listening_addresses([record], listen, "c" * 32, child.pid, {47211}))
                for name, records, enable_id, pid, ports in (
                        ("no listen on its port", [record], "c" * 32, child.pid, {47212}),
                        ("another process", [record], "c" * 32, child.pid + 1, {47211}),
                        ("another enable", [record], "e" * 32, child.pid, {47211}),
                        ("an unapproved address", [dict(record, approved={"host": "127.0.0.2", "port": 47211})],
                         "c" * 32, child.pid, {47211}),
                        ("no registration", [], "c" * 32, child.pid, {47211})):
                    with self.subTest(case=name):
                        self.assertEqual([], listening_addresses(records, listen, enable_id, pid, ports))
            finally:
                child.stdin.close()
                child.wait(timeout=20)
        self.assertEqual([], listening_addresses([record], listen, "c" * 32, child.pid, {47211}))


class InstalledUnitTests(TestCase):
    """The installed inventory over a fixture store, with the fixture unit manager standing in for the OS."""

    def setUp(self):
        from floati import cross_unit
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        path.chmod(0o700)
        self.root = FloatiRoot.open_direct_home(path)
        self.install = self.directory / "install"
        (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
        (self.install / ".floati-install").chmod(0o700)
        self.units = self.directory / "units"
        self.store = FixtureStore()
        self.manager = FakeUnitManager(self.units)
        for patcher in (mock.patch.object(cross_unit, "_run", self.manager),
                        mock.patch("floati.cross_installed._user_unit_directories", return_value=(self.units,))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def installed(self, store, root):
        from floati import cross_optin

        effects = cross_optin.InstalledInventory(root, store, self.install)
        effects.unit_directories = (self.units,)
        return effects

    def cli(self, *args, listen=(_ADDRESS,), measured=None):
        from floati import cross_optin, cross_unit
        from floati.cli import main

        plan = cross_optin._plan
        patches = [mock.patch.object(cross_optin, "open_backend",
                                     side_effect=lambda *_: (self.store, self.installed(self.store, self.root))),
                   mock.patch.object(cross_optin, "confirm", return_value=True),
                   mock.patch.object(cross_optin, "_plan", side_effect=lambda root, extra=(): plan(root, listen)),
                   mock.patch.object(cross_unit, "listening",
                                     side_effect=lambda effects, start, pid: list(measured or ()))]
        out = StringIO()
        for patcher in patches:
            patcher.start()
        try:
            with redirect_stdout(out), redirect_stderr(StringIO()):
                code = main(["cross", *args, "--root", str(self.root.tenant_home)])
        finally:
            for patcher in patches:
                patcher.stop()
        return code, json.loads(out.getvalue())["evidence"]

    def unit_path(self):
        from floati.cross_listen import unit_label

        label = unit_label(str(self.root.tenant_home), _UNIT)
        return label, self.units / (label + ".plist" if _UNIT == "launchd" else label)

    def test_a_listen_enable_writes_its_unit_starts_it_after_completion_and_reads_back_c3(self):
        from floati import cross_unit
        from floati.cross_unit import unit_identity

        root = str(self.root.tenant_home)
        code, evidence = self.cli("enable", measured=[_ADDRESS])
        self.assertEqual(0, code, evidence)
        label, path = self.unit_path()
        self.assertEqual(f"Cross-machine is on for {root} and listening on {_ADDRESS}. "
                         "To pair a machine, see floati cross pair show --help.", evidence["message"])
        self.assertEqual({"label": label, "loaded": True, "listening": [_ADDRESS]}, evidence["listener"])
        identity = unit_identity(_UNIT, path.read_bytes())
        self.assertEqual((label, root, str(self.install / "scripts" / "floati")),
                         (identity["label"], identity["root"], identity["launcher"]))
        start = [row for row in CrossJournal.for_root(self.root).inspect_disk().records
                 if row.get("phase") == "enable_started"][-1]
        self.assertEqual(start["token"], identity["token"])
        self.assertIn("unit", {row["item"] for row in evidence["inventory"]})
        load = ("/bin/launchctl", "bootstrap") if _UNIT == "launchd" else (_SYSTEMCTL, "--user", "enable")
        self.assertEqual(1, sum(call[:len(load)] == load for call in self.manager.calls))
        self.assertEqual(10.0, cross_unit.READBACK_SECONDS)

    def test_an_unconfirmed_readback_says_the_service_is_starting(self):
        from floati import cross_unit

        root = str(self.root.tenant_home)
        with mock.patch.object(cross_unit, "READBACK_SECONDS", 0.2):
            code, evidence = self.cli("enable", measured=[])
        self.assertEqual(0, code, evidence)
        self.assertEqual(f"Cross-machine is on for {root}. Its listener service is starting; "
                         f"floati cross status --root {root} shows when it is listening.", evidence["message"])
        self.assertEqual([], evidence["listener"]["listening"])

    def test_a_unit_that_fails_to_load_says_so_with_the_ruled_copy(self):
        root = str(self.root.tenant_home)
        self.manager.fail_load = True
        code, evidence = self.cli("enable", measured=[_ADDRESS])
        label, _ = self.unit_path()
        self.assertEqual(35, code, evidence)
        self.assertEqual({"label": label, "loaded": False, "listening": []}, evidence["listener"])
        self.assertEqual(("cross_listener_unavailable",
                          f"Cross-machine is on for {root}, but its listener service {label} did not start.",
                          f"floati cross status --root {root} shows the service state. To try again, run "
                          f"floati cross disable --root {root}, then floati cross enable --root {root} "
                          f"--listen {_ADDRESS}."),
                         (evidence["code"], evidence["detail"], evidence["remedy"]))
        self.assertNotIn("message", evidence)

    def test_disable_unloads_the_unit_before_it_signals_and_measures_it_gone(self):
        from floati import cross_installed

        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        label, path = self.unit_path()
        seen = []
        checks = cross_installed.InstalledInventory.checks

        def observed(effects, start):
            seen.append((label in self.manager.loaded, path.exists()))
            return checks(effects, start)

        with mock.patch.object(cross_installed.InstalledInventory, "checks", observed):
            code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertEqual([(False, False)], seen, "the endpoint checks ran while the unit could restart the listener")
        unit, = [item for item in evidence["receipt"]["items"] if item["item"] == "unit"]
        self.assertEqual({"item": "unit", "class": "confirmed_absent", "cause": "removed_and_verified"}, unit)
        self.assertEqual(dict.fromkeys(("no_listener", "no_live_endpoint", "unit_absent", "unit_not_loadable"), True),
                         evidence["receipt"]["checks"])
        unload = ("/bin/launchctl", "bootout") if _UNIT == "launchd" else (_SYSTEMCTL, "--user", "disable")
        self.assertEqual(1, sum(call[:len(unload)] == unload for call in self.manager.calls))

    def test_teardown_keeps_the_unit_while_the_manager_cannot_prove_it_unloaded(self):
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        _, path = self.unit_path()
        self.manager.stuck = True
        code, evidence = self.cli("disable")
        self.assertEqual(35, code, evidence)
        self.assertTrue(path.exists(), "the unit file went while the unit stayed loaded")
        self.manager.stuck = False
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertFalse(path.exists())

    def write_unit(self, root, token="f" * 32):
        from floati.cross_listen import unit_label
        from floati.cross_unit import unit_document

        label = unit_label(root, _UNIT)
        path = self.units / (label + ".plist" if _UNIT == "launchd" else label)
        self.units.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(unit_document(_UNIT, label, str(self.install / "scripts" / "floati"), token, root))
        path.chmod(0o600)
        self.manager.loaded.add(label)
        return label, path

    def test_disable_removes_an_orphan_unit_of_this_root_and_no_other(self):
        root = str(self.root.tenant_home)
        code, evidence = self.cli("disable")
        self.assertEqual("cross_closeout_unproved", evidence["code"], "with no orphan, disable refuses as before")
        self.assertNotEqual(0, code)
        other_label, other = self.write_unit(str(self.directory / "elsewhere"))
        label, path = self.write_unit(root)
        foreign = path.read_bytes()
        path.write_bytes(path.read_bytes().replace(root.encode("utf-8").hex().encode("ascii"),
                                                   str(self.directory / "elsewhere").encode("utf-8").hex().encode("ascii")))
        code, evidence = self.cli("disable")
        self.assertEqual("cross_closeout_unproved", evidence["code"], "disable removed a unit naming another root")
        self.assertTrue(path.exists())
        path.write_bytes(foreign)
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertEqual({"state": "complete", "orphan_unit": {"label": label, "removed": True}}, evidence)
        self.assertFalse(path.exists())
        self.assertNotIn(label, self.manager.loaded)
        self.assertTrue(other.exists(), "disable removed another root's unit")
        self.assertIn(other_label, self.manager.loaded)

    def uninstall(self):
        from floati.uninstall import UninstallWriter

        return UninstallWriter(self.install, wake_sweep=True, launch_agents_directory=self.units,
                               user_units_directory=self.units).run()

    def test_uninstall_refuses_while_cross_machine_is_on_and_while_a_unit_survives(self):
        root = str(self.root.tenant_home)
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        label, path = self.unit_path()
        config = self.install / ".floati-install" / "cross-endpoint.json"
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual(("uninstall_cross_enabled", f"Cross-machine is on in {root}.",
                          f"Run floati cross disable --root {root} first, then uninstall."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        self.assertTrue(config.exists() and path.exists(), "a refused uninstall removed something")
        self.assertEqual(0, self.cli("disable")[0])
        token = "f" * 32
        self.write_unit(root, token)
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual(("uninstall_cross_listener_installed",
                          f"A cross-machine listener service, {label}, is still installed.",
                          f"Run floati cross disable --root {root} to remove it, then uninstall."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        self.assertTrue(path.exists())

    def test_uninstall_refuses_when_it_cannot_read_the_journal(self):
        root = str(self.root.tenant_home)
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        with mock.patch.object(CrossJournal, "inspect_disk", side_effect=OSError("unreadable")):
            with self.assertRaises(ProtocolRefusal) as refused:
                self.uninstall()
        self.assertEqual(("uninstall_cross_state_unknown",
                          f"Floati cannot tell whether cross-machine is on in {root}, so it did not uninstall.",
                          f"floati cross status --root {root} --repair checks the record."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_uninstall_refuses_while_a_disable_is_unfinished(self):
        root = str(self.root.tenant_home)
        expected = ("uninstall_cross_disable_unfinished", f"Cross-machine is still being turned off in {root}.",
                    f"Run floati cross disable --root {root} to finish, then uninstall.")
        config = self.install / ".floati-install" / "cross-endpoint.json"
        # The configuration survives: disable stopped at the reserve file, before it.
        self.assertEqual(0, self.cli("enable", listen=())[0])
        stopped = ProtocolRefusal("cross_closeout_unproved", "fixture: the reserve file is unproved")
        with mock.patch.object(CrossJournal, "_dispose_scoped_ballast", side_effect=stopped):
            self.assertEqual(35, self.cli("disable", listen=())[0])
        self.assertTrue(config.exists())
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual(expected, (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_a_disable_that_fails_its_final_checks_keeps_the_link_back_to_the_root(self):
        from floati import cross_installed

        root = str(self.root.tenant_home)
        config = self.install / ".floati-install" / "cross-endpoint.json"
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        _, path = self.unit_path()
        checks = cross_installed.InstalledInventory.checks
        seen = []

        def failing(effects, start):
            seen.append(config.exists())
            return dict(checks(effects, start), no_live_endpoint=False)

        with mock.patch.object(cross_installed.InstalledInventory, "checks", failing):
            self.assertEqual(35, self.cli("disable")[0])
        self.assertEqual([True], seen, "the configuration went before the final checks ran")
        self.assertFalse(path.exists(), "the unit still goes before the checks, so nothing restarts the listener")
        self.assertTrue(config.exists(), "a disable that failed its final checks removed the link back to the root")
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual(("uninstall_cross_disable_unfinished", f"Cross-machine is still being turned off in {root}.",
                          f"Run floati cross disable --root {root} to finish, then uninstall."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertFalse(config.exists())
        self.assertEqual({"item": "configuration", "class": "confirmed_absent", "cause": "removed_and_verified"},
                         next(item for item in evidence["receipt"]["items"] if item["item"] == "configuration"))

    def test_teardown_measures_the_listener_channel_gone(self):
        from floati.cross_channel import channel_path

        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        left = channel_path(self.root.tenant_home / "cross", create=True)
        left.parent.mkdir(mode=0o700, exist_ok=True)
        left.write_bytes(b"")
        code, evidence = self.cli("disable")
        self.assertEqual(35, code, evidence)
        self.assertIs(False, evidence["checks"]["no_listener"], "teardown passed with the listener channel present")
        left.unlink()
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)

    def test_an_unfinished_disable_outranks_the_unit_it_has_yet_to_remove(self):
        root = str(self.root.tenant_home)
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        _, path = self.unit_path()
        self.manager.stuck = True
        self.assertEqual(35, self.cli("disable")[0])
        # Since B-1 the configuration also survives a disable that stops at the unit.
        self.assertTrue((self.install / ".floati-install" / "cross-endpoint.json").exists())
        self.assertTrue(path.exists())
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual(("uninstall_cross_disable_unfinished", f"Cross-machine is still being turned off in {root}.",
                          f"Run floati cross disable --root {root} to finish, then uninstall."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_uninstall_passes_a_unit_another_install_owns_and_a_disabled_root(self):
        from floati.cross_listen import unit_label
        from floati.cross_unit import unit_document

        root = str(self.root.tenant_home)
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        self.assertEqual(0, self.cli("disable")[0])
        label = unit_label(root, _UNIT)
        path = self.units / (label + ".plist" if _UNIT == "launchd" else label)
        path.write_bytes(unit_document(_UNIT, label, str(self.directory / "other-install" / "scripts" / "floati"),
                                       "f" * 32, root))
        # Private like a real unit, so only its launcher can set it apart (not its mode).
        path.chmod(0o600)
        from floati.cross_unit import installed_units

        self.assertEqual([root], [identity["root"] for identity in installed_units((self.units,))])
        with self.assertRaises(ProtocolRefusal) as refused:
            self.uninstall()
        self.assertEqual("uninstall_manifest_missing", refused.exception.code)

    def test_status_names_each_address_listening_or_stopped(self):
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        code, evidence = self.cli("status", measured=[_ADDRESS])
        self.assertEqual([{"address": _ADDRESS, "state": "listening", "copy": f"Listening on {_ADDRESS}."}],
                         evidence["listener"], evidence)
        code, evidence = self.cli("status", measured=[])
        self.assertEqual([{"address": _ADDRESS, "state": "not_listening",
                           "copy": f"The background service is running but is not yet listening on {_ADDRESS}."}],
                         evidence["listener"], evidence)
        self.manager.pid = None
        code, evidence = self.cli("status", measured=[])
        self.assertEqual([{"address": _ADDRESS, "state": "stopped",
                           "copy": f"Not listening on {_ADDRESS}: the background service is not running."}],
                         evidence["listener"], evidence)

    def test_cross_listen_asks_the_platform_unit_manager_for_its_own_pid(self):
        from floati import cross_optin
        from floati.cross_listen import run_listen
        from types import SimpleNamespace

        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        reached = AssertionError("reached the composition")
        for pid, expected in ((os.getpid() + 1, ProtocolRefusal), (os.getpid(), AssertionError)):
            with self.subTest(pid=pid):
                self.manager.pid = pid
                with mock.patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                        mock.patch.object(cross_optin, "open_backend", return_value=(self.store, SimpleNamespace())),\
                        mock.patch.object(cross_optin, "_installed_peer", side_effect=reached):
                    with self.assertRaises(expected) as caught:
                        run_listen()
                if expected is ProtocolRefusal:
                    self.assertEqual("cross_listener_unavailable", caught.exception.code)
                else:
                    self.assertIs(reached, caught.exception)
