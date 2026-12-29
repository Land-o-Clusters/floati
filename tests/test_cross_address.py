"""NET-CROSS-1c: a local ask or send to one node on a paired machine, as `peer:LABEL/NODE`.

Every expected string below is the architect's approved copy, written out in full, so a
changed word goes RED. The end-to-end cases run the real installed composition over
loopback TLS 1.3 on the SSH route, with one forked receiver per connection.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase, mock
import fcntl
import os
import re
import shlex
import signal
import subprocess
import sys
import threading

from floati import cross_address as peer, cross_python
from floati.cross_session import ReceiptStatus
from floati.errors import ProtocolRefusal
import tests.test_cross_lan as lan
import tests.test_cross_peer as installed


ROOT = SimpleNamespace(path=Path("/fleet one"), tenant_home=Path("/fleet one"))
QUOTED = "'/fleet one'"
PAIR = "6e5adfd61c91fc7e638d59c5355fde1e"
RETRY = " It uses the same retry key, so the message is never sent twice."
# NET-CROSS-CAP-COPY-1: this machine's two caps (the pair remedy is Addendum B's; the folder-wide rows are OPUS-RULED).
_PAIR_FULL = "This machine's message history with desk is full, so Floati did not send this. Nothing was sent."
_PAIR_FULL_REMEDY = ("To free space here, prune on desk first. Then run one of your earlier sends to desk again: it still "
                     f"gets through, and it brings that back. Then run floati cross prune --root {QUOTED} --pair-id {PAIR} --archive "
                     "FILE here. Only if desk cannot be reached any more, unpair and pair again.")
_ROOT_FULL = ("This Floati folder's cross-machine history is full across all its pairs, so Floati did not send this. "
              "Nothing was sent.")
_ROOT_FULL_REMEDY = f"floati cross status --root {QUOTED} shows how full each pair is; prune the fullest ones first."


def _status(outcome, code=None, receipt=None, detail=None):
    return ReceiptStatus(outcome, "remote-outbound-" + "a" * 32 + "-renv-" + "b" * 32, receipt, code, detail=detail)


def _render(outcome, code=None, *, verb="send", receipt=None, detail=None):
    return peer.render(_status(outcome, code, receipt, detail), label="desk", node="builder-a", pair=PAIR,
                       root=ROOT, verb=verb, detail=detail)


class AddressTests(TestCase):
    def test_a_peer_address_names_one_label_and_one_node(self):
        self.assertEqual(("desk", "architect-a"), peer.parse("peer:desk/architect-a", ROOT))
        self.assertEqual(("Desk.2_b-c", "n1"), peer.parse("peer:Desk.2_b-c/n1", ROOT))
        self.assertTrue(peer.is_peer_address("peer:desk/a"))
        self.assertFalse(peer.is_peer_address("person:desk"))

    def test_group_forms_and_malformed_addresses_refuse_before_anything_is_sent(self):
        for value in ("peer:", "peer:desk", "peer:desk/", "peer:*", "peer:desk/*", "peer:*/a", "peer:-desk/a",
                      "peer:desk/Builder", "peer:desk/a/b", "peer:desk/a b", "peer:" + "d" * 65 + "/a"):
            with self.subTest(value=value), self.assertRaises(ProtocolRefusal) as refused:
                peer.parse(value, ROOT)
            self.assertEqual("address_invalid", refused.exception.code)
            self.assertEqual(f"{value} is not a peer address. A peer address names one node on one paired machine, "
                             "as peer:LABEL/NODE; groups are not supported. Nothing was sent.", refused.exception.detail)
            self.assertEqual("floati cross status --root '/fleet one' lists this machine's pairs and their labels.",
                             refused.exception.remedy)

    def test_a_peer_message_needs_a_retry_key_in_the_cross_machine_grammar(self):
        with self.assertRaises(ProtocolRefusal) as missing:
            peer.require_key(None)
        self.assertEqual("arguments_invalid", missing.exception.code)
        self.assertEqual("A message to another machine needs --idempotency-key, so a retry can never send it twice. "
                         "Nothing was sent.", missing.exception.detail)
        self.assertEqual("Add --idempotency-key with a name for this message, for example "
                         "--idempotency-key standup-1214.", missing.exception.remedy)
        for key in ("my key", "-first", ".first", "k" * 129, "naïve", ""):
            with self.subTest(key=key), self.assertRaises(ProtocolRefusal) as refused:
                peer.require_key(key)
            self.assertEqual("idempotency_key_invalid", refused.exception.code)
            self.assertEqual(f"{key} cannot be used as a retry key for another machine. Nothing was sent.",
                             refused.exception.detail)
            self.assertEqual("Use 1 to 128 letters, digits, dots, underscores, colons or hyphens, starting with a "
                             "letter or digit.", refused.exception.remedy)
        for key in ("standup-1214", "a", "A.b_c:d-e", "k" * 128):
            self.assertEqual(key, peer.require_key(key))

    def test_an_option_without_a_peer_meaning_refuses_by_name(self):
        for option in ("reply-to", "disposition", "claim"):
            with self.subTest(option=option), self.assertRaises(ProtocolRefusal) as refused:
                peer.refuse_option(option)
            self.assertEqual(f"--{option} cannot be used with a peer: address in this version. Nothing was sent.",
                             refused.exception.detail)
            self.assertEqual(f"Send a new message without --{option}.", refused.exception.remedy)


class RenderTests(TestCase):
    def test_delivered_and_refused_results(self):
        self.assertEqual(("ok", "Delivered to builder-a on desk. Receipt rcpt-1.", None),
                         _render("delivered_remote", receipt="rcpt-1"))
        causes = {
            "cross_node_not_allowed": "desk refused this message: builder-a does not accept messages from this pair.",
            "cross_answer_uncorrelated": "desk refused this answer: it does not match a question it asked.",
            "cross_envelope_invalid": "desk refused this message as malformed.",
        }
        for code, cause in causes.items():
            with self.subTest(code=code):
                result, words, remedy = _render("refused_remote", code, receipt="rcpt-1")
                self.assertEqual(("refused", cause + " It was not shown to anyone there."), (result, words))
                self.assertTrue(remedy)

    def test_transient_refusals_name_their_reason(self):
        reasons = {
            "cross_rate_limited": "it is receiving too many messages",
            "cross_storage_low": "it is low on disk space",
            "cross_disabled": "cross-machine is off there",
            "cross_anchor_behind": "it has maintenance to finish first",
            "remote_below_frontier": "it refused this message for now",
            "remote_envelope_conflict": "it refused this message for now",
        }
        for code, reason in reasons.items():
            with self.subTest(code=code):
                self.assertEqual(
                    ("degraded", f"desk could not take this message right now: {reason}. It was not delivered.",
                     "Run the same command again later. It uses the same retry key, so the message is never sent twice."),
                    _render("transient_refused", code))

    def test_a_full_receiver_says_retrying_will_not_help_until_it_prunes(self):
        """NET-CROSS-CAP-COPY-1: the receiver's cap leaves the transient row; low disk stays transient.

        The frame carries no sub-reason, so the words must be true for the other machine's pair cap, its
        folder-wide budget and its protected close-out reserve alike (OPUS-RULED).
        """
        self.assertEqual(
            ("degraded", "desk has no room left for this message, so it refused it. It was not delivered.",
             "Running the command again will not help until space is freed on desk. Ask whoever uses desk to prune "
             "there (floati cross status on desk shows how full each pair is), then run the same command again. It "
             "uses the same retry key, so the message is never sent twice."),
            _render("transient_refused", "cross_storage_cap"))
        self.assertNotIn("cross_storage_cap", peer.TRANSIENT_REASONS)
        self.assertIn("cross_storage_low", peer.TRANSIENT_REASONS)

    def test_unknown_results_start_with_the_header_and_name_their_cause(self):
        header = "Floati cannot tell whether desk received this message. "
        expected = {
            "cross_peer_receipt_unknown": ("No receipt has come back yet.", "Run the same command again." + RETRY),
            "cross_receipt_unsettled": ("This machine's own record of it is not settled.",
                                        f"floati cross status --root {QUOTED} --repair, then run the same command again."
                                        + RETRY),
            "cross_reconcile_incomplete": ("Checking past receipts with that machine stopped at its limit.",
                                           "Run the same command again to recheck the receipts." + RETRY),
            "cross_stream_interrupted": ("The connection ended before a receipt arrived.",
                                         "Run the same command again." + RETRY),
            "cross_local_output_pending": ("Its result could not be written here yet.",
                                           "Run the same command again." + RETRY),
            "cross_publication_pending": ("Floati could not confirm that the change was saved.",
                                          f"Run floati cross status --root {QUOTED} to check the local record and see "
                                          "any step still pending."),
        }
        for code, (cause, remedy) in expected.items():
            with self.subTest(code=code):
                self.assertEqual(("degraded", header + cause, remedy), _render("UNKNOWN", code))
        question = _render("UNKNOWN", "cross_receipt_unsettled", verb="ask")[1]
        self.assertEqual("Floati cannot tell whether desk received this question. This machine's own record of it "
                         "is not settled.", question)

    def test_an_ask_with_no_receipt_yet_expects_no_answer(self):
        for code in ("cross_peer_receipt_unknown", "cross_stream_interrupted", "cross_local_output_pending"):
            with self.subTest(code=code):
                self.assertEqual(
                    ("degraded", "Floati cannot tell whether desk received the question, so no answer is expected yet.",
                     "Run the same command again. It uses the same retry key, so the question is never asked twice."),
                    _render("UNKNOWN", code, verb="ask"))

    def test_dial_failures_name_what_failed(self):
        header = "Floati cannot tell whether desk received this message. Floati could not reach desk: "
        reached = ("Run the same command again once it can be reached." + RETRY + f" If it keeps failing, run floati cross status --root ROOT on the other machine. If it still lists this pair as published, keep it and check the network. If not, end it here with floati cross unpair --root {QUOTED} --pair-id {PAIR} and pair again.")
        phrases = {
            "cross_transport_unreachable": "nothing answered at its address",
            "cross_transport_ssh_failed": "the SSH connection failed",
            "cross_tls_handshake_failed": "the secure connection could not be set up",
            "cross_lan_session_limit": "it has too many open connections",
            "cross_peer_silent_close": "it closed the connection without answering",
        }
        for code, phrase in phrases.items():
            with self.subTest(code=code):
                self.assertEqual(("degraded", header + phrase + ".", reached), _render("UNKNOWN", code))
        self.assertEqual(("degraded", header + "this pair's message counter is used up.",
                          f"Unpair and pair again: floati cross unpair --root {QUOTED} --pair-id {PAIR}, then see "
                          "floati cross pair show --help."), _render("UNKNOWN", "cross_gate_exhausted"))
        self.assertEqual(("degraded", header + "its recorded address is not one Floati can connect to.",
                          f"floati cross status --root {QUOTED} shows the recorded address. If it is wrong, unpair "
                          "and pair again."), _render("UNKNOWN", "cross_lan_address_invalid"))

    def test_dial_failures_with_their_own_cause(self):
        header = "Floati cannot tell whether desk received this message. "
        self.assertEqual(("degraded", header + "Floati could not verify this pair's counter file, so it did not "
                          "connect.", f"floati cross status --root {QUOTED} --repair. If that cannot fix it, unpair "
                          "here and on the other machine, then pair again."),
                         _render("UNKNOWN", "cross_gate_ownership_unproved"))
        self.assertEqual(("degraded", header + "The machine that answered could not prove it is desk, so Floati did "
                          "not send anything to it.", "Check that machine before you trust it again."),
                         _render("UNKNOWN", "cross_pin_mismatch"))
        for code, detail in (("cross_runtime_unsupported", cross_python.remedy()),
                             ("cross_runtime_unsupported", "The selected SSH client and mode have not been qualified."),
                             ("cross_transport_grant_unproved", "Pair again and choose the transport in your terminal.")):
            with self.subTest(code=code, detail=detail):
                self.assertEqual(("degraded", header.strip(), detail), _render("UNKNOWN", code, detail=detail))

    def test_frame_refusals_settled_history_and_the_fallback(self):
        for code in ("cross_frame_refused", "cross_reconcile_evidence_invalid", "cross_capability_refused"):
            with self.subTest(code=code):
                self.assertEqual(
                    ("degraded", "Floati cannot tell whether desk received this message. The other machine sent "
                     "something Floati could not accept, so it stopped.",
                     f"Run the same command again. If this repeats, floati cross status --root {QUOTED} shows the "
                     "pair's state." + RETRY), _render("UNKNOWN", code))
        self.assertEqual(("refused", "This machine's record of messages with desk no longer matches theirs, usually "
                          "after a restore, so Floati stopped using this pair. Nothing was sent.",
                          f"Unpair and pair again: floati cross unpair --root {QUOTED} --pair-id {PAIR}, then see "
                          "floati cross pair show --help."), _render("UNKNOWN", "cross_delivery_history_lost"))
        self.assertEqual(("degraded", "Floati cannot tell whether desk received this message (cross_endpoint_unproved).",
                          f"Run the same command again. If this repeats, floati cross status --root {QUOTED} shows "
                          "the pair's state."), _render("UNKNOWN", "cross_endpoint_unproved"))


_SEND_PATH = ("cross_session.py", "cross_lan.py", "cross_lan_tls.py", "cross_ssh.py", "cross_dial.py",
              "cross_gate.py", "cross_peer.py", "cross_pair_material.py", "cross_ssh_qualification.py")
_ALLOCATION = ("allocate_outbound", "_require_admitting_pair", "_require_pair_material", "_pair_material_refusal",
               "_pair_pending", "_require_root_providers", "_fence_legacy_pair")


class CensusTests(TestCase):
    """Every code the send path can raise maps to a named row or, knowingly, to the fallback.

    The instrument reads literal codes at their raise sites: whole modules for the session
    and dial, and the named functions for allocation. What it cannot see: a code passed
    through a variable (the session's code sets are added whole for that reason) and a
    refusal built by a helper the lists below do not name.
    """

    @staticmethod
    def _codes(text):
        # A ReceiptStatus's first argument is an outcome, not a code; its code is the `code=` keyword.
        sites = r"(?:ProtocolRefusal|FloatiError|_refuse)\(\s*\"([a-z][a-z0-9_]+)\""
        codes = set(re.findall(sites, text))
        codes |= set(re.findall(r"getattr\(\w+, \"code\", \"([a-z_]+)\"\)", text))
        codes |= set(re.findall(r"\bcode=\"([a-z_]+)\"", text))
        if re.search(r"_refuse\(\)", text):
            codes.add("cross_frame_refused")
        return codes

    def _allocation(self):
        import inspect
        from floati import cross_delivery, cross_journal, cross_reserve

        codes = set()
        for name in _ALLOCATION:
            codes |= self._codes(inspect.getsource(getattr(cross_journal.CrossJournal, name)))
        for helper in (cross_reserve.check_data_scope, cross_delivery.request_commitment, cross_delivery.next_sequence,
                       cross_delivery.validate_outbound, cross_delivery._replay_invalid):
            codes |= self._codes(inspect.getsource(helper))
        return codes

    def _session(self):
        import inspect
        import floati
        from floati import cross_dial, cross_session
        from floati.cross_pair_material import InstalledPairMaterial

        source = Path(floati.__file__).parent
        codes = set()
        for name in _SEND_PATH:
            codes |= self._codes((source / name).read_text(encoding="utf-8"))
        codes |= set(cross_session._TRANSIENT) | set(cross_dial.DIAL_FAILURES)
        # The pairing ceremony's machine-wide lock shares the material module but never runs when sending.
        material = (source / "cross_pair_material.py").read_text(encoding="utf-8")
        self.assertEqual(1, material.count('"cross_pairing_busy"'))
        self.assertIn('"cross_pairing_busy"', inspect.getsource(InstalledPairMaterial.exclusive))
        return codes - {"cross_pairing_busy"}

    def _raisable(self):
        return self._allocation() | self._session()

    def test_every_raisable_code_has_a_row_or_is_knowingly_the_fallback(self):
        named = (set(peer.TRANSIENT_REASONS) | peer.REFUSED_CAUSES | set(peer.UNKNOWN_CAUSES) | peer.DIAL_PHRASES
                 | peer.DIAL_CAUSES | peer.RAISED_REMEDY | peer.FRAME_REFUSALS | peer.SETTLED | peer.RECEIVER_FULL)
        session, allocation = self._session(), self._allocation()
        self.assertEqual([], sorted(session - named - peer.ALLOCATION - peer.KNOWN_FALLBACK),
                         "a new code from the session or dial needs a row, or a knowing fallback")
        self.assertEqual([], sorted(allocation - peer.ALLOCATION - peer.KNOWN_RAW),
                         "a new allocation refusal needs a row, or knowingly keeps the journal's words")
        self.assertEqual(set(), peer.KNOWN_FALLBACK & (named | peer.ALLOCATION))
        self.assertEqual(set(), peer.KNOWN_RAW & peer.ALLOCATION)
        self.assertEqual(set(), peer.KNOWN_FALLBACK - session, "a fallback entry the send path never raises")
        self.assertEqual(set(), peer.KNOWN_RAW - allocation, "a raw entry allocation never raises")

    def test_every_named_code_renders_without_the_fallback(self):
        for code in peer.DIAL_PHRASES | peer.DIAL_CAUSES | set(peer.UNKNOWN_CAUSES) | peer.FRAME_REFUSALS:
            for verb in ("ask", "send"):
                with self.subTest(code=code, verb=verb):
                    self.assertNotIn(f"({code})", _render("UNKNOWN", code, verb=verb)[1])
        for code in peer.RAISED_REMEDY:
            self.assertNotIn(f"({code})", _render("UNKNOWN", code, detail="Its own words.")[1])

    def test_a_pairing_collision_is_unreachable_when_sending(self):
        self.assertNotIn("cross_pairing_collision", self._raisable())


class _Journal:
    directory = Path("/fleet one/cross")

    def __init__(self, records=(), answers=()):
        self.records, self.answers, self.reads = list(records), list(answers), 0

    def read_committed(self, *, require_settled=False):
        self.reads += 1
        if self.reads > 1 and self.answers:
            self.records.append(self.answers.pop(0))
        return SimpleNamespace(records=list(self.records))


def _active(label="desk", role="T", pair=PAIR):
    return {"kind": "cross_pair_active", "id": f"cross-pair-active-{pair}", "pair_id": pair, "label": label,
            "role": role, "opening_id": "c" * 32, "schema_version": 2, "enable_id": "e" * 32,
            "enable_generation": 1, "ceremony_token": "d" * 32, "human_act": {"rendered_digest": "0" * 64}}


class _Peer:
    """`InstalledPeer.send`'s contract: allocate, offer the allocation to `hand_off` if given, else dial."""

    clock = staticmethod(lambda: 0.0)

    def __init__(self, records=(), *, status=None, refusal=None, answers=()):
        self.journal = _Journal(records, answers)
        self.status, self.refusal, self.sent = status, refusal, []
        self.options, self.times, self.dialled = [], [], 0

    def send(self, capability, key, request, *, deadline, **options):
        self.sent.append((capability, key, request))
        self.options.append(options)
        self.times.append(self.clock())
        if self.refusal is not None:
            raise self.refusal
        hand_off = options.get("hand_off")
        if hand_off is not None:
            handed = hand_off(self.status.record_id, request["envelope_fields"]["sender_node"])
            if handed is not None:
                return handed
        self.dialled += 1
        return self.status

    def receipt(self, record_id):
        """The durable status; the double's journal knows only what a test puts in `recorded`."""
        self.asked = getattr(self, "asked", 0) + 1
        return getattr(self, "recorded", None) or _status("UNKNOWN", "cross_peer_receipt_unknown")


class _Registry:
    def __init__(self, active=("local",)):
        self.active = set(active)

    def resolve_node_id(self, node, *, field, unknown_code):
        if node not in self.active:
            raise ProtocolRefusal(unknown_code, f"message refused: unknown sender {node!r}; registered active nodes: local",
                                  "pass --from as one of the registered nodes named in detail")
        return node


def _args(**overrides):
    values = dict(recipient="peer:desk/builder-a", idempotency_key="standup-1214", sender="local", repo="floati",
                  sha="a" * 40, doc="note.md", note="Which test covers the gate counter?", message_class="normal",
                  wait_seconds=0)
    values.update(overrides)
    return SimpleNamespace(**values)


class DispatchTests(TestCase):
    def _dispatch(self, peer_double, *, verb="send", registry=None, clock=None, pause=None, **overrides):
        opened = []

        def open_peer(root):
            opened.append(root)
            return peer_double

        extra = {} if clock is None else {"clock": clock, "pause": pause or (lambda _seconds: None)}
        result = peer.dispatch(_args(**overrides), ROOT, verb=verb, open_peer=open_peer,
                               registry=registry or _Registry(), **extra)
        return result, opened

    def test_a_send_resolves_the_active_pair_and_dispatches_one_exact_request(self):
        double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
        (state, evidence), _ = self._dispatch(double)
        self.assertEqual("ok", state)
        self.assertEqual("Delivered to builder-a on desk. Receipt rcpt-1.", evidence["copy"])
        capability, key, request = double.sent[0]
        self.assertEqual(("L", PAIR, "send"), (capability.writer, capability.pair_id, capability.verb))
        self.assertEqual("standup-1214", key)
        self.assertEqual({"verb": "send", "envelope_fields": {
            "v": 5, "kind": "message", "message_class": "normal", "pair_id": PAIR, "direction": "T-to-S",
            "sender_node": "local", "recipient_node": "builder-a", "reply_to": None, "repo": "floati",
            "sha": "a" * 40, "doc": "note.md", "note": "Which test covers the gate counter?"}}, request)

    def test_the_direction_follows_this_machine_s_role(self):
        for role, direction in (("S", "S-to-T"), ("T", "T-to-S")):
            double = _Peer([_active(role=role)], status=_status("delivered_remote"))
            self._dispatch(double)
            self.assertEqual(direction, double.sent[0][2]["envelope_fields"]["direction"])

    def test_an_unknown_or_revoked_label_refuses_before_anything_is_allocated(self):
        revoked = {"kind": "cross_pair_revoked", "id": "cross-pair-revoked-x", "pair_id": PAIR, "schema_version": 1}
        for records in ([], [_active(label="other")], [_active(), revoked]):
            with self.subTest(records=records):
                double = _Peer(records)
                with self.assertRaises(ProtocolRefusal) as refused:
                    self._dispatch(double)
                self.assertEqual("cross_peer_unknown", refused.exception.code)
                self.assertEqual("No active pair here is labelled desk. Nothing was sent.", refused.exception.detail)
                self.assertEqual(f"floati cross status --root {QUOTED} lists this machine's pairs. To pair a machine, "
                                 "see floati cross pair show --help.", refused.exception.remedy)
                self.assertEqual([], double.sent)

    def test_refusals_before_the_gate_never_open_the_backend(self):
        cases = ((dict(recipient="peer:desk"), "address_invalid"), (dict(idempotency_key=None), "arguments_invalid"),
                 (dict(idempotency_key="bad key"), "idempotency_key_invalid"), (dict(sender="ghost"), "unknown_sender"))
        for overrides, code in cases:
            with self.subTest(code=code), self.assertRaises(ProtocolRefusal) as refused:
                peer.dispatch(_args(**overrides), ROOT, verb="send", registry=_Registry(),
                              open_peer=lambda root: self.fail("the backend opened before a local refusal"))
            self.assertEqual(code, refused.exception.code)

    def test_a_missing_key_store_refuses_with_c6_and_sends_nothing(self):
        from floati.cross_optin import open_peer
        from floati.root import FloatiRoot

        store = "the macOS login keychain" if __import__("sys").platform == "darwin" else "Linux Secret Service"
        with TemporaryDirectory() as directory:
            root = FloatiRoot.open_direct_home(Path(directory).resolve() / "fleet", create=True)
            for installed, detail, remedy in (
                    ({"install_root": directory}, f"Floati could not use {store} on this machine. Nothing was sent.",
                     f"To see what is missing, run: floati cross status --root {root.path}"),
                    (None, "Cross-machine needs a Floati that was installed from a source checkout. This one was not. "
                           "Nothing was sent.",
                     'The README of Floati shows how, under "Install from a source checkout".')):
                with self.subTest(installed=installed is not None), self.assertRaises(ProtocolRefusal) as refused,\
                        mock.patch("floati.installed_reader.installed_reader_identity", return_value=installed),\
                        mock.patch("floati.cross_optin.open_backend",
                                   side_effect=ProtocolRefusal("cross_key_store_unavailable", "fixture: no key store")):
                    peer.dispatch(_args(), root, verb="send", open_peer=open_peer, registry=_Registry())
                self.assertEqual(("cross_key_store_unavailable", detail, remedy),
                                 (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_allocation_refusals_use_the_approved_words(self):
        expected = {
            "cross_pair_scope_refused": ("The pair with desk is not active here. Nothing was sent.",
                                         f"floati cross status --root {QUOTED} shows its state."),
            "cross_journal_absent": ("This Floati folder has no cross-machine record. Nothing was sent.",
                                     f"floati cross enable --root {QUOTED}"),
            "cross_publication_pending": ("An earlier cross-machine change is not confirmed saved. Nothing was sent.",
                                          f"Run floati cross status --root {QUOTED} to check the local record and "
                                          "see any step still pending."),
            "cross_legacy_admission_fenced": (
                "This folder's cross-machine setup is older than this version's checks. Nothing was sent.",
                f"Turn cross-machine off and on again: floati cross disable --root {QUOTED}, then floati cross enable "
                f"--root {QUOTED}. This removes its pairs, so pair again afterwards."),
            "cross_record_id_conflict": ("That retry key was already used for a different message. Nothing was sent.",
                                         "Repeat the original message exactly, or use a new --idempotency-key."),
            "cross_delivery_history_lost": (
                "This machine's record of messages with desk no longer matches theirs, usually after a restore, so "
                "Floati stopped using this pair. Nothing was sent.",
                f"Unpair and pair again: floati cross unpair --root {QUOTED} --pair-id {PAIR}, then see floati cross "
                "pair show --help."),
            "cross_delivery_sequence_exhausted": (
                "The pair with desk has used all of its message numbers. Nothing was sent.",
                f"Unpair and pair again: floati cross unpair --root {QUOTED} --pair-id {PAIR}, then see floati cross "
                "pair show --help."),
            "cross_pairing_material_unknown": ("Floati could not confirm this pair's key material here. Nothing was sent.",
                                               f"floati cross status --root {QUOTED} --repair"),
            "cross_disabled": ("Cross-machine is off for this Floati folder. Nothing was sent.",
                               f"floati cross enable --root {QUOTED}"),
            "cross_disable_in_progress": ("Cross-machine is being turned off for this Floati folder. Nothing was sent.",
                                          f"Finish with floati cross disable --root {QUOTED}, then turn it on again."),
            # NET-CROSS-CAP-COPY-1: a cap that does not say which limit bound takes the folder-wide words,
            # which are true either way (OPUS-RULED).
            "cross_storage_cap": (_ROOT_FULL, _ROOT_FULL_REMEDY),
        }
        for code, (detail, remedy) in expected.items():
            with self.subTest(code=code), self.assertRaises(ProtocolRefusal) as refused:
                self._dispatch(_Peer([_active()], refusal=ProtocolRefusal(code, "the journal's own words")))
            self.assertEqual((code, detail, remedy),
                             (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_this_machine_s_cap_names_the_limit_that_bound(self):
        """NET-CROSS-CAP-COPY-1: the pair's own cap and the folder-wide budget have different words and remedies."""
        for limit, words in (("pair", (_PAIR_FULL, _PAIR_FULL_REMEDY)), ("root", (_ROOT_FULL, _ROOT_FULL_REMEDY))):
            refusal = ProtocolRefusal("cross_storage_cap", "the journal's own words")
            refusal.limit = limit
            with self.subTest(limit=limit), self.assertRaises(ProtocolRefusal) as refused:
                self._dispatch(_Peer([_active()], refusal=refusal))
            self.assertEqual(("cross_storage_cap", *words),
                             (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_a_capability_refusal_is_the_sender_check(self):
        registry = _Registry()
        refusal = ProtocolRefusal("cross_capability_refused", "lookup requires the authenticated local sender")

        class Retiring(_Peer):
            def send(self, *args, **kwargs):
                registry.active.clear()
                return super().send(*args, **kwargs)

        with self.assertRaises(ProtocolRefusal) as refused:
            self._dispatch(Retiring([_active()], refusal=refusal), registry=registry)
        self.assertEqual("cross_capability_refused", refused.exception.code)
        self.assertEqual("message refused: unknown sender 'local'; registered active nodes: local. Nothing was sent.",
                         refused.exception.detail)
        self.assertEqual("pass --from as one of the registered nodes named in detail", refused.exception.remedy)
        with self.assertRaises(ProtocolRefusal) as kept:
            self._dispatch(_Peer([_active()], refusal=refusal))
        self.assertIs(refusal, kept.exception)

    def _answer(self, kind, *, reply_to="renv-" + "b" * 32, sender="builder-a", recipient="local", pair=PAIR):
        return {"kind": "remote_inbound", "pair_id": pair, "local_message_id": "rmsg-" + "0" * 32,
                "envelope": {"kind": kind, "reply_to": reply_to, "sender_node": sender, "recipient_node": recipient,
                             "note": "test_gate_counter"}}

    def test_an_ask_waits_for_the_correlated_answer_or_decline(self):
        delivered = _status("delivered_remote", receipt="rcpt-1")
        for kind, state, fields in (("ask_answer", "answered", {"answer_id": "rmsg-" + "0" * 32,
                                                                 "answer_note": "test_gate_counter"}),
                                    ("ask_decline", "declined", {"decline_id": "rmsg-" + "0" * 32,
                                                                  "reason": "test_gate_counter"})):
            with self.subTest(kind=kind):
                double = _Peer([_active()], status=delivered, answers=[self._answer(kind)])
                (result, evidence), _ = self._dispatch(double, verb="ask", wait_seconds=30,
                                                       clock=iter(range(10 ** 6)).__next__)
                self.assertEqual(state, result)
                self.assertEqual(dict({"outcome": state, "question_id": "renv-" + "b" * 32}, **fields),
                                 {key: value for key, value in evidence.items() if key != "delivery"})
                self.assertEqual("Delivered to builder-a on desk. Receipt rcpt-1.", evidence["delivery"]["copy"])
                self.assertEqual("ask_question", double.sent[0][2]["envelope_fields"]["kind"])

    def test_an_uncorrelated_answer_never_answers_and_the_wait_ends(self):
        strays = [self._answer("ask_answer", reply_to="renv-" + "c" * 32), self._answer("ask_answer", sender="other"),
                  self._answer("ask_answer", recipient="other"), self._answer("ask_answer", pair="f" * 32),
                  self._answer("message")]
        double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"), answers=strays)
        (result, evidence), _ = self._dispatch(double, verb="ask", wait_seconds=5, clock=iter(range(10 ** 6)).__next__)
        self.assertEqual("timeout", result)
        self.assertEqual({"outcome": "UNKNOWN", "code": "ask_timeout", "question_id": "renv-" + "b" * 32},
                         {key: value for key, value in evidence.items() if key != "delivery"})

    def test_an_ask_that_was_withdrawn_says_so_at_once_and_never_times_out(self):
        double = _Peer([_active()], status=_status("refused_remote", "cross_withdrawn"))
        (result, evidence), _ = self._dispatch(double, verb="ask", wait_seconds=30, clock=lambda: 0.0,
                                               pause=lambda _seconds: self.fail("a withdrawn ask waited"))
        self.assertEqual(("refused", "cross_withdrawn", WITHDRAWN), (result, evidence["code"], evidence["copy"]))

    def test_an_ask_that_was_not_delivered_does_not_wait(self):
        double = _Peer([_active()], status=_status("UNKNOWN", "cross_peer_receipt_unknown"))
        (result, evidence), _ = self._dispatch(double, verb="ask", wait_seconds=30, clock=lambda: 0.0,
                                               pause=lambda _seconds: self.fail("an undelivered ask waited"))
        self.assertEqual(1, double.journal.reads, "an undelivered ask read the journal for an answer")
        self.assertEqual("degraded", result)
        self.assertEqual("Floati cannot tell whether desk received the question, so no answer is expected yet.",
                         evidence["copy"])


WITHDRAWN = ("This message was withdrawn. desk never received it, and it will not be sent. To send it, run the command with a new "
             "--idempotency-key.")
CROSS = Path("/fleet one/cross")
RECORD = _status("UNKNOWN").record_id
_NO_STREAM = "The listener's local request channel is unavailable."


class _Clock:
    """The command's injected clock: `pause` advances it, and nothing real sleeps."""

    def __init__(self):
        self.now, self.paused = 0.0, []

    def __call__(self):
        return self.now

    def pause(self, seconds):
        self.paused.append(seconds)
        self.now += seconds


class _LateJournal(_Journal):
    """The asker's journal: the correlated answer is committed once the asker's clock reaches `at`."""

    def __init__(self, records, answer, clock, at):
        super().__init__(records)
        self.answer, self.clock, self.at = answer, clock, at

    def read_committed(self, *, require_settled=False):
        if self.answer is not None and self.clock() >= self.at:
            self.records.append(self.answer)
            self.answer = None
        return super().read_committed(require_settled=require_settled)


class AskRoundTripWiringTests(TestCase):
    """NET-CROSS-1f: 1c's send and ask and 1e-iii's reply, wired onto the duplex session (NET-LAN-1b-iii).

    (a) an ask holds its session for the answer; (b) an allocated outbound is first offered to the owner of
    a live stream from its pair through R8.4's channel (`cross_channel.request_local_send`), and with none
    a machine with a route dials while one without keeps the no-route rows; (c) a dial-capable asker
    re-dials with backoff until the answer arrives or its deadline passes (section 3.6.1, l.3876); (d) a
    reply with no dial route keeps offering until its own deadline. The channel is a double here; the
    end-to-end case is `tests.test_cross_duplex.AskRoundTripWiringTests`.
    """

    def setUp(self):
        self.handed, self.waits, self.offers = [], [], []

        def local_send(cross, verb, pair_id, record_id, sender, deadline):
            self.handed.append((cross, verb, pair_id, record_id, sender))
            self.waits.append(deadline - monotonic())
            offer = self.offers.pop(0) if self.offers else None
            if offer is None:
                raise ProtocolRefusal("cross_stream_owner_invalid", _NO_STREAM)
            return offer

        patcher = mock.patch("floati.cross_channel.request_local_send", local_send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _answer(self):
        return DispatchTests._answer(self, "ask_answer")

    def _dispatch(self, double, *, verb="send", clock=None, **overrides):
        clock = clock or _Clock()
        double.clock = clock
        return peer.dispatch(_args(**overrides), ROOT, verb=verb, open_peer=lambda root: double,
                             registry=_Registry(), clock=clock, pause=clock.pause)

    def test_an_ask_holds_its_session_for_the_answer_and_a_send_never_holds(self):
        delivered = _status("delivered_remote", receipt="rcpt-1")
        asked = _Peer([_active()], status=delivered, answers=[self._answer()])
        self.assertEqual("answered", self._dispatch(asked, verb="ask", wait_seconds=30)[0])
        hold = asked.options[0].get("hold_for_answer")
        self.assertIsNotNone(hold, "the ask passed no hold to the send path")
        # A monotonic deadline: the ask's own, bounded by the design's silent-hold limit (the 10 s frame gap).
        self.assertTrue(0 < hold - monotonic() <= peer._HOLD_SECONDS, hold - monotonic())
        sent = _Peer([_active()], status=delivered)
        self.assertEqual("ok", self._dispatch(sent)[0])
        self.assertIsNone(sent.options[0].get("hold_for_answer"), "a send held its session")

    def test_an_allocated_outbound_is_offered_to_a_live_stream_before_any_dial(self):
        for verb in ("send", "ask"):
            with self.subTest(verb=verb):
                self.offers = [_status("delivered_remote", receipt="rcpt-handed")]
                double = _Peer([_active()], status=_status("UNKNOWN", "cross_transport_unreachable"),
                               answers=[self._answer()])
                state, evidence = self._dispatch(double, verb=verb, wait_seconds=30)
                self.assertEqual((CROSS, verb, PAIR, RECORD, "local"), self.handed[-1])
                self.assertEqual(0, double.dialled, "the outbound was dialled although a live stream took it")
                delivery = evidence if verb == "send" else evidence["delivery"]
                self.assertEqual(("delivered_remote", "rcpt-handed"), (delivery["outcome"], delivery["receipt_id"]))

    def test_with_no_live_stream_a_machine_with_a_route_dials_after_one_short_look(self):
        # No channel at all (raised), and a channel whose owner holds no stream from the pair (answered).
        for offer in (None, _status("UNKNOWN", "cross_stream_owner_invalid")):
            with self.subTest(offer=offer):
                self.handed, self.waits, self.offers = [], [], [offer]
                double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
                state, evidence = self._dispatch(double)
                self.assertEqual(1, len(self.handed), "the outbound was not offered exactly once before its dial")
                self.assertLessEqual(self.waits[0], peer._PROBE_SECONDS)
                self.assertEqual((1, "ok", "delivered_remote"), (double.dialled, state, evidence["outcome"]))

    def _question(self, role="T"):
        rmsg = "rmsg-" + "0" * 32
        inbound = {"kind": "remote_inbound", "id": "remote-inbound-1", "pair_id": PAIR, "local_message_id": rmsg,
                   "recipient": "local", "peer_label_at_commit": "desk", "envelope_id": "renv-" + "c" * 32,
                   "envelope": {"kind": "ask_question", "sender_node": "builder-a"}}
        presented = {"kind": "remote_presented", "inbound_id": "remote-inbound-1", "recipient": "local"}
        return [_active(role=role), inbound, presented], rmsg

    def _reply(self, double, rmsg, clock, wait_seconds=None, **options):
        args = SimpleNamespace(recipient="peer:desk/builder-a", reply_to=rmsg, sender="local", disposition="answer",
                               note="test_gate_counter", reason=None, repo="floati", sha="a" * 40, doc="note.md",
                               idempotency_key="reply-1", session="sess-a", wait_seconds=wait_seconds)
        return peer.reply(args, ROOT, open_peer=lambda root: double, registry=_Registry(), clock=clock,
                          pause=clock.pause, **options)

    def test_a_reply_without_a_route_keeps_offering_until_its_own_deadline_then_says_so(self):
        records, rmsg = self._question()
        double = _Peer(records, status=_status("UNKNOWN", "cross_transport_grant_unproved"))
        clock = _Clock()
        with mock.patch.object(peer, "_receives_only", return_value=True):
            state, evidence = self._reply(double, rmsg, clock, deadline_seconds=60)
        self.assertGreater(len(self.handed), 1, "the reply offered its answer only once")
        self.assertEqual({(CROSS, "send", PAIR, RECORD, "local")}, set(self.handed))
        self.assertTrue(60 <= clock.now < 62, clock.now)
        self.assertTrue(all(0 < wait <= 60 for wait in self.waits), self.waits)
        # Past its deadline the reply keeps today's fallback: the dial, whose refusal selects the no-route row.
        self.assertEqual((1, "UNKNOWN", "cross_transport_grant_unproved"),
                         (double.dialled, evidence["outcome"], evidence["code"]))
        self.assertEqual("Send the reply again while desk is connected, for example while it is still waiting for "
                         "this answer.", evidence["remedy"])

    def test_a_reply_without_a_route_offers_for_its_wait_seconds_when_given(self):
        # Seat 80's ruling: --wait-seconds, when given, is the answering command's own deadline; the default stays
        # 60 s. Safe because the asker's backoff caps at 30 s, inside every offer.
        records, rmsg = self._question()
        for wait, until in ((150, 150), (0, 0), (None, 60)):
            with self.subTest(wait=wait):
                self.handed = []
                double = _Peer(records, status=_status("UNKNOWN", "cross_transport_grant_unproved"))
                clock = _Clock()
                with mock.patch.object(peer, "_receives_only", return_value=True):
                    self._reply(double, rmsg, clock, wait_seconds=wait)
                self.assertTrue(until <= clock.now < until + 2, (wait, clock.now))
                self.assertEqual(1, double.dialled)

    def test_a_reply_without_a_route_rides_a_stream_that_appears_before_its_deadline(self):
        records, rmsg = self._question()
        self.offers = [None, _status("UNKNOWN", "cross_stream_owner_invalid"),
                       _status("delivered_remote", receipt="rcpt-late")]
        double = _Peer(records, status=_status("UNKNOWN", "cross_transport_grant_unproved"))
        with mock.patch.object(peer, "_receives_only", return_value=True):
            state, evidence = self._reply(double, rmsg, _Clock())
        self.assertEqual(3, len(self.handed))
        self.assertEqual((0, "ok", "delivered_remote", "rcpt-late"),
                         (double.dialled, state, evidence["outcome"], evidence["receipt_id"]))

    def _offered(self, offers, *, recorded=None, wait_seconds=30):
        records, rmsg = self._question()
        self.handed, self.offers = [], list(offers)
        double, clock = _Peer(records, status=_status("UNKNOWN", "cross_transport_grant_unproved")), _Clock()
        double.recorded = recorded
        with mock.patch.object(peer, "_receives_only", return_value=True):
            state, evidence = self._reply(double, rmsg, clock, wait_seconds=wait_seconds)
        return state, evidence, clock, double

    def test_a_waiting_reply_offers_the_same_answer_again_after_an_open_outcome(self):
        for code in ("cross_stream_interrupted", "ledger_lock_timeout", "cross_local_inventory_changed",
                     "cross_stream_owner_invalid"):
            with self.subTest(first_outcome=code):
                state, evidence, clock, double = self._offered(
                    [_status("UNKNOWN", code), _status("delivered_remote", receipt="rcpt-2")])
                self.assertEqual(("ok", "rcpt-2", 0), (state, evidence["receipt_id"], double.dialled))
                self.assertEqual([(CROSS, "send", PAIR, RECORD, "local")] * 2, self.handed)
                self.assertGreaterEqual(clock.now, 1, "it offered again without a pause")

    def test_a_waiting_reply_whose_receipt_arrived_after_all_is_not_offered_again(self):
        state, evidence, _, double = self._offered([_status("UNKNOWN", "cross_stream_interrupted")],
                                                   recorded=_status("delivered_remote", receipt="rcpt-3"))
        self.assertEqual(("ok", "rcpt-3", 1, 0), (state, evidence["receipt_id"], len(self.handed), double.dialled))

    def test_a_waiting_reply_that_is_withdrawn_ends_and_says_so(self):
        state, evidence, _, double = self._offered([_status("UNKNOWN", "cross_stream_interrupted")],
                                                   recorded=_status("refused_remote", "cross_withdrawn"))
        self.assertEqual(("refused", WITHDRAWN, 1, 0), (state, evidence["copy"], len(self.handed), double.dialled))

    def test_a_revoke_or_a_stop_ends_a_waiting_reply_at_its_next_look(self):
        for name, row in (("revoke", {"kind": "cross_pair_revoked", "id": "revoked", "pair_id": PAIR,
                                      "cause": "local", "schema_version": 2, "enable_id": "e" * 32,
                                      "enable_generation": 1}),
                          ("stop", {"kind": "cross_optin", "id": "stop", "phase": "disable_started",
                                    "enable_id": "e" * 32, "enable_generation": 1, "schema_version": 2})):
            with self.subTest(meanwhile=name):
                records, rmsg = self._question()
                self.handed, self.offers = [], [_status("UNKNOWN", "cross_stream_owner_invalid")] * 50
                double, clock = _Peer(records, status=_status("UNKNOWN", "cross_pair_scope_refused")), _Clock()
                double.journal.answers = [row]  # The second read of the journal finds it.
                with mock.patch.object(peer, "_receives_only", return_value=True):
                    _, evidence = self._reply(double, rmsg, clock, wait_seconds=60)
                self.assertEqual((1, 1), (len(self.handed), double.dialled), "it was offered again")
                self.assertLess(clock.now, 3)
                self.assertEqual("cross_pair_scope_refused", evidence["code"])

    def test_a_waiting_reply_ends_at_its_deadline_with_its_last_open_outcome(self):
        state, evidence, clock, double = self._offered([_status("UNKNOWN", "cross_stream_interrupted")])
        self.assertEqual(("degraded", "UNKNOWN", "cross_stream_interrupted", 0),
                         (state, evidence["outcome"], evidence["code"], double.dialled))
        self.assertTrue(30 <= clock.now < 32, clock.now)

    def test_a_waiting_reply_stops_at_any_other_outcome(self):
        for code in ("cross_delivery_history_lost", "cross_reconcile_evidence_invalid", "cross_disabled",
                     "cross_local_output_pending"):
            with self.subTest(outcome=code):
                _, evidence, _, _ = self._offered([_status("UNKNOWN", code)])
                self.assertEqual((code, 1), (evidence["code"], len(self.handed)))

    def test_a_reply_with_a_route_dials_after_one_short_look(self):
        records, rmsg = self._question()
        double = _Peer(records, status=_status("delivered_remote", receipt="rcpt-1"))
        state, evidence = self._reply(double, rmsg, _Clock())
        self.assertEqual((1, 1, "ok"), (len(self.handed), double.dialled, state))

    def test_only_a_missing_inbound_number_on_this_pair_can_make_room_for_the_answer(self):
        from floati import cross_reserve as reserve

        later = dict(kind="remote_inbound", direction="S-to-T", pair_id=PAIR, delivery_seq=2, id="second")
        sent = dict(kind="remote_outbound", schema_version=2, direction="T-to-S", pair_id=PAIR, delivery_seq=1,
                    id="sent", replay_retained=False, replay_price=900)
        other = dict(later, pair_id="f" * 32)
        for records, expect in (([later], True), ([sent], False), ([sent, other], False),
                                ([dict(later, delivery_seq=3)], False), ([sent, later], False)):
            with self.subTest(records=records):
                used = reserve.project(records).pair_data[PAIR]
                with mock.patch.object(reserve, "PAIR_DATA_BUDGET", reserve.Budget(3670016, used.slots + 68)):
                    self.assertEqual(expect, peer._answer_fits(_Journal(records), PAIR))
        clock = _Clock()
        double = _Peer(status=_status("delivered_remote", receipt="rcpt-1"))
        double.journal = _LateJournal([_active(), later], self._answer(), clock, at=3)
        with mock.patch.object(reserve, "PAIR_DATA_BUDGET", reserve.Budget(3670016, 69)):
            state, _ = self._dispatch(double, verb="ask", clock=clock, wait_seconds=20)
        self.assertEqual(("answered", [0, 2]), (state, double.times))

    def test_an_asker_redials_with_backoff_until_the_answer_arrives(self):
        clock = _Clock()
        double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
        double.journal = _LateJournal([_active()], self._answer(), clock, at=90)
        state, evidence = self._dispatch(double, verb="ask", clock=clock, wait_seconds=150)
        self.assertEqual("answered", state)
        self.assertEqual([0, 2, 6, 14, 30, 60], double.times, "the asker did not re-dial with backoff")
        # Every re-dial is the same item: one key, one request, so nothing new is allocated (l.1271).
        self.assertEqual(1, len({(key, repr(request)) for _, key, request in double.sent}))
        self.assertTrue(all(options.get("hold_for_answer") is not None for options in double.options))
        self.assertTrue(all(options.get("hand_off") is None for options in double.options[1:]),
                        "a re-dial offered its ask to a local stream instead of dialling")
        self.assertGreaterEqual(clock.now, 90)

    def test_an_asker_stops_redialling_at_its_deadline(self):
        clock = _Clock()
        double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
        state, evidence = self._dispatch(double, verb="ask", clock=clock, wait_seconds=20)
        self.assertEqual(("timeout", "ask_timeout"), (state, evidence["code"]))
        self.assertEqual([0, 2, 6, 14], double.times)
        # The last hold never outlasts the ask: 6 s were left at the re-dial at 14.
        self.assertLessEqual(double.options[-1]["hold_for_answer"] - monotonic(), 6.0)

    def test_a_capped_redial_of_a_delivered_question_says_it_was_received(self):
        """Seat 80 (OPUS-RULED): the cap hit on a re-dial, after delivery, gets the delivered-ask rows."""

        class RefusingRedial(_Peer):
            def send(self, capability, key, request, *, deadline, **options):
                status = super().send(capability, key, request, deadline=deadline, **options)
                if len(self.sent) > 1:
                    raise self.redial_refusal
                return status

        pair_detail = ("desk received this question, but this machine's history with desk is now full, so Floati "
                       "cannot collect the answer here.")
        root_detail = ("desk received this question, but this Floati folder's cross-machine history is now full "
                       "across all its pairs, so Floati cannot collect the answer here.")
        for limit, detail, remedy in (("pair", pair_detail, _PAIR_FULL_REMEDY), ("root", root_detail, _ROOT_FULL_REMEDY),
                                      (None, root_detail, _ROOT_FULL_REMEDY)):
            with self.subTest(limit=limit):
                double = RefusingRedial([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
                double.redial_refusal = ProtocolRefusal("cross_storage_cap", "cross_storage_cap: the data budget is full")
                if limit is not None:
                    double.redial_refusal.limit = limit
                clock = _Clock()
                state, evidence = self._dispatch(double, verb="ask", clock=clock, wait_seconds=150)
                self.assertEqual(("refused", "cross_storage_cap", detail, remedy),
                                 (state, evidence["code"], evidence["copy"], evidence["remedy"]))
                self.assertNotIn("Nothing was sent", evidence["copy"])
                self.assertEqual("delivered_remote", evidence["delivery"]["outcome"])
                self.assertEqual([0, 2], double.times, "the ask did not end at its first refused re-dial")

    def test_an_asker_with_no_dial_route_never_redials(self):
        clock = _Clock()
        double = _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
        double.journal = _LateJournal([_active()], self._answer(), clock, at=40)
        with mock.patch.object(peer, "_receives_only", return_value=True):
            state, _ = self._dispatch(double, verb="ask", clock=clock, wait_seconds=60)
        self.assertEqual(("answered", [0]), (state, double.times))


class CommandTests(TestCase):
    """The installed `ask` and `send` commands, through the real parser, from a checkout."""

    def setUp(self):
        from tests import test_net_ask_1

        self.fleet = test_net_ask_1.NetAsk1Tests()
        self.fleet.setUp()
        self.addCleanup(self.fleet.doCleanups)

    def _arguments(self, command, *extra, address="peer:desk/builder-a"):
        fixture = self.fleet
        arguments = [command, "--root", str(fixture.fleet), "--from", "red", "--to", address,
                     "--repo", "floati", "--sha", fixture.sha, "--repository", str(fixture.repository),
                     "--doc", "note.md", "--note", "Which test covers the gate counter?",
                     "--idempotency-key", "standup-1214"]
        if command == "ask":
            arguments += ["--session", "sess-red", "--wait-seconds", "0"]
        return arguments + list(extra)

    def _run(self, command, *extra, **options):
        from floati import cli

        args = cli._parser().parse_args(self._arguments(command, *extra, **options))
        return getattr(cli, "_" + command)(args)

    def test_remote_refusals_give_the_agent_the_reason_and_next_step(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from floati.cli import main

        records, question = AskRoundTripWiringTests()._question()
        for row in records[1:]:
            row["recipient"] = "red"
        for code, step in (("cross_node_not_allowed", "--allow builder-a"),
                           ("cross_answer_uncorrelated", "question"),
                           ("cross_envelope_invalid", "new message"),
                           ("cross_withdrawn", "--idempotency-key")):
            reply = code == "cross_answer_uncorrelated"
            args = self._arguments("ask", "--reply-to", question, "--disposition", "answer") if reply else self._arguments("send")
            double = _Peer(records, status=_status("refused_remote", code, receipt="rcpt-1"))
            with self.subTest(code=code), mock.patch("floati.cross_optin.open_peer", return_value=double),\
                    redirect_stdout(StringIO()) as out:
                result = main(args)
                artifact = json.loads(out.getvalue())
                evidence = artifact["evidence"]
                self.assertEqual((20, "refused", code), (result, artifact["status"], evidence["code"]))
                self.assertEqual(evidence["copy"], evidence.get("detail"))
                self.assertIn(step, evidence["remedy"])

    def test_options_without_a_peer_meaning_refuse_before_anything_is_sent(self):
        # NET-CROSS-1e-iii narrows G4 to send: ask --reply-to now answers a question from another machine.
        for command, extra, option in (("send", ("--reply-to", "msg-x"), "reply-to"),
                                       ("send", ("--claim", "/claim.json"), "claim")):
            with self.subTest(command=command, option=option), self.assertRaises(ProtocolRefusal) as refused:
                self._run(command, *extra)
            self.assertEqual(f"--{option} cannot be used with a peer: address in this version. Nothing was sent.",
                             refused.exception.detail)
        self.assertEqual([], self.fleet.events())

    def test_preview_options_keep_the_local_refusal(self):
        for command in ("send", "ask"):
            with self.subTest(command=command), self.assertRaises(ProtocolRefusal) as refused:
                self._run(command, "--preview")
            self.assertEqual("recipient preview options require a group address", refused.exception.detail)

    def test_a_checkout_sends_nothing_to_another_machine(self):
        for command in ("send", "ask"):
            with self.subTest(command=command), self.assertRaises(ProtocolRefusal) as refused:
                self._run(command)
            self.assertEqual("cross_key_store_unavailable", refused.exception.code)
            self.assertTrue(refused.exception.detail.endswith("This one was not. Nothing was sent."))
        self.assertEqual([], self.fleet.events())

    def test_a_peer_reply_accepts_its_wait_seconds_in_range(self):
        """Seat 80's ruling: a peer reply honors --wait-seconds, so the local reply-mode refusal no longer applies."""
        rmsg = "rmsg-" + "0" * 32
        with self.assertRaises(ProtocolRefusal) as refused:
            self._run("ask", "--reply-to", rmsg, "--disposition", "answer", "--wait-seconds", "120")
        self.assertEqual("cross_key_store_unavailable", refused.exception.code, refused.exception.detail)
        with self.assertRaises(ProtocolRefusal) as refused:
            self._run("ask", "--reply-to", rmsg, "--disposition", "answer", "--wait-seconds", "90000")
        self.assertEqual(("arguments_invalid", "wait must be a whole number of seconds from 0 through 86400"),
                         (refused.exception.code, refused.exception.detail))
        # A local reply keeps its refusal.
        with self.assertRaises(ProtocolRefusal) as refused:
            self._run("ask", "--reply-to", "msg-x", "--disposition", "answer", address="builder-a")
        self.assertEqual("reply mode does not accept --wait-seconds", refused.exception.detail)
        self.assertEqual([], self.fleet.events())

    def test_a_peer_send_without_a_retry_key_refuses(self):
        from floati import cli

        arguments = self._arguments("send")
        index = arguments.index("--idempotency-key")
        args = cli._parser().parse_args(arguments[:index] + arguments[index + 2:])
        with self.assertRaises(ProtocolRefusal) as refused:
            cli._send(args)
        self.assertEqual("arguments_invalid", refused.exception.code)
        self.assertTrue(refused.exception.detail.startswith("A message to another machine needs --idempotency-key"))

    def test_the_help_names_the_peer_address(self):
        from floati import cli

        lines = {
            "send": "Exact node, everyone, repo:NAME, person:HANDLE, or peer:LABEL/NODE for one node on a paired "
                    "machine. Replies require an exact node on this machine.",
            "ask": "Exact node, everyone, repo:NAME, person:HANDLE, role:NAME, or peer:LABEL/NODE for one node on a "
                   "paired machine. Replies require an exact node on this machine.",
        }
        from floati.helptext import help_for

        for command, line in lines.items():
            with self.subTest(command=command):
                self.assertIn(line, " ".join(help_for([command, "--help"]).split()))


class SendLineTests(TestCase):
    """R12 Am5.7: this machine's sends, asks and replies take turns, and nothing else ever waits for them."""

    BUSY = ("cross_sending_busy", "This machine is still sending other messages, so this attempt sent nothing.",
            "Run the same command again.")

    def setUp(self):
        case = TemporaryDirectory(dir=lan.REAL_TEMP_ROOT)
        self.addCleanup(case.cleanup)
        home = Path(case.name).resolve() / "fleet"
        self.folder = home / "cross-keystore"
        self.folder.mkdir(parents=True, mode=0o700)
        self.root = SimpleNamespace(path=home, tenant_home=home)

    def held(self):
        """Take the line as another command of this machine would; close it to leave."""
        handle = os.open(self.folder, os.O_RDONLY)
        self.addCleanup(lambda: [os.close(handle)] if self._open(handle) else None)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle

    @staticmethod
    def _open(handle):
        try:
            os.fstat(handle)
        except OSError:
            return False
        return True

    def free(self):
        handle = os.open(self.folder, os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(handle)

    def dispatch(self, double, *, verb="send", open_peer=None, clock=None, **overrides):
        extra = {} if clock is None else {"clock": clock, "pause": clock.pause}
        return peer.dispatch(_args(**overrides), self.root, verb=verb, open_peer=open_peer or (lambda root: double),
                             registry=_Registry(), **extra)

    def double(self, **options):
        return _Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"), **options)

    def refused(self, act):
        with self.assertRaises(ProtocolRefusal) as refused:
            act()
        return refused.exception.code, refused.exception.detail, refused.exception.remedy

    def test_a_command_that_wakes_after_its_time_never_takes_the_line(self):
        """The independent review's F7: the last seconds of a command's window belong to its own connection."""
        clock, held = [0.0], self.held()

        def overslept(seconds):
            clock[0] = 50.0
            os.close(held)

        self.assertEqual(self.BUSY, self.refused(
            lambda: peer.SendLine(self.root, 45, clock=lambda: clock[0], pause=overslept).__enter__()))
        self.assertTrue(self.free())
        with peer.SendLine(self.root, -1, clock=lambda: 0.0, pause=overslept):  # A free line costs no time at all.
            self.assertFalse(self.free())

    def test_four_commands_at_once_take_turns_from_before_the_store_opens(self):
        inside, most, order = [], [], threading.Lock()

        class Peer(_Peer):
            def send(double, *arguments, **options):
                sleep(0.05)
                with order:
                    inside.pop()
                return super().send(*arguments, **options)

        def open_peer(root):
            with order:
                inside.append(1)
                most.append(len(inside))
            return Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))

        with ThreadPoolExecutor(4) as pool:
            got = [pool.submit(self.dispatch, None, open_peer=open_peer, idempotency_key=f"key-{index}")
                   for index in range(4)]
            self.assertEqual(["ok"] * 4, [one.result(timeout=30)[0] for one in got])
        self.assertEqual([1, 1, 1, 1], most, "two sends were at work at once")

    def test_a_send_that_never_gets_its_turn_touches_nothing_and_says_so(self):
        clock, handle = _Clock(), self.held()
        opened = lambda root: self.fail("the store opened before this send's turn")
        for name, act in (("send", lambda: self.dispatch(None, open_peer=opened, clock=clock)),
                          ("ask", lambda: self.dispatch(None, verb="ask", open_peer=opened, clock=clock)),
                          ("reply", lambda: peer.reply(
                              SimpleNamespace(recipient="peer:desk/builder-a", sender="local", idempotency_key="r-1"),
                              self.root, open_peer=opened, registry=_Registry(), clock=clock, pause=clock.pause))):
            with self.subTest(command=name):
                before = clock()
                self.assertEqual(self.BUSY, self.refused(act))
                self.assertGreaterEqual(clock() - before, 40)
                self.assertLess(clock() - before, 60, "the wait outlived the send's own time")
        os.close(handle)
        double = self.double()
        self.assertEqual("ok", self.dispatch(double)[0])
        self.assertEqual(1, len(double.sent))

    def test_an_ask_leaves_the_line_before_it_waits_for_its_answer(self):
        seen = []

        class Peer(_Peer):
            def send(double, *arguments, **options):
                seen.append(("starts", self.free()))
                options["settled"]()
                seen.append(("waits", self.free()))
                return super().send(*arguments, **options)

        clock = _Clock()
        double = Peer([_active()], status=_status("delivered_remote", receipt="rcpt-1"))
        state, _ = self.dispatch(double, verb="ask", wait_seconds=60, clock=clock)
        self.assertEqual("timeout", state)
        self.assertGreaterEqual(len(seen), 4, "the ask never dialled again")
        self.assertEqual([("starts", False), ("waits", True)] * (len(seen) // 2), seen)
        self.assertTrue(self.free())

    def test_a_reply_that_waits_for_the_asker_to_connect_is_not_in_the_line(self):
        records, rmsg = AskRoundTripWiringTests._question(self)
        seen, clock = [], _Clock()

        def local_send(*_):
            seen.append(self.free())
            raise ProtocolRefusal("cross_stream_owner_invalid", _NO_STREAM)

        args = SimpleNamespace(recipient="peer:desk/builder-a", reply_to=rmsg, sender="local", disposition="answer",
                               note="n", reason=None, repo="floati", sha="a" * 40, doc="note.md",
                               idempotency_key="reply-1", session="sess-a", wait_seconds=20)
        opened = []
        double = _Peer(records, status=_status("UNKNOWN", "cross_transport_grant_unproved"))
        with mock.patch("floati.cross_channel.request_local_send", local_send),\
                mock.patch("floati.cross_channel.require_matching_channel_root"),\
                mock.patch.object(peer, "_receives_only", return_value=True):
            peer.reply(args, self.root, open_peer=lambda root: opened.append(self.free()) or double,
                       registry=_Registry(), clock=clock, pause=clock.pause)
        self.assertEqual([False], opened, "the reply was recorded outside the line")
        self.assertGreater(len(seen), 3)
        self.assertEqual({True}, set(seen), "a waiting reply kept the line")

    def test_a_killed_holder_frees_the_line(self):
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl,os,sys\nh=os.open(sys.argv[1],os.O_RDONLY)\n"
             "fcntl.flock(h,fcntl.LOCK_EX)\nprint('held',flush=True)\nsys.stdin.read()", str(self.folder)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(b"held\n", holder.stdout.readline())
        self.assertEqual(self.BUSY, self.refused(lambda: self.dispatch(self.double(), clock=_Clock())))
        holder.kill()
        holder.wait(timeout=20)
        self.assertEqual("ok", self.dispatch(self.double(), clock=_Clock())[0])

    def test_a_child_that_outlives_the_command_does_not_keep_the_line(self):
        children = []

        class Peer(_Peer):
            def send(double, *arguments, **options):
                children.append(subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                                 stdin=subprocess.PIPE, close_fds=False))
                return super().send(*arguments, **options)

        self.assertEqual("ok", self.dispatch(Peer([_active()], status=_status("delivered_remote", receipt="r")))[0])
        child, = children
        self.addCleanup(child.wait, 20)
        self.addCleanup(child.stdin.close)
        self.assertIsNone(child.poll())
        # The kernel lets this process go on a moment before the new program has closed what it must not inherit.
        until = monotonic() + 2
        while not self.free() and monotonic() < until:
            sleep(0.01)
        self.assertTrue(self.free(), "a child process inherited the line")

    def test_ctrl_c_and_sigterm_in_the_line_end_the_command_at_once_and_leave_nothing(self):
        self.held()
        home = self.root.tenant_home
        before = sorted(str(path) for path in home.rglob("*"))
        code = ("import sys\nfrom types import SimpleNamespace as N\nfrom pathlib import Path\n"
                "from floati import cross_address as peer\nhome = Path(sys.argv[1])\n"
                "def pause(seconds, first=[1]):\n"
                "    if first:\n        first.pop(); print('waiting', flush=True)\n"
                "    import time; time.sleep(seconds)\n"
                "args = N(recipient='peer:desk/a', idempotency_key='k', sender='local')\n"
                "peer.dispatch(args, N(path=home, tenant_home=home), verb='send', pause=pause,\n"
                "              open_peer=lambda root: print('opened', flush=True),\n"
                "              registry=N(resolve_node_id=lambda *a, **k: 'local'))\n")
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=number.name):
                command = subprocess.Popen([sys.executable, "-B", "-c", code, str(home)], stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, cwd=Path(peer.__file__).parents[1])
                self.addCleanup(command.stdout.close)
                self.assertEqual(b"waiting\n", command.stdout.readline())
                sent = monotonic()
                command.send_signal(number)
                command.wait(timeout=20)
                self.assertLess(monotonic() - sent, 5)
                self.assertNotEqual(0, command.returncode)
                self.assertEqual(b"", command.stdout.read())
        self.assertEqual(before, sorted(str(path) for path in home.rglob("*")))

    def test_without_a_store_folder_there_is_no_line_and_a_linked_one_is_refused(self):
        self.folder.rmdir()
        self.assertEqual("ok", self.dispatch(self.double())[0])
        elsewhere = self.root.tenant_home / "elsewhere"
        elsewhere.mkdir()
        self.folder.symlink_to(elsewhere)
        self.assertEqual("cross_pairing_material_unknown",
                         self.refused(lambda: self.dispatch(None, open_peer=lambda root: self.fail("opened")))[0])


class EndToEndTests(TestCase):
    """The real installed composition, loopback TLS 1.3, one forked receiver per connection."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    _attended_session_pair = lan.CrossLanTests._attended_session_pair

    def _pair(self, allow=("peer",)):
        case = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(case.cleanup)
        pair = self._attended_session_pair(Path(case.name), allow=allow)
        if pair is None:
            return None  # the fixture has proved this runtime refuses TLS 1.3
        show, join = pair
        return show.backend, join.backend, join.active["label"]

    def _dispatch(self, receiver, sender, label, *, verb="send", node="peer", key="first", ssh=True,
                  note="Which test covers the gate counter?"):
        endpoints = installed._ForkedEndpoints(lambda: installed._backend_peer(receiver))
        self.addCleanup(endpoints.collect)
        composed = installed._backend_peer(sender, ssh_runtime=endpoints if ssh else None)
        result = peer.dispatch(_args(recipient=f"peer:{label}/{node}", idempotency_key=key, wait_seconds=0, note=note),
                               sender.root, verb=verb, open_peer=lambda root: composed, registry=_Registry())
        for item in endpoints.collect():
            self.assertNotIsInstance(item, (str, tuple), item)
        return result

    @staticmethod
    def _line(root):
        """The folder a real key store keeps; this fixture's store is in memory."""
        folder = root.tenant_home / "cross-keystore"
        folder.mkdir(mode=0o700, exist_ok=True)
        return os.open(folder, os.O_RDONLY)

    def _inbound(self, backend):
        rows = installed._backend_peer(backend).journal.read_committed(require_settled=True).records
        return [row for row in rows if row["kind"] == "remote_inbound"]

    def test_a_peer_send_is_delivered_once_and_a_retry_reads_the_same_receipt(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        state, evidence = self._dispatch(show, join, label)
        self.assertEqual("ok", state)
        self.assertEqual("delivered_remote", evidence["outcome"])
        self.assertEqual(f"Delivered to peer on {label}. Receipt {evidence['receipt_id']}.", evidence["copy"])
        again = self._dispatch(show, join, label)[1]
        self.assertEqual(evidence["receipt_id"], again["receipt_id"])
        self.assertEqual(1, len(self._inbound(show)))

    def test_a_busy_line_says_only_what_is_true_when_an_earlier_try_was_delivered(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        first = self._dispatch(show, join, label)[1]
        self.assertEqual("delivered_remote", first["outcome"])
        clock, handle = _Clock(), self._line(join.root)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(ProtocolRefusal) as refused:
                peer.dispatch(_args(recipient=f"peer:{label}/peer", idempotency_key="first"), join.root, verb="send",
                              open_peer=lambda root: self.fail("the store opened before this send's turn"),
                              registry=_Registry(), clock=clock, pause=clock.pause)
        finally:
            os.close(handle)
        # It was sent earlier, so "was not sent" would be false. This attempt sent nothing, and that is all it claims.
        self.assertEqual(SendLineTests.BUSY,
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        self.assertEqual(first["receipt_id"], self._dispatch(show, join, label)[1]["receipt_id"])
        self.assertEqual(1, len(self._inbound(show)))

    def test_the_receiving_side_serves_while_its_own_line_is_held(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        handle = self._line(show.root)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("delivered_remote", self._dispatch(show, join, label)[1]["outcome"])
        finally:
            os.close(handle)

    def test_a_refused_node_names_its_cause(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        state, evidence = self._dispatch(show, join, label, node="stranger")
        self.assertEqual(("refused", "refused_remote", "cross_node_not_allowed"),
                         (state, evidence["outcome"], evidence["code"]))
        self.assertEqual(f"{label} refused this message: stranger does not accept messages from this pair. "
                         "It was not shown to anyone there.", evidence["copy"])

    def test_a_peer_ask_is_delivered_and_waits_for_its_own_question(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        state, evidence = self._dispatch(show, join, label, verb="ask")
        question, = self._inbound(show)
        self.assertEqual("ask_question", question["envelope"]["kind"])
        self.assertEqual("timeout", state)
        self.assertEqual({"outcome": "UNKNOWN", "code": "ask_timeout", "question_id": question["envelope_id"]},
                         {key: value for key, value in evidence.items() if key != "delivery"})
        self.assertEqual("delivered_remote", evidence["delivery"]["outcome"])

    def test_a_sender_at_its_pair_cap_refuses_before_sending_with_the_prune_remedy(self):
        """NET-CROSS-CAP-COPY-1: the real allocation cap, not a stub, reaches the approved words."""
        from floati import cross_reserve
        from floati.cross_reserve import Budget, project

        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        self.assertEqual("ok", self._dispatch(show, join, label)[0])
        journal = installed._backend_peer(join).journal
        rows = journal.read_committed(require_settled=True).records
        pair_id, = project(rows).active_pairs
        used = project(rows).pair_data[pair_id]
        before = len(self._inbound(show))
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(cross_reserve.PAIR_DATA_BUDGET.bytes, used.slots)),\
                self.assertRaises(ProtocolRefusal) as refused:
            self._dispatch(show, join, label, key="second")
        root = shlex.quote(str(join.root.path))
        self.assertEqual(
            ("cross_storage_cap",
             f"This machine's message history with {label} is full, so Floati did not send this. Nothing was sent.",
             f"To free space here, prune on {label} first. Then run one of your earlier sends to {label} again: it still "
             f"gets through, and it brings that back. Then run floati cross prune --root {root} --pair-id {pair_id} --archive "
             f"FILE here. Only if {label} cannot be reached any more, unpair and pair again."),
            (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        self.assertEqual(before, len(self._inbound(show)))

    def test_a_sender_whose_whole_folder_is_full_says_so_whatever_the_pair_holds(self):
        """NET-CROSS-CAP-COPY-1: the folder-wide budget binds, alone or together with the pair's own cap."""
        from floati import cross_reserve
        from floati.cross_reserve import Budget, project

        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        self.assertEqual("ok", self._dispatch(show, join, label)[0])
        rows = installed._backend_peer(join).journal.read_committed(require_settled=True).records
        state = project(rows)
        pair_id, = state.active_pairs
        root = shlex.quote(str(join.root.path))
        words = ("cross_storage_cap",
                 "This Floati folder's cross-machine history is full across all its pairs, so Floati did not send "
                 "this. Nothing was sent.",
                 f"floati cross status --root {root} shows how full each pair is; prune the fullest ones first.")
        pair_room = cross_reserve.PAIR_DATA_BUDGET
        for name, pair_budget in (("folder only", pair_room),
                                  ("folder and pair", Budget(pair_room.bytes, state.pair_data[pair_id].slots))):
            composed = installed._backend_peer(join)
            composed.journal.data_budget = Budget(state.data_bytes, state.data_slots)  # Every pair together: full.
            with self.subTest(name), mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", pair_budget),\
                    self.assertRaises(ProtocolRefusal) as refused:
                peer.dispatch(_args(recipient=f"peer:{label}/peer", idempotency_key="second", wait_seconds=0,
                                    note="Which test covers the gate counter?"),
                              join.root, verb="send", open_peer=lambda root: composed, registry=_Registry())
            self.assertEqual(words, (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        self.assertEqual(1, len(self._inbound(show)))

    def test_a_full_receiver_refuses_with_its_own_words(self):
        """NET-CROSS-CAP-COPY-1: the receiver's cap is not the transient row."""
        from floati import cross_journal
        from floati.cross_reserve import admit

        if (pair := self._pair()) is None:
            return
        show, join, label = pair

        def full():
            # Runs in the forked receiver only: its history has no room for the inbound row itself.
            def capped(state, record, *args, **kwargs):
                if record.get("kind") == "remote_inbound":
                    raise ProtocolRefusal("cross_storage_cap", "the data budget is full")
                return admit(state, record, *args, **kwargs)

            mock.patch.object(cross_journal, "admit", capped).start()
            return installed._backend_peer(show)

        endpoints = installed._ForkedEndpoints(full)
        self.addCleanup(endpoints.collect)
        composed = installed._backend_peer(join, ssh_runtime=endpoints)
        state, evidence = peer.dispatch(_args(recipient=f"peer:{label}/peer", idempotency_key="first", wait_seconds=0,
                                              note="Which test covers the gate counter?"),
                                        join.root, verb="send", open_peer=lambda root: composed, registry=_Registry())
        endpoints.collect()
        self.assertEqual(("degraded", "transient_refused", "cross_storage_cap"),
                         (state, evidence["outcome"], evidence["code"]))
        self.assertEqual(f"{label} has no room left for this message, so it refused it. It was not delivered.",
                         evidence["copy"])
        self.assertEqual(f"Running the command again will not help until space is freed on {label}. Ask whoever uses "
                         f"{label} to prune there (floati cross status on {label} shows how full each pair is), then "
                         "run the same command again. It uses the same retry key, so the message is never sent twice.",
                         evidence["remedy"])

    def test_a_valid_command_never_reaches_a_raw_allocation_code(self):
        """KNOWN_RAW keeps the journal's words only because no valid command reaches them (Addendum C)."""
        from floati.cross_delivery import request_commitment

        notes = ("a", "Which test covers the gate counter?", "naïve — 日本 🚀", "line\nbreak", "n" * 16384)
        fields = ({}, {"repo": "floati", "sha": "a" * 40, "doc": "docs/x.md"}, {"message_class": "fyi"})
        for verb in ("ask", "send"):
            for note in notes:
                for extra in fields:
                    values = dict(dict(repo=None, sha=None, doc=None), **extra)
                    request = peer.request(verb, pair=PAIR, direction="T-to-S", sender="local", node="peer",
                                           note=note, **values)
                    self.assertRegex(request_commitment(request), r"\A[0-9a-f]{64}\Z")
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        for number, (verb, note) in enumerate((("send", notes[2]), ("ask", notes[4]), ("send", notes[3]))):
            with self.subTest(verb=verb):
                state, evidence = self._dispatch(show, join, label, verb=verb, key=f"raw-{number}", ssh=False,
                                                 note=note)
                self.assertNotIn(evidence["code"], peer.KNOWN_RAW)
                self.assertEqual("cross_runtime_unsupported", evidence["code"])
                self.assertTrue(evidence["record_id"].startswith("remote-outbound-"), "allocation did not commit")

    def test_an_unqualified_ssh_client_carries_its_own_words_to_the_remedy(self):
        if (pair := self._pair()) is None:
            return
        show, join, label = pair
        state, evidence = self._dispatch(show, join, label, ssh=False)
        self.assertEqual(("degraded", "cross_runtime_unsupported"), (state, evidence["code"]))
        self.assertEqual(f"Floati cannot tell whether {label} received this message.", evidence["copy"])
        self.assertEqual("The selected SSH client has not been qualified.", evidence["remedy"])
        self.assertEqual([], self._inbound(show))
