"""One generic-password item in one named keychain. Its work runs only as its own process;
the adapter imports this file for the exit codes and nothing else.

    python3 -I -S -B cross_keychain.py KEYCHAIN (read | write | delete) TENANT SLOT
    python3 -I -S -B cross_keychain.py KEYCHAIN serve TENANT

`serve` answers many reads for one command. Each line on stdin is a question, a number and a slot, and its answer
repeats that line first. It keeps no answer, ends with its input, and ends after anything unexpected.

Its first act turns user interaction off for this process, and it checks that this took effect before it looks at any
keychain. So nothing it does can put a window on anyone's screen: a locked keychain is an answer. It opens the one
keychain it is told, never a search list or a default, and it never unlocks anything.
The value to write arrives on stdin and a value read leaves on stdout. Neither is ever in an argument, the
environment, a file or an error: a failure is an exit code and nothing else.

Who can read the item: any program of this user, while the keychain is unlocked. macOS and Linux work the same way here.
It is made so on purpose. By default macOS lets only the program that made an item read it, and for this file that program is
Python. The Pythons of uv and Homebrew are known to macOS by one file's hash, so every update of them would be another program
and would lose the keys (measured 2026-12-22, macOS 26.6.2). A locked keychain gives nothing to anybody.
"""
import ctypes
import os
import re
import struct
import sys


# Exit codes, as in cross_secret_service.py. Anything else, including a crash, means nothing is known.
OK, ABSENT, LOCKED, SEVERAL, UNREACHABLE, UNRESOLVED, MALFORMED, UNREADABLE = 0, 10, 11, 12, 13, 14, 15, 16

_SERVICE = b"floati-cross"
_VALUE_LIMIT = 128 * 1024
_LINE_LIMIT = 512
_QUESTION = re.compile(rb"([0-9]{1,19}) ([a-z0-9/-]{1,64})\n")
_TENANT = re.compile(r"[0-9a-f]{64}\Z")
_SLOT = re.compile(r"[a-z0-9/-]{1,64}\Z")

_NOT_FOUND, _NOT_ALLOWED, _NO_INTERACTION = -25300, -25293, -25308
_UNLOCKED = 1  # kSecUnlockStateStatus

_SECURITY = "/System/Library/Frameworks/Security.framework/Security"
_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_PTR, _U32, _TEXT = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p
_OUT = ctypes.POINTER
_CALLS = {
    "SecKeychainSetUserInteractionAllowed": (ctypes.c_ubyte,),
    "SecKeychainGetUserInteractionAllowed": (_OUT(ctypes.c_ubyte),),
    "SecKeychainOpen": (_TEXT, _OUT(_PTR)),
    "SecKeychainGetStatus": (_PTR, _OUT(_U32)),
    "SecKeychainFindGenericPassword": (_PTR, _U32, _TEXT, _U32, _TEXT, _OUT(_U32), _OUT(_PTR), _OUT(_PTR)),
    "SecKeychainItemModifyAttributesAndData": (_PTR, _PTR, _U32, _TEXT),
    "SecKeychainItemCreateFromContent": (_U32, _PTR, _U32, _TEXT, _PTR, _PTR, _OUT(_PTR)),
    "SecAccessCreate": (_PTR, _PTR, _OUT(_PTR)),
    "SecACLSetContents": (_PTR, _PTR, _PTR, ctypes.c_uint16),
    "SecKeychainItemDelete": (_PTR,),
    "SecKeychainItemFreeContent": (_PTR, _PTR),
}


_GENERIC_PASSWORD, _SERVICE_TAG, _ACCOUNT_TAG = 0x67656E70, 0x73766365, 0x61636374  # "genp", "svce", "acct"
_UTF8 = 0x08000100


class _Attribute(ctypes.Structure):
    _fields_ = [("tag", _U32), ("length", _U32), ("data", _TEXT)]


class _Attributes(ctypes.Structure):
    _fields_ = [("count", _U32), ("attributes", _OUT(_Attribute))]


