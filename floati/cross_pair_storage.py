"""Integration with the journal's charge and close-out paths and the bound gate."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import json
import re
from secrets import token_hex
from typing import Callable, Optional, Protocol

from .cross_anchor import Anchor
from .cross_coordinates import semantic
from .framing import encode_frame
from .cross_authority import Capability, check
from .cross_dial import receives_only
from .cross_pair import FinalOutput, outcome
from .cross_gate import GateImage, GateOwner, replace_gate
from .cross_journal import require_pair_capacity
from .cross_records import MAX_TEARDOWN_NOTICES, pair_seen_record
from .cross_reserve import Budget, admit, project
from .errors import ProtocolRefusal


_HEX16 = re.compile(r"[0-9a-f]{32}\Z")
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


@dataclass(frozen=True)
class Opening:
    opening_id: str
    token: str
    enable_id: str
    enable_generation: int
    role: str

    def scope(self) -> dict:
        return dict(ceremony_id=self.opening_id, ceremony_token=self.token,
                    enable_id=self.enable_id, enable_generation=self.enable_generation)

    def capability(self) -> Capability:
        return Capability("A", verb="pair_show" if self.role == "S" else "pair_join", ceremony_token=self.token)


def _published(result) -> None:
    if result.status != "committed":
        raise ProtocolRefusal(result.code or "cross_pairing_publication_unknown",
                              "The pairing change could not be verified.")


class JournalOpenings:
    """Low-level charge/close operations. The caller holds ceremony exclusion."""

    def __init__(self, journal):
        self.journal = journal

    def open(self, role: str, *, require_attended=False, label=None) -> Opening:
        if role not in ("S", "T"):
            raise ValueError("invalid local pairing role")
        journal = self.journal
        if not journal.directory.is_dir():
            raise ProtocolRefusal("cross_disabled", "Cross-machine pairing is disabled.")
        with journal._lock(exclusive=True):
            journal._maintain_as(Capability("A", verb="pair_show" if role == "S" else "pair_join"))
            loaded = journal._load()
            if loaded is None:
                raise ProtocolRefusal("cross_disabled", "Cross-machine pairing is disabled.")
            rows, _ = journal._verified(loaded[0])
            state = project(rows)
            if "enable_complete" not in state.phases or "disable_started" in state.phases:
                raise ProtocolRefusal("cross_disabled", "Cross-machine pairing is disabled.")
            start = next(row for row in reversed(rows) if row.get("phase") == "enable_started")
            opening = Opening(token_hex(16), token_hex(16), start["enable_id"], start["enable_generation"], role)
            if require_attended:
                _, whole, state, anchor = journal._live_pair_prefix(opening.scope(), "locked")
                journal._require_pair_history(whole, anchor)  # Before anybody waits for the other machine.
                require_pair_capacity(whole, state, opening.opening_id)
                if len(state.active_pairs) >= MAX_TEARDOWN_NOTICES:
                    raise ProtocolRefusal("cross_pair_capacity", "This root already has 64 active pairs.")
                if label is not None and any(row.get("label") == label for row in state.active_pairs.values()):
                    raise ProtocolRefusal("cross_pair_label_in_use", "This label already belongs to an active pair.")
            if any(row.get("ceremony_id") == opening.opening_id or row.get("ceremony_token") == opening.token
                   for row in rows):
                raise ProtocolRefusal("cross_pairing_collision", "The pairing attempt has a conflicting identity.")
            record = dict(opening.scope(), kind="cross_ceremony_opened", schema_version=1,
                          id=f"cross-ceremony-opened-{opening.opening_id}")
            capability = opening.capability()
            check(capability, journal._validate(record))
            # The journal owns the continuing hold. This preflight prevents
            # exposure when even the initial future activation and review
            # cannot fit in the ordinary budget of the pinned journal.
            checkpoint = loaded[0]
            framed = dict(record, utc_day="2000-01-01", seq=checkpoint["through_seq"] + 1,
                          prev=checkpoint["head_sha256"])
            budget = Budget(journal.budget.bytes - 65536, journal.budget.slots - 2)
            admit(state, framed, len(encode_frame(framed)), budget, journal.data_budget)
            _published(journal._append_with_reserve_file(capability, record))
        return opening

    def check_candidate(self, opening: Opening, pair_id: str, label: str) -> None:
        """Check the settled pre-display state. Activation must recheck under its write lock."""
        view = self.journal.read_committed(require_settled=True)
        state = project(view.records)
        if "enable_complete" not in state.phases or "disable_started" in state.phases:
            raise ProtocolRefusal("cross_disabled", "Cross-machine pairing is disabled.")
        start = next(row for row in reversed(view.records) if row.get("phase") == "enable_started")
        if (opening.opening_id not in state.open_ceremonies
            or not self._owns_opening(view.records, opening)
            or (opening.enable_id, opening.enable_generation) != (start["enable_id"], start["enable_generation"])):
            raise ProtocolRefusal("cross_ceremony_token_invalid", "The local pairing ownership could not be verified.")
        if not isinstance(pair_id, str) or not _HEX16.fullmatch(pair_id):
            raise ProtocolRefusal("cross_pairing_protocol", "The pairing message did not match this step.")
        if any(row.get("pair_id") == pair_id and row["kind"] in {"cross_pair_active", "cross_pair_revoked"}
               for row in view.records):
            raise ProtocolRefusal("cross_pairing_collision", "The pairing attempt has a conflicting identity.")
        require_pair_capacity(view.records, state, opening.opening_id)
        if len(state.active_pairs) >= MAX_TEARDOWN_NOTICES:
            raise ProtocolRefusal("cross_pair_capacity", "This root already has 64 active pairs.")
        if any(row.get("label") == label for row in state.active_pairs.values()):
            raise ProtocolRefusal("cross_pair_label_in_use", "This label already belongs to an active pair.")

    @staticmethod
    def _owns_opening(rows, opening: Opening) -> bool:
        scope = opening.scope()
        return any(row["kind"] == "cross_ceremony_opened" and all(row.get(key) == value for key, value in scope.items())
                   for row in rows)

    def close(self, opening: Opening, *, abandoned=False) -> None:
        """Release the charge's live token after cleanup is settled. The charge remains."""
        journal = self.journal
        capability = Capability("M", verb="maintain") if abandoned else opening.capability()
        record = dict(opening.scope(), kind="cross_ceremony_closed", schema_version=2,
                      id=f"cross-ceremony-closed-{opening.opening_id}", cause="crash" if abandoned else "abort")
        if not journal.directory.is_dir():
            raise ProtocolRefusal("cross_pairing_publication_unknown", "The pairing change could not be verified.")
        with journal._lock(exclusive=True):
            loaded = journal._load()
            if loaded is None or journal._maintenance_due():
                raise ProtocolRefusal("cross_publication_pending", "The pairing change could not be verified.")
            rows, _ = journal._verified(loaded[0])
            if opening.opening_id not in project(rows).open_ceremonies:
                return
            if not self._owns_opening(rows, opening):
                raise ProtocolRefusal("cross_ceremony_token_invalid", "The local pairing ownership could not be verified.")
            check(capability, journal._validate(record))
            _published(journal._append_with_reserve_file(capability, record))


