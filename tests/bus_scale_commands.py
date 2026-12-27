"""Reviewed parser closure for the BUS-SCALE-CENSUS-1 diagnostic.

BUS-SCALE-CENSUS-1: the merged fixture is captured from the pinned source parser
at 1f2f40f68d7bb958b2927b9a699058b4ffa54bb0. Importing this helper never
rebuilds the reviewed population. The merge adds explicit person membership and
leased native ad-hoc workers, and expands address, hook and lifecycle grammar.
Each new path has an exact disposition; historical fixtures remain byte-for-byte
measurement provenance. Parser coverage does not qualify new native workloads.

Only the fixture's two exact example-argument temporary-path tokens follow the
native platform temporary parent. Argument defaults and all other row fields
remain exact. This is grammar portability, not a workload or scale verdict.
The API's ``routine`` partition names non-administration contract candidates;
the architect's separately scoped workload map decides which are measured.
"""

from __future__ import annotations

import argparse
import copy
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from floati.command_contract import describe_parser
# The contract examples name the native parent, never a test override; the
# name stays worker_workspace_root so a platform patch still reaches it.
from floati.host_paths import native_worker_workspace_root as worker_workspace_root
from tests.projected_fixture_pins import SOURCE_FIXTURE_DIGESTS, expected_fixture_sha256


BASELINE_SOURCE_SHA = "1f2f40f68d7bb958b2927b9a699058b4ffa54bb0"
_FIXTURE_RELATIVE = "tests/fixtures/bus-scale-census/native-command-contract-1f2f40f6.json"
_FIXTURE_PATH = Path(__file__).resolve().parents[1] / _FIXTURE_RELATIVE
BASELINE_FIXTURE_SHA256 = SOURCE_FIXTURE_DIGESTS[_FIXTURE_RELATIVE]
_FIXTURE = _FIXTURE_PATH
_NODE_SPINUP_FIXTURE_RELATIVE = "tests/fixtures/node-spinup-command-contract.v0.json"
_NODE_SPINUP_FIXTURE = Path(__file__).resolve().parents[1] / _NODE_SPINUP_FIXTURE_RELATIVE
_NODE_SPINUP_FIXTURE_SHA256 = "57c5fd86638fff7456513814f152d5abfe2102253e55fc60aeaa6093087d1e80"
_PREPARE_FIXTURE_RELATIVE = "tests/fixtures/update-prepare-command-contract.v0.json"
_PREPARE_FIXTURE = Path(__file__).resolve().parents[1] / _PREPARE_FIXTURE_RELATIVE
_PREPARE_SHA256 = "0b7be914b7be262b9337d65e27e09483d701095f4a1e4b6e33b53a62f91d76e1"
_TRAIN_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-7d0c404e.json")
_TRAIN_SOURCE_SHA = "7d0c404e7ac5e588505ff2392f93dcd4c677c53b"
_QUIET_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-d6263c86.json")
_QUIET_SOURCE_SHA = "d6263c86db08b6c88428eceb91ca6230217d30d6"
_ASK_REPLAY_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-7faae5cd.json")
_ASK_REPLAY_SOURCE_SHA = "7faae5cd1f6d8897c21531aec2b8c216f8485847"
_FLEET_DESIGN_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-4aa55427.json")
_FLEET_DESIGN_SOURCE_SHA = "4aa55427cdd679bf042840bc5773a35b54a7ef9e"
_CROSS_OPTIN_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-0aeb5d0a.json")
_CROSS_OPTIN_SOURCE_SHA = "0aeb5d0a661704690462b77387d3a60417cedc47"
_CROSS_TRANSPORT_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-422e614b.json")
_CROSS_TRANSPORT_SOURCE_SHA = "422e614b93659fbccf1f1c57767b592c52636ee0"
_PAIR_CONTRACT = _FIXTURE_PATH.with_name("attended-pairing-contract.v0.json")
_PAIR_PATHS = {"cross pair show", "cross pair join"}
_CROSS_TRANSPORT_PATHS = {"cross endpoint", "cross pair relay"}
_NODE_QUESTIONS_CONTRACT = _FIXTURE_PATH.with_name("node-questions-contract.v0.json")
_INSTALLED_PAIR_CONTRACT = _FIXTURE_PATH.with_name("installed-pairing-contract.v0.json")
_INSTALLED_PAIR_PATHS = {"cross status", "cross unpair"}
_INSTALLED_LISTENER_CONTRACT = _FIXTURE_PATH.with_name("installed-listener-contract.v0.json")
_INSTALLED_LISTENER_PATHS = {"cross listen"}
_PRUNE_CONTRACT = _FIXTURE_PATH.with_name("net-cross-prune-contract.v0.json")
_SSH_CONTRACT = _FIXTURE_PATH.with_name("ssh-qualification-contract.v0.json")
_PYTHON_CONTRACT = _FIXTURE_PATH.with_name("cross-python-contract.v0.json")
_STATUS_LIVE_READ_AMENDMENT = _FIXTURE_PATH.with_name("status-live-read-amendment.v0.json")
_MANAGED_RELEASE_AMENDMENT = _FIXTURE_PATH.with_name("native-command-amendment-993dc54d.json")
_MANAGED_RELEASE_SOURCE_SHA = "993dc54d5411ac45ec4198e306424631750ea7b9"
_ROW_FIELDS = frozenset({
    "path", "program", "executable", "public", "mcp_exposure", "mcp_required",
    "mcp_omit", "artifact_schema_version", "arguments",
    "mutually_exclusive_groups", "example_argv",
})

