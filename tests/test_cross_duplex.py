"""NET-LAN-1b-iii: one duplex session per stream, the listener's single owner, the ask-hold and the local channel.

Below TLS (the cleartext stand-in from tests/test_cross_peer.py), on loopback fixtures. The design lines:
section 3.6.1 (sessions are bidirectional; a dialler with an outstanding ask holds its session), R6.7 (the
barrier runs per sending direction), R7.5-R7.6 and R6.6 (every received frame goes to its I row), R5.9 (frames
are told apart by direction) and R8.4/R7V-4 (the deposit is ordered against stop).
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
from pathlib import Path
import socket
import stat
import sys
import threading
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase, mock

from floati.cross_authority import Capability
from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
from floati.framing import decode_frames
import tests.test_cross_lan as lan
import tests.test_cross_peer as peers


_ASK = Capability("L", lan._PAIR, verb="ask")


def _request(direction, *, kind="message", sender="sender", recipient="peer", reply_to=None, note="reverse"):
    verb = "ask" if kind == "ask_question" else "send"
    return {"verb": verb, "envelope_fields": {
        "v": 5, "kind": kind, "message_class": "normal", "pair_id": lan._PAIR, "direction": direction,
        "sender_node": sender, "recipient_node": recipient, "reply_to": reply_to, "repo": None, "sha": None,
        "doc": None, "note": note,
    }}


class DuplexSessionTests(TestCase):
    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)

    def setUp(self):
        lan.CrossLanTests.setUp(self)
        patcher = mock.patch("floati.cross_lan.TlsStream", peers._ClearStream)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.frames = []
        from floati.cross_lan import LanSession

        receive = LanSession._receive_frame

        def recorded(session, deadline):
            payload = receive(session, deadline)
            frame, = decode_frames(payload + b"\n")
            self.frames.append((id(session), frame.get("t"), frame.get("phase"), frame.get("direction")))
            return payload

        patcher = mock.patch.object(LanSession, "_receive_frame", recorded)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The fixture pair allows no node (seed_activation's allowlist is []), so every envelope would be
        # refused and no ask would ever be outstanding. Substitute only the allowlist; every other envelope
        # rule, the answer's correlation with its ask included, still runs.
        from floati import cross_session

        refusal = cross_session._envelope_refusal

        def allowing(envelope, encoded, activation, records, scope, outgoing):
            return refusal(envelope, encoded, dict(activation, allowlist=["peer", "sender"]), records, scope, outgoing)

        patcher = mock.patch.object(cross_session, "_envelope_refusal", allowing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def peer(self, role, target=None):
        from floati.cross_lan import GatePair, TlsIdentity
        from floati.cross_peer import InstalledPeer

        cert, key, local = self.leaves[role]
        peer_der = self.leaves["T" if role == "S" else "S"][2]
        pair = GatePair(lan._OWNER, role, lan._ROOT, TlsIdentity(cert, key, local, peer_der), target, 0, 1)
        self._fixture_index += 1
        directory = Path(self.root.name) / f"lan-{role}-{self._fixture_index}"
        owner = lan._Authority(directory, pair)

        def open_journal(**providers):
            return CrossJournal(directory, storage=owner.storage, anchor_store=owner.journal._anchor_store,
                                enable_inventory=lan._OwnedEnableInventory(),
                                enable_approval=lambda phase, body: False, **providers)

        return owner, InstalledPeer(open_journal, SimpleNamespace(), peers._GateMaterial(owner.pair),
                                    senders=lambda: {"sender", "peer"}, runtime=SimpleNamespace(require=lambda: None))

    def rows(self, peer, kind, direction=None):
        return [row for row in peer.journal.read_committed(require_settled=True).records
                if row["kind"] == kind and (direction is None or row.get("direction") == direction)]

    def listening(self, server, owners, stop, pool, sessions):
        """Accepted streams, one at a time, each owned by the listener's single-owner loop."""
        from floati.cross_lan import LanAddress
        from floati.cross_session import own_stream

        listener = server.transport.listen(LanAddress("127.0.0.1", 0))
        self.addCleanup(listener.close)
        accepting = threading.Lock()

        def run():
            with accepting:
                session = listener.accept(monotonic() + 15)
            return None if session is None else own_stream(session, owners, stop)

        return listener.address.port, [pool.submit(run) for _ in range(sessions)]

    def pair_up(self, sessions=1):
        from floati.cross_lan import LanAddress
        from floati.cross_session import StreamOwners

        server_owner, server = self.peer("S")
        owners, stop = StreamOwners(), threading.Event()
        pool = ThreadPoolExecutor(max_workers=2 + sessions)
        self.addCleanup(pool.shutdown, wait=True)
        self.addCleanup(stop.set)  # runs first: a failed assertion never leaves the owner for the pool to wait on
        port, owning = self.listening(server, owners, stop, pool, sessions)
        client_owner, client = self.peer("T", LanAddress("127.0.0.1", port))
        return SimpleNamespace(server=server, server_pair=server_owner.pair, owners=owners, stop=stop, pool=pool,
                               owning=owning[0], later=owning[1:], client=client, client_pair=client_owner.pair)

    def reverse(self, run, key="reverse", again=False, **fields):
        allocation = run.server.journal.allocate_outbound(
            Capability("L", lan._PAIR, verb="ask" if fields.get("kind") == "ask_question" else "send"), key,
            _request(run.server_pair.outbound, **fields), peers._STAMP)
        self.assertEqual("existing" if again else "committed", allocation.status)
        return allocation.record_id

    def submit(self, run, record, sender="sender", verb="send"):
        return run.pool.submit(run.owners.submit, Capability("L", lan._PAIR, verb=verb), record, sender,
                               deadline=monotonic() + 15)

    def dial(self, run, **options):
        return run.client.send(lan._SEND, "first", peers._lan_request(run.client_pair), deadline=monotonic() + 15,
                               timestamp=peers._STAMP, **options)

    def test_a_reverse_inventory_ahead_of_the_diallers_checked_reply_is_served_and_both_sends_settle(self):
        run = self.pair_up()
        record = self.reverse(run)
        answer = self.submit(run, record)
        status = self.dial(run)
        reverse = answer.result(timeout=20)
        settled = {"delivered_remote", "refused_remote"}
        self.assertIn(status.outcome, settled, status)
        self.assertIn(reverse.outcome, settled, reverse)
        # What the dialler read: the listener's reverse inventory, and the reply checking its own inventory.
        dialler = [phase for _, kind, phase, direction in self.frames if kind == "reconcile" and (
            (phase == "summary" and direction == run.server_pair.outbound)
            or (phase == "checked" and direction == run.client_pair.outbound))]
        self.assertEqual(["summary", "checked"], dialler,
                         "the dialler did not meet the reverse inventory ahead of its own checked reply")
        inbound, = self.rows(run.client, "remote_inbound", run.server_pair.outbound)
        witness, = self.rows(run.server, "remote_peer_receipt", run.server_pair.outbound)
        self.assertEqual(inbound["receipt_digest"], witness["receipt_digest"])
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

    def phases(self, direction):
        return [phase for _, kind, phase, way in self.frames if kind == "reconcile" and way == direction]

    def test_equal_histories_send_no_page_and_the_real_rows_are_no_smaller(self):
        from floati.cross_delivery import smallest_message
        from floati.framing import encode_frame

        run = self.pair_up(sessions=2)
        for note in ("one", "two"):
            self.assertIn(self.dial_as(run, note).outcome, {"delivered_remote", "refused_remote"})
        for phase in ("inventory", "continue", "compare"):
            self.assertNotIn(phase, [phase_ for _, kind, phase_, _ in self.frames if kind == "reconcile"])
        self.assertEqual([], self.rows(run.server, "remote_reconcile_progress"))
        for smallest in smallest_message():
            real = self.rows(run.client, smallest["kind"])[0]
            self.assertEqual(set(smallest), set(real), smallest["kind"])
            self.assertGreaterEqual(len(encode_frame(real)), len(encode_frame(smallest)))

    def test_short_sends_fill_more_than_six_pages_without_paying_for_the_attempt(self):
        from floati import cross_peer, cross_reserve as reserve
        from floati.cross_delivery import sender_replay
        from floati.framing import encode_frame

        run = self.pair_up()
        self.assertEqual("delivered_remote", self.dial_as(run, "ok").outcome)
        intent = self.rows(run.client, "remote_outbound")[-1]
        attempt, = self.rows(run.client, "remote_attempt")
        receipt, = self.rows(run.client, "remote_peer_receipt")
        replay = dict(sender_replay(intent, receipt["receipt_body"]["result"]), seq=1, prev="0" * 64)
        for retained in (False, True):
            source = dict(intent, replay_retained=retained)
            open_send = reserve.project([source])
            settled = reserve.project([source, attempt, receipt])
            self.assertEqual((1 + retained, 2 + retained), (open_send.data_slots, settled.data_slots))
            self.assertEqual(len(encode_frame(attempt)), settled.connections.bytes)
            self.assertEqual(settled.pair_data, reserve.project([source, receipt]).pair_data)
            retired = reserve.project([source, receipt, replay] if retained else [replay])
            self.assertEqual(3 if retained else 1, retired.data_slots)
            self.assertLessEqual(retired.data_bytes, settled.data_bytes)

        # Price the real pair of frames conservatively, even for four-digit keys and delivery numbers.
        # Each number occurs at most twice per frame. Digests and IDs are fixed width.
        state = reserve.ControlState()
        sizes = [len(encode_frame(dict(row, seq=100000))) + 10 for row in (intent, receipt)]
        for n in range(1, 5626):
            source = dict(intent, seq=100000, delivery_seq=n)
            try:
                reserve.admit(state, source, sizes[0])
            except ProtocolRefusal as full:
                self.assertEqual(("cross_storage_cap", "pair"), (full.code, full.limit))
                break
            reserve._apply(state, source, sizes[0])
            answer = dict(receipt, seq=100000, delivery_seq=n)
            reserve.admit(state, answer, sizes[1])
            reserve._apply(state, answer, sizes[1])
        else:
            self.fail("the pair never filled")
        self.assertGreater(n - 1, 6 * 256)
        self.assertLessEqual(n - 1, cross_peer._most_pages() * 256)

    def test_one_direction_compares_pages_while_the_other_is_equal(self):
        from floati import cross_session

        run = self.pair_up()
        real, wrong = cross_session._summary, run.client_pair.outbound

        def claiming(header, pages):
            summary = real(header, pages)
            return dict(summary, count=summary["count"] + 1) if header["direction"] == wrong else summary

        with mock.patch.object(cross_session, "_summary", claiming):
            self.assertIn(self.dial_as(run, "one").outcome, {"delivered_remote", "refused_remote"})
        self.assertIn("compare", self.phases(wrong))
        self.assertIn("checked", self.phases(wrong))
        self.assertNotIn("compare", self.phases(run.server_pair.outbound))

    def dial_as(self, run, key):
        return run.client.send(lan._SEND, key, _request(run.client_pair.outbound, note=key), deadline=monotonic() + 15,
                               timestamp=peers._STAMP)

    def test_a_request_with_no_live_stream_from_its_pair_answers_by_its_deadline(self):
        run = self.pair_up()
        self.dial(run)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)
        record = self.reverse(run, key="later")
        started = monotonic()
        status = run.owners.submit(Capability("L", lan._PAIR, verb="send"), record, "sender",
                                   deadline=monotonic() + 0.5)
        self.assertEqual(("UNKNOWN", "cross_stream_owner_invalid"), (status.outcome, status.code),
                         "with no live stream from its pair the request answers, so the caller dials")
        self.assertLess(monotonic() - started, 3.0)
        self.assertEqual([], [row for row in self.rows(run.server, "remote_attempt") if row["outbound_id"] == record])

    def ask(self, run, hold):
        allocation = run.client.journal.allocate_outbound(_ASK, "question", _request(
            run.client_pair.outbound, kind="ask_question"), peers._STAMP)
        self.assertEqual("committed", allocation.status)
        envelope_id = next(row for row in run.client.journal.read_committed(require_settled=True).records
                           if row["id"] == allocation.record_id)["envelope_id"]
        started = monotonic()
        status = run.client.send(_ASK, "question", _request(run.client_pair.outbound, kind="ask_question"),
                                 deadline=monotonic() + 15, timestamp=peers._STAMP, hold_for_answer=hold)
        return status, envelope_id, monotonic() - started

    def test_a_late_answer_can_fill_a_hole_at_the_pair_limit(self):
        from floati import cross_address, cross_reserve as reserve
        from floati.framing import encode_frame

        run = self.pair_up(sessions=4)
        self.dial(run)
        status, question, _ = self.ask(run, monotonic())
        self.assertEqual("delivered_remote", status.outcome)
        answer = self.reverse(run, key="a", kind="ask_answer", sender="peer", recipient="sender", reply_to=question)
        later = self.submit(run, self.reverse(run, key="b"))
        self.dial(run)
        self.assertEqual("delivered_remote", later.result(timeout=20).outcome)
        journal = run.client.journal
        state = reserve.project(journal.read_committed().records)
        self.assertEqual(1, reserve.open_numbers(state, lan._PAIR))
        used, held = state.pair_data[lan._PAIR], reserve.completion_hold(state)[1]
        slots = used.slots + held.slots + 4 + 64
        with mock.patch.object(reserve, "PAIR_DATA_BUDGET", reserve.Budget(3670016, slots)):
            would_wait = cross_address._answer_fits(journal, lan._PAIR)
            reply = self.submit(run, answer, sender="peer")
            self.dial(run)
            self.assertEqual("delivered_remote", reply.result(timeout=20).outcome)
        second, first = self.rows(run.client, "remote_inbound")
        self.assertEqual((2, 1, question), (second["delivery_seq"], first["delivery_seq"], first["envelope"]["reply_to"]))
        self.assertTrue(would_wait, "the ask ended even though its answer was delivered at this limit")
        size = len(encode_frame(first))
        enough = used.bytes + held.bytes + size + 3 * 2048 + 65536
        prior = SimpleNamespace(read_committed=lambda **_: SimpleNamespace(
            records=[row for row in journal.read_committed().records if row["seq"] < first["seq"]]))
        with mock.patch.object(reserve, "PAIR_DATA_BUDGET", reserve.Budget(enough, 5625)):
            self.assertEqual("data", reserve.admit(state, first, size))
            self.assertTrue(cross_address._answer_fits(prior, lan._PAIR))
        with mock.patch.object(reserve, "PAIR_DATA_BUDGET", reserve.Budget(3670016, slots - 1)):
            with self.assertRaises(ProtocolRefusal) as full:
                reserve.admit(state, first, size)
            self.assertEqual("cross_storage_cap", full.exception.code)
            self.assertFalse(cross_address._answer_fits(prior, lan._PAIR))

    def test_an_ask_holds_bye_until_its_answer_arrives(self):
        run = self.pair_up()
        answered = []

        def answer():
            deadline = monotonic() + 15
            # Answer only once the listener is idle: its ask's receipt is confirmed and the holding dialler
            # sends nothing more, so only the owner's wake can carry the request onto the stream.
            while not self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound):
                self.assertLess(monotonic(), deadline, "the ask's receipt was never confirmed")
                sleep(0.02)
            sleep(0.3)
            question, = self.rows(run.server, "remote_inbound", run.client_pair.outbound)
            record = self.reverse(run, key="answer", kind="ask_answer", sender="peer", recipient="sender",
                                  reply_to=question["envelope_id"])
            answered.append(run.owners.submit(Capability("L", lan._PAIR, verb="send"), record, "peer",
                                              deadline=monotonic() + 15))

        helper = run.pool.submit(answer)
        status, envelope_id, _ = self.ask(run, monotonic() + 8)
        helper.result(timeout=20)
        self.assertEqual("delivered_remote", status.outcome, status)
        reply, = self.rows(run.client, "remote_inbound", run.server_pair.outbound)
        self.assertEqual(envelope_id, reply["envelope"]["reply_to"])
        self.assertEqual("delivered_remote", answered[0].outcome, answered[0])
        self.assertEqual("closed", run.owning.result(timeout=20).outcome, "the dialler did not end with bye")

    def test_an_unanswered_ask_holds_bye_only_until_its_deadline(self):
        run = self.pair_up()
        status, _, held = self.ask(run, monotonic() + 1.5)
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertGreaterEqual(held, 1.4)
        self.assertLess(held, 9.0)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

    def test_a_hand_off_without_a_stream_answers_soon_and_one_with_a_stream_keeps_its_time(self):
        from floati.cross_session import STREAM_WAIT, StreamOwners

        self.assertEqual(2.0, STREAM_WAIT)
        started = monotonic()
        status = StreamOwners(0.3).submit(Capability("L", lan._PAIR, verb="send"), "none", "sender",
                                          deadline=monotonic() + 10)
        self.assertEqual(("UNKNOWN", "cross_stream_owner_invalid"), (status.outcome, status.code))
        self.assertLess(monotonic() - started, 2)

        run = self.pair_up()
        run.owners._stream_wait = 0.3
        asking = self.connected(run, hold=5)
        # The peer needs longer than the wait for a stream. The request has its stream, so it keeps its own time.
        slow = run.client.journal.ingress_frame

        def later(opened, verb):
            if verb == "envelope":
                sleep(0.8)
            return slow(opened, verb)

        with mock.patch.object(run.client.journal, "ingress_frame", later):
            status = self.hand(run, self.reverse(run, key="slow", note="slow"))
        self.assertEqual("delivered_remote", status.outcome, status)
        asking.result(timeout=20)

    def test_an_answer_whose_stream_ended_before_its_receipt_is_offered_again_and_arrives_once(self):
        from floati.cross_lan import LanSession

        run = self.pair_up(sessions=2)
        asking = self.connected(run)
        send, cut = LanSession._send_frame, []

        def losing(session, payload, deadline):
            if b'"t":"receipt"' in payload and session._transport is run.client.transport and not cut:
                cut.append(True)
                session.close()  # The peer accepted the answer. Its receipt never leaves.
                raise ConnectionResetError
            return send(session, payload, deadline)

        record = self.reverse(run, key="answer", note="answer")
        with mock.patch.object(LanSession, "_send_frame", losing):
            first = self.hand(run, record)
        self.assertEqual(([True], "UNKNOWN", "cross_stream_interrupted"), (cut, first.outcome, first.code))
        self.assertEqual(["answer"], self.notes(run))
        asking.result(timeout=20)
        again = run.pool.submit(run.client.send, lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                deadline=monotonic() + 15, timestamp=peers._STAMP)
        second = self.hand(run, record)
        self.assertEqual("delivered_remote", second.outcome, second)
        self.assertEqual(["answer"], self.notes(run), "the answer arrived twice")
        again.result(timeout=20)

    def test_a_late_answer_rides_the_askers_next_dial(self):
        """Section 3.6.1 (l.3876): past the hold, the asker re-dials with backoff and the answer rides that session."""
        run = self.pair_up(sessions=2)
        status, envelope_id, _ = self.ask(run, monotonic() + 1.0)
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)
        self.assertEqual([], self.rows(run.client, "remote_inbound", run.server_pair.outbound))
        question, = self.rows(run.server, "remote_inbound", run.client_pair.outbound)
        record = self.reverse(run, key="answer", kind="ask_answer", sender="peer", recipient="sender",
                              reply_to=question["envelope_id"])
        # The answering side keeps offering the hand-off: no stream from the pair exists until the asker re-dials.
        answer = run.pool.submit(run.owners.submit, Capability("L", lan._PAIR, verb="send"), record, "peer",
                                 deadline=monotonic() + 15)
        sleep(0.5)
        self.assertFalse(answer.done(), "the answer did not wait for the asker's next dial")
        again = run.client.send(_ASK, "question", _request(run.client_pair.outbound, kind="ask_question"),
                                deadline=monotonic() + 15, timestamp=peers._STAMP, hold_for_answer=monotonic() + 8)
        self.assertEqual("delivered_remote", again.outcome, again)
        self.assertEqual("delivered_remote", answer.result(timeout=20).outcome)
        reply, = self.rows(run.client, "remote_inbound", run.server_pair.outbound)
        self.assertEqual(envelope_id, reply["envelope"]["reply_to"])
        later, = run.later
        self.assertEqual("closed", later.result(timeout=20).outcome)

    def test_a_send_without_a_hold_ends_its_session_after_its_receipt(self):
        run = self.pair_up()
        started = monotonic()
        status = self.dial(run)
        self.assertIn(status.outcome, {"delivered_remote", "refused_remote"}, status)
        self.assertLess(monotonic() - started, 1.4, "a send with no ask outstanding held its session")
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

    def test_a_send_from_the_receiver_carries_its_frontier_back_to_the_sender(self):
        """R6.7 (l.1691): the barrier runs for each sending direction, independent of who dialled."""
        from floati.cross_authority import Capability as Cap

        run = self.pair_up(sessions=2)
        # Addressed outside the allowlist, so the receiver refuses it: a refused inbound is terminal once its
        # receipt is confirmed, so the receiver may retire it (an accepted one would also need its local ack).
        record = self.reverse(run, recipient="stranger")
        answer = self.submit(run, record)
        self.dial(run)
        self.assertIn(answer.result(timeout=20).outcome, {"delivered_remote", "refused_remote"})
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)
        confirmed = self.rows(run.client, "remote_receipt_confirmed", run.server_pair.outbound)
        self.assertEqual(1, len(confirmed), "the dialler ended before the listener acknowledged its receipt")
        # The receiver (the dialler) retires what it received from the listener.
        self.assertEqual(1, run.client.prune_receiver(lan._PAIR, run.server_pair.outbound, 1)["frontier"])
        with self.assertRaises(ProtocolRefusal):
            run.server.prune_sender(lan._PAIR, run.server_pair.outbound, 1)
        # The receiver then sends to the sender: the session the receiver dialled carries the frontier back.
        status = run.client.send(Cap("L", lan._PAIR, verb="send"), "second",
                                 _request(run.client_pair.outbound, note="second"), deadline=monotonic() + 15,
                                 timestamp=peers._STAMP)
        self.assertIn(status.outcome, {"delivered_remote", "refused_remote"}, status)
        later, = run.later
        self.assertEqual("closed", later.result(timeout=20).outcome)
        frontier, = self.rows(run.server, "remote_reconcile_frontier", run.server_pair.outbound)
        self.assertEqual(1, frontier["frontier"])
        self.assertEqual(1, run.server.prune_sender(lan._PAIR, run.server_pair.outbound, 1)["floor"])

    # -- R12 Am5.7: this side's own journal moved between an inventory and the peer's checked reply -----------

    CHANGED = "cross_local_inventory_changed"

    def meanwhile(self, act, *, barrier, reply=None):
        """Run `act(exchange)` once, after the peer checked the inventory and before that reply is judged."""
        from floati import cross_session

        checked, done, sent = cross_session._Exchange._checked, [], []

        def late(exchange, frame, deadline):
            if not done and (exchange.record_id is None) == barrier:
                done.append(True)
                act(exchange)
                if reply is not None:
                    frame = dict(frame, **reply)
            return checked(exchange, frame, deadline)

        patcher = mock.patch.object(cross_session._Exchange, "_checked", late)
        patcher.start()
        self.addCleanup(patcher.stop)
        from floati.cross_lan import LanSession

        send = LanSession._send_frame

        def recorded(session, payload, deadline):
            sent.append(payload)
            return send(session, payload, deadline)

        patcher = mock.patch.object(LanSession, "_send_frame", recorded)
        patcher.start()
        self.addCleanup(patcher.stop)
        return done, sent

    def assert_code_stayed_local(self, run, sent):
        """The code is this machine's own: no frame and no record carries it."""
        self.assertFalse([payload for payload in sent if self.CHANGED.encode("ascii") in payload])
        for side in (run.server, run.client):
            self.assertNotIn(self.CHANGED, repr(side.journal.read_committed(require_settled=True).records))

    def test_a_local_change_during_the_listeners_barrier_ends_it_without_a_permit_and_the_stream_serves_on(self):
        run = self.pair_up()
        late = []
        done, sent = self.meanwhile(lambda exchange: late.append(self.reverse(run, key="late")), barrier=True)

        def local():
            deadline = monotonic() + 15
            while not self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound):
                self.assertLess(monotonic(), deadline)
                sleep(0.02)
            return run.owners.submit(Capability("L", lan._PAIR, verb="send"), late[0], "sender",
                                     deadline=monotonic() + 1)

        helper = run.pool.submit(local)
        status, _, _ = self.ask(run, monotonic() + 4)
        self.assertEqual([True], done)
        self.assertEqual("delivered_remote", status.outcome, status)
        refused = helper.result(timeout=20)
        self.assertEqual(("UNKNOWN", "cross_stream_owner_invalid"), (refused.outcome, refused.code))
        self.assertEqual("closed", run.owning.result(timeout=20).outcome, "the local change closed the peer's stream")
        self.assertEqual([], self.rows(run.client, "remote_inbound", run.server_pair.outbound))
        self.assert_code_stayed_local(run, sent)

    def test_a_local_change_during_a_send_sends_nothing_and_the_same_key_delivers_later(self):
        run = self.pair_up(sessions=2)
        other = lambda exchange: run.client.journal.allocate_outbound(
            lan._SEND, "other", _request(run.client_pair.outbound, note="other"), peers._STAMP)
        done, sent = self.meanwhile(other, barrier=False)
        status = self.dial(run)
        self.assertEqual([True], done)
        self.assertEqual(("UNKNOWN", self.CHANGED), (status.outcome, status.code))
        run.owning.result(timeout=20)
        self.assertEqual([], self.rows(run.server, "remote_inbound"))
        self.assertIn(self.dial(run).outcome, {"delivered_remote", "refused_remote"})
        self.assertEqual(1, len(self.rows(run.server, "remote_inbound")))
        self.assert_code_stayed_local(run, sent)

    def with_a_frontier(self):
        """The dialler has pruned what it received, and the listener has recorded that frontier."""
        run = self.pair_up(sessions=3)
        answer = self.submit(run, self.reverse(run, recipient="stranger"))
        self.dial(run)
        answer.result(timeout=20)
        run.owning.result(timeout=20)
        run.client.prune_receiver(lan._PAIR, run.server_pair.outbound, 1)
        run.client.send(lan._SEND, "second", _request(run.client_pair.outbound, note="second"),
                        deadline=monotonic() + 15, timestamp=peers._STAMP)
        run.later[0].result(timeout=20)
        frontier, = self.rows(run.server, "remote_reconcile_frontier", run.server_pair.outbound)
        return run, frontier

    def third(self, run):
        run.client.send(lan._SEND, "third", _request(run.client_pair.outbound, note="third"),
                        deadline=monotonic() + 15, timestamp=peers._STAMP)
        return run.later[1].result(timeout=20)

    def test_lost_history_is_still_found_when_a_local_change_lands_in_the_same_moment(self):
        for name, reply in (("an older frontier", {"state": "current", "frontier": 0, "checkpoint_digest": None}),
                            ("another digest", {"checkpoint_digest": "0" * 64})):
            with self.subTest(peer_answers=name):
                run, _ = self.with_a_frontier()
                self.meanwhile(lambda exchange: self.reverse(run, key="late"), barrier=True, reply=reply)
                ended = self.third(run)
                self.assertEqual(("UNKNOWN", "cross_delivery_history_lost"), (ended.outcome, ended.code))
                refused, = self.rows(run.server, "remote_session_refused")
                self.assertEqual("cross_delivery_history_lost", refused["code"])

    def test_a_frontier_above_this_sides_history_still_refuses_beside_a_local_change(self):
        run, _ = self.with_a_frontier()
        self.meanwhile(lambda exchange: self.reverse(run, key="late"), barrier=True, reply={"frontier": 99})
        ended = self.third(run)
        self.assertEqual(("UNKNOWN", "cross_reconcile_evidence_invalid"), (ended.outcome, ended.code))
        self.assertEqual([], self.rows(run.server, "remote_session_refused"))

    def test_an_honest_older_reply_is_not_lost_history_when_another_stream_recorded_a_newer_frontier(self):
        from floati import cross_session

        run = self.pair_up()

        def newer(exchange):
            """Another stream carried the peer's later prune back while this one was still waiting."""
            consumer = exchange.consumer
            self.reverse(run, key="late")
            row = dict(consumer.scope, direction=consumer.outgoing, kind="remote_reconcile_frontier",
                       schema_version=1, frontier=1, checkpoint_digest="a" * 64)
            with consumer.journal.ingress_frame(consumer.session.opened, "reconcile") as (_, _, _, publish):
                cross_session._publish(publish, dict(row, id=cross_session._id("cross-reconcile-frontier", row)))

        done, _ = self.meanwhile(newer, barrier=True)
        status = self.dial(run)
        self.assertEqual([True], done)
        self.assertIn(status.outcome, {"delivered_remote", "refused_remote"}, status)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)
        self.assertEqual([], self.rows(run.server, "remote_session_refused"))
        self.assertEqual(1, len(self.rows(run.server, "remote_reconcile_frontier")))

    # -- R12 Am5.9: a journal lock that another thread or process holds for longer than the ledger's 1 s ---------

    def hold_the_lock(self, journal, seconds):
        """Another process of this machine at work on the journal, from now on."""
        import fcntl

        handle = os.open(journal.directory / "journal.lock", os.O_RDWR)
        fcntl.flock(handle, fcntl.LOCK_EX)
        timer = threading.Timer(seconds, os.close, (handle,))
        timer.start()
        self.addCleanup(timer.join)
        return monotonic() + seconds

    def when_a_frame_arrives(self, run, kinds, act):
        from floati import cross_session

        dispatch, done = cross_session._Consumer.dispatch, []

        def late(consumer, frame, deadline):
            kind = frame.get("t")
            if consumer.journal is run.server.journal and kind in kinds.split() and kind not in done:
                done.append(kind)
                act()
            return dispatch(consumer, frame, deadline)

        patcher = mock.patch.object(cross_session._Consumer, "dispatch", late)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_busy_journal_does_not_cost_the_peer_its_connection(self):
        run = self.pair_up()
        self.when_a_frame_arrives(run, "envelope", lambda: self.hold_the_lock(run.server.journal, 1.6))
        started = monotonic()
        status = self.dial(run)
        self.assertGreater(monotonic() - started, 1.5)
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)
        self.assertEqual(1, len(self.rows(run.server, "remote_inbound")))

    def test_each_frame_of_one_stream_gets_a_wait_of_its_own(self):
        run = self.pair_up()
        run.server.journal.lock_wait = 1.5
        self.when_a_frame_arrives(run, "envelope receipt_ack", lambda: self.hold_the_lock(run.server.journal, 1.0))
        started = monotonic()
        self.assertEqual("delivered_remote", self.dial(run).outcome)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome, "the second frame had no time left")
        self.assertGreater(monotonic() - started, 2.0, "the journal was not busy twice")
        self.assertEqual(1, len(self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound)))

    def test_a_journal_that_stays_busy_ends_the_stream_as_before(self):
        run = self.pair_up()
        run.server.journal.lock_wait = 1.2
        self.when_a_frame_arrives(run, "envelope", lambda: self.hold_the_lock(run.server.journal, 2.5))
        self.assertEqual("UNKNOWN", self.dial(run).outcome)
        self.assertEqual("ledger_lock_timeout", self.how_it_ended(run))
        self.assertEqual([], self.rows(run.server, "remote_inbound"))

    def how_it_ended(self, run):
        """The stream's code. Closing it asks for the lock too, and while that is still held the close says so itself."""
        try:
            return run.owning.result(timeout=20).code
        except ProtocolRefusal as refusal:
            return refusal.code

    def journal_alone(self):
        journal = self.peer("S")[1].journal
        self.assertEqual(8, journal.lock_wait)
        return journal

    def taken(self, journal):
        """Seconds until the lock was taken, or the refusal's code."""
        started = monotonic()
        try:
            with journal._lock(exclusive=True):
                return monotonic() - started
        except ProtocolRefusal as refusal:
            return refusal.code, monotonic() - started

    def test_all_the_locks_of_one_frame_share_one_wait(self):
        journal = self.journal_alone()
        journal.lock_wait = 2.5
        journal.frame_arrived()
        self.hold_the_lock(journal, 1.0)
        self.assertGreater(self.taken(journal), 0.9)
        self.hold_the_lock(journal, 2.1)
        code, waited = self.taken(journal)
        self.assertEqual("ledger_lock_timeout", code)
        self.assertTrue(1.2 < waited < 1.9, f"the second lock had a wait of its own: {waited}")
        sleep(1.0)
        self.hold_the_lock(journal, 0.9)
        journal.frame_arrived()
        self.assertGreater(self.taken(journal), 0.8, "the next frame did not get its own wait")

    def test_a_spent_budget_still_leaves_the_ledgers_second(self):
        journal = self.journal_alone()
        journal.lock_wait = 0.1
        journal.frame_arrived()
        sleep(0.2)
        self.hold_the_lock(journal, 0.5)
        self.assertGreater(self.taken(journal), 0.4)

    def test_a_receipt_recorded_before_a_quiet_stream_ends_is_still_read(self):
        """The stream says nothing for longer than a frame's wait, then ends, while the journal is briefly busy."""
        from floati import cross_session

        run = self.pair_up()
        run.server.journal.lock_wait = 0.1
        asking = self.connected(run, hold=4)
        record = self.reverse(run, key="one", note="one")
        self.assertEqual("delivered_remote", self.hand(run, record).outcome)
        consumer = run.owners._slots[0].consumer
        exchange = cross_session._Exchange(consumer, Capability("L", lan._PAIR, verb="send"), record, "sender")
        exchange.authorized = True
        consumer.journal.frame_arrived()
        sleep(0.3)
        self.hold_the_lock(consumer.journal, 0.5)
        self.assertEqual("delivered_remote", exchange.fail(EOFError()).outcome)
        consumer.journal.frames_ended()
        asking.result(timeout=20)

    def test_a_refusal_names_the_seconds_really_waited(self):
        journal, stop = self.journal_alone(), threading.Event()
        journal.stopping, journal.lock_wait = stop.is_set, 1.2345
        self.hold_the_lock(journal, 3.0)
        with self.assertRaises(ProtocolRefusal) as refused, journal._lock(exclusive=True):
            self.fail("the lock was taken")
        self.assertEqual("cross/journal.lock lock remained contended for 1.2 second", refused.exception.detail)
        threading.Timer(0.5, stop.set).start()
        with self.assertRaises(ProtocolRefusal) as refused, journal._lock(exclusive=True):
            self.fail("the lock was taken")
        self.assertEqual("cross/journal.lock lock remained contended for 0.5 second", refused.exception.detail)

    def test_a_stop_ends_the_wait_at_once_and_later_ones_are_the_old_second(self):
        journal, stop = self.journal_alone(), threading.Event()
        journal.stopping = stop.is_set
        free = self.hold_the_lock(journal, 3.5)
        threading.Timer(0.5, stop.set).start()
        code, waited = self.taken(journal)
        self.assertEqual("ledger_lock_timeout", code)
        self.assertTrue(0.4 < waited < 0.9, waited)
        code, waited = self.taken(journal)
        self.assertEqual("ledger_lock_timeout", code)
        self.assertTrue(0.9 < waited < 1.5, waited)
        self.assertLess(monotonic(), free)

    def test_a_listener_told_to_stop_ends_at_once_although_disable_holds_the_journal(self):
        """`disable` stops the listener's unit under the journal lock, and gives the unit manager 10 s for it."""
        run = self.pair_up()
        run.server.journal.stopping = run.stop.is_set
        waiting = threading.Event()
        self.when_a_frame_arrives(run, "envelope", lambda: (self.hold_the_lock(run.server.journal, 6), waiting.set()))
        dialled = run.pool.submit(self.dial, run)
        self.assertTrue(waiting.wait(15))
        sleep(1.5)
        self.assertFalse(run.owning.done(), "the stream was not waiting for the journal")
        told = monotonic()
        run.stop.set()
        run.owners.wake_all()
        self.assertEqual("ledger_lock_timeout", self.how_it_ended(run))
        # The stream's own close asks for the lock once more, for the ledger's second and no longer.
        self.assertLess(monotonic() - told, 3)
        self.assertEqual("UNKNOWN", dialled.result(timeout=20).outcome)

    def test_ctrl_c_ends_the_wait_at_once_and_holds_nothing(self):
        import signal

        journal = self.journal_alone()
        self.hold_the_lock(journal, 2.0)
        previous = signal.signal(signal.SIGALRM, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGALRM, previous)
        signal.setitimer(signal.ITIMER_REAL, 0.4)
        started = monotonic()
        with self.assertRaises(KeyboardInterrupt), journal._lock(exclusive=True):
            self.fail("the lock was taken while another process held it")
        self.assertLess(monotonic() - started, 0.9)
        self.assertLess(self.taken(journal), 3)

    # -- R12 Am5.10: receiving reads the shared verified view, and refuses whatever a full read refuses ---------

    def full_reads(self):
        """The same code with the shared view forced off: every read verifies, decodes and projects from the first row."""
        from floati import cross_journal
        from floati.cross_reserve import project

        verified = CrossJournal._verified

        def fresh(journal, position, *, shared=False, data_needed=True):
            journal._prefix_cache = None
            return verified(journal, position)

        for target, name, value in ((CrossJournal, "_verified", fresh), (cross_journal, "_project", project)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def either_way(self):
        """Run a case on the shared view and then with full reads. Both must end the same."""
        for full in (False, True):
            with self.subTest(full_reads=full):
                if full:
                    self.full_reads()
                yield full

    def work_of_one_message(self, run, note):
        """Rows decoded and rows projected on the receiving side while it handles one message's frames."""
        from floati import cross_journal, cross_reserve, cross_session

        counted, watching = {"decoded": 0, "projected": 0}, threading.local()
        decode, apply, dispatch = cross_journal.decode_frames, cross_reserve._apply, cross_session._Consumer.dispatch

        def decoding(data, *arguments, **options):
            rows = decode(data, *arguments, **options)
            counted["decoded"] += len(rows) if getattr(watching, "on", False) else 0
            return rows

        def applying(*arguments, **options):
            counted["projected"] += getattr(watching, "on", False)
            return apply(*arguments, **options)

        def handling(consumer, frame, deadline):
            watching.on = consumer.journal is run.server.journal
            try:
                return dispatch(consumer, frame, deadline)
            finally:
                watching.on = False

        with mock.patch.object(cross_journal, "decode_frames", decoding),\
                mock.patch.object(cross_journal, "_apply", applying), mock.patch.object(cross_reserve, "_apply", applying),\
                mock.patch.object(cross_session._Consumer, "dispatch", handling):
            status = run.client.send(lan._SEND, note, _request(run.client_pair.outbound, note=note),
                                     deadline=monotonic() + 15, timestamp=peers._STAMP)
            self.assertEqual("delivered_remote", status.outcome, status)
        return counted

    def test_receiving_costs_the_same_on_a_long_journal(self):
        run = self.pair_up(sessions=5)
        self.dial(run)
        short = self.work_of_one_message(run, "short")
        for index in range(200):
            self.reverse(run, key=f"grow-{index}", note=f"grow {index}")
        self.work_of_one_message(run, "reads-the-new-rows-once")
        long = self.work_of_one_message(run, "long")
        rows = len(run.server.journal.read_committed().records)
        self.assertGreater(rows, 220)
        self.assertLess(short["decoded"] + short["projected"], 60, short)
        for what in short:
            self.assertLessEqual(long[what], short[what] + 2, (what, short, long, rows))

    def test_both_ways_write_the_same_rows(self):
        written = []
        for _ in self.either_way():
            run = self.pair_up(sessions=3)
            waiting = self.reverse(run, key="waiting", note="waiting")
            asking = self.connected(run, hold=3)
            self.assertEqual("delivered_remote", self.hand(run, waiting).outcome)
            self.assertEqual("delivered_remote", self.hand(run, self.reverse(run, key="two", note="two")).outcome)
            asking.result(timeout=20)
            run.owning.result(timeout=20)
            run.client.send(lan._SEND, "after", _request(run.client_pair.outbound, note="after"),
                            deadline=monotonic() + 15, timestamp=peers._STAMP)
            run.later[0].result(timeout=20)
            keep = ("seq", "kind", "pair_id", "direction", "delivery_seq", "envelope_digest", "envelope_id", "frontier",
                    "code", "enable_generation", "phase", "schema_version")
            written.append([{key: row[key] for key in keep if key in row}
                            for row in run.server.journal.read_committed(require_settled=True).records])
        self.assertEqual(written[0], written[1])
        self.assertGreater(len(written[0]), 15)

    def journal_file(self, run):
        directory = run.server.journal.directory
        return max(directory.glob("journal-g*.jsonl"))

    def damaged(self, damage):
        """One delivered message, then `damage(run, path)` between two holds, then another message."""
        endings = []
        for _ in self.either_way():
            run = self.pair_up(sessions=2)
            self.dial(run)
            run.owning.result(timeout=20)
            path = self.journal_file(run)
            damage(run, path)
            status = run.client.send(lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                     deadline=monotonic() + 5, timestamp=peers._STAMP)
            data = path.read_bytes()
            endings.append((status.outcome, b'"note":"next"' in data))
            run.stop.set()
            run.owners.wake_all()
        self.assertEqual(endings[0], endings[1], "the shared view and a full read ended differently")
        return endings[0]

    def test_a_changed_old_byte_is_found_by_the_next_hold(self):
        def damage(run, path):
            data = path.read_bytes()
            at = data.index(b'"kind"')
            path.write_bytes(data[:at] + b'"kinD"' + data[at + 6:])

        self.assertEqual(("UNKNOWN", False), self.damaged(damage))

    def test_an_old_byte_that_changes_under_an_open_stream_stops_the_next_frame(self):
        """No new connection opens in between, so nothing but the comparison at the start of a hold can find it."""
        for _ in self.either_way():
            run = self.pair_up()
            asking = self.connected(run, hold=3)
            self.assertEqual("delivered_remote", self.hand(run, self.reverse(run, key="one", note="one")).outcome)
            record = self.reverse(run, key="two", note="two")
            path = self.journal_file(run)
            before = path.stat()
            data = path.read_bytes()
            at = data.index(b'"kind"')
            path.write_bytes(data[:at] + b'"kinD"' + data[at + 6:])
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual((before.st_ino, before.st_size), (path.stat().st_ino, path.stat().st_size))
            sent = []
            from floati.cross_lan import LanSession

            send = LanSession._send_frame

            def recorded(session, payload, deadline):
                if session._transport is run.server.transport:
                    sent.append(payload)
                return send(session, payload, deadline)

            with mock.patch.object(LanSession, "_send_frame", recorded):
                self.assertEqual("UNKNOWN", self.hand(run, record).outcome)
            self.assertEqual([], sent, "a frame left on a journal that had changed")
            self.assertEqual(["one"], self.notes(run))
            run.stop.set()
            run.owners.wake_all()
            asking.result(timeout=20)

    def test_a_shorter_and_a_regrown_file_are_found_by_the_next_hold(self):
        def shorter(run, path):
            data = path.read_bytes()
            path.write_bytes(data[:data.rindex(b"\n", 0, len(data) - 1) + 1])

        def regrown(run, path):
            data = path.read_bytes()
            lines = data.split(b"\n")[:-1]
            path.write_bytes(b"\n".join([*lines[:-2], lines[0], lines[1], lines[2], lines[3]]) + b"\n")

        for name, damage in (("shorter", shorter), ("regrown", regrown)):
            with self.subTest(file=name):
                self.assertEqual(("UNKNOWN", False), self.damaged(damage))

    def test_what_another_process_appended_is_read_and_used(self):
        def foreign(run, path):
            _, other = self.another_process(run)
            self.assertEqual("committed", other.allocate_outbound(
                lan._SEND, "foreign", _request(run.server_pair.outbound, note="foreign"), peers._STAMP).status)

        self.assertEqual(("delivered_remote", True), self.damaged(foreign))

    def another_process(self, run):
        """A second journal object on the same files and store, as another command of this machine would open."""
        first = run.server.journal
        return first, CrossJournal(first.directory, anchor_store=first._anchor_store,
                                   enable_inventory=lan._OwnedEnableInventory(),
                                   enable_approval=lambda phase, body: False,
                                   prove_pair_material=lambda record, *, phase: True,
                                   authorize_local_send=lambda capability, sender: True,
                                   dial_prerequisites=lambda *_: True)

    def test_a_file_swapped_during_a_hold_is_verified_in_full(self):
        for _ in self.either_way():
            run = self.pair_up()
            self.dial(run)
            journal, path = run.server.journal, self.journal_file(run)
            position = journal._load()[0]
            with self.assertRaises(Exception) as found, journal._lock(exclusive=True):
                records, _ = journal._traffic_view(position)
                self.assertGreater(len(records), 3)
                data = path.read_bytes()
                at = data.index(b'"kind"')
                swapped = path.with_name("swapped")
                swapped.write_bytes(data[:at] + b'"kinD"' + data[at + 6:])
                os.replace(swapped, path)
                journal._traffic_view(position)
            self.assertEqual("cross_journal_corrupt", found.exception.code)

    def test_a_marker_whose_hash_does_not_match_gives_a_received_frame_a_full_read(self):
        """A new process may start from the marker's bytes when they match its hash. Otherwise it validates everything."""
        import json

        from floati import cross_journal

        endings = []
        for wrong in (False, True):
            with self.subTest(wrong_hash=wrong):
                run = self.pair_up()
                asking = self.connected(run, hold=3)
                self.assertEqual("delivered_remote", self.hand(run, self.reverse(run, key="one", note="one")).outcome)
                record = self.reverse(run, key="two", note="two")  # Allocation, and only allocation, writes the marker.
                journal = run.server.journal
                marker = journal.directory / "journal.validated"
                body = json.loads(marker.read_bytes())
                digests = [key for key, value in body.items() if key != "head_sha256" and isinstance(value, str)
                           and len(value) == 64]
                self.assertTrue(digests, body.keys())
                if wrong:
                    for key in digests:
                        body[key] = "0" * 64
                    marker.write_bytes(cross_journal.encode_frame(body))
                trusted, validated = [], []
                trust, verify = cross_journal._Prefix.trust_validated, cross_journal._verify_frames

                def trusting(prefix, *arguments):
                    trusted.append(True)
                    return trust(prefix, *arguments)

                def verifying(data, journal_id, resume=None):
                    validated.append(resume is None or resume[0] == 0)
                    return verify(data, journal_id, resume)

                journal._prefix_cache = None  # As in a process that has verified nothing yet.
                with mock.patch.object(cross_journal._Prefix, "trust_validated", trusting),\
                        mock.patch.object(cross_journal, "_verify_frames", verifying):
                    outcome = self.hand(run, record).outcome
                self.assertEqual(not wrong, bool(trusted), "the marker was used although its hash did not match")
                self.assertEqual(wrong, any(validated), "a full validation was skipped or not needed")
                endings.append((outcome, self.notes(run)))
                asking.result(timeout=20)
        self.assertEqual([("delivered_remote", ["one", "two"])] * 2, endings)

    def test_a_failed_append_drops_the_view_and_the_next_message_is_served(self):
        for _ in self.either_way():
            run = self.pair_up(sessions=3)
            self.dial(run)
            run.owning.result(timeout=20)
            journal = run.server.journal
            append, failed = journal.storage.append, []

            def failing(*arguments, **options):
                if not failed:
                    failed.append(True)
                    raise OSError("no space")
                return append(*arguments, **options)

            with mock.patch.object(journal.storage, "append", failing):
                first = run.client.send(lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                        deadline=monotonic() + 5, timestamp=peers._STAMP)
            self.assertEqual(([True], "UNKNOWN"), (failed, first.outcome))
            second = run.client.send(lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                     deadline=monotonic() + 15, timestamp=peers._STAMP)
            self.assertEqual("delivered_remote", second.outcome, second)
            self.assertEqual(2, len(self.rows(run.server, "remote_inbound")))

    def test_a_hold_that_fails_keeps_no_view(self):
        run = self.pair_up()
        self.dial(run)
        journal = run.server.journal
        with journal._lock(exclusive=True):
            journal._traffic_view(journal._load()[0])
        self.assertIsNotNone(journal._prefix_cache)
        with self.assertRaises(ValueError), journal._lock(exclusive=True):
            journal._traffic_view(journal._load()[0])
            raise ValueError
        self.assertIsNone(journal._prefix_cache)

    def test_a_shared_row_cannot_be_changed_and_a_projection_is_the_callers_own(self):
        run = self.pair_up()
        self.dial(run)
        journal = run.server.journal
        with journal._lock(exclusive=True):
            records, state = journal._traffic_view(journal._load()[0])
            with self.assertRaises(TypeError):
                records[0]["kind"] = "changed"
            with self.assertRaises(TypeError):
                records.append({})
            state.active_pairs.clear()
            state.phases.clear()
            _, again = journal._traffic_view(journal._load()[0])
            self.assertEqual([lan._PAIR], list(again.active_pairs))
            self.assertIn("enable_complete", again.phases)
        with self.assertRaises(ProtocolRefusal):
            journal._traffic_view(journal._load()[0])

    def test_the_store_is_asked_for_every_frame(self):
        run = self.pair_up(sessions=2)
        self.dial(run)
        store, dispatch = run.server.journal._anchor_store, []
        read = store.read

        def reading():
            dispatch.append(True)
            return read()

        with mock.patch.object(store, "read", reading):
            self.dial_again(run, "one")
            once = len(dispatch)
        self.assertGreaterEqual(once, 6, "a frame was served without asking the independent store")

    def dial_again(self, run, note):
        status = run.client.send(lan._SEND, note, _request(run.client_pair.outbound, note=note),
                                 deadline=monotonic() + 15, timestamp=peers._STAMP)
        self.assertEqual("delivered_remote", status.outcome, status)

    # -- R12 Am5.8: a permit outlives its own messages (R6.7: "concurrent appends may extend a verified prefix") --

    def losing(self, *numbers):
        """The connection breaks just as the sender acknowledges these receipts, so the other side never hears it."""
        from floati.cross_lan import LanSession

        send, left = LanSession._send_frame, set(numbers)

        def cut(session, payload, deadline):
            frame, = decode_frames(payload + b"\n")
            if frame.get("t") == "receipt_ack" and frame["seq"] in left:
                left.discard(frame["seq"])
                session.close()
                raise ConnectionResetError
            return send(session, payload, deadline)

        return mock.patch.object(LanSession, "_send_frame", cut)

    def confirmed(self, run):
        return sorted(row["delivery_seq"] for row in self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound))

    def test_five_messages_and_any_one_lost_acknowledgement_can_all_be_retired_after_one_more_connection(self):
        """The independent review's F1: `cross prune` stopped for good at the first message whose confirmation was lost."""
        from floati.cross_delivery import retirable_through

        for lost in range(1, 6):
            with self.subTest(lost=lost):
                run = self.pair_up(sessions=6)
                with self.losing(lost):
                    self.assertEqual("delivered_remote", self.dial(run).outcome)  # The fixture's own number 1.
                    for number in range(2, 6):
                        self.assertEqual("delivered_remote", self.dial_as(run, f"m{number}").outcome)
                for owning in (run.owning, *run.later)[:5]:
                    owning.result(timeout=20)
                self.assertEqual("delivered_remote", self.dial_as(run, "one-more").outcome)
                run.later[4].result(timeout=20)
                self.assertEqual([1, 2, 3, 4, 5, 6], self.confirmed(run))
                inbound = self.rows(run.server, "remote_inbound", run.client_pair.outbound)
                read = [{"kind": "remote_local_ack", "inbound_id": row["id"]} for row in inbound]
                self.assertEqual(6, retirable_through(0, inbound, [*read, *self.rows(run.server, "remote_receipt_confirmed")]))

    def test_an_ordinary_stop_after_a_message_is_made_up_too(self):
        run = self.pair_up(sessions=2)
        self.when_a_frame_arrives(run, "envelope", run.stop.set)
        self.dial(run)
        run.owning.result(timeout=20)
        run.stop.clear()
        self.assertEqual("delivered_remote", self.dial_as(run, "two").outcome)
        run.later[0].result(timeout=20)
        self.assertEqual([1, 2], self.confirmed(run))

    def test_the_answering_machine_makes_up_its_own_direction_as_well(self):
        """The dialler receives too: an acknowledgement that the listener could not send is made up on the next dial."""
        run = self.pair_up(sessions=2)
        with self.losing_from(run.server, 1):
            reverse = self.submit(run, self.reverse(run, key="one", note="one"))
            self.dial_as(run, "ask-one")
            reverse.result(timeout=20)
        run.owning.result(timeout=20)
        self.assertEqual([], self.rows(run.client, "remote_receipt_confirmed", run.server_pair.outbound))
        self.dial_as(run, "ask-two")
        run.later[0].result(timeout=20)
        self.assertEqual([1], [row["delivery_seq"] for row in self.rows(
            run.client, "remote_receipt_confirmed", run.server_pair.outbound)])

    def losing_from(self, peer, number):
        from floati.cross_session import _Consumer

        send, left = _Consumer.send, [True]

        def cut(consumer, frame, deadline):
            if left and consumer.journal is peer.journal and frame.get("t") == "receipt_ack" and frame["seq"] == number:
                left.clear()
                consumer.session.close()
                raise ConnectionResetError
            return send(consumer, frame, deadline)

        return mock.patch.object(_Consumer, "send", cut)

    def test_the_peers_ten_seconds_start_when_its_last_frame_has_been_handled(self):
        """The independent review's F2: a journal busy for 6.5 s here and 5 s there keeps every rule."""
        from floati import cross_session

        run = self.pair_up()
        self.when_a_frame_arrives(run, "envelope", lambda: self.hold_the_lock(run.server.journal, 6.5))
        answered = cross_session._Exchange._answered

        def busy(exchange, frame, deadline):
            if exchange.consumer.journal is run.client.journal:
                self.hold_the_lock(run.client.journal, 5)
            return answered(exchange, frame, deadline)

        with mock.patch.object(cross_session._Exchange, "_answered", busy):
            status = run.client.send(lan._SEND, "first", peers._lan_request(run.client_pair), deadline=monotonic() + 40,
                                     timestamp=peers._STAMP)
        ended = run.owning.result(timeout=20)
        self.assertEqual(("delivered_remote", "closed", [1]), (status.outcome, ended.outcome, self.confirmed(run)), ended)

    def gaps(self, run):
        """How long each side is ready to wait, from the end of its own last step, at every wait of the session."""
        from floati.cross_lan import LanSession

        waits, real = [], LanSession.wait_readable

        def waiting(session, until, *arguments):
            waits.append((session, until - monotonic()))
            return real(session, until, *arguments)

        patcher = mock.patch.object(LanSession, "wait_readable", waiting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return waits

    def test_the_dialler_counts_from_the_end_of_its_own_handling_as_well(self):
        """An ask that is held for its answer. The dialler's journal is busy for 1.5 s while it records the receipt."""
        from floati import cross_session

        run = self.pair_up()
        answered = cross_session._Exchange._answered

        def busy(exchange, frame, deadline):
            if exchange.consumer.journal is run.client.journal:
                self.hold_the_lock(run.client.journal, 1.5)
            return answered(exchange, frame, deadline)

        waits = self.gaps(run)
        with mock.patch.object(cross_session._Exchange, "_answered", busy):
            asked = run.pool.submit(self.ask, run, monotonic() + 25)
            self.assertEqual("delivered_remote", asked.result(timeout=40)[0].outcome)
        run.owning.result(timeout=20)
        held = [left for session, left in waits if session._transport is run.client.transport]
        self.assertTrue(held, "the ask was not held")
        self.assertGreater(held[0], 9.5, "the dialler took its own waiting off the peer's time")

    def test_a_step_of_this_sides_own_gives_the_peer_its_whole_time_again(self):
        """The listener's own barrier waits 1.5 s for the journal before it goes out."""
        from floati import cross_session

        run = self.pair_up()
        prepare = cross_session._Exchange.prepare

        def late(exchange):
            if exchange.consumer.journal is run.server.journal:
                self.hold_the_lock(run.server.journal, 1.5)
            return prepare(exchange)

        waits = self.gaps(run)
        with mock.patch.object(cross_session._Exchange, "prepare", late):
            self.assertEqual("delivered_remote", self.dial(run).outcome)
        run.owning.result(timeout=20)
        own = [left for session, left in waits if session._transport is run.server.transport]
        self.assertGreater(own[0], 9.5, "the listener took its own waiting off the peer's time")

    def test_a_restore_after_an_admitted_message_is_seen_at_the_next_frame(self):
        """The independent review's F5, by its own test: the permit stood before the message that the restore took back."""
        self.restored_between_two_messages("remote_receipt_confirmed")

    def test_the_same_restore_is_seen_when_no_acknowledgement_came_in_between(self):
        from floati.cross_session import _Consumer

        send = _Consumer.send
        self.restored_between_two_messages("remote_inbound", mock.patch.object(
            _Consumer, "send", lambda side, frame, deadline: None if frame.get("t") == "receipt_ack"
            else send(side, frame, deadline)))

    def restored_between_two_messages(self, after, meanwhile=nullcontext()):
        from floati.cross_journal import CHECKPOINT, SEAL

        run = self.pair_up()
        asking = self.connected(run, hold=5)
        receiver = run.client.journal
        with receiver._lock(exclusive=True):
            files = [receiver.directory / name for name in (CHECKPOINT, SEAL, receiver._load()[0]["journal_file"])]
            backup = {file: file.read_bytes() for file in files}
        first = self.reverse(run, key="first-note", note="first")
        with meanwhile:
            self.assertEqual("delivered_remote", self.hand(run, first).outcome)
        until = monotonic() + 3
        while not self.rows(run.client, after, run.server_pair.outbound):
            self.assertLess(monotonic(), until)
            sleep(0.01)
        with receiver._lock(exclusive=True):
            for file, data in backup.items():
                file.write_bytes(data)
        result = self.hand(run, self.reverse(run, key="second-note", note="second"))
        asking.result(timeout=15)
        self.assertEqual("UNKNOWN", result.outcome)
        self.assertEqual([], self.notes(run), "a message was admitted on a history that had lost the one before")

    def test_a_peer_that_stays_silent_is_still_cut(self):
        from floati import cross_session

        run = self.pair_up()
        with mock.patch.object(cross_session, "_FRAME_GAP", 1.0):
            started = []
            real = cross_session._Consumer.begin

            def begun(consumer, deadline):
                real(consumer, deadline)
                started.append(monotonic())

            with mock.patch.object(cross_session._Consumer, "begin", begun):
                session = self.connect_only(run)
                ended = run.owning.result(timeout=20)
                took = monotonic() - started[-1]
                session.close()
        self.assertEqual("UNKNOWN", ended.outcome)
        self.assertTrue(0.9 < took < 4, took)

    def test_requests_that_send_nothing_give_a_silent_peer_no_new_time(self):
        """The independent review's N1, by its own test."""
        from floati import cross_session

        run = self.pair_up()
        with mock.patch.object(cross_session, "_FRAME_GAP", 1.0):
            session = self.connect_only(run)
            until = monotonic() + 4
            while not run.owning.done() and monotonic() < until:
                run.owners.submit(Capability("L", lan._PAIR, verb="send"), "no-such-record", "sender", deadline=monotonic() + 0.3)
                sleep(0.3)
            over = run.owning.done()
            run.stop.set()
            run.owners.wake_all()
            run.owning.result(timeout=20)
            session.close()
        self.assertTrue(over, "failed requests kept a silent peer's stream open")

    def test_a_local_step_that_fails_late_is_not_taken_from_the_peer(self):
        from floati import cross_session

        run, prepare = self.pair_up(), cross_session._Exchange.prepare

        late = []

        def slow(exchange):
            if exchange.record_id == "no-such-record":
                late.append(sleep(1.2))
            return prepare(exchange)

        waits, begin = self.gaps(run), cross_session._Consumer.begin

        def begun(consumer, deadline):
            """Hold the owner's first look until the request is queued.

            The owner is announced before it begins, but the waiting thread queues its request only when it next runs.
            After the first look the owner's own barrier goes first, and this silent peer never answers it.
            """
            until = monotonic() + 5
            while consumer.owned and not any(slot.queue for slot in run.owners._slots):
                self.assertLess(monotonic(), until, "the request was never queued")
                sleep(0.005)
            return begin(consumer, deadline)

        with mock.patch.object(cross_session._Exchange, "prepare", slow),\
                mock.patch.object(cross_session._Consumer, "begin", begun):
            asked = run.pool.submit(run.owners.submit, Capability("L", lan._PAIR, verb="send"), "no-such-record", "sender",
                                    deadline=monotonic() + 9)
            session = self.connect_only(run)
            self.assertEqual("UNKNOWN", asked.result(timeout=10).outcome)
            sleep(0.3)
            run.stop.set()
            run.owners.wake_all()
            run.owning.result(timeout=20)
            session.close()
        own = [left for one, left in waits if one._transport is run.server.transport]
        self.assertEqual(1, len(late))
        self.assertGreater(own[0], 9.8, own)

    def test_a_confirmation_that_cannot_be_booked_ends_no_connection(self):
        """The independent review's N2, by its own test: the journal defers this one row, for whatever reason."""
        from floati import cross_journal

        run, admit = self.pair_up(sessions=3), cross_journal.admit

        def no_repair_room(state, record, *arguments, **options):
            if record.get("kind") == "remote_receipt_confirmed" and record.get("delivery_seq") == 1:
                return "completion_deferred"
            return admit(state, record, *arguments, **options)

        with self.losing(1):
            self.assertEqual("delivered_remote", self.dial(run).outcome)
        with mock.patch.object(cross_journal, "admit", no_repair_room):
            self.assertEqual("delivered_remote", self.dial_as(run, "beside").outcome)
        self.assertEqual("delivered_remote", self.dial_as(run, "after").outcome)
        for owning in [run.owning, *run.later]:
            owning.result(timeout=20)
        self.assertEqual([1, 2, 3], self.confirmed(run))

    def connect_only(self, run):
        """An authenticated dialler that says hello and then nothing."""
        from floati.cross_session import _Consumer

        capability = Capability("L", lan._PAIR, verb="send")
        record = run.client.journal.allocate_outbound(capability, "silent", _request(run.client_pair.outbound, note="silent"),
                                                      peers._STAMP).record_id
        session = run.client.transport.dial(capability, record, "sender", monotonic() + 15)
        _Consumer(session).begin(monotonic() + 15)
        return session

    def connected(self, run, hold=9):
        """The dialler asks and holds its connection; the listener has settled that question."""
        asking = run.pool.submit(self.ask, run, monotonic() + hold)
        deadline = monotonic() + 15
        while not self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound):
            self.assertLess(monotonic(), deadline, "the question was never settled")
            sleep(0.02)
        return asking

    def hand(self, run, record, seconds=5):
        return run.owners.submit(Capability("L", lan._PAIR, verb="send"), record, "sender",
                                 deadline=monotonic() + seconds)

    def notes(self, run):
        return [row["envelope"]["note"] for row in self.rows(run.client, "remote_inbound", run.server_pair.outbound)]

    def test_three_messages_in_a_row_ride_one_connection_while_the_other_side_sends_three(self):
        run = self.pair_up(sessions=4)
        asking = self.connected(run)
        held = run.owners._slots[0].consumer.session
        for index in range(3):
            status = self.hand(run, self.reverse(run, key=f"m-{index}", note=f"message {index}"))
            self.assertEqual("delivered_remote", status.outcome, (index, status))
            self.assertIs(held, run.owners._slots[0].consumer.session, "a message needed another connection")
            # The other way round: this side can only dial, so each of its messages brings its own connection.
            back = run.client.send(lan._SEND, f"back-{index}", _request(run.client_pair.outbound, note=f"back {index}"),
                                   deadline=monotonic() + 15, timestamp=peers._STAMP)
            self.assertEqual("delivered_remote", back.outcome, (index, back))
        self.assertEqual(["message 0", "message 1", "message 2"], self.notes(run))
        self.assertEqual(4, len(self.rows(run.server, "remote_inbound", run.client_pair.outbound)))
        self.assertEqual("delivered_remote", asking.result(timeout=20)[0].outcome)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

    def test_a_reply_that_was_waiting_does_not_cost_the_next_message_its_connection(self):
        run = self.pair_up()
        # Recorded before the asker connects, so the checked pages already hold it as outstanding.
        waiting = self.reverse(run, key="waiting", note="the waiting one")
        asking = self.connected(run)
        self.assertEqual("delivered_remote", self.hand(run, waiting).outcome)
        second = self.hand(run, self.reverse(run, key="second", note="the second"))
        self.assertEqual("delivered_remote", second.outcome, second)
        self.assertEqual(["the waiting one", "the second"], self.notes(run))
        asking.result(timeout=20)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

    def checked_permit(self, outstanding=1):
        """A live stream's own comparison, with one delivered message and `outstanding` checked intents behind it."""
        run = self.pair_up()
        kept = [self.reverse(run, key=f"kept-{index}", note=f"kept {index}") for index in range(outstanding)]
        delivered = self.reverse(run, key="delivered", note="delivered")
        from floati.cross_lan import LanSession

        compare, seen = LanSession._check_local_output_inventory, []

        def noted(session, *arguments):
            if session.opened is not None and not session._output_direction == run.client_pair.outbound:
                seen.append(session._output_inventory)
            return compare(session, *arguments)

        with mock.patch.object(LanSession, "_check_local_output_inventory", noted):
            asking = self.connected(run)
            self.assertEqual("delivered_remote", self.hand(run, delivered).outcome)
        fresh = self.reverse(run, key="fresh", note="fresh")
        slot, = run.owners._slots
        journal = run.server.journal
        records = list(journal.read_committed(require_settled=True).records)
        journal_id, position = slot.consumer.permit_out[:2]

        def judge(rows):
            try:
                return seen[-1](journal_id, rows)
            except ProtocolRefusal as refusal:
                return refusal.code

        self.assertIs(True, judge(records))
        scope = {key: records[-1][key] for key in ("enable_id", "enable_generation", "pair_id", "direction")}
        self.assertEqual(run.server_pair.outbound, scope["direction"])

        def finish():
            run.stop.set()
            run.owners.wake_all()
            asking.result(timeout=20)
            run.owning.result(timeout=20)

        self.addCleanup(finish)
        return SimpleNamespace(judge=judge, records=records, position=position, scope=scope, kept=kept, fresh=fresh,
                               delivered=delivered, journal_id=journal_id)

    def test_only_a_receipt_for_a_known_message_with_its_own_digest_extends_a_permit(self):
        case = self.checked_permit()
        outbound = {row["id"]: row for row in case.records if row["kind"] == "remote_outbound"}

        def receipt(record_id, **changes):
            source = outbound[record_id]
            row = dict(case.scope, kind="remote_peer_receipt", id="cross-peer-receipt-" + record_id,
                       outbound_id=record_id, delivery_seq=source["delivery_seq"],
                       envelope_digest=source["envelope_digest"], receipt_digest="1" * 64)
            return dict(row, **changes)

        for name, row, stands in (
                ("a checked outstanding message", receipt(case.kept[0]), True),
                ("a message allocated after the check", receipt(case.fresh), True),
                ("another digest", receipt(case.kept[0], envelope_digest="0" * 64), False),
                ("another number", receipt(case.kept[0], delivery_seq=99), False),
                ("no such message", receipt(case.kept[0], outbound_id="remote-outbound-none"), False),
                ("a second receipt for one message", receipt(case.delivered), False)):
            with self.subTest(receipt_for=name):
                self.assertIs(stands, case.judge([*case.records, row]))

    def test_a_new_message_must_be_above_every_checked_number(self):
        case = self.checked_permit()
        source = next(row for row in case.records if row["id"] == case.fresh)
        above = dict(source, id="remote-outbound-above", delivery_seq=source["delivery_seq"] + 1)
        self.assertIs(True, case.judge([*case.records, above]))
        self.assertIs(False, case.judge([*case.records, dict(above, delivery_seq=1)]))

    def test_a_checked_row_that_is_gone_or_different_ends_the_permit(self):
        from floati.framing import encode_frame
        from floati.cross_coordinates import digest

        case = self.checked_permit(outstanding=2)
        checked = next(index for index, row in enumerate(case.records) if row["id"] == case.kept[0])
        self.assertLess(checked, case.position)
        changed = list(case.records)
        changed[checked] = dict(changed[checked], envelope_digest="0" * 64)
        self.assertEqual("cross_stream_owner_invalid", case.judge(changed), "a checked message changed")
        gone = list(case.records)
        gone[checked] = dict(gone[checked], kind="remote_attempt")
        self.assertEqual("cross_stream_owner_invalid", case.judge(gone), "a checked message disappeared")
        self.assertEqual("cross_stream_owner_invalid", case.judge(case.records[:case.position - 1]), "a shorter journal")
        regrown = list(case.records)
        regrown[case.position - 1] = dict(regrown[case.position - 1], id="another-row")
        self.assertEqual("cross_stream_owner_invalid", case.judge(regrown), "a journal regrown past the old length")
        self.assertNotEqual(digest(encode_frame(regrown[case.position - 1])),
                            digest(encode_frame(case.records[case.position - 1])))

    def test_every_kind_of_row_is_placed_on_purpose_beside_a_permit(self):
        """A new kind turns this red. Decide whether it can change what the peer checked before you add it here."""
        from floati.cross_journal import KNOWN_KINDS

        judged = {"remote_outbound", "remote_peer_receipt", "remote_reconcile_frontier"}
        beside = {"remote_attempt", "remote_transport_attempt", "remote_session_opened"}
        ends_the_permit = {
            "remote_inbound", "remote_receipt_confirmed", "remote_reconcile_progress", "remote_session_refused",
            "remote_sender_replay", "remote_unpair_notice_received", "remote_endpoint_registered", "remote_presented",
            "remote_local_ack", "remote_hold_rejected", "cross_optin", "cross_inventory_item", "cross_ceremony_opened",
            "cross_ceremony_closed", "cross_pair_active", "cross_pair_seen", "cross_pair_revoked", "cross_peer_address",
            "cross_teardown_receipt", "cross_journal_tail_repaired", "cross_journal_link", "cross_trust_checkpoint",
            "cross_prune_checkpoint", "cross_sender_floor", "remote_recipient_retired",
        }
        self.assertEqual(set(KNOWN_KINDS), judged | beside | ends_the_permit)
        case = self.checked_permit()
        for kind in sorted(beside | ends_the_permit | {"a_kind_nobody_placed"}):
            with self.subTest(kind=kind):
                row = dict(case.scope, kind=kind, id="row-" + kind, code="none")
                self.assertIs(kind in beside, case.judge([*case.records, row]))
        elsewhere = dict(case.scope, kind="remote_reconcile_frontier", id="cross-reconcile-frontier-other",
                         frontier=1, checkpoint_digest="a" * 64)
        self.assertIs(False, case.judge([*case.records, elsewhere]), "a frontier from another exchange")
        lost = dict(case.scope, kind="remote_session_refused", id="lost", code="cross_delivery_history_lost")
        self.assertEqual("cross_delivery_history_lost", case.judge([*case.records, lost]))

    def test_the_frontier_an_exchange_published_itself_does_not_end_its_permit(self):
        run = self.pair_up(sessions=3)
        answer = self.submit(run, self.reverse(run, recipient="stranger"))
        self.dial(run)
        answer.result(timeout=20)
        run.owning.result(timeout=20)
        run.client.prune_receiver(lan._PAIR, run.server_pair.outbound, 1)
        self.assertEqual([], self.rows(run.server, "remote_reconcile_frontier"))
        asking = self.connected(run)
        deadline = monotonic() + 5
        while not self.rows(run.server, "remote_reconcile_frontier", run.server_pair.outbound):
            self.assertLess(monotonic(), deadline, "the exchange published no frontier")
            sleep(0.02)
        for index in range(2):
            status = self.hand(run, self.reverse(run, key=f"m-{index}", note=f"message {index}"))
            self.assertEqual("delivered_remote", status.outcome, status)
        asking.result(timeout=20)
        self.assertEqual("closed", run.later[0].result(timeout=20).outcome)

    def test_a_journal_restored_to_an_older_copy_closes_the_stream_and_sends_nothing(self):
        from floati import cross_session
        from tests.cross_journal_harness import snapshot

        for grown in (False, True):
            with self.subTest(regrown_past_the_old_length=grown):
                run, older = self.pair_up(), {}
                journal, prepare = run.server.journal, cross_session._Exchange.prepare

                def copied(exchange):
                    if exchange.consumer.journal is journal and not older:
                        # The machine is copied with this stream already open, just before one more local row.
                        older.update(files=snapshot(journal.directory), anchor=journal._anchor_store.value)
                        self.reverse(run, key="after-the-copy", note="after the copy")
                    return prepare(exchange)

                with mock.patch.object(cross_session._Exchange, "prepare", copied):
                    asking = self.connected(run)
                self.assertEqual("delivered_remote", self.hand(run, self.reverse(run, key="one", note="one")).outcome)
                position = run.owners._slots[0].consumer.permit_out[1]
                self.assertEqual(["one"], self.notes(run))
                for path in journal.directory.iterdir():
                    if path.is_file() and not path.name.endswith(".lock") and path.name not in older["files"]:
                        path.unlink()
                for name, data in older["files"].items():
                    (journal.directory / name).write_bytes(data)
                journal._anchor_store.value = older["anchor"]
                record = self.reverse(run, key="restored-0", note="restored 0")
                if grown:
                    for index in range(1, 9):
                        record = self.reverse(run, key=f"restored-{index}", note=f"restored {index}")
                count = len(journal.read_committed(require_settled=True).records)
                self.assertEqual(grown, count > position, (count, position))
                status = self.hand(run, record)
                self.assertEqual("UNKNOWN", status.outcome, status)
                ended = run.owning.result(timeout=20)
                self.assertEqual("UNKNOWN", ended.outcome, "the stream outlived the journal it was checked against")
                self.assertEqual(["one"], self.notes(run))
                asking.result(timeout=20)

    # -- R12 Am5.8: when only this side moved, its request ends and the peer's stream serves on ---------------

    NO_PERMIT = ("UNKNOWN", "cross_stream_owner_invalid")

    def other_stream_records_a_frontier(self, run):
        from floati import cross_session

        consumer = run.owners._slots[0].consumer
        row = dict(consumer.scope, direction=consumer.outgoing, kind="remote_reconcile_frontier",
                   schema_version=1, frontier=1, checkpoint_digest="a" * 64)
        with consumer.journal.ingress_frame(consumer.session.opened, "reconcile") as (_, _, _, publish):
            cross_session._publish(publish, dict(row, id=cross_session._id("cross-reconcile-frontier", row)))

    def assert_still_served(self, run, asking):
        self.assertFalse(run.owning.done(), "the stream closed")
        self.assertEqual("delivered_remote", asking.result(timeout=20)[0].outcome)
        self.assertEqual("closed", run.owning.result(timeout=20).outcome, "the peer's stream did not end with its bye")

    def test_a_newer_frontier_from_another_stream_ends_the_permit_and_not_the_stream(self):
        run = self.pair_up(sessions=2)
        asking = self.connected(run, hold=4)
        self.assertEqual("delivered_remote", self.hand(run, self.reverse(run, key="one", note="one")).outcome)
        self.other_stream_records_a_frontier(run)
        records = [self.reverse(run, key=f"later-{index}", note=f"later {index}") for index in range(2)]
        waiting = [run.pool.submit(self.hand, run, record, 1) for record in records]
        for request in waiting:
            status = request.result(timeout=20)
            self.assertEqual(self.NO_PERMIT, (status.outcome, status.code))
        self.assertEqual(["one"], self.notes(run))
        self.assert_still_served(run, asking)

    def test_a_send_uses_the_stream_that_still_has_a_permit(self):
        run = self.pair_up(sessions=2)
        first = self.connected(run, hold=8)
        self.other_stream_records_a_frontier(run)
        spent = self.hand(run, self.reverse(run, key="spent", note="spent"))
        self.assertEqual(self.NO_PERMIT, (spent.outcome, spent.code))
        # Only a stream without a permit is left: the answer is the one for no stream at all, by the deadline.
        started = monotonic()
        alone = self.hand(run, self.reverse(run, key="alone", note="alone"), 0.5)
        self.assertEqual(self.NO_PERMIT, (alone.outcome, alone.code))
        self.assertGreaterEqual(monotonic() - started, 0.4, "a request was given to a stream without a permit")
        self.forget_the_frontier(run)
        second = run.pool.submit(run.client.send, _ASK, "again", _request(run.client_pair.outbound, kind="ask_question",
                                 note="again"), deadline=monotonic() + 15, timestamp=peers._STAMP,
                                 hold_for_answer=monotonic() + 4)
        status = self.hand(run, self.reverse(run, key="good", note="good"))
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertEqual(["good"], self.notes(run))
        self.assertFalse(first.done(), "the first connection was no longer open")
        for asked in (first, second):
            asked.result(timeout=20)

    def forget_the_frontier(self, run):
        """The fixture's frontier names nothing the peer pruned, so a later barrier would rightly refuse it."""
        from floati import cross_session

        pages = cross_session._inventory_pages

        def without(consumer, rows):
            return pages(consumer, [row for row in rows if row["kind"] != "remote_reconcile_frontier"])

        patcher = mock.patch.object(cross_session, "_inventory_pages", without)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_change_between_the_attempt_and_the_deposit_sends_nothing_and_keeps_the_stream(self):
        run = self.pair_up(sessions=2)
        asking = self.connected(run, hold=4)
        journal = run.server.journal
        prepare = journal.prepare_local_output

        def moving(*arguments):
            dispatch = prepare(*arguments)
            self.other_stream_records_a_frontier(run)
            return dispatch

        record = self.reverse(run, key="one", note="one")
        with mock.patch.object(journal, "prepare_local_output", moving):
            status = self.hand(run, record)
        self.assertEqual(self.NO_PERMIT, (status.outcome, status.code))
        self.assertEqual([], self.notes(run))
        self.assertEqual(1, len(self.rows(run.server, "remote_attempt", run.server_pair.outbound)))
        self.assert_still_served(run, asking)
        # The same item goes out later, once, on the next connection.
        self.forget_the_frontier(run)
        self.assertEqual(record, self.reverse(run, key="one", note="one", again=True))
        later = run.pool.submit(run.client.send, lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                deadline=monotonic() + 15, timestamp=peers._STAMP)
        self.assertEqual("delivered_remote", self.hand(run, record).outcome)
        self.assertEqual("delivered_remote", later.result(timeout=20).outcome)
        self.assertEqual(["one"], self.notes(run))

    def waiting_request(self, reply=None):
        """A reply waits before the asker connects, so its own inventory runs first; this side moves meanwhile."""
        from floati import cross_session

        run = self.pair_up(sessions=2)
        record = self.reverse(run, key="waiting", note="waiting")
        checked, done = cross_session._Exchange._checked, []

        def late(exchange, frame, deadline):
            if exchange.consumer.journal is run.server.journal and not done:
                done.append(exchange.record_id)
                self.reverse(run, key="late", note="late")
                frame = dict(frame, **(reply or {}))
            return checked(exchange, frame, deadline)

        patcher = mock.patch.object(cross_session._Exchange, "_checked", late)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The queue only exists after the asker connects. First let the reply
        # wait for a stream, then let it queue before the owner's first look.
        waiting, queued = threading.Event(), threading.Event()
        wait = run.owners._lock.wait
        poke, take = cross_session._Slot.poke, cross_session._Slot.take

        def wait_for_stream(timeout):
            waiting.set()
            return wait(timeout)

        def wake(slot):
            if slot.queue and slot.queue[0].args[1] == record:
                queued.set()
            poke(slot)

        def first_look(slot):
            queued.wait(5)
            return take(slot)

        with mock.patch.object(run.owners._lock, "wait", wait_for_stream),\
                mock.patch.object(cross_session._Slot, "poke", wake),\
                mock.patch.object(cross_session._Slot, "take", first_look):
            handed = run.pool.submit(self.hand, run, record)
            self.assertTrue(waiting.wait(5), "the reply never waited for the asker's connection")
            asking = run.pool.submit(self.ask, run, monotonic() + 2)
            self.assertTrue(queued.wait(5), "the reply never entered the stream owner's queue")
            status = handed.result(timeout=20)
        self.assertEqual([record], done)
        return run, record, asking, status

    def test_a_waiting_reply_that_meets_a_local_change_keeps_the_askers_stream_and_goes_out_on_the_next(self):
        run, record, asking, status = self.waiting_request()
        self.assertEqual(self.NO_PERMIT, (status.outcome, status.code))
        self.assert_still_served(run, asking)
        self.assertEqual([], self.notes(run))
        again = run.pool.submit(run.client.send, lan._SEND, "next", _request(run.client_pair.outbound, note="next"),
                                deadline=monotonic() + 15, timestamp=peers._STAMP)
        self.assertEqual("delivered_remote", self.hand(run, record).outcome)
        self.assertEqual("delivered_remote", again.result(timeout=20).outcome)
        self.assertEqual(["waiting"], self.notes(run))

    def test_a_waiting_reply_still_finds_a_frontier_above_this_sides_history_beside_a_local_change(self):
        run, _, asking, status = self.waiting_request({"state": "pruned", "frontier": 99, "checkpoint_digest": "a" * 64})
        self.assertEqual(("UNKNOWN", "cross_reconcile_evidence_invalid"), (status.outcome, status.code))
        self.assertEqual("cross_reconcile_evidence_invalid", run.owning.result(timeout=20).code)
        asking.result(timeout=20)

    def test_a_local_request_is_authorized_again_inside_the_owner(self):
        run = self.pair_up()
        record = self.reverse(run)
        answer = self.submit(run, record, sender="intruder")
        self.dial(run)
        refused = answer.result(timeout=20)
        self.assertEqual(("UNKNOWN", "cross_capability_refused"), (refused.outcome, refused.code))
        self.assertEqual([], self.rows(run.client, "remote_inbound", run.server_pair.outbound))

    def test_an_outbound_rides_the_live_stream_before_any_dial_when_both_exist(self):
        """F13b, R8.4: with a live stream from the pair AND a dial route, the outbound rides the stream; no dial."""
        from floati.cross_lan import LanAddress
        from floati.cross_session import StreamOwners

        # S's dial route to T: a real grant target (a loopback port nobody listens on), so a dial is possible.
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        server_owner, server = self.peer("S", LanAddress("127.0.0.1", closed_port))
        owners, stop = StreamOwners(), threading.Event()
        pool = ThreadPoolExecutor(max_workers=3)
        self.addCleanup(pool.shutdown, wait=True)
        self.addCleanup(stop.set)
        port, (owning,) = self.listening(server, owners, stop, pool, 1)
        client_owner, client = self.peer("T", LanAddress("127.0.0.1", port))
        dials = []
        real_dial = server.transport.dial

        def recorded_dial(*arguments, **options):
            dials.append(arguments[1])
            return real_dial(*arguments, **options)

        server.transport.dial = recorded_dial
        answered = []

        def answer():
            # Once T's ask is confirmed and T's session is held open, S answers through InstalledPeer.send itself.
            for _ in range(1500):
                if self.rows(server, "remote_receipt_confirmed"):
                    break
                sleep(0.02)
            else:
                raise AssertionError("the ask's receipt was never confirmed")
            question, = self.rows(server, "remote_inbound")
            request = _request(server_owner.pair.outbound, kind="ask_answer", sender="peer", recipient="sender",
                               reply_to=question["envelope_id"])

            def hand_off(record, sender):
                return owners.submit(Capability("L", lan._PAIR, verb="send"), record, sender,
                                     deadline=monotonic() + 15)

            answered.append(server.send(Capability("L", lan._PAIR, verb="send"), "answer", request,
                                        deadline=monotonic() + 15, timestamp=peers._STAMP, hand_off=hand_off))

        helper = pool.submit(answer)
        status = client.send(_ASK, "question", _request(client_owner.pair.outbound, kind="ask_question"),
                             deadline=monotonic() + 15, timestamp=peers._STAMP, hold_for_answer=monotonic() + 8)
        helper.result(timeout=30)
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertEqual("delivered_remote", answered[0].outcome, answered[0])
        self.assertEqual([], dials, "the outbound dialled although a live stream from the pair could take it")
        reply, = self.rows(client, "remote_inbound")
        self.assertEqual("ask_answer", reply["envelope"]["kind"])
        self.assertEqual("closed", owning.result(timeout=20).outcome, "the answer did not ride T's one stream")

    def test_stop_racing_a_deposited_reverse_send_gives_one_settled_answer(self):
        from floati.cross_journal import CrossJournal as Journal

        for won in ("stop", "deposit"):
            with self.subTest(won=won):
                run = self.pair_up()
                record = self.reverse(run)
                deposit = Journal.deposit_local_output

                def racing(journal, dispatch):
                    if won == "stop":
                        run.stop.set()
                        return False
                    deposited = deposit(journal, dispatch)
                    run.stop.set()
                    return deposited

                with mock.patch.object(Journal, "deposit_local_output", racing):
                    answer = self.submit(run, record)
                    self.dial(run)
                    reverse = answer.result(timeout=20)
                    run.owning.result(timeout=20)
                inbound = self.rows(run.client, "remote_inbound", run.server_pair.outbound)
                # R8.4: the attempt is published before the deposit either way, so it may exist with zero output.
                self.assertEqual(1, len([row for row in self.rows(run.server, "remote_attempt")
                                         if row["outbound_id"] == record]))
                if won == "stop":
                    self.assertEqual(("UNKNOWN", "cross_local_output_pending"), (reverse.outcome, reverse.code))
                    self.assertEqual([], inbound, "a frame left after stop won the lock order")
                else:
                    self.assertEqual(1, len(inbound), "the deposited frame did not arrive whole")
                    self.assertIn(reverse.outcome, {"UNKNOWN", "delivered_remote", "refused_remote"}, reverse)
                self.assertNotEqual("cross_frame_refused", reverse.code, "a half-sent frame reached the peer")

    def test_stop_settles_the_deposited_request_from_the_owner_itself(self):
        """F7c: on stop, the stream's owner settles the request in hand; the waiter's own fallback never answers."""
        from floati import cross_session
        from floati.cross_journal import CrossJournal as Journal

        run = self.pair_up()
        record = self.reverse(run)
        deposit = Journal.deposit_local_output
        settle = cross_session._Request.settle
        settled = []

        def deposited_then_stopped(journal, dispatch):
            result = deposit(journal, dispatch)
            run.stop.set()  # the stop arrives while the deposited envelope awaits its receipt
            return result

        def recorded(request, status):
            settled.append((threading.get_ident(), status))
            return settle(request, status)

        submitter = []

        def submit():
            submitter.append(threading.get_ident())
            return run.owners.submit(Capability("L", lan._PAIR, verb="send"), record, "sender",
                                     deadline=monotonic() + 15)

        with mock.patch.object(Journal, "deposit_local_output", deposited_then_stopped),\
                mock.patch.object(cross_session._Request, "settle", recorded):
            answer = run.pool.submit(submit)
            self.dial(run)
            reverse = answer.result(timeout=30)
            self.assertEqual("stopped", run.owning.result(timeout=20).outcome)
        self.assertEqual(1, len(settled), "the request in hand was not settled by its owner on stop")
        owner_thread, status = settled[0]
        self.assertNotEqual(submitter[0], owner_thread, "the waiter settled its own request")
        self.assertIs(status, reverse, "the waiter answered from its fallback, not from the owner's settle")


