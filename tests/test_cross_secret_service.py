"""The Secret Service client against a fake bus: every ending it can name, and every reply it must distrust.

The bus below encodes and decodes D-Bus itself, so an error shared with the client cannot hide here.
"""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from floati import cross_keystore, cross_optin, cross_secret_service as client
from floati.cli import main
from floati.cross_keystore import _ReadServer, ReadOutcome, SecretServiceStore, WriteOutcome
from floati.errors import ProtocolRefusal
from floati.root import FloatiRoot
from tests.temp_roots import REAL_TEMP_ROOT


ROOT = "/org/freedesktop/secrets"
LOGIN = ROOT + "/collection/login"
ITEM = LOGIN + "/7"
SECRET = b"dGhyb3dhd2F5LXNlY3JldA=="
# What the client may ask of the service. Prompt and Unlock are not here.
ALLOWED = {"SearchItems", "OpenSession", "GetSecret", "ReadAlias", "CreateItem", "SetSecret", "Delete", "Get"}


def pad(data, boundary):
    return data + b"\0" * (-len(data) % boundary)


def text(value):
    return struct.pack("<I", len(value.encode())) + value.encode() + b"\0"


def blob(value):
    return struct.pack("<I", len(value)) + value


def array(items):
    body = b""
    for item in items:
        body = pad(body, 4) + text(item)
    return struct.pack("<I", len(body)) + body


def message(kind, serial, reply_to, sender, signature="", body=b"", error=None, order=b"l"):
    fields = [(5, b"u", struct.pack("<I", reply_to)), (7, b"s", text(sender))]
    if error:
        fields.append((4, b"s", text(error)))
    if signature:
        fields.append((8, b"g", bytes((len(signature),)) + signature.encode() + b"\0"))
    header = b""
    for code, form, value in fields:
        header = pad(header, 8) + bytes((code, 1)) + form + b"\0" + value
    start = order + bytes((kind, 0, 1)) + struct.pack("<III", len(body), serial, len(header))
    return pad(start + header, 8) + body


class FakeBus:
    """One session bus with one Secret Service. `reply` can replace any answer."""

    def __init__(self, directory):
        self.path = str(directory / "bus")
        self.items = {}  # path -> [locked, secret]
        self.slots = {}  # path -> slot, where it is not the sentinel
        self.collection_locked = False
        self.prompts = False  # A locked change names a prompt instead of answering IsLocked.
        self.default = LOGIN
        self.owner_uid = os.getuid()
        self.service = ":1.5"  # The unique name that owns the service's name.
        self.calls, self.bodies = [], []
        self.reply = lambda member, serial, normal: normal
        self.after = lambda member: None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.listener.shutdown(socket.SHUT_RDWR) if sys.platform == "linux" else None
        self.listener.close()

    def serve(self):
        while True:
            try:
                stream, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.converse, args=(stream,), daemon=True).start()

    def converse(self, stream):
        with stream:
            try:
                self.session(stream)
            except (OSError, struct.error):
                pass

    def exactly(self, stream, size):
        data = b""
        while len(data) < size:
            part = stream.recv(size - len(data))
            if not part:
                raise OSError
            data += part
        return data

    def session(self, stream):
        line = b""
        while not line.endswith(b"\r\n"):
            line += self.exactly(stream, 1)
        assert line == b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n", line
        stream.sendall(b"OK 0123456789abcdef\r\n")
        assert self.exactly(stream, 7) == b"BEGIN\r\n"
        while True:
            first = self.exactly(stream, 16)
            _, kind, flags, version, size, serial, extent = struct.unpack("<cBBBIII", first)
            fields = self.exactly(stream, extent + (-extent % 8))
            body = self.exactly(stream, size)
            names = re.findall(rb"([\x01-\x09])\x01([osgu])\x00....([A-Za-z0-9_./:]*)\x00", fields, re.S)
            header = {code[0]: value.decode() for code, _, value in names}
            member = header[3]
            self.calls.append((header[6], header[1], member))
            self.bodies.append(body)
            answer = self.reply(member, serial, self.normal(member, header[1], serial, body))
            self.after(member)
            if answer is None:
                return
            for part in answer if isinstance(answer, list) else [answer]:
                if callable(part):
                    part()
                else:
                    stream.sendall(part)

    def ok(self, serial, signature="", body=b"", sender=None):
        return message(2, serial, serial, sender or self.service, signature, body)

    def error(self, serial, name):
        return message(3, serial, serial, self.service, error=name)

    @staticmethod
    def sent(body):
        """The value inside the (oayays) secret of a CreateItem or SetSecret body."""
        session = (ROOT + "/session/s1").encode() + b"\0"
        at = body.index(session) + len(session)
        at += -at % 4
        assert struct.unpack_from("<I", body, at)[0] == 0, "a plain session has no parameters"
        size = struct.unpack_from("<I", body, at + 4)[0]
        return body[at + 8:at + 8 + size]

    @staticmethod
    def slot(body):
        """The slot attribute named in a SearchItems or CreateItem body."""
        at = body.index(b"slot\0") + 5
        at += -at % 4
        return body[at + 4:at + 4 + struct.unpack_from("<I", body, at)[0]].decode()

    def matching(self, slot):
        return {path: item for path, item in self.items.items() if self.slots.get(path, "sentinel") == slot}

    def normal(self, member, path, serial, body):
        bus = "org.freedesktop.DBus"
        if member == "Hello":
            return self.ok(serial, "s", text(":1.9"), bus)
        if member == "StartServiceByName":
            return self.ok(serial, "u", struct.pack("<I", 2), bus)
        if member == "GetNameOwner":
            return self.ok(serial, "s", text(self.service), bus)
        if member == "GetConnectionUnixUser":
            return self.ok(serial, "u", struct.pack("<I", self.owner_uid), bus)
        if member == "SearchItems":
            found = self.matching(self.slot(body))
            open_, shut = ([p for p, (locked, _) in found.items() if locked is state] for state in (False, True))
            return self.ok(serial, "aoao", pad(array(open_), 4) + array(shut))
        if member == "OpenSession":
            return self.ok(serial, "vo", pad(b"\x01s\0", 4) + pad(text(""), 4) + text(ROOT + "/session/s1"))
        if member == "ReadAlias":
            return self.ok(serial, "o", text(self.default))
        if member == "Get":
            asked = text("org.freedesktop.Secret.Collection")
            assert (path, body) == (self.default, pad(asked, 4) + text("Locked")), (path, body)
            return self.ok(serial, "v", pad(b"\x01b\0", 4) + struct.pack("<I", self.collection_locked))
        if member == "GetSecret":
            locked, value = self.items[path]
            if locked:
                return self.error(serial, "org.freedesktop.Secret.Error.IsLocked")
            return self.ok(serial, "(oayays)", pad(pad(pad(text(ROOT + "/session/s1"), 4) + blob(b"") + blob(value), 4)
                                                   + text("text/plain"), 1))
        if member == "SetSecret":
            if self.items[path][0]:
                return self.error(serial, "org.freedesktop.Secret.Error.IsLocked")
            self.items[path][1] = self.sent(body)
            return self.ok(serial)
        if member == "CreateItem":
            if self.collection_locked and not self.prompts:
                return self.error(serial, "org.freedesktop.Secret.Error.IsLocked")
            if self.collection_locked:
                return self.ok(serial, "oo", pad(text("/"), 4) + text(ROOT + "/prompt/p1"))
            created = next(name for name in map((LOGIN + "/%d").__mod__, range(7, 99)) if name not in self.items)
            self.items[created], self.slots[created] = [False, self.sent(body)], self.slot(body)
            return self.ok(serial, "oo", pad(text(created), 4) + text("/"))
        if member == "Delete":
            if self.items[path][0] and not self.prompts:
                return self.error(serial, "org.freedesktop.Secret.Error.IsLocked")
            if self.items[path][0]:
                return self.ok(serial, "o", text(ROOT + "/prompt/p1"))
            del self.items[path]
            return self.ok(serial, "o", text("/"))
        return self.error(serial, "org.freedesktop.DBus.Error.UnknownMethod")


class ClientCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.bus = FakeBus(self.directory)
        self.addCleanup(self.bus.close)
        if sys.platform != "linux":
            # The client runs only on Linux. Elsewhere only the kernel's peer lookup differs.
            patcher = patch.object(client.Connection, "_peer", lambda connection: os.getuid())
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_client(self, verb, value=b"", path=None):
        sink = io.BytesIO()
        code = client.run([path or self.bus.path, verb, "a" * 64, "sentinel"], io.BytesIO(value), sink)
        self.assertLessEqual({member for owner, _, member in self.bus.calls if owner != "org.freedesktop.DBus"}, ALLOWED)
        return code, sink.getvalue()

    def lock(self, state=True):
        self.bus.collection_locked = state
        for item in self.bus.items.values():
            item[0] = state

    def members(self):
        return [member for _, _, member in self.bus.calls]


class EndingTests(ClientCase):
    def test_each_state_of_the_store_has_its_own_answer(self):
        other = LOGIN + "/8"
        for items, code, value in (
                ({}, client.ABSENT, b""), ({ITEM: [False, SECRET]}, client.OK, SECRET),
                ({ITEM: [True, SECRET]}, client.LOCKED, b""),
                ({ITEM: [False, SECRET], other: [False, SECRET]}, client.SEVERAL, b""),
                ({ITEM: [False, SECRET], other: [True, SECRET]}, client.SEVERAL, b"")):
            with self.subTest(items=items):
                self.bus.items = items
                self.bus.calls.clear()
                self.assertEqual((code, value), self.run_client("read"))
                if code != client.OK:
                    self.assertNotIn("GetSecret", self.members())

    def test_a_write_creates_once_in_the_default_collection_then_replaces_in_place(self):
        self.assertEqual((client.OK, b""), self.run_client("write", SECRET))
        self.assertIn((":1.5", LOGIN, "CreateItem"), self.bus.calls)
        self.assertEqual({ITEM: [False, SECRET]}, self.bus.items)
        self.bus.items[ITEM][1] = b"old"
        self.bus.calls.clear()
        self.assertEqual((client.OK, b""), self.run_client("write", SECRET))
        self.assertIn((":1.5", ITEM, "SetSecret"), self.bus.calls)
        self.assertNotIn("CreateItem", self.members())
        self.assertEqual({ITEM: [False, SECRET]}, self.bus.items)

    def test_a_write_never_makes_a_collection_or_uses_one_that_dies_with_the_session(self):
        for default in ("/", ROOT + "/collection/session", ROOT + "/aliases/default"):
            with self.subTest(default=default):
                self.bus.default = default
                self.assertEqual(client.UNREACHABLE, self.run_client("write", SECRET)[0])
                self.assertNotIn("CreateItem", self.members())

    def test_nothing_found_is_absence_only_in_a_store_that_says_it_is_open(self):
        def answers(value):
            return lambda member, serial, normal: value(serial) if member == "Get" else normal

        bus = self.bus
        said = lambda data, form="v": lambda serial: bus.ok(serial, form, data)
        for name, locked, reply, code in (
                ("open", False, None, client.ABSENT), ("locked", True, None, client.LOCKED),
                ("it refuses to say", False, lambda s: bus.error(s, "org.freedesktop.DBus.Error.UnknownProperty"),
                 client.UNREACHABLE),
                ("no answer", False, lambda s: None, client.UNREACHABLE),
                ("another type", False, said(pad(b"\x01u\0", 4) + struct.pack("<I", 0)), client.MALFORMED),
                ("neither yes nor no", False, said(pad(b"\x01b\0", 4) + struct.pack("<I", 2)), client.MALFORMED),
                ("more than it was asked", False, said(pad(b"\x01b\0", 4) + struct.pack("<II", 0, 0)), client.MALFORMED)):
            for verb in ("read", "write", "delete"):
                with self.subTest(store=name, verb=verb):
                    bus.items, bus.slots, bus.collection_locked = {}, {}, locked
                    bus.reply = answers(reply) if reply else lambda member, serial, normal: normal
                    bus.calls.clear()
                    done = code if name != "open" or verb == "read" else client.OK
                    self.assertEqual((done, b""), self.run_client(verb, SECRET))
                    self.assertEqual(name == "open" and verb == "write", bool(bus.items))
                    self.assertEqual(name == "open" and verb == "write", "CreateItem" in self.members())
        # A match needs no such question, and no default collection is no answer to it either.
        bus.reply, bus.collection_locked = lambda member, serial, normal: normal, False
        bus.items = {ITEM: [False, SECRET]}
        bus.calls.clear()
        self.assertEqual((client.OK, SECRET), self.run_client("read"))
        self.assertNotIn("Get", self.members())
        bus.items, bus.default = {}, "/"
        self.assertEqual(client.UNREACHABLE, self.run_client("read")[0])

    def test_a_store_that_locks_after_the_search_is_locked(self):
        def lock(member):
            if member == ("SearchItems" if items else "Get"):  # The last question before the change.
                self.bus.collection_locked = True
                for item in self.bus.items.values():
                    item[0] = True

        self.bus.after = lock
        # A named prompt is never run, but nothing shows that it cannot finish later: that change is unresolved.
        for verb, items, prompts, code in (
                ("read", {ITEM: [False, SECRET]}, False, client.LOCKED),
                ("write", {ITEM: [False, b"old"]}, False, client.LOCKED),
                ("write", {}, False, client.LOCKED), ("delete", {ITEM: [False, b"old"]}, False, client.LOCKED),
                ("write", {}, True, client.UNRESOLVED), ("delete", {ITEM: [False, b"old"]}, True, client.UNRESOLVED)):
            with self.subTest(verb=verb, items=items, prompts=prompts):
                self.bus.items, self.bus.prompts = items, prompts
                self.bus.collection_locked = False
                before = {path: value for path, (_, value) in items.items()}
                self.assertEqual((code, b""), self.run_client(verb, SECRET))
                self.assertEqual(before, {path: value for path, (_, value) in self.bus.items.items()})

    def test_a_delete_is_done_only_without_a_prompt(self):
        self.bus.items = {ITEM: [False, SECRET]}
        self.assertEqual(client.OK, self.run_client("delete")[0])
        self.assertEqual({}, self.bus.items)
        self.assertEqual(client.OK, self.run_client("delete")[0])
        self.bus.items = {ITEM: [True, SECRET]}
        self.assertEqual(client.LOCKED, self.run_client("delete")[0])