# Each exception names one exact executable parser path. New descendants,
# options, choices or other contract changes cannot inherit these reasons.
_ADMINISTRATION = {
    "init": "Fleet creation and initial topology, outside routine seat operation.",
    "setup": "Operator provisioning and file restoration for one local seat.",
    "cross enable": "Attended cross-machine opt-in administration.",
    "cross disable": "Explicit cross-machine teardown administration.",
    "cross endpoint": "Peer protocol stdio entry, outside routine seat operation.",
    "cross pair show": "Local attended pairing window opening.",
    "cross pair join": "Local attended pairing window selection.",
    "cross pair relay": "Attended pairing window relay, outside routine seat operation.",
    "cross status": "Installed pairing status and its maintenance pass, outside routine seat operation.",
    "cross unpair": "Exact-ID pair revocation administration.",
    "cross listen": "Installed LAN listener service, started by its unit outside routine seat operation.",
    # NET-CROSS-PRUNE-1: design l.2882 lists prune as a person's class-L act.
    "cross prune": "A person's retirement of confirmed pair history into a file they name, outside routine seat operation.",
    "cross qualify-ssh": "Attended installation qualification outside routine seat operation.",
    "cross python": "A person's choice of the Python for this installation, outside routine seat operation.",
    "register": "Registry membership administration.",
    "retire": "Registry membership administration.",
    "node add": "Node provisioning and initial assignment.",
    "node spawn": "Role-instance provisioning.",
    "node retire": "Node membership retirement.",
    # OPUS-RULED, Harbor train 1214a composition.
    "node questions": ("Discovery listing of open questions; its scale cost is unmeasured, so it stays outside "
                       "the measured routine loop until BUS-SCALE-CENSUS-1's next quiet census reclassifies it."),
    "node switch": "Provider assignment administration.",
    "node role": "Role assignment administration.",
    "node role-clear": "Role removal is registry administration, outside routine seat operation.",
    "node person set": "Explicit person membership assignment is registry administration, outside routine seat operation.",
    "node person clear": "Explicit person membership removal is registry administration, outside routine seat operation.",
    "seat add": "Owned seat provisioning and configuration.",
    "seat remove": "Owned seat removal.",
    "seat migrate": "One-time pre-governance seat migration.",
    "seat retire": "Owned seat retirement and membership transition, outside steady-state seat operation.",
    "hook install": "Harness hook installation.",
    "hook uninstall": "Removal of an owned harness hook registration.",
    "backup": "Explicit archive backup publication and retention administration.",
    "wake daemon consent": "Daemon activation consent administration.",
    "wake daemon bind": "Daemon runtime binding administration.",
    "wake daemon install": "LaunchAgent installation.",
    "wake daemon start": "Daemon process lifecycle administration.",
    "wake daemon stop": "Daemon process lifecycle administration.",
    "wake daemon remove": "LaunchAgent removal.",
    "wake daemon revoke": "Daemon activation consent revocation.",
    "sequencer serve": "Managed writer process lifecycle administration.",
    "net route add": "Declared-route administration, outside routine seat operation.",
    "net route remove": "Declared-route administration, outside routine seat operation.",
    "sequencer direct": "Managed writer mode administration.",
    "grant": "Work-authority grant administration.",
    "grant revoke": "Work-authority revocation administration.",
    "epoch roll": "Whole bus epoch archival and replacement.",
    "journal checkpoint": "Explicit journal checkpoint administration.",
    "journal verify": "Explicit checkpoint verification administration.",
    "repair quarantine": "Governed ledger repair administration.",
    "signature sign": "Explicit artifact-signature and key operation.",
    "signature verify": "Explicit artifact-signature verification.",
    "install": "Governed product installation.",
    "update": "Governed product update.",
    "update prepare": "Explicit root preparation after a product update.",
    "update consent": "Product update consent administration.",
    "update revoke": "Product update consent revocation.",
    "update status": "Product update administration status.",
    "update check": "Product update availability administration.",
    "update apply": "Governed product update application.",
    "update rollback": "Governed product update rollback.",
    "update fleet preview": "Fleet-wide product update planning.",
    "update fleet apply": "Fleet-wide product update application.",
    "uninstall": "Owned product removal.",
    "purge": "Explicit root archival into account Trash.",
    "chart add-root": "Declared-root configuration administration.",
    "chart remove-root": "Declared-root configuration administration.",
    "survey": "Explicit foreign-bus estate administration survey.",
    "snapshot": "Consented maintainer support-bundle administration.",
    "context policy set": "Tide policy administration.",
    "context policy clear": "Tide policy administration.",
    "presence set": "Explicit operator presence declaration for the fleet.",
    "role transfer-architect": "Architect role transfer administration.",
    "role new": "Root-local role template authoring.",
    "role import": "Root-local role template import.",
    "role edit": "Root-local role template replacement.",
}