class LocalChannelTests(TestCase):
    """R8.4's owner-only AF_UNIX request channel, beside the listener's owners."""

    def setUp(self):
        from tempfile import TemporaryDirectory
        from tests.temp_roots import REAL_TEMP_ROOT

        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.cross = Path(temp.name).resolve() / "cross"
        self.cross.mkdir(mode=0o700)
        self.cross.chmod(0o700)
        self.requests = []

        class Owners:
            def submit(owners, caller, record_id, sender, *, deadline):
                from floati.cross_session import ReceiptStatus

                self.requests.append((caller, record_id, sender))
                return ReceiptStatus("delivered_remote", record_id, "rcpt-" + "0" * 32)

        self.owners = Owners()

    def open(self):
        from floati.cross_channel import LocalChannel

        channel = LocalChannel(self.cross, self.owners)
        channel.open()
        self.addCleanup(channel.close)
        return channel

    def test_the_channel_is_owner_only_and_answers_a_request_from_this_user(self):
        from floati.cross_channel import request_local_send

        channel = self.open()
        info, parent = channel.path.lstat(), channel.path.parent.lstat()
        self.assertTrue(stat.S_ISSOCK(info.st_mode))
        self.assertEqual((0o600, 0o700), (stat.S_IMODE(info.st_mode), stat.S_IMODE(parent.st_mode)))
        status = request_local_send(self.cross, "send", lan._PAIR, "remote-outbound-x", "sender", monotonic() + 10)
        self.assertEqual(("delivered_remote", "remote-outbound-x"), (status.outcome, status.record_id))
        (caller, record, sender), = self.requests
        self.assertEqual((Capability("L", lan._PAIR, verb="send"), "remote-outbound-x", "sender"), (caller, record, sender))
        channel.close()
        self.assertFalse(os.path.lexists(channel.path))
        # Nothing it published outlives it; the channel key stays, made once for the root.
        self.assertEqual(["channel-token"], [path.name for path in self.cross.iterdir() if not path.is_dir()])

    def test_another_user_is_refused_before_a_single_byte_is_read(self):
        from floati import cross_channel
        from floati.cross_channel import request_local_send

        self.open()
        reads = []
        original = cross_channel._read_frame

        def spy(stream, deadline):
            # The server's accepted socket is named by the channel path; the client's is unnamed.
            reads.append(stream.getsockname())
            return original(stream, deadline)

        with mock.patch.object(cross_channel, "peer_uid", return_value=os.geteuid() + 1),\
                mock.patch.object(cross_channel, "_read_frame", spy):
            with self.assertRaises(ProtocolRefusal) as refused:
                request_local_send(self.cross, "send", lan._PAIR, "remote-outbound-x", "sender", monotonic() + 5)
        self.assertEqual("cross_stream_owner_invalid", refused.exception.code)
        self.assertEqual([], [name for name in reads if name], "the server read a byte from another user")
        self.assertEqual([], self.requests)

    def test_the_peer_credential_reader_answers_this_user(self):
        from floati.cross_channel import peer_uid

        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with left, right:
            self.assertEqual(os.geteuid(), peer_uid(left))

    def test_split_host_roots_refuse_at_start(self):
        from tempfile import TemporaryDirectory
        from floati.cross_address import _offer
        from floati.cross_channel import LocalChannel, request_local_send

        peer = SimpleNamespace(journal=SimpleNamespace(directory=self.cross))
        offer = _offer(peer, "send", lan._PAIR, until=monotonic() + 60, clock=monotonic, pause=sleep, repeat=False)
        listener = self.open()
        with TemporaryDirectory(dir=Path(os.environ["FLOATI_HOST_TEMP_ROOT"]).parent, prefix="fh-") as other:
            with mock.patch.dict(os.environ, {"FLOATI_HOST_TEMP_ROOT": other}):
                def start_endpoint():
                    endpoint = LocalChannel(self.cross, self.owners, name=f"endpoint-{os.getpid()}", pair_id=lan._PAIR)
                    endpoint.open()
                    self.addCleanup(endpoint.close)

                for start in (
                    lambda: offer("out", "sender"),  # the listener started after this offer's preflight
                    lambda: _offer(peer, "send", lan._PAIR, until=monotonic() + 5,
                                   clock=monotonic, pause=sleep, repeat=False),
                    lambda: request_local_send(self.cross, "send", lan._PAIR, "out", "sender", monotonic() + 5),
                    start_endpoint,
                ):
                    with self.subTest(start=start):
                        with self.assertRaises(ProtocolRefusal) as refused:
                            start()
                        self.assertEqual("host_temp_root_invalid", refused.exception.code)
                        self.assertIn("FLOATI_HOST_TEMP_ROOT", refused.exception.detail)
        self.assertTrue(listener.path.is_socket())
        self.assertEqual([], self.requests)

    def test_the_client_refuses_a_channel_its_published_owner_does_not_hold(self):
        from floati import cross_channel
        from floati.cross_channel import request_local_send

        self.open()
        with mock.patch.object(cross_channel, "peer_process", return_value=os.getpid() + 1):
            with self.assertRaises(ProtocolRefusal) as refused:
                request_local_send(self.cross, "send", lan._PAIR, "remote-outbound-x", "sender", monotonic() + 5)
        self.assertEqual("cross_stream_owner_invalid", refused.exception.code)
        self.assertEqual([], self.requests)

    def owner_refusal(self):
        """A second owner's refusal at open, for FLOATI-CROSS-OWNER-INVALID-ACTION-1."""
        from floati.cross_channel import LocalChannel

        with self.assertRaises(ProtocolRefusal) as refused:
            LocalChannel(self.cross, self.owners).open()
        self.assertEqual("cross_stream_owner_invalid", refused.exception.code)
        return refused.exception

    def test_each_owner_refusal_at_open_names_the_action_a_person_can_take(self):
        """FLOATI-CROSS-OWNER-INVALID-ACTION-1: never `kind: none` where a person reads the refusal.

        Pins the row each branch picks and the values it passes, never the words (M2-09): the sitting edits copy.
        """
        from floati.cross_channel import COPY
        from floati.quiet_window import NativeHost

        def row(name, **values):
            return (COPY[f"cross.channel.{name}.detail"].format(**values),
                    COPY[f"cross.channel.{name}.remedy"].format(**values))

        first = self.open()
        # A live owner: this process holds the channel, so a second listener here is refused, by its pid.
        held = self.owner_refusal()
        self.assertEqual(row("held", pid=os.getpid(), path=first.path), (held.detail, held.remedy))
        self.assertTrue(stat.S_ISSOCK(first.path.lstat().st_mode), "the refused owner took a live channel")
        # An owner record it cannot check: kept, and named with the condition that makes removing it safe.
        record = self.cross / "listen-channel"
        with mock.patch.object(NativeHost, "matches", side_effect=OSError("unauthenticated")):
            unknown = self.owner_refusal()
        self.assertEqual(row("owner_unknown", path=record), (unknown.detail, unknown.remedy))
        self.assertTrue(record.exists(), "the refused owner removed a record it could not check")
        first.close()
        # A foreign entry on the channel path: never removed, named, moved aside by the person.
        first.path.write_bytes(b"not a socket")
        occupied = self.owner_refusal()
        self.assertEqual(row("occupied", path=first.path), (occupied.detail, occupied.remedy))
        self.assertEqual(b"not a socket", first.path.read_bytes())
        first.path.unlink()
        # The owner's own identity unread: nothing bound.
        with mock.patch.object(NativeHost, "identity", return_value=None):
            identity = self.owner_refusal()
        self.assertEqual(row("identity"), (identity.detail, identity.remedy))
        self.assertFalse(os.path.lexists(first.path))
        for refusal in (held, unknown, occupied, identity):
            with self.subTest(detail=refusal.detail):
                self.assertIsInstance(refusal.remedy, str, "a person-read refusal fell back to kind: none")

    def test_a_clients_refusal_keeps_its_words_because_its_caller_dials(self):
        """The client-side refusal is the dial signal (`cross_address._offer`), not words a person reads."""
        from floati.cross_channel import request_local_send

        with self.assertRaises(ProtocolRefusal) as refused:
            request_local_send(self.cross, "send", lan._PAIR, "remote-outbound-x", "sender", monotonic() + 5)
        self.assertEqual(("cross_stream_owner_invalid", "The listener's local request channel is unavailable."),
                         (refused.exception.code, refused.exception.detail))

    def test_a_malformed_request_reaches_no_owner(self):
        from floati.cross_channel import request_local_send

        self.open()
        for verb, pair in (("prune", lan._PAIR), ("send", "not-a-pair")):
            with self.subTest(verb=verb, pair=pair):
                with self.assertRaises(ProtocolRefusal):
                    request_local_send(self.cross, verb, pair, "remote-outbound-x", "sender", monotonic() + 5)
        self.assertEqual([], self.requests)

    # FLOATI-CROSS-KEY-REPLACE-STRANDS-LISTENER-1: a running owner checks its channel's name every second; one
    # accept tick (0.2 s) and the move itself ride on that, so "try again" answers well inside two seconds.
    _FOLLOW_BOUND = 2.0

    def _until_answered(self):
        """Try again, as a person would, until the listener answers: (seconds, status, refusal codes seen)."""
        from floati.cross_channel import request_local_send

        started, refusals = monotonic(), set()
        while monotonic() - started < self._FOLLOW_BOUND + 3:
            try:
                status = request_local_send(self.cross, "send", lan._PAIR, "remote-outbound-x", "sender",
                                            monotonic() + 5)
            except ProtocolRefusal as refused:
                refusals.add(refused.code)
                sleep(0.05)
                continue
            return monotonic() - started, status, refusals
        self.fail(f"try again never reached the running listener without a restart: {sorted(refusals)}")

    def _assert_followed(self, channel, stranded, named=None):
        from floati.cross_channel import channel_directory

        elapsed, status, refusals = self._until_answered()
        if named is None:
            named = channel_directory(self.cross)
            self.assertIsNotNone(named, "nothing made the key the remove words promise")
            self.assertNotEqual(stranded.parent, named)
        self.assertEqual(("delivered_remote", "remote-outbound-x"), (status.outcome, status.record_id))
        self.assertLessEqual(elapsed, self._FOLLOW_BOUND, f"the listener followed its key after {elapsed:.2f} s")
        self.assertLessEqual(refusals, {"cross_stream_owner_invalid"}, "a retry inside the interval refused untyped")
        self.assertEqual(named / "listen.sock", channel.path)
        self.assertTrue(stat.S_ISSOCK(channel.path.lstat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE(channel.path.lstat().st_mode))
        self.assertFalse(os.path.lexists(stranded), "the socket under the old name stayed bound")
        channel.close()
        self.assertFalse(os.path.lexists(channel.path))
        self.assertEqual(["channel-token"], [path.name for path in self.cross.iterdir() if not path.is_dir()],
                         "the moved channel's record outlived it")
        return elapsed

    @mock.patch("floati.cross_channel._FOLLOW_SECONDS", 3600.0)
    def test_follow_retries_removing_its_own_record(self):
        from floati.cross_channel import _candidates, _owner_refusal

        channel = self.open()
        old = channel.path
        (self.cross / "channel-token").unlink()
        with mock.patch.object(channel, "_remove", side_effect=OSError("interrupted cleanup")):
            channel._follow()
        self.assertIsNone(channel._socket)
        self.assertEqual(channel._record, (self.cross / channel.record).read_bytes())
        with mock.patch("floati.cross_channel._owner_refusal", wraps=_owner_refusal) as refused:
            channel._follow()
            refused.assert_not_called()
        self.assertFalse(old.exists())
        self.assertNotEqual(old, channel.path)
        self.assertEqual([str(channel.path)], [row["path"] for row in _candidates(self.cross, lan._PAIR)])

    def test_a_listener_follows_a_new_key_another_owner_made_after_the_remove_words(self):
        """Record §405 R3: removed as told, a new key made by another owner, and every retry refused until a restart."""
        from floati.cross_channel import channel_directory

        channel = self.open()
        stranded = channel.path
        (self.cross / "channel-token").unlink()  # cross.channel.key_unreadable.remedy, followed
        named = channel_directory(self.cross, create=True)  # an SSH endpoint or a pairing window, first to need one
        self.assertNotEqual(stranded.parent, named)
        self._assert_followed(channel, stranded, named)

    def test_a_listener_makes_the_new_key_itself_when_nobody_else_needs_one_first(self):
        channel = self.open()
        stranded = channel.path
        (self.cross / "channel-token").unlink()  # removed as told; then only "try again"
        self._assert_followed(channel, stranded)

    def test_a_listener_never_replaces_a_key_it_cannot_read_and_stays_where_it_is(self):
        """Round 3 (a): the key's own faults are the person's to see, in its own words; the listener moves nothing."""
        from floati.cross_channel import channel_directory

        channel = self.open()
        bound = channel.path
        key = self.cross / "channel-token"
        valid = key.read_bytes()
        for name, spoil, restore in (
                ("not a key", lambda: key.write_text("not a key"), lambda: key.write_bytes(valid)),
                ("only its mode", lambda: key.chmod(0o644), lambda: key.chmod(0o600))):
            with self.subTest(name):
                spoil()
                before = key.read_bytes(), key.stat().st_ino, stat.S_IMODE(key.stat().st_mode)
                sleep(self._FOLLOW_BOUND)
                self.assertEqual(before, (key.read_bytes(), key.stat().st_ino, stat.S_IMODE(key.stat().st_mode)),
                                 "the listener replaced or repaired a key it could not read")
                self.assertEqual(bound, channel.path)
                self.assertTrue(stat.S_ISSOCK(bound.lstat().st_mode), "the listener left its channel")
                with self.assertRaises(ProtocolRefusal):
                    channel_directory(self.cross)
                restore()
                self.assertEqual(bound.parent, channel_directory(self.cross))
        self.assertEqual("delivered_remote", self._until_answered()[1].outcome)

    def _disable_checks(self):
        """`cross disable`'s teardown checks with only the local channels left to measure."""
        from floati import cross_installed
        from floati.cross_keystore import ReadOutcome

        inventory = object.__new__(cross_installed.InstalledInventory)
        inventory.cross, inventory.unit_directories = self.cross, ()
        inventory.store = SimpleNamespace(observe=lambda item: SimpleNamespace(outcome=ReadOutcome.CONFIRMED_ABSENT))
        inventory._endpoints = (b"config", ())
        with mock.patch.object(cross_installed.InstalledInventory, "_config", lambda inventory, start: b"config"),\
                mock.patch.object(cross_installed, "tcp_listeners_absent", return_value=True),\
                mock.patch.object(cross_installed, "token_unit_absent", return_value=None):
            return inventory.checks({"token": "t"})["no_listener"]

    def test_disable_measures_a_live_ssh_endpoint_from_its_own_record_under_an_older_name_or_the_current_one(self):
        """An SSH endpoint's channel (`endpoint-<pid>`) keeps disable pending while its owner lives, by its record."""
        from floati import cross_channel
        from floati.cross_channel import LocalChannel, channel_directory

        still = mock.patch.object(cross_channel, "_FOLLOW_SECONDS", 3600.0)
        still.start()
        self.addCleanup(still.stop)
        endpoint = LocalChannel(self.cross, self.owners, name=f"endpoint-{os.getpid()}", pair_id=lan._PAIR)
        endpoint.open()
        self.addCleanup(endpoint.close)
        self.assertEqual([f"endpoint-{os.getpid()}-channel"], cross_channel.channels_live(self.cross))
        self.assertFalse(self._disable_checks(), "a live endpoint at the key's own name passed")
        (self.cross / "channel-token").unlink()
        named = channel_directory(self.cross, create=True)
        self.assertNotEqual(endpoint.path.parent, named)
        self.assertEqual([], cross_channel.channels_present(self.cross), "the fixture left an entry at the new name")
        self.assertTrue(stat.S_ISSOCK(endpoint.path.lstat().st_mode), "the fixture did not strand the endpoint")
        self.assertFalse(self._disable_checks(), "a live endpoint under an older name passed disable's check")
        endpoint.close()
        self.assertTrue(self._disable_checks(), "a closed endpoint still blocks disable")

    def _plant_record(self, payload):
        from floati.cross_installed import _create, _directory

        with _directory(self.cross) as fd:
            _create(fd, "listen-channel", payload)

    def test_disable_measures_a_stranded_listener_from_its_own_record_never_from_the_key(self):
        """FLOATI-CROSS-DISABLE-STRANDED-LISTENER-1: a listener under an old name is live, whatever the key names now."""
        from floati import cross_channel
        from floati.cross_channel import channel_directory

        # A listener that has not followed: one started before the follow existed, or one inside its interval.
        still = mock.patch.object(cross_channel, "_FOLLOW_SECONDS", 3600.0, create=True)
        still.start()
        self.addCleanup(still.stop)
        self.assertTrue(self._disable_checks(), "nothing is listening yet")
        channel = self.open()
        self.assertFalse(self._disable_checks(), "a listener at the key's own name passed")
        (self.cross / "channel-token").unlink()
        named = channel_directory(self.cross, create=True)
        self.assertNotEqual(channel.path.parent, named)
        self.assertTrue(stat.S_ISSOCK(channel.path.lstat().st_mode), "the fixture did not strand the listener")
        self.assertFalse(self._disable_checks(), "a stranded listener passed disable's no-listener check")
        channel.close()
        self.assertTrue(self._disable_checks(), "a closed listener still blocks disable")
        # A record nobody can read is never taken for a dead owner.
        self._plant_record(b"not a record\n")
        self.assertFalse(self._disable_checks(), "an unreadable channel record passed as no listener")
        # A record whose process is gone is a dead owner's: it does not block.
        import subprocess
        from floati.framing import encode_frame
        from floati.quiet_window import NativeHost

        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        os.unlink(self.cross / "listen-channel")
        self._plant_record(encode_frame({"schema_version": 1, "path": str(named / "listen.sock"), "pid": gone.pid,
                                         "start_token": NativeHost().identity(os.getpid())}))
        self.assertTrue(self._disable_checks(), "a dead owner's record blocked disable")


class SshEndpointOwnerTests(TestCase):
    """The SSH route: T's live stream on S is held by S's `cross endpoint --stdio` child, which owns it as well.

    S holds no dial grant to T on this route, so S's reply can travel only as an R8.4 reverse send on
    T's stream. The forked child runs the installed endpoint's `serve_ingress`, below TLS.
    """

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = peers.InstalledPeerClearTests.setUp
    _roots = peers.InstalledPeerClearTests._roots
    _peer = peers.InstalledPeerClearTests._peer

    def rows(self, backend, kind):
        return [row for row in self._peer(backend).journal.read_committed(require_settled=True).records
                if row["kind"] == kind]

    def test_a_reply_from_the_showing_machine_rides_the_askers_ssh_stream(self):
        from floati.cross_channel import request_local_send

        receiver, sender, pair = self._roots(allow=("local",))
        # The product's cross directory is private; under a group umask the fixture's would not be.
        receiver.directory.chmod(0o700)
        endpoints = peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        ask = {"verb": "ask", "envelope_fields": {
            "v": 5, "kind": "ask_question", "message_class": "normal", "pair_id": pair, "direction": "T-to-S",
            "sender_node": "local", "recipient_node": "local", "reply_to": None, "repo": None, "sha": None,
            "doc": None, "note": "What is the current result?"}}
        def reply_from_s():
            """S's own command, as a person runs it on the showing machine while T's ask holds its stream."""
            deadline = monotonic() + 20
            while not self.rows(receiver, "remote_receipt_confirmed"):
                if monotonic() > deadline:
                    raise AssertionError("the ask never reached the showing machine")
                sleep(0.05)
            question, = self.rows(receiver, "remote_inbound")
            reply = {"verb": "send", "envelope_fields": dict(
                ask["envelope_fields"], kind="ask_answer", direction="S-to-T", reply_to=question["envelope_id"],
                note="It is green.")}
            allocation = self._peer(receiver).journal.allocate_outbound(
                Capability("L", pair, verb="send"), "reply", reply, peers._STAMP)
            if allocation.status != "committed":
                raise AssertionError(allocation)
            # It reaches the endpoint process that holds T's stream, through that process's channel.
            return question, request_local_send(receiver.directory, "send", pair, allocation.record_id, "local",
                                                monotonic() + 15)

        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown, wait=True)
        replying = pool.submit(reply_from_s)
        # T asks from the main thread, as the installed command does, so its forked endpoint is a clean child.
        asked = self._peer(sender, ssh_runtime=endpoints).send(
            Capability("L", pair, verb="ask"), "question", ask, deadline=monotonic() + 30, timestamp=peers._STAMP,
            hold_for_answer=monotonic() + 8)
        question, status = replying.result(timeout=30)
        self.assertEqual("delivered_remote", status.outcome, status)
        self.assertEqual("delivered_remote", asked.outcome, asked)
        answer, = self.rows(sender, "remote_inbound")
        self.assertEqual(question["envelope_id"], answer["envelope"]["reply_to"])
        served, = endpoints.collect()
        self.assertEqual("closed", getattr(served, "outcome", served), "the reply did not ride the asker's one stream")
        self.assertEqual([], [name for name in os.listdir(receiver.directory) if name.endswith("-channel")])


