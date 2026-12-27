"""NET-LAN-1b-ii: the listener's unit, its start and C3 readback, its removal, the orphan unit and uninstall.

No test here runs the real launchctl or systemctl: a fixture
runner stands in for the unit manager. No test opens a socket: the LISTEN measurement is injected, and
the measurement's own logic is tested over a live child process that listens on nothing.
"""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_wake_daemon_launchd import CAPTURED_ABSENT_STDERR, launchctl_print


_UNIT = {"darwin": "launchd", "linux": "systemd-user"}.get(sys.platform)
_SYSTEMCTL = "/usr/bin/systemctl"
_ADDRESS = "127.0.0.1:47211"


class FakeUnitManager:
    """launchctl and systemctl over a dictionary: what the fixed vectors would do, and a record of them."""

    def __init__(self, directory, pid=4242):
        self.directory, self.pid = Path(directory), pid
        self.calls, self.loaded, self.stuck, self.fail_load = [], set(), False, False
        # macOS keeps a booted-out job listed while its process ends: this many more prints show it stopping.
        self.linger, self.ending = 0, {}

    def alive(self, pid):
        """A booted-out job's process runs while launchd still lists it ending; the host's processes are never asked.

        Every label here shares one pid, so a job that stays loaded cannot speak for the one that was stopped.
        """
        return pid == self.pid and any(self.ending.values())

    def __call__(self, argv):
        self.calls.append(tuple(argv))
        out, code, error = "", 0, ""
        if argv[0] == "/bin/launchctl":
            verb, target = argv[1], argv[-1]
            label = Path(target).name.removesuffix(".plist") if verb == "bootstrap" else target.rsplit("/", 1)[-1]
            if verb == "bootstrap" and self.fail_load:
                code = 5
            elif verb == "bootstrap":
                self.loaded.add(label)
            elif verb == "print":
                if label in self.loaded:
                    out = launchctl_print(self.pid or None)
                elif self.ending.get(label):
                    self.ending[label] -= 1
                    out = launchctl_print(self.pid or None, stopping=True)
                else:
                    code, error = 113, CAPTURED_ABSENT_STDERR
            elif verb == "bootout" and not self.stuck:
                if label in self.loaded:
                    self.ending[label] = self.linger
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
        return subprocess.CompletedProcess(argv, code, out, error)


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


class ListenerRowTests(TestCase):
    """`cross status` says of the service only what its one question answered."""

    def rows(self, kind, answers):
        """`answers` maps the asked thing to its exit code and text: launchd's print, or systemd's two properties."""
        from floati import cross_optin, cross_unit

        def runner(argv):
            asked = argv[1] if kind == "launchd" else argv[-3] if argv[2] == "show" else argv[2]
            code, out = answers[asked].pop(0) if len(answers[asked]) > 1 else answers[asked][0]
            return subprocess.CompletedProcess(argv, code, out, "")

        start = {"plan": {"listen": [_ADDRESS], "root": "unused"}, "enable_id": "c" * 32}
        effects = mock.Mock()
        effects.listener_unit.return_value = cross_unit.ListenerUnit(kind, "example", ".", runner=runner,
                                                                     systemctl=_SYSTEMCTL)
        with mock.patch.object(cross_optin, "_latest_start", return_value=start),\
                mock.patch.object(cross_optin, "_phases", return_value=set()),\
                mock.patch.object(cross_unit, "listening", return_value=[]):
            return [row["state"] for row in cross_unit.listener_rows(effects, [])]

    def test_a_failed_question_is_not_known_and_a_running_job_is_never_stopped(self):
        running = (0, launchctl_print(123))
        loaded = [(0, "loaded\n")]
        for name, kind, answers, state in (
            ("print fails", "launchd", {"print": [(5, "")]}, "unknown"),
            ("print fails, then the job answers", "launchd", {"print": [(5, ""), running]}, "unknown"),
            ("no such job", "launchd", {"print": [(113, "")]}, "stopped"),
            ("loaded without a process", "launchd", {"print": [(0, launchctl_print(None))]}, "stopped"),
            ("running", "launchd", {"print": [running]}, "not_listening"),
            ("MainPID fails", "systemd-user", {"MainPID": [(1, "")], "LoadState": loaded}, "unknown"),
            ("MainPID unreadable", "systemd-user", {"MainPID": [(0, "?\n")], "LoadState": loaded}, "unknown"),
            ("no process", "systemd-user", {"MainPID": [(0, "0\n")], "LoadState": loaded}, "stopped"),
            ("a process", "systemd-user", {"MainPID": [(0, "123\n")], "LoadState": loaded}, "not_listening"),
        ):
            with self.subTest(name):
                self.assertEqual([state], self.rows(kind, answers))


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
        unit = ListenerUnit(kind, label, self.units, runner=manager, uid=501, systemctl=_SYSTEMCTL,
                            pid_alive=manager.alive)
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
                with mock.patch("floati.wake_daemon_launchd.STOP_PROOF_SECONDS", 0.2):
                    self.assertFalse(unit.remove())
                self.assertEqual(payload, unit.read(), "the file went while its unit stayed loaded")
                manager.stuck = False
                self.assertTrue(unit.remove())
                self.units.rmdir()

    def test_remove_waits_while_launchd_still_lists_the_ending_job(self):
        manager = FakeUnitManager(self.units)
        unit, payload = self.unit("launchd", manager)
        unit.write(payload)
        unit.load()
        manager.linger = 3
        self.assertTrue(unit.remove(), "launchd was still ending the process and remove gave up at once")
        self.assertFalse(unit.path.exists())
        self.assertEqual(1, sum(call[1] == "bootout" for call in manager.calls))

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