class DistrustTests(ClientCase):
    """A reply that is not exactly the expected one never becomes a state."""

    def answer(self, member, make):
        self.bus.reply = lambda name, serial, normal: make(serial, normal) if name == member else normal

    def test_malformed_replies_to_a_search_name_no_state(self):
        bus = self.bus
        paths = array([ITEM])
        many = array([LOGIN + "/%d" % index for index in range(17)])
        empty = array([])
        cases = {
            "wrong signature": lambda s, n: bus.ok(s, "ao", empty),
            "wrong signature over a readable body": lambda s, n: bus.ok(s, "asas", empty + empty),
            "big-endian": lambda s, n: b"B" + n[1:],
            "wrong protocol version": lambda s, n: n[:3] + b"\2" + n[4:],
            "body larger than the bound": lambda s, n: n[:4] + struct.pack("<I", 1 << 30) + n[8:],
            "header larger than the bound": lambda s, n: n[:12] + struct.pack("<I", 1 << 20) + n[16:],
            "array past the end": lambda s, n: bus.ok(s, "aoao", struct.pack("<II", 400, 0)),
            "text past the end": lambda s, n: bus.ok(s, "aoao", struct.pack("<II", 8, 900) + b"/ab\0" + empty),
            "text without its end": lambda s, n: bus.ok(s, "aoao", paths[:-1] + b"x" + empty),
            "not a path": lambda s, n: bus.ok(s, "aoao", pad(array(["../etc"]), 4) + empty),
            "an item outside the store": lambda s, n: bus.ok(s, "aoao", pad(array(["/other/item"]), 4) + empty),
            "bytes left over": lambda s, n: bus.ok(s, "aoao", empty + empty + b"\0\0\0\0"),
            "another sender": lambda s, n: [bus.ok(s, "aoao", empty + empty, ":1.6")] * 40,
            "a reply to another call": lambda s, n: [message(2, 7, s + 1, ":1.5", "aoao", empty + empty)] * 40,
            "a flood of signals": lambda s, n: [message(4, 7, s, ":1.5")] * 40,
            "an unknown error": lambda s, n: bus.error(s, "org.example.Surprise"),
        }
        for name, make in cases.items():
            with self.subTest(reply=name):
                self.answer("SearchItems", make)
                self.assertEqual((client.MALFORMED, b""), self.run_client("read"))
        self.answer("SearchItems", lambda s, n: bus.ok(s, "aoao", pad(many, 4) + empty))
        self.assertEqual((client.SEVERAL, b""), self.run_client("read"))

    def test_a_secret_for_another_session_or_past_the_bound_is_not_returned(self):
        def secret(session, value, parameters=b""):
            return pad(pad(text(session), 4) + pad(blob(parameters), 4) + blob(value), 4) + text("text/plain")

        self.bus.items = {ITEM: [False, SECRET]}
        for name, body in (("session", secret(ROOT + "/session/s2", SECRET)), ("empty", secret(ROOT + "/session/s1", b"")),
                           ("parameters", secret(ROOT + "/session/s1", SECRET, b"iv")),
                           ("large", secret(ROOT + "/session/s1", b"x" * (128 * 1024 + 1)))):
            with self.subTest(reply=name):
                self.answer("GetSecret", lambda s, n: self.bus.ok(s, "(oayays)", body))
                self.assertEqual((client.MALFORMED, b""), self.run_client("read"))

    def test_a_change_that_was_sent_and_not_answered_is_unresolved(self):
        for verb, items, member in (("write", {}, "CreateItem"), ("write", {ITEM: [False, b"old"]}, "SetSecret"),
                                    ("delete", {ITEM: [False, b"old"]}, "Delete")):
            for name, make in (("closed", lambda s, n: None), ("half a reply", lambda s, n: [n[:20], self.hang_up]),
                               ("nonsense", lambda s, n: b"B" + n[1:])):
                with self.subTest(member=member, reply=name):
                    self.bus.items = {path: list(item) for path, item in items.items()}
                    self.answer(member, make)
                    self.assertEqual(client.UNRESOLVED, self.run_client(verb, SECRET)[0])

    @staticmethod
    def hang_up():
        raise OSError

    def test_a_silent_or_dripping_service_ends_inside_the_bound(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def drip(serial, normal):
            return [step for byte in normal[:40] for step in (bytes((byte,)), lambda: release.wait(0.05))]

        for name, make in (("silent", lambda s, n: [lambda: release.wait(5)]), ("drip", drip)):
            for verb, member, code in (("read", "SearchItems", client.UNREACHABLE), ("write", "CreateItem", client.UNRESOLVED)):
                bus = self.fresh_bus()
                with self.subTest(service=name, verb=verb), patch.object(client, "_SECONDS", 0.4):
                    bus.reply = lambda n, s, normal: make(s, normal) if n == member else normal
                    started = monotonic()
                    self.assertEqual(code, self.run_client(verb, SECRET, bus.path)[0])
                    self.assertLess(monotonic() - started, 2)

    def fresh_bus(self):
        folder = self.directory / f"b{len(os.listdir(self.directory))}"
        folder.mkdir()
        bus = FakeBus(folder)
        self.addCleanup(bus.close)
        return bus

    def test_only_this_users_bus_and_service_are_spoken_to(self):
        plain = self.directory / "file"
        plain.write_bytes(b"")
        link = self.directory / "link"
        link.symlink_to(self.bus.path)
        for path in (str(plain), str(link), str(self.directory / "missing")):
            with self.subTest(path=path):
                self.assertEqual((client.UNREACHABLE, b""), self.run_client("read", path=path))
        self.assertEqual([], self.bus.calls)
        with patch.object(client.Connection, "_peer", lambda connection: os.getuid() + 1):
            self.assertEqual((client.UNREACHABLE, b""), self.run_client("read"))
        self.assertEqual([], self.bus.calls)
        self.bus.owner_uid = os.getuid() + 1
        self.assertEqual((client.UNREACHABLE, b""), self.run_client("write", SECRET))
        self.assertNotIn("OpenSession", self.members())

    def test_no_service_on_the_bus_is_unreachable(self):
        self.answer("StartServiceByName", lambda s, n: message(3, s, s, "org.freedesktop.DBus", error="x.ServiceUnknown"))
        self.assertEqual((client.UNREACHABLE, b""), self.run_client("read"))


class DisableTests(ClientCase):
    """`cross disable` over the shipped adapter and client, with the store locking under it."""

    KEYS = {"anchor", "sentinel", "quota-migration"}

    def store(self, root):
        store = SecretServiceStore(root, Path(client.__file__), self.bus.path)

        def run(arguments, payload=b"", pass_fds=()):
            # The client's own code on the fake bus, without a process for each of several hundred calls.
            sink = io.BytesIO()
            code = client.run([self.bus.path, *arguments], io.BytesIO(payload), sink)
            return subprocess.CompletedProcess(arguments, code, sink.getvalue(), b"")

        def read(slot):
            done = run(("read", store.namespace, slot))
            return done.returncode, done.stdout

        store._run, store._read = run, read
        return store

    def cli(self, root, *arguments):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(["cross", *arguments, "--root", str(root.tenant_home)])
        return code, json.loads(out.getvalue())["evidence"]

    def attempt(self, lock_at):
        """Enable, then disable with the store locking right after its `lock_at`th search (0 is never)."""
        self.count = getattr(self, "count", 0) + 1
        home = self.directory / f"fleet-{self.count}"
        home.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(home)
        install = self.directory / f"install-{self.count}"
        (install / ".floati-install").mkdir(mode=0o700, parents=True)
        self.bus.items, self.bus.slots, self.bus.collection_locked = {}, {}, False

        def backend(root, kind, maintenance=False):
            store = self.store(root)
            effects = cross_optin.InstalledInventory(root, store, install)
            effects.unit_directories = (self.directory / "units",)
            return store, effects

        searches, deletes = [], []

        def lock(member):
            if member == "Delete":
                deletes.append(len(searches))
            if member == "SearchItems":
                searches.append(member)
                if len(searches) == lock_at:
                    self.lock()

        with patch.object(cross_optin, "open_backend", backend), patch.object(cross_optin, "confirm", return_value=True):
            code, evidence = self.cli(root, "enable")
            self.assertEqual(0, code, evidence)
            self.assertLessEqual({"anchor", "sentinel"}, set(self.bus.slots.values()))
            self.bus.after = lock
            first = self.cli(root, "disable")
            self.bus.after = lambda member: None
            left = {self.bus.slots[path] for path in self.bus.items} & self.KEYS
            again = None
            if first[0] != 0:
                self.lock(False)
                store = self.store(root)
                with store.maintenance() as grant:
                    for slot in store.intent_slots():
                        store.repair_intent(slot, grant)
                again = self.cli(root, "disable")
        return (len(searches), deletes), first, left, again, {self.bus.slots[path] for path in self.bus.items} & self.KEYS

    def test_enable_stops_at_a_locked_store_before_it_asks_in_a_new_folder_and_a_used_one(self):
        """Whoever comes in over SSH often has a locked keyring."""
        home, install = self.directory / "fleet-new", self.directory / "install-new"
        home.mkdir(mode=0o700)
        (install / ".floati-install").mkdir(mode=0o700, parents=True)
        root = FloatiRoot.open_direct_home(home)

        def backend(root, kind, maintenance=False):
            store = self.store(root)
            effects = cross_optin.InstalledInventory(root, store, install)
            effects.unit_directories = (self.directory / "units",)
            return store, effects

        locked = (20, "The key store of this machine is locked.",
                  f"Unlock it, then run this again: floati cross enable --root {home}")

        before = sorted(self.directory.rglob("*"))
        self.lock()
        with patch.object(cross_optin, "open_backend", backend),\
                patch.object(cross_optin, "confirm", return_value=True) as confirm:
            code, evidence = self.cli(root, "enable")
            self.assertEqual(locked, (code, evidence["detail"], evidence["remedy"]))
            confirm.assert_not_called()
            self.assertEqual((before, {}), (sorted(self.directory.rglob("*")), self.bus.items))
            self.lock(False)
            code, evidence = self.cli(root, *shlex.split(evidence["remedy"].rpartition(": ")[2])[2:3])
            self.assertEqual((0, "enabled"), (code, evidence["state"]), evidence)
            confirm.assert_called_once()

            # The same in a folder that was on before: its marker is there, and nothing else.
            self.assertEqual((0, "complete"), (lambda done: (done[0], done[1]["state"]))(self.cli(root, "disable")))
            self.assertEqual({"provenance"}, {self.bus.slots[path] for path in self.bus.items})
            before = sorted(self.directory.rglob("*"))
            self.lock()
            code, evidence = self.cli(root, "enable")
            self.assertEqual(locked, (code, evidence["detail"], evidence["remedy"]))
            self.assertEqual(before, sorted(self.directory.rglob("*")))
            confirm.assert_called_once()

    def test_disable_never_reports_complete_while_a_key_is_left_behind(self):
        (total, deletes), (code, evidence), left, _, _ = self.attempt(0)
        self.assertEqual((0, "complete", set()), (code, evidence["state"], left), evidence)
        # Right before each delete is sent, right after it lands, and at the start and the middle.
        # FLOATI_TEST_EVERY_LOCK=1 locks after every search instead.
        points = {1, total // 2, *deletes, *(at + 1 for at in deletes)}
        if os.environ.get("FLOATI_TEST_EVERY_LOCK") == "1":
            points = range(1, total + 1)
        overtaken = 0
        for lock_at in sorted(points):
            with self.subTest(lock_at=lock_at, of=total):
                _, (code, evidence), left, again, remaining = self.attempt(lock_at)
                if left:
                    overtaken += 1
                    self.assertEqual((35, "pending"), (code, evidence["state"]), (left, evidence))
                    # Once the store is open again, the same command finishes the job.
                    self.assertEqual((0, "complete", set()), (again[0], again[1]["state"], remaining), again)
        self.assertGreaterEqual(overtaken, len(deletes), "the store never locked while a key was still there")


class AdapterCase(ClientCase):
    """A root, and the shipped adapter with the shipped client file."""

    def setUp(self):
        super().setUp()
        home = self.directory / "fleet"
        home.mkdir(mode=0o700)
        self.root = FloatiRoot.open_direct_home(home)
        self.shipped = Path(client.__file__)
        self.store = SecretServiceStore(self.root, self.helper(), self.bus.path)
        self.addCleanup(lambda: self.store._reads and self.store._reads.close())

    def helper(self):
        if sys.platform == "linux":
            return self.shipped
        # The same file, with the one kernel call that this platform spells differently.
        path = self.directory / "client.py"
        path.write_text("import os, sys\nspace = {'__name__': 'client'}\n"
                        f"exec(compile(open({str(self.shipped)!r}).read(), 'client', 'exec'), space)\n"
                        "space['Connection']._peer = lambda connection: os.getuid()\n"
                        "os._exit(space['run'](sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer))\n", encoding="utf-8")
        return path


class OneProcessPerCommandTests(AdapterCase):
    """Reads share one client process. Each is still a new search with the true answer of its moment."""

    def process(self):
        return self.store._reads._process

    def test_each_read_is_the_truth_of_its_moment(self):
        first, second = (cross_keystore._wire(value).encode() for value in (b"first", b"second"))
        self.bus.items = {ITEM: [False, first]}
        self.assertEqual(b"first", self.store._lookup("sentinel").value)
        process = self.process()
        self.bus.items[ITEM][1] = second
        self.assertEqual(b"second", self.store._lookup("sentinel").value)
        self.lock()
        self.assertIs(ReadOutcome.LOCKED, self.store._lookup("sentinel").outcome)
        self.lock(False)
        self.assertEqual(b"second", self.store._lookup("sentinel").value)
        self.bus.items = {}
        self.assertIs(ReadOutcome.CONFIRMED_ABSENT, self.store._lookup("sentinel").outcome)
        self.assertIs(process, self.process(), "one process answered all five")
        self.assertEqual(5, self.members().count("SearchItems"))
        self.assertEqual(3, self.members().count("GetSecret"))

    def test_many_reads_open_one_session_and_a_new_service_gets_its_own(self):
        """The service keeps a session until its connection ends. Measured: 12,000 of them made a read five times slower."""
        self.bus.items = {ITEM: [False, cross_keystore._wire(b"kept").encode()]}
        for _ in range(5):
            self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        process = self.process()
        self.assertEqual(5, self.members().count("SearchItems"), "each read is still a new search")
        self.assertEqual(5, self.members().count("GetSecret"))
        self.assertEqual(1, self.members().count("OpenSession"))
        # Another service takes the name: its session is its own, and the old one is never named to it.
        self.bus.service = ":1.6"
        for _ in range(3):
            self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        self.assertIs(process, self.process())
        self.assertEqual(2, self.members().count("OpenSession"))
        self.assertEqual([":1.5", ":1.6"], [owner for owner, _, member in self.bus.calls if member == "OpenSession"])

    def test_a_session_the_service_no_longer_knows_is_unknown_once(self):
        self.bus.items = {ITEM: [False, cross_keystore._wire(b"kept").encode()]}
        self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        process = self.process()
        gone = "org.freedesktop.Secret.Error.NoSession"
        self.bus.reply = lambda member, serial, normal: self.bus.error(serial, gone) if member == "GetSecret" else normal
        self.assertIs(ReadOutcome.UNKNOWN, self.store._lookup("sentinel").outcome)
        self.assertIsNotNone(process.poll())
        self.bus.reply = lambda member, serial, normal: normal
        self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        self.assertEqual(2, self.members().count("OpenSession"))

    def test_a_store_that_vanishes_is_unknown_and_its_process_is_not_used_again(self):
        self.bus.items = {ITEM: [False, cross_keystore._wire(b"kept").encode()]}
        self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        process = self.process()
        self.bus.reply = lambda member, serial, normal: None if member == "SearchItems" else normal
        self.assertNotIn(self.store._lookup("sentinel").outcome, (ReadOutcome.PRESENT, ReadOutcome.CONFIRMED_ABSENT))
        self.assertIsNotNone(process.poll())
        self.assertIsNone(self.process())
        self.bus.reply = lambda member, serial, normal: normal
        self.assertEqual(b"kept", self.store._lookup("sentinel").value)
        self.assertIsNot(process, self.process())

    def test_any_fault_of_the_process_is_unknown_and_ends_it(self):
        answer = "bytes((10,))+bytes(4)"
        for name, body in (("silent", "time.sleep(60)"), ("gone", "sys.exit(0)"), ("half an answer", "out(b'\\x00\\x00')"),
                           ("too much", f"out({answer}+b'x')"), ("a value with a refusal", "out(bytes((10,0,0,0,1))+b'x')"),
                           ("a length past the bound", "out(bytes((0,255,0,0,0)))"), ("an unknown code", "out(bytes((99,))+bytes(4))"),
                           ("no question named", f"sys.stdout.buffer.write({answer}+bytes(64));sys.stdout.buffer.flush()")):
            with self.subTest(fault=name):
                fake = self.directory / "fake.py"
                fake.write_text("import sys,time\ndef out(b):\n"
                                "    sys.stdout.buffer.write(line.encode()+b);sys.stdout.buffer.flush()\n"
                                f"for line in sys.stdin:\n    {body}\n    time.sleep(60)\n", encoding="utf-8")
                store = SecretServiceStore(self.root, fake, self.bus.path)
                store.timeout = 1
                started = monotonic()
                self.assertIs(ReadOutcome.UNKNOWN, store._lookup("sentinel").outcome)
                self.assertLess(monotonic() - started, 5)
                self.assertIsNone(store._reads._process)

    def test_a_write_is_its_own_process_and_a_quiet_reader_is_replaced(self):
        self.store._lookup("sentinel")
        process, spawned, real = self.process(), [], subprocess.run

        def record(command, **options):
            spawned.append(command[6])
            return real(command, **options)

        with patch.object(cross_keystore.subprocess, "run", record):
            self.store._issue("sentinel", b"value")
            self.store._issue("sentinel", None)
        self.assertEqual(["write", "delete"], spawned)
        self.assertIs(process, self.process())
        self.store._reads.idle = 0
        self.store._lookup("sentinel")
        self.assertIsNot(process, self.process())
        self.assertIsNotNone(process.poll())

    def test_an_interrupted_read_never_answers_the_next_one(self):
        """Ctrl-C lands between the question and its answer. The next read asks about something else."""
        self.assertEqual(client.OK, self.store._run(("write", self.store.namespace, "sentinel"), b"throwaway").returncode)
        self.assertEqual(client.OK, self.store._read("sentinel")[0])
        for number in (1, 2):
            with self.subTest(interrupted_before_part=number):
                self.store._read("sentinel")
                process, exactly, calls = self.process(), self.store._reads._exactly, []

                def interrupted(reading, size, deadline):
                    calls.append(size)
                    if len(calls) == number:
                        select.select([process.stdout], [], [], 5)  # The answer is on its way or already here.
                        raise KeyboardInterrupt
                    return exactly(reading, size, deadline)

                with patch.object(self.store._reads, "_exactly", interrupted), self.assertRaises(KeyboardInterrupt):
                    self.store._read("sentinel")
                self.assertEqual((client.ABSENT, b""), self.store._read("another"), "it was given the last answer")
                self.assertIsNotNone(process.poll(), "the interrupted process was used again")
                self.assertEqual((client.OK, b"throwaway"), self.store._read("sentinel"))

    def test_an_answer_to_another_question_is_never_taken(self):
        """A stale answer is in the pipe. Its slot, its number or both differ from what is asked now."""
        old, new = (cross_keystore._wire(value).encode() for value in (b"older", b"newer"))
        # A name as long as the item's own, so that only a comparison can tell the two answers apart.
        for name, stale in (("another item, an earlier number", lambda number: b"%d anything\n" % (number - 1)),
                            ("this item, an earlier number", lambda number: b"%d sentinel\n" % (number - 1)),
                            ("another item, this number", lambda number: b"%d anything\n" % number)):
            with self.subTest(stale_answer=name):
                self.bus.items = {ITEM: [False, old]}
                self.store._read("sentinel")
                process = self.process()
                number = getattr(self.store._reads, "_number", 0) + 1
                process.stdin.write(stale(number))
                self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                self.bus.items = {ITEM: [False, new]}
                code, value = self.store._read("sentinel")
                self.assertTrue(code is None and value == b"", "an answer to another question was taken")
                self.assertIsNotNone(process.poll(), "the process was used again")
                self.assertTrue(self.store._read("sentinel") == (client.OK, new), "the next read was not the truth")

    def test_a_read_interrupted_at_any_step_never_yields_an_older_value(self):
        """Every line of one read in turn: one Ctrl-C, two quick ones, and a timeout with a Ctrl-C right behind it.

        The second lands as `_end` is called and before it does anything, so the process lives on with its answer.
        That covers the lines that take and free the lock, so an interruption that keeps it held must not hang a read.
        """
        old, new = (cross_keystore._wire(value).encode() for value in (b"older", b"newer"))
        watched = {_ReadServer.ask.__code__, _ReadServer._exactly.__code__}
        for name, first, twice in (("one Ctrl-C", KeyboardInterrupt, False), ("two", KeyboardInterrupt, True),
                                   ("a timeout and a Ctrl-C", TimeoutError, True)):
            step, survived = 0, 0
            while True:
                step += 1
                self.bus.items = {ITEM: [False, old]}
                self.assertTrue(self.store._read("sentinel") == (client.OK, old))
                reads, process, seen, raised = self.store._reads, self.process(), [], []
                end = reads._end

                def trace(frame, event, _):
                    if frame.f_code not in watched:
                        return None
                    if event == "line":
                        seen.append(1)
                        if len(seen) == step:
                            raised.append(1)
                            raise first
                    return trace

                def ending():
                    if twice and raised == [1]:
                        raised.append(2)
                        raise KeyboardInterrupt
                    end()

                before = sys.gettrace()
                with patch.object(reads, "_end", ending):
                    sys.settrace(trace)
                    try:
                        self.store._read("sentinel")
                    except (KeyboardInterrupt, TimeoutError):
                        pass
                    finally:
                        sys.settrace(before)
                if not raised:
                    break
                survived += process.poll() is None
                self.bus.items = {ITEM: [False, new]}
                code, value = self.store._read("sentinel")
                self.assertTrue((code, value) in ((client.OK, new), (None, b"")),
                                f"{name}, from step {step}: an older answer was taken")
                self.assertTrue(self.store._read("sentinel") == (client.OK, new), f"{name}, from step {step}: no recovery")
            self.assertGreater(step, 15, "the steps of a read were not driven")
            if twice:
                self.assertGreater(survived, 5, "no process outlived its interruption, so nothing was tested")

    def test_a_lock_that_another_thread_keeps_never_hangs_a_read_or_the_way_out(self):
        self.store._read("sentinel")
        reads, process, taken, leave = self.store._reads, self.process(), threading.Event(), threading.Event()
        reads._timeout = 0.5

        def keep():
            with reads._lock:
                taken.set()
                leave.wait(20)

        keeper = threading.Thread(target=keep, daemon=True)
        keeper.start()
        self.addCleanup(keeper.join, 20)
        self.addCleanup(leave.set)
        self.assertTrue(taken.wait(5))
        started = monotonic()
        self.assertEqual((None, b""), self.store._read("sentinel"))
        reads.close()
        self.assertLess(monotonic() - started, 3)
        self.assertIsNotNone(process.poll(), "the reading process was left running")

    def test_a_close_beside_another_threads_read_ends_that_read_unknown(self):
        """`close` does not wait for the lock for ever, so it can end the process under a read that is still waiting."""
        self.store._read("sentinel")
        reads, answered, errors = self.store._reads, [], []
        waiting, exactly = threading.Event(), reads._exactly

        def entered(*arguments):
            waiting.set()
            return exactly(*arguments)

        speak = threading.Event()
        self.addCleanup(speak.set)
        self.bus.reply = lambda member, serial, normal: speak.wait(20) and normal  # The store says nothing for now.

        def read():
            try:
                answered.append(reads.ask("sentinel"))
            except BaseException as error:
                errors.append(type(error).__name__)

        with patch.object(reads, "_exactly", entered):
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            self.assertTrue(waiting.wait(5))
            sleep(0.1)
            reads._timeout = 0.2
            reads.close()
            reader.join(20)
        self.assertEqual(([(None, b"")], []), (answered, errors))

    def test_a_read_interrupted_while_its_process_starts_is_followed_by_a_good_one(self):
        started = subprocess.Popen

        def interrupted(*arguments, **options):
            started(*arguments, **options).kill()
            raise KeyboardInterrupt

        with patch.object(subprocess, "Popen", interrupted), self.assertRaises(KeyboardInterrupt):
            self.store._read("sentinel")
        self.assertEqual((client.ABSENT, b""), self.store._read("sentinel"))

    def test_ctrl_c_and_a_closed_terminal_leave_the_cleanup_a_store_it_can_read(self):
        """A terminal signals its whole process group. The command cleans up after one, and that reads the store."""
        for number in (signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=number.name):
                script = ("import os,signal,sys,time\nfrom pathlib import Path\nfrom floati.root import FloatiRoot\n"
                          "from floati.cross_keystore import SecretServiceStore as S\n"
                          "s=S(FloatiRoot.open_direct_home(Path(sys.argv[1])),Path(sys.argv[2]),sys.argv[3])\n"
                          "s._lookup('sentinel')\nnumber=int(sys.argv[4])\nsignal.signal(number,lambda *_:None)\n"
                          "os.killpg(0,number)\ntime.sleep(0.3)\nprint(s._lookup('sentinel').outcome.value)\n")
                done = subprocess.run([sys.executable, "-B", "-c", script, str(self.root.tenant_home),
                                       str(self.store.helper), self.bus.path, str(int(number))],
                                      cwd=Path(client.__file__).parents[1], start_new_session=True, timeout=30,
                                      stdout=subprocess.PIPE)
                self.assertEqual(ReadOutcome.CONFIRMED_ABSENT.value, done.stdout.decode().strip())

    def test_the_process_ends_with_its_command_however_that_ends(self):
        code = ("import sys,os;sys.path.insert(0,sys.argv[1])\nfrom pathlib import Path\n"
                "from floati.cross_keystore import SecretServiceStore\nfrom floati.root import FloatiRoot\n"
                "s=SecretServiceStore(FloatiRoot.open_direct_home(Path(sys.argv[2])),Path(sys.argv[3]),sys.argv[4])\n"
                "s._lookup('sentinel');print(s._reads._process.pid,flush=True)\nexec(sys.argv[5])\n")
        for name, ending in (("returns", "pass"), ("raises", "raise SystemExit(3)"), ("exits hard", "os._exit(0)"),
                             ("is killed", "os.kill(os.getpid(),9)")):
            with self.subTest(command=name):
                done = subprocess.run((sys.executable, "-B", "-c", code, str(self.shipped.parents[1]),
                                       str(self.root.tenant_home), str(self.store.helper), self.bus.path, ending),
                                      capture_output=True, text=True, timeout=30)
                reader, deadline = int(done.stdout), monotonic() + 5
                while monotonic() < deadline:
                    try:
                        os.kill(reader, 0)
                    except ProcessLookupError:
                        break
                    sleep(0.02)
                else:
                    self.fail("the reading process outlived its command")


class AdapterTests(AdapterCase):
    """The shipped adapter over the client in its own process."""

    def test_a_locked_store_that_never_held_an_item_is_not_read_as_a_new_one(self):
        self.lock()
        self.assertIsNone(self.store.read(self.root))
        self.assertFalse(self.store.prove_unbound())
        self.assertIs(ReadOutcome.LOCKED, self.store.observe("sentinel").outcome)
        self.lock(False)
        self.assertEqual("never_established", self.store.read(self.root))
        self.assertTrue(self.store.prove_unbound())

    def test_a_locked_store_is_never_read_as_absence(self):
        marker = LOGIN + "/8"
        self.bus.items, self.bus.slots = {ITEM: [True, SECRET], marker: [True, SECRET]}, {marker: "provenance"}
        self.assertIsNone(self.store.read(self.root))
        self.assertIs(ReadOutcome.LOCKED, self.store.observe("sentinel").outcome)
        self.bus.items = {}
        self.assertEqual("never_established", self.store.read(self.root))
        self.assertIs(ReadOutcome.CONFIRMED_ABSENT, self.store.observe("sentinel").outcome)

    def test_a_removal_overtaken_by_a_lock_is_not_applied(self):
        self.assertIs(WriteOutcome.APPLIED, self.store.replace("sentinel", None, b"throwaway"))
        self.assertEqual(b"throwaway", self.store.observe("sentinel").value)
        stored = self.bus.items[ITEM][1]
        searches = []

        def lock_before_the_delete(member):
            searches.append(member) if member == "SearchItems" else None
            if len(searches) == 2:  # The adapter's own read was the first.
                self.lock()

        self.bus.after = lock_before_the_delete
        self.assertIs(WriteOutcome.UNKNOWN, self.store.replace("sentinel", b"throwaway", None))
        self.assertEqual(stored, self.bus.items[ITEM][1])
        self.assertEqual("disputed", self.store.intent_directory.observe())
        self.bus.after = lambda member: None
        self.lock(False)
        with self.store.maintenance() as grant:
            self.assertEqual(b"throwaway", self.store.repair_intent("sentinel", grant).value)

    def test_the_secret_is_only_on_stdin_and_errors_are_silent(self):
        real, seen = subprocess.run, []

        def record(command, **options):
            result = real(command, **options)
            seen.append((command, options, result))
            return result

        with patch.object(cross_keystore.subprocess, "run", record):
            self.store._issue("sentinel", b"throwaway-secret")
            self.lock()
            self.store._issue("sentinel", b"throwaway-secret")
            self.bus.reply = lambda member, serial, normal: b"throwaway-secret" * 4 if member == "SearchItems" else normal
            self.assertIs(cross_keystore._KILLED, self.store._issue("sentinel", b"throwaway-secret"))
        self.assertEqual([client.OK, client.LOCKED, client.MALFORMED], [result.returncode for _, _, result in seen])
        wire = cross_keystore._wire(b"throwaway-secret").encode()
        for command, options, result in seen:
            outside = repr((command, sorted(options["env"].items()))).encode()
            for form in (wire, b"throwaway-secret"):
                self.assertNotIn(form, outside)
            self.assertEqual((wire, b"", b""), (options["input"], result.stdout, result.stderr))
            self.assertEqual((sys.executable, "-I", "-S", "-B"), command[:4])

    def test_only_the_reviewed_client_out_of_others_reach_is_trusted(self):
        trusted = cross_keystore._trusted_client
        self.assertEqual(cross_keystore._CLIENT_SHA256, sha256(self.shipped.read_bytes()).hexdigest(),
                         "the client changed: review it, then pin its new digest")
        folder = self.directory / "install"
        folder.mkdir(mode=0o755)
        copy = folder / "cross_secret_service.py"
        copy.write_bytes(self.shipped.read_bytes())
        copy.chmod(0o644)
        self.assertTrue(trusted(copy))
        for name, target, mode, restored in (("file", copy, 0o664, 0o644), ("folder", folder, 0o777, 0o755)):
            with self.subTest(writable=name):
                target.chmod(mode)
                self.assertFalse(trusted(copy))
                target.chmod(restored)
        link = folder / "link.py"
        link.symlink_to(copy)
        self.assertFalse(trusted(link))
        self.assertFalse(trusted(folder / "missing.py"))
        copy.write_bytes(self.shipped.read_bytes() + b"\n")
        self.assertFalse(trusted(copy))
        store = SecretServiceStore(self.root, copy, self.bus.path)
        with self.assertRaises(ProtocolRefusal) as refused:
            store.admit()
        self.assertEqual("helper_unqualified", refused.exception.admission)


if __name__ == "__main__":
    unittest.main()
