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
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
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


def activation(opening, pair_id, local_der, peer_der=b"peer leaf"):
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
        transport={"name": "ssh", "mode": "relay"},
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

    def journal(self, root, store, material=None):
        from floati import cross_optin

        _, effects = self.installed()
        _, enable_inventory = cross_optin._journal(root, store, effects, approve=lambda *_: False)
        journal = CrossJournal.for_root(
            root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
            enable_inventory=enable_inventory, enable_approval=lambda *_: False,
            prove_pair_material=(lambda record, *, phase: material.prove(record, phase=phase)) if material else None)
        if material is not None:
            material.journal = journal
        return journal

    def material(self, root, store):
        from floati.cross_pair_material import InstalledPairMaterial

        return InstalledPairMaterial(root, store)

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
