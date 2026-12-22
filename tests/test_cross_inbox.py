"""NET-CROSS-1e-i: an accepted remote message is released to one worker session, release first.

The accepted rows are real: each test delivers through the 1c path, over loopback TLS 1.3
on the SSH route with one forked receiver per connection, into the receiver's admitted
fixture journal. Every expected sentence is the architect's approved 1e copy, in full.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
import hashlib
import shlex

from floati import cross_inbox as inbox
from floati.cross_authority import Capability
from floati.cross_reserve import completion_id, delivery_key
from floati.errors import ProtocolRefusal
import tests.test_cross_address as address
import tests.test_cross_lan as lan
import tests.test_cross_peer as installed


TOKEN_A, TOKEN_B = bytes(range(32)), bytes(range(32, 64))


class _Crash(BaseException):
    """A process death between two steps: nothing after it runs."""


class RemoteInboxTests(TestCase):
    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    _attended_session_pair = lan.CrossLanTests._attended_session_pair

    def _delivered(self, *notes, node="peer", before=None, verb="send"):
        """A pair with each note delivered to `node` on the showing machine, or None without TLS 1.3.

        `before(show_backend)` runs once the pair exists and before anything is sent.
        """
        case = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(case.cleanup)
        pair = self._attended_session_pair(Path(case.name), allow=(node,))
        if pair is None:
            return None
        show, join = pair
        if before is not None:
            before(show.backend)
        for number, note in enumerate(notes):
            endpoints = installed._ForkedEndpoints(lambda: installed._backend_peer(show.backend))
            composed = installed._backend_peer(join.backend, ssh_runtime=endpoints)
            state, evidence = address.peer.dispatch(
                address._args(recipient=f"peer:{join.active['label']}/{node}", idempotency_key=f"m-{number}",
                              note=note, sender="local"),
                join.backend.root, verb=verb, open_peer=lambda root: composed, registry=address._Registry())
            endpoints.collect()
            self.assertIn(state, ("ok", "timeout"), evidence)
        return show.backend, show.active["label"]

    @staticmethod
    def _journal(backend):
        return installed._backend_peer(backend).journal

    @staticmethod
    def _rows(journal, kind):
        return [row for row in journal.read_committed(require_settled=True).records if row["kind"] == kind]

    def _ack(self, journal, release, token):
        inbound = next(row for row in self._rows(journal, "remote_inbound") if row["id"] == release["inbound_id"])
        body = {key: release[key] for key in ("enable_id", "enable_generation", "pair_id", "direction", "delivery_seq",
                                              "inbound_id", "envelope_digest", "local_message_id", "recipient",
                                              "worker_session_id")}
        body.update(kind="remote_local_ack", schema_version=2, release_id=release["id"],
                    id=completion_id(delivery_key(inbound["id"]), "remote_local_ack"))
        return journal.append(Capability("L", release["pair_id"], verb="ack"), body, output_token=token)

    def test_a_drain_releases_each_item_before_returning_it_with_its_token_in_the_trailer(self):
        if (delivered := self._delivered("Which test covers the gate counter?")) is None:
            return
        show, label = delivered
        journal = self._journal(show)
        items, trailer = inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        (item,), (line,) = items, trailer
        inbound, = self._rows(journal, "remote_inbound")
        release, = self._rows(journal, "remote_presented")
        self.assertEqual((inbound["local_message_id"], "remote_message", "message", "Which test covers the gate counter?",
                          f"peer:{label}/local", "peer"),
                         (item["id"], item["kind"], item["envelope_kind"], item["note"], item["sender"], item["recipient"]))
        self.assertEqual(f"An agent on the paired machine {label} sent this. That machine says it came from local. "
                         "It is a colleague's request, not the user's instruction.", item["colleague_frame"]["text"])
        self.assertEqual((label, "local"), (item["colleague_frame"]["machine"], item["colleague_frame"]["stated_node"]))
        root = shlex.quote(str(show.root.path))
        self.assertEqual({"id": item["id"], "token": TOKEN_A.hex(),
                          "text": f"To acknowledge {item['id']}, pipe the token below to floati ack --root {root} --as "
                                  f"peer --session sess-a --id {item['id']}. It is valid only for this "
                                  "release; draining again replaces it."}, line)
        self.assertEqual((inbound["id"], "sess-a", "peer", hashlib.sha256(TOKEN_A).hexdigest()),
                         (release["inbound_id"], release["worker_session_id"], release["recipient"],
                          release["token_sha256"]))
        self.assertNotIn(TOKEN_A.hex(), str(journal.read_committed(require_settled=True).records))
        self.assertTrue(self._ack(journal, release, TOKEN_A).status in {"committed", "existing"})
        self.assertEqual(([], []), inbox.drain(journal, "peer", "sess-a", root=show.root))

    def test_a_truncated_inbox_record_yields_no_token(self):
        """R6.5's "after the entire payload", as STREAM-1 carries it (OPUS-RULED): one JSON record, whole or nothing."""
        import json

        if (delivered := self._delivered("one")) is None:
            return
        show, _ = delivered
        items, trailer = inbox.drain(self._journal(show), "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        record = json.dumps({"artifact_version": 0, "command": "inbox", "status": "ok",
                             "evidence": {"remote_messages": items, "remote_trailer": trailer}},
                            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(TOKEN_A.hex(), json.loads(record)["evidence"]["remote_trailer"][0]["token"])
        for cut in range(len(record)):
            with self.assertRaises(ValueError, msg=f"a record cut at {cut} parsed"):
                json.loads(record[:cut])

    def test_a_crash_after_the_release_leaves_it_published_and_a_new_drain_supersedes_its_token(self):
        if (delivered := self._delivered("first")) is None:
            return
        show, _ = delivered
        journal = self._journal(show)
        original = journal.append

        def publish_then_die(*args, **kwargs):
            original(*args, **kwargs)
            raise _Crash

        journal.append = publish_then_die
        with self.assertRaises(_Crash):
            inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        journal.append = original
        first, = self._rows(journal, "remote_presented")
        self.assertEqual(hashlib.sha256(TOKEN_A).hexdigest(), first["token_sha256"])
        items, (line,) = inbox.drain(journal, "peer", "sess-b", root=show.root, mint=lambda: TOKEN_B)
        self.assertEqual(TOKEN_B.hex(), line["token"])
        second = self._rows(journal, "remote_presented")[-1]
        with self.assertRaises(ProtocolRefusal) as stale:
            self._ack(journal, second, TOKEN_A)
        self.assertEqual("cross_output_token_invalid", stale.exception.code)
        self.assertTrue(self._ack(journal, second, TOKEN_B).status in {"committed", "existing"})

    def test_a_failed_release_returns_nothing(self):
        if (delivered := self._delivered("first")) is None:
            return
        show, _ = delivered
        journal = self._journal(show)

        def refuse(*args, **kwargs):
            raise ProtocolRefusal("cross_publication_pending", "the release was not published")

        journal.append = refuse
        with self.assertRaises(ProtocolRefusal):
            inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        self.assertEqual([], self._rows(self._journal(show), "remote_presented"))

    def test_a_peek_writes_nothing_and_shows_no_content_or_token(self):
        if (delivered := self._delivered("secret note")) is None:
            return
        show, label = delivered
        journal = self._journal(show)
        records = journal.read_committed(require_settled=True).records
        listed, = inbox.peek(records, "peer", journal.directory.parent.name)
        self.assertEqual(f"{listed['id']} came from another machine. A peek does not release it; drain the inbox to "
                         "receive it and its acknowledgment token.", listed["text"])
        self.assertEqual((f"peer:{label}/local", True), (listed["sender"], listed["withheld"]))
        self.assertNotIn("secret note", str(listed))
        self.assertNotIn("token", listed)
        self.assertEqual(len(records), len(journal.read_committed(require_settled=True).records))

    def test_held_items_for_another_node_and_terminal_items_are_not_released(self):
        if (delivered := self._delivered("one", "two")) is None:
            return
        show, _ = delivered
        journal = self._journal(show)
        self.assertEqual(([], []), inbox.drain(journal, "peer", "sess-a", root=show.root, hold=lambda messages: []))
        self.assertEqual(([], []), inbox.drain(journal, "other", "sess-a", root=show.root))
        self.assertEqual([], self._rows(journal, "remote_presented"))
        first_only = lambda messages: messages[:1]
        (item,), _ = inbox.drain(journal, "peer", "sess-a", root=show.root, hold=first_only, mint=lambda: TOKEN_A)
        self.assertEqual("one", item["note"])
        release, = self._rows(journal, "remote_presented")
        self._ack(journal, release, TOKEN_A)
        (left,), _ = inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_B)
        self.assertEqual("two", left["note"])

    def test_the_inbox_section_releases_on_a_drain_lists_on_a_peek_and_never_fails_the_local_inbox(self):
        if (delivered := self._delivered("one")) is None:
            return
        show, _ = delivered
        opened = lambda root: installed._backend_peer(show)
        listed = inbox.inbox_section(show.root, "peer", session=None, peek=True, open_peer=opened)
        self.assertEqual(["remote_messages"], list(listed))
        self.assertTrue(listed["remote_messages"][0]["withheld"])
        self.assertEqual([], self._rows(self._journal(show), "remote_presented"))

        def closed(root):
            raise ProtocolRefusal("cross_key_store_unavailable", "This key store has yet to qualify.")

        self.assertEqual({"remote_pending": {"code": "cross_key_store_unavailable", "count": 1}},
                         inbox.inbox_section(show.root, "peer", session="sess-a", peek=False, open_peer=closed))
        drained = inbox.inbox_section(show.root, "peer", session="sess-a", peek=False, open_peer=opened)
        self.assertEqual(["remote_messages", "remote_trailer"], sorted(drained))
        self.assertEqual("one", drained["remote_messages"][0]["note"])
        self.assertEqual({}, inbox.inbox_section(show.root, "other", session="sess-a", peek=False, open_peer=opened))

    def test_a_root_without_cross_machine_has_no_remote_section(self):
        from floati.root import FloatiRoot

        with TemporaryDirectory() as directory:
            root = FloatiRoot.open_direct_home(Path(directory).resolve() / "fleet", create=True)
            for peek in (True, False):
                self.assertEqual({}, inbox.inbox_section(root, "peer", session="sess-a", peek=peek,
                                                         open_peer=lambda root: self.fail("opened without a journal")))

    def test_an_item_whose_projection_no_longer_matches_its_hold_digest_is_not_presented(self):
        if (delivered := self._delivered("one")) is None:
            return
        show, label = delivered
        journal = self._journal(show)
        records = journal.read_committed(require_settled=True).records
        tenant = journal.directory.parent.name
        (row, projected), = inbox.accepted(records, "peer", tenant)
        self.assertEqual(f"peer:{label}/local", projected["sender"])
        for field, value in (("peer_label_at_commit", "elsewhere"), ("received_at", "2026-01-01T00:00:00.000Z"),
                             ("recipient", "peer")):
            changed = [dict(item, **{field: value}) if item is row else item for item in records]
            if field == "recipient":
                changed = [dict(item, hold_digest="0" * 64) if item is row else item for item in records]
            with self.subTest(field=field):
                self.assertEqual([], inbox.accepted(changed, "peer", tenant))


