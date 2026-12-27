"""R8.4's owner-only local request channel: a separate CLI process reaches the listener's live open.

Only the running listener creates it, an AF_UNIX stream socket (0600) in the root's private
channel directory (0700, `channel_directory`), and it goes with the listener. The OS peer credentials are read
before a single byte: another user is closed unread. A matching uid grants nothing: the
stream's owner authorizes the sender and selects the exact intent again (R8.4, R7V-4).
This is NET-LAN-1b-iii's fourth bind site; `cross listen` opens no other socket.

The same channel carries one other request (R12 Am.5): an attended `cross pair show` borrows the listener's open
listening socket for the moment it needs one connection. The port is never unbound.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import stat
import struct
import sys
import threading
from time import monotonic

from .copy import register
from .cross_authority import Capability
from .errors import ProtocolRefusal
from .framing import FrameError, decode_frames, encode_frame


RECORD = "listen-channel"
_LISTEN = "listen"
_ENDPOINT = re.compile(r"endpoint-[1-9][0-9]{0,9}\Z")
_ENDPOINT_RECORD = re.compile(r"(endpoint-[1-9][0-9]{0,9})-channel\Z")
_LIMIT = 4096
_PAIR = re.compile(r"[0-9a-f]{32}\Z")
_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}\Z")
_REQUEST = {"v", "verb", "pair_id", "record_id", "sender", "wait_ms"}
_REPLY = {"outcome", "record_id", "receipt_id", "code"}
# FLOATI-CROSS-KEY-REPLACE-STRANDS-LISTENER-1: how often a running owner checks that its channel still lives under
# the name the key gives. A move is seen within this interval plus one accept tick (0.2 s).
_FOLLOW_SECONDS = 1.0


_DRAFT = "DRAFT-OPUS 2026-12-15"
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("cross.channel.root_split.detail",
     "FLOATI_HOST_TEMP_ROOT differs from the setting used by the running Floati process {pid}.",
     "host_temp_root_invalid detail, FLOATI-CROSS-HOST-TEMP-ROOT-SPLIT-1; DRAFT-OPUS 2026-12-17"),
    ("cross.channel.root_split.remedy",
     "Use the same temporary folder for both processes, or unset FLOATI_HOST_TEMP_ROOT for both and restart them.",
     "host_temp_root_invalid remedy, FLOATI-CROSS-HOST-TEMP-ROOT-SPLIT-1; DRAFT-OPUS 2026-12-17"),
    ("cross.channel.unavailable.detail",
     "Floati could not open the channel that carries replies on this machine, at {path}.",
     "cross_channel_unavailable detail, FLOATI-CROSS-SOCKET-PATH-1; " + _DRAFT),
    ("cross.channel.unavailable.remedy",
     "Floati needs {directory} to be a folder that only you can open. Move aside whatever is there, then try again.",
     "cross_channel_unavailable remedy, FLOATI-CROSS-SOCKET-PATH-1; " + _DRAFT),
    ("cross.channel.key_unreadable.detail",
     "Floati could not read the key that names this machine's reply channel, at {path}.",
     "cross_channel_unavailable detail, the channel key, FLOATI-CROSS-SOCKET-PATH-1; " + _DRAFT),
    ("cross.channel.key_unreadable.remedy",
     "Remove {path} and try again. Floati makes a new key when it next needs one.",
     "cross_channel_unavailable remedy, the channel key, FLOATI-CROSS-SOCKET-PATH-1; " + _DRAFT),
    ("cross.pair.port.detail", "Floati could not use {address} for pairing right now.",
     "cross pair show result; DRAFT-OPUS 2026-12-22"),
    ("cross.pair.port.remedy", "Pair again in a moment.", "cross pair show result; DRAFT-OPUS 2026-12-22"),
    ("cross.pair.listener_stopped.detail", "Floati is not listening on {address} now.",
     "cross pair show, before anything starts; DRAFT-OPUS 2026-12-22"),
    ("cross.pair.listener_stopped.remedy",
     "floati cross status --root {root} shows the listener. Pair again once it is listening.",
     "cross pair show, before anything starts; DRAFT-OPUS 2026-12-22"),
    ("cross.channel.key_mode.remedy",
     "Floati needs {path} to be readable only by you. Run chmod 600 {path}, then try again.",
     "cross_channel_unavailable remedy, a valid channel key with the wrong mode, FLOATI-CROSS-SOCKET-PATH-1; " + _DRAFT),
)}
# FLOATI-CROSS-OWNER-INVALID-ACTION-1: the owner's own refusals at open, the only `cross_stream_owner_invalid`
# a person reads (`cross listen`, `cross endpoint --stdio`). A client's refusal below never reaches one: the
# command that asked dials instead (`cross_address._offer`).
_DRAFT_1216 = "DRAFT-OPUS 2026-12-16"
COPY.update({key: register(key, value, surface) for key, value, surface in (
    ("cross.channel.held.detail",
     "Floati process {pid} already holds this machine's reply channel, at {path}.",
     "cross_stream_owner_invalid detail, a live owner, FLOATI-CROSS-OWNER-INVALID-ACTION-1; " + _DRAFT_1216),
    ("cross.channel.held.remedy",
     "Only one process can hold it. To start this one, stop process {pid} first.",
     "cross_stream_owner_invalid remedy, a live owner, FLOATI-CROSS-OWNER-INVALID-ACTION-1; " + _DRAFT_1216),
    ("cross.channel.owner_unknown.detail",
     "Floati could not tell whether another process still holds this machine's reply channel. Its record is at {path}.",
     "cross_stream_owner_invalid detail, an owner record it cannot read, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
    ("cross.channel.owner_unknown.remedy",
     "If no other Floati listener or endpoint is running on this machine, remove {path} and try again.",
     "cross_stream_owner_invalid remedy, an owner record it cannot read, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
    ("cross.channel.occupied.detail",
     "Something that is not Floati's reply channel is at {path}.",
     "cross_stream_owner_invalid detail, a foreign entry on the channel path, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
    ("cross.channel.occupied.remedy",
     "Move it aside, then try again.",
     "cross_stream_owner_invalid remedy, a foreign entry on the channel path, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
    ("cross.channel.identity.detail",
     "Floati could not read this process's own identity, so it did not open the reply channel.",
     "cross_stream_owner_invalid detail, the owner's own identity, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
    ("cross.channel.identity.remedy",
     "Try again.",
     "cross_stream_owner_invalid remedy, the owner's own identity, FLOATI-CROSS-OWNER-INVALID-ACTION-1; "
     + _DRAFT_1216),
)})


def _refusal():
    """A client's refusal: no owner here answered. Its caller dials instead, so no person reads these words."""
    return ProtocolRefusal("cross_stream_owner_invalid", "The listener's local request channel is unavailable.")


