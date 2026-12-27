"""Offline replay of the zcode bus and work conformance receipt."""

from datetime import datetime
import json
from pathlib import Path
import re

DEFAULT_COMMAND = (
    '/opt/homebrew/bin/node',
    '/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs',
)
SIGNIN_ARGUMENTS = ("login", "zai", "--no-browser", "--json")


def recorded_native_command(receipt):
    """Replay captured identity without consulting today's installed app.

    Old receipts predate native-entry testimony and keep their original
    declaration. New receipts bind both invocations to the observed canonical
    command; an upgrade's version or digest is never compared with a pin.
    """
    native = receipt.get("native_entry")
    if native is None:
        return list(DEFAULT_COMMAND)
    if not isinstance(native, dict) or native.get("declared_command") != list(DEFAULT_COMMAND):
        return None
    command = native.get("resolved_command")
    if (not isinstance(command, list) or len(command) != 2
            or not all(isinstance(part, str) and Path(part).is_absolute()
                       and ".." not in Path(part).parts for part in command)):
        return None
    return command


def owner_signin_proved(receipt):
    """Replay checks only retained metadata; it never accesses a removed HOME."""
    try:
        signin, invocation = receipt["owner_signin"], receipt["invocation"]
        home = Path(signin["home"])
        paths = signin["credential_paths"]
        return (signin["actor"] == "owner" and signin["home_kind"] == "scratch"
                and signin["flow"] == "native_login_zai"
                and recorded_native_command(receipt) is not None
                and signin["argv"] == [*recorded_native_command(receipt), *SIGNIN_ARGUMENTS]
                and signin["state"] == "ready" and signin["credential_copy"] == "none"
                and signin["path_validation"] == "canonical_metadata_only"
                and home.is_absolute() and ".." not in home.parts
                and home.name == "home" and home.parent.name.startswith("floati-zcode-conformance-")
                and str(home) == invocation["home"] and bool(paths)
                and all(Path(path).is_absolute() and ".." not in Path(path).parts
                        and Path(path).is_relative_to(home) for path in paths)
                and datetime.fromisoformat(signin["ended_at"]) <= datetime.fromisoformat(invocation["started_at"])
                and receipt["cleanup"]["credential_material"] == {"state": "removed", "home": str(home)})
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def classify_receipt(receipt):
    """Pure replay: every claim requires captured independent coordinates."""
    result = {"status": "cannot-measure", "surface": "cannot-measure:native_result_incomplete",
              "bus": "cannot-measure:bus_round_trip_unproved",
              "work": "cannot-measure:worker_round_trip_unproved", "live_conformance": False}
    try:
        invocation = receipt["invocation"]
        if invocation.get("exit_code") != 0:
            result["surface"] = "cannot-measure:provider_or_entrypoint_failed"
        else:
            payload = json.loads(invocation.get("stdout", ""))
            usage = payload.get("usage", {})
            if (all(isinstance(payload.get(key), str) and payload[key].strip()
                    for key in ("sessionId", "traceId", "turnId", "response"))
                    and usage.get("source") == "provider"
                    and type(usage.get("inputTokens")) is int and usage["inputTokens"] > 0
                    and type(usage.get("outputTokens")) is int and usage["outputTokens"] > 0):
                result["surface"] = "native_success"
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    try:
        bus = receipt["bus"]
        message, delivery, ack = bus["message"], bus["delivery"], bus["ack"]
        records = bus["ledger_records"]
        if (message["kind"] == "message_envelope" and message["sender"] == "zc-source"
                and message["recipient"] == "zc-recipient" and message["note"] == receipt["nonce"]
                and message["idempotency_key"] == receipt["nonce"]
                and message["sha"] == receipt["source_sha"]
                and delivery["kind"] in ("delivery_receipt", "delivered_unpresented")
                and delivery["recipient"] == ack["recipient"] == message["recipient"]
                and delivery["item_ids"] == ack["item_ids"] == [message["id"]]
                and ack["kind"] == "ack_receipt"
                and all(row in records for row in (message, delivery, ack))):
            result["bus"] = "send_delivery_ack_verified"
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    try:
        work = receipt["work"]
        item, terminal = work["item"], work["result"]
        records, artifacts = work["receipts"], work["artifacts"]
        bindings = terminal["artifact_bindings"]
        after, audit = work["work_after"], work["process_audit"]
        if (terminal["transition"] == "complete" and terminal.get("outcome_code") is None
                and after["id"] == item["id"] and after["state"] == "completed"
                and after["artifact_bindings"] == bindings and len(bindings) == 1
                and [r["transition"] for r in records] == ["claim", "spawn", "drive", "bind_artifact", "complete"]
                and all(r["node_id"] == item["owner"] and r["adapter"] == "zcode"
                        and r["work_item_id"] == item["id"] and r["session_id"] == terminal["session_id"]
                        and r["authority_subject"] == terminal["authority_subject"]
                        and r["authority_epoch"] == terminal["authority_epoch"]
                        and r.get("outcome_code") is None
                        for r in records)
                and all(after.get(key, expected) == expected for key, expected in (
                    ("holder", item["owner"]), ("authority_subject", terminal["authority_subject"]),
                    ("authority_epoch", terminal["authority_epoch"])))
                and records[-1] == terminal and records[-2]["artifact_bindings"] == bindings
                and [a["binding"] for a in artifacts] == bindings
                and all(a["content"].strip() == receipt["nonce"] and a["binding"]["doc"] == "answer.txt"
                        and re.fullmatch(r"[0-9a-f]{40}", a["binding"]["sha"]) for a in artifacts)
                and audit["adapter_pid"] is not None and audit["registered_process_groups"]
                and audit["alive_after_cleanup"] == []):
            result["work"] = "complete_with_bound_artifact"
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    try:
        clean = receipt["cleanup"]
        if (result["surface"] == "native_success" and result["bus"] == "send_delivery_ack_verified"
                and result["work"] == "complete_with_bound_artifact"
                and clean["scratch_removed"] is True and clean["workspaces_removed"] is True
                and receipt["home"] == "scratch" and receipt["invocation"]["pid"] > 0
                and receipt["invocation"]["pid"] in receipt["work"]["process_audit"]["registered_process_groups"]
                and receipt["invocation"]["workspace"] == receipt["work"]["item"]["workspace"]
                and (receipt["invocation"]["home"] == str(Path(receipt["invocation"]["workspace"]) / ".floati/home")
                     or receipt.get("owner_signin", {}).get("home") == receipt["invocation"]["home"])
                and receipt["invocation"]["owned_child_reaped"] is True):
            result["status"] = "ok"
            argv = receipt["invocation"]["argv"]
            native_command = recorded_native_command(receipt)
            result["live_conformance"] = (receipt["mode"] == "owner-live"
                and native_command is not None
                and isinstance(argv, list) and len(argv) == len(native_command) + 4
                and argv[:-1] == [*native_command, "--json", "--no-color", "--prompt"]
                and isinstance(argv[-1], str) and bool(argv[-1].strip()))
            if receipt["mode"] == "owner-live" and not owner_signin_proved(receipt):
                result["status"] = "cannot-measure"
                result["authentication"] = "cannot-measure:owner_signin_unproved"
                result["live_conformance"] = False
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return result