def require_gate_owner(image: GateImage, owner: GateOwner, direction: str) -> tuple:
    """Match both slots after the caller has established settled activation."""
    fields = owner.fields()
    # Reparse the whole value, including retained pairs, before using one row.
    validated = GateImage.decode(image.encoded())
    entries = json.loads(validated.encoded())["entries"]
    if (owner.journal_id != validated.journal_id or direction not in {"S-to-T", "T-to-S"}
        or any(key not in entries or any(entries[key].get(k) != v for k, v in fields.items()) for key in owner.keys())):
        raise ProtocolRefusal("cross_gate_ownership_unproved", "The gate does not prove this pair's ownership.")
    selected = entries[f"{owner.pair_id}/{direction}"]
    return tuple(selected[key] for key in ("out_next", "in_hwm", "max_session"))


class PairGate:
    """Gate changes under the caller's ceremony and journal exclusion."""

    def __init__(self, storage):
        self.storage = storage

    def _image(self) -> GateImage:
        raw = self.storage.read("gate-state")
        if raw is None:
            raise ProtocolRefusal("cross_gate_ownership_unproved", "The bound gate is unavailable.")
        return GateImage.decode(raw)

    def provision(self, owner: GateOwner) -> None:
        initial = self._image()
        replace_gate(self.storage, initial, initial.provision(owner))

    def collect(self, owner: GateOwner, *, abandoned: bool, activated: bool) -> None:
        if abandoned and not activated:
            initial = self._image()
            replace_gate(self.storage, initial, initial.collect(owner, abandoned=True, activated=False))

    def require(self, owner: GateOwner) -> None:
        require_gate_owner(self._image(), owner, "S-to-T")