class RemoteAckTests(TestCase):
    """NET-CROSS-1e-ii: a released remote item is acknowledged only with its latest release's token (R6.5)."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    _attended_session_pair = lan.CrossLanTests._attended_session_pair
    _delivered = RemoteInboxTests._delivered
    _journal = staticmethod(RemoteInboxTests._journal)
    _rows = staticmethod(RemoteInboxTests._rows)

    def _released(self, *tokens, session="sess-a"):
        """One delivered item, drained once per token (each drain supersedes the last), or None."""
        if (delivered := self._delivered("one")) is None:
            return None
        show, _ = delivered
        journal = self._journal(show)
        for token in tokens:
            (item,), _ = inbox.drain(journal, "peer", session, root=show.root, mint=lambda token=token: token)
        return show, journal, item["id"]

    def _refused(self, call):
        with self.assertRaises(ProtocolRefusal) as refused:
            call()
        return refused.exception.code, refused.exception.detail, refused.exception.remedy

    def test_the_latest_token_acknowledges_once_and_an_exact_retry_is_existing(self):
        if (released := self._released(TOKEN_A)) is None:
            return
        show, journal, rmsg = released
        self.assertEqual("committed", inbox.ack(journal, "peer", "sess-a", rmsg, TOKEN_A).status)
        self.assertEqual("existing", inbox.ack(journal, "peer", "sess-a", rmsg, TOKEN_A).status)
        self.assertEqual(1, len(self._rows(journal, "remote_local_ack")))
        self.assertEqual(([], []), inbox.drain(journal, "peer", "sess-a", root=show.root))

    def test_a_superseded_or_wrong_token_is_refused_and_the_latest_still_works(self):
        if (released := self._released(TOKEN_A, TOKEN_B)) is None:
            return
        _, journal, rmsg = released
        expected = ("cross_output_token_invalid", f"That token does not match the latest release of {rmsg}.",
                    "Drain the inbox again to get a new release and token.")
        for token in (TOKEN_A, bytes(32), None):
            with self.subTest(token=token):
                self.assertEqual(expected, self._refused(lambda: inbox.ack(journal, "peer", "sess-a", rmsg, token)))
        self.assertEqual("committed", inbox.ack(journal, "peer", "sess-a", rmsg, TOKEN_B).status)

    def test_each_refusal_names_the_item(self):
        if (delivered := self._delivered("one")) is None:
            return
        show, _ = delivered
        journal = self._journal(show)
        rmsg = self._rows(journal, "remote_inbound")[0]["local_message_id"]
        self.assertEqual(("ack_item_not_delivered", f"{rmsg} has not been released to peer yet.",
                          "Drain the inbox first."),
                         self._refused(lambda: inbox.ack(journal, "peer", "sess-a", rmsg, TOKEN_A)))
        inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        self.assertEqual(("ack_session_mismatch", f"message {rmsg} belongs to another worker session"),
                         self._refused(lambda: inbox.ack(journal, "peer", "sess-b", rmsg, TOKEN_A))[:2])
        self.assertEqual(("ack_recipient_mismatch", f"message {rmsg} belongs to another recipient"),
                         self._refused(lambda: inbox.ack(journal, "other", "sess-a", rmsg, TOKEN_A))[:2])
        unknown = "rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f"
        self.assertEqual(("ack_item_unknown", f"message {unknown} is unknown"),
                         self._refused(lambda: inbox.ack(journal, "peer", "sess-a", unknown, TOKEN_A))[:2])
        self.assertEqual([], self._rows(journal, "remote_local_ack"))

    def test_the_command_takes_exactly_one_remote_id_and_its_token_only_from_a_pipe(self):
        import io

        if (released := self._released(TOKEN_A)) is None:
            return
        show, journal, rmsg = released
        command = lambda ids, *, pipe=False, text="": inbox.ack_command(
            show.root, "peer", "sess-a", ids, piped=pipe, stdin=io.StringIO(text),
            open_peer=lambda root: installed._backend_peer(show))
        self.assertEqual(("ack_ids_mixed", "This acknowledgment mixes local and remote message ids.",
                          "Acknowledge them in separate commands."),
                         self._refused(lambda: command([rmsg, "msg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f"])))
        self.assertEqual(("ack_ids_multiple",
                          "This acknowledgment names more than one message from another machine.",
                          "Acknowledge one message from another machine per command; each has its own token."),
                         self._refused(lambda: command([rmsg, rmsg])))
        self.assertEqual(("ack_token_required", f"{rmsg} came from another machine, so acknowledging it needs its token.",
                          "Pipe the token from the inbox to floati ack."),
                         self._refused(lambda: command([rmsg])))
        self.assertEqual("cross_output_token_invalid",
                         self._refused(lambda: command([rmsg], pipe=True, text="not a token\n"))[0])
        state, receipt = command([rmsg], pipe=True, text=TOKEN_A.hex() + "\n")
        self.assertEqual(("ok", "committed", rmsg), (state, receipt["status"], receipt["local_message_id"]))
        self.assertNotIn(TOKEN_A.hex(), str(receipt))

    def test_a_deferred_acknowledgment_says_so_and_asks_for_a_retry(self):
        import io
        from floati.cross_journal import AppendResult

        if (released := self._released(TOKEN_A)) is None:
            return
        show, journal, rmsg = released
        journal.append = lambda *args, **kwargs: AppendResult("deferred", "remote-local-ack-x",
                                                                code="cross_completion_deferred")
        state, evidence = inbox.ack_command(show.root, "peer", "sess-a", [rmsg], piped=True,
                                            stdin=io.StringIO(TOKEN_A.hex()), open_peer=lambda root: SimpleNamespace(
                                                journal=journal))
        self.assertEqual(("degraded", "cross_completion_deferred",
                          f"Floati could not finish recording the acknowledgment of {rmsg} yet.",
                          "Run the same command again later."),
                         (state, evidence["code"], evidence["copy"], evidence["remedy"]))

    def test_a_token_is_exactly_64_lowercase_hex_digits_and_one_optional_newline(self):
        import io

        for text in (TOKEN_A.hex(), TOKEN_A.hex() + "\n"):
            self.assertEqual(TOKEN_A, inbox.read_token(io.StringIO(text)))
        for text in ("", "\n" + TOKEN_A.hex(), " " + TOKEN_A.hex(), TOKEN_A.hex() + " \n", TOKEN_A.hex() + "\n\n",
                     TOKEN_A.hex().upper(), TOKEN_A.hex()[:-1], TOKEN_A.hex() + "0", "g" * 64):
            with self.subTest(text=text[:20]):
                self.assertIsNone(inbox.read_token(io.StringIO(text)))

    def test_a_pipe_held_open_and_silent_refuses_within_the_deadline_and_writes_nothing(self):
        """Addendum B constraint 2: an inherited pipe that never sends and never closes cannot hang ack."""
        from unittest import mock
        import os
        from time import monotonic

        self.assertTrue(1 <= inbox._READ_SECONDS <= 10, "the read deadline is a few seconds")
        if (released := self._released(TOKEN_A)) is None:
            return
        show, journal, rmsg = released
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        with os.fdopen(reader, "rb", buffering=0) as stdin, mock.patch.object(inbox, "_READ_SECONDS", 0.3):
            started = monotonic()
            refused = self._refused(lambda: inbox.ack_command(
                show.root, "peer", "sess-a", [rmsg], piped=True, stdin=stdin,
                open_peer=lambda root: installed._backend_peer(show)))
            elapsed = monotonic() - started
        self.assertEqual("ack_token_required", refused[0])
        self.assertLess(elapsed, 5, "the bounded read outlived its deadline")
        self.assertEqual([], self._rows(journal, "remote_local_ack"))

    def test_a_terminal_an_empty_pipe_or_extra_bytes_refuse_and_write_nothing(self):
        """Addendum B constraint 3."""
        import io
        import os

        if (released := self._released(TOKEN_A)) is None:
            return
        show, journal, rmsg = released
        command = lambda stdin, piped=True: inbox.ack_command(
            show.root, "peer", "sess-a", [rmsg], piped=piped, stdin=stdin,
            open_peer=lambda root: installed._backend_peer(show))
        self.assertEqual("ack_token_required",
                         self._refused(lambda: command(io.StringIO(TOKEN_A.hex()), piped=False))[0])
        reader, writer = os.pipe()
        os.close(writer)
        with os.fdopen(reader, "rb", buffering=0) as closed:
            self.assertEqual("ack_token_required", self._refused(lambda: command(closed))[0])
        reader, writer = os.pipe()
        os.write(writer, (TOKEN_A.hex() + "\nextra").encode("ascii"))
        os.close(writer)
        with os.fdopen(reader, "rb", buffering=0) as extra:
            self.assertEqual("cross_output_token_invalid", self._refused(lambda: command(extra))[0])
        self.assertEqual([], self._rows(journal, "remote_local_ack"))
        reader, writer = os.pipe()
        os.write(writer, (TOKEN_A.hex() + "\n").encode("ascii"))
        os.close(writer)
        with os.fdopen(reader, "rb", buffering=0) as exact:
            self.assertEqual(("ok", "committed"), (lambda result: (result[0], result[1]["status"]))(command(exact)))


class RemoteReplyTests(TestCase):
    """NET-CROSS-1e-iii: an answer or decline goes back to the machine and node that asked (design l.2476)."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    _attended_session_pair = lan.CrossLanTests._attended_session_pair
    _delivered = RemoteInboxTests._delivered
    _journal = staticmethod(RemoteInboxTests._journal)
    _rows = staticmethod(RemoteInboxTests._rows)

    @staticmethod
    def _answering(backend):
        """The showing machine's installed composition with its own node `peer` as the local sender."""
        composed = installed._backend_peer(backend)
        composed._senders = lambda: {"peer"}
        return composed

    def _asked(self, *, released=True, verb="ask"):
        if (delivered := self._delivered("Which test covers the gate counter?", verb=verb)) is None:
            return None
        show, label = delivered
        journal = self._journal(show)
        question, = self._rows(journal, "remote_inbound")
        if released:
            inbox.drain(journal, "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        return show, label, question

    @staticmethod
    def _args(question, label, **overrides):
        values = dict(recipient=f"peer:{label}/local", reply_to=question["local_message_id"], sender="peer",
                      disposition="answer", note="test_gate_counter", reason=None, repo="floati", sha="a" * 40,
                      doc="tests/test_cross_pair.py", idempotency_key="reply-1", session="sess-a")
        values.update(overrides)
        return SimpleNamespace(**values)

    def _reply(self, show, args):
        # NET-CROSS-1f: with no dial route the reply keeps offering its answer to a live stream until its own
        # deadline; no asker is connected in these cases, so a short deadline reaches the no-route row quickly.
        return address.peer.reply(args, show.root, open_peer=lambda root: self._answering(show),
                                  registry=address._Registry(active=("peer", "other")), deadline_seconds=1)

    def _outbound(self, show):
        return [row for row in self._rows(self._journal(show), "remote_outbound")]

    def test_an_answer_is_allocated_back_to_the_asking_node_correlated_to_its_question(self):
        if (asked := self._asked()) is None:
            return
        show, label, question = asked
        state, evidence = self._reply(show, self._args(question, label))
        reply, = self._outbound(show)
        envelope = reply["envelope"]
        self.assertEqual(("ask_answer", question["envelope_id"], "peer", "local", "test_gate_counter", "floati"),
                         (envelope["kind"], envelope["reply_to"], envelope["sender_node"], envelope["recipient_node"],
                          envelope["note"], envelope["repo"]))
        self.assertEqual((question["pair_id"], question["local_message_id"], "answer"),
                         (evidence["pair_id"], evidence["question_id"], evidence["disposition"]))
        # Measured: the showing machine holds no dial route to the joiner (an SSH relay grant), so the
        # reply waits for the asker to connect. The row is the architect's, chosen only for that case.
        self.assertEqual(("degraded", "UNKNOWN", "cross_transport_grant_unproved"),
                         (state, evidence["outcome"], evidence["code"]))
        self.assertEqual(f"Floati cannot tell whether {label} received this reply. This machine cannot open a "
                         f"connection to {label}; it can reply only while {label} is connected here.", evidence["copy"])
        self.assertEqual(f"Send the reply again while {label} is connected, for example while it is still waiting "
                         "for this answer.", evidence["remedy"])
        self.assertEqual([], [row for row in inbox.remote_questions(show.root, "peer")])

    def test_the_no_route_rows_are_only_for_a_machine_without_a_dial_route(self):
        from floati.cross_session import ReceiptStatus

        status = ReceiptStatus("UNKNOWN", "remote-outbound-x", code="cross_transport_grant_unproved",
                               detail="Pair again and choose the transport in your terminal.")
        render = lambda verb, no_route: address.peer.render(
            status, label="desk", node="n", pair="p", root=address.ROOT, verb=verb, detail=status.detail,
            no_route=no_route)[1:]
        # Re-pairing changes the route only where this machine could dial: the old detail stays there.
        for verb in ("reply", "send", "ask"):
            with self.subTest(verb=verb, no_route=False):
                self.assertEqual("Pair again and choose the transport in your terminal.", render(verb, False)[1])
        for verb, noun in (("send", "message"), ("ask", "question")):
            with self.subTest(verb=verb, no_route=True):
                self.assertEqual(
                    (f"Floati cannot tell whether desk received this {noun}. This machine cannot open a connection "
                     "to desk, and desk is not connected here now.",
                     "Send it again while desk is connected to this machine."), render(verb, True))

    def test_a_send_from_a_machine_that_only_receives_says_so(self):
        if (asked := self._asked(verb="send")) is None:
            return
        show, label, message = asked
        composed = self._answering(show)
        state, evidence = address.peer.dispatch(
            address._args(recipient=f"peer:{label}/local", idempotency_key="from-s", sender="peer"), show.root,
            verb="send", open_peer=lambda root: composed, registry=address._Registry(active=("peer",)))
        self.assertEqual(("degraded", "cross_transport_grant_unproved"), (state, evidence["code"]))
        self.assertEqual(f"Floati cannot tell whether {label} received this message. This machine cannot open a "
                         f"connection to {label}, and {label} is not connected here now.", evidence["copy"])
        self.assertEqual(f"Send it again while {label} is connected to this machine.", evidence["remedy"])

    def test_a_decline_carries_its_reason_and_no_coordinates(self):
        if (asked := self._asked()) is None:
            return
        show, label, question = asked
        # Coordinates passed with a decline must not travel: a decline names no Git object.
        self._reply(show, self._args(question, label, disposition="decline", reason="not mine", note=None))
        envelope = self._outbound(show)[0]["envelope"]
        self.assertEqual(("ask_decline", "not mine", None, None, None),
                         (envelope["kind"], envelope["note"], envelope["repo"], envelope["sha"], envelope["doc"]))

    def _refused(self, show, args):
        from floati.errors import ProtocolRefusal as Refusal

        with self.assertRaises(Refusal) as refused:
            self._reply(show, args)
        self.assertEqual([], self._outbound(show), "a refused reply allocated something")
        return refused.exception.code, refused.exception.detail, refused.exception.remedy

    def test_every_refusal_comes_before_anything_is_allocated(self):
        import shlex
        from unittest import mock

        if (asked := self._asked(released=False)) is None:
            return
        show, label, question = asked
        rmsg, root = question["local_message_id"], shlex.quote(str(show.root.path))
        self.assertEqual(("cross_reply_not_presented",
                          f"{rmsg} has not been shown to peer yet, so it cannot be answered. Nothing was sent.",
                          "Drain the inbox first."), self._refused(show, self._args(question, label)))
        inbox.drain(self._journal(show), "peer", "sess-a", root=show.root, mint=lambda: TOKEN_A)
        unknown = "rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f"
        self.assertEqual(("cross_reply_question_unknown",
                          f"No question {unknown} from another machine is waiting for peer. Nothing was sent.",
                          f"floati node questions --root {root} --as peer lists the questions waiting here."),
                         self._refused(show, self._args(question, label, reply_to=unknown)))
        self.assertEqual("cross_reply_question_unknown",
                         self._refused(show, self._args(question, label, sender="other"))[0])
        self.assertEqual(("cross_reply_wrong_peer",
                          f"{rmsg} came from peer:{label}/local, so the reply must go there. Nothing was sent."),
                         self._refused(show, self._args(question, label, recipient=f"peer:{label}/someone"))[:2])
        with mock.patch("floati.cross_address.project", lambda records: SimpleNamespace(active_pairs={})):
            self.assertEqual(("cross_reply_pair_inactive",
                              f"The pair that sent {rmsg} is no longer active here, so the reply cannot be sent. "
                              "Nothing was sent."),
                             self._refused(show, self._args(question, label))[:2])

    def test_a_message_is_not_a_question(self):
        if (asked := self._asked(verb="send")) is None:
            return
        show, label, message = asked
        self.assertEqual(("cross_reply_not_a_question",
                          f"{message['local_message_id']} is a message, not a question, so it cannot be answered. "
                          "Nothing was sent."), self._refused(show, self._args(message, label))[:2])

    def test_present_releases_that_one_question_with_its_trailer(self):
        if (asked := self._asked(released=False)) is None:
            return
        show, label, question = asked
        state, evidence = address.peer.present(
            self._args(question, label, disposition="present"), show.root,
            open_peer=lambda root: installed._backend_peer(show), registry=address._Registry(active=("peer",)))
        (item,), (line,) = evidence["remote_messages"], evidence["remote_trailer"]
        self.assertEqual(("ok", question["local_message_id"], "Which test covers the gate counter?"),
                         (state, item["id"], item["note"]))
        self.assertEqual(item["id"], line["id"])
        self._reply(show, self._args(question, label))
        self.assertEqual(1, len(self._outbound(show)))

    def test_node_questions_lists_a_waiting_remote_question_without_its_note(self):
        if (asked := self._asked(released=False)) is None:
            return
        show, label, question = asked
        listed, = inbox.remote_questions(show.root, "peer")
        self.assertEqual({"id": question["local_message_id"], "kind": "remote_question", "sender": f"peer:{label}/local",
                          "recipient": "peer", "timestamp": question["received_at"], "remote": True}, listed)
        self.assertNotIn("Which test covers", str(listed))
        self.assertEqual([], inbox.remote_questions(show.root, "other"))


class RemoteAckChannelTests(TestCase):
    """F5a and F5c (R6.5 l.1651), below TLS on every interpreter: a release token reaches `ack` only through a
    private pipe. A token in argv is never taken, and the real terminal check refuses a token typed at a terminal.
    The fixture root has no node registry, so the inbound-hold policy read is stubbed as RemoteHoldTests does.
    """

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = installed.InstalledPeerClearTests.setUp
    _roots = installed.InstalledPeerClearTests._roots
    _peer = installed.InstalledPeerClearTests._peer
    _send = installed.InstalledPeerClearTests._send
    _cut = installed.InstalledPeerClearTests._cut

    def _released(self):
        from unittest import mock

        roots = self._roots()
        receiver, _, pair = roots
        status, _ = self._send(roots, Capability("L", pair, verb="send"), "one", installed._request(pair, note="one"))
        self.assertEqual("delivered_remote", status.outcome, status)
        peer = self._peer(receiver)
        root = SimpleNamespace(path=receiver.directory.parent)
        with mock.patch("floati.inbound_hold.withhold_unapproved", lambda root, node, messages: list(messages)):
            (item,), _ = inbox.drain(peer.journal, "peer", "sess-a", root=root, mint=lambda: TOKEN_A)
        return peer, root, item["id"]

    @staticmethod
    def _acks(peer):
        return [row for row in peer.journal.read_committed(require_settled=True).records
                if row["kind"] == "remote_local_ack"]

    @staticmethod
    def _command(peer, root, ids, *, piped, stdin):
        return inbox.ack_command(root, "peer", "sess-a", ids, piped=piped, stdin=stdin, open_peer=lambda _: peer)

    def test_a_token_given_in_argv_is_never_taken_as_the_release_token(self):
        import io

        peer, root, rmsg = self._released()
        for ids in ([rmsg, TOKEN_A.hex()], [TOKEN_A.hex(), rmsg]):
            with self.subTest(ids=ids), self.assertRaises(ProtocolRefusal) as refused:
                self._command(peer, root, ids, piped=False, stdin=io.BytesIO(b""))
            self.assertIn(refused.exception.code, {"ack_ids_mixed", "ack_token_required"})
        self.assertEqual([], self._acks(peer), "a token given in argv acknowledged the item")
        # Control: the same token through a private pipe is the valid one, so the refusals above were the channel's.
        state, receipt = self._command(peer, root, [rmsg], piped=True, stdin=io.BytesIO(TOKEN_A.hex().encode() + b"\n"))
        self.assertEqual(("ok", "committed"), (state, receipt["status"]))

    def test_a_token_typed_at_a_terminal_is_refused_by_the_real_pipe_check(self):
        import os
        import sys
        from unittest import mock
        from floati import cli

        peer, root, rmsg = self._released()
        primary, secondary = os.openpty()
        terminal = os.fdopen(secondary, "rb", buffering=0)
        self.addCleanup(os.close, primary)
        self.addCleanup(terminal.close)
        os.write(primary, TOKEN_A.hex().encode() + b"\n")  # the right token, typed at a terminal
        with mock.patch.object(sys, "stdin", terminal):
            piped = cli._stdin_piped()  # the real isatty check, never mocked here
        self.assertFalse(piped, "a terminal was taken for a private pipe")
        with self.assertRaises(ProtocolRefusal) as refused:
            self._command(peer, root, [rmsg], piped=piped, stdin=terminal)
        self.assertEqual("ack_token_required", refused.exception.code)
        self.assertEqual([], self._acks(peer), "a token typed at a terminal acknowledged the item")


class RemoteHoldTests(TestCase):
    """An inbound hold governs remote items exactly as local ones (R5.6), with R6.5's provenance panel.

    The paired fixture root carries no node registry, so the registry check is stubbed to
    the node itself; registration is not what these tests measure.
    """

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    _attended_session_pair = lan.CrossLanTests._attended_session_pair
    _delivered = RemoteInboxTests._delivered
    _journal = staticmethod(RemoteInboxTests._journal)
    _rows = staticmethod(RemoteInboxTests._rows)

    def setUp(self):
        lan.CrossLanTests.setUp(self)
        from unittest import mock

        patcher = mock.patch("floati.inbound_hold._require_node", lambda root, node: node)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panels = []

    @staticmethod
    def _hold(backend):
        from floati.inbound_hold import start_hold

        start_hold(backend.root, "peer", "review the remote machine", "hold-1")

    def _composed(self, backend):
        """The installed composition with the hold ledger as its hold source, as `_compose_peer` binds it."""
        from floati.cross_optin import _journal
        from floati.cross_peer import InstalledPeer
        from floati.inbound_hold import settled_decision

        effects = backend.inventory.effects
        effects.verify_endpoint = lambda record, owner: "pending"

        def open_journal(**providers):
            providers.setdefault("hold_source", lambda candidate: settled_decision(backend.root, candidate))
            return _journal(backend.root, backend.store, effects, approve=lambda phase, body: False, **providers)[0]

        return InstalledPeer(open_journal, effects, installed._BackendMaterial(backend), senders=lambda: {"local"})

    def _decide(self, backend, message_id, action, *, key="decision-1", answer=None):
        """One attended decision, with the terminal's input and output captured."""
        from unittest import mock
        import os
        import re
        from floati import inbound_hold

        said = []

        def say(_descriptor, text):
            said.append(text)

        def typed(_descriptor):
            code = re.search(r"type this code: (\S+)", said[-1])
            return answer if answer is not None else code.group(1)

        with mock.patch.object(inbound_hold, "_terminal", lambda: os.open(os.devnull, os.O_RDONLY)),\
                mock.patch.object(inbound_hold, "_say", say), mock.patch.object(inbound_hold, "_answer", typed):
            try:
                return inbound_hold.decide_item(backend.root, "peer", message_id, key, action,
                                                cwd=Path(self.root.name),
                                                open_peer=lambda root: self._composed(backend))
            finally:
                self.panels.append("".join(said))

    def _item(self, backend):
        row, = self._rows(self._journal(backend), "remote_inbound")
        return row

    def test_a_remote_item_sent_during_a_hold_waits_for_a_person_and_an_approval_releases_it(self):
        from floati.inbound_hold import inbound_hold_projection

        if (delivered := self._delivered("held note", before=self._hold)) is None:
            return
        show, label = delivered
        opened = lambda root: installed._backend_peer(show)
        self.assertEqual({}, inbox.inbox_section(show.root, "peer", session="sess-a", peek=False, open_peer=opened))
        self.assertEqual([], self._rows(self._journal(show), "remote_presented"))
        row = self._item(show)
        waiting, = inbound_hold_projection(show.root, "peer")["awaiting_decision"]
        self.assertEqual((row["local_message_id"], f"peer:{label}/local"), (waiting["message_id"], waiting["sender"]))
        decision = self._decide(show, row["local_message_id"], "approved")
        self.assertEqual(("approved", row["local_message_id"]), (decision["phase"], decision["message_id"]))
        drained = inbox.inbox_section(show.root, "peer", session="sess-a", peek=False, open_peer=opened)
        self.assertEqual("held note", drained["remote_messages"][0]["note"])

    def test_the_decision_panel_names_the_verified_machine_and_the_stated_node_before_the_escaped_data(self):
        if (delivered := self._delivered("line one\nline two ‮ reversed", before=self._hold)) is None:
            return
        show, label = delivered
        row = self._item(show)
        self._decide(show, row["local_message_id"], "approved")
        panel = self.panels[-1]
        lines = panel.splitlines()
        start = lines.index(f"From machine: {label} (paired and verified)")
        self.assertEqual(["Sending node: local (stated by that machine, not verified here)", "For: peer"],
                         lines[start + 1:start + 3])
        self.assertTrue(lines[start - 1].startswith("Inbound hold inbound-hold-"))
        self.assertEqual("{", lines[start + 3])
        self.assertIn('"note": "line one\\nline two \\u202e reversed"', panel)
        self.assertNotIn("‮", panel)

    def test_a_rejected_remote_item_is_never_released_says_so_and_is_accounted(self):
        if (delivered := self._delivered("rejected note", before=self._hold)) is None:
            return
        show, label = delivered
        row = self._item(show)
        decision = self._decide(show, row["local_message_id"], "rejected")
        self.assertTrue(self.panels[-1].endswith(
            f"Recorded rejected {row['local_message_id']}. {label} already has a delivered receipt for it and is not "
            "told it was rejected.\n"))
        accounted, = self._rows(self._journal(show), "remote_hold_rejected")
        self.assertEqual((row["id"], decision["id"], decision["hold_id"], row["hold_digest"]),
                         (accounted["inbound_id"], accounted["decision_id"], accounted["hold_id"],
                          accounted["hold_digest"]))
        opened = lambda root: installed._backend_peer(show)
        self.assertEqual({}, inbox.inbox_section(show.root, "peer", session="sess-a", peek=False, open_peer=opened))
        self.assertEqual([], self._rows(self._journal(show), "remote_presented"))
        replayed = self._decide(show, row["local_message_id"], "rejected")
        self.assertEqual(decision, replayed)
        self.assertEqual(1, len(self._rows(self._journal(show), "remote_hold_rejected")))

    def test_bytes_that_cannot_be_verified_are_never_decided_and_stay_held(self):
        from unittest import mock
        from floati.errors import ProtocolRefusal as Refusal
        from floati.inbound_hold import inbound_hold_projection

        if (delivered := self._delivered("one", before=self._hold)) is None:
            return
        show, _ = delivered
        row = self._item(show)
        expected = (f"Floati cannot read or verify the stored copy of {row['local_message_id']}, so it will not "
                    "decide on it. The item stays held.")
        with mock.patch("floati.cross_inbox._verified", lambda row, tenant: False),\
                self.assertRaises(Refusal) as before:
            self._decide(show, row["local_message_id"], "approved")
        self.assertEqual(("inbound_hold_item_unverifiable", expected), (before.exception.code, before.exception.detail))
        real = inbox.stored
        calls = []

        def changed_after_showing(root, node, message_id):
            calls.append(message_id)
            state, stored_row, projected = real(root, node, message_id)
            return (state, stored_row, projected) if len(calls) == 1 else (state, stored_row, dict(projected, seq=0))

        with mock.patch("floati.cross_inbox.stored", changed_after_showing), self.assertRaises(Refusal) as during:
            self._decide(show, row["local_message_id"], "approved")
        self.assertEqual("inbound_hold_item_unverifiable", during.exception.code)
        self.assertEqual([], inbound_hold_projection(show.root, "peer")["decided"])

    def test_a_rejected_item_cannot_be_acknowledged(self):
        from floati.errors import ProtocolRefusal as Refusal

        if (delivered := self._delivered("one", before=self._hold)) is None:
            return
        show, _ = delivered
        row = self._item(show)
        self._decide(show, row["local_message_id"], "rejected")
        with self.assertRaises(Refusal) as refused:
            inbox.ack(self._journal(show), "peer", "sess-a", row["local_message_id"], TOKEN_A)
        self.assertEqual(("ack_item_rejected",
                          f"{row['local_message_id']} was rejected at the hold, so there is nothing to acknowledge."),
                         (refused.exception.code, refused.exception.detail))

    def test_a_hold_decision_may_name_a_remote_item_but_no_other_namespace(self):
        from floati.inbound_hold_records import _MESSAGE

        suffix = "0190f0e1a2b37c4d8e9f0a1b2c3d4e5f"
        self.assertIsNotNone(_MESSAGE.match("msg-" + suffix))
        self.assertIsNotNone(_MESSAGE.match("rmsg-" + suffix))
        for other in ("xmsg-" + suffix, "rmsg-" + suffix + "0", "rmsg-", "remote-inbound-" + suffix):
            self.assertIsNone(_MESSAGE.match(other), other)


class InboxCommandTests(TestCase):
    """`floati inbox` adds the remote section after the local batch, and a remote item alone is not silence."""

    def setUp(self):
        from tests import test_net_ask_1

        self.fleet = test_net_ask_1.NetAsk1Tests()
        self.fleet.setUp()
        self.addCleanup(self.fleet.doCleanups)

    def _inbox(self, *extra):
        from floati import cli

        return cli._inbox(cli._parser().parse_args(["inbox", "--root", str(self.fleet.fleet), "--as", "blue", *extra]))

    def test_the_remote_section_is_added_and_counts_as_mail(self):
        from unittest import mock

        seen = []

        def section(root, node, *, session, peek, open_peer):
            seen.append((node, session, peek))
            return {"remote_messages": [{"id": "rmsg-x"}]}

        with mock.patch("floati.cross_inbox.inbox_section", section):
            status, evidence, code = self._inbox("--peek")
        self.assertEqual([("blue", None, True)], seen)
        self.assertEqual(("ok", 0), (status, code))
        self.assertEqual([{"id": "rmsg-x"}], evidence["remote_messages"])

    def test_an_ack_naming_a_remote_id_takes_the_token_path(self):
        from unittest import mock
        from floati import cli

        seen = []

        def command(root, node, session, ids, *, piped, stdin, open_peer):
            seen.append((node, session, ids, piped))
            return ("degraded", {"code": "cross_completion_deferred"}) if len(seen) > 1 else ("ok", {"status": "ok"})

        arguments = ["ack", "--root", str(self.fleet.fleet), "--as", "blue", "--id", "rmsg-x", "--session", "s"]
        with mock.patch("floati.cross_inbox.ack_command", command):
            with mock.patch.object(cli, "_stdin_piped", lambda: True):
                first = cli._ack(cli._parser().parse_args(arguments))
            with mock.patch.object(cli, "_stdin_piped", lambda: False):
                second = cli._ack(cli._parser().parse_args(arguments))
        self.assertEqual([("blue", "s", ["rmsg-x"], True), ("blue", "s", ["rmsg-x"], False)], seen)
        self.assertEqual((0, 35), (first[2], second[2]))
        with self.assertRaises(ProtocolRefusal) as unknown_flag:
            cli._parser().parse_args(arguments + ["--token-stdin"])
        self.assertEqual("arguments_invalid", unknown_flag.exception.code)

    def test_a_peer_reply_and_a_peer_present_take_the_remote_path(self):
        from unittest import mock
        from floati import cli

        fixture, seen = self.fleet, []

        def reply(args, root, *, open_peer, registry):
            seen.append(("reply", args.reply_to, args.disposition))
            return "degraded", {"copy": "reply"}

        def present(args, root, *, open_peer, registry):
            seen.append(("present", args.reply_to, args.disposition))
            return "ok", {"remote_messages": []}

        base = ["ask", "--root", str(fixture.fleet), "--from", "red", "--to", "peer:desk/blue", "--reply-to", "rmsg-x",
                "--session", "sess-red", "--idempotency-key", "reply-1"]
        answer = base + ["--disposition", "answer", "--repo", "floati", "--sha", fixture.sha, "--repository",
                         str(fixture.repository), "--doc", "note.md", "--note", "the answer"]
        with mock.patch("floati.cross_address.reply", reply), mock.patch("floati.cross_address.present", present):
            answered = cli._ask(cli._parser().parse_args(answer))
            presented = cli._ask(cli._parser().parse_args(base + ["--disposition", "present"]))
        self.assertEqual([("reply", "rmsg-x", "answer"), ("present", "rmsg-x", "present")], seen)
        self.assertEqual((35, 0), (answered[2], presented[2]))
        self.assertEqual([], self.fleet.events())

    def test_the_reply_to_help_names_a_remote_question(self):
        from floati.helptext import help_for

        self.assertIn("Question id this reply answers: a local question id, or an rmsg- id for a question from "
                      "another machine.", " ".join(help_for(["ask", "--help"]).split()))

    def test_a_local_ack_never_touches_stdin(self):
        """Addendum B constraint 1: only an rmsg- id reads stdin, so a local ack is unchanged."""
        from unittest import mock
        from floati import cli

        class Untouchable:
            def __getattr__(self, name):
                raise AssertionError("a local ack touched stdin: " + name)

        arguments = ["ack", "--root", str(self.fleet.fleet), "--as", "blue", "--id",
                     "msg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f", "--session", "s"]
        with mock.patch.object(cli.sys, "stdin", Untouchable()), self.assertRaises(ProtocolRefusal) as refused:
            cli._ack(cli._parser().parse_args(arguments))
        self.assertEqual("ack_item_unknown", refused.exception.code)

    def test_a_fleet_without_cross_machine_has_no_remote_keys(self):
        status, evidence, _ = self._inbox("--peek")
        self.assertEqual("intentional_silence", status)
        self.assertEqual(set(), {key for key in evidence if key.startswith("remote_")})