def _signature(row: dict) -> str:
    """Keep JSON types exact: Python equality alone equates True with 1."""
    def require_json(value: object) -> None:
        if type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise ValueError("command contract JSON object keys must be strings")
                require_json(item)
        elif type(value) is list:
            for item in value:
                require_json(item)
        elif type(value) not in (str, int, float, bool, type(None)):
            raise ValueError("command contract must contain exact JSON value types")

    require_json(row)
    try:
        return json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("command contract must contain finite JSON data") from exc


def _row_signature(row: dict) -> tuple[str, str]:
    if type(row) is not dict or set(row) != _ROW_FIELDS:
        raise ValueError("command contract row has missing or extra fields")
    parts = row["path"]
    if (
        type(parts) is not list or not parts
        or any(
            type(part) is not str or not part or any(char.isspace() for char in part)
            for part in parts
        )
    ):
        raise ValueError("command contract path must be a nonempty token list")
    if type(row["executable"]) is not bool:
        raise ValueError("command contract executable flag must be boolean")
    return " ".join(parts), _signature(row)


def _path(row: dict) -> str:
    return _row_signature(row)[0]


def _from_commands(commands: list) -> dict[str, dict]:
    if type(commands) is not list:
        raise ValueError("native command contract commands must be a list")
    rows: dict[str, dict] = {}
    seen: set[str] = set()
    for row in commands:
        path = _path(row)
        if path in seen:
            raise ValueError("native command contract contains a duplicate path")
        seen.add(path)
        if row["executable"]:
            rows[path] = row
    return rows


def _validate_rows(rows: dict[str, dict]) -> dict[str, str]:
    if type(rows) is not dict:
        raise ValueError("command coverage must be a dictionary of full rows")
    signatures = {}
    for path, row in rows.items():
        actual, signature = _row_signature(row)
        if type(path) is not str or path != actual or row["executable"] is not True:
            raise ValueError("command coverage key must name its executable full row")
        signatures[path] = signature
    return signatures


def status_live_read_keys() -> tuple[str, ...]:
    """The status stdout keys a reviewed amendment added after the frozen census, each projected on read.

    The digest-pinned fixture records each key's row and reviewed reason; this code supplies the only
    projector for each, so a key with no projector here, or a projector with no reviewed key, refuses.
    """
    raw = _STATUS_LIVE_READ_AMENDMENT.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_fixture_sha256(_STATUS_LIVE_READ_AMENDMENT):
        raise ValueError("status live-read amendment digest changed")
    document = json.loads(raw)
    rows = document.get("live_read_keys") if type(document) is dict else None
    if (type(document) is not dict or set(document) != {"schema_version", "command", "amends", "live_read_keys"}
            or document["schema_version"] != 0 or document["command"] != "status"
            or document["amends"] != "tests/fixtures/bus_scale_census/census-bus-scale-2026-10-09.py"
            or type(rows) is not dict or set(rows) != set(_STATUS_LIVE_READ_PROJECTORS)
            or any(type(row) is not dict or set(row) != {"row", "reason", "ruling"} for row in rows.values())):
        raise ValueError("status live-read amendment scope changed")
    return tuple(sorted(rows))


