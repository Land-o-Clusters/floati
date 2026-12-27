"""Release-bound observations for the strict SSH control cases.

The profile selects one complete run of the fixed control topology. Never merge
runs, consult caller files or treat a client version string as an observation.
"""
from __future__ import annotations

import os

from . import cross_ssh


# One offline Ubuntu 24.04 guest and its /usr/bin/ssh, run b3a42d6906455f593eafb423c8479950. Generated from
# docs/evidence/floati-ssh-platform-measure-1-p5v-2026-12-20.json and never edited by hand: a test pins its
# digest. The key names the kernel build and the client's bytes, so an update of either needs a new run.
MEASUREMENTS = {
    (
        "Linux", "6.8.0-155-generic", "#155-Ubuntu SMP PREEMPT_DYNAMIC Wed Dec  2 12:32:28 UTC 2026",
        "x86_64", "/usr/bin/ssh", "fc47ea24323fdd5687c5aefae6fd0060faabfa8f2944c6a68f6a442fbe0dd131",
        "strict-endpoint-relay-v1"
    ): (("b3a42d6906455f593eafb423c8479950", {
        "strict_argv": {
            "endpoint": (
                "/usr/bin/ssh", "-F", "none", "-T", "-e", "none", "-o", "BatchMode=yes", "-o",
                "RequestTTY=no", "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o",
                "ClearAllForwardings=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                "-o", "PermitLocalCommand=no", "-o", "StrictHostKeyChecking=yes", "-o",
                "UpdateHostKeys=no", "-o", "CheckHostIP=no", "-o", "ConnectTimeout=10", "-o",
                "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", "-p", "2222", "-l",
                "me", "--", "known.invalid", "/opt/floati cross endpoint --stdio"
            ),
            "relay": (
                "/usr/bin/ssh", "-F", "none", "-T", "-e", "none", "-o", "BatchMode=yes", "-o",
                "RequestTTY=no", "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o",
                "ClearAllForwardings=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                "-o", "PermitLocalCommand=no", "-o", "StrictHostKeyChecking=yes", "-o",
                "UpdateHostKeys=no", "-o", "CheckHostIP=no", "-o", "ConnectTimeout=10", "-o",
                "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2", "-p", "2222", "-l",
                "me", "--", "known.invalid", "/opt/floati cross pair relay"
            ),
            "effective": (
                "BatchMode=yes", "RequestTTY=no", "ForwardAgent=no", "ForwardX11=no",
                "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none",
                "PermitLocalCommand=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                "CheckHostIP=no", "ConnectTimeout=10", "ServerAliveInterval=15",
                "ServerAliveCountMax=2"
            ),
            "config_reads": (),
            "helpers": (),
            "ignored": (),
        },
        "known_host": {
            "destination": "192.0.2.10",
            "outcome": "exchange",
            "before": (
                "dfeb910f8b4841b3c67163a2d71ff192", "a1e44818d09b1cf15d15567c831de4da",
                "454626c281f42f3636ba1ba7922d7fbb", "37d132d14ec6a42049565a7b529324a4",
                "8388fcca4e13138247169ad3e7bdcd09", "97f348ba3dc8955687d16ce607969569",
                "cc748017d70177ff7690dde659fdcdfc", "ec3b4cf6067d8f11f40af4fa6ec7dcf4",
                "a3d0c30b221d452739886f55b26aac0a", "f116e50e0cb186309f5d1cea00612fe8",
                "b7cfb07012f6b3a62b0931a730cdb616", "340b7041487fe3e7b6e32a254458d5f0",
                "57143e46a9bf6d07d9755fbd37b41584"
            ),
            "after": (
                "dfeb910f8b4841b3c67163a2d71ff192", "a1e44818d09b1cf15d15567c831de4da",
                "454626c281f42f3636ba1ba7922d7fbb", "37d132d14ec6a42049565a7b529324a4",
                "8388fcca4e13138247169ad3e7bdcd09", "97f348ba3dc8955687d16ce607969569",
                "cc748017d70177ff7690dde659fdcdfc", "ec3b4cf6067d8f11f40af4fa6ec7dcf4",
                "a3d0c30b221d452739886f55b26aac0a", "f116e50e0cb186309f5d1cea00612fe8",
                "b7cfb07012f6b3a62b0931a730cdb616", "340b7041487fe3e7b6e32a254458d5f0",
                "57143e46a9bf6d07d9755fbd37b41584"
            ),
            "files_observed": 13,
            "tcp": (("192.0.2.10", 2222),),
            "writes": (),
            "extra_egress": (),
            "lost_events": 0,
            "observers": ("tree", "files", "network"),
        },
        "unknown_host": {
            "destination": "192.0.2.10",
            "outcome": "host_key_verification_failed",
            "before": (
                "f234400be3fe772fd7ebbcb441dedfc3", "cc9cf7c096398696bfc78dcf8024bed8",
                "5f9357b78135f0aa0e134165e6c523f0", "90d9ac15046776388190a8538edb4993",
                "966900d6d8ce7a9545346ae36b28bff2", "bdfe13a5f4a750034bc1e79bf0d4f818",
                "908444525df1928f0734a99ce0da0347", "f8061cd4b5dcf112a8e597c9763d3fb1",
                "29360beca219796b4d652f672546dfb2", "4365878d134f92a8ab5ccbd23422a228",
                "70edee907c00a6eb4d24a65efe0fc4c8", "52a1dcfbb59f4127e6136cef0056f101",
                "5d5d999bdc3c29c5b6c81192c19edced"
            ),
            "after": (
                "f234400be3fe772fd7ebbcb441dedfc3", "cc9cf7c096398696bfc78dcf8024bed8",
                "5f9357b78135f0aa0e134165e6c523f0", "90d9ac15046776388190a8538edb4993",
                "966900d6d8ce7a9545346ae36b28bff2", "bdfe13a5f4a750034bc1e79bf0d4f818",
                "908444525df1928f0734a99ce0da0347", "f8061cd4b5dcf112a8e597c9763d3fb1",
                "29360beca219796b4d652f672546dfb2", "4365878d134f92a8ab5ccbd23422a228",
                "70edee907c00a6eb4d24a65efe0fc4c8", "52a1dcfbb59f4127e6136cef0056f101",
                "5d5d999bdc3c29c5b6c81192c19edced"
            ),
            "files_observed": 13,
            "tcp": (("192.0.2.10", 2222),),
            "writes": (),
            "extra_egress": (),
            "lost_events": 0,
            "observers": ("tree", "files", "network"),
        },
        "changed_address": {
            "destination": "192.0.2.11",
            "outcome": "exchange",
            "before": (
                "dcf389b32a39e0f232ef5c933b27a88a", "5d91f54641ac6aa298f7a40e1c68e02e",
                "6c98fa50e5f2eb90e37af000b28ecfd9", "d9005d1e9047d3a9ea761198121b991c",
                "b5725bbbdf5ae4ae2a1c5d0a03d14378", "ee625d5e61a8a4b4da62722d9bdc8be0",
                "8ec105fb0fa8d050911a31b5ee5cd0b4", "ce2fb4e953e12cae56f0c2af2183854d",
                "f3265f674f92667d9ba840d356573ccd", "d8107a97c5cda78fe97c533d25178d5d",
                "f03ed8919b2ec33c5c3042a3bf9fb7b1", "b2d91107a46a596ea98c485916d7e243",
                "b455b1293c88335643f8ff7610f6385e"
            ),
            "after": (
                "dcf389b32a39e0f232ef5c933b27a88a", "5d91f54641ac6aa298f7a40e1c68e02e",
                "6c98fa50e5f2eb90e37af000b28ecfd9", "d9005d1e9047d3a9ea761198121b991c",
                "b5725bbbdf5ae4ae2a1c5d0a03d14378", "ee625d5e61a8a4b4da62722d9bdc8be0",
                "8ec105fb0fa8d050911a31b5ee5cd0b4", "ce2fb4e953e12cae56f0c2af2183854d",
                "f3265f674f92667d9ba840d356573ccd", "d8107a97c5cda78fe97c533d25178d5d",
                "f03ed8919b2ec33c5c3042a3bf9fb7b1", "b2d91107a46a596ea98c485916d7e243",
                "b455b1293c88335643f8ff7610f6385e"
            ),
            "files_observed": 13,
            "tcp": (("192.0.2.11", 2222),),
            "writes": (),
            "extra_egress": (),
            "lost_events": 0,
            "observers": ("tree", "files", "network"),
        },
        "bootstrap_relay": {
            "mode": "strict",
            "streams": 1,
            "silent_seconds": 61,
            "final": "timely",
            "final_stream": 1,
            "closed_window": "refused",
            "second_stream": "refused",
            "partial": "timeout",
            "expired": "timeout",
        },
        "command_bytes": {
            "endpoint": b"/opt/floati cross endpoint --stdio",
            "relay": b"/opt/floati cross pair relay",
            "invalid_spawns": 0,
            "launcher_mismatch": "refused",
        },
        "inner_stream": {
            "endpoint": ("gate", "tls"),
            "relay": ("commit", "contribute", "open", "tls"),
            "extra_fields": (),
            "plaintext_secrets": 0,
        },
        "child_isolation": {
            "terminal_fds": (),
            "prompts": 0,
            "secret_leaks": 0,
            "streams": 1,
            "binary_errors": 0,
        },
        "stderr_bounds": {
            "at_limit": "alive",
            "over_bytes": "terminated",
            "over_time": "terminated",
            "quiet": "alive",
            "retained": ("class", "exit_status", "signal"),
            "canary_leaks": 0,
        },
        "group_cleanup": {
            "group": "private",
            "signals": ("TERM", "KILL"),
            "grace_seconds": 5,
            "survivors": 0,
            "unreaped": 0,
        },
        "endpoint_path": {
            "mode": "strict",
            "idle_seconds": 60,
            "cap_seconds": 1800,
            "opt_out": "refused",
            "exchange": "complete",
        },
    }),),
}
_POLICY = "strict-endpoint-relay-v1"
_FIRST, _MOVED = "192.0.2.10", "192.0.2.11"
_HOSTS = ("known_host", "unknown_host", "changed_address")
_PINS = (
    "BatchMode=yes", "RequestTTY=no", "ForwardAgent=no", "ForwardX11=no",
    "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none",
    "PermitLocalCommand=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
    "CheckHostIP=no", "ConnectTimeout=10", "ServerAliveInterval=15", "ServerAliveCountMax=2",
)


