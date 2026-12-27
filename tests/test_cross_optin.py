"""Cross command, attended confirmation and store integration.

The journal tests exercise the storage API directly. This module measures the
public command against that API with a disposable store and inventory.
"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from errno import EIO
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.cross_anchor import Anchor, EnableCreate
from floati.cross_journal import CrossJournal, Storage
from floati.errors import ProtocolRefusal
from floati.framing import encode_frame
from tests.temp_roots import REAL_TEMP_ROOT


_audit_events = None
_audit_root = None


def _observe(event, args):
    if _audit_events is None:
        return
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.exec", "os.posix_spawn"}:
        _audit_events.append(event)
    elif event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
        _observe_path(event, args[:1])
    elif event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.chown", "os.truncate"}:
        _observe_path(event, args[:1])
    elif event in {"os.rename", "os.link", "os.symlink"}:
        _observe_path(event, args[:2])


def _observe_path(event, names):
    for name in names:
        if isinstance(name, (str, bytes)):
            path = Path(os.fsdecode(name))
            if path == _audit_root or _audit_root in path.parents:
                _audit_events.append(event)
                return


sys.addaudithook(_observe)


_PROMPT = re.compile(rb"Type ([0-9a-f]{12}) to enable: ")
_BOUND = 20


def _panel_preimage(template, start):
    def lp(value):
        return len(value).to_bytes(4, "big") + value

    return (lp(template.encode("ascii")) + lp(bytes.fromhex(start["enable_id"]))
            + start["enable_generation"].to_bytes(8, "big") + lp(bytes.fromhex(start["token"]))
            + lp(encode_frame(start["plan"])[:-1]))


def _published_enable_vectors():
    excerpt = (Path(__file__).with_name("fixtures") / "cross-enable-panel-vectors.v0.txt").read_text(encoding="utf-8")
    registry, = re.findall(r"^\| ENABLE-PANEL \| (.*)$", excerpt, re.M)
    v7_start, = re.findall(r"^start = (\{.*\})$", excerpt, re.M)
    yield "floati-enable-panel-v7", json.loads(v7_start), None
    for template, appendix in zip(re.findall(r"`(floati-enable-panel-[^`]+)`", registry),
                                  ("V12", "V12A1", "V12A3", "V12A4")):
        rows = [line for line in excerpt.splitlines() if line.startswith(f"| {appendix}-E")]
        size = int(re.search(r"\b\d{3}\b", rows[0]).group())
        digests = tuple(re.search(r"`([^`]+)`", line).group(1) for line in rows[1:])
        start = json.loads(v7_start)
        start["human_act"]["rendered_digest"] = digests[0]
        yield template, start, (size, *digests)


def _operator_result(root):
    from floati import cross_optin
    from floati.cross_keystore import FixtureStore

    store, inventory, output = FixtureStore(), Inventory(), StringIO()
    with patch.object(cross_optin, "open_backend", return_value=(store, inventory)), redirect_stdout(output):
        code = main(["cross", "enable", "--root", str(root)])
    print(json.dumps({"code": code, "evidence": json.loads(output.getvalue())["evidence"],
                      "anchor": isinstance(store.anchor.read(), Anchor), "items": sorted(inventory.items)}))


class Inventory:
    def __init__(self):
        self.items = {}

    def expected(self, item, start):
        return sha256(encode_frame({"item": item, "start": start})).hexdigest()

    def read(self, item, start, proof=None):
        if item not in self.items:
            return "safe_absent", None
        return "owned", self.items[item]

    def create(self, item, start):
        self.items[item] = self.expected(item, start)

    def inventory(self, start, records):
        return {}

    def remove(self, item, start, proof):
        if self.read(item, start, proof) != ("owned", proof):
            raise AssertionError("removal must be limited to the original item")
        del self.items[item]

    def checks(self, start):
        no_listening = not start["plan"]["listen"]
        return {"unit_absent": "unit" not in self.items, "unit_not_loadable": "unit" not in self.items,
                "no_listener": no_listening, "no_live_endpoint": no_listening}


class CrossOptinTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "fleet"
        self.root.mkdir()

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(["cross", *args, "--root", str(self.root)])
            except SystemExit as exc:
                self.fail(f"cross command exited during parsing ({exc.code}): {err.getvalue()}")
        return code, json.loads(out.getvalue())["evidence"]

    def test_stdio_requires_installed_token_and_current_enable_material(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.errors import ProtocolRefusal
        from floati.root import FloatiRoot

        root = FloatiRoot.open_direct_home(self.root)
        install = self.root.parent / "installation"
        metadata = install / ".floati-install"
        metadata.mkdir(mode=0o700, parents=True)
        store = FixtureStore()
        effects = cross_optin.InstalledInventory(root, store, install)
        journal, _ = cross_optin._journal(root, store, effects, approve=lambda *_: False)
        with patch.object(cross_optin, "open_backend", return_value=(store, effects)), (
            patch.object(cross_optin, "confirm", return_value=True)
        ):
            self.assertEqual(0, self.cli("enable")[0])
            config = metadata / "cross-endpoint.json"
            original = config.read_bytes()
            self.assertEqual(0o600, config.stat().st_mode & 0o777)
            start = cross_optin._latest_start(journal.read_committed(require_settled=True).records)
            with patch.object(cross_optin, "_installed_destination", return_value=install):
                endpoint = cross_optin._installed_services().start_stdio()
            self.assertTrue(endpoint.current())
            gate = self.root / "cross" / "gate-state"
            image = gate.read_bytes()
            gate.unlink()
            self.assertFalse(endpoint.current())
            gate.write_bytes(image)
            gate.chmod(0o600)
            self.assertTrue(endpoint.current())
            changed = original.replace(start["token"].encode(), b"0" * 32)
            config.write_bytes(changed)
            self.assertFalse(endpoint.current())
            with self.assertRaises(ProtocolRefusal):
                effects.start_stdio()
            self.assertEqual(35, self.cli("disable")[0])
            self.assertEqual(changed, config.read_bytes())
            config.write_bytes(original)
            self.assertEqual(35, self.cli("disable")[0])
            # B-1: the endpoint in this process keeps the final checks failing, so the configuration,
            # uninstall's link back to the root, outlives this pending disable.
            self.assertEqual(original, config.read_bytes())
            self.assertFalse(gate.exists())
            self.assertIsNone(store.anchor.read())
            self.assertFalse(endpoint.current())

    def test_disable_stops_only_the_registered_stdio_process(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        root = FloatiRoot.open_direct_home(self.root)
        install = self.root.parent / "install"
        (install / ".floati-install").mkdir(mode=0o700, parents=True)
        store = FixtureStore()
        effects = cross_optin.InstalledInventory(root, store, install)
        effects.unit_directories = (self.root.parent / "units",)
        with patch.object(cross_optin, "open_backend", return_value=(store, effects)), (
            patch.object(cross_optin, "confirm", return_value=True)
        ):
            self.assertEqual(0, self.cli("enable")[0])
            ready, notify = os.pipe()
            control, release = os.pipe()
            child = os.fork()
            if child == 0:
                try:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    os.close(ready)
                    os.close(release)
                    if effects.start_stdio().current():
                        os.write(notify, b"R")
                        os.read(control, 1)
                finally:
                    os._exit(63)
            os.close(notify)
            os.close(control)
            try:
                self.assertEqual([ready], select.select([ready], [], [], 20)[0])
                self.assertEqual(b"R", os.read(ready, 1))
                # Whether the signalled child is already gone when disable
                # reads it is a race; either answer is a measured one.
                self.assertIn(self.cli("disable")[0], {0, 35})
            finally:
                os.close(ready)
                os.close(release)
                _, status = os.waitpid(child, 0)
            self.assertTrue(os.WIFSIGNALED(status))
            self.assertEqual(signal.SIGTERM, os.WTERMSIG(status))
            # The registered child is reaped. The independent final OS check
            # can now prove departure even if the first read raced with exit,
            # and with every §7 check measured the receipt completes.
            code, evidence = self.cli("disable")
            self.assertEqual(0, code, evidence)
            self.assertIs(evidence["receipt"]["checks"]["no_live_endpoint"], True)

    def test_stdio_process_readback_requires_measurable_native_identity(self):
        from floati.cross_installed import observe_stdio
        from floati.quiet_window import NativeHost

        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as child:
            token = NativeHost().identity(child.pid)
            record = dict(schema_version=2, pid=child.pid, start_token=token)
            try:
                self.assertEqual("stdio", observe_stdio(record))
                self.assertEqual("pending", observe_stdio(dict(record, start_token="unqualified")))
            finally:
                child.stdin.close()
                child.wait(timeout=20)
        self.assertEqual("inert", observe_stdio(record))

    def test_fresh_root_previews_and_help_leave_complete_inventory_and_network_untouched(self):
        global _audit_events, _audit_root
        def census():
            return [(p.relative_to(self.root), p.stat().st_dev, p.stat().st_ino)
                    for p in (self.root, *self.root.rglob("*"))]

        before = census()
        _audit_root = self.root
        _audit_events = []
        try:
            with patch("floati.cross_optin.open_backend", side_effect=AssertionError("unexpected store access")):
                for args in (("enable", "--preview"), ("disable", "--dry-run")):
                    with self.subTest(args=args):
                        code, evidence = self.cli(*args)
                        self.assertEqual(0, code, evidence)
                        self.assertEqual("preview", evidence["state"])
                for args in (("cross", "--help"), ("cross", "enable", "--help"), ("cross", "disable", "--help")):
                    with redirect_stdout(StringIO()):
                        self.assertEqual(0, main(args))
            self.assertEqual(before, census())
            self.assertEqual([], _audit_events)
        finally:
            _audit_events = None
            _audit_root = None

    def test_installed_ssh_commands_refuse_before_io_when_the_store_is_unqualified(self):
        for command in (("endpoint", "--stdio"), ("pair", "relay")):
            with self.subTest(command=command), TemporaryDirectory() as home:
                with (Path(home) / "protocol").open("w+b") as protocol:
                    protocol.write(b"unread envelope")
                    protocol.seek(0)
                    result = subprocess.run([sys.executable, "-B", "-m", "floati", "cross", *command],
                                            env=dict(os.environ, HOME=home), stdin=protocol,
                                            capture_output=True, timeout=15)
                    self.assertEqual(0, protocol.tell())
                self.assertEqual(20, result.returncode)
                self.assertEqual(b"", result.stdout)
                self.assertEqual(b"cross_key_store_unavailable\n", result.stderr)
                self.assertEqual(["protocol"], sorted(os.listdir(home)))

    def test_killed_store_intent_requires_explicit_settlement_and_preserves_corruption(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome
        from floati.root import FloatiRoot

        # The adapter's timeout kills the fixture helper with its request queued.
        scratch = self.root.parent / "helper"
        scratch.mkdir()
        backend = FixtureBackend(scratch)
        self.addCleanup(KeystoreFoundationTests._release_on_exit, backend)
        store = backend.store(FloatiRoot.open_direct_home(self.root))
        slot = "sentinel"
        self.assertIs(WriteOutcome.APPLIED, store.replace(slot, None, b"prior"))
        store.timeout = 1
        backend.hold()
        self.assertIs(WriteOutcome.UNKNOWN, store.replace(slot, b"prior", b"successor"))
        intent, = (self.root / "cross-keystore").glob("*.intent")
        saved = intent.read_bytes()
        backend.release()
        self.assertIs(ReadOutcome.UNKNOWN, store.observe(slot).outcome,
                      "ordinary read settled a killed writer's intent")
        self.assertEqual(saved, intent.read_bytes())

        corrupt = json.loads(saved)
        corrupt["state"] = []
        damaged = json.dumps(corrupt, sort_keys=True).encode("ascii")
        intent.write_bytes(damaged)
        with store.maintenance() as grant:
            self.assertIs(ReadOutcome.UNKNOWN, store.repair_intent(slot, grant).outcome)
        self.assertEqual(damaged, intent.read_bytes())

        intent.write_bytes(saved)
        with store.maintenance() as grant:
            after = store.repair_intent(slot, grant)
        self.assertEqual((ReadOutcome.PRESENT, b"successor"), (after.outcome, after.value))
        self.assertFalse(intent.exists())
        self.assertEqual(after, store.observe(slot))

    def test_installed_disable_removes_only_attributable_empty_store_intent_inventory(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore, WriteOutcome
        from floati.root import FloatiRoot

        for case in ("owned", "foreign-file", "foreign-replacement"):
            with self.subTest(case=case):
                self.root = self.root.parent / case
                self.root.mkdir(mode=0o700)
                root = FloatiRoot.open_direct_home(self.root)
                install = self.root.parent / (case + "-installation")
                (install / ".floati-install").mkdir(mode=0o700, parents=True)
                store = FixtureStore()
                effects = cross_optin.InstalledInventory(root, store, install)
                effects.unit_directories = (self.root.parent / (case + "-units"),)
                with patch.object(cross_optin, "open_backend", return_value=(store, effects)), (
                    patch.object(cross_optin, "confirm", return_value=True)
                ):
                    self.assertEqual(0, self.cli("enable")[0])
                    scratch = self.root.parent / (case + "-helper")
                    scratch.mkdir()
                    platform = FixtureBackend(scratch).store(root)
                    self.assertIs(WriteOutcome.APPLIED, platform.replace("sentinel", None, b"fixture"))
                    self.assertIs(WriteOutcome.APPLIED, platform.replace("sentinel", b"fixture", None))
                    directory = self.root / "cross-keystore"
                    if case == "foreign-file":
                        (directory / "keep").write_bytes(b"foreign")
                    if case == "foreign-replacement":
                        directory.rename(self.root / "kept-original")
                        directory.mkdir(mode=0o700)
                    code, evidence = self.cli("disable")
                    self.assertEqual("confirmed", evidence["independent_denial"])
                    self.assertEqual(case != "owned", directory.is_dir())
                    if case == "owned":
                        self.assertEqual(0, code, evidence)
                        rows = {row["item"]: row["class"] for row in evidence["receipt"]["items"]}
                    else:
                        self.assertEqual(35, code, evidence)
                        rows = {row["item"]: row["class"] for row in evidence["inventory"]}
                    self.assertEqual("confirmed_absent" if case == "owned" else "unproved", rows.get("store-intents"))
                    if case == "foreign-file":
                        self.assertEqual(b"foreign", (directory / "keep").read_bytes())

    def fixture(self):
        from floati.cross_keystore import FixtureStore
        from floati import cross_optin
        store = FixtureStore()
        inventory = Inventory()
        self.enterContext(patch.object(cross_optin, "open_backend", return_value=(store, inventory)))
        self.enterContext(patch.object(cross_optin, "outside_seat"))
        return store, inventory

    def enterContext(self, manager):
        # Floati's oldest supported Python predates TestCase.enterContext.
        result = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return result

    def reader(self, store):
        return CrossJournal(self.root / "cross", anchor_store=store.anchor, quota_store=store.quota,
                            enable_approval=lambda phase, body: False)

    def operator_terminal(self, cwd, answer):
        import pty

        pid, descriptor = pty.fork()
        if pid == 0:
            try:
                os.chdir(cwd)
                _operator_result(self.root)
                sys.stdout.flush()
            except BaseException:
                import traceback
                traceback.print_exc()
                os._exit(1)
            os._exit(0)
        screen, replied = b"", False
        began = monotonic()
        finished = False
        try:
            while True:
                remaining = _BOUND - (monotonic() - began)
                readable, _, _ = select.select([descriptor], [], [], max(0, remaining))
                self.assertTrue(readable, f"terminal bound={_BOUND}s elapsed={monotonic()-began:.2f}s load={os.getloadavg()}")
                try:
                    data = os.read(descriptor, 65536)
                except OSError as exc:
                    if exc.errno != EIO:
                        raise
                    data = b""
                if not data:
                    finished = True
                    break
                screen += data
                prompt = _PROMPT.search(screen)
                if prompt and not replied:
                    os.write(descriptor, answer(screen, prompt.group(1)) + b"\n")
                    replied = True
        finally:
            os.close(descriptor)
            if not finished:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            _, status = os.waitpid(pid, 0)
        self.assertEqual(0, status, screen)
        result, = (json.loads(line) for line in screen.splitlines() if line.startswith(b'{"code":'))
        return result, replied

    def test_controlling_terminal_approves_exact_inventory_only_outside_a_seat(self):
        from floati.seat_declaration import SEAT_MARKER

        outside = self.root.parent / "operator"
        seat = self.root.parent / "seat"
        outside.mkdir()
        seat.mkdir()
        (seat / SEAT_MARKER).write_text("{}", encoding="ascii")

        def check_panel(screen, challenge):
            lines = screen.decode("utf-8").replace("\r\n", "\n").splitlines()
            self.assertEqual("Turn on cross-machine for this Floati folder: " + str(self.root), lines[0])
            self.assertIn("It opens no port and starts no background service.", lines)
            self.assertIn("  floati cross status --root " + str(self.root), lines)
            self.assertIn("keychain items" if sys.platform == "darwin" else "Secret Service items", "\n".join(lines))
            self.assertFalse([line for line in lines if line.startswith("{")], "a person got the raw record")
            self.assertEqual([], list(self.root.iterdir()))
            return challenge

        without_terminal = subprocess.run(
            [sys.executable, "-B", "-c",
             "from tests.test_cross_optin import _operator_result; import sys; _operator_result(sys.argv[1])",
             str(self.root)], cwd=outside, start_new_session=True,
            env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1])),
            input=b"yes\n", capture_output=True, timeout=_BOUND, check=True,
        )
        detached = json.loads(without_terminal.stdout)
        in_seat, prompted = self.operator_terminal(seat, check_panel)
        self.assertFalse(prompted)
        declined, prompted = self.operator_terminal(outside, lambda screen, code: b"wrong")
        self.assertTrue(prompted)
        for result in (detached, in_seat, declined):
            self.assertEqual(20, result["code"], result)
            self.assertEqual("cross_human_act_unavailable", result["evidence"]["code"])
            self.assertFalse(result["anchor"])
            self.assertEqual([], result["items"])
        self.assertEqual([], list(self.root.iterdir()))

        accepted, prompted = self.operator_terminal(outside, check_panel)
        self.assertTrue(prompted)
        self.assertEqual(0, accepted["code"], accepted)
        self.assertTrue(accepted["anchor"])
        self.assertIn("sentinel", accepted["items"])
        self.assertIn("anchor", [item["item"] for item in accepted["evidence"]["inventory"]])
        records = CrossJournal(self.root / "cross").inspect_disk().records
        enable = [row for row in records if row.get("phase") in {"enable_started", "enable_complete"}]
        self.assertEqual([("enable_started", 2), ("enable_complete", 2)],
                         [(row["phase"], row["schema_version"]) for row in enable])
        template, _, _ = tuple(_published_enable_vectors())[-1]
        start, complete = enable
        self.assertEqual(sha256(_panel_preimage(template, start)).hexdigest(),
                         start["human_act"]["rendered_digest"])
        from floati.cross_coordinates import semantic
        self.assertEqual(sha256(encode_frame(semantic(start))[:-1]).hexdigest(), complete["approval_sha256"])

    def test_completion_and_review_verify_the_published_issuing_panel_vectors(self):
        from floati.cross_attended import approved_completion, review_item
        from floati.errors import ProtocolRefusal

        for template, start, vectors in _published_enable_vectors():
            with self.subTest(template=template):
                preimage = _panel_preimage(template, start)
                rendered = start["human_act"]["rendered_digest"]
                self.assertEqual(rendered, sha256(preimage).hexdigest())
                try:
                    complete = approved_completion(start)
                except ProtocolRefusal as exc:
                    self.fail(f"Published approval for {template} refused with {exc.code}")
                review = review_item(start, complete)
                self.assertEqual(rendered, review["rendered_digest"])
                if vectors is not None:
                    self.assertEqual(vectors, (len(preimage), rendered, complete["approval_sha256"],
                                               review["transition_sha256"], review["id"],
                                               sha256(encode_frame(review)[:-1]).hexdigest()))

    def test_resume_preserves_historical_terminal_approval_in_both_record_formats(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from tests.cross_journal_harness import CrossJournal as HistoricalJournal

        template, fixture, _ = next(_published_enable_vectors())
        for version in (1, 2):
            with self.subTest(version=version):
                self.root = self.root.parent / f"historical-{version}"
                self.root.mkdir()
                store, inventory = FixtureStore(), Inventory()
                start = dict(fixture, schema_version=version, enable_generation=1, plan=cross_optin._plan(
                    cross_optin.FloatiRoot.open_direct_home(self.root)))
                start["human_act"] = dict(fixture["human_act"],
                                          rendered_digest=sha256(_panel_preimage(template, start)).hexdigest())
                effects = cross_optin._EnableInventory(inventory)
                journal = HistoricalJournal(self.root / "cross", anchor_store=store.anchor, quota_store=store.quota,
                                            enable_inventory=effects, enable_approval=lambda phase, body: body == start)
                effects.journal = journal
                def historical_writer(enable_id, generation, token, plan, *, schema_version):
                    body = dict(start, enable_id=enable_id, enable_generation=generation, token=token,
                                plan=plan, schema_version=schema_version)
                    body["human_act"] = dict(start["human_act"],
                                             rendered_digest=sha256(_panel_preimage(template, body)).hexdigest())
                    return body

                # Issue through the old panel encoder only to create the historical input.
                with patch("floati.cross_journal.approved_start", side_effect=historical_writer):
                    journal.create(start["enable_id"], enable_generation=1, attended=start)
                with patch.object(cross_optin, "open_backend", return_value=(store, inventory)), (
                    patch.object(cross_optin, "confirm", side_effect=AssertionError("resume cannot ask again"))
                ):
                    code, evidence = self.cli("enable", "--resume")
                    self.assertEqual(0, code, evidence)
                    review, = journal.attended_reviews()
                    self.assertEqual(start["human_act"]["rendered_digest"], review["rendered_digest"])
                    self.assertEqual(sha256(encode_frame(start)[:-1]).hexdigest(), review["approval_sha256"])
                    self.assertEqual(0, self.cli("enable", "--resume")[0])
                    self.assertEqual((review,), journal.attended_reviews())

    def review_mutations(self):
        """Run the attended witness against the three review mutations on demand."""
        from floati import cross_optin
        from floati.errors import ProtocolRefusal

        outside_refusal = ProtocolRefusal("cross_human_act_unavailable", "fixture refusal")
        mutations = (
            ("O1", patch.object(cross_optin, "confirm", return_value=False)),
            ("O2", patch.object(cross_optin, "outside_seat", side_effect=outside_refusal)),
            ("O4", patch.object(cross_optin, "_ITEMS", tuple(item for item in cross_optin._ITEMS if item != "anchor"))),
        )
        for name, mutation in mutations:
            with self.subTest(mutation=name), mutation:
                result = unittest.TestResult()
                witness = CrossOptinTests("test_controlling_terminal_approves_exact_inventory_only_outside_a_seat")
                witness.run(result)
                self.assertEqual(1, result.testsRun)
                self.assertEqual([], result.errors)
                self.assertEqual(1, len(result.failures), f"{name} survived")
                print(f"{name} KILLED by {witness.id()}")

    def test_enable_refuses_before_any_review_when_the_reply_channel_directory_is_unusable(self):
        """FLOATI-CROSS-SOCKET-PATH-1: the person who can act reads the words, at enable, before anything is written."""
        from floati.cross_channel import channel_directory

        store, _ = self.fixture()
        # An owner of this root already made its channel key (a listener or an endpoint ran before): its directory
        # is known, so enable can find it unusable. With no key, the first owner names a fresh directory.
        cross = self.root.resolve() / "cross"
        cross.mkdir(mode=0o700)
        occupied = channel_directory(cross, create=True)
        planted = sorted(path.relative_to(self.root) for path in self.root.rglob("*"))
        occupied.write_bytes(b"")
        occupied.chmod(0o600)  # owner-only and this user's: only "is it a directory" can refuse it
        self.addCleanup(lambda: occupied.rmdir() if occupied.is_dir() else occupied.unlink(missing_ok=True))
        reviewed = []
        with patch("floati.cross_optin.confirm", side_effect=lambda start: reviewed.append(start) or True):
            code, evidence = self.cli("enable")
        self.assertNotEqual(0, code, evidence)
        self.assertEqual(("cross_channel_unavailable",
                          f"Floati could not open the channel that carries replies on this machine, at {occupied}.",
                          f"Floati needs {occupied} to be a folder that only you can open. "
                          "Move aside whatever is there, then try again."),
                         (evidence.get("code"), evidence.get("detail"), evidence.get("remedy")), evidence)
        self.assertEqual([], reviewed, "the enable was offered for review before the refusal")
        self.assertEqual(planted, sorted(path.relative_to(self.root) for path in self.root.rglob("*")))
        self.assertIsNone(store.anchor.read())
        occupied.unlink()
        occupied.mkdir(mode=0o700)
        occupied.chmod(0o750)  # a real directory, but others can open it
        with patch("floati.cross_optin.confirm", side_effect=lambda start: reviewed.append(start) or True):
            code, evidence = self.cli("enable")
        self.assertEqual("cross_channel_unavailable", evidence.get("code"), evidence)
        self.assertEqual([], reviewed)
        occupied.chmod(0o700)
        with patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(0, code, evidence)

    def test_enable_passes_a_foreign_squat_and_leaves_the_rotation_to_the_first_owner(self):
        """R2: enable never makes or rotates the key. Another user's directory at the derived name is not a refusal
        here: the first owner rotates the key, and nothing the person can do at enable would move it."""
        from floati.cross_channel import channel_directory

        store, _ = self.fixture()
        cross = self.root.resolve() / "cross"
        cross.mkdir(mode=0o700)
        squatted = channel_directory(cross, create=True)
        squatted.mkdir(mode=0o700)
        self.addCleanup(squatted.rmdir)
        key = cross / "channel-token"
        before = key.read_bytes()
        real = Path.lstat

        def lstat(path, *args, **kwargs):
            info = real(path, *args, **kwargs)
            if Path(path) != squatted:
                return info
            fields = list(info[:10])
            fields[4] = os.geteuid() + 1
            return os.stat_result(fields)

        with patch.object(Path, "lstat", lstat), patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(0, code, evidence)
        self.assertEqual(before, key.read_bytes(), "enable rotated the key")

    def test_terminal_refusal_writes_nothing_and_affirmative_enable_has_one_review(self):
        store, _ = self.fixture()
        with patch("floati.cross_optin.confirm", return_value=False):
            code, evidence = self.cli("enable")
        self.assertEqual(20, code, evidence)
        self.assertEqual([], list(self.root.iterdir()))
        self.assertIsNone(store.anchor.read())
        with patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(0, code, evidence)
        self.assertEqual("enabled", evidence["state"])
        self.assertIsInstance(store.anchor.read(), Anchor)
        reader = self.reader(store)
        self.assertEqual(1, len(reader.attended_reviews()))
        self.assertEqual(0, self.cli("enable", "--resume")[0])
        self.assertEqual(1, len(reader.attended_reviews()))

    def test_resume_resolves_the_original_create_after_an_outstanding_return(self):
        from floati.cross_keystore import WriteOutcome
        store, _ = self.fixture()
        store.interrupt_next(WriteOutcome.OUTSTANDING)
        with patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(35, code, evidence)
        self.assertEqual(35, self.cli("enable", "--resume")[0])
        store.settle(applied=True)
        self.assertIsInstance(store.anchor.read(), EnableCreate)
        code, evidence = self.cli("enable", "--resume")
        self.assertEqual(0, code, evidence)
        self.assertEqual(1, len(self.reader(store).attended_reviews()))

    def test_resume_at_anchor_installation_and_completion_keeps_original_review(self):
        from floati.cross_keystore import FixtureStore, WriteOutcome
        from floati import cross_optin

        for count in (1, 2):
            for applied in (False, True):
                with self.subTest(count=count, applied=applied):
                    self.root = self.root.parent / f"fleet-{count}-{int(applied)}"
                    self.root.mkdir()
                    store, inventory = FixtureStore(), Inventory()
                    replace = store.replace
                    interrupted = False

                    def lose_return(slot, expected, successor):
                        nonlocal interrupted
                        if not interrupted and isinstance(successor, Anchor) and successor.trust[2] == count:
                            interrupted = True
                            return replace(slot, expected, successor, outcome=WriteOutcome.UNKNOWN)
                        return replace(slot, expected, successor)

                    with patch.object(cross_optin, "open_backend", return_value=(store, inventory)), (
                        patch.object(cross_optin, "outside_seat")
                    ), patch.object(cross_optin, "confirm", return_value=True):
                        with patch.object(store, "replace", side_effect=lose_return):
                            code, evidence = self.cli("enable")
                            self.assertEqual(35, code, evidence)
                            self.assertTrue(interrupted)
                            self.assertEqual(35, self.cli("enable", "--resume")[0])
                        store.settle(applied=applied)
                        code, evidence = self.cli("enable", "--resume")
                        self.assertEqual(0, code, evidence)
                        reader = self.reader(store)
                        old_review, = reader.attended_reviews()
                        self.assertEqual(0, self.cli("enable", "--resume")[0])
                        self.assertEqual((old_review,), reader.attended_reviews())

    def test_disable_retires_the_journal_stop_and_reports_pending_teardown(self):
        store, inventory = self.fixture()
        with patch("floati.cross_optin.confirm", return_value=True):
            self.assertEqual(0, self.cli("enable")[0])
        original_remove = inventory.remove
        checks = {"unit_absent": True, "unit_not_loadable": True, "no_listener": False, "no_live_endpoint": True}
        with self.subTest(interruption="key removal"):
            def fail_key_removal(item, start, proof):
                if item == "sentinel":
                    raise OSError(EIO, "fixture store item removal failed")
                original_remove(item, start, proof)

            with patch.object(inventory, "remove", side_effect=fail_key_removal):
                code, evidence = self.cli("disable")
            self.assertEqual(35, code, evidence)
            self.assertEqual("confirmed", evidence["independent_denial"])
            self.assertEqual("pending", evidence.get("physical_teardown"))
            outcomes = {item["item"]: item["class"] for item in evidence["inventory"]}
            self.assertIn("sentinel", inventory.items)
            # B-1: the configuration goes last, after the final checks, so it is still unproved here.
            self.assertEqual({"anchor": "confirmed_absent", "ballast": "confirmed_absent",
                              "configuration": "unproved", "gate": "confirmed_absent",
                              "sentinel": "unproved", "unit": "unproved"}, outcomes)
            self.assertEqual({key: None for key in checks}, evidence["checks"])
        with patch.object(inventory, "checks", return_value=checks):
            code, evidence = self.cli("disable")
        self.assertEqual(35, code, evidence)
        self.assertEqual("cross_closeout_unproved", evidence["code"])
        self.assertEqual("receipt", evidence["step"])
        self.assertEqual("published", evidence["journal"])
        self.assertEqual("confirmed", evidence["independent_denial"])
        self.assertEqual("pending", evidence.get("physical_teardown"))
        self.assertEqual(checks, evidence["checks"])
        # B-1: every item but the configuration is gone; it waits for checks that pass.
        self.assertEqual({"configuration": "unproved"},
                         {item["item"]: item["class"] for item in evidence["inventory"]
                          if item["class"] != "confirmed_absent"})
        self.assertEqual({"configuration"}, set(inventory.items))
        phases = [row.get("phase") for row in self.reader(store).inspect_disk().records]
        self.assertIn("disable_started", phases)
        self.assertNotIn("disable_complete", phases)
        self.assertIsNone(store.anchor.read())

    def test_disable_confirms_measured_removal_and_replays_its_receipt(self):
        store, inventory = self.fixture()
        with patch("floati.cross_optin.confirm", return_value=True):
            self.assertEqual(0, self.cli("enable")[0])
        ballast = self.root / "cross" / "closeout.ballast"
        self.assertTrue(ballast.is_file())
        expected = {"anchor", "ballast", *inventory.items}
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertIsNone(store.anchor.read())
        self.assertEqual({}, inventory.items)
        self.assertFalse(ballast.exists())
        self.assertEqual("complete", evidence["state"])
        receipt = evidence["receipt"]
        self.assertEqual(expected, {item["item"] for item in receipt["items"]})
        self.assertEqual({"confirmed_absent"}, {item["class"] for item in receipt["items"]})
        self.assertEqual({"removed_and_verified"}, {item["cause"] for item in receipt["items"]})
        self.assertTrue(all(receipt["checks"].values()))
        code, replay = self.cli("disable")
        self.assertEqual(0, code, replay)
        self.assertEqual(receipt, replay["receipt"])
        self.assertEqual(6, len(receipt["items"]))
        self.assertNotIn("store-intents", expected)
        for result in (evidence, replay, self.cli("status")[1]):
            self.assertNotIn("Floati verified removal", " ".join(result["stop"]))

    def test_disable_refuses_history_from_another_root_before_cleanup(self):
        from floati.cross_keystore import FixtureStore
        from tests.cross_journal_harness import materialize, snapshot

        origin = self.root
        foreign = origin.parent / "foreign"
        foreign.mkdir()
        source_store, source_inventory = FixtureStore(), Inventory()
        target_store, target_inventory = FixtureStore(), Inventory()
        stores = {str(origin): (source_store, source_inventory), str(foreign): (target_store, target_inventory)}
        with patch("floati.cross_optin.open_backend", side_effect=lambda root, *_: stores[str(root.tenant_home)]), (
            patch("floati.cross_optin.confirm", return_value=True)
        ):
            self.assertEqual(0, self.cli("enable")[0])
            for complete in (False, True):
                with self.subTest(complete=complete):
                    self.root = origin
                    with patch.object(source_inventory, "checks",
                                      wraps=source_inventory.checks) as checks:
                        if not complete:
                            checks.return_value = {}
                        code, evidence = self.cli("disable")
                    self.assertEqual(0 if complete else 35, code, evidence)
                    self.assertEqual("confirmed", evidence["independent_denial"])
                    image = snapshot(origin / "cross")
                    materialize(image, foreign / "cross")
                    self.root = foreign
                    with patch.object(target_inventory, "inventory", wraps=target_inventory.inventory) as measure:
                        code, evidence = self.cli("disable")
                    self.assertEqual(20, code, evidence)
                    self.assertEqual("cross_closeout_attribution_unproved", evidence["code"])
                    self.assertNotEqual("complete", evidence.get("state"))
                    self.assertNotEqual("confirmed", evidence.get("independent_denial"))
                    measure.assert_not_called()
                    self.assertEqual(image, snapshot(foreign / "cross"))

    def test_fresh_attendance_adopts_only_an_unbound_genesis(self):
        from tests.cross_journal_harness import snapshot

        store, _ = self.fixture()
        directory = self.root / "cross"
        with patch("floati.cross_optin.confirm", return_value=True):
            with patch.object(Storage, "append", side_effect=OSError(EIO, "fixture interruption")):
                code, evidence = self.cli("enable")
            self.assertEqual(35, code, evidence)
            genesis = CrossJournal(directory).inspect_disk()
            image = snapshot(directory)
            self.assertIsNotNone(genesis.journal_id)
            self.assertEqual((), genesis.records)
            self.assertIsNone(store.anchor.read())
            self.assertEqual(20, self.cli("enable", "--resume")[0])
            code, evidence = self.cli("enable")
        self.assertEqual(0, code, evidence)
        reader = self.reader(store)
        self.assertNotEqual(genesis.journal_id, reader.read_committed(require_settled=True).journal_id)
        self.assertEqual(1, len(reader.attended_reviews()))
        self.assertEqual(0, self.cli("disable")[0])
        for name in snapshot(directory):
            (directory / name).unlink()
        for name, payload in image.items():
            (directory / name).write_bytes(payload)
        with patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(35, code, evidence)
        self.assertEqual("provenance", evidence["step"])
        self.assertIsNone(store.anchor.read())
        self.assertEqual(image, snapshot(directory))

    def test_fresh_attendance_adopts_directory_with_independent_new_root_proof(self):
        store, _ = self.fixture()
        (self.root / "cross").mkdir()
        with patch("floati.cross_optin.confirm", return_value=True):
            code, evidence = self.cli("enable")
        self.assertEqual(0, code, evidence)
        self.assertIsInstance(store.anchor.read(), Anchor)

    def test_disable_disposes_partial_enable_inventory_under_the_same_stop(self):
        from floati.cross_keystore import WriteOutcome

        store, inventory = self.fixture()
        replace = store.replace

        def interrupt_initial_anchor(slot, expected, successor):
            if isinstance(expected, EnableCreate) and isinstance(successor, Anchor):
                return replace(slot, expected, successor, outcome=WriteOutcome.UNAPPLIED)
            return replace(slot, expected, successor)

        with patch.object(store, "replace", side_effect=interrupt_initial_anchor), (
            patch("floati.cross_optin.confirm", return_value=True)
        ):
            self.assertEqual(35, self.cli("enable")[0])
        self.assertIsInstance(store.anchor.read(), EnableCreate)
        self.assertIn("sentinel", inventory.items)
        code, evidence = self.cli("disable")
        self.assertEqual(0, code, evidence)
        self.assertIsNone(store.anchor.read())
        self.assertEqual({}, inventory.items)
        self.assertEqual(20, self.cli("enable", "--resume")[0])

    def test_completed_enable_retries_after_lawful_pair_activation(self):
        from floati import cross_optin
        from floati.cross_pair_storage import JournalOpenings
        from floati.root import FloatiRoot
        from tests.cross_pair_fixtures import seed_activation

        store, inventory = self.fixture()
        with patch("floati.cross_optin.confirm", return_value=True):
            code, initial = self.cli("enable")
        self.assertEqual(0, code, initial)
        root = FloatiRoot.open_direct_home(self.root)
        _, enable_inventory = cross_optin._journal(root, store, inventory, approve=lambda phase, start: False)
        journal = CrossJournal.for_root(
            root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
            enable_inventory=enable_inventory, enable_approval=lambda phase, body: False,
            prove_pair_material=lambda record, *, phase: True,
        )
        seed_activation(journal, JournalOpenings(journal).open("S"), "a" * 32, "peer")
        before = journal.read_committed(require_settled=True)
        self.assertGreater(store.anchor.read().trust[2], 2)
        original_review = journal.attended_reviews()
        code, retry = self.cli("enable", "--resume")
        self.assertEqual(0, code, retry)
        self.assertEqual(initial, retry)
        self.assertEqual(before, journal.read_committed(require_settled=True))
        self.assertEqual(original_review, journal.attended_reviews())

    def test_missing_journal_after_anchor_removal_cannot_become_a_fresh_enable(self):
        store, _ = self.fixture()
        with patch("floati.cross_optin.confirm", return_value=True):
            self.assertEqual(0, self.cli("enable")[0])
            self.assertTrue(store.anchor.compare_and_set(store.anchor.read(), None))
            (self.root / "cross").rename(self.root.parent / "saved-cross")
            code, evidence = self.cli("enable")
        self.assertIn(code, {20, 35}, evidence)
        self.assertEqual([], list(self.root.iterdir()))
        self.assertIsNone(store.anchor.read())

    def test_store_outcomes_fence_following_effects_until_independent_settlement(self):
        from floati.cross_keystore import FixtureStore, ReadOutcome, WriteOutcome
        for outcome in WriteOutcome:
            with self.subTest(outcome=outcome):
                store = FixtureStore()
                self.assertIs(outcome, store.replace("sentinel", None, b"fixture", outcome=outcome))
                expected = {
                    WriteOutcome.APPLIED: ReadOutcome.PRESENT,
                    WriteOutcome.UNAPPLIED: ReadOutcome.CONFIRMED_ABSENT,
                    WriteOutcome.OUTSTANDING: ReadOutcome.OUTSTANDING,
                    WriteOutcome.UNKNOWN: ReadOutcome.UNKNOWN,
                }
                self.assertIs(expected[outcome], store.observe("sentinel").outcome)
                if outcome in {WriteOutcome.OUTSTANDING, WriteOutcome.UNKNOWN}:
                    self.assertIs(outcome, store.replace("anchor", None, b"must not apply"))
                    store.settle(applied=True)
                    self.assertEqual(b"fixture", store.observe("sentinel").value)
                    self.assertIs(ReadOutcome.CONFIRMED_ABSENT, store.observe("anchor").outcome)


# A stand-in for the Secret Service client, with its arguments and exit codes. With a `hold` file present it hands
# its request to a detached backend process that keeps none of the helper's
# descriptors, then hangs. The backend applies the request only on `release`,
# whether or not the helper is still alive: queued backend work outliving the
# helper, which is the R8.2 case.
_FIXTURE_HELPER = '''
import os, sys, time
backend = os.environ["FLOATI_FIXTURE_BACKEND"]
verb, words = sys.argv[2], sys.argv[3:]  # argv[1] is the bus path, which this fixture has no use for
item = os.path.join(backend, "item-" + words[-1].replace("/", "-"))
def apply(data):
    if data is None:
        try:
            os.unlink(item)
        except FileNotFoundError:
            pass
        return
    with open(item + ".tmp", "wb") as handle:
        handle.write(data)
    os.replace(item + ".tmp", item)
if verb == "serve":
    for question in sys.stdin:  # "<number> <slot>", repeated ahead of its answer.
        slot = question.split()[1]
        try:
            with open(os.path.join(backend, "item-" + slot.replace("/", "-")), "rb") as handle:
                code, value = 0, handle.read()
        except FileNotFoundError:
            code, value = 10, b""  # The client's answer for a completed search without a match.
        sys.stdout.buffer.write(question.encode() + bytes((code,)) + len(value).to_bytes(4, "big") + value)
        sys.stdout.buffer.flush()
    sys.exit(0)
if verb == "read":
    try:
        with open(item, "rb") as handle:
            sys.stdout.buffer.write(handle.read())
    except FileNotFoundError:
        sys.exit(10)  # The client's answer for a completed search without a match.
    sys.exit(0)
data = sys.stdin.buffer.read() if verb == "write" else None
if not os.path.exists(os.path.join(backend, "hold")):
    apply(data)
    sys.exit(0)
child = os.fork()
if child == 0:
    os.setsid()
    os.closerange(0, 4096)
    # The backend's first write: it exists until the backend's last write removes it.
    open(os.path.join(backend, "pending-%d" % os.getpid()), "w").close()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if os.path.exists(os.path.join(backend, "release")):
            apply(data)
            open(os.path.join(backend, "applied"), "w").close()
            break
        time.sleep(0.01)
    # The backend's last write: its owner waits for this marker to go.
    os.unlink(os.path.join(backend, "pending-%d" % os.getpid()))
    os._exit(0)
deadline = time.monotonic() + 20
while not os.path.exists(os.path.join(backend, "pending-%d" % child)) and time.monotonic() < deadline:
    time.sleep(0.005)
with open(os.path.join(backend, "queued.tmp"), "w") as handle:
    handle.write(str(os.getpid()))
os.replace(os.path.join(backend, "queued.tmp"), os.path.join(backend, "queued"))
time.sleep(60)
'''


class FixtureBackend:
    """A disposable helper and backend under the test's own temporary directory."""

    def __init__(self, directory):
        self.path = directory / "backend"
        self.path.mkdir()
        self.helper = directory / "fixture-secret-client"
        self.helper.write_text("#!" + sys.executable + " -B\n" + _FIXTURE_HELPER, encoding="utf-8")
        self.helper.chmod(0o700)

    def store(self, root):
        from floati.cross_keystore import SecretServiceStore

        store = SecretServiceStore(root, self.helper, self.path / "no-bus")
        store.environment["FLOATI_FIXTURE_BACKEND"] = str(self.path)
        return store

    def hold(self):
        (self.path / "hold").write_bytes(b"")

    def kill_helper_when_queued(self):
        """SIGKILL the helper from outside the adapter once its request is queued."""
        import threading

        def run():
            deadline = monotonic() + _BOUND
            while monotonic() < deadline:
                try:
                    pid = int((self.path / "queued").read_text())
                except (FileNotFoundError, ValueError):
                    select.select([], [], [], 0.01)
                    continue
                os.kill(pid, signal.SIGKILL)
                return

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    def release(self):
        """Let the queued backend work land, then wait for it."""
        (self.path / "hold").unlink()
        (self.path / "release").write_bytes(b"")
        deadline = monotonic() + _BOUND
        while not (self.path / "applied").exists():
            if monotonic() > deadline:
                raise AssertionError("the queued backend work never landed")
            select.select([], [], [], 0.01)
        self.wait_for_backends()
        for name in ("release", "applied", "queued"):
            (self.path / name).unlink()

    def wait_for_backends(self):
        """Wait until every detached backend has made its last write into this directory."""
        deadline = monotonic() + _BOUND
        while any(name.startswith("pending-") for name in os.listdir(self.path)):
            if monotonic() > deadline:
                raise AssertionError("a detached fixture backend outlived its bound")
            select.select([], [], [], 0.01)

    def write_outside_the_adapter(self, slot, value):
        from base64 import b64encode

        (self.path / ("item-" + slot.replace("/", "-"))).write_bytes(b64encode(value))


