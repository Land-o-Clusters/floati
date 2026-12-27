"""One Secret Service item over the user's session bus. Its work runs only as its own process;
the adapter imports this file for the exit codes and nothing else.

    python3 -I -S -B cross_secret_service.py BUS (read | write | delete) TENANT SLOT
    python3 -I -S -B cross_secret_service.py BUS serve TENANT

`serve` answers many reads for one command: each line on stdin names a slot, and each answer is a new search.
It keeps no answer, ends with its input, and ends after anything unexpected.

It makes only the calls below, to the owner of org.freedesktop.secrets, and never calls Prompt or
Unlock. So nothing it does can put a dialog on anyone's screen: a locked store is an answer.
The value to write arrives on stdin and a value read leaves on stdout. Neither is ever in an argument,
the environment, a file or an error: a failure is an exit code and nothing else.

Who can read the secret on its way. The transfer is unencrypted (the service's `plain` session). The bus
is this user's own socket, so the bus daemon, the store, root and any process of this same user that
monitors the bus can see it. No other user can. secret-tool encrypts this one hop, but while the store is
unlocked any process of this user can simply ask it for the same item, so the set of accounts that can
learn a secret is the same. What differs: a bus capture made by this user or root now contains it.
"""
import os
import re
import socket
import stat
import struct
import sys
import time


SERVICE = "org.freedesktop.secrets"
_PATH = "/org/freedesktop/secrets"
_IFACE = "org.freedesktop.Secret."
_BUS = "org.freedesktop.DBus"
_PROPERTIES = "org.freedesktop.DBus.Properties"  # Read only, and only a collection's `Locked`.
_APPLICATION = "floati-cross"

# Exit codes. Anything else, including a crash, means nothing is known.
OK, ABSENT, LOCKED, SEVERAL, UNREACHABLE, UNRESOLVED, MALFORMED = 0, 10, 11, 12, 13, 14, 15

_MESSAGE_LIMIT = 256 * 1024
_FIELDS_LIMIT = 4096
_VALUE_LIMIT = 128 * 1024
_LINE_LIMIT = 512
_UNRELATED_LIMIT = 32  # Signals and other traffic skipped while one reply is awaited.
_ITEM_LIMIT = 16
_SECONDS = 8  # Below the adapter's own limit, after which it kills this process.

_OBJECT = re.compile(r"/|(?:/[A-Za-z0-9_]+)+\Z")
_UNIQUE = re.compile(r":[A-Za-z0-9._-]{1,254}\Z")
_QUESTION = re.compile(rb"([0-9]{1,19}) ([a-z0-9/-]{1,64})\n")
_COLLECTION = re.compile(_PATH + r"/collection/[A-Za-z0-9_]+\Z")
_ITEM = re.compile(_PATH + r"/collection/[A-Za-z0-9_]+/[A-Za-z0-9_]+\Z")


class Stop(Exception):
    """One classified ending. Its only content is the exit code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Refused(Exception):
    """The service answered a call with a D-Bus error."""

    def __init__(self, name):
        super().__init__(name)
        self.name = name


# -- the wire: little-endian, and only the types these calls use ------------------


def _pad(size, boundary):
    return -size % boundary


class _Writer:
    def __init__(self):
        self.data = bytearray()

    def align(self, boundary):
        self.data += bytes(_pad(len(self.data), boundary))
        return self

    def u32(self, value):
        self.align(4).data += struct.pack("<I", value)
        return self

    def string(self, value):
        raw = value.encode("utf-8")
        self.u32(len(raw)).data += raw + b"\0"
        return self

    def signature(self, value):
        raw = value.encode("ascii")
        self.data += bytes((len(raw),)) + raw + b"\0"
        return self

    def raw(self, value):
        self.u32(len(value)).data += value
        return self

    def array(self, boundary, fill):
        """An array whose elements `fill` writes. The length excludes the first element's padding."""
        self.u32(0)
        at = len(self.data) - 4
        self.align(boundary)
        start = len(self.data)
        fill()
        struct.pack_into("<I", self.data, at, len(self.data) - start)
        return self

    def strings(self, pairs):
        def fill():
            for key, value in pairs:
                self.align(8).string(key).string(value)

        return self.array(8, fill)


