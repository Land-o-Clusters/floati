"""Production-gate prerequisites: a restored root, flat allocation cost, and a read that never settles.

(a) A Time Machine restore or a copy to a new Mac recreates `cross/closeout.ballast`. Its start refuses with
    its cause; only the maintenance pass and disable re-pin it, and disable always finishes.
(b) An allocation verifies only the journal suffix past an already-verified prefix, does the same work at any
    journal length, and shares no record a caller can change.
(c) R1-a: a read reports a dead writer's intent and changes nothing; the maintenance pass settles it.
"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import select
import shlex
import signal
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.errors import IntegrityFailure, ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT
import tests.test_cross_lan as lan
import tests.test_cross_optin as optin


_RESTORED_DETAIL = "This folder was restored or copied, so Floati cannot confirm its cross-machine reserve file."


def _restored_remedy(root):
    quoted = shlex.quote(str(root))
    return (f"Run floati cross status --root {quoted} --repair to check it again, "
            f"or floati cross disable --root {quoted} to turn cross-machine off.")


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_ctime_ns


class RestoredBallastTests(unittest.TestCase):
    """The installed CLI path, with a fixture store and a scratch install."""

    def setUp(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name).resolve()
        self.path = directory / "fleet"
        self.path.mkdir(mode=0o700)
        self.root = FloatiRoot.open_direct_home(self.path)
        self.install = directory / "install"
        (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
        self.units = directory / "units"
        self.store = FixtureStore()
        self.ballast = self.path / "cross" / "closeout.ballast"
        self.sidecar = self.path / "cross" / "closeout.ballast.inventory"
        # The real store's maintenance pass needs a platform helper; this root's store is the fixture.
        for patcher in (patch.object(cross_optin, "repair_store", return_value={}),
                        patch.object(cross_optin, "_installed_destination", return_value=self.install),
                        patch.object(cross_optin, "open_backend",
                                     side_effect=lambda root, kind: (self.store, self.effects()))):
            patcher.start()
            self.addCleanup(patcher.stop)
        with patch.object(cross_optin, "confirm", return_value=True):
            self.assertEqual(0, self.cli("enable")[0])

    def effects(self):
        from floati import cross_optin

        effects = cross_optin.InstalledInventory(self.root, self.store, self.install)
        effects.unit_directories = (self.units,)
        return effects

    def cli(self, *args):
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(["cross", *args, "--root", str(self.root.tenant_home)])
        return code, json.loads(out.getvalue())["evidence"]

    def start(self):
        from floati import cross_optin

        return cross_optin._installed_services().start_stdio()

    def restore(self, *, sparse=False):
        """Recreate the ballast with its own bytes, as a file-level restore or copy does."""
        payload = self.ballast.read_bytes()
        before = _identity(self.ballast)
        self.ballast.unlink()
        written = len(payload.rstrip(b"\0")) if sparse else len(payload)
        descriptor = os.open(self.ballast, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(descriptor, payload[:written])
            os.ftruncate(descriptor, len(payload))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        self.assertEqual(payload, self.ballast.read_bytes())
        self.assertNotEqual(before, _identity(self.ballast))
        info = self.ballast.stat()
        self.assertEqual(sparse, info.st_blocks * 512 < info.st_size, "the fixture's allocation is not as intended")
        return payload

    def assert_restored_refusal(self):
        with self.assertRaises(ProtocolRefusal) as refused:
            self.start()
        self.assertEqual(("cross_enable_inventory_unproved", _RESTORED_DETAIL, _restored_remedy(self.root.tenant_home)),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_a_restored_ballast_refuses_start_with_its_cause_and_a_read_never_repins(self):
        self.start()  # Control: an untouched root starts.
        self.restore()
        pinned, identity = self.sidecar.read_bytes(), _identity(self.ballast)
        self.assert_restored_refusal()
        for args in (("status",), ("disable", "--dry-run")):
            self.cli(*args)
        self.assert_restored_refusal()
        self.assertEqual((pinned, identity), (self.sidecar.read_bytes(), _identity(self.ballast)),
                         "a start or a read re-pinned the restored ballast")

    def test_repair_repins_an_allocated_restored_ballast_and_the_start_proceeds(self):
        payload = self.restore()
        code, evidence = self.cli("status", "--repair")
        self.assertEqual("repinned", evidence["repair"]["ballast"], evidence)
        self.assertEqual(payload, self.ballast.read_bytes())
        self.assertTrue(self.start().current())
        self.assertEqual("current", self.cli("status", "--repair")[1]["repair"]["ballast"])

    def test_repair_allocates_a_sparse_restored_ballast_before_pinning_it(self):
        payload = self.restore(sparse=True)
        self.assert_restored_refusal()
        self.assertEqual("repinned", self.cli("status", "--repair")[1]["repair"]["ballast"])
        info = self.ballast.stat()
        self.assertGreaterEqual(info.st_blocks * 512, info.st_size, "the pass pinned a sparse reserve")
        self.assertEqual(payload, self.ballast.read_bytes())
        self.assertTrue(self.start().current())

    def test_a_ballast_with_other_bytes_still_refuses_repair_start_and_disable(self):
        self.restore()
        with self.ballast.open("r+b") as handle:
            handle.seek(-1, os.SEEK_END)
            handle.write(b"\x01")
        pinned = self.sidecar.read_bytes()
        with self.assertRaises(ProtocolRefusal) as refused:
            self.start()
        self.assertEqual("cross_enable_inventory_unproved", refused.exception.code)
        self.assertNotEqual(_RESTORED_DETAIL, refused.exception.detail)
        code, evidence = self.cli("status", "--repair")
        self.assertEqual((35, "refused"), (code, evidence["repair"]["ballast"]))
        self.assertEqual(pinned, self.sidecar.read_bytes())
        code, evidence = self.cli("disable")
        self.assertEqual((35, "pending"), (code, evidence["state"]))
        self.assertTrue(self.ballast.exists())

    def assert_disable_finishes(self):
        code, evidence = self.cli("disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertFalse(self.ballast.exists())
        self.assertFalse(self.sidecar.exists())
        again, repeated = self.cli("disable")
        self.assertEqual((0, evidence["receipt"]), (again, repeated["receipt"]))

    def test_disable_finishes_on_a_restored_root(self):
        self.restore()
        self.assert_disable_finishes()

    def test_disable_finishes_on_a_root_restored_with_a_sparse_reserve(self):
        self.restore(sparse=True)
        self.assert_disable_finishes()


class GroupUmaskTests(unittest.TestCase):
    """The product's own creation paths under the umask Ubuntu gives regular users (0002)."""

    _installed = RestoredBallastTests.setUp
    effects = RestoredBallastTests.effects
    cli = RestoredBallastTests.cli
    restore = RestoredBallastTests.restore

    def setUp(self):
        previous = os.umask(0o002)
        self.addCleanup(os.umask, previous)
        self._installed()

    def test_every_cross_path_the_product_creates_is_owner_only_under_a_group_umask(self):
        import stat
        from floati.cross_keystore import WriteOutcome
        from floati.cross_pair_installed import window_directory

        window_directory(self.root)
        self.restore()
        self.assertEqual("repinned", self.cli("status", "--repair")[1]["repair"]["ballast"])
        scratch = self.path.parent / "scratch"
        scratch.mkdir(mode=0o700)
        scratch.chmod(0o700)
        backend = optin.FixtureBackend(scratch)
        self.addCleanup(optin.KeystoreFoundationTests._release_on_exit, backend)
        self.assertIs(WriteOutcome.APPLIED, backend.store(self.root).replace("sentinel", None, b"A"))
        created = [self.install / ".floati-install" / "cross-endpoint.json"]
        for top in (self.path / "cross", self.path / "cross-keystore"):
            self.assertTrue(top.is_dir(), top)
            created += [top, *top.rglob("*")]
        loose = sorted(f"{path.relative_to(self.path.parent)} {stat.S_IMODE(path.lstat().st_mode):o}"
                       for path in created if stat.S_IMODE(path.lstat().st_mode) & 0o077)
        self.assertEqual([], loose, "a cross path the product created inherited the umask")