class EndpointChannelTests(TestCase):
    """FLOATI-CROSS-SOCKET-PATH-1: an SSH endpoint serves its stream only with its channel, or refuses typed.

    A stream served without its channel holds the asker's ask, while a reply from the showing machine finds no owner
    and falls to the no-route row: nothing is said on either machine. The endpoint runs the installed `serve_ingress`.
    """

    _LIMIT = {"darwin": 103, "linux": 107}.get(sys.platform, 103)  # sockaddr_un.sun_path less its NUL

    def _cross(self, depth):
        """A private, canonical cross directory whose own path is `depth` bytes long."""
        from tempfile import TemporaryDirectory
        from tests.temp_roots import REAL_TEMP_ROOT

        case = TemporaryDirectory(prefix="", dir=REAL_TEMP_ROOT)
        self.addCleanup(case.cleanup)
        cross = Path(case.name).resolve(strict=True)
        remaining = depth - len(os.fsencode(str(cross / "cross")))  # bytes the intermediate directories must add
        self.assertGreater(remaining, 1)
        while remaining:
            size = min(remaining - 1, 200)  # one name holds at most 255 bytes; never leave a lone separator
            if remaining - (size + 1) == 1:
                size -= 1
            cross /= "d" * size
            remaining -= size + 1
        cross /= "cross"
        cross.mkdir(mode=0o700, parents=True)
        self.assertEqual(depth, len(os.fsencode(str(cross))))
        return cross

    def _serve(self, cross):
        from floati.cross_peer import InstalledPeer
        from floati.framing import encode_frame

        peer = InstalledPeer.__new__(InstalledPeer)
        peer.journal = SimpleNamespace(directory=cross)
        self.closed = []
        session = SimpleNamespace(opened=SimpleNamespace(record_frame=encode_frame({"pair_id": "a" * 32})),
                                  close=lambda: self.closed.append(True))
        served = []

        def own_stream(stream_session, owners, *rest):
            from floati.cross_channel import channel_path

            name = f"endpoint-{os.getpid()}"
            served.append((sorted(entry for entry in os.listdir(cross) if entry.endswith("-channel")),
                           channel_path(cross, name).is_socket()))
            return "served"

        with mock.patch("floati.cross_session.own_stream", own_stream):
            try:
                return peer.serve_ingress(session), served
            except ProtocolRefusal as refusal:
                return refusal, served

    def _too_deep_beside_the_root(self):
        """A root one byte past what a socket beside it (`<cross>/pair-windows/endpoint-<pid>.sock`) could bind."""
        return self._cross(self._LIMIT + 1 - len(os.fsencode(f"/pair-windows/endpoint-{os.getpid()}.sock")))

    def test_a_root_too_deep_for_a_socket_beside_it_serves_with_its_channel_published(self):
        from floati.cross_channel import channel_path

        cross = self._too_deep_beside_the_root()
        outcome, served = self._serve(cross)
        self.assertEqual("served", outcome, outcome)
        self.assertEqual([([f"endpoint-{os.getpid()}-channel"], True)], served)
        # The socket lives in the root's short channel directory, inside sockaddr_un at the longest admitted name.
        longest = channel_path(cross, "endpoint-9999999999")
        self.assertLessEqual(len(os.fsencode(str(longest))), self._LIMIT)
        self.assertNotIn(str(cross), str(longest))
        self.assertEqual([], [entry for entry in os.listdir(cross) if entry.endswith("-channel")], "the record outlived it")

    def test_an_endpoint_whose_channel_directory_is_occupied_refuses_typed_and_serves_nothing(self):
        from floati.cross_channel import channel_directory

        cross = self._too_deep_beside_the_root()
        occupied = channel_directory(cross, create=True)
        occupied.write_bytes(b"")  # not a directory: whatever is there, the channel cannot live in it
        self.addCleanup(occupied.unlink)
        outcome, served = self._serve(cross)
        self.assertIsInstance(outcome, ProtocolRefusal, f"served {served!r} without its channel")
        self.assertEqual(("cross_channel_unavailable",
                          f"Floati could not open the channel that carries replies on this machine, at "
                          f"{occupied / f'endpoint-{os.getpid()}.sock'}.",
                          f"Floati needs {occupied} to be a folder that only you can open. "
                          f"Move aside whatever is there, then try again."),
                         (outcome.code, outcome.detail, outcome.remedy))
        self.assertEqual([], served)

    def test_a_channel_directory_others_can_open_refuses_typed_and_serves_nothing(self):
        from floati.cross_channel import channel_directory

        cross = self._too_deep_beside_the_root()
        shared = channel_directory(cross, create=True)
        shared.mkdir(mode=0o700)
        shared.chmod(0o750)
        self.addCleanup(shared.rmdir)
        outcome, served = self._serve(cross)
        self.assertEqual("cross_channel_unavailable", getattr(outcome, "code", outcome))
        self.assertEqual([], served)

    def test_a_pairing_window_under_a_root_too_deep_beside_it_binds_in_the_short_directory(self):
        """The SSH pairing window is the same claim: a socket the root's depth must not decide."""
        from floati.cross_channel import channel_directory
        from floati.cross_pair_installed import window_directory

        name = "f" * 16  # a window is named by the first 16 characters of its opening token
        cross = self._cross(self._LIMIT + 1 - len(os.fsencode(f"/pair-windows/{name}")))
        path = window_directory(SimpleNamespace(tenant_home=cross.parent)) / name
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            self.addCleanup(path.unlink)
        self.assertEqual(channel_directory(cross), path.parent)
        self.assertLessEqual(len(os.fsencode(str(path))), self._LIMIT)

    def test_a_pairing_window_directory_others_can_open_refuses(self):
        from floati.cross_channel import channel_directory
        from floati.cross_pair_installed import window_directory

        cross = self._cross(60)
        shared = channel_directory(cross, create=True)
        shared.mkdir(mode=0o700)
        shared.chmod(0o750)
        self.addCleanup(shared.rmdir)
        with self.assertRaises(ProtocolRefusal) as refused:
            window_directory(SimpleNamespace(tenant_home=cross.parent))
        self.assertEqual("cross_endpoint_unproved", refused.exception.code)

    def test_a_squatter_on_the_path_derived_name_cannot_block_the_channel(self):
        """Ruling 2: a name another local user can compute is a name they can take first in the shared \x2ftmp."""
        from hashlib import sha256
        from floati.host_paths import capture_temporary_parent, host_temp_root_override

        cross = self._cross(60)
        parent = host_temp_root_override() or capture_temporary_parent()
        guess = parent / ("floati-cross-" + sha256(os.fsencode(str(cross))).hexdigest()[:16])
        guess.mkdir(mode=0o700)
        guess.chmod(0o755)  # what a squatter leaves: a directory that is not this user's private one
        self.addCleanup(guess.rmdir)
        outcome, served = self._serve(cross)
        self.assertEqual("served", outcome, f"the guessed name blocked the channel: {outcome!r}")
        self.assertEqual([([f"endpoint-{os.getpid()}-channel"], True)], served)

    def test_the_channel_name_comes_from_a_private_key_each_root_makes_once(self):
        import re
        from hashlib import sha256
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        self.assertIsNone(channel_directory(cross), "a client made the key, or named a directory without one")
        made = channel_directory(cross, create=True)
        key = cross / "channel-token"
        self.assertEqual(0o600, stat.S_IMODE(key.lstat().st_mode))
        self.assertRegex(key.read_text(), re.compile(r"[0-9a-f]{32}\Z"))
        self.assertEqual(made, channel_directory(cross))
        self.assertEqual(made, channel_directory(cross, create=True), "the key was made twice")
        self.assertNotIn(sha256(os.fsencode(str(cross))).hexdigest()[:16], made.name)
        other = self._cross(60)
        self.assertNotEqual(made, channel_directory(other, create=True))

    def test_an_unreadable_key_refuses_typed_and_never_falls_back_to_a_derived_name(self):
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        channel_directory(cross, create=True)
        key = cross / "channel-token"
        # Not only a wrong mode: those get the key's own words, which make a new key.
        for name, spoil in (("not a key", lambda: (key.chmod(0o600), key.write_text("not a key"))),
                            ("not a key, and readable by others", lambda: key.chmod(0o644)),
                            ("two links", lambda: (key.chmod(0o600), key.write_text("ab" * 16),
                                                   os.link(key, cross / "second-link")))):
            with self.subTest(name):
                spoil()
                outcome, served = self._serve(cross)
                self.assertEqual(("cross_channel_unavailable",
                                  f"Floati could not read the key that names this machine's reply channel, at {key}.",
                                  f"Remove {key} and try again. Floati makes a new key when it next needs one."),
                                 (getattr(outcome, "code", outcome), getattr(outcome, "detail", None),
                                  getattr(outcome, "remedy", None)))
                self.assertEqual([], served)
                with self.assertRaises(ProtocolRefusal):
                    channel_directory(cross)

    def test_a_valid_key_whose_only_fault_is_its_mode_is_told_to_chmod_and_never_replaced(self):
        """Round 3 (a): a chmod -R or a restore. Removing the key would strand a running listener; chmod strands nothing."""
        import shlex
        from floati.cross_channel import COPY, channel_directory

        cross = self._cross(60)
        named = channel_directory(cross, create=True)
        key = cross / "channel-token"
        before, inode = key.read_bytes(), key.stat().st_ino
        for mode in (0o644, 0o640, 0o400):
            with self.subTest(mode=oct(mode)):
                key.chmod(mode)
                outcome, served = self._serve(cross)
                # The key-mode row, with the shell-quoted path it must pass (M2-09: the row, never its words).
                self.assertEqual(("cross_channel_unavailable",
                                  COPY["cross.channel.key_unreadable.detail"].format(path=key),
                                  COPY["cross.channel.key_mode.remedy"].format(path=shlex.quote(str(key)))),
                                 (getattr(outcome, "code", outcome), getattr(outcome, "detail", None),
                                  getattr(outcome, "remedy", None)))
                self.assertEqual([], served)
                self.assertEqual((before, inode), (key.read_bytes(), key.stat().st_ino), "the key was replaced")
        key.chmod(0o600)
        self.assertEqual(named, channel_directory(cross), "after chmod 600 the same name returns")

    def test_a_refused_channel_closes_the_session_it_was_handed(self):
        """Ruling 3: serve_ingress owns the session; refusing before own_stream must not leave it open."""
        cross = self._cross(60)
        with mock.patch.object(socket.socket, "bind", side_effect=OSError("forced")):
            outcome, served = self._serve(cross)
        self.assertEqual("cross_channel_unavailable", getattr(outcome, "code", outcome))
        self.assertEqual([], served)
        self.assertEqual([True], self.closed, "the session was left open")

    def _refused_before_any_bind(self, cross):
        """Serve, recording every bind: (outcome, served, binds)."""
        binds, bind = [], socket.socket.bind

        def recorded(sock, address):
            binds.append(address)
            return bind(sock, address)

        with mock.patch.object(socket.socket, "bind", recorded):
            outcome, served = self._serve(cross)
        return outcome, served, binds

    def test_a_bind_that_fails_refuses_typed_and_serves_nothing(self):
        """Review P1b: the bind's own failure is the typed refusal, not a raw OSError out of the endpoint."""
        cross = self._cross(60)
        with mock.patch.object(socket.socket, "bind", side_effect=OSError("forced bind failure")):
            outcome, served = self._serve(cross)
        self.assertIsInstance(outcome, ProtocolRefusal)
        self.assertEqual("cross_channel_unavailable", outcome.code)
        self.assertEqual([], served)

    def _foreign(self, *paths):
        """Make each of `paths` look owned by another uid to lstat, as a squatter's would; nothing else changes."""
        real, foreign = Path.lstat, {Path(path) for path in paths}

        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if Path(path) not in foreign:
                return info
            fields = list(info[:10])
            fields[4] = os.geteuid() + 1
            return os.stat_result(fields)

        patcher = mock.patch.object(Path, "lstat", lstat)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _rotations(self):
        from floati import cross_channel

        return mock.patch.object(cross_channel, "_rotate", wraps=cross_channel._rotate)

    def test_another_users_directory_at_the_derived_name_rotates_the_key_once_and_serves(self):
        """R2 (i): in sticky \x2ftmp nobody can move another user's directory, so a new key, a new name, is the way out."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        squatted = channel_directory(cross, create=True)
        key = cross / "channel-token"
        before = key.read_bytes()
        squatted.mkdir(mode=0o700)
        self.addCleanup(squatted.rmdir)
        self._foreign(squatted)
        with self._rotations() as rotate:
            outcome, served = self._serve(cross)
        self.assertEqual("served", outcome, outcome)
        self.assertEqual([([f"endpoint-{os.getpid()}-channel"], True)], served)
        self.assertEqual(1, rotate.call_count)
        self.assertNotEqual(before, key.read_bytes(), "the key did not rotate")
        self.assertNotEqual(squatted, channel_directory(cross))

    def test_a_key_another_owner_rotated_first_is_not_rotated_again(self):
        """R2 (ii): two owners that find one squat rotate once: the swap compares the key the name came from."""
        from floati import cross_channel
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        squatted = channel_directory(cross, create=True)
        key = cross / "channel-token"
        theirs = b"0123456789abcdef" * 2
        squatted.mkdir(mode=0o700)
        self.addCleanup(squatted.rmdir)
        self._foreign(squatted)
        rotate = cross_channel._rotate

        def another_owner_first(*args):
            key.write_bytes(theirs)  # between this owner's detection and its rotation
            return rotate(*args)

        with mock.patch.object(cross_channel, "_rotate", another_owner_first):
            outcome, served = self._serve(cross)
        self.assertEqual("served", outcome, outcome)
        self.assertEqual(theirs, key.read_bytes(), "the key was rotated a second time")

    def _squatted_by_another_user(self):
        """A cross directory whose derived channel directory another uid holds: (cross, squatted, key, key bytes)."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        squatted = channel_directory(cross, create=True)
        key = cross / "channel-token"
        squatted.mkdir(mode=0o700)
        self.addCleanup(squatted.rmdir)
        self._foreign(squatted)
        return cross, squatted, key, key.read_bytes()

    def _typed_at(self, outcome, served, directory):
        self.assertEqual(("cross_channel_unavailable",
                          f"Floati could not open the channel that carries replies on this machine, at {directory}.",
                          f"Floati needs {directory} to be a folder that only you can open. "
                          "Move aside whatever is there, then try again."),
                         (getattr(outcome, "code", outcome), getattr(outcome, "detail", None),
                          getattr(outcome, "remedy", None)))
        self.assertEqual([], served)

    def test_a_rotation_whose_new_key_cannot_be_written_refuses_typed(self):
        """Round 3 (d), the rotation's write path (forced EDQUOT staging the new key): typed, the key unchanged."""
        import errno
        from floati import cross_installed

        cross, squatted, key, before = self._squatted_by_another_user()
        create = cross_installed._create

        def quota(fd, name, payload):
            if name.endswith(".new"):
                raise OSError(errno.EDQUOT, "forced: quota exceeded")
            return create(fd, name, payload)

        with mock.patch.object(cross_installed, "_create", quota):
            outcome, served = self._serve(cross)
        self._typed_at(outcome, served, squatted)
        self.assertEqual(before, key.read_bytes())

    def test_a_rotation_whose_rename_fails_refuses_typed(self):
        """Round 3 (d), the rotation's rename (forced ENOSPC): typed, the key unchanged."""
        import errno

        cross, squatted, key, before = self._squatted_by_another_user()
        with mock.patch("os.rename", side_effect=OSError(errno.ENOSPC, "forced: no space")):
            outcome, served = self._serve(cross)
        self._typed_at(outcome, served, squatted)
        self.assertEqual(before, key.read_bytes())
        staged = cross / "channel-token.new"
        if staged.exists():
            staged.unlink()

    def test_a_derived_entry_that_cannot_be_examined_refuses_typed_at_the_owner_and_at_enable(self):
        """Round 3 (d), _foreign's lstat (forced EACCES): typed at an owner and at `cross enable`'s preflight."""
        import errno
        from floati.cross_channel import channel_directory, require_channel_directory

        cross = self._cross(60)
        hidden = channel_directory(cross, create=True)
        real = Path.lstat

        def lstat(path, *args, **kwargs):
            if Path(path) == hidden:
                raise PermissionError(errno.EACCES, "forced: permission denied", str(path))
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "lstat", lstat):
            outcome, served = self._serve(cross)
            try:
                require_channel_directory(cross)
                enabled = "passed"
            except ProtocolRefusal as refusal:
                enabled = refusal.code
            except OSError as exc:
                enabled = f"raw {type(exc).__name__}"
        self._typed_at(outcome, served, hidden)
        self.assertEqual("cross_channel_unavailable", enabled)
        if hidden.is_dir():
            hidden.rmdir()

    def test_a_hard_link_of_our_own_file_at_the_derived_name_rotates_the_key_once_and_serves(self):
        """Round 3 (e): macOS has no protected_hardlinks, so another user can link a file we own into \x2ftmp at the
        derived name. Ours, not a directory, more than one link: only a hard link makes that shape there."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        named = channel_directory(cross, create=True)
        key = cross / "channel-token"
        before = key.read_bytes()
        ours = named.parent / (named.name + "-ours")  # a file we own, on the same filesystem
        ours.write_bytes(b"")
        self.addCleanup(ours.unlink)
        os.link(ours, named)
        self.addCleanup(named.unlink)
        with self._rotations() as rotate:
            outcome, served = self._serve(cross)
        self.assertEqual("served", outcome, outcome)
        self.assertEqual([([f"endpoint-{os.getpid()}-channel"], True)], served)
        self.assertEqual(1, rotate.call_count)
        self.assertNotEqual(before, key.read_bytes(), "the key did not rotate")
        self.assertNotEqual(named, channel_directory(cross))

    def test_our_own_directory_others_can_open_is_not_rotated_and_keeps_the_move_aside_words(self):
        """R2 (iii): ours but wrong: a process of ours may use it, and the user can move their own."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        ours = channel_directory(cross, create=True)
        key = cross / "channel-token"
        before = key.read_bytes()
        ours.mkdir(mode=0o700)
        ours.chmod(0o755)
        self.addCleanup(ours.rmdir)
        outcome, served, binds = self._refused_before_any_bind(cross)
        self.assertEqual(("cross_channel_unavailable",
                          f"Floati needs {ours} to be a folder that only you can open. "
                          "Move aside whatever is there, then try again."),
                         (getattr(outcome, "code", outcome), getattr(outcome, "remedy", None)))
        self.assertEqual(([], []), (served, binds))
        self.assertEqual(before, key.read_bytes(), "our own directory rotated the key")

    def test_a_rotated_name_that_is_foreign_too_refuses_after_one_rotation(self):
        """R2: one rotation, then the existing words; never a loop. Every directory looks foreign here."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        theirs = channel_directory(cross, create=True)
        theirs.mkdir(mode=0o700)
        self.addCleanup(theirs.rmdir)
        with self._rotations() as rotate, mock.patch("os.geteuid", return_value=os.geteuid() + 1):
            outcome, served, binds = self._refused_before_any_bind(cross)
        self.addCleanup(lambda: channel_directory(cross).rmdir())
        self.assertEqual("cross_channel_unavailable", getattr(outcome, "code", outcome))
        self.assertEqual(([], []), (served, binds))
        self.assertEqual(1, rotate.call_count)

    def test_a_cross_directory_others_can_write_refuses_with_its_own_words_not_the_keys(self):
        """R1: the key words are only for the key; the cross directory's own refusal passes unchanged."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        channel_directory(cross, create=True)
        cross.chmod(0o770)
        self.addCleanup(cross.chmod, 0o700)
        outcome, served = self._serve(cross)
        self.assertEqual(("cross_enable_inventory_unproved", "The installed cross-machine inventory is unproved."),
                         (getattr(outcome, "code", outcome), getattr(outcome, "detail", None)))
        self.assertEqual([], served)
        self.assertEqual([True], self.closed)

    def test_an_owner_with_no_cross_directory_is_not_told_to_remove_a_key(self):
        """R1: a missing cross directory passes unchanged; there is no key file to remove."""
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        cross.rmdir()
        with self.assertRaises(FileNotFoundError):
            channel_directory(cross, create=True)
        self.assertIsNone(channel_directory(cross))

    def test_a_symlink_in_the_directorys_place_refuses_typed_and_serves_nothing(self):
        """Review P4a: a link to a private directory of this user is still not the directory; lstat, never stat."""
        from tempfile import TemporaryDirectory
        from floati.cross_channel import channel_directory
        from tests.temp_roots import REAL_TEMP_ROOT

        cross = self._cross(60)
        elsewhere = TemporaryDirectory(prefix="", dir=REAL_TEMP_ROOT)
        self.addCleanup(elsewhere.cleanup)
        Path(elsewhere.name).chmod(0o700)
        link = channel_directory(cross, create=True)
        link.symlink_to(elsewhere.name, target_is_directory=True)
        self.addCleanup(link.unlink)
        outcome, served, binds = self._refused_before_any_bind(cross)
        self.assertEqual("cross_channel_unavailable", getattr(outcome, "code", outcome))
        self.assertEqual(([], []), (served, binds))
        self.assertEqual([], os.listdir(elsewhere.name), "a socket was bound through the link")

    def test_an_owner_only_file_in_the_directorys_place_refuses_before_any_bind(self):
        """Review P4b: a 0600 file of this user passes the owner and mode checks; only "is a directory" refuses it.

        The bind would fail too, so the test asks that nothing was bound at all: the check, not the bind, refused.
        """
        from floati.cross_channel import channel_directory

        cross = self._cross(60)
        occupied = channel_directory(cross, create=True)
        occupied.write_bytes(b"")
        occupied.chmod(0o600)
        self.addCleanup(occupied.unlink)
        outcome, served, binds = self._refused_before_any_bind(cross)
        self.assertEqual("cross_channel_unavailable", getattr(outcome, "code", outcome))
        self.assertEqual(([], []), (served, binds))

    def test_every_owner_and_client_of_one_root_derive_one_directory_and_two_roots_two(self):
        from floati.cross_channel import channel_directory, channel_path

        first, second = self._cross(60), self._cross(60)
        made = channel_directory(first, create=True)
        self.assertIsNotNone(made)
        self.assertEqual(made, channel_directory(Path(str(first))))
        self.assertNotEqual(made, channel_directory(second, create=True))
        self.assertEqual(channel_directory(first), channel_path(first).parent)
        self.assertEqual(channel_directory(first), channel_path(first, "endpoint-1").parent)

    def test_a_host_temp_root_too_long_for_the_socket_refuses_before_anything_binds(self):
        from tempfile import TemporaryDirectory
        from floati.cross_channel import channel_path

        cross = self._cross(60)
        with TemporaryDirectory(prefix="", dir=os.environ["FLOATI_HOST_TEMP_ROOT"]) as case:
            longer = Path(case) / ("h" * 80)
            longer.mkdir(mode=0o700)
            with mock.patch.dict(os.environ, {"FLOATI_HOST_TEMP_ROOT": str(longer)}):
                with self.assertRaises(ProtocolRefusal) as refused:
                    channel_path(cross)
                outcome, served = self._serve(cross)
        self.assertEqual("host_temp_root_invalid", refused.exception.code)
        self.assertEqual("host_temp_root_invalid", getattr(outcome, "code", outcome))
        self.assertEqual([], served)


