"""Dark installation tests. No SSH process, server, credentials or SSH configuration."""
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from floati import cross_optin, cross_ssh
from floati.cli import main
from floati.cross_keystore import FixtureStore
from floati.cross_ssh_qualification import QUALIFICATION, qualified
from floati.errors import ProtocolRefusal
from floati.framing import encode_frame
from tests.temp_roots import REAL_TEMP_ROOT


CLIENT = "/usr/bin/ssh"
PINS = ("BatchMode=yes", "RequestTTY=no", "ForwardAgent=no", "ForwardX11=no",
        "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none",
        "PermitLocalCommand=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
        "CheckHostIP=no", "ConnectTimeout=10", "ServerAliveInterval=15", "ServerAliveCountMax=2")
A, B = "192.0.2.10", "192.0.2.11"


def observations():
    def connection(address, outcome):
        return dict(destination=address, outcome=outcome, before=("user:1", "system:absent"),
                    after=("user:1", "system:absent"), writes=(), files_observed=2,
                    tcp=((address, 2222),), extra_egress=(), lost_events=0, observers=("tree", "files", "network"))

    def command(verb):
        return (CLIENT, "-F", "none", "-T", "-e", "none",
                *(part for pin in PINS for part in ("-o", pin)),
                "-p", "2222", "-l", "me", "--", "known.invalid", "/opt/floati " + verb)

    return dict(
        strict_argv=dict(endpoint=command("cross endpoint --stdio"), relay=command("cross pair relay"),
                         effective=PINS, config_reads=(), helpers=(), ignored=()),
        command_bytes=dict(endpoint=b"/opt/floati cross endpoint --stdio", relay=b"/opt/floati cross pair relay",
                           invalid_spawns=0, launcher_mismatch="refused"),
        known_host=connection(A, "exchange"), unknown_host=connection(A, "host_key_verification_failed"),
        changed_address=connection(B, "exchange"),
        inner_stream=dict(endpoint=("gate", "tls"), relay=("commit", "contribute", "open", "tls"),
                          extra_fields=(), plaintext_secrets=0),
        child_isolation=dict(terminal_fds=(), prompts=0, secret_leaks=0, streams=1, binary_errors=0),
        stderr_bounds=dict(at_limit="alive", over_bytes="terminated", over_time="terminated",
                           quiet="alive", retained=("class", "exit_status", "signal"), canary_leaks=0),
        group_cleanup=dict(group="private", signals=("TERM", "KILL"), grace_seconds=5, survivors=0, unreaped=0),
        endpoint_path=dict(mode="strict", idle_seconds=60, cap_seconds=1800, opt_out="refused", exchange="complete"),
        bootstrap_relay=dict(mode="strict", streams=1, silent_seconds=61, final_stream=1, final="timely",
                             closed_window="refused", second_stream="refused", partial="timeout", expired="timeout"))


class InstalledFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(tmp.cleanup)
        self.install = Path(tmp.name).resolve()
        self.root = self.install / "fleet one" / "root"
        self.root.mkdir(mode=0o700, parents=True)
        self.meta = self.install / ".floati-install"
        self.meta.mkdir(mode=0o700)
        self.path = self.meta / QUALIFICATION
        self.config = self.meta / "cross-endpoint.json"
        self.config.write_bytes(encode_frame(dict(schema_version=1, enable_id="a"*32, token="b"*32,
                                                  root=str(self.root), enable_generation=1, unit="none")))
        self.config.chmod(0o600)
        self.digest = sha256(Path(CLIENT).read_bytes()).hexdigest()
        self.command = "floati cross qualify-ssh --root " + shlex.quote(str(self.root))
        self.argv = ["cross", "qualify-ssh", "--root", str(self.root)]
        self.start(patch.object(cross_optin, "_installed_destination", return_value=self.install))
        self.start(patch.object(cross_optin, "_terminal", side_effect=lambda: os.open(os.devnull, os.O_RDONLY)))
        self.foreground = self.start(patch.object(os, "tcgetpgrp", return_value=os.getpgrp()))
        self.spawn = self.start(patch.object(cross_ssh, "SshProcess", side_effect=AssertionError("spawn")))

    def start(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def admit(self):
        def backend(root, kind, maintenance=False):
            store = FixtureStore()
            return store, cross_optin.InstalledInventory(root, store, self.install)
        return self.start(patch.object(cross_optin, "open_backend", side_effect=backend))

    def measured(self):
        from floati import cross_ssh_platform as platform
        self.admit()
        self.cases = observations()
        self.profile = platform.profile(CLIENT, self.digest)
        self.table = {self.profile: (("run-1", self.cases),)}
        self.start(patch.object(platform, "MEASUREMENTS", self.table))

    def cli(self, expected, args=None, *, expect_absence=False):
        stream = StringIO()
        with redirect_stdout(stream):
            rc = main(self.argv if args is None else args)
        artifact = json.loads(stream.getvalue())
        if expect_absence:
            self.assertFalse(self.path.exists(), f"published despite a failed check: {artifact}")
        self.assertEqual(expected, rc, artifact)
        self.assertEqual({0: "ok", 20: "refused", 35: "degraded"}[expected], artifact["status"])
        self.assertEqual("cross", artifact["command"])
        return artifact["evidence"]

    def refused(self, check):
        evidence = self.cli(20, expect_absence=True)
        self.assertEqual("cross_ssh_qualification_failed", evidence["code"])
        self.assertEqual(check, evidence["refusal_detail"]["check"])
        self.assertEqual(f"SSH check {check} failed. The qualification record is unchanged.", evidence["detail"])
        self.assertFalse(self.path.exists())
        self.assertEqual([self.config], list(self.meta.iterdir()))
        self.spawn.assert_not_called()
        return evidence


class ProducerTests(InstalledFixture):
    def test_absent_measurements_never_publish(self):
        from floati import cross_ssh_platform as platform
        self.admit()
        self.start(patch.object(platform, "MEASUREMENTS", {}))
        self.assertEqual("This release has no test results for your SSH client and platform.",
                         self.refused("platform_match")["remedy"])

    def test_an_unexamined_store_is_refused_and_no_delegated_switch(self):
        from floati.cross_keystore import KeychainStore, SecretServiceStore

        for store in (KeychainStore, SecretServiceStore):
            self.start(patch.object(store, "noninteractive", None))
        self.assertEqual("cross_key_store_unavailable", self.cli(20)["code"])
        self.assertEqual("arguments_invalid", self.cli(20, self.argv + ["--include-delegated"])["code"])
        self.assertFalse(self.path.exists())
        self.spawn.assert_not_called()

    def test_record_round_trip_through_both_consumers_and_retry(self):
        from floati.cross_pair_adapter import open_pair_services
        from floati.root import FloatiRoot
        self.measured()
        ok = {"modes": ["strict"], "bootstrap": True}
        self.assertEqual(ok, self.cli(0))
        self.assertEqual((f'{{"bootstrap":true,"executable":"/usr/bin/ssh","modes":["strict"],'
                          f'"schema_version":1,"sha256":"{self.digest}"}}\n').encode(), self.path.read_bytes())
        info = self.path.stat()
        self.assertEqual((0o600, os.getuid(), 1), (stat.S_IMODE(info.st_mode), info.st_uid, info.st_nlink))
        self.assertEqual(ok, self.cli(0))
        self.assertTrue(os.path.samestat(info, self.path.stat()))
        strict = cross_ssh.SshTarget("me", "known.invalid", 2222, "/opt/floati")
        delegated = cross_ssh.SshTarget("me", "known.invalid", 2222, "/opt/floati", "desk")
        self.assertFalse(qualified(self.meta, CLIENT, delegated, False))
        self.spawn.assert_not_called()
        self.spawn.side_effect = None
        services = open_pair_services(FloatiRoot.open_direct_home(self.root))
        peer = cross_optin._installed_services()
        services.open_ssh(strict, bootstrap=True)
        peer.transport._ssh_runtime.open(strict, bootstrap=False)
        self.assertEqual([True, False], [call.kwargs["bootstrap"] for call in self.spawn.call_args_list])
        with patch("floati.cross_ssh_qualification._client_digest", return_value="0"*64):
            with self.assertRaises(ProtocolRefusal):
                services.open_ssh(strict, bootstrap=True)
        self.assertEqual(2, self.spawn.call_count)

    def test_every_case_and_field_required(self):
        self.measured()
        for name, fields in list(self.cases.items()):
            with self.subTest(case=name):
                del self.cases[name]
                self.refused(name)
                self.cases[name] = fields
            for key in list(fields):
                with self.subTest(case=name, field=key):
                    old = fields.pop(key)
                    self.refused("strict_egress" if key in ("tcp", "extra_egress", "lost_events", "observers") else name)
                    fields[key] = old

    def test_address_change_write_even_if_restored_prevents_publication(self):
        self.measured()
        self.cases["changed_address"]["writes"] = ("replace",)
        self.refused("changed_address")

    def test_contrary_measurements(self):
        self.measured()
        for check, field, value in (
            ("known_host", "after", ("changed",)), ("unknown_host", "outcome", "timeout"),
            ("changed_address", "destination", A), ("strict_argv", "effective", PINS[:-1]),
            ("command_bytes", "relay", b"wrong"), ("inner_stream", "extra_fields", ("machine",)),
            ("child_isolation", "prompts", 1), ("stderr_bounds", "canary_leaks", 1),
            ("group_cleanup", "survivors", 1), ("endpoint_path", "mode", "delegated"),
            ("bootstrap_relay", "mode", "delegated"), ("bootstrap_relay", "silent_seconds", 60),
            ("bootstrap_relay", "final_stream", 2), ("bootstrap_relay", "expired", "complete")):
            with self.subTest(check=check, field=field), patch.dict(self.cases[check], {field: value}):
                self.refused(check)
        for name in ("known_host", "unknown_host", "changed_address"):
            for field, value in (("tcp", ((A, 2222), (B, 2222))), ("lost_events", 1),
                                 ("extra_egress", ("blocked",)), ("lost_events", False)):
                with self.subTest(name=name, field=field), patch.dict(self.cases[name], {field: value}):
                    self.refused("strict_egress")

    def test_stale_ambiguous_or_partial_profile(self):
        self.measured()
        from floati import cross_ssh_platform as platform
        with patch.dict(self.table, {platform.profile(CLIENT, "0"*64): self.table[self.profile]}, clear=True):
            self.refused("platform_match")
        other = deepcopy(self.cases)
        other["bootstrap_relay"]["final"] = "late"
        self.table[self.profile] += (("run-2", other),)
        self.refused("platform_match")

    def test_foreground_seat_root_and_client_required(self):
        self.measured()
        self.foreground.return_value = -1
        self.refused("install_identity")
        self.foreground.return_value = os.getpgrp()
        with patch.object(cross_optin, "_seat_context", return_value="seat"):
            self.refused("install_identity")
        with patch("floati.cross_ssh_qualification._trusted_helper", return_value=False):
            self.refused("client_identity")
        with patch.object(cross_ssh, "_SSH_EXECUTABLE", "ssh"):
            self.refused("client_identity")
        other = self.install / "second"
        other.mkdir(mode=0o700)
        self.assertEqual("install_identity", self.cli(20, self.argv[:-1] + [str(other)])["refusal_detail"]["check"])
        self.assertFalse(self.path.exists())

    def test_local_argv_regression(self):
        self.measured()
        original = cross_ssh.SshTarget.arguments
        def changed(target, *, bootstrap):
            return [arg for arg in original(target, bootstrap=bootstrap) if arg != "CheckHostIP=no"]
        with patch.object(cross_ssh.SshTarget, "arguments", changed):
            self.refused("strict_argv")

    def test_precommit_failures_preserve_previous_bytes_and_cleanup(self):
        self.measured()
        for op in ("fsync", "replace", "fchmod"):
            with self.subTest(op=op), patch.object(os, op, side_effect=OSError):
                self.refused("publish_record")
        self.path.write_bytes(b"old\n")
        self.path.chmod(0o600)
        with patch.object(os, "replace", side_effect=OSError):
            self.assertEqual("publish_record", self.cli(20)["refusal_detail"]["check"])
        self.cases["changed_address"]["writes"] = ("write",)
        self.assertEqual("changed_address", self.cli(20)["refusal_detail"]["check"])
        self.assertEqual(b"old\n", self.path.read_bytes())
        self.assertEqual({self.config, self.path}, set(self.meta.iterdir()))

    def test_post_rename_sync_uncertainty_does_not_roll_back(self):
        self.measured()
        real = os.fsync
        def sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError
            real(fd)
        with patch.object(os, "fsync", sync):
            result = self.cli(35)
        self.assertEqual("cross_ssh_publication_unknown", result["code"])
        self.assertIn(self.command, result["detail"])
        self.assertTrue(self.path.exists())
        self.cli(0)

    def test_unsafe_record_is_never_replaced(self):
        self.measured()
        self.path.symlink_to(self.config)
        self.assertEqual("install_identity", self.cli(20)["refusal_detail"]["check"])
        self.assertTrue(self.path.is_symlink())

    def test_commit_rechecks_client_configuration_record_and_attendance(self):
        from floati import cross_ssh_qualification
        self.measured()
        with patch.object(cross_ssh_qualification, "_client_digest", side_effect=[self.digest, "0"*64]):
            self.refused("client_identity")
        self.foreground.side_effect = [os.getpgrp(), -1]
        self.refused("install_identity")
        self.foreground.side_effect = None
        for destination in (self.config, self.path):
            before = self.config.read_bytes()
            def replace_during_check(executable):
                destination.write_bytes(b"another writer")
                destination.chmod(0o600)
                return self.digest
            with self.subTest(destination=destination), patch.object(
                    cross_ssh_qualification, "_client_digest", side_effect=replace_during_check):
                self.assertEqual("install_identity", self.cli(20)["refusal_detail"]["check"])
                self.assertEqual(b"another writer", destination.read_bytes())
            self.config.write_bytes(before)
        self.assertEqual({self.config, self.path}, set(self.meta.iterdir()))

    def test_identical_bytes_at_a_replaced_record_cannot_be_overwritten(self):
        from floati import cross_ssh_qualification
        self.measured()
        self.path.write_bytes(b"prior")
        self.path.chmod(0o600)
        def competing_writer(executable):
            other = self.meta / "other"
            other.write_bytes(self.path.read_bytes())
            other.chmod(0o600)
            other.replace(self.path)
            return self.digest
        with patch.object(cross_ssh_qualification, "_client_digest", side_effect=competing_writer):
            self.assertEqual("install_identity", self.cli(20)["refusal_detail"]["check"])
        self.assertEqual(b"prior", self.path.read_bytes())

    def test_peer_displays_the_remedy_only_for_ssh(self):
        from floati.cross_address import render
        from floati.cross_session import ReceiptStatus
        from floati.root import FloatiRoot
        root = FloatiRoot.open_direct_home(self.root)
        status = ReceiptStatus("UNKNOWN", "outbound", None, "cross_runtime_unsupported")
        self.admit()
        runtime = cross_optin._installed_services().transport._ssh_runtime
        with self.assertRaises(ProtocolRefusal) as refused:
            runtime.open(cross_ssh.SshTarget("me", "known.invalid", 2222, "/opt/floati"), bootstrap=False)
        for detail, expected in ((refused.exception.detail,
                                  f"This SSH client or mode is unqualified. Run {self.command} on this machine before trying again."),
                                 ("TLS unavailable", "TLS unavailable")):
            result = render(status, label="desk", node="sender", pair="a"*32, root=root, verb="send", detail=detail)
            self.assertEqual(expected, result[2])

    def test_requalification_replaces_only_after_complete_evidence(self):
        self.measured()
        self.path.write_bytes(b"old\n")
        self.path.chmod(0o600)
        before = self.path.stat()
        self.cli(0)
        self.assertFalse(os.path.samestat(before, self.path.stat()))
        self.assertEqual(self.digest, json.loads(self.path.read_bytes())["sha256"])
        self.assertEqual({self.path, self.config}, set(self.meta.iterdir()))

    def test_join_preflight_after_admission_before_ceremony(self):
        admission = self.admit()
        join = ["cross", "pair", "join", "--root", str(self.root), "--ssh-user", "me",
                "--ssh-host", "known.invalid", "--ssh-launcher", "/opt/floati"]
        with patch("floati.cross_pair_adapter.run_attended", side_effect=AssertionError("ceremony")):
            result = self.cli(20, join)
        admission.assert_called_once()
        self.assertEqual("cross_runtime_unsupported", result["code"])
        self.assertEqual(f"This SSH client or mode is unqualified. Run {self.command} on this machine before trying again.",
                         result["remedy"])
        self.spawn.assert_not_called()


# The one Linux guest and client measured by run b3a42d6906455f593eafb423c8479950. Its evidence is
# docs/evidence/floati-ssh-platform-measure-1-p5v-2026-12-20.json, which publishes the digest below.
MEASURED = os.uname_result(("Linux", "guest", "6.8.0-155-generic",
                            "#155-Ubuntu SMP PREEMPT_DYNAMIC Wed Dec  2 12:32:28 UTC 2026", "x86_64"))
MEASURED_CLIENT = "fc47ea24323fdd5687c5aefae6fd0060faabfa8f2944c6a68f6a442fbe0dd131"
PROJECTION = "3e2dafde8df7c668ad29002c65c615b58ad685a7bbb75bc88d4c8a4bcd0d3a98"


class ReleasedMeasurementTests(InstalledFixture):
    """The shipped table admits one measured client and refuses every neighbour of it."""

    def on(self, system, digest):
        from floati import cross_ssh_platform as platform
        self.start(patch.object(platform.os, "uname", return_value=system))
        self.start(patch("floati.cross_ssh_qualification._client_digest", return_value=digest))

    def test_the_measured_client_qualifies(self):
        self.admit()
        self.on(MEASURED, MEASURED_CLIENT)
        self.assertEqual({"modes": ["strict"], "bootstrap": True}, self.cli(0))
        self.assertEqual(MEASURED_CLIENT, json.loads(self.path.read_bytes())["sha256"])

    def test_any_other_platform_or_client_is_refused(self):
        self.admit()
        others = [("client", MEASURED, "0" * 64)]
        for index, value in ((0, "Darwin"), (2, "6.8.0-156-generic"), (3, "#156-Ubuntu SMP"), (4, "aarch64")):
            changed = list(MEASURED)
            changed[index] = value
            others.append((value, os.uname_result(changed), MEASURED_CLIENT))
        from floati import cross_ssh_platform as platform
        for name, system, digest in others:
            with self.subTest(other=name), patch.object(platform.os, "uname", return_value=system), patch(
                    "floati.cross_ssh_qualification._client_digest", return_value=digest):
                self.refused("platform_match")

    def test_the_shipped_record_is_the_reviewed_projection_alone(self):
        from floati import cross_ssh_platform as platform
        self.assertEqual(1, len(platform.MEASUREMENTS))
        self.assertEqual(PROJECTION, sha256(repr(platform.MEASUREMENTS).encode("utf-8")).hexdigest())
