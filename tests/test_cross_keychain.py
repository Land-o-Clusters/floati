"""The Mac keychain client against a fake system library: every ending it can name, and who may read what it makes.

The real library is asked by tests/qualify_cross_keystore.py and by docs/evidence/floati-20-mac-client-2026-12-22-instrument.py,
both on a disposable Mac with a throwaway keychain.
"""
import ctypes
import io
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock

from floati import cross_keychain as client
from floati import cross_keystore
from floati import cross_secret_service as linux


TENANT = "a" * 64
ANCHOR = f"{TENANT}/anchor".encode()


class FakeLibrary:
    """One keychain. Items are `account -> [value, readable by every program]`. Every call is noted in order."""

    def __init__(self, **items):
        self.items = {ANCHOR: [value, True] for value in items.values()}
        self.unlocked, self.interaction, self.exists = True, 1, True
        self.fail, self.noted, self.held, self.buffers = {}, [], [], {}
        self.lock_after = None

    def load(self):
        calls = {name: self._noted(name) for name in (
            *client._CALLS, "CFRelease", "CFArrayGetCount", "CFArrayGetValueAtIndex", "CFStringCreateWithCString",
            "SecAccessCopyMatchingACLList")}
        return dict(calls, decrypt="the decrypt rule")

    def _noted(self, name):
        def call(*arguments):
            self.noted.append(name)
            result = self.fail[name] if name in self.fail else getattr(self, name)(*arguments)
            if name == self.lock_after:
                self.unlocked = False
            return result
        return call

    def _new(self, kind):
        self.held.append(kind)
        return len(self.held) + 1000

    def SecKeychainSetUserInteractionAllowed(self, allowed):
        self.interaction = allowed
        return 0

    def SecKeychainGetUserInteractionAllowed(self, out):
        out._obj.value = self.interaction
        return 0

    def SecKeychainOpen(self, path, out):
        out._obj.value = 1
        return 0

    def SecKeychainGetStatus(self, chain, out):
        out._obj.value = 6 | self.unlocked
        return 0 if self.exists else -25294

    def SecKeychainFindGenericPassword(self, chain, size, service, length, account, value_size, value, item):
        assert (service, size, length) == (b"floati-cross", 12, len(account))
        if account not in self.items:
            return -25300
        if value is not None:
            if not self.unlocked or not self.items[account][1]:
                return -25293
            data = self.items[account][0]
            self.buffers[account] = ctypes.create_string_buffer(data, len(data) or 1)
            value_size._obj.value, value._obj.value = len(data), ctypes.addressof(self.buffers[account])
        self.found = account
        item._obj.value = self._new("item")
        return 0

    def SecKeychainItemModifyAttributesAndData(self, item, attributes, size, value):
        if not self.unlocked:
            return -25293
        self.items[self.found][0] = value[:size]
        return 0

    def CFStringCreateWithCString(self, allocator, value, encoding):
        assert (value, encoding) == (b"floati-cross", 0x08000100)
        return self._new("name")

    def SecAccessCreate(self, name, trusted, out):
        out._obj.value, self.rules = self._new("access"), {501: "only the maker", 502: "only the maker"}
        return 0

    def SecAccessCopyMatchingACLList(self, access, tag):
        assert tag == "the decrypt rule"
        return self._new("rules")

    def CFArrayGetCount(self, rules):
        return len(self.rules)

    def CFArrayGetValueAtIndex(self, rules, index):
        return sorted(self.rules)[index]

    def SecACLSetContents(self, rule, programs, name, question):
        self.rules[rule] = "every program" if programs is None and question == 0 else "something else"
        return 0

    def SecKeychainItemCreateFromContent(self, kind, attributes, size, value, chain, access, out):
        if not self.unlocked:
            return -25293
        listed = attributes._obj
        rows = {listed.attributes[n].tag: listed.attributes[n].data[:listed.attributes[n].length] for n in range(listed.count)}
        assert (kind, rows[0x73766365]) == (0x67656E70, b"floati-cross")
        self.items[rows[0x61636374]] = [value[:size], set(self.rules.values()) == {"every program"}]
        return 0

    def SecKeychainItemDelete(self, item):
        del self.items[self.found]
        return 0

    def SecKeychainItemFreeContent(self, attributes, data):
        self.buffers.clear()
        return 0

    def CFRelease(self, reference):
        self.held.append("released")


