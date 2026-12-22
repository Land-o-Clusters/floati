"""Release-bound observations for the strict SSH control cases. No measurement is shipped yet.

The profile selects one complete run of the fixed control topology. Never merge
runs, consult caller files or treat a client version string as an observation.
"""
from __future__ import annotations

import os

from . import cross_ssh


MEASUREMENTS = {}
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