class KeystoreFoundationTests(unittest.TestCase):
    """R8.2 fence, admission, maintenance repair and installed teardown (car floati-20-foundation)."""

    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.count = 0

    def platform(self):
        from floati.root import FloatiRoot

        self.count += 1
        path = self.directory / f"fleet-{self.count}"
        path.mkdir(mode=0o700)
        scratch = self.directory / f"scratch-{self.count}"
        scratch.mkdir()
        backend = FixtureBackend(scratch)
        self.addCleanup(self._release_on_exit, backend)
        root = FloatiRoot.open_direct_home(path)
        return root, backend, backend.store(root)

    @staticmethod
    def _release_on_exit(backend):
        # A detached backend that a test left waiting lands its work and exits.
        # Its directory may go only after that backend's last write into it.
        if backend.path.is_dir():
            (backend.path / "release").write_bytes(b"")
            backend.wait_for_backends()

    def admission(self, call):
        from floati.errors import ProtocolRefusal

        with self.assertRaises(ProtocolRefusal) as caught:
            call()
        self.assertEqual("cross_key_store_unavailable", caught.exception.code)
        return getattr(caught.exception, "admission", None)

    def intent_bytes(self, root):
        return sorted(path.read_bytes() for path in (root.tenant_home / "cross-keystore").glob("*.intent"))

    def test_cleanup_waits_for_a_queued_backend_before_its_directory_goes(self):
        # A test that holds the backend and never releases it leaves detached
        # work queued. Cleanup releases it; that work then writes into `backend`.
        root, backend, store = self.platform()
        backend.hold()
        killer = backend.kill_helper_when_queued()
        try:
            store.replace("sentinel", None, b"A")
        finally:
            killer.join()
        self._release_on_exit(backend)
        self.assertTrue((backend.path / "applied").exists(),
                        "cleanup returned while the released backend still had its work to land")
        settled = sorted(os.listdir(backend.path))
        select.select([], [], [], 0.3)
        self.assertEqual(settled, sorted(os.listdir(backend.path)), "the backend wrote after cleanup returned")

    # -- R8.2: the conditional replacement fence -----------------------------

    def test_late_backend_work_after_helper_death_is_never_read_as_settled(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        for case, before, after in (("replacement", b"A", b"B"), ("delete", b"A", None), ("create", None, b"A")):
            with self.subTest(case=case):
                root, backend, store = self.platform()
                if before is not None:
                    self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, before))
                    self.assertEqual(before, store.observe("sentinel").value)
                backend.hold()
                killer = backend.kill_helper_when_queued()
                try:
                    outcome = store.replace("sentinel", before, after)
                finally:
                    killer.join()
                self.assertIn(outcome, {WriteOutcome.UNAPPLIED, WriteOutcome.UNKNOWN})
                backend.release()
                for fresh in (store, backend.store(root), backend.store(root)):
                    current = fresh.observe("sentinel")
                    self.assertIs(ReadOutcome.UNKNOWN, current.outcome,
                                  f"a late {case} landed after its helper died and was read as {current}")

    def test_adapter_killed_write_settles_only_under_maintenance_and_late_landing_stays_fenced(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        for case, before, after in (("replacement", b"A", b"B"), ("delete", b"A", None), ("create", None, b"A")):
            with self.subTest(case=case):
                root, backend, store = self.platform()
                if before is not None:
                    self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, before))
                store.timeout = 1
                backend.hold()
                self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", before, after))
                saved = self.intent_bytes(root)
                self.assertEqual(1, len(saved))
                self.assertIs(ReadOutcome.UNKNOWN, backend.store(root).observe("sentinel").outcome)
                self.assertEqual(saved, self.intent_bytes(root), "an ordinary read settled a killed intent")
                with store.maintenance() as grant:
                    repaired = store.repair_intent("sentinel", grant)
                expected = ReadOutcome.CONFIRMED_ABSENT if before is None else ReadOutcome.PRESENT
                self.assertIs(expected, repaired.outcome)
                self.assertEqual(before, repaired.value)
                self.assertEqual([], self.intent_bytes(root))
                backend.release()
                for fresh in (store, backend.store(root)):
                    self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
                    self.assertIs(WriteOutcome.UNKNOWN, fresh.replace("sentinel", before, after))

    def test_fence_controls_keep_ordinary_and_forward_outcomes(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(ReadOutcome.CONFIRMED_ABSENT, store.observe("sentinel").outcome)
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"A"))
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", b"A", b"B"))
        self.assertEqual(b"B", backend.store(root).observe("sentinel").value)
        self.assertIs(WriteOutcome.UNAPPLIED, store.replace("sentinel", b"A", b"C"))

        # A killed write that has already landed settles forward under repair.
        store.timeout = 1
        backend.hold()
        self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"B", b"C"))
        backend.release()
        self.assertIs(ReadOutcome.UNKNOWN, store.observe("sentinel").outcome)
        with store.maintenance() as grant:
            self.assertEqual(b"C", store.repair_intent("sentinel", grant).value)
        self.assertEqual(b"C", backend.store(root).observe("sentinel").value)
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", b"C", None))
        self.assertIs(ReadOutcome.CONFIRMED_ABSENT, store.observe("sentinel").outcome)

        # A value the adapter did not write is not a settled value.
        other, other_backend, other_store = self.platform()
        other_backend.write_outside_the_adapter("sentinel", b"foreign")
        self.assertIs(ReadOutcome.UNKNOWN, other_store.observe("sentinel").outcome)

    # -- Maintenance exclusion ----------------------------------------------

    def test_repair_requires_the_live_maintenance_grant_of_this_store(self):
        from floati.cross_keystore import WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"A"))
        store.timeout = 1
        backend.hold()
        self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"A", b"B"))
        saved = self.intent_bytes(root)
        other = backend.store(root)
        self.assertEqual("maintenance_exclusion_required", self.admission(lambda: store.repair_intent("sentinel")))
        with other.maintenance() as foreign:
            self.assertEqual("maintenance_exclusion_required",
                             self.admission(lambda: store.repair_intent("sentinel", foreign)))
            self.assertEqual("maintenance_exclusion_held", self.admission(lambda: store.maintenance().__enter__()))
        with store.maintenance() as grant:
            pass
        self.assertEqual("maintenance_exclusion_required", self.admission(lambda: store.repair_intent("sentinel", grant)))
        self.assertEqual(saved, self.intent_bytes(root))

    def test_interrupted_sentinel_removal_leaves_retirable_inventory_after_restart(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        for cut in ("intent", "fence"):
            with self.subTest(cut=cut):
                root, backend, store = self.platform()
                self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))
                target, method = (store, "_write_record") if cut == "intent" else (os, "replace")
                with patch.object(target, method, side_effect=OSError(EIO, cut)) as fault:
                    self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
                fault.assert_called_once()

                fresh = backend.store(root)
                if cut == "intent":
                    # Nothing was dispatched. A retry must still remove the sentinel.
                    self.assertEqual([], fresh.intent_slots())
                    self.assertEqual(b"fixture", fresh.observe("sentinel").value)
                    self.assertIs(WriteOutcome.APPLIED, fresh.replace("sentinel", b"fixture", None))
                else:
                    # The deletion landed. Only maintenance may settle the interrupted fence.
                    self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
                    self.assertEqual(["sentinel"], fresh.intent_slots())
                    self.assertEqual("disputed", fresh.intent_directory.observe())
                    with fresh.maintenance() as grant:
                        repaired = fresh.repair_intent("sentinel", grant)
                    self.assertIs(ReadOutcome.CONFIRMED_ABSENT, repaired.outcome)

                restarted = backend.store(root)
                self.assertIs(ReadOutcome.CONFIRMED_ABSENT, restarted.observe("sentinel").outcome)
                inventory = restarted.intent_directory
                self.assertEqual("owned", inventory.observe())
                inventory.remove()
                self.assertEqual("safe_absent", inventory.observe())

    def test_short_intent_write_never_publishes_or_dispatches(self):
        from floati.cross_keystore import WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))
        pwrite = os.pwrite

        def short(fd, data, offset):
            return pwrite(fd, data[:-1], offset)

        with patch.object(os, "pwrite", side_effect=short) as fault, patch.object(store, "_issue") as issue:
            self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
        fault.assert_called_once()
        issue.assert_not_called()
        fresh = backend.store(root)
        self.assertEqual([], self.intent_bytes(root))
        self.assertEqual(b"fixture", fresh.observe("sentinel").value)
        self.assertIs(WriteOutcome.APPLIED, fresh.replace("sentinel", b"fixture", None))
        self.assertEqual("owned", fresh.intent_directory.observe())

    def test_short_fence_write_preserves_prior_fence_and_repairable_intent(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))
        fence, = store.intents.glob("*.fence")
        before = fence.read_bytes()
        write, write_fence = os.write, store._write_fence

        def short_fence(slot, state):
            with patch.object(os, "write", lambda fd, data: write(fd, data[:-1])):
                write_fence(slot, state)

        with patch.object(store, "_write_fence", side_effect=short_fence) as fault:
            self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
        fault.assert_called_once()
        self.assertEqual(before, fence.read_bytes())
        fresh = backend.store(root)
        self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
        self.assertEqual(["sentinel"], fresh.intent_slots())
        self.assertEqual("disputed", fresh.intent_directory.observe())
        with fresh.maintenance() as grant:
            self.assertIs(ReadOutcome.CONFIRMED_ABSENT, fresh.repair_intent("sentinel", grant).outcome)
        fresh.intent_directory.remove()
        self.assertEqual("safe_absent", fresh.intent_directory.observe())

    def test_short_killed_marker_stays_pending_until_maintenance(self):
        from floati.cross_keystore import _KILLED, ReadOutcome, WriteOutcome

        pwrite = os.pwrite
        for stalled in (False, True):
            with self.subTest(stalled=stalled):
                root, backend, store = self.platform()
                cuts = []

                def short(fd, data, offset):
                    if offset == 0 and json.loads(data)["state"] == "killed":
                        cuts.append(offset)
                        data = data[:-1]
                    elif offset and stalled:
                        return 0
                    return pwrite(fd, data, offset)

                with patch.object(os, "pwrite", short), patch.object(store, "_issue", return_value=_KILLED) as issue:
                    self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", None, b"fixture"))
                issue.assert_called_once()
                self.assertEqual([0], cuts)
                fresh = backend.store(root)
                saved = self.intent_bytes(root)
                self.assertEqual(1, len(saved))
                self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
                self.assertIs(WriteOutcome.UNKNOWN, fresh.replace("sentinel", None, b"other"))
                with fresh.maintenance() as grant:
                    repaired = fresh.repair_intent("sentinel", grant)
                if stalled:
                    self.assertIs(ReadOutcome.UNKNOWN, repaired.outcome)
                    self.assertEqual(saved, self.intent_bytes(root))
                else:
                    self.assertIs(ReadOutcome.CONFIRMED_ABSENT, repaired.outcome)
                    self.assertEqual([], self.intent_bytes(root))

    def test_failed_fence_publication_preserves_a_replaced_staging_file(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))

        def swap(staging, destination):
            staging.unlink()
            staging.write_bytes(b"foreign")
            raise OSError(EIO, "interrupted publication")

        with patch.object(os, "replace", side_effect=swap) as publish:
            self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
        publish.assert_called_once()
        fresh = backend.store(root)
        self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
        with fresh.maintenance() as grant:
            self.assertIs(ReadOutcome.CONFIRMED_ABSENT, fresh.repair_intent("sentinel", grant).outcome)
        self.assertEqual(b"foreign", publish.call_args.args[0].read_bytes())
        self.assertEqual("disputed", fresh.intent_directory.observe())

    def test_an_interrupt_after_the_fence_landed_reaches_the_caller(self):
        from floati.cross_keystore import ReadOutcome, WriteOutcome

        for call in ("replace", "repair"):
            with self.subTest(call=call):
                root, backend, store = self.platform()
                self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))
                if call == "repair":
                    # Leave a dead writer's intent whose removal landed, for maintenance to settle.
                    with patch.object(os, "replace", side_effect=OSError(EIO, "fence")):
                        self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
                publish = os.replace

                def landed_then_interrupted(staging, destination):
                    publish(staging, destination)
                    signal.raise_signal(signal.SIGINT)

                with patch.object(os, "replace", side_effect=landed_then_interrupted) as fault:
                    with self.assertRaises(KeyboardInterrupt):
                        if call == "replace":
                            store.replace("sentinel", b"fixture", None)
                        else:
                            with store.maintenance() as grant:
                                store.repair_intent("sentinel", grant)
                fault.assert_called_once()

                # The interrupted settlement stays visible, and maintenance finishes it.
                fresh = backend.store(root)
                self.assertIs(ReadOutcome.UNKNOWN, fresh.observe("sentinel").outcome)
                self.assertEqual(["sentinel"], fresh.intent_slots())
                with fresh.maintenance() as grant:
                    self.assertIs(ReadOutcome.CONFIRMED_ABSENT, fresh.repair_intent("sentinel", grant).outcome)
                fresh.intent_directory.remove()
                self.assertEqual("safe_absent", fresh.intent_directory.observe())

    def test_a_cleanup_failure_never_replaces_an_interrupt(self):
        from floati.cross_keystore import WriteOutcome

        for cut in ("link", "replace"):
            with self.subTest(cut=cut):
                root, backend, store = self.platform()
                self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))

                def swapped_then_interrupted(staging, destination):
                    staging.unlink()
                    staging.write_bytes(b"foreign")
                    signal.raise_signal(signal.SIGINT)

                with patch.object(os, cut, side_effect=swapped_then_interrupted) as fault:
                    with self.assertRaises(KeyboardInterrupt):
                        store.replace("sentinel", b"fixture", None)
                fault.assert_called_once()
                self.assertEqual(b"foreign", fault.call_args.args[0].read_bytes())
                self.assertEqual("disputed", backend.store(root).intent_directory.observe())

    def test_a_staging_file_that_cannot_be_attributed_stops_the_dispatch(self):
        from floati.cross_keystore import WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"fixture"))
        link = os.link

        def published_then_swapped(staging, destination):
            link(staging, destination)
            staging.unlink()
            staging.write_bytes(b"foreign")

        with patch.object(os, "link", side_effect=published_then_swapped), patch.object(store, "_issue") as issue:
            self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"fixture", None))
        issue.assert_not_called()

    def test_maintenance_caller_repairs_only_an_admitted_store(self):
        from floati import cross_keystore, cross_optin
        from floati.cross_keystore import SecretServiceStore, WriteOutcome

        root, backend, store = self.platform()
        self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"A"))
        store.timeout = 1
        backend.hold()
        self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"A", b"B"))
        saved = self.intent_bytes(root)
        with patch.object(SecretServiceStore, "probe", return_value=backend.store(root)), (
            patch.object(cross_optin, "_plan", return_value={"store": "secret-service"})), (
            patch.object(cross_optin, "outside_seat")), (
            patch.object(cross_keystore, "_trusted_client", return_value=True)
        ):
            with patch.object(SecretServiceStore, "noninteractive", None):
                self.assertEqual("noninteractive_unqualified", self.admission(lambda: cross_optin.repair_store(root)))
            self.assertEqual(saved, self.intent_bytes(root))
            self.assertEqual({"sentinel": "present"}, cross_optin.repair_store(root))
        self.assertEqual([], self.intent_bytes(root))
        self.assertEqual(b"A", store.observe("sentinel").value)

    # -- Admission ------------------------------------------------------------

    def test_each_store_is_admitted_by_a_mode_of_its_own_and_an_unexamined_one_is_not(self):
        """Architect's R8.2 ruling: the base names nothing, and no setting or environment can name it."""
        from floati import cross_keystore
        from floati.cross_keystore import KeychainStore, SecretServiceStore, _ClientStore, _PlatformStore

        self.assertIsNone(_PlatformStore.noninteractive)
        self.assertNotIn("noninteractive", vars(_ClientStore))
        self.assertEqual({KeychainStore: "interaction-switched-off", SecretServiceStore: "never-answers-a-prompt"},
                         {kind: vars(kind).get("noninteractive") for kind in (KeychainStore, SecretServiceStore)})
        self.assertFalse(hasattr(cross_keystore, "_contract_ruling"))

        class Unexamined(_ClientStore):
            """The same client and files under a class that nobody has looked at."""

        root, backend, store = self.platform()
        plain = {name: value for name, value in vars(store).items() if name != "noninteractive"}

        class Unread(dict):
            def _read(self, *_):
                raise AssertionError("the admission of a store read the environment")
            __getitem__ = __contains__ = __iter__ = get = _read

        with patch.object(cross_keystore, "_trusted_client", return_value=True), patch.object(os, "environ", Unread()):
            for kind, admitted in ((KeychainStore, True), (SecretServiceStore, True), (Unexamined, False)):
                with self.subTest(kind=kind.__name__):
                    candidate = kind.__new__(kind)
                    vars(candidate).update(plain)
                    if admitted:
                        self.assertIs(candidate, candidate.qualified())
                        self.assertIs(candidate, candidate.qualified(maintenance=True))
                        continue
                    for maintenance in (False, True):
                        self.assertEqual("noninteractive_unqualified",
                                         self.admission(lambda: candidate.qualified(maintenance=maintenance)))

    def test_admission_refuses_each_unqualified_condition(self):
        from floati import cross_keystore
        from floati.errors import ProtocolRefusal
        from floati.cross_keystore import SecretServiceStore, WriteOutcome

        root, backend, store = self.platform()
        self.assertEqual("helper_unqualified", self.admission(store.qualified))
        trusted = patch.object(cross_keystore, "_trusted_client", return_value=True)
        interactive_safe = patch.object(SecretServiceStore, "noninteractive", "fixture")
        with trusted:
            with patch.object(SecretServiceStore, "noninteractive", None):
                self.assertEqual("noninteractive_unqualified", self.admission(store.qualified))
            with interactive_safe:
                self.assertIs(store, store.qualified())
                self.assertIs(WriteOutcome.APPLIED, store.replace("sentinel", None, b"A"))
                self.assertIs(store, store.qualified())

                store.timeout = 1
                backend.hold()
                self.assertIs(WriteOutcome.UNKNOWN, store.replace("sentinel", b"A", b"B"))
                self.assertEqual("intent_unsettled", self.admission(store.qualified))
                with self.assertRaises(ProtocolRefusal) as refused:
                    store.qualified()
                # It names the command that finishes the change, not a keychain that is open already.
                self.assertEqual(("A change to the key store is not finished. Run the same command again.",
                                  "If this stays, run:\nfloati cross status --root "
                                  f"{root.tenant_home} --repair"), (refused.exception.detail, refused.exception.remedy))
                # The maintenance pass exists to settle exactly this intent.
                self.assertIs(store, store.qualified(maintenance=True))
                intent, = (root.tenant_home / "cross-keystore").glob("*.intent")
                intent.write_bytes(b"{}")
                self.assertEqual("intent_unsettled", self.admission(store.qualified))

                other, _, other_store = self.platform()
                self.assertIs(WriteOutcome.APPLIED, other_store.replace("sentinel", None, b"A"))
                owner = other.tenant_home / "cross-keystore.owner"
                record = json.loads(owner.read_bytes())
                record["namespace"] = "0" * 64
                owner.write_bytes(json.dumps(record, sort_keys=True).encode("ascii"))
                self.assertEqual("provenance_disputed", self.admission(other_store.qualified))
                self.assertEqual("provenance_disputed",
                                 self.admission(lambda: other_store.qualified(maintenance=True)))

    def test_open_backend_builds_the_inventory_only_for_an_admitted_store_of_a_source_install(self):
        from floati import cross_keystore, cross_optin
        from floati.cross_keystore import KeychainStore, SecretServiceStore
        from floati.errors import ProtocolRefusal

        root, backend, store = self.platform()
        probes = (patch.object(cross_keystore, "_trusted_client", return_value=True),
                  patch.object(SecretServiceStore, "probe", return_value=store),
                  patch.object(KeychainStore, "probe", return_value=store))
        with probes[0], probes[1], probes[2]:
            for kind in ("keychain", "secret-service"):
                with patch("floati.installed_reader.installed_reader_identity",
                           return_value={"install_root": str(self.directory)}):
                    admitted, inventory = cross_optin.open_backend(root, kind)
                self.assertIs(store, admitted)
                self.assertIsInstance(inventory, cross_optin.InstalledInventory)
                with patch("floati.installed_reader.installed_reader_identity", return_value=None),\
                        self.assertRaises(ProtocolRefusal) as refused:
                    cross_optin.open_backend(root, kind)
                self.assertEqual(("cross_key_store_unavailable",
                                  "Cross-machine needs a Floati that was installed from a source checkout. This one was not."),
                                 (refused.exception.code, refused.exception.detail))
        with patch.object(cross_keystore, "_trusted_client", return_value=True), (
            patch.object(SecretServiceStore, "noninteractive", None)), (
            patch.object(SecretServiceStore, "probe", return_value=store)), (
            patch.object(KeychainStore, "probe", return_value=store)), (
            patch.object(cross_optin, "InstalledInventory", side_effect=AssertionError("inventory before qualification"))
        ):
            for kind in ("keychain", "secret-service"):
                with self.subTest(kind=kind):
                    self.assertEqual("noninteractive_unqualified",
                                     self.admission(lambda: cross_optin.open_backend(root, kind)))

    # -- Codecs and provenance ---------------------------------------------

    def test_store_value_codec_round_trips_every_journal_value_and_refuses_noncanonical(self):
        from floati.cross_anchor import (Anchor, EnableCreate, Handoff, Narrowing, NarrowingHandoff,
                                         QuotaMigration, QuotaMigrationPending)
        from floati.cross_keystore import decode_store_value, encode_store_value

        anchor = Anchor(("e" * 32, 7, 3, "a" * 64), 3, "b" * 64)
        position = ("floati-cross-checkpoint-v1", "cross-" + "e" * 32 + "-g1", 1, 4, "c" * 64, 812)
        successor = ("floati-cross-checkpoint-v1", "cross-" + "e" * 32 + "-g2", 2, 0, "d" * 64, 0)
        handoff = Handoff(anchor, position, "1" * 64, "2" * 64, successor, "3" * 64, "compaction")
        narrowing = Narrowing(anchor, position, "4" * 64, b'{"kind":"cross_optin"}\n')
        values = (
            anchor, EnableCreate(anchor, position, "5" * 64, "f" * 32, "6" * 64), handoff,
            Handoff(anchor, position, "1" * 64, "2" * 64, successor, "3" * 64, "migration", "7" * 64),
            narrowing, Narrowing(anchor, position, "8" * 64, b'{"kind":"x"}\n', narrowing),
            NarrowingHandoff(narrowing, handoff),
            QuotaMigration(position, "9" * 64, successor, "a" * 64, "b" * 64, "f" * 32),
            QuotaMigrationPending("f" * 32),
        )
        for value in values:
            with self.subTest(value=type(value).__name__):
                encoded = encode_store_value(value)
                self.assertIsInstance(encoded, bytes)
                self.assertEqual(value, decode_store_value(encoded))
                self.assertIs(type(value), type(decode_store_value(encoded)))
                self.assertEqual(encoded, encode_store_value(decode_store_value(encoded)))
        body = json.loads(encode_store_value(anchor))
        for damaged in (
            json.dumps(body, sort_keys=True, indent=1).encode("ascii"),
            json.dumps(dict(body, extra=1), sort_keys=True, separators=(",", ":")).encode("ascii"),
            json.dumps(dict(body, **{"$": "Unknown"}), sort_keys=True, separators=(",", ":")).encode("ascii"),
            json.dumps(dict(body, trust=list(anchor.trust)), sort_keys=True, separators=(",", ":")).encode("ascii"),
            b"\xff", b"",
        ):
            with self.subTest(damaged=damaged[:40]):
                with self.assertRaises(ValueError):
                    decode_store_value(damaged)
        with self.assertRaises(ValueError):
            encode_store_value(object())

    def test_platform_anchor_quota_and_provenance_round_trip_through_the_fenced_store(self):
        import fcntl
        from floati.cross_anchor import Anchor, OutstandingWrite, QuotaMigrationPending

        root, backend, store = self.platform()
        anchor = Anchor(("e" * 32, 1, 1, "a" * 64), 1, "b" * 64)
        self.assertEqual("never_established", store.read(root))
        self.assertTrue(store.prove_unbound())
        with store.exclude(root):
            # The exclusion lives on the root's own directory, which exists before any write.
            directory = os.open(root.tenant_home, os.O_RDONLY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(directory)
            self.assertTrue(store.mark_established(root))
            self.assertTrue(store.mark_established(root))
        self.assertEqual("established", backend.store(root).read(root))
        self.assertIsNone(store.anchor.read())
        self.assertTrue(store.anchor.compare_and_set(None, anchor))
        self.assertFalse(store.anchor.compare_and_set(None, anchor))
        self.assertEqual(anchor, backend.store(root).anchor.read())
        self.assertFalse(backend.store(root).prove_unbound())
        self.assertTrue(store.quota.compare_and_set(None, QuotaMigrationPending("f" * 32)))
        self.assertEqual(QuotaMigrationPending("f" * 32), backend.store(root).quota.read())
        store.timeout = 1
        backend.hold()
        self.assertFalse(store.anchor.compare_and_set(anchor, None))
        with self.assertRaises(OSError):
            backend.store(root).anchor.read()
        self.assertNotIsInstance(store.quota.read(), OutstandingWrite)

    def test_platform_reads_on_a_fresh_root_leave_the_filesystem_byte_identical(self):
        def census():
            rows = []
            for path in (root.tenant_home, *sorted(root.tenant_home.rglob("*"))):
                info = path.lstat()
                content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                rows.append((str(path.relative_to(root.tenant_home)), info.st_mode, info.st_ino, content))
            return rows

        root, backend, store = self.platform()
        journal = CrossJournal.for_root(root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
                                        enable_approval=lambda phase, body: False)
        before = census()
        self.assertEqual("absent", journal.read_committed().state)
        journal.inspect_disk()
        for slot in ("anchor", "sentinel", "quota-migration"):
            store.observe(slot)
        self.assertEqual("never_established", store.read(root))
        self.assertTrue(store.prove_unbound())
        self.assertIsNone(store.anchor.read())
        self.assertIsNone(store.quota.read())
        with store.exclude(root):
            pass
        self.assertEqual(before, census(), "a read wrote to the fresh root")
        self.assertFalse((root.tenant_home / "cross-keystore").exists())

    # -- Installed teardown -------------------------------------------------

    def test_installed_disable_stays_pending_while_the_enable_process_holds_a_listener(self):
        import socket
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        self.count += 1
        path = self.directory / f"fleet-{self.count}"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        units = self.directory / "units"
        store = FixtureStore()
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))), (
            patch.object(cross_optin, "confirm", return_value=True)
        ):
            self.assertEqual(0, self.run_cli(root, "enable")[0])
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
                code, evidence = self.run_cli(root, "disable")
            self.assertEqual(35, code, evidence)
            self.assertIsNot(True, evidence["checks"]["no_listener"],
                             "disable reported no listener while the enable's process held one")
        finally:
            listener.close()
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(0, code, evidence)
        self.assertIs(True, evidence["receipt"]["checks"]["no_listener"])

    def installed(self, store, root, units):
        from floati import cross_optin

        install = self.directory / f"install-{self.count}"
        (install / ".floati-install").mkdir(mode=0o700, parents=True, exist_ok=True)
        effects = cross_optin.InstalledInventory(root, store, install)
        effects.unit_directories = (units,)
        return effects

    def run_cli(self, root, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["cross", *args, "--root", str(root.tenant_home)])
        return code, json.loads(out.getvalue())["evidence"]

    def test_installed_disable_completes_its_receipt_after_restart(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        self.count += 1
        path = self.directory / f"fleet-{self.count}"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        units = self.directory / "units"
        store = FixtureStore()
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))), (
            patch.object(cross_optin, "confirm", return_value=True)
        ):
            self.assertEqual(0, self.run_cli(root, "enable")[0])
        # A restart keeps only the disk and the independent store.
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(0, code, evidence)
        self.assertEqual("complete", evidence["state"])
        receipt = evidence["receipt"]
        self.assertEqual(dict.fromkeys(("no_listener", "no_live_endpoint", "unit_absent", "unit_not_loadable"), True),
                         receipt["checks"])
        self.assertEqual(["anchor", "ballast", "configuration", "gate", "sentinel", "store-intents", "unit"],
                         [item["item"] for item in receipt["items"]])
        self.assertEqual({"confirmed_absent"}, {item["class"] for item in receipt["items"]})
        self.assertFalse((self.directory / f"install-{self.count}" / ".floati-install" / "cross-endpoint.json").exists())
        self.assertFalse((path / "cross" / "gate-state").exists())
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
            again, repeated = self.run_cli(root, "disable")
        self.assertEqual((0, receipt), (again, repeated["receipt"]))

    def test_installed_disable_stays_typed_pending_while_a_token_unit_file_survives(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        self.count += 1
        path = self.directory / f"fleet-{self.count}"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        units = self.directory / "units"
        units.mkdir()
        store = FixtureStore()
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))), (
            patch.object(cross_optin, "confirm", return_value=True)
        ):
            self.assertEqual(0, self.run_cli(root, "enable")[0])
        start = cross_optin._latest_start(CrossJournal.for_root(root).inspect_disk().records)
        unit = units / "leftover.service"
        unit.write_text("# floati " + start["token"] + "\n", encoding="ascii")
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(35, code, evidence)
        self.assertEqual("pending", evidence["state"])
        self.assertIs(False, evidence["checks"]["unit_absent"])
        self.assertTrue(unit.exists(), "teardown deleted a unit file it never inventoried")
        unit.unlink()
        with patch.object(cross_optin, "open_backend", return_value=(store, self.installed(store, root, units))):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(0, code, evidence)
        self.assertEqual("complete", evidence["state"])