@dataclass(frozen=True)
class PairBinding:
    owner: GateOwner
    activation_sha256: str
    local_der_sha256: str

    @classmethod
    def from_record(cls, owner: GateOwner, record: dict) -> PairBinding:
        body = semantic(record)
        fields = owner.fields()
        local = body.get("opening_id")
        wire = body.get("wire_ceremony_id", body.get("ceremony_id"))
        if (not all(isinstance(value, str) and _HEX16.fullmatch(value) for value in (local, wire))
            or local == wire or body.get("kind") != "cross_pair_active" or body.get("pair_id") != owner.pair_id
            or any(body.get(key) != value for key, value in fields.items())
            or body.get("role") not in ("S", "T")
            or not isinstance(body.get("human_act"), dict)
            or body["human_act"].get("channel") != "controlling_terminal"
            or not all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) for value in (
                body.get("local_der_sha256"), body.get("transcript_receipt_digest"),
                body["human_act"].get("rendered_digest"),
            ))):
            raise _material_unknown()
        return cls(owner, sha256(encode_frame(body)).hexdigest(), body["local_der_sha256"])


@dataclass(frozen=True, repr=False)
class IndependentPairItem:
    binding: PairBinding
    gate_root: bytes


@dataclass(frozen=True)
class PairFiles:
    owner: GateOwner
    leaf_sha256: str
    key_leaf_sha256: str


def _material_unknown():
    return ProtocolRefusal("cross_pairing_material_unknown", "The pair's local material could not be verified.")


class PairMaterial(Protocol):
    """Read independent item and file/key evidence in the exact owned scope."""

    def sync_staging(self, owner: GateOwner, local_der: bytes) -> None: ...
    def create_item(self, item: IndependentPairItem) -> None: ...
    def promote(self, owner: GateOwner) -> None: ...
    def read_item(self, owner: GateOwner) -> Optional[IndependentPairItem]: ...
    def read_files(self, owner: GateOwner) -> Optional[PairFiles]: ...
    def discard(self, owner: GateOwner) -> str: ...


