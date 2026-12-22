"""The installed producer and reader of one root's pair material (design §3.1.1, §3.2.1, §3.2.2).

A ceremony stages its pair's material under `cross/staging/<token>/` (0700): an encrypted
PKCS#8 P-256 key and a self-signed leaf from the platform `openssl`, and a token file. The KEK
stays in memory until the store item `pair/<pair_id>` holds it. Activation promotes the staging
directory to `cross/pairs/<pair_id>/`. The reader gives the journal its proof and the transport
its identity. Everything here is reached only after `open_backend` admitted the store.
"""
from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import ssl
import stat
import subprocess

from .cross_journal import CHECKPOINT, CrossJournal, parse_checkpoint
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


def leaf_argv(openssl, config, staging):
    """Design §3.2.1, exactly. The passphrase arrives on stdin."""
    return [openssl, "req", "-x509", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-pkeyopt", "ec_param_enc:named_curve", "-config", str(config), "-extensions", "floati_leaf",
            "-subj", "/CN=floati", "-days", "3650", "-keyout", str(staging / "key.pem"),
            "-out", str(staging / "cert.pem"), "-passout", "stdin"]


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
            yield
        finally:
            os.close(descriptor)

    def stage(self, opening):
        """Generate this pair's key and leaf with the platform `openssl` in token-owned staging."""
        openssl = next((path for path in OPENSSL_CANDIDATES if _trusted_helper(Path(path))), None)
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
            names = self._owned_names(directory)
        except FileNotFoundError:
            return "confirmed_absent"
        except OSError:
            return "unknown"
        if names is None:
            return "unknown"
        try:
            for name in names:
                (directory / name).unlink()
            directory.rmdir()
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
            journal_id = parse_checkpoint(self.journal.storage.read(CHECKPOINT))["journal_id"]
            PairEffects(PairGate(self.journal.storage), self).require_record(journal_id, record)
        except (ProtocolRefusal, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        return True