class AllocationCostTests(unittest.TestCase):
    """The installed composition over a fixture pair, with no TLS runtime."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp

    def sender(self):
        from tests.cross_pair_fixtures import _run_pair
        from tests.test_cross_peer import _clear_peer

        case = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(case.cleanup)
        show, join = _run_pair(Path(case.name), "transport", None, (("peer",), ()), self.leaves)
        return join.backend, join.active["pair_id"], _clear_peer(join.backend, self.leaves)

    @staticmethod
    def allocate(peer, pair, number):
        from floati.cross_authority import Capability
        from tests.test_cross_peer import _STAMP, _request

        return peer.journal.allocate_outbound(Capability("L", pair, verb="send"), str(number),
                                              _request(pair, note=f"witness {number}"), _STAMP)

    def test_an_allocation_validates_only_the_journal_suffix(self):
        from floati import cross_journal

        _, pair, peer = self.sender()
        for number in range(1, 31):
            self.assertEqual("committed", self.allocate(peer, pair, number).status)
        calls = []
        validate = cross_journal.validate_outbound

        def counted(row):
            calls.append(row["delivery_seq"])
            return validate(row)

        with patch.object(cross_journal, "validate_outbound", counted):
            self.assertEqual("committed", self.allocate(peer, pair, 31).status)
        # Thirty earlier items are already verified; only new rows may be validated again.
        self.assertLessEqual(len(calls), 4, f"one allocation re-validated {len(calls)} outbound rows: {calls}")

    def test_a_changed_byte_inside_the_verified_prefix_refuses_the_next_allocation(self):
        backend, pair, peer = self.sender()
        for number in (1, 2):
            self.assertEqual("committed", self.allocate(peer, pair, number).status)
        journal_file, = sorted(Path(backend.directory).glob("journal-g*.jsonl"))
        data = journal_file.read_bytes()
        self.assertEqual(1, data.count(b'"witness 1"'))
        journal_file.write_bytes(data.replace(b'"witness 1"', b'"witnesz 1"'))
        with self.assertRaises(IntegrityFailure) as refused:
            self.allocate(peer, pair, 3)
        self.assertEqual("cross_journal_corrupt", refused.exception.code)

    def test_a_changed_byte_inside_the_verified_prefix_refuses_the_next_read(self):
        backend, pair, peer = self.sender()
        for number in (1, 2):
            self.assertEqual("committed", self.allocate(peer, pair, number).status)
        self.assertEqual(2, sum(row["kind"] == "remote_outbound" for row in peer.journal.read_committed().records))
        journal_file, = sorted(Path(backend.directory).glob("journal-g*.jsonl"))
        data = journal_file.read_bytes()
        journal_file.write_bytes(data.replace(b'"witness 1"', b'"witnesz 1"'))
        with self.assertRaises(IntegrityFailure) as refused:
            peer.journal.read_committed()
        self.assertEqual("cross_journal_corrupt", refused.exception.code)

    @staticmethod
    def traced(call):
        """Run `call` once; count the lines it executes in the product package (a loop counts every pass)."""
        import floati

        package = os.path.join(os.path.dirname(floati.__file__), "")
        executed = 0

        def line(frame, event, arg):
            nonlocal executed
            if event == "line":
                executed += 1
            return line

        def enter(frame, event, arg):
            return line if frame.f_code.co_filename.startswith(package) else None

        previous = sys.gettrace()
        sys.settrace(enter)
        try:
            result = call()
        finally:
            sys.settrace(previous)
        return result, executed

    def test_an_allocation_executes_the_same_product_lines_at_any_journal_length(self):
        _, pair, peer = self.sender()
        numbers = iter(range(1, 1000))

        def allocate():
            result = self.allocate(peer, pair, next(numbers))
            self.assertEqual("committed", result.status)
            return result

        for _ in range(20):
            allocate()
        short, short_lines = self.traced(allocate)
        for _ in range(80):
            allocate()
        long, long_lines = self.traced(allocate)
        grown = long.seq - short.seq
        # A fixed amount of work is allowed; any pass over the records adds at least one line per record.
        self.assertLess(long_lines - short_lines, grown // 2,
                        f"one allocation executed {short_lines} product lines at {short.seq} records "
                        f"and {long_lines} at {long.seq}")

    def test_changing_records_a_read_returned_changes_nothing_the_journal_sees(self):
        _, pair, peer = self.sender()
        first = self.allocate(peer, pair, 1)
        self.assertEqual("committed", first.status)
        view = peer.journal.read_committed()
        row = next(row for row in view.records if row["kind"] == "remote_outbound")
        # FLOATI-20-JOURNAL-COLD-1: a read shares the cache's frozen records; every change in place refuses.
        for change in (lambda: row.__setitem__("request_sha256", "0" * 64),
                       lambda: row["envelope"].__setitem__("note", "rewritten by a reader"),
                       lambda: row.pop("delivery_seq")):
            with self.assertRaises(TypeError):
                change()
        again = self.allocate(peer, pair, 1)
        self.assertEqual(("existing", first.seq, 1), (again.status, again.seq, again.delivery_seq))
        self.assertEqual("committed", self.allocate(peer, pair, 2).status)
        stored = next(row for row in peer.journal.read_committed().records if row["kind"] == "remote_outbound")
        self.assertEqual(("witness 1", 1), (stored["envelope"]["note"], stored["delivery_seq"]))

    def test_a_record_the_allocation_read_cannot_change_what_the_next_allocation_sees(self):
        from floati import cross_journal

        _, pair, peer = self.sender()
        first = self.allocate(peer, pair, 1)
        seen = []
        check = cross_journal.check_committed

        def kept(capability, record, committed):
            seen.append(committed)
            return check(capability, record, committed)

        with patch.object(cross_journal, "check_committed", kept):
            self.assertEqual("committed", self.allocate(peer, pair, 2).status)
        row = next(row for row in seen[-1] if row.get("idempotency_key") == "1")
        changes = (lambda: row.__setitem__("request_sha256", "0" * 64),
                   lambda: row["envelope"].__setitem__("note", "rewritten in place"),
                   lambda: row.pop("delivery_seq"))
        for change in changes:
            try:
                change()
            except TypeError:
                pass  # A record the journal shares refuses a change in place.
        again = self.allocate(peer, pair, 1)
        self.assertEqual(("existing", first.seq, 1), (again.status, again.seq, again.delivery_seq))


class ColdOpenTests(unittest.TestCase):
    """FLOATI-20-JOURNAL-COLD-1: a validation marker bound to the sealed bytes, and reads that do not re-decode."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    sender = AllocationCostTests.sender
    allocate = staticmethod(AllocationCostTests.allocate)
    MARKER = "journal.validated"

    def grown(self, count):
        backend, pair, peer = self.sender()
        for number in range(1, count + 1):
            self.assertEqual("committed", self.allocate(peer, pair, number).status)
        return backend, pair, peer

    @staticmethod
    def cold(peer):
        """A new process: the journal object keeps no verified prefix."""
        peer.journal._prefix_cache = None

    @staticmethod
    def validations(call):
        from floati import cross_journal

        seen = []
        validate = cross_journal.validate_outbound

        def counted(row):
            seen.append(row["delivery_seq"])
            return validate(row)

        with patch.object(cross_journal, "validate_outbound", counted):
            result = call()
        return result, len(seen)

    def test_a_cold_open_validates_only_what_the_marker_does_not_cover(self):
        backend, pair, peer = self.grown(70)
        self.assertTrue((Path(backend.directory) / self.MARKER).is_file(), "no exclusive writer left a marker")
        self.cold(peer)
        result, validated = self.validations(lambda: self.allocate(peer, pair, 71))
        self.assertEqual("committed", result.status)
        self.assertLessEqual(validated, 8, f"a cold open re-validated {validated} outbound rows")

    def test_a_changed_byte_inside_a_marked_prefix_is_validated_in_full_and_refuses(self):
        backend, pair, peer = self.grown(70)
        journal_file, = sorted(Path(backend.directory).glob("journal-g*.jsonl"))
        data = journal_file.read_bytes()
        self.assertEqual(1, data.count(b'"witness 3"'))
        journal_file.write_bytes(data.replace(b'"witness 3"', b'"witnesz 3"'))
        self.cold(peer)
        with self.assertRaises(IntegrityFailure) as refused:
            self.allocate(peer, pair, 71)
        self.assertEqual("cross_journal_corrupt", refused.exception.code)

    def test_a_marker_from_other_code_is_ignored(self):
        from floati import cross_journal

        _, pair, peer = self.grown(70)
        self.cold(peer)
        with patch.object(cross_journal, "_validator_digest", lambda: "0" * 64, create=True):
            result, validated = self.validations(lambda: self.allocate(peer, pair, 71))
        self.assertEqual("committed", result.status)
        self.assertGreaterEqual(validated, 70, "a marker written by other code was trusted")

    def test_a_marker_copied_from_another_journal_is_ignored(self):
        backend, pair, peer = self.grown(70)
        other, _, _ = self.grown(70)
        copied = Path(other.directory) / self.MARKER
        if copied.exists():
            (Path(backend.directory) / self.MARKER).write_bytes(copied.read_bytes())
        self.cold(peer)
        result, validated = self.validations(lambda: self.allocate(peer, pair, 71))
        self.assertEqual("committed", result.status)
        self.assertGreaterEqual(validated, 70, "a marker for another journal file was trusted")

    def test_a_marker_for_the_same_name_on_another_file_is_ignored(self):
        """F9c: the marker binds the file's identity, so a byte-identical copy under the same name (a new dev/ino,
        the same journal id) is validated in full."""
        import os
        import shutil

        backend, pair, peer = self.grown(70)
        directory = Path(backend.directory)
        self.assertTrue((directory / self.MARKER).is_file(), "no exclusive writer left a marker")
        journal_file, = sorted(directory.glob("journal-g*.jsonl"))
        before = os.stat(journal_file)
        copy = directory / (journal_file.name + ".copy")
        shutil.copy2(journal_file, copy)
        os.replace(copy, journal_file)
        after = os.stat(journal_file)
        self.assertNotEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
        self.cold(peer)
        result, validated = self.validations(lambda: self.allocate(peer, pair, 71))
        self.assertEqual("committed", result.status)
        self.assertGreaterEqual(validated, 70, "a marker bound to another file's identity was trusted")

    def test_a_forged_marker_over_changed_trust_bytes_never_grants_authority(self):
        import hashlib

        backend, pair, peer = self.grown(70)
        directory = Path(backend.directory)
        journal_file, = sorted(directory.glob("journal-g*.jsonl"))
        data = journal_file.read_bytes()
        self.assertGreaterEqual(data.count(b'"label":"peer"'), 1)
        changed = data.replace(b'"label":"peer"', b'"label":"pear"')
        journal_file.write_bytes(changed)
        marker = directory / self.MARKER
        if marker.exists():
            # E5 recomputes the digest the marker binds, over the bytes it changed.
            body = json.loads(marker.read_bytes())
            body["prefix_sha256"] = hashlib.sha256(changed[:body["byte_length"]]).hexdigest()
            marker.write_bytes((json.dumps(body, sort_keys=True, separators=(",", ":")) + "\n").encode())
        before = len(changed)
        self.cold(peer)
        with self.assertRaises((IntegrityFailure, ProtocolRefusal)):
            self.allocate(peer, pair, 71)
        self.assertEqual(before, len(journal_file.read_bytes()), "an allocation committed over a changed trust set")

    def test_a_read_never_writes_the_marker(self):
        backend, _, peer = self.grown(70)
        marker = Path(backend.directory) / self.MARKER
        marker.unlink(missing_ok=True)
        self.cold(peer)
        peer.journal.read_committed()
        peer.journal.inspect_disk()
        self.assertFalse(marker.exists(), "a read wrote the validation marker")

    def test_a_warm_read_decodes_none_of_the_verified_prefix(self):
        from floati import cross_journal

        _, pair, peer = self.grown(30)
        peer.journal.read_committed()
        frames = []
        decode = cross_journal.decode_frames

        def counted(data):
            decoded = decode(data)
            frames.append(len(decoded))
            return decoded

        with patch.object(cross_journal, "decode_frames", counted):
            view = peer.journal.read_committed()
        self.assertGreaterEqual(len(view.records), 46)
        self.assertLessEqual(sum(frames), 3, f"a warm read decoded {sum(frames)} frames")

    def test_cross_status_reads_the_journal_once(self):
        from floati.cross_journal import CrossJournal

        helper = optin.InstalledPairingTests("test_status_and_exact_id_unpair_report_paired_and_revoked_receipts_and_dispose_material")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        root, store = helper.enabled()
        helper.paired(root, store, "one")
        helper.paired(root, store, "two")
        reads = []
        read = CrossJournal.read_committed

        def counted(journal, *args, **kwargs):
            reads.append(kwargs)
            return read(journal, *args, **kwargs)

        with helper.backend(root, store), patch.object(CrossJournal, "read_committed", counted):
            code, status = helper.run_cli(root, "status")
        self.assertEqual((0, 2), (code, len(status["pairs"])), status)
        self.assertEqual(1, len(reads), f"cross status read the journal {len(reads)} times")


