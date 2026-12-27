"""The installed producer and reader of one root's pair material (design §3.1.1, §3.2.1, §3.2.2).

A ceremony stages its pair's material under `cross/staging/<token>/` (0700): an encrypted
PKCS#8 P-256 key and a self-signed leaf from the platform `openssl`, and a token file. The KEK
stays in memory until the store item `pair/<pair_id>` holds it. Activation promotes the staging
directory to `cross/pairs/<pair_id>/`. The reader gives the journal its proof and the transport
its identity. Everything here is reached only after `open_backend` admitted the store.
"""
from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import contextmanager, nullcontext
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import subprocess

from .copy import register
from .cross_gate import GateOwner
from .cross_journal import CrossJournal
from .cross_keystore import ReadOutcome, WriteOutcome, _trusted_helper
from .cross_lan_tls import TlsIdentity
from .cross_pair_installed import PAIRS, PairMaterial as _Disposal, pair_slot
from .cross_pair_storage import IndependentPairItem, PairBinding, PairEffects, PairFiles, PairGate, StagedLeaf
from .errors import ProtocolRefusal


OPENSSL_CANDIDATES = ("/usr/bin/openssl", "/bin/openssl")
LEAF_CONFIG = (
    "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=floati\n"
    "[floati_leaf]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
    "extendedKeyUsage=serverAuth,clientAuth\nsubjectKeyIdentifier=hash\n"
)
_ENVIRONMENT = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
_FILES = ("cert.pem", "key.pem", "token")
_ITEM = {"v", "token", "kek", "G", "activation", "local_der"}
_WIDTH = {"token": 16, "kek": 32, "G": 32, "activation": 32, "local_der": 32}
_STAGING = "staging"


def _unknown():
    return CrossJournal._pair_material_refusal()


def trusted_openssl():
    """The platform `openssl` a pair's leaf can be made with, or None."""
    return next((path for path in OPENSSL_CANDIDATES if _trusted_helper(Path(path))), None)


def leaf_argv(openssl, config, staging):
    """Design §3.2.1, exactly. The passphrase arrives on stdin."""
    return [openssl, "req", "-x509", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-pkeyopt", "ec_param_enc:named_curve", "-config", str(config), "-extensions", "floati_leaf",
            "-subj", "/CN=floati", "-days", "3650", "-keyout", str(staging / "key.pem"),
            "-out", str(staging / "cert.pem"), "-passout", "stdin"]


def recover_dead_pairings(cross, store, journal, *, held=False, locked_records=None):
    """Remove what a pairing that died left behind (design §3.2.1 recovery). Answers "confirmed_absent" or "unknown".

    Owned means named by a journaled opening that never became a pair: its staging directory, or a pair it had
    begun to make real, whose key-store item, key files or gate entry still carry that opening's token. Nothing
    records such a pair, so nothing else can ever remove its key. Anything without that token is not ours: it is
    kept and reported unknown.

    The order is the whole safety of it. A pairing holds the ceremony lock until its pair is recorded, so this takes
    that lock first (`held`: the caller has it) and only then reads the journal, settled. An earlier read could miss
    a pair that has just been recorded, and a pending one would hide a row that is written but not settled: either
    would make a valid key look dead. `locked_records` is for `disable`, which reads them under the exclusive
    journal lock that recording a pair needs too, and still holds it, and for `status --repair` after a complete stop
    (`CrossJournal.read_off`): that stop closed every opening in them, so none can still become a pair, and a pairing
    of a later enable carries a token that they do not name.
    """
    staging = cross / _STAGING
    try:
        descriptor = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return "confirmed_absent"  # No pairing ever started here.
    except OSError:
        return "unknown"
    try:
        if not held:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        records = locked_records
        if records is None:
            view = journal.read_committed(require_settled=True)
            if view.pending or view.state != "published":
                return "unknown"
            records = view.records
        openings = {row["ceremony_token"]: row for row in records if row["kind"] == "cross_ceremony_opened"}
        recorded = [row for row in records if row["kind"] in ("cross_pair_active", "cross_pair_revoked")]
        for row in recorded:
            openings.pop(row.get("ceremony_token"), None)
        for token in sorted(set(openings) & set(os.listdir(staging))):
            names = InstalledPairMaterial._owned_names(staging / token)
            if names is None or not set(names) <= {*_FILES, "leaf.cnf"}:
                return "unknown"
            for name in names:
                (staging / token / name).unlink()
            (staging / token).rmdir()
        os.fsync(descriptor)
        return _recover_unrecorded(cross, store, journal, openings, {row["pair_id"] for row in recorded},
                                   locked_records is not None)
    except (OSError, ValueError, TypeError, KeyError, ProtocolRefusal):
        return "unknown"
    finally:
        os.close(descriptor)