class PairEffects:
    """Proof and effects under the owning ceremony and journal exclusion."""

    def __init__(self, gate: PairGate, material: PairMaterial):
        self.gate = gate
        self.material = material

    def activate(self, binding: PairBinding, local_der: bytes, gate_root: bytes, *,
                 publish: Callable[[], None], advance_anchor: Callable[[], None]) -> None:
        self.prepare(binding, local_der, gate_root)
        publish()
        self.require(binding, gate_root)
        advance_anchor()
        self.require(binding, gate_root)

    def prepare(self, binding: PairBinding, local_der: bytes, gate_root: bytes) -> None:
        owner = binding.owner
        if sha256(local_der).hexdigest() != binding.local_der_sha256:
            raise _material_unknown()
        self.material.sync_staging(owner, local_der)
        self.material.create_item(IndependentPairItem(binding, gate_root))
        self.material.promote(owner)
        self.gate.provision(owner)
        self.require(binding, gate_root)

    def require(self, binding: PairBinding, gate_root: Optional[bytes] = None) -> None:
        owner = binding.owner
        item = self.material.read_item(owner)
        files = self.material.read_files(owner)
        if (type(item) is not IndependentPairItem or item.binding != binding
            or type(item.gate_root) is not bytes or len(item.gate_root) != 32
            or (gate_root is not None and item.gate_root != gate_root)
            or type(files) is not PairFiles
            or files != PairFiles(owner, binding.local_der_sha256, binding.local_der_sha256)):
            raise _material_unknown()
        self.gate.require(owner)

    def require_record(self, journal_id: str, record: dict, gate_root: Optional[bytes] = None) -> PairBinding:
        owner = GateOwner(journal_id, record.get("enable_id"), record.get("enable_generation"),
                          record.get("ceremony_token"), record.get("pair_id"))
        binding = PairBinding.from_record(owner, record)
        self.require(binding, gate_root)
        return binding

    def collect(self, owner: GateOwner, *, abandoned: bool, publication: str) -> bool:
        """Remove only the independently inventoried owner of an absent activation."""
        if not abandoned or publication != "absent":
            return False
        self.gate.collect(owner, abandoned=True, activated=False)
        return self.material.discard(owner) == "confirmed_absent"


class JournalFinal:
    """One locally owned final, with its stream fixed during activation."""

    def __init__(self, journal, opening: Opening, activation, stream, effects: PairEffects, binding: PairBinding):
        self.journal = journal
        self.opening = opening
        self.activation = activation
        self.stream = stream
        self.effects = effects
        self.binding = binding

    def deposit(self, opening: Opening, output: FinalOutput) -> None:
        if (opening is not self.opening or type(output) is not FinalOutput
            or output.stream is not self.stream or output.activation != self.activation):
            raise _material_unknown()
        journal = self.journal
        with journal._lock(exclusive=True):
            loaded = journal._load()
            if loaded is None or journal._maintenance_due():
                return
            checkpoint, raw = loaded
            records, _ = journal._verified(checkpoint)
            state = project(records)
            if "disable_started" in state.phases or "enable_complete" not in state.phases:
                return
            anchor = journal._observed_store()
            if not isinstance(anchor, Anchor) or anchor != journal._anchor_coordinate(checkpoint, raw, records):
                return
            journal._check_pairing_material(records)
            activation = self.activation
            active = state.active_pairs.get(activation.pair_id)
            expected = {
                "opening_id": opening.opening_id,
                "ceremony_token": opening.token,
                "enable_id": opening.enable_id,
                "enable_generation": opening.enable_generation,
                "role": activation.role,
                "local_der_sha256": activation.local_der_sha256,
                "peer_sha256": activation.peer_sha256,
                "transcript_receipt_digest": activation.transcript_receipt_digest,
                "human_act": {"channel": "controlling_terminal", "rendered_digest": activation.rendered_digest},
            }
            if (active is None or any(active.get(key) != value for key, value in expected.items())
                or active.get("wire_ceremony_id", active.get("ceremony_id")) != activation.wire_id
                or PairBinding.from_record(self.binding.owner, active) != self.binding):
                return
            self.effects.require_record(self.binding.owner.journal_id, active)
            output.enqueue()


@dataclass(frozen=True)
class UnpairReceipt:
    state: str
    pair_id: str
    record_id: Optional[str] = None
    reason: Optional[str] = None