def _project(records):
    from floati.cross_journal import project

    return project(records)


def store_namespace(root):
    return sha256(os.fsencode(root.tenant_home)).hexdigest()


class InstalledPairingTests(unittest.TestCase):
    """Installed status, exact-ID unpair, pair-material cleanup and the SSH window (car floati-20-pairing).

    The fixture store stands past `open_backend`, whose real admission stays closed.
    """

    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.count = 0

    def installed(self, store, root):
        from floati import cross_optin

        effects = cross_optin.InstalledInventory(root, store, self.install)
        effects.unit_directories = (self.units,)
        return effects

    def backend(self, root, store):
        """A restart per call: only the disk and the independent store survive."""
        from floati import cross_optin

        return patch.object(cross_optin, "open_backend", side_effect=lambda *_: (store, self.installed(store, root)))

    def run_cli(self, root, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["cross", *args, "--root", str(root.tenant_home)])
        return code, json.loads(out.getvalue())["evidence"]

    def enabled(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        self.count += 1
        path = self.directory / f"fleet-{self.count}"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        self.install = self.directory / f"install-{self.count}"
        (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
        self.units = self.directory / f"units-{self.count}"
        store = FixtureStore()
        with self.backend(root, store), patch.object(cross_optin, "confirm", return_value=True):
            code, evidence = self.run_cli(root, "enable")
        self.assertEqual(0, code, evidence)
        return root, store

    def journal(self, root, store):
        from floati import cross_optin

        _, enable_inventory = cross_optin._journal(root, store, self.installed(store, root), approve=lambda *_: False)
        return CrossJournal.for_root(root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
                                     enable_inventory=enable_inventory, enable_approval=lambda *_: False,
                                     prove_pair_material=lambda record, *, phase: True)

    def paired(self, root, store, label, *, pair_id=None, role="S"):
        """One published pair with its store item, key-file directory and both gate entries."""
        from secrets import token_hex
        from floati.cross_gate import GateImage, GateOwner, replace_gate
        from floati.cross_keystore import WriteOutcome
        from floati.cross_pair_storage import JournalOpenings
        from tests.cross_pair_fixtures import seed_activation

        journal = self.journal(root, store)
        pair_id = token_hex(16) if pair_id is None else pair_id
        selection = {"name": "ssh", "mode": "relay"} if role == "S" else {"name": "direct", "address": "192.0.2.10:47220"}
        record = seed_activation(journal, JournalOpenings(journal).open(role), pair_id, label, transport=selection)
        owner = GateOwner(journal.read_committed(require_settled=True).journal_id, record["enable_id"],
                          record["enable_generation"], record["ceremony_token"], pair_id)
        image = GateImage.decode(journal.storage.read("gate-state"))
        replace_gate(journal.storage, image, image.provision(owner))
        self.assertIs(WriteOutcome.APPLIED, store.replace(f"pair/{pair_id}", None, b"independent pair item"))
        files = root.tenant_home / "cross" / "pairs" / pair_id
        # Explicit modes: `parents=True` would give `pairs/` the runner's umask, and the product refuses
        # a group-writable directory.
        files.parent.mkdir(mode=0o700, exist_ok=True)
        files.parent.chmod(0o700)
        files.mkdir(mode=0o700)
        files.chmod(0o700)
        for name in ("leaf.pem", "key.pem"):
            (files / name).write_bytes(b"fixture " + name.encode("ascii"))
            (files / name).chmod(0o600)
        return pair_id, owner

    @contextmanager
    def identity(self, root, store, *owners):
        """Supply independent fixture testimony. Keep the real binding and both gate checks."""
        from floati.cross_pair_material import InstalledPairMaterial
        from floati.cross_pair_storage import IndependentPairItem, PairBinding, PairFiles

        journal = self.journal(root, store)
        view = journal.read_committed(require_settled=True)
        items, files = {}, {}
        for owner in owners:
            record = journal.lookup_pair(owner.pair_id, view=view)["activation"]
            binding = PairBinding.from_record(owner, record)
            items[owner] = IndependentPairItem(binding, bytes(32))
            files[owner] = PairFiles(owner, binding.local_der_sha256, binding.local_der_sha256)
        with patch.object(InstalledPairMaterial, "read_item", side_effect=items.get) as item,\
                patch.object(InstalledPairMaterial, "read_files", side_effect=files.get) as file:
            yield items, files, item, file

    def gate_keys(self, root):
        from floati.cross_gate import GateImage

        raw = (root.tenant_home / "cross" / "gate-state").read_bytes()
        return set(json.loads(GateImage.decode(raw).encoded())["entries"])

    def pair_row(self, evidence, pair_id):
        row, = (row for row in evidence["pairs"] if row["pair_id"] == pair_id)
        return row

    def test_status_and_unpair_from_a_checkout_refuse_and_write_nothing(self):
        from floati import cross_optin

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        for args in (("status",), ("status", "--repair"), ("unpair", "--pair-id", "a" * 32)):
            with self.subTest(args=args):
                out = StringIO()
                with redirect_stdout(out), redirect_stderr(StringIO()), patch(
                    "floati.inbound_hold._terminal", side_effect=AssertionError("terminal acquired")
                ):
                    code = main(["cross", *args, "--root", str(path)])
                self.assertEqual(20, code)
                self.assertEqual("cross_key_store_unavailable", json.loads(out.getvalue())["evidence"]["code"])
                self.assertEqual([], list(path.iterdir()))
        # A malformed identity refuses before any store is probed.
        for args in (("--pair-id", "A" * 32), ("--pair-id", "a" * 31), ("--pair-id", "a" * 32, "--idempotency-key", "")):
            with self.subTest(args=args), patch.object(cross_optin, "open_backend",
                                                       side_effect=AssertionError("store probed")):
                out = StringIO()
                with redirect_stdout(out), redirect_stderr(StringIO()):
                    code = main(["cross", "unpair", *args, "--root", str(path)])
                self.assertEqual(20, code)
                self.assertEqual("cross_unpair_identity_invalid", json.loads(out.getvalue())["evidence"]["code"])

    def test_status_and_exact_id_unpair_report_paired_and_revoked_receipts_and_dispose_material(self):
        root, store = self.enabled()
        removed, owner = self.paired(root, store, "old")
        kept, other = self.paired(root, store, "kept")
        files = root.tenant_home / "cross" / "pairs"
        with self.backend(root, store):
            code, original = self.run_cli(root, "status")
            self.assertEqual(0, code)
            with self.identity(root, store, owner, other):
                code, status = self.run_cli(root, "status")
        self.assertEqual(0, code, status)
        for pair_id, label in ((removed, "old"), (kept, "kept")):
            row = self.pair_row(status, pair_id)
            self.assertEqual(("published", label, "S", f"cross-pair-active-{pair_id}", None),
                             (row["state"], row["label"], row["role"], row["paired_receipt"], row["revoked_receipt"]))
            self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "present"), row["material"])
            # Status `unconfirmed`: OUT-ONE-SIDED with its saved-answer first line on a fresh read.
            self.assertEqual(self.one_sided(label, pair_id, str(root.tenant_home)), row["copy"])
            self.assertEqual(dict(row, copy="\n".join(row["copy"].splitlines()[:2])),
                             self.pair_row(original, pair_id))

        with self.backend(root, store):
            code, result = self.run_cli(root, "unpair", "--pair-id", removed)
        self.assertEqual(0, code, result)
        self.assertEqual(("revoked", "new", f"cross-pair-revoked-{removed}", False),
                         (result["state"], result["reason"], result["record_id"], result["active_here"]))
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "confirmed_absent"), result["material"])
        self.assertEqual(f'Unpaired here. This machine now refuses pair {removed} ("old"). The other machine was '
                         "not notified. If it still lists this pairing, unpair it there too.", result["copy"])
        self.assertIsNone(store.observe(f"pair/{removed}").value)
        self.assertFalse((files / removed).exists())
        self.assertEqual({f"{kept}/S-to-T", f"{kept}/T-to-S"}, self.gate_keys(root))
        self.assertEqual(b"independent pair item", store.observe(f"pair/{kept}").value)
        self.assertEqual(["key.pem", "leaf.pem"], sorted(os.listdir(files / kept)))

        # The same request replays; the default retry key is the pair ID itself.
        for args in ((), ("--idempotency-key", removed)):
            with self.subTest(replay=args), self.backend(root, store):
                code, again = self.run_cli(root, "unpair", "--pair-id", removed, *args)
            self.assertEqual(0, code, again)
            self.assertEqual(("revoked", "already", result["record_id"]),
                             (again["state"], again["reason"], again["record_id"]))
            self.assertEqual("Already unpaired here. Nothing changed.", again["copy"])
        with self.backend(root, store):
            code, conflict = self.run_cli(root, "unpair", "--pair-id", removed, "--idempotency-key", "another-key")
            self.assertEqual(20, code, conflict)
            self.assertEqual(("conflict", "already_unpaired", False),
                             (conflict["state"], conflict["reason"], conflict["active_here"]))
            self.assertEqual(f"Pair {removed} was already unpaired here by a request with a different retry key or "
                             "reason. Nothing changed.", conflict["copy"])
            code, absent = self.run_cli(root, "unpair", "--pair-id", "f" * 32)
            self.assertEqual(0, code, absent)
            self.assertEqual(("absent", "covered", False), (absent["state"], absent["reason"], absent["active_here"]))
            self.assertEqual("This machine has no record of a pair with that ID. Nothing changed. If you meant to "
                             "remove a pair, check the ID. To list the pairs this machine holds, run\n"
                             f"floati cross status --root {root.tenant_home}", absent["copy"])
            code, status = self.run_cli(root, "status")
        self.assertEqual(0, code, status)
        row = self.pair_row(status, removed)
        self.assertEqual(("revoked", f"cross-pair-active-{removed}", f"cross-pair-revoked-{removed}", "local"),
                         (row["state"], row["paired_receipt"], row["revoked_receipt"], row["cause"]))
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "absent"), row["material"])
        self.assertIsNone(row["copy"], "the design gives an unpaired pair with no key files left no status words")
        self.assertEqual("published", self.pair_row(status, kept)["state"])

    @staticmethod
    def one_sided(label, pair_id, root):
        """OUT-ONE-SIDED (design R12.S.1), its first line in the fresh-read saved-answer wording."""
        return "\n".join((
            f'Paired here with "{label}". This machine has no saved answer from the other one.',
            f"Pair ID: {pair_id}",
            "This machine cannot tell whether the other one saved this pair.",
            "",
            "Check the other screen you just used.",
            '  "Paired here" with this ID: both screens show this pair was saved. You can keep it.',
            '  "Nothing was paired here" for this attempt: remove the pair here, then try again.',
            "  Screen gone or uncertain: on the other machine, open a terminal in its enabled",
            "  Floati folder and check what it saved there:",
            '    floati cross status --root "$PWD"',
            "",
            "If you cannot match that result to this attempt, the other side is still unknown.",
            "You can choose to remove this local pair and pair again.",
            "",
            "To remove this pair here:",
            f"  floati cross unpair --root {root} --pair-id {pair_id}",
            "To check what was saved here:",
            f"  floati cross status --root {root}",
        ))

    def test_unpair_copy_is_the_design_table_with_its_selection_rules(self):
        from floati.cross_pair_installed import _ObservedMaterial, unpair_copy
        from floati.root import FloatiRoot

        # The direct home's own name is a tenant identifier; the parent carries the shell hazards.
        path = self.directory / "it's a dir" / "fleet"
        path.mkdir(mode=0o700, parents=True)
        root = FloatiRoot.open_direct_home(path)
        quoted = "'" + str(path).replace("'", "'\"'\"'") + "'"
        p = "6e5adfd61c91fc7e638d59c5355fde1e"
        unsure = "Floati cannot tell whether this pair is still active here."
        removed = dict.fromkeys(("store_item", "files", "gate"), "confirmed_absent")
        table = (
            (("revoked", "new", "laptop", False, dict(removed, files="absent")),
             f'Unpaired here. This machine now refuses pair {p} ("laptop"). The other machine was not notified. '
             "If it still lists this pairing, unpair it there too."),
            # The key-files clause only when locally measured, and this build has the disposal action.
            (("revoked", "new", "laptop", False, _ObservedMaterial("absent", ("key.pem",), "absent")),
             f'Unpaired here. This machine now refuses pair {p} ("laptop"). The other machine was not notified. '
             "If it still lists this pairing, unpair it there too. This pair's key files are still on this disk. "
             f"To try to remove them, run\nfloati cross status --root {quoted} --repair\n"
             "To turn off cross-machine for this folder and remove all its active pairings, run\n"
             f"floati cross disable --root {quoted}"),
            (("revoked", "new", "laptop", False, {"store_item": "absent", "files": "unknown", "gate": "absent"}),
             f'Unpaired here. This machine now refuses pair {p} ("laptop"). The other machine was not notified. '
             "If it still lists this pairing, unpair it there too."),
            (("revoked", "already", None, False, None), "Already unpaired here. Nothing changed."),
            (("absent", "covered", None, False, None),
             "This machine has no record of a pair with that ID. Nothing changed. If you meant to remove a pair, "
             f"check the ID. To list the pairs this machine holds, run\nfloati cross status --root {quoted}"),
            (("unknown", "save_unconfirmed", None, True, None),
             "Floati could not confirm that the unpair was saved. This pair is still active here. Run the exact "
             "same command again. It uses the same retry key, so Floati will not apply this request twice."),
            (("unknown", "save_unconfirmed", None, False, None),
             "Floati could not confirm that the unpair was saved. This pair is not active here now. Run the exact "
             "same command again. It uses the same retry key, so Floati will not apply this request twice."),
            (("unknown", "save_unconfirmed", None, None, None),
             f"Floati could not confirm that the unpair was saved. {unsure} Run the exact "
             "same command again. It uses the same retry key, so Floati will not apply this request twice."),
            # The second sentence only on settled current evidence; otherwise the explicit uncertainty.
            (("unknown", "history_incomplete", None, False, None),
             "This machine's history cannot show whether a pair with that ID was ever recorded. No pair with that "
             f"ID is active here now. Nothing changed. To check the ID, run\nfloati cross status --root {quoted}"),
            (("unknown", "history_incomplete", None, None, None),
             "This machine's history cannot show whether a pair with that ID was ever recorded. Nothing changed. "
             f"To check the ID, run\nfloati cross status --root {quoted}\n{unsure}"),
            (("conflict", "already_unpaired", None, False, None),
             f"Pair {p} was already unpaired here by a request with a different retry key or reason. Nothing changed."),
            (("conflict", "still_active", None, True, None),
             f"Pair {p} is still active here. It belongs to an earlier cross-machine setup in this folder, so this "
             "request did not unpair it. Turning cross-machine off removes every active pairing in this folder, "
             f"including this one. If you want to remove all of them, run\nfloati cross disable --root {quoted}"),
        )
        for (state, reason, label, active, material), expected in table:
            with self.subTest(result=f"{state}/{reason}", active_here=active, material=material):
                self.assertEqual(expected, unpair_copy(state, reason, p, label, active, root, material,
                                                        cleanup="current"))

    def test_status_copy_is_the_design_row_for_each_local_result(self):
        from floati.cross_pair_installed import _ObservedMaterial, status_copy
        from floati.root import FloatiRoot

        path = self.directory / "fleet-status"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        p = "6e5adfd61c91fc7e638d59c5355fde1e"
        present = dict.fromkeys(("store_item", "files", "gate"), "present")

        def found(state, role="S"):
            return {"pair_id": p, "state": state, "activation": {"label": "laptop", "role": role}}

        self.assertEqual('"laptop": paired here. The other machine last answered on 2026-12-14.',
                         status_copy(found("published"), present, {"utc_day": "2026-12-14"}, root))
        self.assertEqual('"laptop": paired here. Floati does not know when the other machine last answered.',
                         status_copy(found("published"), present, {}, root))
        short = f'Paired here with "laptop". This machine has no saved answer from the other one.\nPair ID: {p}'
        self.assertEqual(short, status_copy(found("published"), present, None, root))
        self.assertEqual(self.one_sided("laptop", p, str(path)),
                         status_copy(found("published"), present, None, root, verified=True))
        self.assertEqual(short, status_copy(found("published"), dict(present, files="unknown"), None, root,
                                            verified=True))
        self.assertEqual(f'Paired here with "laptop". This machine has no saved answer from the other one.\n'
                         f"Pair ID: {p}",
                         status_copy(found("published"), dict(present, files="unknown"), None, root))
        self.assertEqual(f'Paired here with "laptop".\nThe other machine said it saved the pairing first.\n'
                         f'Check its screen for "Paired here" and this pair ID.\nPair ID: {p}',
                         status_copy(found("published", "T"), present, None, root))
        remaining = _ObservedMaterial("present", ("key.pem",), "absent")
        self.assertEqual("This pair’s key files are still on this disk.",
                         status_copy(found("revoked"), remaining, None, root))
        self.assertEqual("This pair’s folder is still on this disk.",
                         status_copy(found("revoked"), dict(present, gate="absent"), None, root))
        self.assertEqual("This pair's key files are still on this disk. "
                         f"To try to remove them, run\nfloati cross status --root {path} --repair\n"
                         "To turn off cross-machine for this folder and remove all its active pairings, run\n"
                         f"floati cross disable --root {path}",
                         status_copy(found("revoked"), remaining, None, root, cleanup="current"))
        for state in ("revoked", "pending", "legacy_fenced", "absent"):
            with self.subTest(state=state):
                self.assertIsNone(status_copy(found(state), dict.fromkeys(present, "absent"), None, root))

    def test_unconfirmed_material_stays_unknown_until_status_repair_removes_it(self):
        from floati import cross_optin

        root, store = self.enabled()
        pair_id, _ = self.paired(root, store, "peer")
        files = root.tenant_home / "cross" / "pairs" / pair_id
        foreign = files / "nested"
        foreign.mkdir()
        with self.backend(root, store):
            code, result = self.run_cli(root, "unpair", "--pair-id", pair_id)
        self.assertEqual(35, code, result)
        self.assertEqual(("revoked", "new"), (result["state"], result["reason"]))
        self.assertEqual({"store_item": "confirmed_absent", "files": "unknown", "gate": "confirmed_absent"},
                         result["material"])
        self.assertTrue(foreign.is_dir(), "cleanup removed an entry it could not attribute")
        self.assertTrue((files / "leaf.pem").exists())
        with self.backend(root, store):
            code, status = self.run_cli(root, "status")
        self.assertEqual(35, code, status)
        self.assertEqual("unknown", self.pair_row(status, pair_id)["material"]["files"])
        foreign.rmdir()
        calls = []
        with self.backend(root, store), patch.object(cross_optin, "repair_store",
                                                     side_effect=lambda selected: calls.append(selected) or {}):
            code, repaired = self.run_cli(root, "status", "--repair")
        self.assertEqual(0, code, repaired)
        self.assertEqual([str(root.tenant_home)], [str(selected.tenant_home) for selected in calls])
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "confirmed_absent"),
                         repaired["repair"]["pairs"][pair_id])
        self.assertFalse(files.exists())
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "absent"),
                         self.pair_row(repaired, pair_id)["material"])

    def test_installed_disable_inventories_and_removes_pair_material_after_restart(self):
        root, store = self.enabled()
        pair_id, _ = self.paired(root, store, "peer")
        files = root.tenant_home / "cross" / "pairs" / pair_id
        stray = files / "stray"
        stray.symlink_to("/")
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(35, code, evidence)
        self.assertTrue(stray.is_symlink(), "teardown removed pair material it could not attribute")
        stray.unlink()
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(0, code, evidence)
        items = {item["item"]: item["class"] for item in evidence["receipt"]["items"]}
        self.assertEqual("confirmed_absent", items[f"pair:{pair_id}"])
        self.assertEqual({"confirmed_absent"}, set(items.values()))
        self.assertIsNone(store.observe(f"pair/{pair_id}").value)
        self.assertFalse(files.exists())
        self.assertFalse((root.tenant_home / "cross" / "gate-state").exists())

    def crashed_ceremony(self, root, store, names=("cert.pem", "key.pem", "token")):
        """What a pairing leaves when its process dies: an open ceremony and its private staging directory."""
        from floati.cross_pair_storage import JournalOpenings

        opening = JournalOpenings(self.journal(root, store)).open("S")
        directory = root.tenant_home / "cross" / "staging" / opening.token
        for path in (directory.parent, directory):
            path.mkdir(mode=0o700, exist_ok=True)
            path.chmod(0o700)
        for name in names:
            (directory / name).write_bytes(opening.token.encode("ascii") if name == "token" else b"fixture")
            (directory / name).chmod(0o600)
        return directory

    def test_disable_finishes_after_a_pairing_that_died_and_removes_its_staged_key(self):
        root, store = self.enabled()
        # The second died while openssl was still writing, before the token file.
        crashed = [self.crashed_ceremony(root, store), self.crashed_ceremony(root, store, ("leaf.cnf", "key.pem"))]
        stranger = crashed[0].parent / ("0" * 32)
        stranger.mkdir(mode=0o700)
        with self.backend(root, store):
            self.run_cli(root, "status")
            self.assertTrue(all(path.is_dir() for path in crashed), "a plain read removed something")
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertEqual([stranger], list(stranger.parent.iterdir()), "only journaled openings are ours to remove")

    def test_repair_removes_the_staged_key_of_a_pairing_that_died(self):
        from floati import cross_optin

        root, store = self.enabled()
        crashed = self.crashed_ceremony(root, store)
        with self.backend(root, store), patch.object(cross_optin, "repair_store", return_value={}):
            code, evidence = self.run_cli(root, "status", "--repair")
            self.assertEqual((0, "confirmed_absent"), (code, evidence["repair"]["staging"]), evidence)
        self.assertFalse(crashed.exists())

    def test_staging_with_a_foreign_file_or_a_live_pairing_is_kept_and_disable_waits(self):
        import fcntl
        from floati import cross_optin

        root, store = self.enabled()
        crashed = self.crashed_ceremony(root, store)
        foreign = crashed / "notes.txt"
        foreign.write_bytes(b"someone else's")
        foreign.chmod(0o600)
        kept = sorted(path.name for path in crashed.iterdir())
        with self.backend(root, store), patch.object(cross_optin, "repair_store", return_value={}):
            self.assertEqual("unknown", self.run_cli(root, "status", "--repair")[1]["repair"]["staging"])
            code, evidence = self.run_cli(root, "disable")
            self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
            self.assertEqual(kept, sorted(path.name for path in crashed.iterdir()))
            foreign.unlink()
            alive = os.open(crashed.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(alive, fcntl.LOCK_EX)  # The lock a running pairing holds.
                self.assertEqual(35, self.run_cli(root, "disable")[0])
                self.assertTrue((crashed / "key.pem").exists())
            finally:
                os.close(alive)
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertFalse(crashed.exists())

    def test_disable_removes_the_ssh_record_and_names_the_marker_it_keeps(self):
        root, store = self.enabled()
        record = self.install / ".floati-install" / "ssh-qualification.json"
        record.write_bytes(b"{}\n")
        record.chmod(0o600)
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertFalse(record.exists())
        kept = evidence["kept"]
        self.assertEqual("provenance", kept["item"])
        self.assertIn(store_namespace(root), " ".join(kept["remove"]))
        self.assertIn("not a key", kept["copy"])

    def test_disable_waits_at_an_ssh_record_it_cannot_own(self):
        root, store = self.enabled()
        record = self.install / ".floati-install" / "ssh-qualification.json"
        outside = self.directory / "outside"
        outside.write_bytes(b"someone else's")
        record.symlink_to(outside)
        with self.backend(root, store):
            self.assertEqual(35, self.run_cli(root, "disable")[0])
            self.assertTrue(record.is_symlink())
            record.unlink()
            self.assertEqual(0, self.run_cli(root, "disable")[0])
        self.assertEqual(b"someone else's", outside.read_bytes())

    def assert_status_reports_pending(self, root, store, pair_id):
        """FLOATI-CROSS-STATUS-ACTIVATION-KEYERROR-1: a pending read is a typed row, never a crash."""
        with self.backend(root, store):
            code, status = self.run_cli(root, "status")
        self.assertEqual(35, code, status)
        self.assertEqual(("read", True), (status["state"], status["pending"]))
        row = self.pair_row(status, pair_id)
        self.assertEqual(("pending", None, None, None, None, None, None),
                         (row["state"], row["label"], row["role"], row["paired_receipt"], row["revoked_receipt"],
                          row["cause"], row["copy"]))
        # One shape for every state: the pending row withholds the identities, never the keys.
        found = self.journal(root, store).lookup_pair(pair_id)
        self.assertEqual(("pending", {"state", "pair_id", "activation", "review", "revocation"}),
                         (found["state"], set(found)))

    def test_status_after_a_disable_that_stopped_partway_reports_the_pair_pending(self):
        # A real stop, not a forged journal: disable leaves an entry it cannot attribute and returns 35.
        root, store = self.enabled()
        pair_id, _ = self.paired(root, store, "peer")
        stray = root.tenant_home / "cross" / "pairs" / pair_id / "stray"
        stray.symlink_to("/")
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(35, code, evidence)
        self.assert_status_reports_pending(root, store, pair_id)

    def test_status_after_disable_says_off_and_a_re_enable_still_works(self):
        # The integrator's sequence (record section 405): disable completes, then enable again stops pending.
        from floati import cross_optin

        root, store = self.enabled()
        pair_id, _ = self.paired(root, store, "peer")
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual(0, code, evidence)
        with self.backend(root, store):
            code, status = self.run_cli(root, "status")
        self.assertEqual((0, "revoked", "disable"), (code, self.pair_row(status, pair_id)["state"],
                                                     self.pair_row(status, pair_id)["cause"]), status)
        self.assertEqual("Cross-machine is off for this folder.", status["copy"])
        self.assertTrue(self.journal(root, store).read_committed().pending)  # The ordinary read is no wider.
        with self.backend(root, store), patch.object(cross_optin, "confirm", return_value=True):
            code, evidence = self.run_cli(root, "enable")
            self.assertEqual((0, "enabled"), (code, evidence["state"]), evidence)
            code, status = self.run_cli(root, "status")
        self.assertEqual((0, "revoked"), (code, self.pair_row(status, pair_id)["state"]), status)

    # -- Turning the feature on again (FLOATI-CROSS-REENABLE-1) ------------------

    def turn(self, root, store, verb):
        from floati import cross_optin

        with self.backend(root, store), patch.object(cross_optin, "confirm", return_value=True):
            return self.run_cli(root, verb)

    def starts(self, root):
        return [(row["enable_id"], row["enable_generation"]) for row in CrossJournal.for_root(root).inspect_disk().records
                if row.get("phase") == "enable_started"]

    def test_the_same_folder_turns_on_again_with_a_fresh_identity(self):
        root, store = self.enabled()
        for generation in (2, 3):
            self.assertEqual(0, self.turn(root, store, "disable")[0])
            self.assertTrue(self.journal(root, store).read_committed().pending, "an ordinary reader was widened")
            code, evidence = self.turn(root, store, "enable")
            self.assertEqual((0, "enabled"), (code, evidence["state"]), evidence)
            self.assertEqual(generation, self.starts(root)[-1][1])
        self.assertEqual(3, len({identity for identity, _ in self.starts(root)}))

    def test_only_a_confirmed_absent_anchor_allows_it(self):
        from floati.cross_keystore import Observation, ReadOutcome

        root, store = self.enabled()
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        before = self.starts(root)
        observe = store.observe
        for outcome in (ReadOutcome.LOCKED, ReadOutcome.UNREACHABLE, ReadOutcome.UNKNOWN, ReadOutcome.OUTSTANDING):
            with self.subTest(anchor=outcome.value), patch.object(
                    store, "observe", lambda slot: Observation(outcome) if slot == "anchor" else observe(slot)):
                code, evidence = self.turn(root, store, "enable")
                if outcome is ReadOutcome.LOCKED:  # The one state a person can end, so it says so and names the command.
                    self.assertEqual((20, "The key store of this machine is locked."), (code, evidence["detail"]))
                    continue
                self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
        with self.subTest(provenance="not established"), patch.object(store, "read", return_value="never_established"):
            self.assertNotEqual(0, self.turn(root, store, "enable")[0])
        self.assertEqual(before, self.starts(root))
        self.assertEqual(0, self.turn(root, store, "enable")[0])

    def backup(self, root, name):
        from shutil import copytree

        copy = self.directory / name
        copytree(root.tenant_home / "cross", copy, symlinks=True)
        return copy

    def restore(self, root, copy):
        from shutil import copytree, rmtree

        rmtree(root.tenant_home / "cross")
        copytree(copy, root.tenant_home / "cross", symlinks=True)

    def test_a_backup_taken_while_on_does_not_turn_on_a_folder_since_turned_off(self):
        root, store = self.enabled()
        self.paired(root, store, "peer")
        copy = self.backup(root, "on")
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        self.restore(root, copy)
        before = self.starts(root)
        code, evidence = self.turn(root, store, "enable")
        self.assertNotEqual(0, code, evidence)
        self.assertEqual(before, self.starts(root))

    def test_an_older_backup_of_a_folder_turned_off_admits_no_earlier_pair(self):
        from floati.cross_gate import GateImage

        root, store = self.enabled()
        first, owner_one = self.paired(root, store, "one")
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        copy = self.backup(root, "off")
        self.assertEqual(0, self.turn(root, store, "enable")[0])
        second, owner_two = self.paired(root, store, "two")
        repeated = self.starts(root)[-1]
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        self.restore(root, copy)
        code, evidence = self.turn(root, store, "enable")
        self.assertEqual((0, "enabled"), (code, evidence["state"]), evidence)
        identity, generation = self.starts(root)[-1]
        # The older history cannot know the generation it lost, so the number repeats. The identity does not.
        self.assertEqual(repeated[1], generation)
        self.assertNotIn(identity, {repeated[0], owner_one.enable_id, owner_two.enable_id})
        image = GateImage.decode((root.tenant_home / "cross" / "gate-state").read_bytes())
        self.assertEqual(frozenset(), frozenset(image.pair_ids()))
        journal = self.journal(root, store)
        self.assertEqual({}, dict(_project(journal.read_committed(require_settled=True).records).active_pairs))
        for pair_id in (first, second):
            self.assertIsNone(store.observe(f"pair/{pair_id}").value)
            self.assertNotEqual("published", journal.lookup_pair(pair_id)["state"])

    def test_the_days_pairing_count_survives_turning_off_and_on(self):
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        for _ in range(3):
            JournalOpenings(self.journal(root, store)).open("S")
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        copy = self.backup(root, "three")
        self.assertEqual(0, self.turn(root, store, "enable")[0])
        JournalOpenings(self.journal(root, store)).open("S")
        count = lambda: _project(self.journal(root, store).read_committed(require_settled=True).records).quota_count
        self.assertEqual(4, count())
        # The documented rollback boundary: an older backup brings back the older count.
        self.assertEqual(0, self.turn(root, store, "disable")[0])
        self.restore(root, copy)
        self.assertEqual(0, self.turn(root, store, "enable")[0])
        self.assertEqual(3, count())

    def test_installed_endpoint_refuses_the_revoked_pair_before_envelope_input(self):
        from types import SimpleNamespace
        from floati import cross_optin
        from floati.cross_lan_tls import TlsIdentity
        from floati.cross_pair_codes import gate_prefix

        root, store = self.enabled()
        pair_id, _ = self.paired(root, store, "peer")
        identity = TlsIdentity(self.directory / "leaf", self.directory / "key", b"local leaf", b"peer leaf")
        gate = root.tenant_home / "cross" / "gate-state"
        handshakes = []

        def handshake(*_args, **_kwargs):
            handshakes.append(pair_id)
            raise EOFError

        def probe(endpoint, prefix):
            reader, sender = os.pipe()
            output, writer = os.pipe()
            try:
                os.write(sender, prefix + b"envelope")
                os.close(sender)
                sender = None
                before = gate.read_bytes()
                with patch("floati.cross_lan.TlsStream", side_effect=handshake):
                    self.assertIsNone(endpoint.accept_pipes(os.dup(reader), os.dup(writer), monotonic() + 5))
                os.close(writer)
                writer = None
                os.set_blocking(output, False)
                try:
                    written = os.read(output, 64)
                except BlockingIOError:
                    written = b""
                return os.read(reader, 64), written, before
            finally:
                for fd in (reader, output, sender, writer):
                    if fd is not None:
                        os.close(fd)

        class Material:
            """The installed pair material, a double: `paired()` writes no real key or leaf."""

            def __init__(self, *_args):
                self.journal = None

            def material(self, owner, activation):
                return bytes(32), identity

            def prove(self, record, *, phase):
                return True

        runtime = SimpleNamespace(current=lambda: SimpleNamespace(require=lambda: None))
        with self.backend(root, store), patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                patch("floati.cross_pair_material.InstalledPairMaterial", Material),\
                patch("floati.cross_peer.TlsRuntime", runtime):
            # One transport per process: the installed peer's own, and its own registered stdio endpoint.
            services = cross_optin._installed_services()
            transport = services.transport
            endpoint = services.start_stdio()
            with transport._gate_transaction() as current:
                key = current.pairs[0].inbound_key
            # Control: the pair's own next prefix reaches its handshake and advances the gate.
            _, _, before = probe(endpoint, gate_prefix(key, 1))
            self.assertEqual([pair_id], handshakes, "the control prefix did not reach the pair's handshake")
            self.assertNotEqual(before, gate.read_bytes())
            code, result = self.run_cli(root, "unpair", "--pair-id", pair_id)
            self.assertEqual(0, code, result)
            unread, written, before = probe(endpoint, gate_prefix(key, 2))
        self.assertEqual([pair_id], handshakes, "a revoked pair reached the handshake")
        self.assertEqual(b"envelope", unread)
        self.assertEqual(b"", written)
        self.assertEqual(before, gate.read_bytes())

    def relay(self, root, store, payload):
        """Run the installed relay as SSH would: stdin and stdout are the peer's protocol stream."""
        from floati import cross_optin
        from floati.cross_endpoint import run_endpoint

        reader, sender = os.pipe()
        output, writer = os.pipe()
        try:
            os.write(sender, payload)
            os.close(sender)
            sender = None
            error = None
            try:
                with self.backend(root, store), patch.object(cross_optin, "_installed_destination",
                                                             return_value=self.install):
                    run_endpoint("relay", cross_optin._installed_services, reader, writer)
            except ProtocolRefusal as exc:
                error = exc.code
            os.close(writer)
            writer = None
            os.set_blocking(reader, False)
            try:
                unread = os.read(reader, 64)
            except BlockingIOError:
                unread = b""
            return error, unread, os.read(output, 64)
        finally:
            for fd in (reader, output, sender, writer):
                if fd is not None:
                    os.close(fd)

    def test_relay_reaches_only_the_published_live_window_of_a_live_opening(self):
        import socket
        import threading
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window, window_directory
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        journal = self.journal(root, store)
        openings = JournalOpenings(journal)
        opening = openings.open("S")
        path = window_directory(root) / opening.token[:16]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            received = []

            def serve():
                accepted, _ = listener.accept()
                with accepted:
                    received.append(accepted.recv(16))
                    accepted.sendall(b"answer")

            # No published window: the relay refuses before reading its input.
            self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
            window = PairWindow.capture(path, monotonic() + 20)
            with publish_window(root, opening, window):
                record = root.tenant_home / "cross" / "pair-window"
                self.assertEqual(0o600, record.stat().st_mode & 0o777)
                # A relay that never connects must fail this test, not hang its process.
                listener.settimeout(20)
                worker = threading.Thread(target=serve, daemon=True)
                worker.start()
                try:
                    self.assertEqual((None, b"", b"answer"), self.relay(root, store, b"ask"))
                finally:
                    worker.join(10)
                self.assertEqual([b"ask"], received)

                # A window the OS does not attribute to its publisher: the peer is this
                # process, the record names a live child.
                published = record.read_bytes()
                with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                      stdin=subprocess.PIPE) as child:
                    from floati.framing import decode_frames, encode_frame
                    from floati.quiet_window import NativeHost

                    row, = decode_frames(published)
                    row.update(pid=child.pid, start_token=NativeHost().identity(child.pid))
                    record.write_bytes(encode_frame(row))
                    try:
                        self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
                    finally:
                        child.stdin.close()
                        child.wait(timeout=20)
                record.write_bytes(published)
                # A broadened socket is not the private window.
                path.chmod(0o755)
                self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
                path.chmod(0o600)
                # A closed opening scopes nothing, even with its window still listening.
                openings.close(opening)
                self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
            self.assertFalse(record.exists(), "the publisher left its window record behind")

    def test_window_provider_requires_live_deadline_and_service_readback(self):
        import socket
        from time import sleep
        from floati import cross_optin
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import WindowProvider, publish_window, window_directory
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        opening = JournalOpenings(self.journal(root, store)).open("S")
        path = window_directory(root) / opening.token[:16]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            with publish_window(root, opening, PairWindow.capture(path, monotonic() + 0.5)):
                sleep(0.6)
                self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
            with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
                with self.backend(root, store), patch.object(cross_optin, "_installed_destination",
                                                             return_value=self.install):
                    services = cross_optin._installed_services()
                # The installed peer serves the window from its InstalledInventory.
                provider = WindowProvider(services.effects)
                window = provider.current()
                self.assertIs(True, provider.verify(window, None))
                # Service readback: the installed configuration and the window record are re-read.
                config = self.install / ".floati-install" / "cross-endpoint.json"
                original = config.read_bytes()
                config.write_bytes(original.replace(b'"unit"', b'"unix"'))
                self.assertIs(False, self._verify(provider, window))
                config.write_bytes(original)
                self.assertIs(True, provider.verify(window, None))
                record = root.tenant_home / "cross" / "pair-window"
                published = record.read_bytes()
                record.write_bytes(published[:-1] + b" " + published[-1:])
                self.assertIs(False, self._verify(provider, window))
                record.write_bytes(published)

    def listening(self, path):
        """A fresh private window that accepts every connection and records it.

        Each refusal below must hold with a listener ready to accept, so no
        kernel backlog limit can refuse in the provider's place.
        """
        import socket
        import threading

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(4)
        listener.setblocking(False)
        accepted = []
        drained = threading.Event()
        wake, stop = socket.socketpair()
        self.addCleanup(wake.close)
        self.addCleanup(stop.close)

        def serve():
            while True:
                ready, _, _ = select.select([listener, wake], [], [], 20)
                if not ready:
                    return
                # Drain pending connections even if the stop signal arrived first.
                while True:
                    try:
                        connection, _ = listener.accept()
                    except BlockingIOError:
                        break
                    accepted.append(path)
                    connection.close()
                if wake in ready:
                    drained.set()
                    return

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()

        def finish():
            stop.close()
            worker.join(5)
            self.assertFalse(worker.is_alive(), "window recorder did not stop")
            self.assertTrue(drained.is_set(), "window recorder stopped before draining")
            return accepted

        self.addCleanup(finish)
        return finish

    def window_of(self, root, opening):
        from floati.cross_pair_installed import window_directory

        return window_directory(root) / opening.token[:16]

    def test_relay_refuses_a_closed_opening_even_with_a_ready_window(self):
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        openings = JournalOpenings(self.journal(root, store))
        opening = openings.open("S")
        path = self.window_of(root, opening)
        accepted = self.listening(path)
        with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
            openings.close(opening)
            self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
        self.assertEqual([], accepted(), "the relay connected to the window of a closed opening")

    def test_relay_refuses_a_window_naming_another_openings_token(self):
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings
        from floati.framing import decode_frames

        root, store = self.enabled()
        openings = JournalOpenings(self.journal(root, store))
        mine, theirs = openings.open("S"), openings.open("S")
        path = self.window_of(root, mine)
        accepted = self.listening(path)
        record = root.tenant_home / "cross" / "pair-window"
        with publish_window(root, mine, PairWindow.capture(path, monotonic() + 20)):
            published = record.read_bytes()
            row, = decode_frames(published)
            # A live opening's ID, with the token of another live opening it does not own.
            record.write_bytes(encode_frame(dict(row, ceremony_token=theirs.token)))
            self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
            record.write_bytes(published)
        self.assertEqual([], accepted(), "the relay connected to a window whose opening it does not own")

    def dead_window(self, root, store):
        """What an SSH show leaves when its terminal closes: its record and its socket, and no process."""
        import socket
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings
        from floati.framing import decode_frames
        from floati.quiet_window import NativeHost

        opening = JournalOpenings(self.journal(root, store)).open("S")
        path = self.window_of(root, opening)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            record = root.tenant_home / "cross" / "pair-window"
            with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
                with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
                    row, = decode_frames(record.read_bytes())
                left = encode_frame(dict(row, pid=child.pid, start_token=NativeHost().identity(child.pid)))
                child.stdin.close()
                child.wait(timeout=20)
        record.write_bytes(left)
        record.chmod(0o600)
        self.assertTrue(path.is_socket())
        return record, path

    def test_a_window_whose_show_died_never_blocks_the_next_one(self):
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        record, dead = self.dead_window(root, store)
        opening = JournalOpenings(self.journal(root, store)).open("S")
        path = self.window_of(root, opening)
        self.listening(path)
        with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
            self.assertIn(opening.opening_id.encode("ascii"), record.read_bytes())
            self.assertFalse(os.path.lexists(dead), "the dead show's socket stayed")
            # A live window is never replaced.
            with self.assertRaises((ProtocolRefusal, OSError)):
                with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
                    self.fail("a second window took a live one's place")
        self.assertFalse(record.exists())

    def test_disable_removes_a_window_whose_show_died(self):
        root, store = self.enabled()
        record, dead = self.dead_window(root, store)
        with self.backend(root, store):
            code, evidence = self.run_cli(root, "disable")
        self.assertEqual((0, "complete"), (code, evidence["state"]), evidence)
        self.assertFalse(record.exists() or os.path.lexists(dead))

    def test_publisher_refuses_a_window_outside_the_window_directory(self):
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings

        root, store = self.enabled()
        opening = JournalOpenings(self.journal(root, store)).open("S")
        elsewhere = root.tenant_home / "cross" / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        path = elsewhere / opening.token[:16]
        self.listening(path)
        with self.assertRaises(ProtocolRefusal) as refused:
            with publish_window(root, opening, PairWindow.capture(path, monotonic() + 20)):
                self.fail("a window outside the window directory was published")
        self.assertEqual("cross_endpoint_unproved", refused.exception.code)
        self.assertFalse((root.tenant_home / "cross" / "pair-window").exists())

    def test_relay_refuses_a_record_naming_a_socket_outside_the_window_directory(self):
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window
        from floati.cross_pair_storage import JournalOpenings
        from floati.framing import decode_frames

        root, store = self.enabled()
        opening = JournalOpenings(self.journal(root, store)).open("S")
        elsewhere = root.tenant_home / "cross" / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        outside = elsewhere / opening.token[:16]
        accepted = self.listening(outside)
        inside = self.window_of(root, opening)
        self.listening(inside)
        record = root.tenant_home / "cross" / "pair-window"
        with publish_window(root, opening, PairWindow.capture(inside, monotonic() + 20)):
            published = record.read_bytes()
            row, = decode_frames(published)
            # Everything as published except the socket, a private one the OS would accept.
            identity = list(PairWindow.capture(outside, monotonic() + 20).identity)
            record.write_bytes(encode_frame(dict(row, path=str(outside), identity=identity)))
            self.assertEqual(("cross_endpoint_unproved", b"ask", b""), self.relay(root, store, b"ask"))
            record.write_bytes(published)
        self.assertEqual([], accepted(), "the relay connected to a socket outside the window directory")

    @staticmethod
    def _verify(provider, window):
        try:
            return provider.verify(window, None)
        except ProtocolRefusal:
            return False