def _recover_unrecorded(cross, store, journal, openings, recorded, locked):
    pairs, gate = cross / PAIRS, journal.storage.read("gate-state")
    entries = json.loads(gate)["entries"] if gate is not None else {}
    found = {slot[len("pair/"):] for slot in store.kept_slots() if slot.startswith("pair/")}
    found |= {name for name in (os.listdir(pairs) if pairs.is_dir() else ()) if re.fullmatch("[0-9a-f]{32}", name)}
    found |= {key.split("/", 1)[0] for key in entries}
    disposal = None
    for pair_id in sorted(found - recorded):
        tokens = {entry["ceremony_token"] for key, entry in entries.items() if key.split("/", 1)[0] == pair_id}
        seen = store.observe(pair_slot(pair_id))
        if seen.outcome is ReadOutcome.PRESENT:
            tokens.add(decode_item(seen.value)["token"].hex())
        elif seen.outcome is not ReadOutcome.CONFIRMED_ABSENT:
            return "unknown"
        folder = pairs / pair_id
        if folder.exists():
            try:
                tokens.add((folder / "token").read_text(encoding="ascii"))
            except FileNotFoundError:
                if not tokens and not openings:
                    return "unknown"  # `kept_folders` names it for a person.
                if not tokens:
                    # What a clean-up that was killed at its last step leaves. No key item and no gate entry names this folder,
                    # and some pairing here ended without a pair. That this was its folder is likely and not proven, and with
                    # nothing in it nothing can be lost. The caller holds the ceremony lock, so no pairing is running. A folder
                    # with a file in it refuses here, and stays unknown.
                    folder.rmdir()
                    continue
        if len(tokens) != 1 or not tokens <= set(openings):
            return "unknown"
        opening = openings[tokens.pop()]
        if gate is not None:
            owner = GateOwner(json.loads(gate)["journal_id"], opening["enable_id"], opening["enable_generation"],
                              opening["ceremony_token"], pair_id)
            with nullcontext() if locked else journal._lock(exclusive=True):
                PairGate(journal.storage).collect(owner, abandoned=True, activated=False)
        disposal = disposal or _Disposal(journal_root(cross), store, journal)
        parts = disposal.dispose(pair_id, gate=False)
        if (parts["store_item"], parts["files"]) != ("confirmed_absent",) * 2:
            return "unknown"
    if openings and pairs.is_dir():
        # A retry after a failed sync can already see the empty folder gone.
        InstalledPairMaterial._sync_directory(pairs)
    return "confirmed_absent"


# DRAFT-OPUS 2026-12-22
KEPT_FOLDER = register(
    "cross.recovery.kept_folder",
    "Floati cannot tell whose this folder is, so it keeps it: {folder}. If no pairing is running, remove that folder and run "
    "the same command again.", "cross status --repair and cross disable, a key folder that nothing names")


def kept_folders(cross, records):
    """What to say of each key folder that no recorded pair owns and that has lost its token. Read only."""
    pairs = cross / PAIRS
    recorded = {row["pair_id"] for row in records if row["kind"] in ("cross_pair_active", "cross_pair_revoked")}
    try:
        names = sorted(name for name in os.listdir(pairs) if re.fullmatch("[0-9a-f]{32}", name))
    except OSError:
        return []
    return [KEPT_FOLDER.format(folder=pairs / name) for name in names
            if name not in recorded and not (pairs / name / "token").exists()]


def journal_root(cross):
    from .root import FloatiRoot

    return FloatiRoot.open_direct_home(cross.parent)


# -- the fixed leaf profile ---------------------------------------------------

