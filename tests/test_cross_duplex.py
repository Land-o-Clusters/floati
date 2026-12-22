"""NET-LAN-1b-iii: one duplex session per stream, the listener's single owner, the ask-hold and the local channel.

Below TLS (the cleartext stand-in from tests/test_cross_peer.py), on loopback fixtures. The design lines:
section 3.6.1 (sessions are bidirectional; a dialler with an outstanding ask holds its session), R6.7 (the
barrier runs per sending direction), R7.5-R7.6 and R6.6 (every received frame goes to its I row), R5.9 (frames
are told apart by direction) and R8.4/R7V-4 (the deposit is ordered against stop).
"""
from concurrent.futures import ThreadPoolExecutor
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

    def reverse(self, run, key="reverse", **fields):
        allocation = run.server.journal.allocate_outbound(
            Capability("L", lan._PAIR, verb="ask" if fields.get("kind") == "ask_question" else "send"), key,
            _request(run.server_pair.outbound, **fields), peers._STAMP)
        self.assertEqual("committed", allocation.status)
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
            (phase == "inventory" and direction == run.server_pair.outbound)
            or (phase == "checked" and direction == run.client_pair.outbound))]
        self.assertEqual(["inventory", "checked"], dialler,
                         "the dialler did not meet the reverse inventory ahead of its own checked reply")
        inbound, = self.rows(run.client, "remote_inbound", run.server_pair.outbound)
        witness, = self.rows(run.server, "remote_peer_receipt", run.server_pair.outbound)
        self.assertEqual(inbound["receipt_digest"], witness["receipt_digest"])
        self.assertEqual("closed", run.owning.result(timeout=20).outcome)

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

    def __call__(self):
        with self.lock:
            return monotonic() + self.skipped

    def pause(self, seconds):
        with self.lock:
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
        s_root, t_root = (SimpleNamespace(path=backend.directory.parent) for backend in (receiver, sender))
        patcher = mock.patch("floati.inbound_hold.withhold_unapproved", lambda root, node, messages: list(messages))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Shorter real holds and offer pauses keep each re-dial quick; the backoff and every bound are the product's.
        for name, value in (("_HOLD_SECONDS", 0.3), ("_OFFER_PAUSE", 0.05)):
            patcher = mock.patch.object(address, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        clock, endpoints = _AskerClock(), peers._ForkedEndpoints(lambda: self._peer(receiver))
        asker = self._peer(sender, ssh_runtime=endpoints)
        started = clock()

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
        t_root = SimpleNamespace(path=sender.directory.parent)
        # A short real hold for the first session, as in the 90-second case (the 5 s test budget).
        patcher = mock.patch.object(address, "_HOLD_SECONDS", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)
        clock, endpoints = _AskerClock(), peers._ForkedEndpoints(lambda: self._peer(receiver))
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