class ReadNeverSettlesTests(unittest.TestCase):
    """R1-a on the platform store with the fixture helper and its detached backend."""

    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def platform(self):
        from floati.root import FloatiRoot

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        scratch = self.directory / "scratch"
        scratch.mkdir()
        backend = optin.FixtureBackend(scratch)
        self.addCleanup(optin.KeystoreFoundationTests._release_on_exit, backend)
        root = FloatiRoot.open_direct_home(path)
        return root, backend, backend.store(root)

    @staticmethod
    def census(root):
        home = root.tenant_home
        return sorted((str(path.relative_to(home)), path.read_bytes() if path.is_file() else None)
                      for path in home.rglob("*"))

    def test_a_read_reports_a_dead_writers_intent_and_leaves_the_root_byte_identical(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"A"))
        backend.hold()
        # A writer process dies with its request queued in the backend: its intent stays, unlocked.
        writer = os.fork()
        if writer == 0:
            try:
                backend.store(root).replace("sentinel", b"A", b"B")
            finally:
                os._exit(0)
        queued = backend.path / "queued"
        deadline = monotonic() + 20
        while not queued.exists():
            self.assertLess(monotonic(), deadline, "the writer's request never queued")
            select.select([], [], [], 0.01)
        os.kill(writer, signal.SIGKILL)
        self.assertEqual(writer, os.waitpid(writer, 0)[0])
        # The helper inherited the intent lock. It is an orphan now, so wait for its pid to go.
        helper = int(queued.read_text())
        os.kill(helper, signal.SIGKILL)
        while True:
            try:
                os.kill(helper, 0)
            except ProcessLookupError:
                break
            self.assertLess(monotonic(), deadline, "the killed helper never exited")
            select.select([], [], [], 0.01)
        before = self.census(root)
        self.assertEqual(1, sum(name.endswith(".intent") for name, _ in before), "no dead writer's intent to read")
        for fresh in (store, backend.store(root)):
            self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
            self.assertEqual(before, self.census(root), "an ordinary read settled a dead writer's intent")
        # The maintenance pass settles it: the queued request has not landed, so it settles back.
        with store.maintenance() as grant:
            repaired = store.repair_intent("sentinel", grant)
        self.assertEqual((ReadOutcome.PRESENT, b"A"), (repaired.outcome, repaired.value))
        self.assertFalse(any(name.endswith(".intent") for name, _ in self.census(root)))
        self.assertEqual(b"A", backend.store(root).observe("sentinel").value)
        # A later landing of that request is a state no fence record names.
        backend.release()
        self.assertIs(ReadOutcome.UNKNOWN, backend.store(root).observe("sentinel").outcome)