_EC_PUBLIC_KEY = bytes.fromhex("2a8648ce3d0201")
_PRIME256V1 = bytes.fromhex("2a8648ce3d030107")
_EXTENSIONS = {
    bytes.fromhex("551d13"): (True, b"\x30\x00"),  # basicConstraints CA:FALSE
    bytes.fromhex("551d0f"): (True, b"\x03\x02\x07\x80"),  # keyUsage digitalSignature
    bytes.fromhex("551d25"): (False, bytes.fromhex("301406082b0601050507030106082b06010505070302")),
}
_SUBJECT_KEY_IDENTIFIER = bytes.fromhex("551d0e")


def _tlv(data, offset):
    if offset + 2 > len(data):
        raise ValueError("truncated DER")
    tag, length, start = data[offset], data[offset + 1], offset + 2
    if length & 0x80:
        count = length & 0x7F
        if not 1 <= count <= 3:
            raise ValueError("unsupported DER length")
        length, start = int.from_bytes(data[start:start + count], "big"), start + count
    if start + length > len(data):
        raise ValueError("truncated DER")
    return tag, data[start:start + length], start + length


def _items(value):
    offset, items = 0, []
    while offset < len(value):
        tag, inner, offset = _tlv(value, offset)
        items.append((tag, inner))
    return items


def check_leaf_profile(der):
    """Refuse a leaf that is not §3.2.1's: a named-curve P-256 key and exactly the floati_leaf extensions."""
    try:
        (tag, certificate), = _items(der)
        tbs_tag, tbs = _items(certificate)[0]
        fields = [item for item in _items(tbs) if item[0] != 0xA0]
        spki_tag, spki = fields[5]
        algorithm = _items(_items(spki)[0][1])
        extensions = dict(_items(tbs))[0xA3]
        seen = {}
        for _, extension in _items(_items(extensions)[0][1]):
            parts = _items(extension)
            critical = len(parts) == 3 and parts[1] == (0x01, b"\xff")
            if len(parts) not in (2, 3) or parts[0][0] != 0x06 or parts[-1][0] != 0x04 or parts[0][1] in seen:
                raise ValueError("malformed extension")
            seen[parts[0][1]] = (critical, parts[-1][1])
    except (ValueError, KeyError, IndexError, TypeError):
        raise _unknown() from None
    identifier = seen.pop(_SUBJECT_KEY_IDENTIFIER, None)
    if (tag != 0x30 or tbs_tag != 0x30 or spki_tag != 0x30
            or algorithm != [(0x06, _EC_PUBLIC_KEY), (0x06, _PRIME256V1)] or seen != _EXTENSIONS
            or identifier is None or identifier[0] or identifier[1][:1] != b"\x04"):
        raise _unknown()


# -- the store item ----------------------------------------------------------

def _b64(value):
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unb64(text, width):
    if not isinstance(text, str):
        raise ValueError("not text")
    value = urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if len(value) != width or _b64(value) != text:
        raise ValueError("not a fixed-length base64url field")
    return value


def encode_item(token, kek, gate_root, binding):
    """`{kek, G, token}` (§3.2.2) and the binding the journal checks (IR-4), fixed-length base64url."""
    fields = {"token": bytes.fromhex(token), "kek": kek, "G": gate_root,
              "activation": bytes.fromhex(binding.activation_sha256),
              "local_der": bytes.fromhex(binding.local_der_sha256)}
    body = {key: _b64(value) for key, value in fields.items()}
    body["v"] = 1
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")