def _owner_refusal(row, **values):
    """An owner's refusal at open, with the action a person can take (FLOATI-CROSS-OWNER-INVALID-ACTION-1)."""
    return ProtocolRefusal("cross_stream_owner_invalid", COPY[f"cross.channel.{row}.detail"].format(**values),
                           COPY[f"cross.channel.{row}.remedy"].format(**values))


def channel_unavailable(path, directory=None):
    """The channel cannot be opened where it lives. Its owner refuses: it never serves a stream without it."""
    path = Path(path)
    return ProtocolRefusal("cross_channel_unavailable",
                           COPY["cross.channel.unavailable.detail"].format(path=path),
                           COPY["cross.channel.unavailable.remedy"].format(
                               directory=path.parent if directory is None else directory))


# sockaddr_un.sun_path capacity less its terminating NUL, as the sequencer measures it.
_SOCKET_PATH_BYTES = {"darwin": 103, "linux": 107}
_LONGEST_NAME = "endpoint-9999999999.sock"  # the longest name `_ENDPOINT` admits
_PREFIX = "floati-cross-"
_NAME_HEX = 16
KEY = "channel-token"  # in the private cross directory, 0600: 128 random bits that name the channel directory
_KEY_TEXT = re.compile(rb"[0-9a-f]{32}\Z")


def _key_unreadable(cross):
    key = Path(cross) / KEY
    return ProtocolRefusal("cross_channel_unavailable",
                           COPY["cross.channel.key_unreadable.detail"].format(path=key),
                           COPY["cross.channel.key_unreadable.remedy"].format(path=key))


def _key_file(fd, cross, *, create):
    """The key file itself, under the held lock: read, or made when `create`. Its own faults are the key's words."""
    from .cross_installed import _create, _read

    try:
        payload = _read(fd, KEY)
        if payload is None and create:
            payload = secrets.token_hex(16).encode("ascii")
            _create(fd, KEY, payload)
        if payload is not None and _unfinished_key(fd, payload):
            if not create:
                return None  # Killed inside its first write: no owner ever had a channel under it.
            os.unlink(KEY, dir_fd=fd)
            return _key_file(fd, cross, create=True)
    except (OSError, ProtocolRefusal):
        if _only_its_mode(fd):
            raise _key_mode(cross) from None
        raise _key_unreadable(cross) from None  # owner, links, size, the read's own race, or a key it cannot read
    if payload is not None and not _KEY_TEXT.fullmatch(payload):
        raise _key_unreadable(cross)
    return payload