def profile(executable, digest):
    system = os.uname()
    return (system.sysname, system.release, system.version, system.machine, executable, digest, _POLICY)


def lookup(identity):
    runs = MEASUREMENTS.get(identity)
    if type(runs) is not tuple or len(runs) != 1 or type(runs[0]) is not tuple or len(runs[0]) != 2:
        return None
    run_id, cases = runs[0]
    if type(run_id) is not str or not run_id.strip() or type(cases) is not dict:
        return None
    return cases


def _matches(actual, expected):
    # True is not an event count, even where Python would compare it equal to 1.
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return (actual.keys() == expected.keys()
                and all(_matches(actual[key], value) for key, value in expected.items()))
    if type(expected) is tuple:
        return len(actual) == len(expected) and all(_matches(a, b) for a, b in zip(actual, expected))
    return actual == expected


def strict_argv(row):
    target = cross_ssh.SshTarget("me", "known.invalid", 2222, "/opt/floati")
    prefix = ["/usr/bin/ssh", "-F", "none", "-T", "-e", "none"]
    for pin in _PINS:
        prefix.extend(("-o", pin))
    prefix.extend(("-p", "2222", "-l", "me", "--", "known.invalid"))
    expected = dict(effective=_PINS, config_reads=(), helpers=(), ignored=())
    for phase, verb in (("endpoint", "cross endpoint --stdio"), ("relay", "cross pair relay")):
        argv = prefix + ["/opt/floati " + verb]
        if target.argv(bootstrap=phase == "relay") != argv:
            return False
        expected[phase] = tuple(argv)
    return _matches(row, expected)