def decode_item(value):
    body = json.loads(value)
    if (not isinstance(body, dict) or set(body) != _ITEM or body["v"] != 1 or type(body["v"]) is not int
            or json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii") != value):
        raise ValueError("not a pair item")
    return {key: _unb64(body[key], width) for key, width in _WIDTH.items()}


class InstalledPairMaterial:
    """Resources for `AttendedBackend` and `PairMaterial` for `PairEffects`, plus the traffic reader.

    `journal` is bound by the caller once the root journal is open.
    """

    def __init__(self, root, store, journal=None):
        self.root, self.store, self.journal = root, store, journal
        self.cross = root.tenant_home / "cross"
        self.staging = self.cross / _STAGING
        self.ceremony_lock = None
        self.pairs = self.cross / PAIRS
        self._keks = {}

    # -- the ceremony's resources --------------------------------------------

    def _private_directory(self, path):
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise _unknown()
        return path

    @contextmanager
    def exclusive(self):
        """One ceremony at a time, held on the private staging directory."""
        descriptor = os.open(self._private_directory(self.staging), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProtocolRefusal(
                    "cross_pairing_busy", "Another pairing is already running on this machine. Only one runs at a time.",
                    "Finish or stop that one. It ends by itself within 10 minutes.") from None
            self.ceremony_lock = descriptor
            yield
        finally:
            self.ceremony_lock = None
            os.close(descriptor)

    def stage(self, opening):
        """Generate this pair's key and leaf with the platform `openssl` in token-owned staging."""
        if self.journal is not None and self.ceremony_lock is not None:
            # Recovery runs on every start, under the lock. What it cannot attribute never blocks this pairing.
            # This opening's own token owns nothing yet: its staging is made below.
            recover_dead_pairings(self.cross, self.store, self.journal, held=True)
        openssl = trusted_openssl()
        if openssl is None:
            raise _unknown()
        staging = self._private_directory(self.staging) / opening.token
        try:
            staging.mkdir(mode=0o700)  # O_EXCL: a token's staging is never shared or reused.
        except OSError:
            raise _unknown() from None
        try:
            kek = secrets.token_bytes(32)
            passphrase = _b64(kek).encode("ascii")
            config = staging / "leaf.cnf"
            self._write(config, LEAF_CONFIG.encode("ascii"))
            try:
                result = subprocess.run(leaf_argv(openssl, config, staging), input=passphrase + b"\n",
                                        env=dict(_ENVIRONMENT), capture_output=True, timeout=60, check=False,
                                        cwd=str(staging))
            finally:
                config.unlink()
            if result.returncode != 0:
                raise _unknown()
            for name in ("cert.pem", "key.pem"):
                (staging / name).chmod(0o600)
            self._write(staging / "token", opening.token.encode("ascii"))
            der = ssl.PEM_cert_to_DER_cert((staging / "cert.pem").read_text(encoding="ascii"))
            check_leaf_profile(der)
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(
                str(staging / "cert.pem"), str(staging / "key.pem"), password=passphrase)
        except (OSError, ValueError, ssl.SSLError, subprocess.SubprocessError, ProtocolRefusal):
            self._remove(staging)
            raise _unknown() from None
        self._keks[opening.token] = kek
        return StagedLeaf(der, staging / "cert.pem", staging / "key.pem", password=passphrase)

    @staticmethod
    def _write(path, payload):
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(descriptor)

    @staticmethod
    def _owned_names(directory):
        """The entries of an owned private directory of owned regular files, or None."""
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            return None
        names = []
        with os.scandir(directory) as entries:
            for entry in entries:
                metadata = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_nlink != 1:
                    return None
                names.append(entry.name)
        return names

    def _remove(self, directory):
        try:
            try:
                names = self._owned_names(directory)
            except FileNotFoundError:
                pass  # A previous removal may still need its parent synced.
            else:
                if names is None:
                    return "unknown"
                for name in names:
                    (directory / name).unlink()
                directory.rmdir()
            self._sync_directory(self.staging)
        except OSError:
            return "unknown"
        return "confirmed_absent"

    def discard_staged(self, opening):
        self._keks.pop(opening.token, None)
        return self._remove(self.staging / opening.token)

    # -- PairMaterial: the producer ---------------------------------------------

    def _staged(self, token):
        staging = self.staging / token
        if self._owned_names(staging) is None or sorted(os.listdir(staging)) != sorted(_FILES):
            raise _unknown()
        return staging

    def sync_staging(self, owner, local_der):
        staging = self._staged(owner.ceremony_token)
        der = ssl.PEM_cert_to_DER_cert((staging / "cert.pem").read_text(encoding="ascii"))
        if der != local_der or (staging / "token").read_bytes() != owner.ceremony_token.encode("ascii"):
            raise _unknown()
        for name in _FILES:
            descriptor = os.open(staging / name, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        self._sync_directory(staging)

    def create_item(self, item):
        binding = item.binding
        kek = self._keks.get(binding.owner.ceremony_token)
        if kek is None or type(item.gate_root) is not bytes or len(item.gate_root) != 32:
            raise _unknown()
        value = encode_item(binding.owner.ceremony_token, kek, item.gate_root, binding)
        slot = pair_slot(binding.owner.pair_id)
        if self.store.replace(slot, None, value) is not WriteOutcome.APPLIED:
            raise _unknown()
        seen = self.store.observe(slot)
        if seen.outcome is not ReadOutcome.PRESENT or seen.value != value:
            raise _unknown()

    def promote(self, owner):
        staging = self._staged(owner.ceremony_token)
        pairs = self._private_directory(self.pairs)
        os.rename(staging, pairs / owner.pair_id)
        self._sync_directory(self.staging)
        self._sync_directory(pairs)
        self._keks.pop(owner.ceremony_token, None)

    @staticmethod
    def _sync_directory(path):
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    # -- PairMaterial: the reader -------------------------------------------------

    def _item(self, owner):
        seen = self.store.observe(pair_slot(owner.pair_id))
        if seen.outcome is not ReadOutcome.PRESENT or not isinstance(seen.value, bytes):
            return None
        try:
            fields = decode_item(seen.value)
        except (ValueError, TypeError):
            return None
        if fields["token"].hex() != owner.ceremony_token:
            return None
        return fields

    def read_item(self, owner):
        fields = self._item(owner)
        if fields is None:
            return None
        binding = PairBinding(owner, fields["activation"].hex(), fields["local_der"].hex())
        return IndependentPairItem(binding, fields["G"])

    def _files(self, owner, fields):
        directory = self.pairs / owner.pair_id
        if self._owned_names(directory) is None or sorted(os.listdir(directory)) != sorted(_FILES):
            return None
        if (directory / "token").read_bytes() != owner.ceremony_token.encode("ascii"):
            return None
        der = ssl.PEM_cert_to_DER_cert((directory / "cert.pem").read_text(encoding="ascii"))
        # The key opens with this item's KEK and belongs to this leaf, or nothing is proved.
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(
            str(directory / "cert.pem"), str(directory / "key.pem"), password=_b64(fields["kek"]).encode("ascii"))
        return directory, der

    def read_files(self, owner):
        try:
            fields = self._item(owner)
            found = None if fields is None else self._files(owner, fields)
        except (OSError, ValueError, ssl.SSLError):
            return None
        if found is None:
            return None
        digest = sha256(found[1]).hexdigest()
        return PairFiles(owner, digest, digest)

    def discard(self, owner):
        """Dispose of an abandoned activation's item and files. Its gate entries are the gate's."""
        parts = _Disposal(self.root, self.store, self.journal).dispose(owner.pair_id, gate=False)
        return "confirmed_absent" if (parts["store_item"], parts["files"]) == ("confirmed_absent",) * 2 else "unknown"

    # -- the traffic reader ----------------------------------------------------------

    def material(self, owner, activation):
        """The pair's gate root and TLS identity, only when the item and files bind this activation."""
        try:
            fields = self._item(owner)
            found = None if fields is None else self._files(owner, fields)
            binding = PairBinding.from_record(owner, activation)
        except (OSError, ValueError, ssl.SSLError, ProtocolRefusal):
            raise _unknown() from None
        if (found is None or binding.activation_sha256 != fields["activation"].hex()
                or binding.local_der_sha256 != fields["local_der"].hex()
                or sha256(found[1]).hexdigest() != binding.local_der_sha256):
            raise _unknown()
        directory, der = found
        return fields["G"], TlsIdentity(directory / "cert.pem", directory / "key.pem", der,
                                         bytes.fromhex(activation["peer_der"]),
                                         password=_b64(fields["kek"]).encode("ascii"))

    def prove(self, record, *, phase):
        """The journal's material proof: the item, the files and both gate entries bind this record."""
        try:
            PairEffects(PairGate(self.journal.storage), self).require_record(self.journal.pair_journal_id(), record)
        except (ProtocolRefusal, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        return True