def _unfinished_key(fd, payload):
    """A key cut short in its first write. One that a published record depends on was whole once, so it is damaged."""
    from .cross_pair_installed import WINDOW_RECORD

    return re.fullmatch(rb"[0-9a-f]{0,31}", payload) is not None and not any(
        name in (RECORD, WINDOW_RECORD) or _ENDPOINT_RECORD.fullmatch(name) for name in os.listdir(fd))


def clear_unfinished_key(cross):
    """For `disable`: True when no foreign or damaged key is left. A whole key stays, as after any other stop."""
    from .cross_installed import _directory, _read

    with _directory(Path(cross)) as fd:
        try:
            payload = _read(fd, KEY)
        except (OSError, ProtocolRefusal):
            return False
        if payload is None or _KEY_TEXT.fullmatch(payload):
            return True
        if not _unfinished_key(fd, payload):
            return False
        os.unlink(KEY, dir_fd=fd)
        os.fsync(fd)
    return True


def _key_mode(cross):
    """A valid key, ours, one link, whose only fault is its mode (a chmod -R, a restore): chmod it, never replace it.

    Replacing it would rename the channel directory and move every running owner (`LocalChannel._follow`); chmod
    moves nothing.
    """
    key = Path(cross) / KEY
    return ProtocolRefusal("cross_channel_unavailable",
                           COPY["cross.channel.key_unreadable.detail"].format(path=key),
                           COPY["cross.channel.key_mode.remedy"].format(path=shlex.quote(str(key))))