class ClientTests(TestCase):
    def run_client(self, library, *arguments, value=b""):
        sink = io.BytesIO()
        code = client.run(["/k", *arguments], io.BytesIO(value), sink, lambda path: client.Keychain(path, library.load))
        self.assertEqual(0, library.interaction, "a window was possible")
        self.assertFalse(library.buffers, "a value was left in the library's memory")
        self.assertEqual(library.held.count("released") * 2, len(library.held), library.held)
        return code, sink.getvalue()

    def test_no_window_is_possible_before_any_keychain_is_named(self):
        for broken in ({"SecKeychainSetUserInteractionAllowed": -1}, {"SecKeychainGetUserInteractionAllowed": -1},
                       {"SecKeychainSetUserInteractionAllowed": 0}):  # It says yes and does nothing.
            with self.subTest(broken=broken):
                library = FakeLibrary(anchor=b"v")
                library.fail = broken
                self.assertEqual((client.UNREACHABLE, b""), (client.run(["/k", "read", TENANT, "anchor"], io.BytesIO(), io.BytesIO(),
                                                                       lambda path: client.Keychain(path, library.load)), b""))
                self.assertNotIn("SecKeychainOpen", library.noted)
        library = FakeLibrary(anchor=b"v")
        self.assertEqual((client.OK, b"v"), self.run_client(library, "read", TENANT, "anchor"))
        self.assertEqual("SecKeychainSetUserInteractionAllowed", library.noted[0])

    def test_every_state_of_an_item_has_its_own_ending(self):
        def locked(library): library.unlocked = False
        def locks_meanwhile(library): library.lock_after = "SecKeychainFindGenericPassword"
        def foreign(library): library.items[ANCHOR][1] = False
        def gone(library): library.exists = False
        def huge(library): library.items[ANCHOR][0] = b"x" * (client._VALUE_LIMIT + 1)
        def broken(library): library.fail["SecKeychainFindGenericPassword"] = -67671
        for change, slot, code, value in (
                (lambda library: None, "anchor", client.OK, b"one"), (lambda library: None, "gate", client.ABSENT, b""),
                (locked, "anchor", client.LOCKED, b""), (locked, "gate", client.LOCKED, b""),
                (locks_meanwhile, "gate", client.LOCKED, b""), (foreign, "anchor", client.UNREADABLE, b""),
                (gone, "anchor", client.UNREACHABLE, b""), (huge, "anchor", client.MALFORMED, b""),
                (broken, "anchor", client.MALFORMED, b"")):
            with self.subTest(change=change.__name__, slot=slot):
                library = FakeLibrary(anchor=b"one")
                change(library)
                self.assertEqual((code, value), self.run_client(library, "read", TENANT, slot))

    def test_a_new_item_is_open_to_every_program_of_the_user_or_it_is_not_made(self):
        library = FakeLibrary()
        self.assertEqual(client.OK, self.run_client(library, "write", TENANT, "anchor", value=b"a\0b")[0])
        self.assertEqual({ANCHOR: [b"a\0b", True]}, library.items)
        for name, answer in (("CFStringCreateWithCString", None), ("SecAccessCreate", -1), ("SecAccessCopyMatchingACLList", None),
                             ("CFArrayGetCount", 0), ("SecACLSetContents", -1)):
            with self.subTest(fails=name):
                library = FakeLibrary()
                library.fail[name] = answer
                sink = io.BytesIO()
                self.assertEqual(client.UNREACHABLE, client.run(["/k", "write", TENANT, "anchor"], io.BytesIO(b"v"), sink,
                                                                lambda path: client.Keychain(path, library.load)))
                self.assertEqual({}, library.items)
                self.assertNotIn("SecKeychainItemCreateFromContent", library.noted)

    def test_a_replacement_keeps_the_item_and_a_locked_keychain_changes_nothing(self):
        library = FakeLibrary(anchor=b"one")
        self.assertEqual(client.OK, self.run_client(library, "write", TENANT, "anchor", value=b"two")[0])
        self.assertEqual({ANCHOR: [b"two", True]}, library.items)
        self.assertNotIn("SecKeychainItemCreateFromContent", library.noted)
        for verb, slot in (("write", "anchor"), ("write", "gate"), ("delete", "anchor")):
            for when in ("before", "SecKeychainFindGenericPassword"):
                with self.subTest(verb=verb, slot=slot, locked=when):
                    library = FakeLibrary(anchor=b"one")
                    if when == "before":
                        library.unlocked = False
                    else:
                        library.lock_after = when
                    code, _ = self.run_client(library, verb, TENANT, slot, value=b"new" if verb == "write" else b"")
                    if verb == "delete" and when != "before":
                        self.assertEqual((client.OK, {}), (code, library.items))  # macOS deletes in a locked keychain too.
                    else:
                        self.assertEqual((client.LOCKED, {ANCHOR: [b"one", True]}), (code, library.items))

    def test_a_change_whose_end_is_unknown_says_so(self):
        for verb, call in (("write", "SecKeychainItemModifyAttributesAndData"), ("delete", "SecKeychainItemDelete")):
            for number in (-25293, -67671):
                with self.subTest(verb=verb, number=number):
                    library = FakeLibrary(anchor=b"one")
                    library.fail[call] = number
                    self.assertEqual(client.UNRESOLVED, self.run_client(library, verb, TENANT, "anchor", value=b"v")[0])
        self.assertEqual(client.OK, self.run_client(FakeLibrary(), "delete", TENANT, "anchor")[0])
        library = FakeLibrary()
        library.lock_after = "SecKeychainFindGenericPassword"
        self.assertEqual(client.LOCKED, self.run_client(library, "delete", TENANT, "anchor")[0])

    def test_a_request_outside_the_grammar_asks_nothing(self):
        for arguments, value in ((("read", "A" * 64, "anchor"), b""), (("read", TENANT, "../x"), b""), (("list", TENANT, "anchor"), b""),
                                 (("read", TENANT), b""), (("write", TENANT, "anchor"), b""),
                                 (("write", TENANT, "anchor"), b"x" * (client._VALUE_LIMIT + 1))):
            with self.subTest(arguments=arguments):
                library = FakeLibrary(anchor=b"one")
                self.assertEqual(client.MALFORMED, client.run(["/k", *arguments], io.BytesIO(value), io.BytesIO(),
                                                              lambda path: client.Keychain(path, library.load)))
                self.assertEqual([], library.noted)

    def test_serve_repeats_each_question_and_stops_at_a_bad_one(self):
        library = FakeLibrary(anchor=b"one")
        answer = lambda question, code, value: question + bytes((code,)) + struct.pack(">I", len(value)) + value
        code, said = self.run_client(library, "serve", TENANT, value=b"1 anchor\n2 gate\n")
        self.assertEqual((client.OK, answer(b"1 anchor\n", 0, b"one") + answer(b"2 gate\n", client.ABSENT, b"")), (code, said))
        library = FakeLibrary(anchor=b"one")
        code, said = self.run_client(library, "serve", TENANT, value=b"1 anchor\nx\n3 anchor\n")
        self.assertEqual((client.MALFORMED, answer(b"1 anchor\n", 0, b"one")), (code, said))

    def test_the_file_run_on_its_own_never_says_more_than_a_number(self):
        with TemporaryDirectory() as folder:
            done = subprocess.run((sys.executable, "-I", "-S", "-B", client.__file__, str(Path(folder) / "none"), "read", TENANT, "anchor"),
                                  capture_output=True, timeout=20)
        self.assertEqual((client.UNREACHABLE, b"", b""), (done.returncode, done.stdout, done.stderr))