def status_live_reads(root) -> dict:
    """Each amended status key's native value for `root`, read now and never from the status cache."""
    return {key: _STATUS_LIVE_READ_PROJECTORS[key](root) for key in status_live_read_keys()}


def _project_cross_pin_mismatch(root):
    from floati.cross_findings import pin_mismatch_projection

    return pin_mismatch_projection(root)


# FLOATI-20-PIN-MISMATCH-NEEDS-1: a read-only projection of an existing journal record (design l.2887).
_STATUS_LIVE_READ_PROJECTORS = {"cross_pin_mismatch": _project_cross_pin_mismatch}


def _baseline_state() -> tuple[dict[str, dict], dict[str, str]]:
    """Recheck live bytes before reusing a content- and platform-bound template."""
    try:
        data = _FIXTURE.read_bytes()
    except OSError as exc:
        raise ValueError("reviewed native command fixture is unavailable") from exc
    if hashlib.sha256(data).hexdigest() != expected_fixture_sha256(_FIXTURE_PATH):
        raise ValueError("reviewed native command fixture digest changed")
    amendment = _NODE_SPINUP_FIXTURE.read_bytes()
    if hashlib.sha256(amendment).hexdigest() != expected_fixture_sha256(_NODE_SPINUP_FIXTURE):
        raise ValueError("node spinup command amendment digest changed")
    prepare = _PREPARE_FIXTURE.read_bytes()
    if hashlib.sha256(prepare).hexdigest() != expected_fixture_sha256(_PREPARE_FIXTURE):
        raise ValueError("update preparation command amendment digest changed")
    train = _TRAIN_AMENDMENT.read_bytes()
    if hashlib.sha256(train).hexdigest() != expected_fixture_sha256(_TRAIN_AMENDMENT):
        raise ValueError("train command amendment digest changed")
    quiet = _QUIET_AMENDMENT.read_bytes()
    if hashlib.sha256(quiet).hexdigest() != expected_fixture_sha256(_QUIET_AMENDMENT):
        raise ValueError("quiet release command amendment digest changed")
    ask_replay = _ASK_REPLAY_AMENDMENT.read_bytes()
    if hashlib.sha256(ask_replay).hexdigest() != expected_fixture_sha256(_ASK_REPLAY_AMENDMENT):
        raise ValueError("ask and replay command amendment digest changed")
    fleet_design = _FLEET_DESIGN_AMENDMENT.read_bytes()
    if hashlib.sha256(fleet_design).hexdigest() != expected_fixture_sha256(_FLEET_DESIGN_AMENDMENT):
        raise ValueError("fleet design command amendment digest changed")
    cross_optin = _CROSS_OPTIN_AMENDMENT.read_bytes()
    if hashlib.sha256(cross_optin).hexdigest() != expected_fixture_sha256(_CROSS_OPTIN_AMENDMENT):
        raise ValueError("cross opt-in command amendment digest changed")
    cross_transport = _CROSS_TRANSPORT_AMENDMENT.read_bytes()
    if hashlib.sha256(cross_transport).hexdigest() != expected_fixture_sha256(_CROSS_TRANSPORT_AMENDMENT):
        raise ValueError("cross transport command amendment digest changed")
    pairing = _PAIR_CONTRACT.read_bytes()
    if hashlib.sha256(pairing).hexdigest() != expected_fixture_sha256(_PAIR_CONTRACT):
        raise ValueError("attended pairing command contract digest changed")
    node_questions = _NODE_QUESTIONS_CONTRACT.read_bytes()
    if hashlib.sha256(node_questions).hexdigest() != expected_fixture_sha256(_NODE_QUESTIONS_CONTRACT):
        raise ValueError("node questions command contract digest changed")
    installed_pairing = _INSTALLED_PAIR_CONTRACT.read_bytes()
    if hashlib.sha256(installed_pairing).hexdigest() != expected_fixture_sha256(_INSTALLED_PAIR_CONTRACT):
        raise ValueError("installed pairing command contract digest changed")
    installed_listener = _INSTALLED_LISTENER_CONTRACT.read_bytes()
    if hashlib.sha256(installed_listener).hexdigest() != expected_fixture_sha256(_INSTALLED_LISTENER_CONTRACT):
        raise ValueError("installed listener command contract digest changed")
    prune = _PRUNE_CONTRACT.read_bytes()
    ssh = _SSH_CONTRACT.read_bytes()
    if hashlib.sha256(ssh).hexdigest() != expected_fixture_sha256(_SSH_CONTRACT):
        raise ValueError("SSH qualification command contract digest changed")
    python = _PYTHON_CONTRACT.read_bytes()
    if hashlib.sha256(python).hexdigest() != expected_fixture_sha256(_PYTHON_CONTRACT):
        raise ValueError("cross python command contract digest changed")
    if hashlib.sha256(prune).hexdigest() != expected_fixture_sha256(_PRUNE_CONTRACT):
        raise ValueError("cross prune command contract digest changed")
    managed_release = _MANAGED_RELEASE_AMENDMENT.read_bytes()
    if hashlib.sha256(managed_release).hexdigest() != expected_fixture_sha256(_MANAGED_RELEASE_AMENDMENT):
        raise ValueError("managed release command amendment digest changed")
    rows, signatures = _baseline_template(
        data, amendment, prepare, train, quiet, ask_replay, fleet_design, cross_optin, cross_transport, pairing,
        node_questions, installed_pairing, installed_listener, prune, ssh, python, managed_release,
        str(worker_workspace_root().parent),
    )
    if len(_ADMINISTRATION) != 75 or not set(_ADMINISTRATION) <= set(rows):
        raise ValueError("reviewed administration exceptions do not bind the fixture")
    return rows, signatures