def _only_its_mode(fd):
    """True when the key is a regular file of this user with one link and a valid payload, and only its mode is wrong."""
    try:
        info = os.stat(KEY, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_size != 32 or stat.S_IMODE(info.st_mode) == 0o600):
            return False
        descriptor = os.open(KEY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(descriptor, "rb") as handle:
            return _KEY_TEXT.fullmatch(handle.read(33)) is not None
    except OSError:
        return False


def _channel_key(cross, *, create):
    """This root's channel key, made once by the first owner that needs it; None when none exists and none is made.

    Read and made under the cross directory's own lock, with its checks (0600, this user, one link). Only a fault of
    the key file itself gets the key's words (and never a fall back to a name another user could compute). The cross
    directory's own refusal, entering or leaving the lock, passes unchanged: it is the one every cross operation gives
    for that directory, and removing the key would fix none of it. So does a missing cross directory, to an owner.
    """
    from .cross_installed import _directory

    try:
        with _directory(Path(cross)) as fd:
            return _key_file(fd, cross, create=create)
    except FileNotFoundError:
        if create:
            raise
        return None  # no cross directory yet: nothing has a channel


def _derived(parent, key):
    return parent / (_PREFIX + sha256(key).hexdigest()[:_NAME_HEX])


def _rotate(cross, seen):
    """A new key, only if the key on disk still names `seen` (compare and swap): two owners that find one squat
    rotate once. Made beside the key and renamed over it, under the cross directory's lock. True when it rotated."""
    from .cross_installed import _create, _directory

    with _directory(Path(cross)) as fd:
        key = _key_file(fd, cross, create=False)
        if key is None or _derived(seen.parent, key) != seen:
            return False
        staged = KEY + ".new"
        try:
            try:
                os.unlink(staged, dir_fd=fd)  # a stage an interrupted rotation left
            except FileNotFoundError:
                pass
            _create(fd, staged, secrets.token_hex(16).encode("ascii"))  # writes, then fsyncs the file and the directory
            os.rename(staged, KEY, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        except OSError:
            # A full disk, a quota, a failed rename: the squat stays where it was, refused in the existing words.
            raise channel_unavailable(seen, seen) from None
        return True


def _channel_parent():
    from .host_paths import capture_temporary_parent, host_temp_root_override

    return host_temp_root_override() or capture_temporary_parent()


def _check_channel_root(fd, parent):
    """Compare live publications under the directory lock. Never follow a path supplied by a record."""
    from .cross_installed import _read
    from .quiet_window import NativeHost

    for name in os.listdir(fd):
        if name != RECORD and not _ENDPOINT_RECORD.fullmatch(name):
            continue
        try:
            row, = decode_frames(_read(fd, name))
            path = Path(row["path"])
            if path.parent.parent == parent or not path.is_absolute():
                continue
            live = NativeHost().matches(row["pid"], row["start_token"])
        except (OSError, ProtocolRefusal, ValueError, KeyError, TypeError):
            continue  # An unreadable record does not establish a split. Owner checks still apply.
        if live is True:
            raise ProtocolRefusal("host_temp_root_invalid",
                                  COPY["cross.channel.root_split.detail"].format(pid=row["pid"]),
                                  COPY["cross.channel.root_split.remedy"])


def require_matching_channel_root(cross):
    """Check before the CLI allocates an outbound, even when it could fall back to a dial."""
    from .cross_installed import _directory

    parent = _channel_parent()
    try:
        with _directory(Path(cross)) as fd:
            _check_channel_root(fd, parent)
    except FileNotFoundError:
        return  # No installed owner yet.


def channel_directory(cross, *, create=False):
    """The short private directory of this root's channel sockets (FLOATI-CROSS-SOCKET-PATH-1), or None.

    A socket beside the root does not fit: sockaddr_un holds 103 bytes on Darwin and 107 on Linux,
    and under the documented ~/fleet a 32-character user name left 19 bytes, a deeper root none.
    So the sockets live under the host temporary root, which every local user shares. The directory
    is named from this root's private key, never from anything another user can compute, so nobody
    can make it first. Every owner and client derives it here, under the same override or none. An
    owner makes the key (`create`); a client that finds none returns None: no channel can exist yet.
    """
    from .host_paths import HOST_TEMP_ROOT_VARIABLE

    parent = _channel_parent()
    longest = parent / (_PREFIX + "0" * _NAME_HEX) / _LONGEST_NAME
    if len(os.fsencode(str(longest))) > _SOCKET_PATH_BYTES.get(sys.platform, 103):
        # Only an override can be this long; the native roots leave more than 30 bytes.
        raise ProtocolRefusal("host_temp_root_invalid",
                              f"{HOST_TEMP_ROOT_VARIABLE} is too long for a local cross channel socket path")
    key = _channel_key(cross, create=create)
    if key is None:
        return None
    return _derived(parent, key)


def _private(directory):
    """Make `directory`, or find it: a real directory of this user, closed to others. Else None."""
    try:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = directory.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        return None
    return directory


def _foreign(directory):
    """True when the entry at `directory` is a squat no process of ours can be bound in: another uid's, or a hard link.

    macOS has no protected_hardlinks, so another user can hard-link a file we own into \x2ftmp at the derived name: ours,
    not a directory, more than one link. We never make a file there, and nobody else can make an entry we own any
    other way, so that shape is a squat too. Our own plain file, symlink or wrong-mode directory is not: the user can
    move their own. An entry that cannot be examined at all refuses, typed.
    """
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise channel_unavailable(directory, directory) from None
    if info.st_uid != os.geteuid():
        return True
    return not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1


def private_channel_directory(cross):
    """The root's channel directory for an owner: the key made if need be, the directory made or found private.

    The listener's and each endpoint's channel, and each SSH pairing window, live here. None when it is not private.
    Another user's directory (or file) at the derived name is a squat: in sticky \x2ftmp nobody can move it, and no
    process of ours can be bound in it, since every bind passes here first. So the key rotates (once, compare and
    swap) and the new name is tried once. A wrong directory that is ours does not rotate: a process of ours may use
    it, and the user can move their own.
    """
    directory = channel_directory(cross, create=True)
    if _private(directory) is not None:
        return directory
    if not _foreign(directory):
        return None
    _rotate(cross, directory)
    return _private(channel_directory(cross, create=True))


def require_channel_directory(cross):
    """`cross enable`'s preflight: refused here, the words reach the person who can act on them.

    An endpoint whose channel cannot open refuses too, but its words go only to its stderr, which the dialer drains.
    It never makes or rotates the key, so an enable refused or declined writes nothing; with no key yet, the first
    owner names a fresh directory nobody can have made first. Another user's squat at the derived name passes here:
    the first owner rotates the key, and nothing the person could do at enable would move it.
    """
    directory = channel_directory(cross)
    if directory is not None and _private(directory) is None and not _foreign(directory):
        raise channel_unavailable(directory, directory)
    return directory


def channel_path(cross, name=_LISTEN, *, create=False):
    """`listen` for the LAN listener; `endpoint-<pid>` for each SSH endpoint process, one per stream. None: no key."""
    if name != _LISTEN and not _ENDPOINT.fullmatch(name):
        raise ValueError("unknown channel owner")
    directory = channel_directory(cross, create=create)
    return None if directory is None else directory / f"{name}.sock"


def _record_name(name):
    return RECORD if name == _LISTEN else f"{name}-channel"


def channels_present(cross):
    """Every channel socket a listener or an endpoint process left in this root's channel directory."""
    directory = channel_directory(cross)
    if directory is None:
        return []  # no key: no owner ever opened a channel for this root
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    return sorted(name for name in names
                  if name == f"{_LISTEN}.sock" or (name.endswith(".sock") and _ENDPOINT.fullmatch(name[:-5])))


def channels_live(cross):
    """The published channel records (the listener's, each SSH endpoint's) whose owner may still hold its socket.

    FLOATI-CROSS-DISABLE-STRANDED-LISTENER-1: measured from each owner's own record and process, never from the key's
    current name, which a listener bound under an older name does not live in. A record that cannot be read, or whose
    process cannot be told apart from a live one, counts as live; only a proved-gone owner does not.
    """
    from .cross_installed import _directory, _read
    from .quiet_window import NativeHost

    live = []
    try:
        with _directory(Path(cross)) as fd:
            for name in sorted(entry for entry in os.listdir(fd)
                               if entry == RECORD or _ENDPOINT_RECORD.fullmatch(entry)):
                try:
                    payload = _read(fd, name)
                    if payload is None:
                        continue  # gone between the listing and the read: its owner removed it at close
                    row, = decode_frames(payload)
                    alive = NativeHost().matches(row["pid"], row["start_token"])
                except Exception:
                    alive = None
                if alive is not False:
                    live.append(name)
    except FileNotFoundError:
        return []  # no cross directory: nothing was ever published
    return live


def peer_uid(stream):
    """The uid the OS recorded for the connected AF_UNIX peer (LOCAL_PEERCRED or SO_PEERCRED)."""
    if sys.platform == "darwin":
        # SOL_LOCAL is 0 and LOCAL_PEERCRED is 1; struct xucred starts with cr_version (0) and cr_uid.
        version, uid = struct.unpack_from("=II", stream.getsockopt(0, 1, 76))
        if version != 0:
            raise OSError("unexpected xucred version")
        return uid
    if sys.platform == "linux":
        return struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
    raise OSError("no peer credentials on this platform")


def peer_process(stream):
    from .cross_pair_adapter import peer_process as process

    return process(stream)


def _read_frame(stream, deadline):
    from .cross_lan_tls import raw_receive, read_exact

    size = int.from_bytes(read_exact(lambda count, until: raw_receive(stream, count, until), 4, deadline), "big")
    if not 0 < size <= _LIMIT:
        raise _refusal()
    frame, = decode_frames(read_exact(lambda count, until: raw_receive(stream, count, until), size, deadline) + b"\n")
    if not isinstance(frame, dict):
        raise _refusal()
    return frame


def _write_frame(stream, frame, deadline):
    from .cross_lan_tls import raw_send

    body = encode_frame(frame)[:-1]
    raw_send(stream, len(body).to_bytes(4, "big") + body, deadline)


_LEND = {"v", "verb", "address", "ceremony"}
_LOAN_SECONDS = 130.0  # Past the 120 s opening window, whatever the borrower does.
_BORROW_SECONDS = 5.0


def _receive_descriptors(stream):
    """One byte and at most one descriptor, never inherited by a process this one starts."""
    message, descriptors, _, _ = socket.recv_fds(stream, 1, 1, getattr(socket, "MSG_CMSG_CLOEXEC", 0))
    for descriptor in descriptors:
        os.set_inheritable(descriptor, False)
    return message, descriptors


def _port_refusal(address):
    return ProtocolRefusal("cross_pair_port_unavailable", COPY["cross.pair.port.detail"].format(address=address),
                           COPY["cross.pair.port.remedy"])


class PortLoans:
    """The listener's side: it stops accepting on one bind and hands that open socket to one attended pairing.

    A loan carries no authority: it is only "stop accepting for a moment". The borrower proves that it is the
    pairing that holds this machine's one ceremony lock by passing the locked descriptor itself. The loan ends when
    its connection ends for any reason, at the cap, or at once when the listener stops.
    """

    def __init__(self, journal, stop):
        self.journal, self.stop = journal, stop
        self._offers, self._turns = {}, {}
        self._one = threading.Lock()

    def offer(self, spec, listener):
        self._offers[spec] = listener
        self._turns[listener] = threading.Lock(), threading.Event()

    def take(self, listener, seconds):
        """The listener's own next connection, or None after one tick or while its socket is lent."""
        turn, lent = self._turns[listener]
        if lent.is_set():
            self.stop.wait(0.05)
            return None
        with turn:
            return listener.take(monotonic() + seconds)

    def _pairing(self, descriptor, ceremony):
        """Whether `descriptor` is the open file that holds the ceremony lock, and `ceremony` is open here.

        The journal does not say whether a ceremony shows or joins. Only a show ever asks.
        """
        import fcntl

        from .cross_journal import project

        staging = self.journal.directory / "staging"
        try:
            if not os.path.samestat(os.fstat(descriptor), staging.lstat()):
                return False
            mine = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False  # Nobody holds it.
            except BlockingIOError:
                pass
            finally:
                os.close(mine)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Only the holder can take it again.
        except OSError:
            return False
        state = project(self.journal.read_committed(require_settled=True).records)
        return ("enable_complete" in state.phases and "disable_started" not in state.phases
                and ceremony in state.open_ceremonies)

    def _offered(self, address):
        listener = self._offers.get(address)
        return self._offers.get("any:" + address.rsplit(":", 1)[1]) if listener is None else listener

    def serve(self, stream, frame, deadline):
        import select

        if (set(frame) != _LEND or frame["v"] != 1 or not isinstance(frame["address"], str)
                or ":" not in frame["address"] or not isinstance(frame["ceremony"], str)
                or not _PAIR.fullmatch(frame["ceremony"])):
            return False
        if not select.select([stream], [], [], max(0.0, deadline - monotonic()))[0]:
            return False
        message, descriptors = _receive_descriptors(stream)
        try:
            listener = self._offered(frame["address"])
            if (message != b"L" or len(descriptors) != 1 or listener is None or self.stop.is_set()
                    or not self._pairing(descriptors[0], frame["ceremony"])):
                return False
        finally:
            for descriptor in descriptors:
                os.close(descriptor)  # At once: a copy kept here would outlive the pairing's own lock.
        if not self._one.acquire(blocking=False):
            return False
        turn, lent = self._turns[listener]
        lent.set()
        try:
            if not turn.acquire(timeout=_BORROW_SECONDS):
                return False
            try:
                until = monotonic() + _LOAN_SECONDS
                socket.send_fds(stream, [b"S"], [listener.fileno()])
                while not self.stop.is_set() and monotonic() < until:
                    if select.select([stream], [], [], 0.1)[0]:
                        break  # Its end closed, or it spoke out of turn: the loan is over either way.
                return True
            finally:
                turn.release()
        finally:
            lent.clear()
            self._one.release()


@contextmanager
def borrow_listener(cross, address, ceremony, lock, deadline):
    """The pairing's side: the listener's open socket for `address`, and the connection that keeps the loan.

    `lock` is the descriptor holding the ceremony lock for `ceremony`. When the loan's connection becomes readable, the listener
    has taken its port back.
    """
    with ExitStack() as stack:
        try:
            deadline = min(deadline, monotonic() + 2 * _BORROW_SECONDS)
            rows = [row for row in _candidates(cross, None) if "pair_id" not in row]
            if len(rows) != 1:
                raise _port_refusal(address)
            stream = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            stream.settimeout(max(0.0, deadline - monotonic()))
            stream.connect(rows[0]["path"])
            if peer_process(stream) != rows[0]["pid"]:
                raise _port_refusal(address)
            _write_frame(stream, {"v": 1, "verb": "lend", "address": address, "ceremony": ceremony}, deadline)
            stream.settimeout(max(0.0, deadline - monotonic()))
            socket.send_fds(stream, [b"L"], [lock])
            message, descriptors = _receive_descriptors(stream)
            lent = [stack.enter_context(socket.socket(fileno=descriptor)) for descriptor in descriptors]
            if message != b"S" or len(lent) != 1:
                raise _port_refusal(address)
            lent[0].setblocking(False)
        except (OSError, EOFError, ValueError, FrameError):
            raise _port_refusal(address) from None
        yield lent[0], stream


def _request(frame):
    """The exact local request, or None: a closed schema, then the owner decides everything else."""
    if (set(frame) != _REQUEST or frame["v"] != 1 or frame["verb"] not in ("ask", "send", "withdraw")
            or not isinstance(frame["pair_id"], str) or not _PAIR.fullmatch(frame["pair_id"])
            or not all(isinstance(frame[key], str) and _TEXT.fullmatch(frame[key]) for key in ("record_id", "sender"))
            or type(frame["wait_ms"]) is not int or not 0 < frame["wait_ms"] <= 60_000):
        return None
    return frame


class LocalChannel:
    """One owner process's channel: the LAN listener's (`listen`), or an SSH endpoint's (`endpoint-<pid>`).

    An endpoint process holds one stream, so its record also names that stream's pair. While it runs, it follows the
    name the key gives (`_follow`).
    """

    def __init__(self, cross, owners, *, name=_LISTEN, pair_id=None, loans=None):
        self.cross, self.owners, self.pair_id, self.loans = Path(cross), owners, pair_id, loans
        self.name = name
        self.path = channel_path(self.cross, name, create=True)
        self.record = _record_name(name)
        self._socket = self._thread = self._record = self._bound = None
        self._closed = threading.Event()
        self._lock = threading.Lock()  # a follow against close: one of them holds the socket at a time

    def open(self):
        """Bind the channel under the name the key gives now, and publish it. Its only bind site.

        The owner calls it once; a running channel's follow calls it again, under a new name.
        """
        from .cross_installed import _create, _directory
        from .quiet_window import NativeHost

        directory = private_channel_directory(self.cross)
        if directory is None:
            raise channel_unavailable(channel_path(self.cross, self.name))
        self.path = directory / f"{self.name}.sock"
        token = NativeHost().identity(os.getpid())
        if not token:
            raise _owner_refusal("identity")
        self._clear_stale()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                listener.bind(str(self.path))
            except OSError:
                # Too long for sockaddr_un, or refused by the directory: never a stream without its channel.
                raise channel_unavailable(self.path) from None
            info = self.path.lstat()
            self._bound = info.st_dev, info.st_ino
            os.chmod(self.path, 0o600)
            listener.listen(4)
            row = {"schema_version": 1, "path": str(self.path), "pid": os.getpid(), "start_token": token}
            if self.pair_id is not None:
                row["pair_id"] = self.pair_id  # An endpoint process owns one stream, from this pair.
            self._record = encode_frame(row)
            with _directory(self.cross) as fd:
                _check_channel_root(fd, directory.parent)
                _create(fd, self.record, self._record)
        except BaseException:
            listener.close()
            self._remove()
            raise
        self._socket = listener
        if self._thread is None:  # a follow reopens from the running accept thread
            self._thread = threading.Thread(target=self._accept, daemon=True)
            self._thread.start()

    def _clear_stale(self):
        """A channel left by a listener that died: its record names a process that is gone."""
        from .cross_installed import _directory, _read
        from .quiet_window import NativeHost

        with _directory(self.cross) as fd:
            payload = _read(fd, self.record)
            if payload is not None:
                try:
                    row, = decode_frames(payload)
                    live = NativeHost().matches(row["pid"], row["start_token"])
                except Exception:
                    live = None
                # A live or unreadable owner: never take its channel.
                if live is True and type(row["pid"]) is int:
                    raise _owner_refusal("held", pid=row["pid"], path=self.path)
                if live is not False:
                    raise _owner_refusal("owner_unknown", path=self.cross / self.record)
                os.unlink(self.record, dir_fd=fd)
                os.fsync(fd)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise _owner_refusal("occupied", path=self.path)
        self.path.unlink()

    def _accept(self):
        import select

        due = monotonic() + _FOLLOW_SECONDS
        while not self._closed.is_set():
            if monotonic() >= due:
                self._follow()
                due = monotonic() + _FOLLOW_SECONDS
            listener = self._socket
            if listener is None:
                self._closed.wait(0.2)  # a follow could not reopen yet: the next one tries again
                continue
            try:
                ready = select.select([listener], [], [], 0.2)[0]
                if not ready:
                    continue
                stream, _ = listener.accept()
            except OSError:
                return  # closed by `close`: a follow runs on this thread, never under a wait
            threading.Thread(target=self._serve, args=(stream,), daemon=True).start()

    def _follow(self):
        """FLOATI-CROSS-KEY-REPLACE-STRANDS-LISTENER-1: reopen under the name the key gives now, if it gives another.

        A key removed (its remove words, followed) or remade by another owner renames the channel directory. A channel
        still bound under the old name is one no client can find (each derives the name from the key and checks the
        record's path against it), so it is closed with its record, and `open` runs again: through
        `private_channel_directory`, by the rules of any owner, which makes the key when none exists and rotates past
        a squat. A key this owner cannot read leaves the channel where it is: it is never replaced or repaired here,
        and its own words reach whoever runs a command. A reopen that fails is tried again at the next interval.
        """
        with self._lock:
            if self._closed.is_set():
                return
            try:
                if self._socket is not None:
                    try:
                        if channel_directory(self.cross) == self.path.parent:
                            return
                    except Exception:
                        return  # the key's own fault, or the cross directory's: stay, and change nothing
                    self._socket.close()
                    self._socket = None
                # A failed removal leaves the exact publication and inode to retry.
                # Finish that cleanup before open changes the path or checks for a holder.
                if self._record is not None or self._bound is not None:
                    self._remove()
                    self._record = self._bound = None
                self.open()
            except Exception:
                pass  # the accept loop never ends on a follow

    def _serve(self, stream):
        with stream:
            deadline = monotonic() + 5
            try:
                if peer_uid(stream) != os.geteuid():
                    return  # Another user: closed before a single byte is read.
                raw = _read_frame(stream, deadline)
                if raw.get("verb") == "lend" and self.loans is not None:
                    if not self.loans.serve(stream, raw, deadline):
                        stream.sendall(b"N")
                    return
                frame = _request(raw)
                if frame is None:
                    _write_frame(stream, {"refused": "cross_frame_refused"}, deadline)
                    return
                status = self.owners.submit(Capability("L", frame["pair_id"], verb=frame["verb"]), frame["record_id"],
                                            frame["sender"], deadline=monotonic() + frame["wait_ms"] / 1000)
                _write_frame(stream, {"outcome": status.outcome, "record_id": status.record_id,
                                      "receipt_id": status.receipt_id, "code": status.code}, monotonic() + 5)
            except Exception:
                return  # One request's failure closes its own connection only.

    def _remove(self):
        """Remove only what this channel bound and published."""
        from .cross_installed import _directory, _read

        if self._bound is not None:
            try:
                info = self.path.lstat()
                if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == self._bound:
                    self.path.unlink()
            except FileNotFoundError:
                pass
        if self._record is not None:
            with _directory(self.cross) as fd:
                if _read(fd, self.record) == self._record:
                    os.unlink(self.record, dir_fd=fd)
                    os.fsync(fd)

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        with self._lock:  # a follow in progress finishes first; this then closes the socket it left
            if self._socket is not None:
                self._socket.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._remove()


def _candidates(cross, pair_id):
    """The published channels that may own a live stream from this pair: SSH endpoints of the pair, then the listener."""
    from .cross_installed import _directory, _read
    from .quiet_window import NativeHost

    found = []
    directory = channel_directory(cross)  # before the lock: reading the key takes the same lock
    if directory is None:
        return found  # no key: no owner ever published a channel for this root
    with _directory(Path(cross)) as fd:
        _check_channel_root(fd, directory.parent)
        names = sorted(entry for entry in os.listdir(fd) if _ENDPOINT_RECORD.fullmatch(entry)) + [RECORD]
        for name in names:
            payload = _read(fd, name)
            if payload is None:
                continue
            row, = decode_frames(payload)
            owner = _LISTEN if name == RECORD else _ENDPOINT_RECORD.fullmatch(name)[1]
            keys = {"schema_version", "path", "pid", "start_token"} | ({"pair_id"} if owner != _LISTEN else set())
            if (not isinstance(row, dict) or set(row) != keys or row["path"] != str(directory / f"{owner}.sock")
                    or type(row["pid"]) is not int or row.get("pair_id", pair_id) != pair_id
                    or (owner != _LISTEN and owner != f"endpoint-{row['pid']}")):
                continue
            if NativeHost().matches(row["pid"], row["start_token"]) is True:
                found.append(row)
    return found


def listener_running(cross):
    """Whether this root's own listener process is alive and published."""
    return any("pair_id" not in row for row in _candidates(cross, None))


def request_local_send(cross, verb, pair_id, record_id, sender, deadline):
    """The CLI's side: reach the owner of a live stream from the pair, verified against its published process.

    An SSH endpoint that holds the pair's stream answers first; then the LAN listener. With none,
    this refuses `cross_stream_owner_invalid`, and the caller dials.
    """
    status = None
    for row in _candidates(cross, pair_id):
        status = _request_one(row, verb, pair_id, record_id, sender, deadline)
        if status.code != "cross_stream_owner_invalid":
            return status
    if status is None:
        raise _refusal()
    return status


def _request_one(row, verb, pair_id, record_id, sender, deadline):
    from .cross_session import ReceiptStatus

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        try:
            stream.settimeout(max(0.0, deadline - monotonic()))
            stream.connect(row["path"])
            if peer_process(stream) != row["pid"]:
                raise _refusal()
            wait = max(1, min(60_000, int((deadline - monotonic()) * 1000)))
            _write_frame(stream, {"v": 1, "verb": verb, "pair_id": pair_id, "record_id": record_id,
                                  "sender": sender, "wait_ms": wait}, deadline)
            reply = _read_frame(stream, deadline)
        except (OSError, EOFError, ValueError, FrameError):
            raise _refusal() from None
    if set(reply) == {"refused"}:
        from .cross_session import _refuse

        raise _refuse()  # The owner's own refusal for a request outside the closed schema.
    if set(reply) != _REPLY:
        raise _refusal()
    return ReceiptStatus(reply["outcome"], reply["record_id"], reply["receipt_id"], code=reply["code"])