class AdapterTests(TestCase):
    def test_both_clients_end_with_the_same_numbers(self):
        for name in ("OK", "ABSENT", "LOCKED", "SEVERAL", "UNREACHABLE", "UNRESOLVED", "MALFORMED"):
            self.assertEqual(getattr(linux, name), getattr(client, name), name)

    def test_the_store_runs_only_the_reviewed_file(self):
        with TemporaryDirectory() as folder:
            Path(folder).chmod(0o700)
            copy = Path(folder) / "cross_keychain.py"
            copy.write_bytes(Path(client.__file__).read_bytes())
            copy.chmod(0o600)
            self.assertTrue(cross_keystore._trusted_client(copy, cross_keystore.KeychainStore.digest))
            self.assertFalse(cross_keystore._trusted_client(copy), "the Linux client's digest let it pass")
            copy.write_bytes(copy.read_bytes() + b"\n")
            store = cross_keystore.KeychainStore(SimpleNamespace(tenant_home=Path(folder)), copy, "/k")
            self.assertFalse(store._helper_trusted())
            self.assertEqual((sys.executable, "-I", "-S", "-B", str(copy), "/k"), store._command())

    def test_each_ending_becomes_what_the_store_may_claim(self):
        from floati.cross_keystore import ReadOutcome

        with TemporaryDirectory() as folder:
            store = cross_keystore.KeychainStore(SimpleNamespace(tenant_home=Path(folder)), Path(client.__file__), "/k")
            for code, outcome in ((client.ABSENT, ReadOutcome.CONFIRMED_ABSENT), (client.LOCKED, ReadOutcome.LOCKED),
                                  (client.UNREACHABLE, ReadOutcome.UNREACHABLE), (client.UNREADABLE, ReadOutcome.UNKNOWN),
                                  (client.MALFORMED, ReadOutcome.UNKNOWN), (None, ReadOutcome.UNKNOWN)):
                with self.subTest(code=code), mock.patch.object(store, "_read", return_value=(code, b"")):
                    self.assertIs(outcome, store._lookup("anchor").outcome)