class _AskerClock:
    """The asker's clock: real time plus what its own pauses skipped, so 90 s pass in a few real seconds.

    Every session, hold and hand-off still runs on real time; only the asker's idle waiting is skipped.
    """

    def __init__(self):
        self.skipped, self.lock = 0.0, threading.Lock()
        self.answer_due = None
        self.recorded = threading.Event()

    def __call__(self):
        with self.lock:
            return monotonic() + self.skipped

    def pause(self, seconds):
        with self.lock:
            # Only skip idle time. Once the answer is due, let its writer
            # run on the same real clock until it has allocated the answer.
            # Real time still counts toward the product deadline.
            if self.answer_due is None or self.recorded.is_set() or monotonic() + self.skipped < self.answer_due:
                self.skipped += seconds
        sleep(0.002)  # yield, so the answering side's thread runs


class AskRoundTripWiringTests(TestCase):
    """NET-CROSS-1f end to end, below TLS: a dial-out-only asker gets an answer 90 s after it asked.

    T asks S over the SSH route. S holds no dial grant back to T (an SSH relay grant), so S's answer can
    travel only on a stream T opened. T's ask holds its session (a), then re-dials with backoff until its
    answer or its deadline (c, section 3.6.1 l.3876). S's answering command offers its allocated answer to
    the owner of a live stream from the pair (b) and keeps offering until its own deadline (d). Every
    session is the real installed composition, with one forked S endpoint per connection.
    """

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = peers.InstalledPeerClearTests.setUp
    _roots = peers.InstalledPeerClearTests._roots
    _peer = peers.InstalledPeerClearTests._peer
    rows = SshEndpointOwnerTests.rows

    def _label(self, backend, pair):
        from floati.cross_reserve import project

        records = self._peer(backend).journal.read_committed(require_settled=True).records
        return project(records).active_pairs[pair]["label"]

    def test_a_dial_out_only_asker_gets_a_90_second_late_answer(self):
        from floati import cross_address as address
        from floati.cross_inbox import drain
        from tests.test_cross_address import _Registry

        receiver, sender, pair = self._roots(allow=("local",))
        receiver.directory.chmod(0o700)
        # The fixture backends carry no Floati root: the commands read only its path (for their copy), and the
        # fixture has no node registry, so the inbound-hold policy read is stubbed as RemoteHoldTests does.
        s_root, t_root = (SimpleNamespace(path=backend.directory.parent, tenant_home=backend.directory.parent)
                          for backend in (receiver, sender))
        patcher = mock.patch("floati.inbound_hold.withhold_unapproved", lambda root, node, messages: list(messages))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Shorter real holds and offer pauses keep each re-dial quick; the backoff and every bound are the product's.
        for name, value in (("_HOLD_SECONDS", 0.3), ("_OFFER_PAUSE", 0.05)):
            patcher = mock.patch.object(address, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        clock, endpoints = _AskerClock(), peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        asker = self._peer(sender, ssh_runtime=endpoints)
        started = clock()

        clock.answer_due = started + 90
        real_offer = address._offer

        def offer_after_record(peer, verb, *args, **kwargs):
            offer = real_offer(peer, verb, *args, **kwargs)
            if verb != "send":
                return offer

            def recorded(record_id, sender):
                clock.recorded.set()
                return offer(record_id, sender)

            return recorded

        def answer_from_s():
            """S's person answers once 90 s of the asker's time have passed, while T is not connected."""
            until = monotonic() + 60
            while clock() - started < 90:
                if monotonic() > until:
                    raise AssertionError("the asker's clock never reached 90 s")
                sleep(0.01)
            question, = self.rows(receiver, "remote_inbound")
            answering = self._peer(receiver)
            drain(answering.journal, "local", "sess-a", root=s_root)
            args = SimpleNamespace(recipient=f"peer:{self._label(receiver, pair)}/local",
                                   reply_to=question["local_message_id"], sender="local", disposition="answer",
                                   note="It is green.", reason=None, repo=None, sha=None, doc=None,
                                   idempotency_key="reply-1", session="sess-a")
            with mock.patch.object(address, "_offer", offer_after_record):
                return question, address.reply(args, s_root, open_peer=lambda root: answering,
                                               registry=_Registry(), deadline_seconds=30)

        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown, wait=True)
        replying = pool.submit(answer_from_s)
        # T asks from the main thread, as the installed command does, so each forked endpoint is a clean child.
        args = SimpleNamespace(recipient=f"peer:{self._label(sender, pair)}/local", idempotency_key="question",
                               sender="local", repo=None, sha=None, doc=None, note="What is the current result?",
                               message_class="normal", wait_seconds=300)
        state, evidence = address.dispatch(args, t_root, verb="ask", open_peer=lambda root: asker,
                                           registry=_Registry(), clock=clock, pause=clock.pause)
        answered_at = clock() - started
        question, (replied, reply) = replying.result(timeout=60)
        self.assertEqual(("answered", "It is green."), (state, evidence.get("answer_note")),
                         "the dial-out-only asker never got its answer")
        self.assertTrue(clock.recorded.is_set())
        self.assertGreaterEqual(answered_at, 90)
        self.assertEqual(("ok", "delivered_remote"), (replied, reply["outcome"]), reply)
        answer, = self.rows(sender, "remote_inbound")
        self.assertEqual(question["envelope_id"], answer["envelope"]["reply_to"])
        # The re-dials carried the one ask: nothing new was allocated and its delivery number never moved (l.1271).
        ask, = self.rows(sender, "remote_outbound")
        self.assertEqual(evidence["delivery"]["record_id"], ask["id"])
        served = endpoints.collect()
        self.assertGreater(len(served), 1, "the asker never re-dialled")
        self.assertEqual({"closed"}, {getattr(item, "outcome", item) for item in served}, served)
        self.assertEqual([], [name for name in os.listdir(receiver.directory) if name.endswith("-channel")])

    def test_an_asker_at_its_cap_ends_with_the_cap_copy_not_a_timeout(self):
        """Seat 80's ruling: a re-dial refused at the pair's cap ends the ask with CAP-COPY's words, at once."""
        from floati import cross_address as address
        from floati import cross_reserve
        from floati.cross_reserve import Budget, project
        from tests.test_cross_address import _Registry

        receiver, sender, pair = self._roots(allow=("local",))
        receiver.directory.chmod(0o700)
        t_root = SimpleNamespace(path=sender.directory.parent, tenant_home=sender.directory.parent)
        # A short real hold for the first session, as in the 90-second case (the 5 s test budget).
        patcher = mock.patch.object(address, "_HOLD_SECONDS", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)
        clock, endpoints = _AskerClock(), peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        asker = self._peer(sender, ssh_runtime=endpoints)
        real_send, capped = asker.send, []

        def send(*arguments, **options):
            status = real_send(*arguments, **options)
            if not capped:
                # The ask is delivered; now this side's pair history is full: its limit is what it uses.
                used = project(asker.journal.read_committed(require_settled=True).records).pair_data[pair]
                patcher = mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET",
                                            Budget(cross_reserve.PAIR_DATA_BUDGET.bytes, used.slots))
                patcher.start()
                self.addCleanup(patcher.stop)
                capped.append(clock())
            return status

        asker.send = send
        label = self._label(sender, pair)
        args = SimpleNamespace(recipient=f"peer:{label}/local", idempotency_key="question", sender="local",
                               repo=None, sha=None, doc=None, note="What is the current result?",
                               message_class="normal", wait_seconds=300)
        started = clock()
        state, evidence = address.dispatch(args, t_root, verb="ask", open_peer=lambda root: asker,
                                           registry=_Registry(), clock=clock, pause=clock.pause)
        ended = clock() - started
        values = {"label": label, "pair": pair, "root": address.command_root(t_root)}
        self.assertEqual(("refused", "cross_storage_cap"), (state, evidence.get("code")),
                         "a capped asker's ask did not end with the cap refusal")
        # The question WAS delivered, so the delivered-ask rows (seat 80, OPUS-RULED), never "Nothing was sent.".
        self.assertEqual(f"{label} received this question, but this machine's history with {label} is now full, so "
                         "Floati cannot collect the answer here.", evidence["copy"])
        self.assertEqual(address.COPY["cross.peer.alloc.cross_storage_cap.remedy"].format(**values),
                         evidence["remedy"])
        self.assertEqual("delivered_remote", evidence["delivery"]["outcome"])
        self.assertLess(ended, 60, "the capped ask waited instead of ending at its first refused re-dial")
        endpoints.collect()