@lru_cache(maxsize=4)
def _baseline_template(
    data: bytes, amendment: bytes, prepare: bytes, train: bytes, quiet: bytes, ask_replay: bytes,
    fleet_design: bytes, cross_optin: bytes, cross_transport: bytes, pairing: bytes, node_questions: bytes,
    installed_pairing: bytes, installed_listener: bytes, prune: bytes, ssh: bytes, python: bytes, managed_release: bytes,
    temporary_parent: str,
) -> tuple[dict, dict]:
    """Private templates are never returned through the mutable public API."""
    fixture = json.loads(data)
    if (
        fixture.get("kind") != "command_contract"
        or type(fixture.get("schema_version")) is not int
        or fixture["schema_version"] != 0
        or fixture.get("program") != "floati"
        or fixture.get("command_count") != len(fixture.get("commands", ()))
    ):
        raise ValueError("reviewed native command fixture header is invalid")
    rows = _from_commands(fixture["commands"])
    # Keep the historical captured fixture intact. This row's generated
    # amendment binds only its two reviewed administration grammars.
    updated = json.loads(amendment)
    changes = _from_commands(updated["commands"])
    if updated.get("schema_version") != 0 or set(changes) != {"hook install", "node role"}:
        raise ValueError("node spinup command amendment scope changed")
    if updated.get("predecessors") != {path: _signature(rows[path]) for path in changes}:
        raise ValueError("node spinup command amendment predecessor changed")
    rows.update(changes)
    rows.update(_from_commands([json.loads(prepare)]))
    train_document = json.loads(train)
    train_rows = _from_commands(train_document["commands"])
    if (train_document.get("schema_version") != 0
            or train_document.get("source_commit") != _TRAIN_SOURCE_SHA
            or set(train_rows) & set(rows) != {"work add"}):
        raise ValueError("train command amendment scope changed")
    rows.update(train_rows)
    # The train tip changed one grammar the train amendment froze: an operator
    # can resolve a stopped intent with its pid and start token. The amendment
    # names the exact row it replaces and the reviewed row it must replace.
    quiet_document = json.loads(quiet)
    quiet_rows = _from_commands(quiet_document["commands"])
    if (quiet_document.get("schema_version") != 0
            or quiet_document.get("source_commit") != _QUIET_SOURCE_SHA
            or set(quiet_rows) != {"quiet release"}
            or quiet_document.get("predecessors") != {path: _signature(rows[path]) for path in quiet_rows}):
        raise ValueError("quiet release command amendment scope changed")
    rows.update(quiet_rows)

    temporary_parent = Path(temporary_parent)
    rows["setup"] = _setup_contract(temporary_parent)
    # NET-REPLAY adds one exact audit command to the historical parser capture.
    # Bind its selector options using the captured ask root grammar.
    root = next(arg for arg in rows["ask"]["arguments"] if arg["name"] == "root")
    rows["replay"] = {
        "path": ["replay"],
        "program": "floati replay",
        "executable": True,
        "public": True,
        "mcp_exposure": "never",
        "mcp_required": [],
        "mcp_omit": [],
        "artifact_schema_version": None,
        "arguments": [
            dict(root),
            dict(root, name="question", metavar="ID", option_strings=["--question"],
                 required=False, mutually_exclusive_group=0),
            dict(root, name="work_item", metavar="ID", option_strings=["--work-item"],
                 required=False, mutually_exclusive_group=0),
        ],
        "mutually_exclusive_groups": [{"required": True, "arguments": ["question", "work_item"]}],
        "example_argv": ["replay", "--root", "\x2fprivate/tmp/floati-contract", "--question", "value"],
    }
    # NET-MCP-ASK updates only the exposure of ask and adds one roster read.
    rows["ask"].update(mcp_exposure="governed", mcp_required=["idempotency_key"],
                       mcp_omit=["repository", "preview", "recipient_preview"])
    rows["who"] = {
        "path": ["who"],
        "program": "floati who",
        "executable": True,
        "public": True,
        "mcp_exposure": "read",
        "mcp_required": [],
        "mcp_omit": [],
        "artifact_schema_version": None,
        "arguments": [dict(root)],
        "mutually_exclusive_groups": [],
        "example_argv": ["who", "--root", str(temporary_parent / "floati-contract")],
    }

    ask_replay_document = json.loads(ask_replay)
    ask_replay_rows = _from_commands(ask_replay_document["commands"])
    if (ask_replay_document.get("schema_version") != 0
            or ask_replay_document.get("source_commit") != _ASK_REPLAY_SOURCE_SHA
            or set(ask_replay_rows) != {"ask", "replay"}
            or ask_replay_document.get("predecessors") != {
                path: _signature(rows[path]) for path in ask_replay_rows
            }):
        raise ValueError("ask and replay command amendment scope changed")
    rows.update(ask_replay_rows)

    fleet_design_document = json.loads(fleet_design)
    fleet_design_rows = _from_commands(fleet_design_document["commands"])
    bundle_path = "confluence bundle"
    if (fleet_design_document.get("schema_version") != 0
            or fleet_design_document.get("source_commit") != _FLEET_DESIGN_SOURCE_SHA
            or set(fleet_design_rows) != {
                bundle_path, "net route add", "net route list", "net route remove", "node role-clear",
            }
            or fleet_design_document.get("predecessors") != {bundle_path: _signature(rows[bundle_path])}
            or set(fleet_design_rows) & set(rows) != {bundle_path}):
        raise ValueError("fleet design command amendment scope changed")
    rows.update(fleet_design_rows)

    cross_document = json.loads(cross_optin)
    cross_rows = _from_commands(cross_document["commands"])
    hook_path = "hook install"
    if (cross_document.get("schema_version") != 0
            or cross_document.get("source_commit") != _CROSS_OPTIN_SOURCE_SHA
            or set(cross_rows) != {"cross enable", "cross disable", hook_path}
            or set(cross_rows) & set(rows) != {hook_path}
            or cross_document.get("predecessors") != {hook_path: _signature(rows[hook_path])}):
        raise ValueError("cross opt-in command amendment scope changed")
    rows.update(cross_rows)

    transport_document = json.loads(cross_transport)
    transport_rows = _from_commands(transport_document["commands"])
    if (transport_document.get("schema_version") != 0
            or transport_document.get("source_commit") != _CROSS_TRANSPORT_SOURCE_SHA
            or transport_document.get("predecessors") != {}
            or set(transport_rows) != _CROSS_TRANSPORT_PATHS
            or set(transport_rows) & set(rows)):
        raise ValueError("cross transport command amendment scope changed")
    rows.update(transport_rows)

    pair_document = json.loads(pairing)
    pair_rows = _from_commands(pair_document["commands"])
    if (pair_document.get("schema_version") != 0 or set(pair_rows) != _PAIR_PATHS
            or set(pair_rows) & set(rows)):
        raise ValueError("attended pairing command contract scope changed")
    rows.update(pair_rows)

    questions_document = json.loads(node_questions)
    questions_rows = _from_commands(questions_document["commands"])
    if (questions_document.get("schema_version") != 0 or set(questions_rows) != {"node questions"}
            or set(questions_rows) & set(rows)):
        raise ValueError("node questions command contract scope changed")
    rows.update(questions_rows)

    installed_document = json.loads(installed_pairing)
    installed_rows = _from_commands(installed_document["commands"])
    if (installed_document.get("schema_version") != 0 or set(installed_rows) != _INSTALLED_PAIR_PATHS
            or set(installed_rows) & set(rows)):
        raise ValueError("installed pairing command contract scope changed")
    rows.update(installed_rows)

    listener_document = json.loads(installed_listener)
    listener_rows = _from_commands(listener_document["commands"])
    if (listener_document.get("schema_version") != 0 or set(listener_rows) != _INSTALLED_LISTENER_PATHS
            or set(listener_rows) & set(rows)):
        raise ValueError("installed listener command contract scope changed")
    rows.update(listener_rows)

    prune_document = json.loads(prune)
    prune_rows = _from_commands(prune_document["commands"])
    if (prune_document.get("schema_version") != 0 or set(prune_rows) != {"cross prune"}
            or set(prune_rows) & set(rows)):
        raise ValueError("cross prune command contract scope changed")
    rows.update(prune_rows)

    ssh_document = json.loads(ssh)
    ssh_rows = _from_commands(ssh_document["commands"])
    if (ssh_document.get("schema_version") != 0 or set(ssh_rows) != {"cross qualify-ssh"}
            or set(ssh_rows) & set(rows)):
        raise ValueError("SSH qualification command contract scope changed")
    rows.update(ssh_rows)

    python_document = json.loads(python)
    python_rows = _from_commands(python_document["commands"])
    if (python_document.get("schema_version") != 0 or set(python_rows) != {"cross python"}
            or set(python_rows) & set(rows)):
        raise ValueError("cross python command contract scope changed")
    rows.update(python_rows)

    release_document = json.loads(managed_release)
    release_rows = _from_commands(release_document["commands"])
    release_path = "confluence release"
    if (release_document.get("schema_version") != 0
            or release_document.get("source_commit") != _MANAGED_RELEASE_SOURCE_SHA
            or set(release_rows) != {release_path}
            or release_document.get("predecessors") != {release_path: _signature(rows[release_path])}):
        raise ValueError("managed release command amendment scope changed")
    rows.update(release_rows)

    # Reviewed from 7310c98a435426e6ac7895aff549b6f31ef778d2.
    # Doctor retains the whole frozen row and gains one false-by-default switch.
    doctor = rows["doctor"]
    if hashlib.sha256(_signature(doctor).encode()).hexdigest() != (
        "9b1cb0b68758b7b1099e8025892d5c678ebcc16330baaa4db1a3c42ddf0b4918"
    ):
        raise ValueError("Doctor command amendment predecessor changed")
    switch = next(argument for argument in doctor["arguments"] if argument["name"] == "no_sandbox")
    doctor["arguments"].insert(3, dict(switch, name="deep", option_strings=["--deep"]))
    if hashlib.sha256(_signature(doctor).encode()).hexdigest() != (
        "067fedb7562f740cfa59d61195ea5175bc162cab71e93fd644486eb12fdaa86a"
    ):
        raise ValueError("Doctor command amendment changed")

    # Keep both captured commands and their dispositions. Only these
    # false-by-default switches were added to their argument lists.
    for path, name, flag in (
        ("cross prune", "withdraw", "--withdraw"),
        ("inbox", "show_again", "--show-again"),
    ):
        rows[path]["arguments"].append({
            "name": name, "option_strings": [flag], "type": "boolean",
            "item_type": "string", "nargs": 0, "default": False,
            "required": False, "repeat": False, "positional": False,
            "choices": [], "metavar": None, "mutually_exclusive_group": None,
        })

    # Uninstall may need only the hook file (architect's ruling, 2026-12-23).
    # Four options became optional, so the example keeps just the harness.
    uninstall = rows["hook uninstall"]
    for argument in uninstall["arguments"]:
        if argument["name"] in {"root", "actor", "workspace", "runtime"}:
            argument["required"] = False
    uninstall["example_argv"] = ["hook", "uninstall", "--harness", "cursor"]

    # Install finds its own runtime when none is given (89-FJ, 2026-12-24).
    # One option became optional, so the example leaves it out.
    install = rows["hook install"]
    next(argument for argument in install["arguments"] if argument["name"] == "runtime")["required"] = False
    at = install["example_argv"].index("--runtime")
    install["example_argv"] = install["example_argv"][:at] + install["example_argv"][at + 2:]

    # Compare predecessors in the captured grammar, then substitute the two
    # exact example tokens for the native platform. All other fields stay exact.
    tokens = {
        "\x2fprivate/tmp/floati-contract": str(temporary_parent / "floati-contract"),
        "\x2fprivate/tmp/floati-contract.json": str(temporary_parent / "floati-contract.json"),
    }
    for row in rows.values():
        row["example_argv"] = [tokens.get(value, value) for value in row["example_argv"]]
    return rows, {path: _signature(row) for path, row in rows.items()}


