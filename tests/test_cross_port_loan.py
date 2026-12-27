"""The running listener lends its open socket to one attended `cross pair show` (R12 Am.5).

The serve loop, the owner-only channel and the borrower are the product's own. Only TLS is replaced, as in
`test_cross_listen`. The borrower runs in this process, except where its death is the point.
"""
import fcntl
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import mock

from floati.cross_channel import borrow_listener
from floati.cross_lan_tls import LanPairChannel
from floati.cross_pair_storage import JournalOpenings
from floati.errors import ProtocolRefusal
import tests.test_cross_listen as listen


class PortLoanTests(listen.InstalledListenerTests):
    # The inherited cases belong to their own module.
    for _name in [name for name in dir(listen.InstalledListenerTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.peer_, self.address, self.stop, self.running = self.serving()
        self.cross = self.peer_.journal.directory
        self.spec = "127.0.0.1:0"  # The approved bind, spelled as the plan spells it.

    def ceremony(self, *, opened=True):
        """The descriptor holding the ceremony lock, as `InstalledPairMaterial.exclusive` holds it."""
        staging = self.cross / "staging"
        staging.mkdir(mode=0o700, exist_ok=True)
        lock = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(self.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if opened:
            self.open = JournalOpenings(self.peer_.journal).open("S").opening_id
        return lock

    @staticmethod
    def close(descriptor):
        try:
            os.close(descriptor)
        except OSError:
            pass

    open = "0" * 32

    def borrow(self, lock, spec=None):
        return borrow_listener(self.cross, spec or self.spec, self.open, lock, monotonic() + 10)

    def served(self):
        """Whether the listener itself takes the next connection: it occupies one of its handshake places."""
        free = self.peer_.transport._unauthenticated
        with socket.create_connection(self.address, timeout=5):
            deadline = monotonic() + 3
            while monotonic() < deadline:
                if free._value < 16:
                    return True
                sleep(0.01)
        return False

    def test_the_borrower_accepts_on_the_same_port_and_the_listener_resumes(self):
        self.assertTrue(self.served())
        with self.borrow(self.ceremony()) as (listener, loan):
            self.assertEqual(self.address, listener.getsockname()[:2])
            dialled = self.silent(self.address)
            self.assertTrue(select.select([listener], [], [], 5)[0])
            accepted, _ = listener.accept()
            with accepted:
                accepted.sendall(b"pairing")
                self.assertEqual(b"pairing", dialled.recv(16))
            self.assertEqual([], select.select([loan], [], [], 0)[0], "the loan is still on")
        self.assertTrue(self.served(), "the listener did not take its port back")

    def test_a_killed_borrower_gives_the_port_back(self):
        lock = self.ceremony()
        code = ("import sys,time;sys.path.insert(0,sys.argv[1])\n"
                "from floati.cross_channel import borrow_listener\n"
                "with borrow_listener(sys.argv[2],sys.argv[3],sys.argv[5],int(sys.argv[4]),time.monotonic()+10):\n"
                "  print('lent',flush=True);time.sleep(60)\n")
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(Path(listen.__file__).parents[1]), str(self.cross),
                               self.spec, str(lock), self.open], stdout=subprocess.PIPE, pass_fds=(lock,)) as borrower:
            try:
                self.assertEqual(b"lent\n", borrower.stdout.readline())
            finally:
                os.kill(borrower.pid, signal.SIGKILL)
            borrower.wait(timeout=10)
        self.assertTrue(self.served())

    def refused(self, lock, spec=None):
        with self.assertRaises(ProtocolRefusal) as refused:
            with self.borrow(lock, spec):
                self.fail("the port was lent")
        self.assertEqual("cross_pair_port_unavailable", refused.exception.code)
        self.assertTrue(self.served(), "a refused request stopped the listener")

    def test_only_the_open_ceremony_that_holds_the_lock_may_borrow(self):
        staging = self.cross / "staging"
        staging.mkdir(mode=0o700, exist_ok=True)
        idle = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(self.close, idle)
        with self.subTest("nobody holds the lock"):
            self.refused(idle)
        other = os.open(self.cross, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(self.close, other)
        lock = self.ceremony(opened=False)
        with self.subTest("the named ceremony is not open"):
            self.refused(lock)
        self.open = JournalOpenings(self.peer_.journal).open("S").opening_id
        with self.subTest("another process holds the lock"):
            self.refused(idle)
        with self.subTest("the lock is on another directory"):
            self.refused(other)
        with self.subTest("an address that is not an approved bind"):
            self.refused(lock, "127.0.0.2:9")
        with self.borrow(lock):
            with self.subTest("one loan at a time"), self.assertRaises(ProtocolRefusal):
                with self.borrow(lock):
                    self.fail("lent twice")

    def test_stopping_wins_over_a_loan_at_once(self):
        with self.borrow(self.ceremony()) as (listener, loan):
            started = monotonic()
            self.stop.set()
            self.assertTrue(select.select([loan], [], [], 5)[0], "the borrower was not told")
            self.running.result(timeout=5)
            self.assertLess(monotonic() - started, 2)

    def test_a_loan_ends_at_its_cap_whatever_the_borrower_does(self):
        with mock.patch("floati.cross_channel._LOAN_SECONDS", 0.4):
            with self.borrow(self.ceremony()) as (listener, loan):
                self.assertTrue(select.select([loan], [], [], 5)[0], "the cap did not end the loan")
                listener.close()
                self.assertTrue(self.served())

    def test_a_loan_keeps_no_copy_of_the_ceremony_lock(self):
        lock = self.ceremony()
        with self.borrow(lock):
            os.close(lock)
            again = os.open(self.cross / "staging", os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(again)

    def test_a_pairing_takes_only_a_connection_to_the_address_the_person_chose(self):
        from contextlib import contextmanager, nullcontext

        from floati.cross_dial import DirectBind
        from floati.cross_pair_adapter import PairConnection

        try:
            anywhere = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
        except OSError:
            anywhere = None
        self.assertIsNotNone(anywhere, "this case needs a dual-stack loopback")
        held, loan = socket.socketpair()
        with anywhere, held, loan:
            anywhere.setblocking(False)
            port = anywhere.getsockname()[1]

            @contextmanager
            def lent(opening, selected, deadline):
                yield anywhere, loan, ("127.0.0.1", port)

            services = SimpleNamespace(pair_listener=lent, own_pair_carrier=lambda opening, stream: nullcontext())
            pairing = object.__new__(PairConnection)
            pairing.services, pairing.surface = services, SimpleNamespace(show_wait=lambda bound, deadline: None)
            with socket.create_connection(("::1", port), timeout=5) as other,\
                    socket.create_connection(("127.0.0.1", port), timeout=5) as chosen:
                accepted = pairing._accept_direct(None, DirectBind("127.0.0.1", port), monotonic() + 5)
                with accepted:
                    self.assertEqual(chosen.getsockname()[1], accepted.getpeername()[1])
                    self.assertEqual(b"", other.recv(1), "the other network's connection was kept")
                    channel = LanPairChannel(accepted, "S", Path("unused"), Path("unused"),
                                             SimpleNamespace(require=lambda: None))
                    self.assertEqual({"host": "127.0.0.1", "port": port}, channel.accepted_local_address())

    def test_a_local_send_is_still_answered_during_a_loan(self):
        from floati.cross_channel import request_local_send
        from floati.cross_session import ReceiptStatus, StreamOwners

        delivered = ReceiptStatus("delivered_remote", "remote-outbound-fixture", "rcpt-fixture")
        with mock.patch.object(StreamOwners, "submit", return_value=delivered) as submit, self.borrow(self.ceremony()):
            started = monotonic()
            for _ in range(3):
                self.assertEqual(delivered, request_local_send(self.cross, "send", "d" * 32, "remote-outbound-fixture",
                                                               "sender", monotonic() + 5))
            self.assertLess(monotonic() - started, 3)
        self.assertEqual(3, submit.call_count)

    def test_lent_descriptors_are_never_inherited(self):
        received = []
        real = os.set_inheritable

        def note(descriptor, inheritable):
            received.append(inheritable)
            real(descriptor, inheritable)

        with mock.patch.object(os, "set_inheritable", note), self.borrow(self.ceremony()) as (listener, _):
            self.assertEqual([False, False], received)  # The listener's copy of the lock, then the lent socket.
            self.assertFalse(os.get_inheritable(listener.fileno()))

    def test_an_existing_peer_that_dials_the_lent_port_cannot_become_the_new_machine(self):
        from floati.cross_pair import _Exchange
        with self.borrow(self.ceremony()) as (listener, _):
            with socket.create_connection(self.address, timeout=5) as existing:
                existing.sendall(b"\x03" + bytes(63))  # An ordinary dial's first 64 bytes.
                self.assertTrue(select.select([listener], [], [], 5)[0])
                accepted, _ = listener.accept()
                accepted.setblocking(True)
                channel = LanPairChannel(accepted, "S", Path("unused"), Path("unused"),
                                         SimpleNamespace(require=lambda: None))
                with accepted, self.assertRaises((ProtocolRefusal, ValueError, EOFError)):
                    _Exchange(channel, monotonic() + 5, monotonic).receive("contribute", "policy", "cert_der",
                                                                          "desc_digest", "nonce")
        self.assertTrue(self.served())