class _Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def take(self, size):
        end = self.at + size
        if end > len(self.data):
            raise Stop(MALFORMED)
        part = self.data[self.at:end]
        self.at = end
        return part

    def align(self, boundary):
        if any(self.take(_pad(self.at, boundary))):
            raise Stop(MALFORMED)

    def u32(self):
        self.align(4)
        return struct.unpack("<I", self.take(4))[0]

    def _text(self, size):
        raw = self.take(size)
        if self.take(1) != b"\0" or b"\0" in raw:
            raise Stop(MALFORMED)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise Stop(MALFORMED) from None

    def string(self):
        return self._text(self.u32())

    def path(self):
        value = self.string()
        if not _OBJECT.fullmatch(value):
            raise Stop(MALFORMED)
        return value

    def signature(self):
        return self._text(self.take(1)[0])

    def raw(self):
        return self.take(self.u32())

    def paths(self):
        size = self.u32()
        end, found = self.at + size, []
        if end > len(self.data):
            raise Stop(MALFORMED)
        while self.at < end:
            if len(found) == _ITEM_LIMIT:
                raise Stop(SEVERAL)
            found.append(self.path())
        if self.at != end:
            raise Stop(MALFORMED)
        return found

    def done(self):
        if self.at != len(self.data):
            raise Stop(MALFORMED)


# Header fields: code -> (signature, reader).
_FIELDS = {1: ("o", _Reader.path), 2: ("s", _Reader.string), 3: ("s", _Reader.string), 4: ("s", _Reader.string),
           5: ("u", _Reader.u32), 6: ("s", _Reader.string), 7: ("s", _Reader.string), 8: ("g", _Reader.signature),
           9: ("u", _Reader.u32)}
_CALL, _RETURN, _ERROR, _SIGNAL = 1, 2, 3, 4


