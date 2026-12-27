"""NET-CROSS-1a: the installed pair-material producer and reader (car floati-20-pairing).

Every leaf here comes from the real platform `openssl`, LibreSSL on macOS and OpenSSL on Linux.
The fixture store stands past `open_backend`, whose real admission stays closed.
The leaf is parsed by this module's own DER reader, independent of the product's check.
"""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.cross_journal import CrossJournal
from floati.errors import IntegrityFailure, ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT


_OID = {
    bytes.fromhex("2a8648ce3d0201"): "id-ecPublicKey",
    bytes.fromhex("2a8648ce3d030107"): "prime256v1",
    bytes.fromhex("551d13"): "basicConstraints",
    bytes.fromhex("551d0f"): "keyUsage",
    bytes.fromhex("551d25"): "extKeyUsage",
    bytes.fromhex("551d0e"): "subjectKeyIdentifier",
    bytes.fromhex("2b06010505070301"): "serverAuth",
    bytes.fromhex("2b06010505070302"): "clientAuth",
}


def _tlv(data, offset=0):
    tag, length = data[offset], data[offset + 1]
    start = offset + 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(data[start:start + count], "big")
        start += count
    return tag, data[start:start + length], start + length


def _children(value):
    offset, items = 0, []
    while offset < len(value):
        tag, inner, offset = _tlv(value, offset)
        items.append((tag, inner))
    return items


_PBES2 = "pkcs5PBES2"  # 1.2.840.113549.1.5.13, the PBKDF2-based scheme of encrypted PKCS#8


def _encrypted_key_algorithm(pem_text):
    """The encryption algorithm of a PEM key, parsed: EncryptedPrivateKeyInfo is SEQUENCE {SEQUENCE {OID, params},
    OCTET STRING}. Unencrypted PKCS#8 opens with an INTEGER version, and a traditional key with Proc-Type headers is
    not one base64 body, so both refuse here. Only the generic armor shape is read, never its label.
    """
    import base64

    lines = pem_text.strip().splitlines()
    if len(lines) < 3 or not lines[0].startswith("-----BEGIN ") or not lines[-1].startswith("-----END "):
        return None
    try:
        der = base64.b64decode("".join(lines[1:-1]), validate=True)
        (tag, info), = _children(der)
        algorithm, encrypted = _children(info)
        oid = _children(algorithm[1])[0]
    except (ValueError, IndexError):
        return None
    if tag != 0x30 or algorithm[0] != 0x30 or encrypted[0] != 0x04 or oid[0] != 0x06:
        return None
    return _PBES2 if oid[1] == bytes.fromhex("2a864886f70d01050d") else oid[1].hex()


def leaf_profile(der):
    """What the test can see in a leaf: its key algorithm and curve encoding, and its extensions."""
    (_, certificate), = _children(der)
    tbs = _children(_children(certificate)[0][1])
    fields = [item for item in tbs if item[0] != 0xA0]  # drop the explicit version
    spki = _children(fields[5][1])
    algorithm = _children(spki[0][1])
    extensions = {}
    for _, extension in _children(_children(next(v for t, v in tbs if t == 0xA3))[0][1]):
        parts = _children(extension)
        critical = len(parts) == 3 and parts[1] == (0x01, b"\xff")
        extensions[_OID.get(parts[0][1], parts[0][1].hex())] = (critical, parts[-1][1])
    return {
        "algorithm": _OID.get(algorithm[0][1]),
        "curve": (algorithm[1][0], _OID.get(algorithm[1][1])),  # tag 0x06: a named curve OID
        "extensions": extensions,
    }


def activation(opening, pair_id, local_der, peer_der=b"peer leaf", transport=None):
    """A v2 SSH-relay activation for `opening`, as tests.cross_pair_fixtures.seed_activation builds it."""
    from secrets import token_hex
    from floati.cross_pair_codes import grant_panel_digest

    record = dict(
        opening.scope(), schema_version=2, kind="cross_pair_active", id=f"cross-pair-active-{pair_id}",
        opening_id=opening.opening_id, ceremony_id=token_hex(16), pair_id=pair_id, role=opening.role,
        label="peer", local_der_sha256=hashlib.sha256(local_der).hexdigest(), peer_der=peer_der.hex(),
        peer_sha256=hashlib.sha256(peer_der).hexdigest(),
        peer_descriptor=dict(v=5, enable_id="bb" * 16, salt="a" * 32, label_hint="peer", lan=[], ssh_launcher=""),
        policy=19, allowlist=[], wake_list=[], transcript_receipt_digest="b" * 64,
        human_act=dict(channel="controlling_terminal", rendered_digest="c" * 64),
        transport=transport or {"name": "ssh", "mode": "relay"},
    )
    record["human_act"]["rendered_digest"] = grant_panel_digest(opening.role, record["transcript_receipt_digest"],
                                                                [], [])
    return record


class _Opening:
    def __init__(self, token):
        self.token, self.opening_id = token, "b" * 32
        self.enable_id, self.enable_generation, self.role = "c" * 32, 1, "S"


class PairMaterialTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def enabled(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        self.install = self.directory / "install"
        (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
        store = FixtureStore()

        def installed(*_):
            effects = cross_optin.InstalledInventory(root, store, self.install)
            effects.unit_directories = (self.directory / "units",)
            return store, effects

        with patch.object(cross_optin, "open_backend", side_effect=installed),\
                patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()),\
                redirect_stderr(StringIO()):
            self.assertEqual(0, main(["cross", "enable", "--root", str(path)]))
        self.installed = installed
        return root, store

    def journal(self, root, store, material=None, **providers):
        from floati import cross_optin

        _, effects = self.installed()
        _, enable_inventory = cross_optin._journal(root, store, effects, approve=lambda *_: False)
        journal = CrossJournal.for_root(
            root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
            enable_inventory=enable_inventory, enable_approval=lambda *_: False,
            prove_pair_material=(lambda record, *, phase: material.prove(record, phase=phase)) if material else None,
            **providers)
        if material is not None:
            material.journal = journal
        return journal

    def material(self, root, store):
        from floati.cross_pair_material import InstalledPairMaterial

        return InstalledPairMaterial(root, store)

    # -- A pairing whose process died while it was making the pair real (design §3.2.1 recovery) -----------

    CUTS = ("the key-store item", "the key files", "the gate entry")

    def died(self, root, store, after, label=None, role="S", transport=None):
        """Everything a dead pairing leaves when it stops right after one step, and nothing a live one would tidy."""
        from secrets import token_hex
        from floati.cross_gate import GateOwner
        from floati.cross_pair_storage import AttendedBackend, PairBinding, PairEffects, PairGate

        class Died(BaseException):
            pass

        material = self.material(root, store)
        journal = self.journal(root, store, material)
        backend = AttendedBackend(journal, material)
        pair_id = token_hex(16)
        target, name = {"the key-store item": (type(material), "create_item"), "the key files": (type(material), "promote"),
                        "the gate entry": (PairGate, "provision")}[after]
        real = getattr(target, name)

        def step(self_, *arguments):
            real(self_, *arguments)
            raise Died

        with backend.exclusive():
            opening = backend.open(role)
            leaf = backend.stage(opening)
            record = activation(opening, pair_id, leaf, transport=transport)
            record["label"] = label or record["label"]
            owner = GateOwner(journal.read_committed(require_settled=True).journal_id, opening.enable_id,
                              opening.enable_generation, opening.token, pair_id)
            with patch.object(target, name, step), self.assertRaises(Died), journal._lock(exclusive=True):
                PairEffects(PairGate(journal.storage), material).prepare(PairBinding.from_record(owner, record), leaf,
                                                                         b"g" * 32)
        self.assertIsNotNone(store.observe(f"pair/{pair_id}").value)
        self.last = journal, opening, record
        return pair_id

    def finishes(self):
        """The same pairing did not die after all: it publishes its pair, as `activate_pair` does under the journal lock."""
        journal, opening, record = self.last
        result = journal.activate_pair(opening.capability(), record, prepare=lambda candidate: None)
        self.assertEqual("committed", result.status)

    def assert_whole(self, root, store, pair_id):
        cross = root.tenant_home / "cross"
        self.assertIsNotNone(store.observe(f"pair/{pair_id}").value, "a valid key was deleted")
        self.assertEqual(["cert.pem", "key.pem", "token"], sorted(os.listdir(cross / "pairs" / pair_id)))
        self.assertIn(pair_id.encode("ascii"), (cross / "gate-state").read_bytes())

    def racing(self):
        """The pairing finishes while the recovery is still waiting for the ceremony lock."""
        import fcntl
        from floati import cross_pair_material

        real, finished = fcntl.flock, []

        def flock(descriptor, operation):
            if not finished:
                finished.append(True)
                self.finishes()
            return real(descriptor, operation)

        fake = type("fcntl", (), {name: getattr(fcntl, name) for name in ("LOCK_EX", "LOCK_NB", "LOCK_SH", "LOCK_UN")})
        fake.flock = staticmethod(flock)
        return patch.object(cross_pair_material, "fcntl", fake)

    def test_a_pairing_that_finishes_before_the_lock_is_taken_keeps_its_key(self):
        from floati.cross_pair_storage import AttendedBackend

        base = self.directory
        for by in ("repair", "the next pairing"):
            with self.subTest(recovery=by):
                self.directory = base / by.split()[-1]
                self.directory.mkdir(mode=0o700)
                root, store = self.enabled()
                pair_id = self.died(root, store, "the gate entry")
                if by == "repair":
                    with self.racing():
                        code, evidence = self.run_cli(root, "status", "--repair")
                    self.assertEqual("confirmed_absent", evidence["repair"]["staging"])
                else:
                    material = self.material(root, store)
                    backend = AttendedBackend(self.journal(root, store, material), material)
                    with self.racing(), backend.exclusive():
                        opening = backend.open("S")
                        backend.stage(opening)
                        self.assertEqual("absent", backend.finish(opening).state)
                self.assert_whole(root, store, pair_id)
                self.assertEqual("published", self.last[0].lookup_pair(pair_id)["state"])

    def test_a_pair_that_is_published_but_not_settled_is_never_taken_for_dead(self):
        from floati.cross_pair_material import recover_dead_pairings

        root, store = self.enabled()
        pair_id = self.died(root, store, "the gate entry")
        journal, cross = self.last[0], root.tenant_home / "cross"
        seal = (cross / "journal.commit.seal").read_bytes()
        self.finishes()
        settled = (cross / "journal.commit.seal").read_bytes()
        # The row is written and its checkpoint is not sealed yet: a plain read shows the state before the pair.
        (cross / "journal.commit.seal").write_bytes(seal)
        view = journal.read_committed()
        self.assertTrue(view.pending)
        self.assertFalse(any(row["kind"] == "cross_pair_active" for row in view.records))
        self.assertEqual("unknown", recover_dead_pairings(cross, store, journal))
        self.assert_whole(root, store, pair_id)
        (cross / "journal.commit.seal").write_bytes(settled)
        self.assertEqual("confirmed_absent", recover_dead_pairings(cross, store, journal))
        self.assert_whole(root, store, pair_id)

    def test_a_pairing_cannot_finish_while_disable_removes_what_a_dead_one_left(self):
        from floati import cross_pair_material

        root, store = self.enabled()
        pair_id = self.died(root, store, "the gate entry")
        journal, opening, record = self.last
        real, ended = cross_pair_material.recover_dead_pairings, []

        def finish():
            try:
                ended.append(journal.activate_pair(opening.capability(), record, prepare=lambda _: None).status)
            except ProtocolRefusal as refusal:
                ended.append(refusal.code)

        import fcntl

        pairing = threading.Thread(target=finish, daemon=True)
        contended = threading.Event()
        flock = fcntl.flock

        def observe(fd, operation):
            try:
                return flock(fd, operation)
            except BlockingIOError:
                if threading.current_thread() is pairing and os.path.samestat(
                        os.fstat(fd), (journal.directory / "journal.lock").stat()):
                    contended.set()
                raise

        def during(*arguments, **options):
            if pairing.ident is None:
                pairing.start()
                # Wait only for proof of exclusion. A fixed join here spends
                # the pairing's lock budget while disable holds journal.lock.
                self.assertTrue(contended.wait(0.5), "pairing did not contend for journal.lock")
            self.assertEqual([], ended, "a pairing got past the journal lock that disable holds")
            answer = real(*arguments, **options)
            self.assertEqual([], ended, "a pairing got past the journal lock that disable holds")
            return answer

        with patch.object(cross_pair_material, "recover_dead_pairings", during), patch.object(fcntl, "flock", observe):
            code, evidence = self.run_cli(root, "disable")
        pairing.join(20)
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertEqual(1, len(ended))
        self.assertNotIn(ended[0], ("committed", "existing"))
        self.assertFalse(any(b"cross_pair_active" in path.read_bytes()
                             for path in (root.tenant_home / "cross").glob("journal-g*.jsonl")))
        self.assert_nothing_of(root, store, pair_id)

    def test_a_reply_after_turning_off_and_on_again_is_not_taken_for_turned_off(self):
        from types import SimpleNamespace

        from floati import cross_optin
        from floati.cross_address import _still_paired

        root, store = self.enabled()
        old = self.died(root, store, "the gate entry")
        self.finishes()
        self.assertTrue(_still_paired(SimpleNamespace(journal=self.last[0]), old))
        self.assertEqual(0, self.run_cli(root, "disable")[0])
        # A complete stop never reads as settled again. It still ends a waiting reply (R12 Am5.9 point 4).
        self.assertFalse(_still_paired(SimpleNamespace(journal=self.last[0]), old))
        with patch.object(cross_optin, "open_backend", side_effect=self.installed),\
                patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()),\
                redirect_stderr(StringIO()):
            self.assertEqual(0, main(["cross", "enable", "--root", str(root.tenant_home)]))
        new = self.died(root, store, "the gate entry")
        self.finishes()
        peer = SimpleNamespace(journal=self.last[0])
        kinds = [row.get("phase") for row in peer.journal.read_committed(require_settled=True).records]
        self.assertIn("disable_started", kinds, "the earlier stop is not in this history, so nothing was tested")
        self.assertTrue(_still_paired(peer, new))
        self.assertFalse(_still_paired(peer, old))

    def test_traffic_on_one_pair_changes_nothing_of_another_in_the_shared_projection(self):
        """Two pairs in one journal (R12 Am5.10). The projection advanced row by row is the one a full read gives."""
        from floati.cross_authority import Capability
        from floati.cross_reserve import project

        root, store = self.enabled()
        quiet = self.died(root, store, "the gate entry")
        self.finishes()
        busy = self.died(root, store, "the gate entry", label="another")
        self.finishes()
        journal = self.last[0]

        def shared():
            with journal._lock(exclusive=True):
                return journal._traffic_view(journal._load()[0])

        def of(state, pair):
            return (state.active_pairs[pair], state.pair_data.get(pair),
                    {key: row for key, row in state.deliveries.items() if row.pair_id == pair})

        before = of(shared()[1], quiet)
        start = next(row for row in shared()[0] if row.get("phase") == "enable_started")
        for number in range(5):
            row = {"kind": "remote_transport_attempt", "schema_version": 1, "id": f"attempt-{number}",
                   "enable_id": start["enable_id"], "enable_generation": start["enable_generation"], "pair_id": busy,
                   "direction": "S-to-T", "outbound_id": "none", "envelope_id": "renv-" + "0" * 32,
                   "envelope_digest": "0" * 64, "delivery_seq": 1}
            with journal._lock(exclusive=True):
                result, _ = journal._append_locked(Capability("L", busy, verb="send"), row)
            self.assertEqual("committed", result.status)
            records, state = shared()
            self.assertEqual(before, of(state, quiet), "traffic on one pair changed the other")
            self.assertEqual((number + 1, None), (state.connections.slots, state.pair_data.get(busy)))
            self.assertEqual(project([dict(record) for record in records]), state)

    # -- R12 Am5.10: starting a dial and admitting a connection read the shared view, and rest on it ------------

    def machine(self):
        """A paired machine that can dial, and one process of it with a warm view: `dial()`, `open(side)`, `rows()`."""
        from types import SimpleNamespace

        from floati.cross_address import request
        from floati.cross_authority import Capability
        from floati.framing import decode_frames

        root, store = self.enabled()
        case = SimpleNamespace(root=root, store=store, streams=0, keys=0)

        def paired():
            case.pair = self.died(root, store, "the gate entry", role="T",
                                  transport={"name": "direct", "address": "192.0.2.10:47220"})
            self.finishes()
            case.record = self.last[2]

        def process():
            case.journal = self.journal(root, store, self.material(root, store), authorize_local_send=lambda *_: True,
                                        dial_prerequisites=lambda *_: True, authenticate_open=lambda *_: True)

        def item():
            case.keys += 1
            capability = Capability("L", case.pair, verb="send")
            body = request("send", pair=case.pair, direction="T-to-S", sender="local", node="peer", repo=None, sha=None,
                           doc=None, note=f"note {case.keys}")
            return capability, case.journal.allocate_outbound(
                capability, f"key-{case.keys}", body, "2026-12-22T00:00:00.000Z").record_id

        def dial(prepared=None):
            capability, record = prepared or item()
            return case.journal.begin_local_dial(capability, record, "local")

        def opening(side, live=None, stream=None):
            case.streams += 1
            stream = stream or f"{case.streams:032x}"
            attempt = decode_frames(live.attempt_frame)[0]["id"] if live is not None else "listener"
            proof = {"id": "cross-open-" + stream, "kind": "remote_session_opened", "schema_version": 1,
                     "enable_id": case.record["enable_id"], "enable_generation": case.record["enable_generation"],
                     "pair_id": case.pair, "local_side": side, "gate_counter": case.streams, "owner_id": attempt,
                     "direction": "T-to-S" if side == "dialler" else "S-to-T", "stream_id": stream,
                     "peer_der_sha256": case.record["peer_sha256"]}
            return case.journal.open_authenticated(proof, object(), dial=live)

        case.paired, case.process, case.item, case.dial, case.open = paired, process, item, dial, opening
        case.path = lambda: max((root.tenant_home / "cross").glob("journal-g*.jsonl"))
        case.rows = lambda: case.path().read_bytes().count(b"\n")
        paired()
        process()
        case.open("dialler", case.dial())
        case.open("listener")
        self.assertIsNotNone(case.journal._prefix_cache, "the view is not warm")
        return case

    def full_reads(self):
        from floati import cross_journal
        from floati.cross_reserve import project

        verified = CrossJournal._verified

        def fresh(journal, position, *, shared=False, data_needed=True):
            journal._prefix_cache = None
            return verified(journal, position)

        for target, name, value in ((CrossJournal, "_verified", fresh), (cross_journal, "_project", project)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def on_the_view_and_with_full_reads(self):
        base = self.directory
        for full in (False, True):
            with self.subTest(full_reads=full):
                self.directory = base / ("full" if full else "view")
                self.directory.mkdir(mode=0o700)
                if full:
                    self.full_reads()
                yield full

    def refusals_of(self, case, prepared, live):
        """What starting a dial, and admitting a connection on either side, end with. None may write or grant."""
        before, streams = case.rows(), dict(case.journal._live_streams)
        endings = []
        for name, act in (("dial", lambda: case.dial(prepared)), ("dialler", lambda: case.open("dialler", live)),
                          ("listener", lambda: case.open("listener"))):
            try:
                act()
                endings.append((name, "admitted"))
            except (ProtocolRefusal, IntegrityFailure) as refusal:
                endings.append((name, refusal.code))
        self.assertEqual(before, case.rows(), "a refused step wrote a row")
        self.assertEqual(streams, case.journal._live_streams, "a refused step granted a stream")
        return endings

    def test_a_pair_goes_on_after_every_compaction(self):
        """A compaction gives the journal a new ID. The pair's gate entry and key item keep the one they were made under."""
        case = self.machine()
        for generation in (2, 3):
            with self.subTest(generation=generation):
                self.compacted(self.journal(case.root, case.store, self.material(case.root, case.store)))
                self.assertEqual(f"journal-g{generation}.jsonl", case.path().name)
                for name, act in (("the process that was running", lambda: None), ("a new process", case.process)):
                    with self.subTest(name):
                        act()
                        self.assertIs(True, self.material_of(case).prove(case.record, phase="traffic"))
                        case.open("dialler", case.dial())
                        case.open("listener")

    def compacted(self, journal):
        """A successor generation, whether or not this small journal has room to gain by one."""
        from floati.cross_authority import Capability

        with patch("floati.cross_journal.admit_compaction", lambda *_, **options: None):
            self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"), "explicit")["state"])

    def material_of(self, case):
        material = self.material(case.root, case.store)
        material.journal = case.journal
        return material

    def test_a_compaction_keeps_every_pair_provable_and_disable_still_removes_them(self):
        root, store = self.enabled()
        first = self.died(root, store, "the gate entry")
        self.finishes()
        records = [self.last[2]]
        second = self.died(root, store, "the gate entry", label="another")
        self.finishes()
        records.append(self.last[2])
        self.compacted(self.last[0])
        material = self.material(root, store)
        journal = self.journal(root, store, material)
        with journal.gate_transaction() as gate:
            self.assertEqual(sorted([first, second]), [pair.owner.pair_id for pair in gate.pairs])
        for record in records:
            self.assertIs(True, material.prove(record, phase="traffic"))
        self.assertEqual(0, self.run_cli(root, "disable")[0])
        for pair in (first, second):
            self.assert_nothing_of(root, store, pair)

    def test_disable_after_restoring_the_folder_before_automatic_cleanup(self):
        from floati import cross_optin, cross_reserve
        from tests.test_cross_connections import small_room

        case = self.machine()
        folder = case.root.tenant_home / "cross"
        case.open("listener")
        prepared = case.item()

        def attempt():
            case.journal.finish_local_dial(case.dial(prepared), "cross_transport_unreachable")

        def read():
            return self.journal(case.root, case.store, self.material(case.root, case.store)).read_committed()

        def restore(image):
            folder.rename(self.directory / ("displaced-" + image.name))
            shutil.copytree(image, folder)

        with small_room():
            for _ in range(4):
                attempt()
            before = read()
            earlier = shutil.copytree(folder, self.directory / "earlier")
            attempt()  # The next connection reclaims spent attempts.
            after = read()
        self.assertEqual(before.generation + 1, after.generation)
        self.assertLess(cross_reserve.project(after.records).connections.slots,
                        cross_reserve.project(before.records).connections.slots)
        anchor = case.store.anchor.read()
        self.assertEqual(after.generation, anchor.generation)
        current = shutil.copytree(folder, self.directory / "current")
        restore(earlier)
        code, status = self.run_cli(case.root, "status")
        self.assertEqual((35, True, "pending"), (code, status["pending"], status["journal"]))
        self.assertFalse({"detail", "remedy"} & status.keys())
        argv = ["cross", "disable", "--root", str(case.root.tenant_home)]
        for attempt_number in (1, 2):
            with self.subTest(attempt=attempt_number):
                out = StringIO()
                with patch.object(cross_optin, "open_backend", side_effect=self.installed), redirect_stdout(out):
                    self.assertEqual(35, main(argv))
                result = json.loads(out.getvalue())
                self.assertEqual("degraded", result["status"])
                self.assertEqual(anchor, case.store.anchor.read())
                restored = read()
                self.assertEqual(before.head_sha256, restored.head_sha256)
                self.assertEqual(before.records, restored.records)
                self.assertEqual({
                    "state": "pending", "step": "disable", "code": "cross_trust_anchor_mismatch",
                    "stop": ["Floati could not confirm the stop."],
                    "journal": "pending", "independent_denial": "unknown", "physical_teardown": "pending",
                    "inventory": None,
                    "checks": {"no_listener": None, "no_live_endpoint": None,
                               "unit_absent": None, "unit_not_loadable": None},
                    "detail": "Floati cannot confirm that cross-machine is off. "
                              "This folder's records do not match this machine's key store.",
                    "remedy": "If you restored an older copy, use the current copy of this folder on this machine "
                              "before you try again. If you cannot identify the current copy, keep the folder and "
                              "ask for help.",
                }, result["evidence"])
        restore(current)
        self.assertEqual(anchor, case.store.anchor.read())
        self.assertEqual(0, self.run_cli(case.root, "status")[0])
        self.assert_disable_completes_without_restore_advice(case.root)

    def assert_disable_completes_without_restore_advice(self, root):
        for _ in range(2):
            code, evidence = self.run_cli(root, "disable")
            self.assertEqual((0, "complete", "confirmed", "complete"), (
                code, evidence["state"], evidence["independent_denial"], evidence["physical_teardown"]))
            self.assertFalse({"detail", "remedy"} & evidence.keys())

    def test_disable_without_cleanup_needs_no_restore_advice(self):
        self.assert_disable_completes_without_restore_advice(self.machine().root)

    def test_disable_waiting_for_a_store_write_gives_no_restore_advice(self):
        from floati.cross_keystore import WriteOutcome

        root, store = self.enabled()
        anchor = store.anchor.read()
        store.replace("anchor", anchor, anchor, outcome=WriteOutcome.OUTSTANDING)
        code, evidence = self.run_cli(root, "disable")
        self.assertEqual((35, "pending", "disable", "cross_trust_store_pending"),
                         (code, evidence["state"], evidence["step"], evidence["code"]))
        self.assertFalse({"detail", "remedy"} & evidence.keys())

    def test_nothing_removes_the_first_proof_while_a_live_pair_rests_on_it(self):
        """Without its sealed first proof a pair is lost for good, so every kind of clean-up runs beside a live one."""
        from floati.cross_authority import Capability

        root, store = self.enabled()
        live = self.died(root, store, "the gate entry")
        self.finishes()
        record = self.last[2]
        other = self.died(root, store, "the gate entry", label="another")
        self.finishes()
        cross = root.tenant_home / "cross"
        material = self.material(root, store)
        journal = self.journal(root, store, material)
        self.compacted(journal)
        proofs = {path.name: path.read_bytes() for path in cross.glob("journal-proof-*")}
        first = sorted(name for name, data in proofs.items() if b'"journal_id":"' in data and b'-g1"' in data)
        self.assertTrue(first, "the compaction kept no proof of the first generation")

        def interrupted():
            with patch.object(CrossJournal, "_collect_garbage", side_effect=OSError("cut")), self.assertRaises(OSError):
                self.compacted(self.journal(root, store, self.material(root, store)))

        def torn():
            with open(max(cross.glob("journal-g*.jsonl")), "ab") as tail:
                tail.write(b'{"torn":')

        def maintained():
            self.journal(root, store, self.material(root, store)).maintain(Capability("M", verb="maintain"))

        def unpaired():
            code, evidence = self.run_cli(root, "unpair", "--pair-id", other)
            self.assertEqual(0, code, evidence)

        steps = [("a dead pairing", lambda: self.died(root, store, "the key files", label="dead")),
                 ("repair", lambda: self.run_cli(root, "status", "--repair")), ("unpair", unpaired),
                 ("a compaction cut before its clean-up", interrupted), ("maintenance", maintained),
                 ("a torn tail", torn), ("its repair", maintained), ("another compaction", lambda: self.compacted(
                     self.journal(root, store, self.material(root, store)))), ("repair again", lambda: self.run_cli(
                         root, "status", "--repair"))]
        removed, unlink = [], os.unlink

        def recording(path, *arguments, **options):
            removed.append(os.path.basename(os.fspath(path)))
            return unlink(path, *arguments, **options)

        with patch.object(os, "unlink", recording):
            for name, step in steps:
                with self.subTest(after=name):
                    step()
                    self.assertEqual([], [path for path in removed if path.startswith("journal-proof-")])
                    for proof in first:
                        self.assertEqual(proofs[proof], (cross / proof).read_bytes())
                    if name != "a torn tail":  # Nothing is proved over an unsettled journal, until its repair.
                        fresh = self.material(root, store)
                        self.journal(root, store, fresh)
                        self.assertIs(True, fresh.prove(record, phase="traffic"))
        self.assertTrue([name for name in removed if name.startswith("journal-g")], "no clean-up ran at all")
        self.assertIn(live, record["id"])

    def first_proofs(self, case):
        """The names of the proof files that vouch for the original journal ID, found without the product's memory."""
        case.process()
        journal, found = case.journal, []
        for name in sorted(path.name for path in case.path().parent.glob("journal-proof-*.commit")):
            with patch.object(type(journal.storage), "names", lambda storage, name=name: [name]):
                journal._first_proof = None
                try:
                    self.assertTrue(journal.pair_journal_id().endswith("-g1"))
                    found.append(name)
                except ProtocolRefusal:
                    pass
        case.process()
        return found

    def test_a_process_reads_every_proof_once_and_then_only_the_one_that_matched(self):
        case = self.machine()
        for _ in range(4):
            self.compacted(case.journal)
            case.process()
        self.assertEqual(3, len(self.first_proofs(case)), "a healthy journal has another number of matching proofs")
        read, storage = [], type(case.journal.storage)
        real = storage.read

        def reading(self_, name):
            if name.startswith("journal-proof-"):
                read.append(name)
            return real(self_, name)

        every = len(list(case.path().parent.glob("journal-proof-*.commit")))
        with patch.object(storage, "read", reading):
            self.assertTrue(case.journal.pair_journal_id().endswith("-g1"))
            self.assertEqual(every, len({name for name in read if name.endswith(".commit")}))
            for _ in range(5):
                read.clear()
                self.assertTrue(case.journal.pair_journal_id().endswith("-g1"))
                self.assertEqual([".commit", ".seal"], sorted(os.path.splitext(name)[1] for name in read))
            self.compacted(case.journal)
            read.clear()
            self.assertTrue(case.journal.pair_journal_id().endswith("-g1"))
            self.assertEqual(2, len(read), "a compaction in this process made it read them all again")
            case.process()
            case.journal.pair_journal_id()
            self.assertGreater(len(read), every, "a new process trusted what another one remembered")

    def test_a_remembered_proof_that_changed_ends_as_a_full_look_does(self):
        case = self.machine()
        self.compacted(case.journal)
        cross, names = case.path().parent, self.first_proofs(case)
        journal = case.journal
        self.assertTrue(journal.pair_journal_id().endswith("-g1"))
        remembered = journal._first_proof[0]
        self.assertIn(remembered, names)
        seal = remembered.replace(".commit", ".seal")
        for broken in (remembered, seal):
            with self.subTest(changed=os.path.splitext(broken)[1]):
                whole = (cross / broken).read_bytes()
                journal.pair_journal_id()
                was = journal._first_proof[0]
                (cross / broken).write_bytes(whole + b" ")
                self.assertTrue(journal.pair_journal_id().endswith("-g1"), "another whole proof was not found")
                if was == remembered:
                    self.assertNotEqual(remembered, journal._first_proof[0])
                (cross / broken).write_bytes(whole)
                journal._first_proof = remembered, journal._first_proof[1]
        # One that never matched, one that is gone, and an ID that its file does not name.
        identity = journal._first_proof[1]
        other = next(path.name for path in cross.glob("journal-proof-*.commit") if path.name not in names) if len(
            list(cross.glob("journal-proof-*.commit"))) > len(names) else "journal-proof-" + "0" * 64 + ".commit"
        for wrong in ((other, identity), (remembered, identity.replace("-g1", "-g9"))):
            with self.subTest(remembered=wrong):
                journal._first_proof = wrong
                self.assertEqual(identity, journal.pair_journal_id())
        for name in names:
            (cross / name).write_bytes((cross / name).read_bytes() + b" ")
        for look in ("with a memory", "without one"):
            with self.subTest(look), self.assertRaises(ProtocolRefusal) as refused:
                journal.pair_journal_id()
            self.assertEqual("cross_gate_ownership_unproved", refused.exception.code)

    def test_what_one_enable_remembered_never_answers_for_the_next(self):
        from floati import cross_optin

        root, store = self.enabled()
        journal = self.journal(root, store, self.material(root, store))
        self.compacted(journal)
        first = journal.pair_journal_id()
        self.assertEqual(first, journal._first_proof[1])
        self.assertEqual(0, self.run_cli(root, "disable")[0])
        with patch.object(cross_optin, "open_backend", side_effect=self.installed),\
                patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()),\
                redirect_stderr(StringIO()):
            self.assertEqual(0, main(["cross", "enable", "--root", str(root.tenant_home)]))
        made = journal.pair_journal_id()
        self.assertEqual(journal.read_committed(require_settled=True).journal_id, made)
        self.compacted(self.journal(root, store, self.material(root, store)))
        self.assertEqual(first, journal._first_proof[1], "the first enable's proof is no longer what is remembered")
        self.assertEqual(made, journal.pair_journal_id())
        self.assertNotEqual(first.rsplit("-g", 1)[0], made.rsplit("-g", 1)[0])
        self.assertEqual(made, journal._first_proof[1])

    def test_two_proofs_that_name_different_journals_refuse_at_the_first_look(self):
        """No such file can be written today: its ID, generation and anchor row must agree. The rule holds without that."""
        case = self.machine()
        self.compacted(case.journal)
        other = self.first_proofs(case)[-1]
        real = CrossJournal._proved_original

        def naming(journal, name, *arguments):
            found = real(journal, name, *arguments)
            return found.replace("-g1", "-g7") if name == other else found

        with patch.object(CrossJournal, "_proved_original", naming):
            for _ in range(2):  # A refusal remembers nothing, so the second look refuses too.
                with self.assertRaises(ProtocolRefusal) as refused:
                    case.journal.pair_journal_id()
                self.assertEqual("cross_gate_ownership_unproved", refused.exception.code)
                self.assertIs(False, self.material_of(case).prove(case.record, phase="traffic"))
        self.assertIs(True, self.material_of(case).prove(case.record, phase="traffic"))

    def test_a_compaction_makes_no_other_material_provable(self):
        """What the original ID may not do: carry a pair of another enable, or one whose gate names another journal."""
        case = self.machine()
        self.compacted(case.journal)
        material = self.material_of(case)
        for changes in ({"enable_id": "e" * 32}, {"enable_generation": 2}, {"ceremony_token": "e" * 32}, {"pair_id": "e" * 32}):
            with self.subTest(changes=changes):
                self.assertIs(False, material.prove(dict(case.record, **changes), phase="traffic"))
        gate = case.root.tenant_home / "cross" / "gate-state"
        whole = gate.read_bytes()
        self.assertEqual(1, whole.count(b"-g1\""), "the gate does not name the first journal")
        for other in (b"-g2\"", b"-g9\""):
            gate.write_bytes(whole.replace(b"-g1\"", other))
            self.assertIs(False, material.prove(case.record, phase="traffic"))
        gate.write_bytes(whole)
        self.assertIs(True, material.prove(case.record, phase="traffic"))
        for proof in (case.root.tenant_home / "cross").glob("journal-proof-*.commit"):
            proof.write_bytes(proof.read_bytes().replace(b"-g1", b"-g7"))
        self.assertIs(False, material.prove(case.record, phase="traffic"), "an ID without its sealed proof was taken")

    def test_starting_a_dial_and_admitting_a_connection_cost_the_same_on_a_long_journal(self):
        from floati import cross_journal, cross_reserve

        case = self.machine()
        counted = {}
        decode, apply = cross_journal.decode_frames, cross_reserve._apply

        def cost(act):
            counted.update(decoded=0, projected=0)

            def decoding(data, *arguments, **options):
                rows = decode(data, *arguments, **options)
                counted["decoded"] += len(rows)
                return rows

            def applying(*arguments, **options):
                counted["projected"] += 1
                return apply(*arguments, **options)

            with patch.object(cross_journal, "decode_frames", decoding),\
                    patch.object(cross_journal, "_apply", applying), patch.object(cross_reserve, "_apply", applying):
                result = act()
            return result, counted["decoded"] + counted["projected"]

        def steps():
            capability, record = case.item()
            live, dialled = cost(lambda: case.journal.begin_local_dial(capability, record, "local"))
            _, dialler = cost(lambda: case.open("dialler", live))
            failed = case.dial()
            _, finished = cost(lambda: case.journal.finish_local_dial(failed, "cross_transport_unreachable"))
            _, listener = cost(lambda: case.open("listener"))
            return {"dial": dialled, "dialler open": dialler, "listener open": listener, "failed dial": finished}

        steps()
        short = steps()
        for _ in range(170):
            case.item()
        steps()
        long = steps()
        self.assertGreater(case.rows(), 190)
        for step in short:
            self.assertLessEqual(long[step], short[step] + 2, (step, short, long))
            self.assertLess(long[step], 60, (step, long))

    def test_an_unpair_by_another_process_is_seen_before_a_dial_or_an_open(self):
        endings = []
        for _ in self.on_the_view_and_with_full_reads():
            case = self.machine()
            prepared, live = case.item(), case.dial()
            code, evidence = self.run_cli(case.root, "unpair", "--pair-id", case.pair)
            self.assertEqual("revoked", evidence["state"], evidence)
            endings.append(self.refusals_of(case, prepared, live))
        self.assertNotIn("admitted", [ending for _, ending in endings[0]], endings[0])
        self.assertEqual(endings[0], endings[1])

    def test_a_disable_by_another_process_and_a_new_enable_refuse_the_old_proof(self):
        from floati import cross_optin

        for again in (False, True):
            endings = []
            base = self.directory
            self.directory = base / f"enabled-again-{again}"
            self.directory.mkdir(mode=0o700)
            for _ in self.on_the_view_and_with_full_reads():
                case = self.machine()
                prepared, live, old = case.item(), case.dial(), dict(case.record)
                self.assertEqual(0, self.run_cli(case.root, "disable")[0])
                if again:
                    with patch.object(cross_optin, "open_backend", side_effect=self.installed),\
                            patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()),\
                            redirect_stderr(StringIO()):
                        self.assertEqual(0, main(["cross", "enable", "--root", str(case.root.tenant_home)]))
                    journal, pair = case.journal, case.pair
                    case.paired()
                    self.assertNotEqual((old["enable_id"], old["enable_generation"]),
                                        (case.record["enable_id"], case.record["enable_generation"]))
                    # The old process, with the old enable's pair and proof, on the journal of the new one.
                    case.journal, case.pair, case.record = journal, pair, old
                endings.append(self.refusals_of(case, prepared, live))
            self.directory = base
            self.assertNotIn("admitted", [ending for _, ending in endings[0]], (again, endings[0]))
            self.assertEqual(endings[0], endings[1], again)

    def test_an_old_byte_that_changed_ends_a_dial_and_an_open_as_a_full_read_does(self):
        endings = []
        for _ in self.on_the_view_and_with_full_reads():
            case = self.machine()
            prepared, live = case.item(), case.dial()
            data = case.path().read_bytes()
            at = data.index(b'"kind"')
            case.path().write_bytes(data[:at] + b'"kinD"' + data[at + 6:])
            with self.assertRaises(ProtocolRefusal) as refused:
                case.dial(prepared)
            self.assertEqual({"outcome": "refused_before_dial", "receipt": "UNKNOWN", "reason": "sealed-prefix-invalid"},
                             refused.exception.refusal_detail)
            endings.append(self.refusals_of(case, prepared, live))
        self.assertEqual([("dial", "cross_journal_corrupt"), ("dialler", "cross_journal_corrupt"),
                          ("listener", "cross_journal_corrupt")], endings[0])
        self.assertEqual(endings[0], endings[1])

    def test_a_stream_id_from_an_old_row_is_never_admitted_again(self):
        for _ in self.on_the_view_and_with_full_reads():
            case = self.machine()
            used = "f" * 32
            case.journal.close_authenticated(case.open("listener", stream=used))
            for _ in range(12):
                case.item()
            case.process()  # A new process: that row is in the part it only verified, not in what it saw happen.
            live = case.dial()
            for side, dial in (("listener", None), ("dialler", live)):
                with self.assertRaises(ProtocolRefusal) as refused:
                    case.open(side, dial, stream=used)
                self.assertEqual(("cross_stream_owner_invalid", "the stream identity already belongs to another open"),
                                 (refused.exception.code, refused.exception.detail))
            self.assertEqual({}, case.journal._live_streams)

    def test_a_send_in_the_line_never_holds_up_a_stop(self):
        """The line and a stop must not want the same lock: `disable` and `unpair` lock folders to remove key files."""
        from floati import cross_address, cross_pair_installed
        from floati.cross_keystore import IntentDirectory

        base = self.directory
        for command in ("disable", "unpair"):
            with self.subTest(command=command):
                self.directory = base / command
                self.directory.mkdir(mode=0o700)
                root, store = self.enabled()
                pair_id = self.died(root, store, "the gate entry")
                self.finishes()
                self.assertTrue(IntentDirectory(root.tenant_home).ensure())
                with cross_address.SendLine(root, 0, clock=lambda: 0, pause=lambda _: None) as line:
                    self.assertIsNotNone(line._held, "no line was taken, so nothing was tested")
                    if command == "disable":
                        code, evidence = self.run_cli(root, "disable")
                        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
                    else:
                        with patch.object(cross_pair_installed, "_backend",
                                          lambda _: (store, self.journal(root, store))):
                            code, evidence = self.run_cli(root, "unpair", "--pair-id", pair_id)
                        self.assertEqual((0, "revoked"), (code, evidence["state"]), evidence)
                        self.assertEqual("confirmed_absent", evidence["material"]["files"], evidence)

    def test_a_busy_journal_does_not_make_a_stop_refuse(self):
        """Another process works on the journal for longer than the ledger's 1 s when a person stops this."""
        import fcntl

        from floati import cross_pair_installed

        base = self.directory
        for command in ("disable", "unpair"):
            with self.subTest(command=command):
                self.directory = base / command
                self.directory.mkdir(mode=0o700)
                root, store = self.enabled()
                pair_id = self.died(root, store, "the gate entry")
                self.finishes()
                handle = os.open(root.tenant_home / "cross" / "journal.lock", os.O_RDWR)
                fcntl.flock(handle, fcntl.LOCK_EX)
                timer = threading.Timer(1.6, os.close, (handle,))
                timer.start()
                self.addCleanup(timer.join)
                if command == "disable":
                    code, evidence = self.run_cli(root, "disable")
                    self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
                else:
                    with patch.object(cross_pair_installed, "_backend",
                                      lambda _: (store, self.journal(root, store))):
                        code, evidence = self.run_cli(root, "unpair", "--pair-id", pair_id)
                    self.assertEqual("revoked", evidence["state"], evidence)

    def test_disable_completes_beside_a_listener_that_keeps_taking_the_journal(self):
        """Holds of 1.2 s with 30 ms between them, as a listener with busy connections makes them."""
        import fcntl
        from time import monotonic, sleep

        root, store = self.enabled()
        self.died(root, store, "the gate entry")
        self.finishes()
        done, holds = threading.Event(), []

        def busy():
            while not done.is_set():
                handle = os.open(root.tenant_home / "cross" / "journal.lock", os.O_RDWR)
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    holds.append(monotonic())
                    done.wait(1.2)
                except BlockingIOError:
                    pass
                finally:
                    os.close(handle)
                sleep(0.03)

        listener = threading.Thread(target=busy, daemon=True)
        listener.start()
        self.addCleanup(listener.join, 20)
        self.addCleanup(done.set)
        while not holds:
            sleep(0.01)
        started = monotonic()
        code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertGreater(monotonic() - started, 1.1, "the stop never had to wait longer than the ledger's second")

    def dying(self, after):
        """The process ends right after its nth change to a file, a folder, the gate or the key store."""
        class Died(BaseException):
            pass

        done = []

        def counted(real):
            def act(*arguments, **options):
                result = real(*arguments, **options)
                done.append(real)
                if len(done) == after:
                    raise Died
                return result
            return act

        from floati.cross_keystore import FixtureStore

        patches = [patch.object(os, name, counted(getattr(os, name))) for name in ("unlink", "rmdir", "replace", "rename")]
        patches.append(patch.object(FixtureStore, "replace", counted(FixtureStore.replace)))
        return Died, patches

    def test_a_clean_up_that_is_killed_after_any_step_is_finished_by_the_next(self):
        """The independent review's F4: the last proof of the owner went first, and `disable` stayed pending for good."""
        from contextlib import ExitStack

        base, cuts = self.directory, 0
        for verb in (("status", "--repair"), ("disable",)):
            for after in range(1, 40):
                with self.subTest(verb=verb[0], killed_after=after):
                    self.directory = base / f"{verb[0]}-{after}"
                    self.directory.mkdir(mode=0o700)
                    root, store = self.enabled()
                    pair = self.died(root, store, "the gate entry")
                    Died, patches = self.dying(after)
                    died = False
                    with ExitStack() as stack:
                        for item in patches:
                            stack.enter_context(item)
                        try:
                            self.run_cli(root, *verb)
                        except Died:
                            died = True
                    if died:
                        cuts += 1
                        code, evidence = self.run_cli(root, "status", "--repair")
                        if verb[0] == "status":  # A half-done stop is pending, and only the next stop may finish it.
                            self.assertEqual("confirmed_absent", evidence["repair"]["staging"], evidence["repair"])
                    code, evidence = self.run_cli(root, "disable")
                    self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
                    self.assert_nothing_of(root, store, pair)
                if not died:
                    break
        self.assertGreater(cuts, 10, "too few steps were cut")

    def test_a_gate_that_lost_its_image_is_only_taken_by_a_stop_and_only_with_our_token(self):
        root, store = self.enabled()
        cross = root.tenant_home / "cross"
        (cross / "gate-state").unlink()
        owner, real = cross / "gate-owner", (cross / "gate-owner").read_bytes()
        for other in (real.replace(b"\"token\":\"", b"\"token\":\"0")[:-1] + b"\n", real.replace(b"cross-", b"other-")):
            with self.subTest(owner=other):
                owner.write_bytes(other)
                code, evidence = self.run_cli(root, "disable")
                self.assertEqual("pending", evidence["state"])
                self.assertEqual(other, owner.read_bytes())
        owner.write_bytes(real)
        code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertFalse(owner.exists())

    def test_what_the_journal_cannot_decide_is_named_and_kept(self):
        """A key folder without its token, that nothing else names. Floati says which one, and removes none of it."""
        root, store = self.enabled()
        pairs = root.tenant_home / "cross" / "pairs"
        pairs.mkdir(mode=0o700, exist_ok=True)
        (root.tenant_home / "cross" / "staging").mkdir(mode=0o700, exist_ok=True)  # As after any pairing that began.
        half, empty = "a" * 32, "b" * 32
        for name in (half, empty):
            (pairs / name).mkdir(mode=0o700)
        (pairs / half / "cert.pem").write_text("made up", encoding="ascii")
        (pairs / half / "cert.pem").chmod(0o600)
        _, evidence = self.run_cli(root, "status", "--repair")
        # No pairing of this folder ever ended without a pair, so even the empty folder is not known to be Floati's.
        said = [f"Floati cannot tell whose this folder is, so it keeps it: {pairs / name}. If no pairing is running, remove "
                "that folder and run the same command again." for name in (half, empty)]
        self.assertEqual(("unknown", said), (evidence["repair"]["staging"], evidence["repair"]["remove_by_hand"]))
        code, evidence = self.run_cli(root, "disable")
        self.assertEqual(("pending", said), (evidence["state"], evidence["remove_by_hand"]))
        self.assertTrue((pairs / half / "cert.pem").exists() and (pairs / empty).exists())
        shutil.rmtree(pairs / half)
        self.assertEqual(said[1:], self.run_cli(root, "status", "--repair")[1]["repair"]["remove_by_hand"])
        self.assertTrue((pairs / empty).exists())
        (pairs / empty).rmdir()
        code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]))
        self.assertNotIn("remove_by_hand", evidence)

    def test_a_folder_without_a_token_that_still_holds_a_file_stays_also_after_a_dead_pairing(self):
        root, store = self.enabled()
        pair = self.died(root, store, "the key files")
        folder = root.tenant_home / "cross" / "pairs" / pair
        (folder / "token").unlink()
        store.replace(f"pair/{pair}", store.observe(f"pair/{pair}").value, None)
        self.assertEqual("unknown", self.run_cli(root, "status", "--repair")[1]["repair"]["staging"])
        self.assertEqual(["cert.pem", "key.pem"], sorted(os.listdir(folder)))

    def test_a_folder_that_lost_its_token_is_still_known_by_the_key_item_or_the_gate(self):
        base = self.directory
        for left in ("the key-store item", "the gate entry"):
            with self.subTest(left=left):
                self.directory = base / left.split()[1]
                self.directory.mkdir(mode=0o700)
                root, store = self.enabled()
                pair = self.died(root, store, "the gate entry")
                (root.tenant_home / "cross" / "pairs" / pair / "token").unlink()
                if left == "the gate entry":
                    seen = store.observe(f"pair/{pair}")
                    store.replace(f"pair/{pair}", seen.value, None)
                _, evidence = self.run_cli(root, "status", "--repair")
                self.assertEqual("confirmed_absent", evidence["repair"]["staging"])
                self.assert_nothing_of(root, store, pair)

    def test_empty_pair_removal_syncs_the_parent_before_reporting_absence(self):
        from floati.cross_pair_material import recover_dead_pairings
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        journal = self.journal(root, store)
        JournalOpenings(journal).open("S")
        cross = root.tenant_home / "cross"
        (cross / "staging").mkdir(mode=0o700, exist_ok=True)
        pairs = cross / "pairs"
        pairs.mkdir(mode=0o700, exist_ok=True)
        empty = pairs / ("e" * 32)
        empty.mkdir(mode=0o700)
        sync = os.fsync

        def fail_parent(fd):
            if os.path.samestat(os.fstat(fd), pairs.stat()):
                self.assertFalse(empty.exists())
                raise OSError("parent not synced")
            sync(fd)

        with patch("os.fsync", side_effect=fail_parent):
            self.assertEqual("unknown", recover_dead_pairings(cross, store, journal))
            self.assertFalse(empty.exists())
            self.assertEqual("unknown", recover_dead_pairings(cross, store, journal))
        self.assertEqual("confirmed_absent", recover_dead_pairings(cross, store, journal))

    def test_an_empty_folder_beside_a_live_pair_or_with_a_key_is_never_taken(self):
        root, store = self.enabled()
        dead = self.died(root, store, "the gate entry")
        self.run_cli(root, "status", "--repair")
        live = self.died(root, store, "the gate entry", label="another")
        self.finishes()
        folder = root.tenant_home / "cross" / "pairs" / live
        kept = {path.name: path.read_bytes() for path in folder.iterdir()}
        for path in list(folder.iterdir()):
            path.unlink()
        self.run_cli(root, "status", "--repair")
        self.assertTrue(folder.is_dir(), "the folder of a recorded pair was taken for a dead one's")
        from floati.cross_pair_material import kept_folders

        records = self.last[0].read_committed(require_settled=True).records
        self.assertEqual([], kept_folders(root.tenant_home / "cross", records), "a recorded pair's folder was named for removal")
        self.assertEqual(3, len(kept))
        self.assertNotEqual(dead, live)

    def test_an_uncertain_journal_removes_nothing(self):
        from floati.cross_keystore import Observation, ReadOutcome
        from floati.cross_pair_material import recover_dead_pairings

        root, store = self.enabled()
        pair_id = self.died(root, store, "the gate entry")
        journal, cross = self.last[0], root.tenant_home / "cross"
        observe = store.observe
        for outcome in (ReadOutcome.LOCKED, ReadOutcome.UNREACHABLE, ReadOutcome.UNKNOWN):
            # Without its anchor the journal cannot be settled, so nothing in it proves that a pairing died.
            with self.subTest(store=outcome.value), patch.object(
                    store, "observe", lambda slot: Observation(outcome) if slot == "anchor" else observe(slot)):
                self.assertEqual("unknown", recover_dead_pairings(cross, store, journal))
        self.assert_whole(root, store, pair_id)
        self.assertEqual("confirmed_absent", recover_dead_pairings(cross, store, journal))
        self.assert_nothing_of(root, store, pair_id)

    def run_cli(self, root, *arguments):
        from floati import cross_optin

        out = StringIO()
        with patch.object(cross_optin, "open_backend", side_effect=self.installed),\
                patch.object(cross_optin, "repair_store", return_value={}), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(["cross", *arguments, "--root", str(root.tenant_home)])
        return code, json.loads(out.getvalue())["evidence"]

    def assert_nothing_of(self, root, store, pair_id):
        cross = root.tenant_home / "cross"
        self.assertIsNone(store.observe(f"pair/{pair_id}").value)
        self.assertFalse((cross / "pairs" / pair_id).exists())
        self.assertEqual([], os.listdir(cross / "staging"))
        gate = cross / "gate-state"
        self.assertFalse(gate.exists() and pair_id.encode("ascii") in gate.read_bytes())

    def test_disable_repair_and_the_next_pairing_each_finish_a_pair_that_was_never_recorded(self):
        base = self.directory
        for after in self.CUTS:
            for by in ("disable", "repair", "the next pairing"):
                with self.subTest(died_after=after, cleared_by=by):
                    self.directory = base / f"{self.CUTS.index(after)}-{by.split()[-1]}"
                    self.directory.mkdir(mode=0o700)
                    root, store = self.enabled()
                    pair_id = self.died(root, store, after)
                    if by == "disable":
                        code, evidence = self.run_cli(root, "disable")
                        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
                    elif by == "repair":
                        code, evidence = self.run_cli(root, "status", "--repair")
                        self.assertEqual((0, "confirmed_absent"), (code, evidence["repair"]["staging"]), evidence)
                    else:
                        from floati.cross_pair_storage import AttendedBackend

                        material = self.material(root, store)
                        backend = AttendedBackend(self.journal(root, store, material), material)
                        with backend.exclusive():
                            opening = backend.open("S")
                            backend.stage(opening)
                            self.assertEqual([opening.token], os.listdir(root.tenant_home / "cross" / "staging"))
                            self.assertEqual("absent", backend.finish(opening).state)
                    self.assert_nothing_of(root, store, pair_id)

    def test_a_pair_item_that_no_dead_pairing_owns_is_kept_and_disable_waits(self):
        from floati.cross_keystore import WriteOutcome

        root, store = self.enabled()
        pair_id = self.died(root, store, "the key-store item")
        stranger = "e" * 32
        item = json.loads(store.observe(f"pair/{pair_id}").value)
        item["token"] = json.loads(json.dumps(item["token"]))[::-1] if item["token"] != item["token"][::-1] else item["kek"][:22]
        foreign = json.dumps(item, sort_keys=True, separators=(",", ":")).encode("ascii")
        self.assertIs(WriteOutcome.APPLIED, store.replace(f"pair/{stranger}", None, foreign))
        self.assertEqual(35, self.run_cli(root, "disable")[0])
        self.assertEqual(foreign, store.observe(f"pair/{stranger}").value)
        self.assertIs(WriteOutcome.APPLIED, store.replace(f"pair/{stranger}", foreign, None))
        self.assertEqual(0, self.run_cli(root, "disable")[0])
        self.assert_nothing_of(root, store, pair_id)

    def test_the_real_generator_makes_the_fixed_profile_leaf_in_private_token_staging(self):
        root, store = self.enabled()
        material = self.material(root, store)
        opening = _Opening("a" * 32)
        leaf = material.stage(opening)
        staging = root.tenant_home / "cross" / "staging" / opening.token
        self.assertEqual(staging / "cert.pem", leaf.certificate)
        self.assertEqual(staging / "key.pem", leaf.key)
        self.assertEqual(0o700, stat.S_IMODE(staging.stat().st_mode))
        self.assertEqual(["cert.pem", "key.pem", "token"], sorted(os.listdir(staging)))
        for name in ("cert.pem", "key.pem", "token"):
            self.assertEqual(0o600, stat.S_IMODE((staging / name).stat().st_mode), name)
        self.assertEqual(ssl.PEM_cert_to_DER_cert(leaf.certificate.read_text()), leaf.der)
        profile = leaf_profile(leaf.der)
        self.assertEqual("id-ecPublicKey", profile["algorithm"])
        self.assertEqual((0x06, "prime256v1"), profile["curve"], "the key is not a named-curve P-256 key")
        self.assertEqual({
            "basicConstraints": (True, b"\x30\x00"),
            "keyUsage": (True, b"\x03\x02\x07\x80"),
            "extKeyUsage": (False, bytes.fromhex("3014") + bytes.fromhex("06082b06010505070301")
                            + bytes.fromhex("06082b06010505070302")),
        }, {key: value for key, value in profile["extensions"].items() if key != "subjectKeyIdentifier"})
        critical, identifier = profile["extensions"]["subjectKeyIdentifier"]
        self.assertFalse(critical)
        self.assertEqual(0x04, identifier[0])
        # The key is encrypted PKCS#8 (PBES2), proven by parsing, and opens only with the staged passphrase. The format
        # matters: traditional PEM encryption (Proc-Type headers) derives its key with one MD5 round, PBES2 with PBKDF2,
        # and the passphrase assertions below pass for either.
        self.assertEqual(_PBES2, _encrypted_key_algorithm(leaf.key.read_text()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_cert_chain(str(leaf.certificate), str(leaf.key), password=leaf.password)
        with self.assertRaises(ssl.SSLError):
            context.load_cert_chain(str(leaf.certificate), str(leaf.key), password=b"not the passphrase")
        self.assertEqual(opening.token, (staging / "token").read_text())

    def test_the_generator_spawn_is_absolute_scrubbed_and_keeps_the_passphrase_on_stdin(self):
        from floati import cross_pair_material

        root, store = self.enabled()
        hostile = self.directory / "hostile.cnf"
        hostile.write_text("[req]\nprompt=no\ndistinguished_name=dn\n[dn]\nCN=hostile\n"
                           "[floati_leaf]\nbasicConstraints=critical,CA:TRUE\n", encoding="ascii")
        spawned = []
        real = subprocess.run

        def recording(argv, **kwargs):
            spawned.append((list(argv), dict(kwargs)))
            return real(argv, **kwargs)

        steering = {"OPENSSL_CONF": str(hostile), "OPENSSL_ENGINES": str(self.directory),
                    "OPENSSL_MODULES": str(self.directory), "SSL_CERT_FILE": str(hostile)}
        with patch.dict(os.environ, steering), patch.object(cross_pair_material.subprocess, "run", recording):
            leaf = self.material(root, store).stage(_Opening("d" * 32))
        (argv, kwargs), = spawned
        staging = root.tenant_home / "cross" / "staging" / ("d" * 32)
        self.assertTrue(Path(argv[0]).is_absolute())
        self.assertIn(argv[0], cross_pair_material.OPENSSL_CANDIDATES)
        self.assertEqual([
            "req", "-x509", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-pkeyopt", "ec_param_enc:named_curve", "-config", str(staging / "leaf.cnf"),
            "-extensions", "floati_leaf", "-subj", "/CN=floati", "-days", "3650",
            "-keyout", str(staging / "key.pem"), "-out", str(staging / "cert.pem"), "-passout", "stdin",
        ], argv[1:])
        environment = kwargs["env"]
        self.assertFalse({key for key in environment if key.startswith(("OPENSSL", "SSL_"))})
        self.assertEqual({"PATH", "LC_ALL"}, set(environment))
        secret = leaf.password.decode("ascii")
        self.assertNotIn(secret, " ".join(argv))
        self.assertNotIn(secret, " ".join(environment.values()))
        self.assertEqual(leaf.password + b"\n", kwargs["input"])
        # The private fixed config, not the steering one, made this leaf.
        self.assertEqual((True, b"\x30\x00"), leaf_profile(leaf.der)["extensions"]["basicConstraints"])
        self.assertFalse((staging / "leaf.cnf").exists(), "the private config outlived the generation")

    def test_an_untrusted_or_missing_generator_refuses_before_any_spawn_or_staging(self):
        from floati import cross_pair_material

        root, store = self.enabled()
        planted = self.directory / "openssl"
        shutil.copyfile(shutil.which("openssl") or "/usr/bin/openssl", planted)
        planted.chmod(0o755)
        for candidates in ((str(planted),), (str(self.directory / "absent"),), ()):
            with self.subTest(candidates=candidates),\
                    patch.object(cross_pair_material, "OPENSSL_CANDIDATES", candidates),\
                    patch.object(cross_pair_material.subprocess, "run",
                                 side_effect=AssertionError("an untrusted generator was spawned")):
                with self.assertRaises(ProtocolRefusal) as refused:
                    self.material(root, store).stage(_Opening("e" * 32))
                self.assertEqual("cross_pairing_material_unknown", refused.exception.code)
                self.assertFalse((root.tenant_home / "cross" / "staging" / ("e" * 32)).exists())

    def test_a_leaf_outside_the_fixed_profile_refuses_and_leaves_no_staging(self):
        from floati import cross_pair_material

        root, store = self.enabled()
        real = cross_pair_material.leaf_argv
        variants = {
            # argv[9] is the design's ec_param_enc:named_curve.
            "explicit curve parameters": lambda *a: real(*a)[:9] + ["ec_param_enc:explicit"] + real(*a)[10:],
            "a CA leaf": lambda *a: real(*a),
        }
        configs = {"explicit curve parameters": cross_pair_material.LEAF_CONFIG,
                   "a CA leaf": cross_pair_material.LEAF_CONFIG.replace("CA:FALSE", "CA:TRUE")}
        for name, argv in variants.items():
            with self.subTest(leaf=name), patch.object(cross_pair_material, "leaf_argv", argv),\
                    patch.object(cross_pair_material, "LEAF_CONFIG", configs[name]):
                with self.assertRaises(ProtocolRefusal) as refused:
                    self.material(root, store).stage(_Opening("f" * 32))
                self.assertEqual("cross_pairing_material_unknown", refused.exception.code)
                self.assertFalse((root.tenant_home / "cross" / "staging" / ("f" * 32)).exists())

    def test_the_producer_and_reader_round_trip_and_refuse_changed_material(self):
        from floati.cross_gate import GateImage, GateOwner, replace_gate
        from floati.cross_lan_tls import TlsIdentity
        from floati.cross_pair_installed import PairMaterial as Disposal
        from floati.cross_pair_storage import JournalOpenings, PairBinding, PairEffects, PairFiles, PairGate

        root, store = self.enabled()
        material = self.material(root, store)
        journal = self.journal(root, store, material)
        opening = JournalOpenings(journal).open("S")
        leaf = material.stage(opening)
        pair_id = "9" * 32
        record = activation(opening, pair_id, leaf.der)
        owner = GateOwner(journal.read_committed().journal_id, opening.enable_id, opening.enable_generation,
                          opening.token, pair_id)
        binding = PairBinding.from_record(owner, record)
        # The journal publishes only after the producer prepared, and its proof is the reader's.
        result = journal.activate_pair(opening.capability(), record, prepare=lambda body: PairEffects(
            PairGate(journal.storage), material).prepare(binding, leaf.der, b"\x07" * 32))
        self.assertEqual("committed", result.status)
        pairs = root.tenant_home / "cross" / "pairs" / pair_id
        self.assertEqual(["cert.pem", "key.pem", "token"], sorted(os.listdir(pairs)))
        self.assertFalse((root.tenant_home / "cross" / "staging" / opening.token).exists())
        self.assertEqual(b"\x07" * 32, material.read_item(owner).gate_root)
        self.assertEqual(binding, material.read_item(owner).binding)
        digest = hashlib.sha256(leaf.der).hexdigest()
        self.assertEqual(PairFiles(owner, digest, digest), material.read_files(owner))
        self.assertIs(True, material.prove(record, phase="traffic"))
        gate_root, identity = material.material(owner, record)
        self.assertEqual(b"\x07" * 32, gate_root)
        self.assertIsInstance(identity, TlsIdentity)
        self.assertEqual((leaf.der, bytes.fromhex(record["peer_der"])), (identity.local_der, identity.peer_der))
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(str(identity.cert), str(identity.key),
                                                                password=identity.password)
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "present"),
                         Disposal(root, store, journal).observe(pair_id))
        # The item names exactly the design's fields plus the binding the journal checks (IR-4).
        item = json.loads(store.observe(f"pair/{pair_id}").value)
        self.assertEqual({"v", "token", "kek", "G", "activation", "local_der"}, set(item))
        self.assertNotIn(leaf.password.decode("ascii"), (pairs / "key.pem").read_text())

        # Changed material: another key, another item token, a missing gate entry.
        original = (pairs / "key.pem").read_bytes()
        (pairs / "key.pem").write_bytes(original.replace(b"A", b"B", 1))
        self.assertIsNone(material.read_files(owner))
        self.assertIs(False, material.prove(record, phase="traffic"))
        with self.assertRaises(ProtocolRefusal):
            material.material(owner, record)
        (pairs / "key.pem").write_bytes(original)
        value = store.observe(f"pair/{pair_id}").value
        store.replace(f"pair/{pair_id}", value, value.replace(item["token"].encode(), b"A" * len(item["token"])))
        self.assertIsNone(material.read_item(owner))
        self.assertIs(False, material.prove(record, phase="traffic"))
        store.replace(f"pair/{pair_id}", store.observe(f"pair/{pair_id}").value, value)
        image = GateImage.decode(journal.storage.read("gate-state"))
        replace_gate(journal.storage, image, image.retire(pair_id))
        self.assertIs(False, material.prove(record, phase="traffic"))
        self.assertEqual("confirmed_absent", material.discard(owner))
        self.assertFalse(pairs.exists())
        self.assertIsNone(store.observe(f"pair/{pair_id}").value)

    def test_discarding_a_staged_leaf_removes_only_its_token_directory(self):
        root, store = self.enabled()
        material = self.material(root, store)
        mine, other = _Opening("1" * 32), _Opening("2" * 32)
        material.stage(mine)
        material.stage(other)
        self.assertEqual("confirmed_absent", material.discard_staged(mine))
        staging = root.tenant_home / "cross" / "staging"
        self.assertEqual(["2" * 32], sorted(os.listdir(staging)))
        (staging / ("2" * 32) / "nested").mkdir()
        self.assertEqual("unknown", material.discard_staged(other))
        self.assertTrue((staging / ("2" * 32) / "cert.pem").exists(), "discard removed an unattributable staging")

    def test_a_second_ceremony_on_this_machine_is_busy(self):
        root, store = self.enabled()
        with self.material(root, store).exclusive():
            with self.assertRaises(ProtocolRefusal) as busy:
                with self.material(root, store).exclusive():
                    self.fail("two ceremonies held the exclusion at once")
        self.assertEqual("cross_pairing_busy", busy.exception.code)
        self.assertEqual("Another pairing is already running on this machine. Only one runs at a time.",
                         busy.exception.detail)
        with self.material(root, store).exclusive():
            pass

    def test_the_installed_peer_reads_the_installed_material(self):
        from floati import cross_optin
        from floati.cross_pair_material import InstalledPairMaterial

        root, store = self.enabled()
        with patch.object(cross_optin, "open_backend", side_effect=self.installed),\
                patch.object(cross_optin, "_installed_destination", return_value=self.install):
            services = cross_optin._installed_services()
        self.assertIsInstance(services.material, InstalledPairMaterial)
        self.assertIs(services.journal, services.material.journal)


if __name__ == "__main__":
    unittest.main()