def require_unpair_identity(pair_id, idempotency_key) -> None:
    if (not isinstance(pair_id, str) or not _HEX16.fullmatch(pair_id)
        or not isinstance(idempotency_key, str) or not _KEY.fullmatch(idempotency_key)):
        raise ProtocolRefusal("cross_unpair_identity_invalid", "Use the pair ID and idempotency key from the pairing result.")


def unpair(journal, pair_id: str, idempotency_key: str) -> UnpairReceipt:
    """Retire one immutable pair through the journal's reserved local revocation."""
    require_unpair_identity(pair_id, idempotency_key)
    view = journal.read_committed(require_settled=True)
    if view.state == "absent":
        return UnpairReceipt("absent", pair_id, reason="covered")
    state = project(view.records)
    activation = next((row for row in reversed(view.records)
                       if row["kind"] == "cross_pair_active" and row.get("pair_id") == pair_id), None)
    revoked = next((row for row in reversed(view.records)
                    if row["kind"] == "cross_pair_revoked" and row.get("pair_id") == pair_id), None)
    if activation is None:
        if revoked is not None and (revoked.get("cause") != "local" or revoked.get("idempotency_key") != idempotency_key):
            return UnpairReceipt("conflict", pair_id, reason="already_unpaired")
        if view.generation == 1 and revoked is None:
            return UnpairReceipt("absent", pair_id, reason="covered")
        return UnpairReceipt("unknown", pair_id, reason="history_incomplete")

    original = activation
    if "enable_id" not in original and view.generation == 1:
        original = next((row for row in reversed(view.records)
                         if row.get("phase") == "enable_started" and row["seq"] < activation["seq"]), {})
    identity = original.get("enable_id"), original.get("enable_generation")
    if not isinstance(identity[0], str) or not _HEX16.fullmatch(identity[0]) or type(identity[1]) is not int:
        return UnpairReceipt("unknown", pair_id, reason="history_incomplete")
    record = dict(schema_version=1, id=f"cross-pair-revoked-{pair_id}", kind="cross_pair_revoked", pair_id=pair_id,
                  cause="local", idempotency_key=idempotency_key, enable_id=identity[0], enable_generation=identity[1])
    capability = Capability("L", pair_id=pair_id, verb="unpair")
    if pair_id not in state.active_pairs:
        if revoked is None:
            return UnpairReceipt("unknown", pair_id, reason="history_incomplete")
        if semantic(revoked) != record:
            return UnpairReceipt("conflict", pair_id, reason="already_unpaired")
        return UnpairReceipt("revoked", pair_id, record["id"], reason="already")
    start = next((row for row in reversed(view.records) if row.get("phase") == "enable_started"), {})
    if identity != (start.get("enable_id"), start.get("enable_generation")):
        return UnpairReceipt("conflict", pair_id, reason="still_active")
    result = journal.append(capability, record)
    if result.status in {"committed", "existing"}:
        return UnpairReceipt("revoked", pair_id, result.record_id, reason="new" if result.status == "committed" else "already")
    return UnpairReceipt("unknown", pair_id, reason="save_unconfirmed")


@dataclass(frozen=True, repr=False)
class StagedLeaf:
    der: bytes
    certificate: Path
    key: Path
    password: Optional[bytes] = None


