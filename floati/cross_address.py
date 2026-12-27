"""NET-CROSS-1c: a local ask or send to one node on a paired machine, as `peer:LABEL/NODE`.

The local `ask` and `send` reach the journal and the key store only through
`cross_optin.open_peer`, which opens the backend through `open_backend`. That refuses a store
that does not qualify, before anything is read or sent. An address resolves only
to an active pair (design §3), and every refusal before allocation or dial ends with
"Nothing was sent." The words are the architect's approved NET-CROSS-1c copy, with
Addenda A and B; the design rows G1, G2, G5 and C6 keep their own words.
"""
from __future__ import annotations

import fcntl
import os
import re
import shlex
import sys
from time import monotonic, sleep

from .copy import register
from .cross_authority import Capability
from .cross_keystore import STORE_FOLDER
from .cross_reserve import COMPLETION_PRICE, KIB, Budget, message_fits, project, shown
from .cross_ssh import PEER_REASONS
from .errors import FloatiError, ProtocolRefusal
from .session_identity import IDENTIFIER_PATTERN


PREFIX = "peer:"
_ADDRESS = re.compile(r"peer:([A-Za-z0-9][A-Za-z0-9._-]{0,63})/(.+)\Z", re.DOTALL)
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_OUTBOUND = re.compile(r"remote-outbound-[0-9a-f]{32}-(renv-[0-9a-f]{32})\Z")
_POLL = 0.25
_LINE_KEEPS = 15  # R12 Am5.7: of a send's own 60 s. A turn that came later than this could not finish.
_LINE_PAUSE = 0.05
# NET-CROSS-1f: the ask round trip on the duplex session (design section 3.6.1, R8.4).
_PROBE_SECONDS = 1.0  # one look for a live stream from the pair before a machine with a route dials
_HANDOFF_SECONDS = 60.0  # one hand-off's wait, R8.4's channel bound (wait_ms <= 60 000)
# A reply without a route offers its recorded answer again after these: the outcome is open and the item is the same.
_OFFER_AGAIN = frozenset({"cross_stream_interrupted", "ledger_lock_timeout", "cross_local_inventory_changed",
                          "cross_stream_owner_invalid"})
_OFFER_PAUSE = 1.0  # between looks while no owner process has published a channel
_HOLD_SECONDS = 10.0  # a silent hold ends at the 10 s frame gap (l.3867); past it the asker re-dials
_REDIAL = (2.0, 4.0, 8.0, 16.0, 30.0)  # the asker's backoff (l.3876); the last repeats, inside one hand-off
_ENDS_THE_ASK = frozenset({"cross_storage_cap"})  # a re-dial refused at this machine's own cap ends the ask

_SURFACE = "peer ask/send"
_REFUSAL = _SURFACE + " refusal before anything is sent"
_RESULT = _SURFACE + " result"
_NOTHING = "Nothing was sent."
_RETRY = "It uses the same retry key, so the message is never sent twice."

