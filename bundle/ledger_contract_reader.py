"""Read and verify ledger cuts from the repository or an installed bundle."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath

from floati.errors import ProtocolRefusal
from floati.manifest import (
    LEDGER_READER_PATH, legacy_snapshot, legacy_snapshot_representatives,
)
from floati.storage_identity import INSTALL_METADATA_DIRECTORY

VERSION = re.compile(r"c7\.(0|[1-9][0-9]*)\Z")
SOURCE_PIN = "python-contract-slice-owner-neutral-v2"
SCHEMA_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class ContractRefusal(Exception):
    def __init__(self, code, detail, **evidence):
        super().__init__(detail)
        self.code, self.detail = code, detail
        self.evidence = evidence


def refuse(code, detail, **evidence):
    raise ContractRefusal("ledger_contract_" + code, detail, **evidence)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def ordinary(root, relative):
    path = PurePosixPath(relative)
    if (not relative or path.is_absolute() or path.as_posix() != relative
            or any(part in {".", ".."} for part in path.parts)):
        refuse("path_invalid", str(relative))
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            refuse("path_invalid", relative)
    if not current.is_file():
        refuse("path_invalid", relative)
    return current


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        refuse("document_invalid", f"{path.name}: {exc}")


def reviewed_notes(notes):
    """Validate explicit rulings separately from schema-loosening audits."""
    if (not isinstance(notes, list) or any(
        not isinstance(note, dict) or set(note) != {"row", "decision", "basis"}
        or any(not isinstance(value, str) or not value.strip() for value in note.values())
        for note in notes
    )):
        refuse("document_invalid", "ratification notes require row, decision and basis strings")
    return notes


def archive_schema_path(relative):
    """Recognize physical schema payloads that ship in historical or indexed cuts."""
    parts = PurePosixPath(relative).parts
    if (len(parts) < 4 or parts[0] != "bundle" or not VERSION.fullmatch(parts[1])
            or "/".join(parts) != relative or ".." in parts or not parts[-1].endswith(".json")):
        return None
    if parts[2] == "schemas":
        return parts[1], "snapshot"
    if (parts[2] == "blobs" and len(parts) == 4
            and SCHEMA_DIGEST.fullmatch(parts[3][:-5])):
        return parts[1], "blob"
    return None


def _installed_snapshots(root):
    metadata = root / INSTALL_METADATA_DIRECTORY
    if not metadata.exists() and not metadata.is_symlink():
        return None
    ordinary(root, f"{INSTALL_METADATA_DIRECTORY}/manifest.v0.json")
    from floati.deploy import _load_previous

    try:
        files, _ownership = _load_previous(root)
    except ProtocolRefusal as exc:
        refuse("bundle_invalid", exc.detail)
    if LEDGER_READER_PATH not in files:
        return None
    return files, legacy_snapshot_representatives(files), {}


def _archive_payload(root, relative, digest, snapshots):
    if snapshots is None:
        return ordinary(root, relative).read_bytes()
    files, representatives, payloads = snapshots
    coordinate = legacy_snapshot(relative)
    if coordinate is not None and relative not in files:
        version, name = coordinate
        representative = representatives.get((name, digest))
        if representative is None or representative[0] > version:
            refuse("path_invalid", relative)
        relative = representative[1]
    # A predecessor can reuse the same file many times within one verification.
    if relative not in payloads:
        payloads[relative] = ordinary(root, relative).read_bytes()
    return payloads[relative]


def read_cut_schema(root, document, name, *, stage=None):
    """Read exact pinned schema bytes while retaining the logical schema name."""
    return _read_cut_schema(root, document, name, stage, _installed_snapshots(root))


def _read_cut_schema(root, document, name, stage, snapshots):
    version = document["version"]
    digest = document["members"]["schemas"][name]
    if not isinstance(digest, str) or SCHEMA_DIGEST.fullmatch(digest) is None:
        refuse("bundle_invalid", name)
    indexed = document["format_version"] == 2
    if indexed:
        row = document["schema_index"].get(name)
        if (not isinstance(row, dict) or set(row) != {"kind", "sha256", "storage"}
                or row["kind"] != "schema" or row["sha256"] != digest
                or not isinstance(row["storage"], str)):
            refuse("bundle_invalid", name)
        relative = row["storage"]
        coordinate = archive_schema_path(relative)
        if coordinate is None:
            refuse("bundle_invalid", name)
        owner, layout = coordinate
        owner_number = int(owner.split(".")[1])
        version_number = int(version.split(".")[1])
        if (owner_number > version_number
                or (layout == "snapshot" and owner == version)
                or (layout == "blob" and not relative.endswith("/" + digest + ".json"))):
            refuse("bundle_invalid", name)
    else:
        owner = version
        relative = f"bundle/{version}/{name}"
    if stage is not None and owner == version:
        payload = ordinary(stage, relative.split("/", 2)[2]).read_bytes()
    else:
        payload = _archive_payload(root, relative, digest, snapshots)
    if sha(payload) != digest:
        refuse("bundle_invalid", name)
    return payload


def load_contract(root, version, *, stage=None, expected_digest=None):
    return _load_contract(root, version, stage, expected_digest, _installed_snapshots(root))


def _load_contract(root, version, stage, expected_digest, snapshots):
    if not VERSION.fullmatch(version):
        refuse("version_invalid", version)
    relative = "bundle/" + version
    index_root, index_prefix = (root, relative + "/") if stage is None else (stage, "")
    path = ordinary(index_root, index_prefix + "ledger-contract.json")
    digest = ordinary(index_root, index_prefix + "ledger-contract.sha256").read_text().strip()
    data = path.read_bytes()
    if sha(data) != digest:
        refuse("bundle_invalid", "ledger-contract digest does not match")
    if expected_digest is not None and digest != expected_digest:
        refuse("bundle_invalid", "predecessor contract changed")
    try:
        document = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        refuse("document_invalid", f"{path.name}: {exc}")
    if (not isinstance(document, dict) or type(document.get("format_version")) is not int
            or document["format_version"] not in (1, 2)
            or document.get("kind") != "ledger_contract" or document.get("version") != version
            or not isinstance(document.get("members"), dict)
            or set(document["members"]) != {"sources", "schemas", "kinds"}
            or document.get("source_pin") != SOURCE_PIN
            or not isinstance(document.get("predecessor"), str)
            or not VERSION.fullmatch(document["predecessor"])
            or int(document["predecessor"].split(".")[1]) + 1 != int(version.split(".")[1])
            or not isinstance(document.get("ratifications"), list)):
        refuse("bundle_invalid", "invalid ledger contract index")
    reviewed_notes(document.get("ratification_notes", []))
    predecessor_pin = document.get("predecessor_contract_sha256")
    if predecessor_pin is not None:
        _load_contract(root, document["predecessor"], None, predecessor_pin, snapshots)
    members = document["members"]
    if document["format_version"] == 2:
        index = document.get("schema_index")
        if not isinstance(index, dict) or not isinstance(members["schemas"], dict) or index.keys() != members["schemas"].keys():
            refuse("bundle_invalid", "invalid schema index membership")
    elif "schema_index" in document:
        refuse("bundle_invalid", "invalid schema index membership")
    for section in ("sources", "schemas"):
        if not isinstance(members[section], dict) or not members[section]:
            refuse("bundle_invalid", section)
        for name, pin in members[section].items():
            if not isinstance(pin, str) or SCHEMA_DIGEST.fullmatch(pin) is None:
                refuse("bundle_invalid", str(name))
            # Validate source names too, even though sources are pinned, not copied.
            name_prefix = "floati/" if section == "sources" else "schemas/"
            path = PurePosixPath(name)
            if not name.startswith(name_prefix) or path.as_posix() != name or ".." in path.parts:
                refuse("bundle_invalid", name)
            if section == "schemas":
                _read_cut_schema(root, document, name, stage, snapshots)
    if not isinstance(members["kinds"], dict) or any(
        not isinstance(paths, list) or not paths or any(path not in members["sources"] for path in paths)
        for paths in members["kinds"].values()
    ):
        refuse("bundle_invalid", "kind has no pinned validator source")
    # Each ratification retains the exact preceding index and old schema bytes.
    # Verify the chain even when the current runtime matches the latest pins.
    following = document
    for ordinal in range(len(document["ratifications"]), 0, -1):
        event = document["ratifications"][ordinal - 1]
        if not isinstance(event, dict) or event.get("audit") != f"ratifications/{ordinal}":
            refuse("bundle_invalid", "ratification audit path invalid")
        audit = index_prefix + event["audit"]
        previous = read_json(ordinary(index_root, audit + "/before.json"))
        fixture_bytes = ordinary(index_root, audit + "/fixtures.json").read_bytes()
        if (not isinstance(previous, dict)
                or sha(canonical(previous)) != event.get("before_contract_sha256")
                or sha(fixture_bytes) != event.get("fixtures_sha256")
                or previous.get("ratifications") != document["ratifications"][:ordinal - 1]
                or previous.get("version") != version
                or previous.get("format_version") != document["format_version"]
                or not isinstance(previous.get("members"), dict)):
            refuse("bundle_invalid", "ratification history digest invalid")
        previous_members = previous["members"]
        if (previous_members.get("sources") != following["members"]["sources"]
                or previous_members.get("kinds") != following["members"]["kinds"]
                or not isinstance(previous_members.get("schemas"), dict)
                or previous_members["schemas"].keys() != following["members"]["schemas"].keys()):
            refuse("bundle_invalid", "ratification changed member identity")
        changed = sorted(name for name in previous_members["schemas"]
                         if previous_members["schemas"][name] != following["members"]["schemas"][name])
        if not changed or event.get("changed_schemas") != changed:
            refuse("bundle_invalid", "ratification changed-schema census invalid")
        for name in changed:
            if document["format_version"] == 2:
                if (not isinstance(previous.get("schema_index"), dict)
                        or previous["schema_index"].keys() != previous_members["schemas"].keys()):
                    refuse("bundle_invalid", "invalid schema index membership")
                _read_cut_schema(root, previous, name, stage, snapshots)
            else:
                before_schema = ordinary(index_root, audit + "/" + name).read_bytes()
                if sha(before_schema) != previous_members["schemas"][name]:
                    refuse("bundle_invalid", name)
        following = previous
    return document