_UNWRITTEN = "Turning on cross-machine did not finish. Nothing was changed. Run the same command again."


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
                        mock.patch("floati.wake_daemon_launchd._default_pid_alive", self.manager.alive),
                        mock.patch("floati.cross_installed._user_unit_directories", return_value=(self.units,))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def installed(self, store, root):
        from floati import cross_optin

        effects = cross_optin.InstalledInventory(root, store, self.install)
        effects.unit_directories = (self.units,)
        return effects

    def cli(self, *args, listen=(_ADDRESS,), measured=None, terminal=False, confirm=None):
        from floati import cross_optin, cross_unit
        from floati.cli import main

        if args[0] == "enable":  # As a person types it: every address with its own --listen.
            args = (*args, *(word for address in listen for word in ("--listen", address)))
        patches = [mock.patch.object(cross_optin, "open_backend",
                                     side_effect=lambda *_: (self.store, self.installed(self.store, self.root))),
                   mock.patch.object(cross_optin, "confirm", confirm or mock.Mock(return_value=True)),
                   mock.patch.object(cross_unit, "listening",
                                     side_effect=lambda effects, start, pid: list(measured or ()))]
        out = StringIO()
        out.isatty = lambda: terminal
        for patcher in patches:
            patcher.start()
        try:
            with redirect_stdout(out), redirect_stderr(StringIO()):
                code = main(["cross", *args, "--root", str(self.root.tenant_home)])
        finally:
            for patcher in patches:
                patcher.stop()
        return code, out.getvalue().splitlines() if terminal else json.loads(out.getvalue())["evidence"]

    def test_the_help_of_enable_says_what_listen_does(self):
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            try:
                from floati.cli import main
                main(["cross", "enable", "--help"])
            except SystemExit:
                pass
        self.assertIn("--listen ADDRESS — repeatable; Listen on this address and port, so that another machine can "
                      "connect.", out.getvalue())

    def test_a_terminal_sends_an_unfinished_enable_only_to_a_status_that_names_a_next_step(self):
        root = str(self.root.tenant_home)
        real = CrossJournal.append

        def full_disk(*args, **kwargs):
            raise OSError(28, "No space left on device")

        def cut_at_completion(journal, capability, body, *args, **kwargs):
            if body.get("phase") == "enable_complete":
                full_disk()
            return real(journal, capability, body, *args, **kwargs)

        # Nothing was written yet: `cross status` would name no command, so none is promised.
        with mock.patch.object(CrossJournal, "create", full_disk):
            self.assertEqual((35, [_UNWRITTEN]), self.cli("enable", terminal=True))
            code, evidence = self.cli("enable")
        self.assertEqual((35, "pending", "enable"), (code, evidence["state"], evidence["step"]), "a pipe lost the record")
        with mock.patch.object(CrossJournal, "append", cut_at_completion):
            self.assertEqual(
                (35, ["Turning on cross-machine did not finish. To see the next step, run "
                      f"floati cross status --root {root}."]),
                self.cli("enable", terminal=True))
        self.assertIn(f"floati cross enable --root {root} --resume", self.cli("status")[1]["copy"])

    def test_a_terminal_names_the_address_that_is_up_and_the_one_that_is_not(self):
        from floati import cross_unit

        other = "127.0.0.1:47212"
        with mock.patch.object(cross_unit, "READBACK_SECONDS", 0.2):
            code, lines = self.cli("enable", listen=(_ADDRESS, other), measured=[_ADDRESS], terminal=True)
        self.assertEqual(
            (0, [f"Cross-machine is on for this folder. It is listening on {_ADDRESS}, but not on {other}.",
                 f"floati cross status --root {self.root.tenant_home}"]),
            (code, lines))

    def test_a_terminal_does_not_say_not_started_when_the_manager_did_not_answer(self):
        from floati import cross_unit

        root = str(self.root.tenant_home)
        with mock.patch.object(cross_unit, "READBACK_SECONDS", 0.2),\
                mock.patch.object(cross_unit.ListenerUnit, "process", return_value=(False, None)):
            shown = self.cli("enable", measured=[], terminal=True)
        self.assertEqual(
            (0, ["Cross-machine is on for this folder. Floati could not tell whether the listener has started.",
                 f"floati cross status --root {root}"]), shown)

    def test_a_terminal_says_nothing_was_changed_only_where_nothing_was(self):
        """Stop a first enable at each of its writes in turn, and compare every file and key with what was there."""
        from floati import cross_installed
        from floati.cross_journal import Storage
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        def fresh(name):
            path = self.directory / f"fleet-{name}"
            path.mkdir(mode=0o700)
            path.chmod(0o700)
            self.root = FloatiRoot.open_direct_home(path)
            self.install = self.directory / f"install-{name}"
            (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
            (self.install / ".floati-install").chmod(0o700)
            self.store = FixtureStore()

        def everything():
            files = {str(item): item.read_bytes() for folder in (self.root.tenant_home, self.install, self.units)
                     for item in sorted(folder.rglob("*")) if item.is_file() and item.suffix != ".lock"}
            return files, dict(self.store._items), self.store._journal_established

        unwritten, partly = [], []
        for stop_at in range(1, 200):
            fresh(stop_at)
            count = [0]

            def stopping(original):
                def call(*args, **kwargs):
                    count[0] += 1
                    if count[0] == stop_at:
                        raise OSError(28, "No space left on device")
                    return original(*args, **kwargs)
                return call

            before = everything()
            with mock.patch.object(Storage, "before", stopping(Storage.before)),\
                    mock.patch.object(FixtureStore, "replace", stopping(FixtureStore.replace)),\
                    mock.patch.object(FixtureStore, "mark_established", stopping(FixtureStore.mark_established)),\
                    mock.patch.object(cross_installed, "_create", stopping(cross_installed._create)):
                code, lines = self.cli("enable", listen=(), terminal=True)
            if count[0] < stop_at:
                self.assertEqual(0, code, lines)
                break
            if code == 0:
                continue
            if everything() == before:
                self.assertEqual([_UNWRITTEN], lines, f"write {stop_at} stopped it and nothing changed")
                unwritten.append(stop_at)
            else:
                self.assertNotEqual([_UNWRITTEN], lines, f"write {stop_at}: said nothing changed, and something had")
                partly.append(stop_at)
        self.assertTrue(unwritten and partly, (unwritten, partly))

        # Stopped before the person was asked, because of what the key store already holds.
        fresh("leftover")
        self.store._items["sentinel"] = b"left over"
        before = everything()
        self.assertEqual((35, [_UNWRITTEN]), self.cli("enable", listen=(), terminal=True))
        self.assertEqual(before, everything())

    def test_status_names_what_finishes_an_enable_wherever_it_stopped(self):
        """Stop a first enable at each of its writes. Where something was written, status names a command that finishes it."""
        from floati import cross_installed
        from floati.cross_journal import Storage
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        number = [0]

        def stopped(at, listen):
            number[0] += 1
            path = self.directory / f"stop-{number[0]}"
            path.mkdir(mode=0o700)
            path.chmod(0o700)
            self.root = FloatiRoot.open_direct_home(path)
            self.install = self.directory / f"installed-{number[0]}"
            (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
            (self.install / ".floati-install").chmod(0o700)
            self.store, count = FixtureStore(), [0]

            def stopping(original):
                def call(*args, **kwargs):
                    count[0] += 1
                    if count[0] == at:
                        raise OSError(28, "No space left on device")
                    return original(*args, **kwargs)
                return call

            with mock.patch.object(Storage, "before", stopping(Storage.before)),\
                    mock.patch.object(FixtureStore, "replace", stopping(FixtureStore.replace)),\
                    mock.patch.object(FixtureStore, "mark_established", stopping(FixtureStore.mark_established)),\
                    mock.patch.object(cross_installed, "_create", stopping(cross_installed._create)):
                code, lines = self.cli("enable", listen=listen, terminal=True)
            return count[0] < at, code, lines

        tried = {}
        for at in range(1, 200):
            over, code, lines = stopped(at, ())
            if over:
                break
            copy = self.cli("status", listen=())[1].get("copy", "none")
            if lines == [_UNWRITTEN]:
                self.assertEqual("This folder has no record of cross-machine use.", copy, at)
                continue
            if code == 0:
                continue
            self.assertTrue(copy.startswith("Turning on cross-machine use never finished for this folder."), (at, copy))
            self.assertFalse([line for line in lines if line.startswith("{")], (at, lines))
            kind = "resume" if "--resume" in copy else "again" if "same floati cross enable" in copy else "discard"
            tried.setdefault((kind, self.cli("status", listen=())[1]["journal"]), []).append(at)
        self.assertEqual({"again", "discard", "resume"}, {kind for kind, _ in tried}, tried)
        self.assertIn(("resume", "published"), tried, "the stops between two settled records are gone")
        for (kind, _), stops in tried.items():
            for at in {stops[0], stops[-1]}:
                with self.subTest(kind=kind, at=at):
                    stopped(at, ())
                    if kind == "discard":
                        self.assertEqual(0, self.cli("disable", listen=())[0])
                    self.assertEqual("enabled", self.cli("enable", *(["--resume"] if kind == "resume" else []),
                                                         listen=())[1].get("state"))
        # A start that listens is finished only with its addresses, and with the command as printed.
        stopped(tried["resume", "published"][0], (_ADDRESS,))
        copy = self.cli("status")[1]["copy"]
        self.assertIn(f"--resume --listen {_ADDRESS}\n", copy)
        for other in ((), ("127.0.0.1:47299",), (_ADDRESS, "127.0.0.1:47299")):
            with self.subTest(resumed_with=other):
                self.assertEqual("cross_enable_approval_invalid", self.cli("enable", "--resume", listen=other)[1]["code"])
        self.assertEqual(set(), self.manager.loaded, "a start that never finished already listens")
        command, = (line for line in copy.splitlines() if "--resume" in line)
        words = shlex.split(command[command.index("floati cross enable"):])
        self.assertEqual(["floati", "cross", "enable", "--root", str(self.root.tenant_home), "--resume", "--listen", _ADDRESS],
                         words)
        self.assertEqual("enabled", self.cli("enable", "--resume", measured=[_ADDRESS])[1].get("state"))

    def test_pair_help_names_the_node_on_each_machine(self):
        from floati.cli import main

        for role, node in (("show", "alpha"), ("join", "bravo")):
            with self.subTest(role=role), redirect_stdout(StringIO()) as out:
                main(["cross", "pair", role, "--help"])
                self.assertIn(f"--allow {node}", out.getvalue())

    def test_a_terminal_shows_sentences_where_a_pipe_gets_the_record(self):
        from floati import cross_unit

        root = str(self.root.tenant_home)
        pair = "To pair with another machine, run floati cross pair show --help."
        namespace = sha256(os.fsencode(root)).hexdigest()
        remove = (f"security delete-generic-password -s floati-cross -a {namespace}/provenance"
                  if sys.platform == "darwin" else
                  f"secret-tool clear service floati-cross tenant {namespace} slot provenance")
        off = ["Cross-machine is off for this folder.",
               "The pairing history stays in this folder, and one marker stays in your key store.",
               "Only if you never turn cross-machine on again here, remove the marker with this command:", remove]
        self.assertEqual(
            (0, [f"Cross-machine is on for this folder, and it is listening on {_ADDRESS}.", pair]),
            self.cli("enable", measured=[_ADDRESS], terminal=True))
        self.assertEqual((0, off), self.cli("disable", terminal=True))
        with mock.patch.object(self.store, "_journal_established", False):  # The person removed the marker, then asked again.
            code, lines = self.cli("disable", terminal=True)
        self.assertEqual(0, code, lines)
        self.assertFalse([line for line in lines if "remove the marker with" in line or line in off[1:]], lines)
        with mock.patch.object(cross_unit, "READBACK_SECONDS", 0.2):
            self.assertEqual(
                (0, ["Cross-machine is on for this folder, but the listener has not started.",
                     f"floati cross status --root {root}"]),
                self.cli("enable", measured=[], terminal=True))
        self.manager.stuck = True
        with mock.patch("floati.wake_daemon_launchd.STOP_PROOF_SECONDS", 0.2):
            code, lines = self.cli("disable", terminal=True)
        self.assertEqual(35, code, lines)
        self.assertTrue(lines and not any(line.startswith("{") for line in lines), lines)
        self.assertNotIn(off[0], lines, "an unfinished stop said it was off")
        self.manager.stuck = False
        self.assertEqual((0, off), self.cli("disable", terminal=True))
        self.assertEqual((0, ["Cross-machine is on for this folder.",
                              "To pair with another machine, run floati cross pair join --help."]),
                         self.cli("enable", listen=(), terminal=True))
        code, lines = self.cli("unpair", "--pair-id", "0" * 32, listen=(), terminal=True)
        self.assertTrue(lines and not any(line.startswith("{") for line in lines), lines)
        code, evidence = self.cli("disable", listen=())
        self.assertEqual((0, "complete"), (code, evidence["state"]), "a pipe no longer gets the record")

    off = (0, False)

    def found(self):
        """The background services that run, and whether one is installed."""
        return len(self.manager.loaded), self.unit_path()[1].exists()

    def test_status_only_calls_out_after_a_completed_enable_without_listening(self):
        self.assertEqual(0, self.cli("enable", listen=())[0])
        code, evidence = self.cli("status")
        self.assertEqual((0, "Cross-machine is on for this folder. This machine only calls out."),
                         (code, evidence.get("copy")))
        self.assertEqual(0, self.cli("disable")[0])
        self.assertNotIn("only calls out", self.cli("status")[1].get("copy", ""))
        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        self.assertNotIn("only calls out", self.cli("status")[1].get("copy", ""))

    def test_nothing_listens_or_is_stored_before_a_person_turns_it_on(self):
        """R47's sixth point on the opened gate: off is off, before, after a preview and after a stop."""
        def held():
            return sorted(self.store._items), self.store._journal_established

        before = {path: path.stat().st_mtime_ns for path in self.directory.rglob("*")}
        fresh = ([], False)
        cross = self.root.tenant_home / "cross"
        with mock.patch("socket.socket", side_effect=AssertionError("a socket before the opt-in")):
            self.assertEqual((self.off, False, fresh), (self.found(), cross.exists(), held()))
            code, shown = self.cli("enable", "--preview")
            self.assertEqual((0, [_ADDRESS], True), (code, shown["plan"]["listen"], shown["unit_requested"]))
            confirm = mock.Mock(side_effect=ProtocolRefusal("cross_human_act_unavailable", "fixture: nobody there"))
            code, refused = self.cli("enable", confirm=confirm)
            self.assertEqual((20, "cross_human_act_unavailable"), (code, refused["code"]))
            confirm.assert_called_once()
        self.assertEqual((self.off, False, fresh), (self.found(), cross.exists(), held()))
        self.assertEqual(before, {path: path.stat().st_mtime_ns for path in self.directory.rglob("*")})

        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        self.assertEqual(((1, True), True), (self.found(), cross.exists()))
        self.assertEqual(0, self.cli("disable")[0])
        self.assertEqual(self.off, self.found())
        self.assertEqual(([], True), held())  # Only the marker says that this folder was ever on.

    def test_terminal_preview_shows_the_plan_without_asking_for_confirmation(self):
        for addresses in ((), (_ADDRESS,)):
            confirm = mock.Mock(side_effect=AssertionError("preview asked for confirmation"))
            code, lines = self.cli("enable", "--preview", listen=addresses, terminal=True, confirm=confirm)
            self.assertEqual(0, code)
            self.assertIn(str(self.root.tenant_home), lines[0])
            text = "\n".join(lines)
            for item in ("reserve file", "settings file", "counter file", *(addresses or ("no port",))):
                self.assertIn(item, text)
            self.assertNotIn("Ctrl-C", text)

    def test_a_locked_key_store_stops_an_enable_before_its_code(self):
        """Both platforms' clients say `locked`. The command comes back whole, also for a start that is resumed."""
        from floati.cross_keystore import Observation, ReadOutcome

        confirm = mock.Mock(side_effect=AssertionError("asked for the code"))
        locked = mock.patch.object(self.store, "observe", return_value=Observation(ReadOutcome.LOCKED))
        root = str(self.root.tenant_home)
        for typed, listen in (((), ()), ((), (_ADDRESS,)), (("--resume",), (_ADDRESS,))):
            with self.subTest(typed=typed, listen=listen), locked:
                code, lines = self.cli("enable", *typed, listen=listen, terminal=True, confirm=confirm)
                command = ["floati", "cross", "enable", "--root", root, *typed,
                           *(word for address in listen for word in ("--listen", address))]
                self.assertEqual((20, ["The key store of this machine is locked.",
                                       "Unlock it, then run this again: " + shlex.join(command)]), (code, lines))
        self.assertEqual((self.off, False), (self.found(), (self.root.tenant_home / "cross").exists()))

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
        with mock.patch("floati.wake_daemon_launchd.STOP_PROOF_SECONDS", 0.2):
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
        with mock.patch("floati.wake_daemon_launchd.STOP_PROOF_SECONDS", 0.2):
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

    def test_the_installed_listener_passes_its_own_maintenance_and_serves_its_binds(self):
        # Every other test of this entry point ends at the composition. A real start goes on from there.
        from floati import cross_listen, cross_optin

        self.assertEqual(0, self.cli("enable", measured=[_ADDRESS])[0])
        self.manager.pid = os.getpid()
        with mock.patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                mock.patch.object(cross_optin, "open_backend",
                                  side_effect=lambda *_: (self.store, self.installed(self.store, self.root))),\
                mock.patch.object(cross_listen, "serve", return_value=["served"]) as serve:
            self.assertEqual({"state": "stopped", "endpoints": ["served"]}, cross_listen.run_listen())
        peer, specs, _, root = serve.call_args.args
        self.assertEqual(([_ADDRESS], self.root.tenant_home), (specs, root))
        self.assertEqual(self.root.tenant_home / "cross", peer.journal.directory)