class Connection:
    def __init__(self, path):
        self.deadline = time.monotonic() + _SECONDS
        self.serial = 0
        self.unique = None
        self.session = None  # (the service's unique name, its session): one for this connection.
        self.stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | getattr(socket, "SOCK_CLOEXEC", 0))
        try:
            info = os.lstat(path)
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise Stop(UNREACHABLE)
            self._bounded()
            self.stream.connect(path)
            if self._peer() != os.getuid():
                raise Stop(UNREACHABLE)
        except (OSError, Stop):
            self.stream.close()
            raise Stop(UNREACHABLE) from None

    def _peer(self):
        """The uid that owns the listening end, from the kernel."""
        size = struct.calcsize("3i")
        return struct.unpack("3i", self.stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]

    def _bounded(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout
        self.stream.settimeout(left)

    def _send(self, data):
        self._bounded()
        self.stream.sendall(data)

    def _receive(self, size):
        parts = bytearray()
        while len(parts) < size:
            self._bounded()
            part = self.stream.recv(size - len(parts))
            if not part:
                raise OSError
            parts += part
        return bytes(parts)

    def open(self):
        """Authenticate as this uid, by the kernel's word, then join the bus."""
        try:
            self._send(b"\0AUTH EXTERNAL " + str(os.getuid()).encode("ascii").hex().encode("ascii") + b"\r\n")
            line = bytearray()
            while not line.endswith(b"\r\n"):
                if len(line) == _LINE_LIMIT:
                    raise Stop(MALFORMED)
                line += self._receive(1)
            if not line.startswith(b"OK "):
                raise Stop(UNREACHABLE)
            self._send(b"BEGIN\r\n")
        except OSError:
            raise Stop(UNREACHABLE) from None
        name = self.bus("Hello", "s").string()
        if not _UNIQUE.fullmatch(name):
            raise Stop(MALFORMED)
        self.unique = name

    def bus(self, member, reply, signature="", body=b""):
        try:
            return self.call(_BUS, "/org/freedesktop/DBus", _BUS, member, reply, signature, body)
        except Refused:
            raise Stop(UNREACHABLE) from None

    def call(self, destination, path, interface, member, reply, signature="", body=b"", changes=False):
        """One call and its reply. A `changes` call that was sent but not answered is UNRESOLVED."""
        self.serial += 1
        out = _Writer()
        out.data += struct.pack("<cBBBII", b"l", _CALL, 0, 1, len(body), self.serial)

        def fields():
            for code, kind, value in ((1, "o", path), (2, "s", interface), (3, "s", member), (6, "s", destination)):
                out.align(8).data.append(code)
                out.signature(kind).string(value)
            if signature:
                out.align(8).data.append(8)
                out.signature("g").signature(signature)

        message = bytes(out.array(8, fields).align(8).data) + body
        if len(message) > _MESSAGE_LIMIT:
            raise Stop(MALFORMED)
        try:
            self._send(message)
            for _ in range(_UNRELATED_LIMIT):
                kind, header, data = self._message()
                if kind in (_RETURN, _ERROR) and header.get(5) == self.serial and header.get(7) == destination:
                    break
            else:
                raise Stop(MALFORMED)
            if kind == _ERROR:
                raise Refused(header.get(4, ""))
            if header.get(8, "") != reply:
                raise Stop(MALFORMED)
        except OSError:
            raise Stop(UNRESOLVED if changes else UNREACHABLE) from None
        except Stop:
            raise Stop(UNRESOLVED if changes else MALFORMED) from None
        return _Reader(data)

    def _message(self):
        first = self._receive(16)
        order, kind, _, version, size, serial, extent = struct.unpack("<cBBBIII", first)
        if (order != b"l" or version != 1 or not serial or extent > _FIELDS_LIMIT
                or kind not in (_CALL, _RETURN, _ERROR, _SIGNAL) or size > _MESSAGE_LIMIT):
            raise Stop(MALFORMED)
        reader = _Reader(first + self._receive(extent + _pad(extent, 8)))
        reader.at = 16
        header = {}
        while reader.at < 16 + extent:
            reader.align(8)
            code, signature = reader.take(1)[0], reader.signature()
            if code not in _FIELDS or code in header or signature != _FIELDS[code][0]:
                raise Stop(MALFORMED)
            header[code] = _FIELDS[code][1](reader)
        if reader.at != 16 + extent:
            raise Stop(MALFORMED)
        reader.align(8)
        return kind, header, self._receive(size)


# -- the store: one item, named by this root and slot ------------------------------


class Item:
    def __init__(self, connection, tenant, slot):
        self.connection = connection
        self.collection = None  # Where a new item would go, once a search found nothing and the store was open.
        self.attributes = (("service", _APPLICATION), ("slot", slot), ("tenant", tenant))
        # Bind the service to one connection of this same user. Starting it is the bus's own
        # activation, as for any client; a service started that way comes up locked.
        connection.bus("StartServiceByName", "u", "su", bytes(_Writer().string(SERVICE).u32(0).data))
        name = bytes(_Writer().string(SERVICE).data)
        self.owner = connection.bus("GetNameOwner", "s", "s", name).string()
        if not _UNIQUE.fullmatch(self.owner):
            raise Stop(MALFORMED)
        user = connection.bus("GetConnectionUnixUser", "u", "s", bytes(_Writer().string(self.owner).data)).u32()
        if user != os.getuid():
            raise Stop(UNREACHABLE)

    def _call(self, path, interface, member, reply, signature="", body=b"", changes=False):
        try:
            return self.connection.call(self.owner, path, _IFACE + interface, member, reply, signature, body, changes)
        except Refused as error:
            raise Stop(LOCKED if error.name == _IFACE + "Error.IsLocked" else MALFORMED) from None

    def _open_collection(self):
        """The default collection, which must exist and say that it is not locked. Anything else is no absence."""
        reply = self._call(_PATH, "Service", "ReadAlias", "o", "s", bytes(_Writer().string("default").data))
        collection = reply.path()
        reply.done()
        # "/" is no default collection. The session collection is memory only.
        if not _COLLECTION.fullmatch(collection) or collection == _PATH + "/collection/session":
            raise Stop(UNREACHABLE)
        try:
            reply = self.connection.call(self.owner, collection, _PROPERTIES, "Get", "v", "ss",
                                         bytes(_Writer().string(_IFACE + "Collection").string("Locked").data))
        except Refused:
            raise Stop(UNREACHABLE) from None  # It would not say.
        locked = reply.u32() if reply.signature() == "b" else None
        reply.done()
        if locked not in (0, 1):
            raise Stop(MALFORMED)
        if locked:
            raise Stop(LOCKED)
        return collection

    def find(self):
        """The one unlocked match, or None after a completed search with no match of either kind in an open store.

        A search in a locked store can find nothing as well, so the store is asked before that counts as absence.
        """
        reply = self._call(_PATH, "Service", "SearchItems", "aoao", "a{ss}",
                           bytes(_Writer().strings(self.attributes).data))
        unlocked, locked = reply.paths(), reply.paths()
        reply.done()
        if len(unlocked) + len(locked) > 1:
            raise Stop(SEVERAL)
        if locked:
            raise Stop(LOCKED)
        if not unlocked:
            self.collection = self._open_collection()
            return None
        if not _ITEM.fullmatch(unlocked[0]):
            raise Stop(MALFORMED)
        return unlocked[0]

    def _session(self):
        """This connection's one session with this owner of the name. The service keeps every session until the
        connection ends, and each one slows its next answers, so a listener's many reads must not each open one."""
        kept = self.connection.session
        if kept is not None and kept[0] == self.owner:
            return kept[1]
        reply = self._call(_PATH, "Service", "OpenSession", "vo", "sv",
                           bytes(_Writer().string("plain").signature("s").string("").data))
        if reply.signature() != "s" or reply.string() != "":
            raise Stop(MALFORMED)
        session = reply.path()
        reply.done()
        self.connection.session = self.owner, session
        return session

    def read(self):
        item = self.find()
        if item is None:
            raise Stop(ABSENT)
        session = self._session()
        reply = self._call(item, "Item", "GetSecret", "(oayays)", "o", bytes(_Writer().string(session).data))
        if reply.path() != session or reply.raw() != b"":
            raise Stop(MALFORMED)
        value = reply.raw()
        reply.string()
        reply.done()
        if not 0 < len(value) <= _VALUE_LIMIT:
            raise Stop(MALFORMED)
        return value

    def write(self, value):
        """Replace the one match in place, or create it in the default collection, which must exist."""
        item = self.find()
        collection = self.collection if item is None else None
        session = self._session()
        body = _Writer()
        if collection is not None:
            def properties():
                body.align(8).string(_IFACE + "Item.Label").signature("s").string(_APPLICATION)
                body.align(8).string(_IFACE + "Item.Attributes").signature("a{ss}").strings(self.attributes)

            body.array(8, properties)
        body.align(8).string(session).raw(b"").raw(value).string("text/plain")
        if collection is None:
            self._call(item, "Item", "SetSecret", "", "(oayays)", bytes(body.data), True).done()
            return
        body.u32(0)  # Never replace: the search found nothing.
        reply = self._call(collection, "Collection", "CreateItem", "oo", "a{sv}(oayays)b", bytes(body.data), True)
        created, prompt = reply.path(), reply.path()
        reply.done()
        self._settled(prompt)
        if not _ITEM.fullmatch(created):
            raise Stop(MALFORMED)

    def delete(self):
        item = self.find()
        if item is None:
            return
        reply = self._call(item, "Item", "Delete", "o", changes=True)
        prompt = reply.path()
        reply.done()
        self._settled(prompt)

    @staticmethod
    def _settled(prompt):
        # We never run a prompt. Nothing here proves that a store cannot finish the change later by another
        # route, so it stays unresolved. A store that answers IsLocked has refused it, which was measured.
        if prompt != "/":
            raise Stop(UNRESOLVED)


def serve(path, tenant, source, sink):
    """One answer per question. A question is a number and a slot. Its answer repeats that line, then gives the exit
    code as a byte, the value's length and the value, so no answer can be taken for another question's."""
    connection = None
    try:
        while True:
            line = source.readline(_LINE_LIMIT)
            if not line:
                return OK
            value, question = b"", _QUESTION.fullmatch(line)
            if question is None:
                return MALFORMED
            try:
                if connection is None:
                    connection = Connection(path)
                    connection.open()
                connection.deadline = time.monotonic() + _SECONDS
                value, code = Item(connection, tenant, question[2].decode("ascii")).read(), OK
            except Stop as stop:
                code = stop.code
            sink.write(line + bytes((code,)) + struct.pack(">I", len(value)) + value)
            sink.flush()
            value = None
            if code not in (OK, ABSENT, LOCKED, SEVERAL):
                return code
    finally:
        if connection is not None:
            connection.stream.close()


def run(arguments, source, sink):
    if len(arguments) == 3 and arguments[1] == "serve":
        return serve(arguments[0], arguments[2], source, sink)
    if len(arguments) != 4 or arguments[1] not in ("read", "write", "delete"):
        return MALFORMED
    path, verb, tenant, slot = arguments
    try:
        value = source.read(_VALUE_LIMIT + 1) if verb == "write" else None
        if value is not None and not 0 < len(value) <= _VALUE_LIMIT:
            return MALFORMED
        connection = Connection(path)
        try:
            connection.open()
            item = Item(connection, tenant, slot)
            if verb == "read":
                sink.write(item.read())
                sink.flush()
            elif verb == "write":
                item.write(value)
            else:
                item.delete()
        finally:
            connection.stream.close()
    except Stop as stop:
        return stop.code
    return OK


if __name__ == "__main__":
    # An unexpected failure must not print a traceback: its text could carry a value.
    try:
        code = run(sys.argv[1:], sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        code = MALFORMED
    os._exit(code)