COPY = {key: register(key, value, surface) for key, value, surface in (
    # Address resolution, before anything is allocated.
    ("cross.peer.address_invalid",
     "{value} is not a peer address. A peer address names one node on one paired machine, as "
     "peer:LABEL/NODE; groups are not supported. Nothing was sent.", _REFUSAL),
    ("cross.peer.address_invalid.remedy",
     "floati cross status --root {root} lists this machine's pairs and their labels.", _REFUSAL),
    ("cross.peer.unknown", "No active pair here is labelled {label}. Nothing was sent.", _REFUSAL),
    ("cross.peer.unknown.remedy",
     "floati cross status --root {root} lists this machine's pairs. To pair a machine, see "
     "floati cross pair show --help.", _REFUSAL),
    ("cross.peer.key_required",
     "A message to another machine needs --idempotency-key, so a retry can never send it twice. "
     "Nothing was sent.", _REFUSAL),
    ("cross.peer.key_required.remedy",
     "Add --idempotency-key with a name for this message, for example --idempotency-key standup-1214.",
     _REFUSAL),
    ("cross.peer.key_invalid", "{key} cannot be used as a retry key for another machine. Nothing was sent.",
     _REFUSAL),
    ("cross.peer.key_invalid.remedy",
     "Use 1 to 128 letters, digits, dots, underscores, colons or hyphens, starting with a letter or digit.",
     _REFUSAL),
    ("cross.peer.option_unsupported",
     "--{option} cannot be used with a peer: address in this version. Nothing was sent.", _REFUSAL),
    ("cross.peer.option_unsupported.remedy", "Send a new message without --{option}.", _REFUSAL),
    # Design rows, in their existing words.
    ("cross.peer.g1", "Floati could not confirm that the change was saved.", _SURFACE + " (design G1)"),
    ("cross.peer.g1.remedy",
     "Run floati cross status --root {root} to check the local record and see any step still pending.",
     _SURFACE + " (design G1)"),
    ("cross.peer.g2.disabled", "Cross-machine is off for this Floati folder.", _REFUSAL + " (design G2)"),
    ("cross.peer.g2.disabled.remedy", "floati cross enable --root {root}", _REFUSAL + " (design G2)"),
    ("cross.peer.g2.disabling", "Cross-machine is being turned off for this Floati folder.",
     _REFUSAL + " (design G2)"),
    ("cross.peer.g2.disabling.remedy", "Finish with floati cross disable --root {root}, then turn it on again.",
     _REFUSAL + " (design G2)"),
    ("cross.peer.g5.remedy",
     "floati cross status --root {root} --repair. If that cannot fix it, unpair here and on the other "
     "machine, then pair again.", _SURFACE + " (design G5)"),
    # DRAFT-OPUS 2026-12-24
    ("cross.peer.c6", "Floati could not use {store} on this machine.", _REFUSAL + " (design C6)"),
    ("cross.peer.c6.remedy", "To see what is missing, run: {command}", _REFUSAL + " (design C6)"),
    ("cross.peer.c6.store.keychain", "the macOS login keychain", _REFUSAL + " (design C6 store name)"),
    ("cross.peer.c6.store.secret_service", "Linux Secret Service", _REFUSAL + " (design C6 store name)"),
    # Allocation refusals: nothing is sent.
    ("cross.peer.alloc.cross_pair_scope_refused", "The pair with {label} is not active here. Nothing was sent.",
     _REFUSAL),
    ("cross.peer.alloc.cross_pair_scope_refused.remedy", "floati cross status --root {root} shows its state.",
     _REFUSAL),
    ("cross.peer.alloc.cross_journal_absent", "This Floati folder has no cross-machine record. Nothing was sent.",
     _REFUSAL),
    ("cross.peer.alloc.cross_journal_absent.remedy", "floati cross enable --root {root}", _REFUSAL),
    ("cross.peer.alloc.cross_publication_pending",
     "An earlier cross-machine change is not confirmed saved. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_legacy_admission_fenced",
     "This folder's cross-machine setup is older than this version's checks. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_legacy_admission_fenced.remedy",
     "Turn cross-machine off and on again: floati cross disable --root {root}, then floati cross enable "
     "--root {root}. This removes its pairs, so pair again afterwards.", _REFUSAL),
    ("cross.peer.alloc.cross_record_id_conflict",
     "That retry key was already used for a different message. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_record_id_conflict.remedy",
     "Repeat the original message exactly, or use a new --idempotency-key.", _REFUSAL),
    ("cross.peer.alloc.cross_delivery_history_lost",
     "This machine's record of messages with {label} no longer matches theirs, usually after a restore, so "
     "Floati stopped using this pair. Nothing was sent.", _REFUSAL + " and settled session status"),
    ("cross.peer.alloc.cross_delivery_sequence_exhausted",
     "The pair with {label} has used all of its message numbers. Nothing was sent.", _REFUSAL),
    # NET-CROSS-CAP-COPY-1: this machine's own cap; the remedy is Addendum B's.
    ("cross.peer.alloc.cross_storage_cap",
     "This machine's message history with {label} is full, so Floati did not send this. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_storage_cap.remedy",
     "To free space here, prune on {label} first. Then run one of your earlier sends to {label} again: it still gets through, "
     "and it brings that back. Then run floati cross prune --root {root} --pair-id {pair} --archive FILE here. Only if {label} "
     "cannot be reached any more, unpair and pair again.", _REFUSAL),
    # NET-CROSS-CAP-COPY-1: this folder's whole data budget, filled by any of its pairs (OPUS-RULED).
    ("cross.peer.alloc.cross_storage_cap.root",
     "This Floati folder's cross-machine history is full across all its pairs, so Floati did not send this. "
     "Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_storage_cap.root.remedy",
     "floati cross status --root {root} shows how full each pair is; prune the fullest ones first.", _REFUSAL),
    # R12 Am5.16: number 257 without a receipt is never allocated.
    ("cross.peer.alloc.cross_open_sends_full",
     "256 messages to {label} have no receipt, so no new one can be sent. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_open_sends_full.remedy",
     "Run the ones you still want again, or withdraw all of them: floati cross prune --root {root} --pair-id {pair} "
     "--archive FILE --withdraw", _REFUSAL),
    # A delivered question whose re-dial met the cap (seat 80, OPUS-RULED): the remedies are the rows above.
    ("cross.peer.ask.delivered_cap",
     "{label} received this question, but this machine's history with {label} is now full, so Floati cannot "
     "collect the answer here.", _RESULT + " after delivery; DRAFT-OPUS 2026-12-14"),
    ("cross.peer.ask.delivered_cap.root",
     "{label} received this question, but this Floati folder's cross-machine history is now full across all its "
     "pairs, so Floati cannot collect the answer here.", _RESULT + " after delivery; DRAFT-OPUS 2026-12-14"),
    ("cross.peer.unpair_again.remedy",
     "Unpair and pair again: floati cross unpair --root {root} --pair-id {pair}, then see "
     "floati cross pair show --help.", _SURFACE),
    ("cross.peer.alloc.cross_pairing_material_unknown",
     "Floati could not confirm this pair's key material here. Nothing was sent.", _REFUSAL),
    ("cross.peer.alloc.cross_pairing_material_unknown.remedy", "floati cross status --root {root} --repair",
     _REFUSAL),
    # Results.
    ("cross.peer.delivered", "Delivered to {node} on {label}. Receipt {receipt}.", _RESULT),
    # R12 Am5.17: an earlier run's receipt, and no connection now.
    ("cross.peer.delivered.unreached", "Delivered earlier. Receipt {receipt}. Floati could not reach {label} now: {phrase}.",
     _RESULT),
    ("cross.peer.delivered.no_connection", "Delivered earlier. Receipt {receipt}. This run made no connection.", _RESULT),
    ("cross.peer.dial.other", "the connection could not be made", _RESULT + " dial phrase"),
    ("cross.peer.refused.cross_node_not_allowed",
     "{label} refused this message: {node} does not accept messages from this pair.", _RESULT),
    ("cross.peer.refused.cross_answer_uncorrelated",
     "{label} refused this answer: it does not match a question it asked.", _RESULT),
    ("cross.peer.refused.cross_envelope_invalid", "{label} refused this message as malformed.", _RESULT),
    # R12 Am5.16: the person here gave this message up.
    ("cross.peer.refused.cross_withdrawn",
     "This message was withdrawn. {label} never received it, and it will not be sent. To send it, run the command with a "
     "new --idempotency-key.", _RESULT),
    ("cross.peer.refused.tail", "It was not shown to anyone there.", _RESULT),
    # OPUS-RULED 2026-12-26
    ("cross.peer.refused.cross_node_not_allowed.remedy",
     "On the other machine, end this pair and pair again with --allow {node}.", _RESULT),
    ("cross.peer.refused.cross_answer_uncorrelated.remedy",
     "Check the question ID in your inbox and reply to that question with a new --idempotency-key.", _RESULT),
    ("cross.peer.refused.cross_envelope_invalid.remedy",
     "Check the message and send a new message with a new --idempotency-key.", _RESULT),
    ("cross.peer.refused.cross_withdrawn.remedy", "To send it, run the command with a new --idempotency-key.", _RESULT),
    # R12 Am5.7: one line for this machine's sends (architect 2026-12-22). An earlier try may have sent it.
    ("cross.peer.sending_busy", "This machine is still sending other messages, so this attempt sent nothing.", _REFUSAL),
    ("cross.peer.transient", "{label} could not take this message right now: {reason}. It was not delivered.",
     _RESULT),
    ("cross.peer.transient.remedy",
     "Run the same command again later. It uses the same retry key, so the message is never sent twice.",
     _RESULT),
    ("cross.peer.transient.cross_rate_limited", "it is receiving too many messages", _RESULT + " reason"),
    # NET-CROSS-CAP-COPY-1: the other machine's cap, in place of a transient reason. Its frame carries no
    # sub-reason, so the words hold for its pair cap, its folder-wide budget and its close-out reserve alike.
    ("cross.peer.receiver_full", "{label} has no room left for this message, so it refused it. It was not delivered.",
     _RESULT),
    ("cross.peer.receiver_full.remedy",
     "Running the command again will not help until space is freed on {label}. Ask whoever uses {label} to prune "
     "there (floati cross status on {label} shows how full each pair is), then run the same command again. It uses "
     "the same retry key, so the message is never sent twice.", _RESULT),
    ("cross.peer.transient.cross_storage_low", "it is low on disk space", _RESULT + " reason"),
    ("cross.peer.transient.cross_disabled", "cross-machine is off there", _RESULT + " reason"),
    ("cross.peer.transient.cross_anchor_behind", "it has maintenance to finish first", _RESULT + " reason"),
    ("cross.peer.transient.for_now", "it refused this message for now", _RESULT + " reason"),
    ("cross.peer.unknown.message", "Floati cannot tell whether {label} received this message.", _RESULT),
    ("cross.peer.unknown.question", "Floati cannot tell whether {label} received this question.", _RESULT),
    ("cross.peer.unknown.reply", "Floati cannot tell whether {label} received this reply.", _RESULT),
    # NET-CROSS-1e-iii: answering a question from another machine.
    ("cross.peer.reply.unknown_question",
     "No question {id} from another machine is waiting for {recipient}. Nothing was sent.", _REFUSAL),
    ("cross.peer.reply.unknown_question.remedy",
     "floati node questions --root {root} --as {recipient} lists the questions waiting here.", _REFUSAL),
    ("cross.peer.reply.not_a_question",
     "{id} is a message, not a question, so it cannot be answered. Nothing was sent.", _REFUSAL),
    ("cross.peer.reply.wrong_peer", "{id} came from peer:{label}/{node}, so the reply must go there. Nothing was sent.",
     _REFUSAL),
    ("cross.peer.reply.pair_inactive",
     "The pair that sent {id} is no longer active here, so the reply cannot be sent. Nothing was sent.", _REFUSAL),
    ("cross.peer.reply.not_presented",
     "{id} has not been shown to {recipient} yet, so it cannot be answered. Nothing was sent.", _REFUSAL),
    ("cross.peer.reply.not_presented.remedy", "Drain the inbox first.", _REFUSAL),
    ("cross.peer.reply.no_route",
     "This machine cannot open a connection to {label}; it can reply only while {label} is connected here.",
     _RESULT + " reply without a dial route"),
    ("cross.peer.no_route",
     "This machine cannot open a connection to {label}, and {label} is not connected here now.",
     _RESULT + " send or ask without a dial route"),
    ("cross.peer.no_route.remedy", "Send it again while {label} is connected to this machine.",
     _RESULT + " send or ask without a dial route"),
    ("cross.peer.reply.no_route.remedy",
     "Send the reply again while {label} is connected, for example while it is still waiting for this answer.",
     _RESULT + " reply without a dial route"),
    ("cross.peer.unknown.retry_key", _RETRY, _RESULT),
    ("cross.peer.unknown.cross_peer_receipt_unknown", "No receipt has come back yet.", _RESULT),
    ("cross.peer.unknown.cross_receipt_unsettled", "This machine's own record of it is not settled.", _RESULT),
    ("cross.peer.unknown.cross_receipt_unsettled.remedy",
     "floati cross status --root {root} --repair, then run the same command again.", _RESULT),
    ("cross.peer.unknown.cross_reconcile_incomplete", "Checking past receipts with that machine stopped at its limit.",
     _RESULT),
    ("cross.peer.unknown.cross_reconcile_incomplete.remedy", "Run the same command again to recheck the receipts.", _RESULT),
    ("cross.peer.unknown.cross_stream_interrupted", "The connection ended before a receipt arrived.", _RESULT),
    ("cross.peer.unknown.cross_local_output_pending", "Its result could not be written here yet.", _RESULT),
    ("cross.peer.run_again", "Run the same command again.", _RESULT),
    ("cross.peer.unknown.cross_local_inventory_changed",
     "This machine was recording another message at the same moment, so it stopped.", _RESULT),
    ("cross.peer.dial", "Floati could not reach {label}: {phrase}.", _RESULT + " dial failure"),
    ("cross.peer.dial.remedy", "Run the same command again once it can be reached.", _RESULT + " dial failure"),
    ("cross.peer.dial.remedy.ended",
     "If it keeps failing, the pair may have been ended there. Then end it here with {command} and pair again.",
     _RESULT + " dial failure; OPUS-RULED 2026-12-23"),
    ("cross.peer.dial.cross_transport_unreachable", "nothing answered at its address", _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_transport_ssh_failed", "the SSH connection failed", _RESULT + " dial phrase"),
    # DRAFT-OPUS 2026-12-22: what the other machine says at `cross.endpoint.unproven`, for the person who dialled it.
    ("cross.peer.dial.cross_endpoints_unproven",
     "{label} cannot tell whether earlier SSH connections to it have ended, so it starts no new one.", _RESULT + " dial failure"),
    ("cross.peer.dial.cross_endpoints_unproven.remedy",
     "Restart that machine. That ends them for certain. Then run the same command again.", _RESULT + " dial failure"),
    ("cross.peer.dial.cross_tls_handshake_failed", "the secure connection could not be set up",
     _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_lan_session_limit", "it has too many open connections", _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_gate_exhausted", "this pair's message counter is used up", _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_peer_silent_close", "it closed the connection without answering",
     _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_lan_address_invalid", "its recorded address is not one Floati can connect to",
     _RESULT + " dial phrase"),
    ("cross.peer.dial.cross_lan_address_invalid.remedy",
     "floati cross status --root {root} shows the recorded address. If it is wrong, unpair and pair again.",
     _RESULT + " dial failure"),
    ("cross.peer.dial.cross_gate_ownership_unproved",
     "Floati could not verify this pair's counter file, so it did not connect.", _RESULT + " dial failure"),
    ("cross.peer.dial.cross_pin_mismatch",
     "The machine that answered could not prove it is {label}, so Floati did not send anything to it.",
     _RESULT + " dial failure"),
    ("cross.peer.dial.cross_pin_mismatch.remedy", "Check that machine before you trust it again.",
     _RESULT + " dial failure"),
    ("cross.peer.frame", "The other machine sent something Floati could not accept, so it stopped.",
     _RESULT + " frame refusal"),
    ("cross.peer.frame.remedy",
     "Run the same command again. If this repeats, floati cross status --root {root} shows the pair's state.",
     _RESULT + " frame refusal"),
    ("cross.peer.fallback", "Floati cannot tell whether {label} received this message ({code}).",
     _RESULT + " for any unlisted code"),
    ("cross.peer.ask.unknown",
     "Floati cannot tell whether {label} received the question, so no answer is expected yet.", _RESULT),
    ("cross.peer.ask.unknown.remedy",
     "Run the same command again. It uses the same retry key, so the question is never asked twice.", _RESULT),
)}

# Codes the session can return, each with its row. A code absent from every table below is
# rendered by the fallback row; `KNOWN_FALLBACK` names the ones that do so knowingly.
TRANSIENT_REASONS = {
    "cross_rate_limited": "cross.peer.transient.cross_rate_limited",
    "cross_storage_low": "cross.peer.transient.cross_storage_low",
    "cross_disabled": "cross.peer.transient.cross_disabled",
    "cross_anchor_behind": "cross.peer.transient.cross_anchor_behind",
    "remote_below_frontier": "cross.peer.transient.for_now",
    "remote_envelope_conflict": "cross.peer.transient.for_now",
}
REFUSED_CAUSES = frozenset({"cross_node_not_allowed", "cross_answer_uncorrelated", "cross_envelope_invalid", "cross_withdrawn"})
UNKNOWN_CAUSES = {
    "cross_peer_receipt_unknown": "cross.peer.run_again",
    "cross_receipt_unsettled": "cross.peer.unknown.cross_receipt_unsettled.remedy",
    "cross_reconcile_incomplete": "cross.peer.unknown.cross_reconcile_incomplete.remedy",
    "cross_stream_interrupted": "cross.peer.run_again",
    "cross_local_output_pending": "cross.peer.run_again",
    "cross_local_inventory_changed": "cross.peer.run_again",
}
DIAL_PHRASES = frozenset({
    "cross_transport_unreachable", "cross_transport_ssh_failed", "cross_tls_handshake_failed",
    "cross_lan_session_limit", "cross_gate_exhausted", "cross_peer_silent_close", "cross_lan_address_invalid",
})
DIAL_CAUSES = frozenset({"cross_gate_ownership_unproved", "cross_pin_mismatch"})
RAISED_REMEDY = frozenset({"cross_runtime_unsupported", "cross_transport_grant_unproved"})
FRAME_REFUSALS = frozenset({"cross_frame_refused", "cross_reconcile_evidence_invalid", "cross_capability_refused"})
SETTLED = frozenset({"cross_delivery_history_lost"})
ALLOCATION = frozenset({
    "cross_capability_refused", "cross_pair_scope_refused", "cross_journal_absent", "cross_publication_pending",
    "cross_legacy_admission_fenced", "cross_record_id_conflict", "cross_delivery_history_lost",
    "cross_pairing_material_unknown", "cross_disabled", "cross_disable_in_progress",
    "cross_delivery_sequence_exhausted", "cross_open_sends_full",
})
# The other machine refused for want of room: retrying cannot help until it prunes (NET-CROSS-CAP-COPY-1).
RECEIVER_FULL = frozenset({"cross_storage_cap"})
# Allocation refusals that no retry can clear: only a new pair resets them.
_UNPAIR_AGAIN = frozenset({"cross_delivery_history_lost", "cross_delivery_sequence_exhausted"})
# Raisable on the send path, rendered by the fallback on purpose: none is a state a
# person can act on beyond running the command again or reading status.
KNOWN_FALLBACK = frozenset({
    "cross_endpoint_unproved", "cross_lan_frame_invalid", "cross_pairing_possession", "cross_pairing_protocol",
    "cross_ssh_input_invalid", "cross_stream_owner_invalid", "cross_transport_receipt_invalid",
    "cross_lan_bind_unapproved",
})
# Raisable at allocation, before anything is sent, with no approved row: the journal's own
# words stand, because the fallback's "cannot tell whether it was received" is untrue there.
# A valid command never reaches either (tested); one that does is a defect.
# `reply` gives `cross_reply_question_unknown` its own words, and nothing else answers a question.
KNOWN_RAW = frozenset({"cross_delivery_request_invalid", "cross_sender_replay_invalid", "cross_reply_question_unknown"})


def is_peer_address(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def command_root(root) -> str:
    return shlex.quote(str(root.path))


def parse(value, root):
    """`(label, node)`, or the refusal before anything is allocated. Groups never parse."""
    match = _ADDRESS.fullmatch(value) if isinstance(value, str) else None
    if match is None or IDENTIFIER_PATTERN.fullmatch(match.group(2)) is None:
        raise ProtocolRefusal("address_invalid", COPY["cross.peer.address_invalid"].format(value=value),
                              COPY["cross.peer.address_invalid.remedy"].format(root=command_root(root)))
    return match.group(1), match.group(2)


def require_key(key):
    if key is None:
        raise ProtocolRefusal("arguments_invalid", COPY["cross.peer.key_required"],
                              COPY["cross.peer.key_required.remedy"])
    if not isinstance(key, str) or _KEY.fullmatch(key) is None:
        raise ProtocolRefusal("idempotency_key_invalid", COPY["cross.peer.key_invalid"].format(key=key),
                              COPY["cross.peer.key_invalid.remedy"])
    return key


def refuse_option(option):
    raise ProtocolRefusal("arguments_invalid", COPY["cross.peer.option_unsupported"].format(option=option),
                          COPY["cross.peer.option_unsupported.remedy"].format(option=option))


def _store_name():
    return COPY["cross.peer.c6.store." + ("keychain" if sys.platform == "darwin" else "secret_service")]


def _store_refusal(refusal, root):
    """No key store, no message. A package or a checkout keeps its own cause: it can never have been turned on."""
    from .cross_optin import not_from_source

    if not_from_source():
        from .cross_optin import _SOURCE_ONLY, _SOURCE_ONLY_NEXT

        return ProtocolRefusal(refusal.code, _SOURCE_ONLY + " " + _NOTHING, _SOURCE_ONLY_NEXT)
    command = f"floati cross status --root {command_root(root)}"
    return ProtocolRefusal(refusal.code, COPY["cross.peer.c6"].format(store=_store_name()) + " " + _NOTHING,
                           COPY["cross.peer.c6.remedy"].format(command=command))


def resolve(records, label, root):
    """The one active pair with this label, as `(pair_id, outbound direction)`."""
    for pair_id, body in sorted(project(records).active_pairs.items()):
        if body.get("label") == label and body.get("role") in ("S", "T"):
            return pair_id, "S-to-T" if body["role"] == "S" else "T-to-S"
    raise ProtocolRefusal("cross_peer_unknown", COPY["cross.peer.unknown"].format(label=label),
                          COPY["cross.peer.unknown.remedy"].format(root=command_root(root)))


def _allocation_refusal(refusal, *, label, pair, sender, root, registry):
    """The approved words for a refusal before allocation or dial; anything else is unchanged."""
    values = {"label": label, "pair": pair, "root": command_root(root)}
    code = refusal.code
    if code == "cross_capability_refused":
        # No per-pair permission exists: this is the sender check (Addendum A, owed A).
        # A sender that is still active leaves the journal's own refusal unchanged.
        try:
            registry.resolve_node_id(sender, field="sender", unknown_code="unknown_sender")
        except ProtocolRefusal as unknown:
            return ProtocolRefusal(code, unknown.detail + ". " + _NOTHING, unknown.remedy)
        return refusal
    if code == "cross_publication_pending":
        return ProtocolRefusal(code, COPY["cross.peer.alloc." + code], COPY["cross.peer.g1.remedy"].format(**values))
    if code in _UNPAIR_AGAIN:
        return ProtocolRefusal(code, COPY["cross.peer.alloc." + code].format(**values),
                               COPY["cross.peer.unpair_again.remedy"].format(**values))
    if code == "cross_disabled":
        return ProtocolRefusal(code, COPY["cross.peer.g2.disabled"] + " " + _NOTHING,
                               COPY["cross.peer.g2.disabled.remedy"].format(**values))
    if code == "cross_disable_in_progress":
        return ProtocolRefusal(code, COPY["cross.peer.g2.disabling"] + " " + _NOTHING,
                               COPY["cross.peer.g2.disabling.remedy"].format(**values))
    if code == "cross_storage_cap":
        # The pair's own cap has its own words only when the raising site says so; otherwise the folder-wide
        # words, which are true whichever limit bound (NET-CROSS-CAP-COPY-1).
        row = "cross.peer.alloc.cross_storage_cap" + ("" if getattr(refusal, "limit", None) == "pair" else ".root")
        return ProtocolRefusal("cross_storage_cap", COPY[row].format(**values), COPY[row + ".remedy"].format(**values))
    if code in ALLOCATION:
        return ProtocolRefusal(code, COPY["cross.peer.alloc." + code].format(**values),
                               COPY["cross.peer.alloc." + code + ".remedy"].format(**values))
    return refusal


def render(status, *, label, node, pair, root, verb, detail=None, no_route=False):
    """`(result, copy, remedy)` for one receipt status. `detail` is the raised failure's own words."""
    values = {"label": label, "node": node, "pair": pair, "root": command_root(root),
              "receipt": status.receipt_id, "code": status.code}
    outcome, code = status.outcome, status.code
    if outcome == "delivered_remote":
        if status.unreached == "none":
            return "ok", COPY["cross.peer.delivered.no_connection"].format(**values), None
        if status.unreached is not None:
            phrase = COPY["cross.peer.dial." + (status.unreached if status.unreached in DIAL_PHRASES else "other")]
            return "ok", COPY["cross.peer.delivered.unreached"].format(phrase=phrase, **values), None
        return "ok", COPY["cross.peer.delivered"].format(**values), None
    if outcome == "refused_remote":
        if code not in REFUSED_CAUSES:
            return "degraded", COPY["cross.peer.fallback"].format(**values), COPY["cross.peer.frame.remedy"].format(**values)
        row = "cross.peer.refused." + code
        tail = "" if code == "cross_withdrawn" else " " + COPY["cross.peer.refused.tail"]
        return "refused", COPY[row].format(**values) + tail, COPY[row + ".remedy"].format(**values)
    if outcome == "transient_refused" and code in RECEIVER_FULL:
        return ("degraded", COPY["cross.peer.receiver_full"].format(**values),
                COPY["cross.peer.receiver_full.remedy"].format(**values))
    if outcome == "transient_refused" and code in TRANSIENT_REASONS:
        reason = COPY[TRANSIENT_REASONS[code]]
        return ("degraded", COPY["cross.peer.transient"].format(reason=reason, **values),
                COPY["cross.peer.transient.remedy"])
    if code in SETTLED:
        return ("refused", COPY["cross.peer.alloc." + code].format(**values),
                COPY["cross.peer.unpair_again.remedy"].format(**values))
    header = COPY["cross.peer.unknown." + {"ask": "question", "reply": "reply"}.get(verb, "message")].format(**values)
    retry = " " + COPY["cross.peer.unknown.retry_key"]
    if verb == "ask" and UNKNOWN_CAUSES.get(code) == "cross.peer.run_again":
        return "degraded", COPY["cross.peer.ask.unknown"].format(**values), COPY["cross.peer.ask.unknown.remedy"]
    if code in UNKNOWN_CAUSES:
        return ("degraded", header + " " + COPY["cross.peer.unknown." + code],
                COPY[UNKNOWN_CAUSES[code]].format(**values) + retry)
    if code == "cross_publication_pending":
        return "degraded", header + " " + COPY["cross.peer.g1"], COPY["cross.peer.g1.remedy"].format(**values)
    if code == "cross_transport_ssh_failed" and detail in PEER_REASONS:
        words = "cross.peer.dial." + detail
        return "degraded", header + " " + COPY[words].format(**values), COPY[words + ".remedy"] + retry
    if code in DIAL_PHRASES:
        cause = COPY["cross.peer.dial"].format(phrase=COPY["cross.peer.dial." + code], **values)
        if code == "cross_gate_exhausted":
            remedy = COPY["cross.peer.unpair_again.remedy"].format(**values)
        elif code == "cross_lan_address_invalid":
            remedy = COPY["cross.peer.dial.cross_lan_address_invalid.remedy"].format(**values)
        else:
            # The other machine may have ended the pair: running it again then never works.
            unpair = f"floati cross unpair --root {values['root']} --pair-id {pair}"
            remedy = COPY["cross.peer.dial.remedy"] + retry + " " + COPY["cross.peer.dial.remedy.ended"].format(command=unpair)
        return "degraded", header + " " + cause, remedy
    if code == "cross_gate_ownership_unproved":
        return ("degraded", header + " " + COPY["cross.peer.dial." + code],
                COPY["cross.peer.g5.remedy"].format(**values))
    if code == "cross_pin_mismatch":
        return ("degraded", header + " " + COPY["cross.peer.dial." + code].format(**values),
                COPY["cross.peer.dial.cross_pin_mismatch.remedy"])
    if code == "cross_transport_grant_unproved" and verb == "reply" and no_route:
        # Only a reply from a machine whose grant only receives (SSH relay, direct bind): the asker must connect.
        return ("degraded", header + " " + COPY["cross.peer.reply.no_route"].format(**values),
                COPY["cross.peer.reply.no_route.remedy"].format(**values))
    if code == "cross_transport_grant_unproved" and verb in ("send", "ask") and no_route:
        # The same selector for a plain send or ask: re-pairing cannot give a receive-only grant a dial.
        return ("degraded", header + " " + COPY["cross.peer.no_route"].format(**values),
                COPY["cross.peer.no_route.remedy"].format(**values))
    if code in RAISED_REMEDY and isinstance(detail, str) and detail:
        return "degraded", header, detail
    if code in FRAME_REFUSALS:
        return "degraded", header + " " + COPY["cross.peer.frame"], COPY["cross.peer.frame.remedy"].format(**values) + retry
    return "degraded", COPY["cross.peer.fallback"].format(**values), COPY["cross.peer.frame.remedy"].format(**values)


def request(verb, *, pair, direction, sender, node, repo, sha, doc, note, message_class="normal"):
    return {"verb": verb, "envelope_fields": {
        "v": 5, "kind": "ask_question" if verb == "ask" else "message", "message_class": message_class,
        "pair_id": pair, "direction": direction, "sender_node": sender, "recipient_node": node,
        "reply_to": None, "repo": repo, "sha": sha, "doc": doc, "note": note,
    }}


def question_id(record_id):
    match = _OUTBOUND.fullmatch(record_id) if isinstance(record_id, str) else None
    return None if match is None else match.group(1)


def _hold(until, clock):
    """The monotonic deadline an ask holds its session to: the ask's own, within the silent-hold bound."""
    return monotonic() + max(0.0, min(until - clock(), _HOLD_SECONDS))


def _still_paired(peer, pair):
    """False once this pair is revoked or this folder's cross-machine is being turned off. A doubt is not a no.

    A complete stop leaves a journal that never reads as settled again, so a stop is also looked for on disk as it is.
    """
    try:
        state = project(peer.journal.read_committed(require_settled=True).records)
    except (ProtocolRefusal, OSError):
        try:
            return "disable_started" not in project(peer.journal.inspect_disk().records).phases
        except (FloatiError, OSError):
            return True
    return pair in state.active_pairs and "disable_started" not in state.phases


def _offer(peer, verb, pair, *, until, clock, pause, repeat):
    """R8.4's hand-off: `hand_off(record_id, sender)` for `InstalledPeer.send`.

    It offers an allocated outbound to the owner of a live stream from `pair` (the SSH endpoint
    process holding it, then the LAN listener), which authorizes it again and sends it on that
    live open. No live stream, answered or raised as `cross_stream_owner_invalid`, and a channel
    this command cannot reach, both return None, so the caller dials as before. With `repeat`
    (a reply with no dial route) it keeps offering, each hand-off waiting at most 60 s, until
    `until`, also after a connection that ended before the receipt (R12 Am5.9); otherwise it looks once.
    """
    from .cross_channel import request_local_send, require_matching_channel_root

    require_matching_channel_root(peer.journal.directory)

    def offer(record_id, sender):
        offered, unclear = False, None
        while True:
            if offered:
                settled = peer.receipt(record_id)  # Its receipt may have been recorded after all.
                if settled.outcome != "UNKNOWN":
                    return settled
                if not _still_paired(peer, pair):
                    return None  # Unpaired or turned off while it waited: the dial gives that its own words.
            offered = True
            remaining = until - clock()
            if remaining <= 0:
                return unclear
            try:
                status = request_local_send(peer.journal.directory, verb, pair, record_id, sender,
                                            monotonic() + min(remaining, _HANDOFF_SECONDS))
            except (ProtocolRefusal, OSError) as exc:
                if isinstance(exc, ProtocolRefusal) and exc.code == "host_temp_root_invalid":
                    raise  # An owner may have started since the preflight.
                status = None  # No owner process here publishes a channel, or none can be reached.
            if status is not None and (status.outcome != "UNKNOWN" or status.code not in _OFFER_AGAIN):
                return status
            if not repeat:
                return None if status is None or status.code == "cross_stream_owner_invalid" else status
            if status is not None and status.code != "cross_stream_owner_invalid":
                unclear = status
            pause(min(_OFFER_PAUSE, max(0.0, until - clock())))

    return offer


def await_answer(journal, *, pair, question, asker, node, wait_seconds, clock=monotonic, pause=sleep, redial=None):
    """The correlated remote answer or decline to one question, read from the committed journal.

    `redial()` (NET-CROSS-1f) is the asker's re-dial of the same ask, run with backoff while no
    answer is committed (section 3.6.1, l.3876): a machine that can only dial out receives its
    answer in a session it opened. A re-dial that returns `(state, evidence)` ends the ask with it.
    """
    deadline = clock() + wait_seconds
    backoff = list(_REDIAL)
    next_dial = clock() + backoff[0]
    while True:
        try:
            records = journal.read_committed(require_settled=True).records
        except (FloatiError, OSError):
            records = ()
        for row in records:
            envelope = row.get("envelope") if row.get("kind") == "remote_inbound" else None
            if (isinstance(envelope, dict) and row.get("pair_id") == pair
                    and envelope.get("kind") in ("ask_answer", "ask_decline")
                    and envelope.get("reply_to") == question and envelope.get("sender_node") == node
                    and envelope.get("recipient_node") == asker and isinstance(row.get("local_message_id"), str)):
                if envelope["kind"] == "ask_answer":
                    return "answered", {"outcome": "answered", "question_id": question,
                                        "answer_id": row["local_message_id"], "answer_note": envelope["note"]}
                return "declined", {"outcome": "declined", "question_id": question,
                                    "decline_id": row["local_message_id"], "reason": envelope["note"]}
        if clock() >= deadline:
            return "timeout", {"outcome": "UNKNOWN", "code": "ask_timeout", "question_id": question}
        if redial is not None and clock() >= next_dial:
            ended = redial()
            if ended is not None:
                return ended  # The re-dial itself was refused in a way that ends the ask.
            backoff = backoff[1:] or backoff
            next_dial = clock() + backoff[0]
        pause(_POLL)


class SendLine:
    """This machine's sends, asks and replies take turns, one at a time (R12 Am5.7).

    Two at once record receipts under each other's checked inventory and wait out the journal lock. The turn is a
    lock on the key store's own folder: it adds no file, the kernel frees it when a process dies, and nothing else
    locks that folder. (The pairs folder would not do: `disable` and `unpair` lock it to remove key files.) It is
    taken before the store or the journal is read and left once the outcome is settled. The listener, the SSH
    endpoint and every other command never take it. Without the folder there is no pair, so there is no line.
    """

    def __init__(self, root, until, *, clock, pause):
        self._folder, self._until, self._clock, self._pause = root.tenant_home / STORE_FOLDER, until, clock, pause
        self._root, self._held = root, None

    def __enter__(self):
        try:
            held = os.open(self._folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return self
        except OSError:
            raise ProtocolRefusal(
                "cross_pairing_material_unknown", COPY["cross.peer.alloc.cross_pairing_material_unknown"],
                COPY["cross.peer.alloc.cross_pairing_material_unknown.remedy"].format(
                    root=command_root(self._root))) from None
        try:
            waited = False
            while True:
                # Waking late is not being in time: the rest of the window belongs to the command's own connection.
                if waited and self._clock() >= self._until:
                    raise ProtocolRefusal("cross_sending_busy", COPY["cross.peer.sending_busy"], COPY["cross.peer.run_again"])
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    waited = True
                    self._pause(_LINE_PAUSE)
        except BaseException:
            os.close(held)
            raise
        self._held = held
        return self

    def leave(self):
        held, self._held = self._held, None
        if held is not None:
            os.close(held)

    def __exit__(self, *_):
        self.leave()


def dispatch(args, root, *, verb, open_peer, registry, deadline_seconds=60, clock=monotonic, pause=sleep):
    """One peer-addressed ask or send, through the admitted installed services."""
    label, node = parse(args.recipient, root)
    key = require_key(args.idempotency_key)
    registry.resolve_node_id(args.sender, field="sender", unknown_code="unknown_sender")
    started = clock()
    with SendLine(root, started + deadline_seconds - _LINE_KEEPS, clock=clock, pause=pause) as line:
        return _dispatch(args, root, line, label, node, key, verb=verb, open_peer=open_peer, registry=registry,
                         started=started, deadline_seconds=deadline_seconds, clock=clock, pause=pause)


def _answer_fits(journal, pair):
    """Whether this pair has room for one more received message, so that an answer could still come in. A doubt is a yes."""
    try:
        state = project(journal.read_committed(require_settled=True).records)
    except (FloatiError, OSError):
        return True
    # Its sequence is still unknown. In this private projection allow the answer to fill
    # one missing inbound number on this pair. Unanswered sends still need their full reserve.
    for scope, (highest, held, frontier) in state.received.items():
        if scope[0] == pair and highest - frontier > held:
            state.received[scope] = highest, held + 1, frontier
            break
    return message_fits(state, {"kind": "remote_inbound", "pair_id": pair}, Budget(KIB + 3 * COMPLETION_PRICE, 4))


def _dispatch(args, root, line, label, node, key, *, verb, open_peer, registry, started, deadline_seconds, clock,
              pause):
    peer, records = _open_admitted(root, open_peer, label=label, sender=args.sender, registry=registry)
    pair, direction = resolve(records, label, root)
    body = request(verb, pair=pair, direction=direction, sender=args.sender, node=node, repo=args.repo,
                   sha=args.sha, doc=args.doc, note=args.note,
                   message_class=getattr(args, "message_class", "normal") or "normal")
    no_route = _receives_only(project(records).active_pairs.get(pair) or {})
    capability = Capability("L", pair, verb=verb)
    # NET-CROSS-1f (b): one short look for a live stream from the pair, before any dial.
    look = clock() + _PROBE_SECONDS
    options = {"hand_off": _offer(peer, verb, pair, until=look, clock=clock, pause=pause, repeat=False),
               "settled": line.leave}
    if verb == "ask":
        until = clock() + args.wait_seconds
        options["hold_for_answer"] = _hold(until, clock)  # (a): an accepted ask holds its session.
    try:
        status = peer.send(capability, key, body, deadline=started + _PROBE_SECONDS + deadline_seconds, **options)
    except ProtocolRefusal as refusal:
        raise _allocation_refusal(refusal, label=label, pair=pair, sender=args.sender, root=root,
                                  registry=registry) from refusal
    result, text, remedy = render(status, label=label, node=node, pair=pair, root=root, verb=verb,
                                  detail=status.detail, no_route=no_route)
    evidence = {"outcome": status.outcome, "code": status.code, "record_id": status.record_id,
                "receipt_id": status.receipt_id, "recipient": args.recipient, "pair_id": pair,
                "copy": text, "remedy": remedy, **({} if status.unreached is None else {"connected": False})}
    if status.outcome == "refused_remote":
        evidence["detail"] = text
    if verb != "ask" or status.outcome != "delivered_remote":
        return result, evidence
    line.leave()  # A handed-off or earlier-delivered question: the answer is waited for outside the line.

    question = question_id(status.record_id)

    def redial():
        """(c) The same ask again, same key and item, holding its new session (l.3876, l.1271).

        At this machine's cap the answer could not be admitted here, so no re-dial can ever carry it: the ask ends
        now with CAP-COPY's words (seat 80's ruling), not a timeout. The dial itself always has room (R12 Am5.17).
        """
        again = clock()
        try:
            if not _answer_fits(peer.journal, pair):
                full = ProtocolRefusal("cross_storage_cap", "this pair has no room for the answer", "prune this pair")
                full.limit = "pair"
                raise full
            with SendLine(root, min(until, again + deadline_seconds - _LINE_KEEPS), clock=clock, pause=pause) as turn:
                peer.send(capability, key, body, deadline=again + deadline_seconds,
                          hold_for_answer=_hold(until, clock), raise_dial_refusals=_ENDS_THE_ASK, settled=turn.leave)
        except ProtocolRefusal as refusal:
            if refusal.code in _ENDS_THE_ASK:
                words = _allocation_refusal(refusal, label=label, pair=pair, sender=args.sender, root=root,
                                            registry=registry)
                # A re-dial exists only after a delivered ask (dispatch returned above for every other outcome),
                # so the question was received and "Nothing was sent." would be untrue (seat 80, OPUS-RULED).
                row = "cross.peer.ask.delivered_cap" + ("" if getattr(refusal, "limit", None) == "pair" else ".root")
                return "refused", {"outcome": "UNKNOWN", "code": words.code, "question_id": question,
                                   "copy": COPY[row].format(label=label), "remedy": words.remedy}
        except (FloatiError, OSError, EOFError):
            pass  # The journal decides: the next read sees whatever this session carried.
        return None

    state, answer = await_answer(peer.journal, pair=pair, question=question,
                                 asker=args.sender, node=node, wait_seconds=max(0.0, until - clock()),
                                 clock=clock, pause=pause, redial=None if no_route else redial)
    return state, dict(answer, delivery=evidence)


# ---------------------------------------------------------------------------
# NET-CROSS-1e-iii: answering a question that came from another machine.
# ---------------------------------------------------------------------------

def _reply_refusal(code, key, remedy=None, **values):
    return ProtocolRefusal(code, COPY[key].format(**values), None if remedy is None else COPY[remedy].format(**values))


def _question(args, root, records):
    """The accepted, released remote question `--reply-to` names, for `--from`, addressed back by `--to`.

    Returns `(row, pair_body)`; every refusal comes before anything is allocated.
    """
    values = {"id": args.reply_to, "recipient": args.sender, "root": command_root(root)}
    row = next((row for row in records if row.get("kind") == "remote_inbound"
                and row.get("local_message_id") == args.reply_to and row.get("recipient") == args.sender
                and isinstance(row.get("envelope"), dict)), None)
    if row is None:
        raise _reply_refusal("cross_reply_question_unknown", "cross.peer.reply.unknown_question",
                             "cross.peer.reply.unknown_question.remedy", **values)
    envelope = row["envelope"]
    if envelope.get("kind") != "ask_question":
        raise _reply_refusal("cross_reply_not_a_question", "cross.peer.reply.not_a_question", **values)
    pair_body = project(records).active_pairs.get(row["pair_id"])
    if pair_body is None or pair_body.get("role") not in ("S", "T"):
        raise _reply_refusal("cross_reply_pair_inactive", "cross.peer.reply.pair_inactive", **values)
    label, node = row["peer_label_at_commit"], envelope["sender_node"]
    if args.recipient != f"peer:{label}/{node}":
        raise _reply_refusal("cross_reply_wrong_peer", "cross.peer.reply.wrong_peer", label=label, node=node, **values)
    if not any(other.get("kind") == "remote_presented" and row["id"] in shown(other)
               and other.get("recipient") == args.sender for other in records):
        raise _reply_refusal("cross_reply_not_presented", "cross.peer.reply.not_presented",
                             "cross.peer.reply.not_presented.remedy", **values)
    return row, pair_body


def _open_admitted(root, open_peer, *, sender, registry, label=""):
    try:
        peer = open_peer(root)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_key_store_unavailable":
            raise _store_refusal(refusal, root) from refusal
        raise
    try:
        records = peer.journal.read_committed(require_settled=True).records
    except ProtocolRefusal as refusal:
        if peer.journal.read_off() is not None:  # A complete stop leaves a history that no other read settles.
            raise ProtocolRefusal("cross_disabled", COPY["cross.peer.g2.disabled"] + " " + _NOTHING,
                                  COPY["cross.peer.g2.disabled.remedy"].format(root=command_root(root))) from refusal
        raise _allocation_refusal(refusal, label=label, pair="", sender=sender, root=root,
                                  registry=registry) from refusal
    return peer, records


def _admit_reply(args, root, registry):
    parse(args.recipient, root)
    registry.resolve_node_id(args.sender, field="sender", unknown_code="unknown_sender")


def _receives_only(pair_body):
    from .cross_dial import receives_only

    return receives_only(pair_body)


def reply(args, root, *, open_peer, registry, clock=monotonic, pause=sleep, deadline_seconds=60):
    """`ask --reply-to rmsg-… --disposition answer|decline --to peer:LABEL/NODE`: one answer or decline.

    NET-CROSS-1f (d): with no dial route to the asker, the answer can travel only on a stream the
    asker opened, so the command keeps offering it until its own deadline (`--wait-seconds`, else
    60 s); the asker re-dials with backoff meanwhile. Past the deadline it keeps the no-route row.
    """
    key = require_key(args.idempotency_key)
    _admit_reply(args, root, registry)
    started = clock()
    with SendLine(root, started + deadline_seconds - _LINE_KEEPS, clock=clock, pause=pause) as line:
        return _reply(args, root, line, key, open_peer=open_peer, registry=registry, started=started, clock=clock,
                      pause=pause, deadline_seconds=deadline_seconds)


def _reply(args, root, line, key, *, open_peer, registry, started, clock, pause, deadline_seconds):
    peer, records = _open_admitted(root, open_peer, sender=args.sender, registry=registry)
    row, pair_body = _question(args, root, records)
    envelope = row["envelope"]
    label, node, pair = row["peer_label_at_commit"], envelope["sender_node"], row["pair_id"]
    answer = args.disposition == "answer"
    body = {"verb": "send", "envelope_fields": {
        "v": 5, "kind": "ask_answer" if answer else "ask_decline", "message_class": "normal", "pair_id": pair,
        "direction": "S-to-T" if pair_body["role"] == "S" else "T-to-S", "sender_node": args.sender,
        "recipient_node": node, "reply_to": row["envelope_id"],
        "repo": args.repo if answer else None, "sha": args.sha if answer else None,
        "doc": args.doc if answer else None, "note": args.note if answer else args.reason,
    }}
    no_route = _receives_only(pair_body)
    # --wait-seconds, when given, is the answering command's own deadline; otherwise 60 s (seat 80's ruling).
    # Safe either way: the asker's backoff re-dials at least every 30 s.
    wait = getattr(args, "wait_seconds", None)
    offer_seconds = deadline_seconds if wait is None else wait
    until = clock() + (offer_seconds if no_route else _PROBE_SECONDS)
    offer = _offer(peer, "send", pair, until=until, clock=clock, pause=pause, repeat=no_route)

    def waiting(record_id, sender):
        line.leave()  # Its item is allocated. It may now wait as long as the person allowed for the asker to connect.
        return offer(record_id, sender)

    # Without a route the offers are the send. With one, the dial gets what is left of this command's own window.
    deadline = (until if no_route else started + _PROBE_SECONDS) + deadline_seconds
    try:
        status = peer.send(Capability("L", pair, verb="send"), key, body, deadline=deadline,
                           hand_off=waiting if no_route else offer, settled=line.leave)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_reply_question_unknown":  # A prune retired it after this command had looked.
            raise _reply_refusal(refusal.code, "cross.peer.reply.unknown_question",
                                 "cross.peer.reply.unknown_question.remedy", id=args.reply_to, recipient=args.sender,
                                 root=command_root(root)) from refusal
        raise _allocation_refusal(refusal, label=label, pair=pair, sender=args.sender, root=root,
                                  registry=registry) from refusal
    result, text, remedy = render(status, label=label, node=node, pair=pair, root=root, verb="reply",
                                  detail=status.detail, no_route=no_route)
    return result, {"outcome": status.outcome, "code": status.code, "record_id": status.record_id,
                    "receipt_id": status.receipt_id, "recipient": args.recipient, "pair_id": pair,
                    "question_id": args.reply_to, "disposition": args.disposition, "copy": text, "remedy": remedy,
                    **({"detail": text} if status.outcome == "refused_remote" else {}),
                    **({} if status.unreached is None else {"connected": False})}


def present(args, root, *, open_peer, registry):
    """`ask --reply-to rmsg-… --disposition present`: the 1e-i release of that one question."""
    from .cross_inbox import drain

    _admit_reply(args, root, registry)
    peer, records = _open_admitted(root, open_peer, sender=args.sender, registry=registry)
    row = next((row for row in records if row.get("kind") == "remote_inbound"
                and row.get("local_message_id") == args.reply_to and row.get("recipient") == args.sender
                and isinstance(row.get("envelope"), dict)), None)
    values = {"id": args.reply_to, "recipient": args.sender, "root": command_root(root)}
    if row is None:
        raise _reply_refusal("cross_reply_question_unknown", "cross.peer.reply.unknown_question",
                             "cross.peer.reply.unknown_question.remedy", **values)
    if row["envelope"].get("kind") != "ask_question":
        raise _reply_refusal("cross_reply_not_a_question", "cross.peer.reply.not_a_question", **values)
    items, trailer = drain(peer.journal, args.sender, args.session, root=root,
                           hold=lambda messages: [message for message in messages if message["id"] == args.reply_to])
    return ("ok" if items else "degraded"), {"remote_messages": items, "remote_trailer": trailer,
                                             "question_id": args.reply_to}