def _setup_contract(temporary_parent: Path) -> dict:
    """Pin this one administrative addition without changing the captured fixture.

    Re-baselined in the Harbor train 1214a composition (OPUS-RULED): `--unwire` joins
    the confirm/teardown group as a false-by-default switch.
    DRAFT-OPUS 2026-12-23: `--confirm` leaves that group, because `--unwire` of an
    older demo now takes the token of its own preview.
    """
    def flag(name, *, metavar=None, required=False, choices=(), group=None, switch=False):
        return {"name": name, "metavar": metavar, "option_strings": ["--" + name],
                "positional": False, "required": required,
                "type": "boolean" if switch else "string", "item_type": "string",
                "repeat": False, "nargs": 0 if switch else None, "choices": list(choices),
                "default": False if switch else None, "mutually_exclusive_group": group}

    harnesses = ("claude", "codex", "cursor", "zcode")
    return {"path": ["setup"], "program": "floati setup", "executable": True, "public": True,
            "mcp_exposure": "never", "mcp_required": [], "mcp_omit": [],
            "artifact_schema_version": None,
            "arguments": [flag("root", metavar="PATH", required=True),
                          flag("seat", choices=harnesses), flag("session", metavar="SESSION"),
                          flag("executable", metavar="PATH"), flag("hook", choices=harnesses),
                          flag("confirm", metavar="TOKEN"),
                          flag("teardown", group=0, switch=True), flag("unwire", group=0, switch=True)],
            "mutually_exclusive_groups": [{"required": False, "arguments": ["teardown", "unwire"]}],
            "example_argv": ["setup", "--root", str(temporary_parent / "floati-contract")]}


