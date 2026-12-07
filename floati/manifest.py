"""Verify the exact versioned deployable Floati bundle."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Dict, List, Mapping, Optional, Set

from .git_process import fixed_git_command, fixed_git_environment


EXPECTED_PROTOCOL_VERSION = "0"
EXPECTED_CANONICAL_REF = "refs/heads/lane/hm0"
MANIFEST_NAME = "bundle-manifest.v0.json"
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
LEDGER_READER_PATH = "bundle/ledger_contract_reader.py"
_LEDGER_SNAPSHOT = re.compile(r"bundle/c7\.([3-9]|[1-9][0-9]+)/(schemas/v[^/]+/[^/]+\.json)\Z")
_DARK_DEPLOYMENT_PREFIXES = ("floati/locks/",)
_DEPLOYABLE_PATTERNS = (
    "LICENSE", "schemas/LICENSE", "bundle/c7.*/**/*", "floati/**/*.py",
    "schemas/v*/*.json", "roles/shipped/*.json", "scripts/floati", "scripts/floati-*",
    LEDGER_READER_PATH,
)


def _is_deployable_path(relative: str) -> bool:
    """The installed reader owns the class; the target supplies only names.

    Keep this independent of target Python modules and role declarations so
    a newer release cannot expand the reader's deployment authority.
    """
    pure = PurePosixPath(relative)
    if (pure.is_absolute() or pure.as_posix() != relative
            or any(part in (".", "..", "__pycache__") for part in pure.parts)
            or relative.startswith(_DARK_DEPLOYMENT_PREFIXES)):
        return False
    parts = pure.parts
    if relative in {"LICENSE", "schemas/LICENSE", LEDGER_READER_PATH}:
        return True
    if len(parts) >= 2 and parts[0] == "floati":
        return parts[-1].endswith(".py")
    if len(parts) >= 3 and parts[0] == "bundle":
        return parts[1].startswith("c7.")
    if len(parts) == 3 and parts[0] == "schemas":
        return parts[1].startswith("v") and parts[2].endswith(".json")
    if len(parts) == 3 and parts[:2] == ("roles", "shipped"):
        return parts[2].endswith(".json")
    if len(parts) == 2 and parts[0] == "scripts":
        return parts[1] == "floati" or (
            parts[1].startswith("floati-") and len(parts[1]) > len("floati-")
        )
    return False


def _read_git_inventory(
    git_executable: str, root: Path, arguments: tuple[str, ...], *,
    environment: Dict[str, str], input_data: Optional[bytes] = None, timeout: int = 30,
) -> subprocess.CompletedProcess:
    """Read a worktree or index inventory through the same fixed Git runner."""

    return subprocess.run(
        fixed_git_command(git_executable, root, ("--no-pager", *arguments)),
        env=environment, input=input_data, capture_output=True, check=False, timeout=timeout,
    )


def _git_tracked_files(
    repo_root: Path, *, git_executable: str = "git"
) -> Optional[Set[str]]:
    """Return tracked paths when repo_root is itself a git worktree toplevel.

    Walk-up discovery is refused: a nested tempdir inside another clone must
    not inherit that clone's index. Untracked workspace files are not in this
    set — that is the freeze law the AD-1 GREEN fail named.
    """

    try:
        toplevel = subprocess.run(
            fixed_git_command(
                git_executable, repo_root, ("rev-parse", "--show-toplevel")
            ),
            env=fixed_git_environment(git_executable),
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if toplevel.returncode != 0:
        return None
    try:
        if Path(toplevel.stdout.strip()).resolve() != repo_root.resolve():
            return None
    except OSError:
        return None
    try:
        listed = _read_git_inventory(
            git_executable, repo_root, ("ls-files", "-z"),
            environment=fixed_git_environment(git_executable),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    return {path.decode("utf-8") for path in listed.stdout.split(b"\0") if path}


def legacy_snapshot(relative: str) -> tuple[int, str] | None:
    match = _LEDGER_SNAPSHOT.fullmatch(relative)
    if match is None or any(part in (".", "..") for part in PurePosixPath(relative).parts):
        return None
    return int(match[1]), match[2]


def legacy_snapshot_representatives(
    inventory: Mapping[str, str],
) -> dict[tuple[str, str], tuple[int, str]]:
    """Select the oldest ordinary copy of each logical schema and byte digest."""
    representatives: dict[tuple[str, str], tuple[int, str]] = {}
    for relative, digest in inventory.items():
        coordinate = legacy_snapshot(relative)
        if coordinate is not None:
            version, name = coordinate
            key = (name, digest)
            representatives[key] = min(
                representatives.get(key, (version, relative)), (version, relative)
            )
    return representatives


def _compact_archive(paths: Set[str], schemas: Mapping[str, str]) -> List[str]:
    if LEDGER_READER_PATH not in paths:
        return sorted(paths)
    representatives = legacy_snapshot_representatives(schemas)
    return sorted((paths - schemas.keys()) | {path for _, path in representatives.values()})


def _deployable_paths(repo_root: Path, *, git_executable: str = "git") -> List[str]:
    paths = []
    for pattern in _DEPLOYABLE_PATTERNS:
        for path in repo_root.glob(pattern):
            if path.is_file():
                relative = path.relative_to(repo_root).as_posix()
                if _is_deployable_path(relative):
                    paths.append(relative)
    tracked = _git_tracked_files(repo_root, git_executable=git_executable)
    if tracked is not None:
        paths = [path for path in paths if path in tracked]
    candidates = set(paths)
    schemas = {
        path: hashlib.sha256((repo_root / path).read_bytes()).hexdigest()
        for path in candidates
        if LEDGER_READER_PATH in candidates and legacy_snapshot(path) is not None
        and not _has_symlink_component(repo_root, path)
    }
    return _compact_archive(candidates, schemas)


def _has_symlink_component(root: Path, relative: str) -> bool:
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False


def _validate_manifest_inventory(
    root: Path, entries: object, *, staged: Optional[Dict[str, str]] = None,
) -> tuple[List[str], List[str]]:
    """Validate exact contained inventory bytes without consulting Git state."""

    errors: List[str] = []
    if not isinstance(entries, list):
        return ["manifest_files_invalid"], []

    listed: List[str] = []
    valid_entries: Dict[str, str] = {}
    seen: Set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            errors.append("manifest_entry_invalid")
            continue
        relative = entry.get("path")
        digest = entry.get("sha256")
        if not isinstance(relative, str):
            errors.append("manifest_path_invalid")
            continue
        pure = PurePosixPath(relative)
        if pure.is_absolute() or not pure.parts or any(part in ("", ".", "..") for part in pure.parts):
            errors.append(f"manifest_path_invalid:{relative}")
            continue
        listed.append(relative)
        if relative in seen:
            errors.append(f"duplicate_manifest_path:{relative}")
            continue
        seen.add(relative)
        if not isinstance(digest, str) or not SHA256_PATTERN.fullmatch(digest):
            errors.append(f"manifest_digest_invalid:{relative}")
            continue
        valid_entries[relative] = digest

    if listed != sorted(listed):
        errors.append("manifest_order_invalid")

    for relative, expected_digest in valid_entries.items():
        if staged is not None:
            actual_digest = staged.get(relative)
            if actual_digest is None:
                errors.append(f"file_missing:{relative}")
                continue
        else:
            path = root / PurePosixPath(relative)
            if _has_symlink_component(root, relative):
                errors.append(f"file_symlink:{relative}")
                continue
            if not path.is_file():
                errors.append(f"file_missing:{relative}")
                continue
            actual_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_digest != expected_digest:
            errors.append(f"digest_mismatch:{relative}")
    return errors, listed


def verify_manifest_inventory(repo_root: Path, entries: object) -> List[str]:
    """Verify supplied manifest entries without ambient repository discovery."""

    errors, _listed = _validate_manifest_inventory(Path(repo_root).resolve(), entries)
    return errors


def verify_manifest(repo_root: Path, *, git_executable: str = "git") -> List[str]:
    root = Path(repo_root).resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        return ["manifest_missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ["manifest_unreadable"]
    return _verify_manifest_document(root, manifest, git_executable=git_executable)


def _verify_manifest_document(
    root: Path, manifest: object, *, git_executable: str,
    staged: Optional[Dict[str, str]] = None,
) -> List[str]:
    if not isinstance(manifest, dict):
        return ["manifest_not_object"]

    errors: List[str] = []
    if manifest.get("schema_version") != 0 or isinstance(manifest.get("schema_version"), bool):
        errors.append("manifest_schema_version_mismatch")
    if manifest.get("protocol_version") != EXPECTED_PROTOCOL_VERSION:
        errors.append("protocol_version_mismatch")
    if manifest.get("canonical_ref") != EXPECTED_CANONICAL_REF:
        errors.append("canonical_ref_mismatch")

    inventory_errors, listed = _validate_manifest_inventory(
        root, manifest.get("files"), staged=staged,
    )
    errors.extend(inventory_errors)
    if "manifest_files_invalid" in inventory_errors:
        return errors
    tracked = (set(staged) if staged is not None
               else _git_tracked_files(root, git_executable=git_executable))
    for relative in listed:
        if not _is_deployable_path(relative):
            errors.append(f"manifest_path_outside_deployable_class:{relative}")
        if tracked is not None and relative not in tracked:
            errors.append(f"manifest_path_untracked:{relative}")
    if staged is None:
        expected = _deployable_paths(root, git_executable=git_executable)
    else:
        expected = _compact_archive(set(staged), {
            path: digest for path, digest in staged.items() if legacy_snapshot(path) is not None
        })
    if set(listed) != set(expected):
        errors.append("tracked_set_mismatch")
    return errors


def _staged_manifest_and_digests(root: Path, git_executable: str) -> tuple[Optional[bytes], Dict[str, str]]:
    environment = fixed_git_environment(git_executable, local_only=True)
    # Partial commits can supply a temporary index. Use the one Git passed
    # to this hook, including when the checkout itself is a linked worktree.
    if "GIT_INDEX_FILE" in os.environ:
        environment["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]

    def git(*arguments, input_data=None):
        completed = _read_git_inventory(
            git_executable, root, arguments,
            environment=environment, input_data=input_data, timeout=60,
        )
        completed.check_returncode()
        return completed.stdout

    tree = git("write-tree").decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree):
        raise ValueError("Git returned an invalid staged tree ID")
    entries = []
    for record in git("ls-tree", "-rz", "--full-tree", tree).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        path = raw_path.decode("utf-8")
        if path != MANIFEST_NAME and not _is_deployable_path(path):
            continue
        mode, kind, blob = metadata.decode("ascii").split()
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError(f"staged deployable path is nonregular: {path!r}")
        entries.append((path, blob))

    batch = io.BytesIO(git(
        "cat-file", "--batch",
        input_data="".join(blob + "\n" for _path, blob in entries).encode("ascii"),
    ))
    manifest = None
    digests: Dict[str, str] = {}
    for path, blob in entries:
        found, kind, size = batch.readline().decode("ascii").split()
        length = int(size)
        if found != blob or kind != "blob" or length < 0:
            raise ValueError("staged blob identity mismatch")
        data = batch.read(length)
        if len(data) != length or batch.read(1) != b"\n":
            raise ValueError("staged blob framing mismatch")
        if path == MANIFEST_NAME:
            manifest = data
        else:
            digests[path] = hashlib.sha256(data).hexdigest()
    if batch.read(1):
        raise ValueError("staged blob batch has trailing bytes")
    return manifest, digests


def verify_staged_manifest(repo_root: Path, *, git_executable: str = "git") -> List[str]:
    """Verify a single Git index tree with its raw blob bytes."""

    root = Path(repo_root).resolve()
    try:
        manifest_bytes, digests = _staged_manifest_and_digests(root, git_executable)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [f"staged_tree_unreadable:{exc}"]
    if manifest_bytes is None:
        return ["manifest_missing"]
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ["manifest_unreadable"]
    return _verify_manifest_document(root, manifest, git_executable=git_executable, staged=digests)
