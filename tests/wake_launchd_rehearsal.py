"""Manual macOS rehearsal of an installed job with a vanished Codex target.

Use only on a disposable Mac with a GUI login. The runner borrows no
installed hook, user configuration or credential. Each label includes a
fresh temporary root. Only the job bootstrapped here is booted out.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


def git(*words):
    return subprocess.check_output(["/usr/bin/git", *words], text=True,
                                   stderr=subprocess.PIPE, timeout=60).strip()


def launchctl(*words):
    return subprocess.run(["/bin/launchctl", *words], capture_output=True,
                          text=True, timeout=15, check=False)


def measure(source, scenario, candidate):
    sys.path.insert(0, str(source))
    from tests.test_codex_binding_stable_path import CodexBindingStablePathTests
    from floati import admin_cli
    from floati.cli import main
    from floati.wake_daemon_launchd import LaunchAgentManager

    case = CodexBindingStablePathTests()
    try:
        case.setUp()
        case.bind(legacy=True)
        launcher = case.base / "fixture-launcher"
        starts = case.base / "starts"
        # The real CLI, with only the package-manager declaration redirected.
        # Count entries independently of the CLI result or log format.
        launcher.write_text(
            "#!/usr/bin/python3\n"
            "import os, sys, time\n"
            "sys.dont_write_bytecode = True\n"
            f"os.environ['HOME'] = {str(case.base)!r}\n"
            f"with open({str(starts)!r}, 'a') as log: print('start', time.time(), file=log)\n"
            f"sys.path.insert(0, {str(source)!r})\n"
            "from pathlib import Path\n"
            "from floati import cli, wake_daemon_adapters\n"
            f"wake_daemon_adapters.CODEX_EXECUTABLE = Path({str(case.link)!r})\n"
            "code = cli.main(sys.argv[1:])\n"
            f"with open({str(starts)!r}, 'a') as log: print('exit', time.time(), code, file=log)\n"
            "sys.exit(code)\n"
        )
        launcher.chmod(0o700)

        def manager(coordinate):
            return LaunchAgentManager(coordinate, installed_launcher=launcher,
                                      launch_agents_directory=case.base / "agents")

        admin_cli._wake_daemon_manager = manager
        job = manager(case.coordinate)
        target = f"{job.domain}/{job.label}"

        def call(verb, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = main(["wake", "daemon", verb, "--root", str(case.root.path),
                           "--as", case.node, "--harness", "codex", *args])
            evidence = json.loads(out.getvalue())["evidence"]
            return [rc, evidence.get("state"), evidence.get("code") or evidence.get("reason_code")]

        def absent():
            return launchctl("print", target).returncode == 113

        def unload():
            if not absent():
                launchctl("bootout", target)
            deadline = time.monotonic() + 15
            while not absent() and time.monotonic() < deadline:
                time.sleep(0.25)
            assert absent(), "fixture job still present"

        recovery = scenario in {"temporary", "permanent", "workspace"}
        assert call("consent", "--min-poll-seconds", "1", "--max-poll-seconds", "4" if recovery else "30",
                    "--max-backoff-seconds", "8" if recovery else "120", "--activation-epoch", "1")[0] == 0
        assert call("install")[0] == 0
        assert absent(), "cannot establish an unused label in this GUI domain"
        assert launchctl("print", job.domain).returncode == 0, "no GUI login on this Mac"
        runtime = case.root.path / "state/wake-daemon/runtime" / f"{case.coordinate.digest}.json"
        if scenario == "before":
            case.old.rename(case.old.with_name("away"))
        loaded = time.time()
        if scenario != "before":
            # Establish an ordinary, healthy job through the product itself.
            # No further demand is made once the program goes away.
            activation = call("start")
        else:
            assert launchctl("bootstrap", job.domain, str(job.plist_path)).returncode == 0
        try:
            initial = None
            if scenario != "before":
                assert activation[0] == 0, activation
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline:
                    if runtime.exists() and json.loads(runtime.read_text())["last_state"] == "idle":
                        break
                    time.sleep(0.1)
                if not runtime.exists():
                    info = launchctl("print", target)
                    facts = re.findall(r"(?m)^\t(?:state|runs|last exit code) = [^\n]+", info.stdout)
                    raise AssertionError(("no live runtime", facts, starts.read_text() if starts.exists() else ""))
                initial = json.loads(runtime.read_text())["last_state"]
                assert initial == "idle"
                assert "state = running" in launchctl("print", target).stdout
                path = case.workspace if scenario == "workspace" else case.old
                away = path.rename(path.with_name("away"))
            origin = time.time() if scenario != "before" else loaded
            begin = time.monotonic()
            if recovery:
                from floati.doctor import project_wake_daemon_health

                def doctor():
                    return [item["severity"] for item in project_wake_daemon_health(
                        case.root, currency_current=True) if item["subject"] == f"{case.node}/codex"]

                time.sleep(4)
                during = call("status")
                warning = doctor()
                if scenario != "permanent":
                    time.sleep(max(0, 10 - (time.monotonic() - begin)))
                    away.rename(path)
            time.sleep(max(0, (120 if recovery else 300) - (time.monotonic() - begin)))
            observed = launchctl("print", target)
            assert observed.returncode == 0
            fields = dict(reversed(re.findall(r"(?m)^\s+([a-z][a-z ]*) = ([^\n]+)", observed.stdout)))
            logs = case.root.path / "state/wake-daemon/logs"
            result = dict(seconds=round(time.monotonic() - begin, 2),
                          origin=origin, loaded=loaded, initial=initial,
                          events=[], runs=fields.get("runs"), state=fields.get("state"),
                          last=fields.get("last exit code"),
                          bytes={name: (logs / f"{case.coordinate.digest}.{name}.log").stat().st_size
                                 for name in ("stdout", "stderr")})
            if starts.exists():
                for line in starts.read_text().splitlines():
                    kind, when, *code = line.split()
                    result["events"].append([kind, round(float(when) - origin, 2), *map(int, code)])
            if runtime.exists():
                data = json.loads(runtime.read_text())
                result["runtime"] = [data["last_state"], data["last_reason_code"], data["cycle_index"]]
            result["status"] = call("status")
            if recovery:
                result.update(during=during, warning=warning, doctor=doctor())
                notice = case.root.path / "state/wake-daemon/notices" / f"{case.coordinate.digest}.json"
                result["notice"] = notice.exists()
            if scenario == "permanent" and candidate:
                # A missing binding record ends the process without unloading
                # the job. Restore the fixture, then start it WITHOUT a stop.
                binding = case.store.path(case.coordinate)
                saved = binding.rename(binding.with_suffix(".saved"))
                limit = time.monotonic() + 35
                while time.monotonic() < limit:
                    info = launchctl("print", target)
                    if (info.returncode == 0 and "last exit code = 0" in info.stdout
                            and json.loads(runtime.read_text())["last_state"] == "stopped"):
                        break
                    time.sleep(0.5)
                else:
                    raise AssertionError("no loaded clean retirement")
                saved.rename(binding)
                new = case.upgrade(b"#!/bin/sh\nprintf 'codex-cli 0.164.0\\n'\n")
                result["start"] = call("start")
                time.sleep(12)
                result["repaired"] = case.store.read(case.coordinate)["executable"] == str(new)
                result["after"] = call("status")
                result["stop"] = call("stop")
                result["stop_proven"] = absent()
        finally:
            unload()
        result["absent"] = absent()
        return result
    finally:
        case.doCleanups()


def run(head, nonce, older, base, number):
    assert sys.platform == "darwin" and head == git("rev-parse", "HEAD")
    assert not git("status", "--porcelain")
    assert all(re.fullmatch("[a-f0-9]{40}", value) for value in (head, older, base))
    scenarios = {"7": "temporary", "8": "permanent", "9": "workspace"}
    assert number in '123456789' and len(number) == 1
    scenario = scenarios.get(number, 'during' if int(number) % 2 else 'before')
    rows = []
    versions = (older, base, head) if number in scenarios else (older, base)
    for sha in versions:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            source = home / "source"
            if sha == older:
                git("init", "-q", str(source))
                git("-C", str(source), "fetch", "--quiet", "--depth=1",
                    "https://github.com/Land-o-Clusters/floati.git", sha)
                git("-C", str(source), "checkout", "-q", "--detach", sha)
            else:
                git("clone", "--quiet", "--shared", "--no-checkout", "--no-tags",
                    str(Path.cwd()), str(source))
                git("-C", str(source), "checkout", "-q", "--detach", sha)
            assert git("-C", str(source), "rev-parse", "HEAD") == sha
            env = {"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
            measured = subprocess.check_output(
                ["/usr/bin/python3", "-B", str(Path(__file__).resolve()), "fixture",
                 str(source), scenario, str(sha == head)], env=env, text=True, timeout=630)
            rows.append(dict(sha=sha, **json.loads(measured)))
    assert git("rev-parse", "HEAD") == head and not git("status", "--porcelain")
    print(json.dumps(dict(nonce=nonce, head=head, number=number, scenario=scenario, rows=rows), sort_keys=True))


if __name__ == "__main__":
    if sys.argv[1] == "fixture":
        print(json.dumps(measure(Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "True")))
    else:
        run(*sys.argv[1:])
