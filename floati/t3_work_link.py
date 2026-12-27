"""Join a local gate verdict to an explicitly bound dispatch and work item."""
from pathlib import Path

from .car_fence import car_acceptance_guard
from .consumption import ConsumptionLedger
from .errors import IntegrityFailure, ProtocolRefusal
from .ids import uuid7_hex
from .jsonl import read_records_snapshot, transact
from .registry import utc_now
from .t3_dispatch import read_child_observation
from .t3_dispatch_records import (
    GATE_VERDICTS, GIT_COMMIT, SHA256, T3_RESULT_ID, UUID7,
    WORK_LINK_KIND, WORK_REPOSITORY, _match,
)

LEDGER = Path("receipts/t3-dispatch-work-links.jsonl")
KINDS = {WORK_LINK_KIND}
COORDINATES = ("dispatch_key", "child_link_id", "child_thread_id", "work_item_id")


def _path(root, key):
    if not _match(key, SHA256):
        raise ProtocolRefusal("t3_dispatch_key_invalid", "Supply the dispatch receipt's exact key.")
    if root.resolve_relative(LEDGER) != root.tenant_home / LEDGER:
        raise ProtocolRefusal("t3_work_link_ledger_redirected", "Use the native T3 work link ledger.")
    return LEDGER


def _observation(root, key):
    observation = read_child_observation(root, key)
    return observation if observation and observation["status"] == "linked" else None


def _links(rows, key):
    bindings, gates, work_ids, children = {}, {}, set(), set()
    for row in rows:
        dispatch = row["dispatch_key"]
        if row["gate"] is None:
            work_id, child = row["work_item_id"], row["child_thread_id"]
            if dispatch in bindings or work_id in work_ids or child in children:
                raise IntegrityFailure("t3_work_link_ambiguous", "The journal repeats a work binding.")
            bindings[dispatch] = row
            work_ids.add(work_id)
            children.add(child)
        else:
            binding = bindings.get(dispatch)
            if dispatch in gates or binding is None or any(row[f] != binding[f] for f in COORDINATES):
                raise IntegrityFailure("t3_work_gate_unbound", "The verdict has no unique preceding work binding.")
            gates[dispatch] = row
    return bindings.get(key), gates.get(key), work_ids, children


def _record(root, fields, *, claim=None, completion=None, gate=None):
    return {"schema_version": 1, "kind": WORK_LINK_KIND, "tenant_id": root.tenant_id,
            "id": "t3-work-link-" + uuid7_hex(), "timestamp": utc_now(), **fields,
            "claim_receipt_id": claim, "completion_receipt_id": completion, "gate": gate}


def bind_work(root, key, child, item_id):
    path = _path(root, key)
    if not _match(item_id, "work-" + UUID7) or not _match(child, T3_RESULT_ID):
        raise ProtocolRefusal("t3_work_binding_invalid", "Supply the exact work item and child thread IDs.")
    observation = _observation(root, key)
    if observation is None or observation["child_thread_id"] != child:
        raise ProtocolRefusal("t3_work_child_unbound", "Use the child thread ID from the linked dispatch.")
    fields = dict(dispatch_key=key, child_link_id=observation["id"],
                  child_thread_id=child, work_item_id=item_id)

    def decide(rows):
        binding, _, work_ids, children = _links(rows, key)
        if binding is not None and all(binding[field] == fields[field] for field in COORDINATES):
            return binding, None
        if binding is not None or item_id in work_ids or child in children:
            raise ProtocolRefusal("t3_work_binding_conflict", "The dispatch, child or item has a different binding.")
        item = ConsumptionLedger(root).project().get(item_id)
        if item is None or item["state"] != "open":
            raise ProtocolRefusal("t3_work_item_not_open", "Bind an existing open work item before claiming it.")
        record = _record(root, fields)
        return record, record

    with car_acceptance_guard(root):
        return transact(root, path, decide, allowed_kinds=KINDS)


def _work_receipts(root, key, binding):
    observation = _observation(root, key)
    if (observation is None or observation["id"] != binding["child_link_id"]
            or observation["child_thread_id"] != binding["child_thread_id"]):
        raise IntegrityFailure("t3_work_child_unbound", "The work binding's child link is unavailable.")
    ledger = ConsumptionLedger(root)
    rows = ledger.records()
    item_id = binding["work_item_id"]
    if item_id not in ledger.project(rows):
        raise IntegrityFailure("t3_work_item_unbound", "The work binding's item is unavailable.")
    transitions = {row["action"]: row for row in rows if row.get("work_item_id") == item_id}
    return transitions.get("claim"), transitions.get("complete")


def _absence(claim, completion):
    if claim is None:
        return "work_claim_receipt_missing"
    if completion is None:
        return "work_completion_receipt_missing"
    return None


def _delivered(completion, gate):
    return any(row["repo"] == gate["repository"] and row["sha"] == gate["commit"]
               for row in completion["artifact_bindings"])


def read_work_link(root, key):
    path = _path(root, key)
    rows = read_records_snapshot(root, path, allowed_kinds=KINDS)
    binding, link, _, _ = _links(rows, key)
    if binding is None:
        return {"link": None, "code": "t3_work_binding_missing"}
    claim, completion = _work_receipts(root, key, binding)
    absence = _absence(claim, completion)
    if link is None:
        return {"link": None, "code": absence or "t3_work_gate_missing"}
    if (absence or link["claim_receipt_id"] != claim["id"]
            or link["completion_receipt_id"] != completion["id"]
            or not _delivered(completion, link["gate"])):
        raise IntegrityFailure("t3_work_gate_unbound", "The verdict does not match the recorded work receipts.")
    return {"link": link}


def record_work_gate(root, key, verdict, repository, commit):
    path = _path(root, key)
    if verdict not in GATE_VERDICTS or not _match(repository, WORK_REPOSITORY) or not _match(commit, GIT_COMMIT):
        raise ProtocolRefusal("t3_work_gate_invalid", "Supply a verdict, repository and full delivered Git object ID.")
    gate = dict(verdict=verdict, repository=repository, commit=commit)

    def decide(rows):
        binding, prior, _, _ = _links(rows, key)
        if binding is None:
            raise ProtocolRefusal("t3_work_binding_missing", "Bind the dispatch to its work item first.")
        claim, completion = _work_receipts(root, key, binding)
        absence = _absence(claim, completion)
        if absence:
            raise ProtocolRefusal(absence, "Record the bound item's claim and completion before gating it.")
        if not _delivered(completion, gate):
            raise ProtocolRefusal("t3_work_commit_unbound", "Use a repository and commit from the bound completion.")
        if prior is not None:
            if prior["gate"] != gate:
                raise ProtocolRefusal("t3_work_gate_conflict", "The dispatch already has a different gate verdict.")
            if prior["claim_receipt_id"] != claim["id"] or prior["completion_receipt_id"] != completion["id"]:
                raise IntegrityFailure("t3_work_gate_unbound", "The verdict does not match the recorded work receipts.")
            return prior, None
        fields = {field: binding[field] for field in COORDINATES}
        record = _record(root, fields, claim=claim["id"], completion=completion["id"], gate=gate)
        return record, record

    return transact(root, path, decide, allowed_kinds=KINDS)