def _baseline_contract() -> dict[str, dict]:
    return copy.deepcopy(_baseline_state()[0])


def executable_contract(parser: argparse.ArgumentParser) -> dict[str, dict]:
    """Project every native executable node without executing any handler."""
    return _from_commands(describe_parser(parser)["commands"])


def classify_contract(rows: dict[str, dict]) -> dict:
    """Classify only exact reviewed rows; changed and new rows stay unknown.

    This projection does not by itself certify the population is complete.
    ``require_coverage`` also rejects missing reviewed paths and measurements.
    """
    signatures = _validate_rows(rows)
    _baseline, baseline_signatures = _baseline_state()
    return _classify_signatures(signatures, baseline_signatures)


def _classify_signatures(signatures: dict, baseline_signatures: dict) -> dict:
    routine: list[str] = []
    administration: dict[str, str] = {}
    unknown: list[str] = []
    for path in sorted(signatures):
        if signatures[path] != baseline_signatures.get(path):
            unknown.append(path)
        elif path in _ADMINISTRATION:
            administration[path] = _ADMINISTRATION[path]
        else:
            routine.append(path)
    return {"routine": routine, "administration": administration, "unknown": unknown}


def _require_closed_contract(rows: dict[str, dict]) -> dict:
    """Validate the full frozen population once, without deriving fake measurements."""
    signatures = _validate_rows(rows)
    _baseline, expected = _baseline_state()
    if set(signatures) != set(expected):
        raise ValueError("native executable population has missing or extra paths")
    classified = _classify_signatures(signatures, expected)
    if classified["unknown"]:
        raise ValueError("native executable contract contains new or changed rows: "
                         + ", ".join(classified["unknown"]))
    routine, administration = set(classified["routine"]), set(classified["administration"])
    if routine & administration or routine | administration != set(rows):
        raise ValueError("routine and administration coverage must be a disjoint partition")
    return classified


def require_coverage(rows: dict[str, dict], measured_contracts: dict[str, dict]) -> None:
    """Refuse incomplete, stale, overlapping or unreviewed command coverage.

    Rows bind parser grammar only. A supplied row is not evidence that its
    native workload ran, succeeded, or met any measurement threshold.
    """
    signatures = _validate_rows(rows)
    measured_signatures = _validate_rows(measured_contracts)
    _baseline, expected = _baseline_state()
    if set(rows) != set(expected):
        raise ValueError("native executable population has missing or extra paths")
    classified = _classify_signatures(signatures, expected)
    routine = set(classified["routine"])
    administration = set(classified["administration"])
    if classified["unknown"]:
        raise ValueError("native executable contract contains new or changed rows")
    if routine & administration or routine | administration != set(rows):
        raise ValueError("routine and administration coverage must be a disjoint partition")
    if set(measured_contracts) != routine:
        raise ValueError("routine measurement coverage has missing, extra or administration paths")
    for path in sorted(routine):
        if measured_signatures[path] != signatures[path]:
            raise ValueError("routine measurement does not bind its full native contract row")