class AttendedBackend:
    """The ceremony owns journal writes; the local provider owns key and process effects.

    The journal is built for the selected root with the provider's settled
    enable inventory and pair-material verifier. The resource provider supplies
    the machine-wide exclusion, token-owned staging and PairMaterial operations.
    """

    def __init__(self, journal, resources):
        self.journal = journal
        self.resources = resources
        self.openings = JournalOpenings(journal)
        self.opening = None
        self.leaf = None
        self.stream = None
        self.record = None
        self._exclusive = False
        self.verify_terminal = None
        self.label = None
        self.root = None  # The effective root the person named; the unconfirmed remedy prints it.

    @contextmanager
    def exclusive(self):
        with self.resources.exclusive():
            if self._exclusive:
                raise _material_unknown()
            self._exclusive = True
            try:
                yield
            finally:
                self._exclusive = False
                self.opening = self.leaf = self.stream = self.record = None

    def open(self, role):
        if not self._exclusive or self.opening is not None:
            raise _material_unknown()
        self.journal.read_committed(require_settled=True)
        self.opening = self.openings.open(role, require_attended=True, label=self.label)
        return self.opening

    def require_live(self, opening):
        if opening is not self.opening or not self._exclusive:
            raise _material_unknown()
        with self.journal._read_lock() as lock:
            _, records, _, _ = self.journal._live_pair_prefix(opening.scope(), lock)
            self.journal._require_pair_opening(records, {**opening.scope(), "opening_id": opening.opening_id})

    def stage(self, opening):
        self.require_live(opening)
        self.leaf = self.resources.stage(opening)
        if type(self.leaf) is not StagedLeaf or type(self.leaf.der) is not bytes or not self.leaf.der:
            raise _material_unknown()
        return self.leaf.der

    def check_candidate(self, opening, pair_id, label):
        self.require_live(opening)
        self.openings.check_candidate(opening, pair_id, label)

    def activate(self, opening, activation, gate_root, stream):
        self.require_live(opening)
        if self.leaf is None or self.record is not None or self.stream is not stream:
            raise _material_unknown()
        if not callable(self.verify_terminal):
            raise _material_unknown()
        self.verify_terminal()
        record = activation.transport_record(opening)
        # A new pair is made under the ID its enable was made under, like every pair before a compaction (R12 Am5.13).
        owner = GateOwner(self.journal.pair_journal_id(), opening.enable_id, opening.enable_generation,
                          opening.token, activation.pair_id)
        binding = PairBinding.from_record(owner, record)
        effects = PairEffects(PairGate(self.journal.storage), self.resources)
        self.record = record

        def prepare(candidate):
            if candidate != record:
                raise _material_unknown()
            effects.prepare(binding, self.leaf.der, gate_root)

        _published(self.journal.activate_pair(opening.capability(), record, prepare=prepare))

    def deposit_final(self, opening, output):
        if (opening is not self.opening or type(output) is not FinalOutput or output.stream is not self.stream
            or output.activation.transport_record(opening) != self.record):
            raise _material_unknown()
        self.journal.with_pair_activation(opening.capability(), self.record, enqueue=output.enqueue)

    def observe(self, opening, activation):
        if opening is not self.opening or activation.transport_record(opening) != self.record:
            raise _material_unknown()
        _published(self.journal.record_pair_seen(opening.capability(), self.record,
                                                 verify_testimony=lambda candidate: candidate == self.record))

    def finish(self, opening):
        if opening is not self.opening or not self._exclusive:
            raise _material_unknown()
        if self.record is not None:
            pair_id = self.record["pair_id"]
            # An interrupt can follow publication before observe returns. Settle
            # the activation and its answer from the same committed prefix.
            view = self.journal.read_committed()
            found = self.journal.lookup_pair(pair_id, view=view)
            if found["state"] == "published" and found["activation"] == self.record:
                state = "reported"
                if opening.role == "S":
                    expected = pair_seen_record(self.record)
                    seen = any(row["id"] == expected["id"] and semantic(row) == expected
                               for row in view.records)
                    state = "seen" if seen else "unconfirmed"
                result = outcome(state, pair_id, root=self.root)
                # From the transport that was recorded, not from who showed the code.
                return replace(result, only_receives_from=self.record["label"]) if receives_only(self.record) else result
            # A preparation may have affected the store, files or gate before
            # interruption. Only the token-scoped recovery path may collect it.
            return outcome("unknown")
        self.require_live(opening)
        if self.resources.discard_staged(opening) != "confirmed_absent":
            return outcome("unknown")
        self.openings.close(opening)
        return outcome("absent")