def _unchanged(row, address, outcome):
    # The observer supplies opaque, per-file identities including absent paths.
    if type(row) is not dict:
        return False
    before = row.get("before")
    return (type(before) is tuple and len(before) >= 2
            and all(type(item) is str and item for item in before) and len(set(before)) == len(before)
            and _matches(row.get("files_observed"), len(before))
            and _matches(row.get("after"), before) and _matches(row.get("writes"), ())
            and row.get("outcome") == outcome and row.get("destination") == address)


def known_host(row):
    return _unchanged(row, _FIRST, "exchange")


def unknown_host(row):
    return _unchanged(row, _FIRST, "host_key_verification_failed")


def changed_address(row):
    return _unchanged(row, _MOVED, "exchange")


def strict_egress(cases):
    # One independent whole-tree observation per connection, including refusals.
    for name in _HOSTS:
        row = cases[name]
        trace = {k: v for k, v in row.items() if k not in {
            "destination", "outcome", "before", "after", "writes", "files_observed"}}
        if not _matches(trace, dict(tcp=((row["destination"], 2222),), extra_egress=(),
                                    lost_events=0, observers=("tree", "files", "network"))):
            return False
    return True


def bootstrap_relay(row):
    if type(row) is not dict or type(row.get("silent_seconds")) is not int or row["silent_seconds"] <= 60:
        return False
    return _matches(row, dict(mode="strict", streams=1, silent_seconds=row["silent_seconds"],
                              final_stream=1, final="timely", closed_window="refused", second_stream="refused",
                              partial="timeout", expired="timeout"))


# Independent protocol expectations for the fixed controls, not pass flags.
_EXPECTED = {
    "command_bytes": dict(endpoint=b"/opt/floati cross endpoint --stdio", relay=b"/opt/floati cross pair relay",
                          invalid_spawns=0, launcher_mismatch="refused"),
    "inner_stream": dict(endpoint=("gate", "tls"), relay=("commit", "contribute", "open", "tls"),
                         extra_fields=(), plaintext_secrets=0),
    "child_isolation": dict(terminal_fds=(), prompts=0, secret_leaks=0, streams=1, binary_errors=0),
    "stderr_bounds": dict(at_limit="alive", over_bytes="terminated", over_time="terminated",
                          quiet="alive", retained=("class", "exit_status", "signal"), canary_leaks=0),
    "group_cleanup": dict(group="private", signals=("TERM", "KILL"), grace_seconds=5, survivors=0, unreaped=0),
    "endpoint_path": dict(mode="strict", idle_seconds=60, cap_seconds=1800, opt_out="refused", exchange="complete"),
}


def failed_check(identity):
    cases = lookup(identity)
    if cases is None:
        return "platform_match"
    predicates = (strict_argv, known_host, unknown_host, changed_address, bootstrap_relay)
    for check in predicates:
        if not check(cases.get(check.__name__)):
            return check.__name__
    for name, expected in _EXPECTED.items():
        if not _matches(cases.get(name), expected):
            return name
    if set(cases) != set(_EXPECTED) | set(_HOSTS) | {"strict_argv", "bootstrap_relay"}:
        return "platform_match"
    if not strict_egress(cases):
        return "strict_egress"
    return None