class Stop(Exception):
    """One classified ending. Its only content is the exit code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _load():
    """Every call this file needs, or a refusal before any keychain is touched."""
    try:
        security, foundation = ctypes.CDLL(_SECURITY), ctypes.CDLL(_FOUNDATION)
        calls = {}
        for name, arguments in _CALLS.items():
            call = getattr(security, name)
            call.argtypes, call.restype = arguments, ctypes.c_int32
            calls[name] = call
        for library, name, arguments, result in (
                (foundation, "CFRelease", (_PTR,), None), (foundation, "CFArrayGetCount", (_PTR,), ctypes.c_long),
                (foundation, "CFArrayGetValueAtIndex", (_PTR, ctypes.c_long), _PTR),
                (foundation, "CFStringCreateWithCString", (_PTR, _TEXT, _U32), _PTR),
                (security, "SecAccessCopyMatchingACLList", (_PTR, _PTR), _PTR)):
            call = getattr(library, name)
            call.argtypes, call.restype = arguments, result
            calls[name] = call
        calls["decrypt"] = _PTR.in_dll(security, "kSecACLAuthorizationDecrypt")
    except (OSError, AttributeError, ValueError):
        raise Stop(UNREACHABLE) from None
    return calls


class Keychain:
    """The one keychain, with user interaction off for as long as this process lives."""

    def __init__(self, path, load=_load):
        self.calls = load()
        self.release = self.calls["CFRelease"]
        allowed = ctypes.c_ubyte(1)
        if (self.calls["SecKeychainSetUserInteractionAllowed"](0) != 0
                or self.calls["SecKeychainGetUserInteractionAllowed"](ctypes.byref(allowed)) != 0 or allowed.value != 0):
            raise Stop(UNREACHABLE)
        self.chain = _PTR()
        if self.calls["SecKeychainOpen"](os.fsencode(path), ctypes.byref(self.chain)) != 0 or not self.chain:
            raise Stop(UNREACHABLE)

    def require_unlocked(self):
        state = _U32()
        if self.calls["SecKeychainGetStatus"](self.chain, ctypes.byref(state)) != 0:
            raise Stop(UNREACHABLE)  # No such keychain, or one that this process may not even look at.
        if not state.value & _UNLOCKED:
            raise Stop(LOCKED)

    def _denied(self, code):
        """An ending that names no item: locked by its status bit, else an item this process may not read."""
        if code in (_NOT_ALLOWED, _NO_INTERACTION):
            self.require_unlocked()
            raise Stop(UNREADABLE)
        raise Stop(MALFORMED)

    def _find(self, account, data):
        size, value, item = _U32(), _PTR(), _PTR()
        code = self.calls["SecKeychainFindGenericPassword"](
            self.chain, len(_SERVICE), _SERVICE, len(account), account, ctypes.byref(size) if data else None,
            ctypes.byref(value) if data else None, ctypes.byref(item))
        found = b""
        if value:
            if code == 0 and size.value <= _VALUE_LIMIT:
                found = ctypes.string_at(value, size.value)
            elif code == 0:
                code = MALFORMED
            self.calls["SecKeychainItemFreeContent"](None, value)
        return code, found, item

    def read(self, account):
        self.require_unlocked()
        code, value, item = self._find(account, True)
        if item:
            self.release(item)
        if code == 0:
            return value
        if code == _NOT_FOUND:
            self.require_unlocked()  # Absence counts only while the keychain is open (Am5.11).
            raise Stop(ABSENT)
        return self._denied(code)

    def _open_to_every_program(self):
        """The rule for a new item: whoever this user runs may read it. Without exactly this rule nothing is made."""
        name, access, rules = self.calls["CFStringCreateWithCString"](None, _SERVICE, _UTF8), _PTR(), None
        try:
            if not name or self.calls["SecAccessCreate"](name, None, ctypes.byref(access)) != 0 or not access:
                raise Stop(UNREACHABLE)
            rules = self.calls["SecAccessCopyMatchingACLList"](access, self.calls["decrypt"])
            count = self.calls["CFArrayGetCount"](rules) if rules else 0
            # No list of programs means every program, and the zero means no question first.
            if count < 1 or any(self.calls["SecACLSetContents"](self.calls["CFArrayGetValueAtIndex"](rules, index), None, name, 0) != 0
                                for index in range(count)):
                raise Stop(UNREACHABLE)
            access, result = None, access
            return result
        finally:
            for held in (rules, name, access):
                if held:
                    self.release(held)

    def _create(self, account, value):
        access = self._open_to_every_program()
        try:
            rows = (_Attribute * 2)(_Attribute(_SERVICE_TAG, len(_SERVICE), _SERVICE), _Attribute(_ACCOUNT_TAG, len(account), account))
            return self.calls["SecKeychainItemCreateFromContent"](
                _GENERIC_PASSWORD, ctypes.byref(_Attributes(2, rows)), len(value), value, self.chain, access, None)
        finally:
            self.release(access)

    def write(self, account, value):
        self.require_unlocked()
        code, _, item = self._find(account, False)
        try:
            if code == 0:
                code = self.calls["SecKeychainItemModifyAttributesAndData"](item, None, len(value), value)
            elif code == _NOT_FOUND:
                code = self._create(account, value)
        finally:
            if item:
                self.release(item)
        self._settled(code)

    def delete(self, account):
        self.require_unlocked()
        code, _, item = self._find(account, False)
        if code == _NOT_FOUND:
            return self.require_unlocked()  # As in `read`: nothing is called gone while the keychain is locked.
        try:
            if code == 0:
                code = self.calls["SecKeychainItemDelete"](item)
        finally:
            if item:
                self.release(item)
        self._settled(code)

    def _settled(self, code):
        """A change is done, or it is proved that nothing changed because the keychain is locked, or it is open."""
        if code == 0:
            return
        if code in (_NOT_ALLOWED, _NO_INTERACTION):
            self.require_unlocked()
        raise Stop(UNRESOLVED)


def _account(tenant, slot):
    if not _TENANT.match(tenant) or not _SLOT.match(slot):
        raise Stop(MALFORMED)
    return f"{tenant}/{slot}".encode("ascii")


def serve(path, tenant, source, sink, keychain=Keychain):
    """One answer per question. The answer repeats the question's line, then gives the exit code as a byte, the
    value's length and the value, so no answer can be taken for another question's."""
    chain = None
    while True:
        line = source.readline(_LINE_LIMIT)
        if not line:
            return OK
        question = _QUESTION.fullmatch(line)
        if question is None:
            return MALFORMED
        value = b""
        try:
            chain = keychain(path) if chain is None else chain
            value, code = chain.read(_account(tenant, question[2].decode("ascii"))), OK
        except Stop as stop:
            code = stop.code
        sink.write(line + bytes((code,)) + struct.pack(">I", len(value)) + value)
        sink.flush()
        value = None
        if code not in (OK, ABSENT, LOCKED, UNREADABLE):
            return code


def run(arguments, source, sink, keychain=Keychain):
    if len(arguments) == 3 and arguments[1] == "serve":
        return serve(arguments[0], arguments[2], source, sink, keychain)
    if len(arguments) != 4 or arguments[1] not in ("read", "write", "delete"):
        return MALFORMED
    path, verb, tenant, slot = arguments
    try:
        account = _account(tenant, slot)
        value = source.read(_VALUE_LIMIT + 1) if verb == "write" else None
        if value is not None and not 0 < len(value) <= _VALUE_LIMIT:
            return MALFORMED
        chain = keychain(path)
        if verb == "read":
            sink.write(chain.read(account))
            sink.flush()
        elif verb == "write":
            chain.write(account, value)
        else:
            chain.delete(account)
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
