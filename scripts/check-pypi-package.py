#!/usr/bin/env python3
"""Build and exercise the distribution outside the checkout.

Run with build, twine and a venv-capable Python. Pass --uv to also measure
the README's tool install against the same wheel without an index.
"""
from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def run(*argv, cwd, env, capture=False, request=None):
    start = time.monotonic()
    result = subprocess.run(
        argv, cwd=cwd, env=env, check=False, text=True, capture_output=capture, input=request,
        timeout=120,
    )
    print(f"{Path(argv[0]).name} {' '.join(map(str, argv[1:3]))}: "
          f"exit {result.returncode}, {time.monotonic() - start:.3f}s", flush=True)
    if result.returncode and capture:
        print(result.stdout + result.stderr, file=sys.stderr)
    result.check_returncode()
    return result.stdout


def quickstart(launcher, cwd, env, expected_version):
    version = run(launcher, "--version", cwd=cwd, env=env, capture=True).strip()
    assert version == expected_version, (version, expected_version)
    print(f"Installed floati version: {version}", flush=True)

    help_page = run(launcher, "doctor", "--help", cwd=cwd, env=env, capture=True)
    assert "[--source SOURCE]" in help_page, help_page

    for flags in ((), ("--json",)):
        report = json.loads(run(launcher, "doctor", *flags, cwd=cwd, env=env, capture=True))
        assert report["status"] == "healthy", report
        evidence = report["evidence"]
        assert evidence["installed_distribution"]["version"] == expected_version, evidence
        findings = evidence["findings"]
        assert evidence["source"] is None and evidence["ref"] is None, evidence
        assert evidence["root"] is None, evidence
        assert any(row["code"] == "installed_entry_point" and row["severity"] == "ok"
                   for row in findings), findings
        assert {row["subject"] for row in findings
                if row["code"] == "not_applicable_without_source"} == {
                    "installer_shadow", "deploy_currency", "manifest_exact_set",
                }, findings
        assert any(row["code"] == "bus_root_unselected" for row in findings), findings
        assert any(row["code"] == "installed_home" and row["severity"] == "ok"
                   for row in findings), findings
        assert any(row["code"] == "codex_wait_hook_absent" for row in findings), findings

    check_handoff(launcher, cwd, env, packaged=True)


def check_configured_doctor(launcher, cwd, env, root):
    doctor = subprocess.run(
        (launcher, "doctor", "--root", str(root), "--json"), cwd=cwd, env=env,
        capture_output=True, text=True, timeout=20,
    )
    print(f"Doctor with configured root and untrusted hook: exit {doctor.returncode}", flush=True)
    evidence = json.loads(doctor.stdout)["evidence"]
    assert doctor.returncode == 35 and evidence["root"] == str(root), evidence
    assert any(row["code"] == "root_valid" for row in evidence["findings"]), evidence
    assert any(row["code"] == "codex_wait_hook_trust" and row["hook_armed"] is False
               for row in evidence["findings"]), evidence


def check_handoff(launcher, cwd, env, *, packaged):
    root = cwd / "demo"
    readme = re.sub(r"<!--.*?-->", "", (ROOT / "README.md").read_text(encoding="utf-8"), flags=re.S)
    section = readme.split("### Send work from Claude Code to Codex", 1)[1].split(
        "### Install from a source checkout", 1)[0]
    lines = [shlex.split(line)[1:] for block in re.findall(r"```sh\n([\s\S]*?)\n```", section)
             for line in block.replace("\\\n", " ").splitlines() if line.startswith("floati ")]
    setups = [args for args in lines if args[0] == "setup"]
    if setups and setups[-1] == ["setup", "--root", "$HOME/floati-demo", "--unwire"]:
        setups.pop()
    setup, confirm = setups
    if "--confirm" in setup or confirm.count("--confirm") != 1:
        raise ValueError("expected one setup preview followed by one confirmation")
    arm, = [args for args in lines if args[:2] == ["wake", "arm"]]
    inbox, = [args for args in lines if args[0] == "inbox"]
    substitutions = {"$ROOT": str(root), "$HOME/floati-demo": str(root)}

    def command(*args, directory=cwd):
        argv = [substitutions.get(arg, arg) for arg in args]
        assert argv.count("--root") == 1 and argv[argv.index("--root") + 1] == str(root), argv
        return json.loads(run(launcher, *argv, cwd=directory, env=env, capture=True))

    preview = command(*setup)["evidence"]
    assert preview["state"] == "preview" and not root.exists()
    substitutions["TOKEN"] = preview["confirmation"]
    installed = command(*confirm)["evidence"]
    assert installed["state"] == "installed"
    assert installed["hooks"]["codex"]
    if packaged:
        check_configured_doctor(launcher, cwd, env, root)
    workspace = Path(installed["workspace"])
    command("register", "--root", str(root), "claude", "--harness", "Claude")
    command("who", "--root", str(root))
    thread = str(uuid.uuid4())
    label = setup[setup.index("--session") + 1]
    assert thread != label
    env = dict(env, CODEX_THREAD_ID=thread)
    substitutions.update({"$PWD": str(workspace), "$CODEX_THREAD_ID": thread})
    armed = command(*arm, directory=workspace)["evidence"]
    assert armed["acting_session_id"] == thread, armed

    origin = cwd / "origin"
    origin.mkdir()
    (origin / "README.md").write_text("# Demo\n", encoding="utf-8")
    run("/usr/bin/git", "init", "-q", cwd=origin, env=env)
    run("/usr/bin/git", "add", "README.md", cwd=origin, env=env)
    run("/usr/bin/git", "-c", "user.name=Floati Demo", "-c",
        "user.email=demo@example.invalid", "commit", "-qm", "Add a demo README",
        cwd=origin, env=env)
    repository = cwd / "project"
    run("/usr/bin/git", "clone", "--quiet", "--no-local", origin, repository, cwd=cwd, env=env)
    sha = run("/usr/bin/git", "rev-parse", "HEAD", cwd=repository, env=env, capture=True).strip()

    def send(key):
        return command("send", "--root", str(root), "--from", "claude", "--to", "codex",
                       "--repo", "demo", "--sha", sha, "--repository", str(repository),
                       "--doc", "README.md", "--note", "Review the README.",
                       "--idempotency-key", key, directory=repository)["evidence"]["message"]

    sent = send("demo-handoff")
    hooks_path = Path(installed["hooks"]["codex"]["hooks_path"])
    stop = json.loads(hooks_path.read_text())["hooks"]["Stop"]
    hook, = [item["command"] for block in stop for item in block["hooks"]]
    payload = json.dumps({"session_id": thread, "cwd": str(workspace),
                          "hook_event_name": "Stop", "stop_hook_active": False})
    decision = json.loads(run(*shlex.split(hook), cwd=workspace, env=env,
                              capture=True, request=payload))
    assert decision["decision"] == "block" and sent["id"] in decision["reason"], decision
    before_drain = command("receipts", "codex", "--root", str(root))["evidence"]
    assert [row["item_ids"] for row in before_drain["deliveries"]] == [[sent["id"]]], before_drain
    assert before_drain["acks"] == [], before_drain

    command(*inbox, directory=workspace)
    history = command("receipts", "codex", "--root", str(root))["evidence"]
    for kind in ("deliveries", "acks"):
        assert any(sent["id"] in row["item_ids"] for row in history[kind]), history
    assert history["consumptions"] == [], history
    cli_ack, = history["acks"]
    assert cli_ack["acting_session_id"] == thread, cli_ack

    second = send("demo-mcp")
    assert second["id"] != sent["id"]
    # Verify the installed MCP definition starts its own server from its
    # declared absolute command, with the seat's working directory.
    config = (workspace / ".codex/config.toml").read_text().splitlines()
    mcp_path = json.loads(config[1].partition(" = ")[2])
    mcp_args = json.loads(config[2].partition(" = ")[2])
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "distribution-check", "version": "1"},
    }}
    messages = [request, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "inbox", "arguments": {}}}]
    stdout = run(mcp_path, *mcp_args, cwd=workspace, env=env, capture=True,
                 request="".join(json.dumps(msg) + "\n" for msg in messages))
    response, result = map(json.loads, stdout.splitlines())
    assert response["id"] == request["id"] and response["result"]["serverInfo"], response
    assert result["result"]["structuredContent"]["status"] == "ok", result
    history = command("receipts", "codex", "--root", str(root))["evidence"]
    mcp_ack, = [row for row in history["acks"] if row["item_ids"] == [second["id"]]]
    assert mcp_ack["acting_session_id"] == label, mcp_ack

    observed = {"floati wake arm": armed["acting_session_id"],
                "floati inbox": cli_ack["acting_session_id"],
                "MCP inbox": mcp_ack["acting_session_id"]}
    rows = re.findall(r"^\|([^|\n]+)\| *`([^`\n]+)` *\|", section, re.M)
    declared = [(step.replace("`", "").strip(), substitutions.get(value, value))
                for step, value in rows]
    assert sorted(declared) == sorted(observed.items()), {
        "README sessions": declared, "receipt sessions": observed}


def check_broken_entry_point(python, launcher, cwd, env):
    original = launcher.read_bytes()
    try:
        launcher.write_bytes(original + b"\n# Changed entry point\n")
        result = subprocess.run(
            (python, "-m", "floati", "doctor", "--json"),
            cwd=cwd, env=env, capture_output=True, text=True, timeout=20,
        )
        print(f"Doctor with changed wheel launcher: exit {result.returncode}", flush=True)
        evidence = json.loads(result.stdout)["evidence"]
        assert result.returncode == 35 and any(
            row["code"] == "installed_entry_point_invalid" and row["severity"] == "error"
            for row in evidence.get("findings", ())
        ), result.stdout + result.stderr
    finally:
        launcher.write_bytes(original)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uv", type=Path, help="absolute uv executable for the tool-install arm")
    parser.add_argument("--output-dir", type=Path, help="retain the checked artifacts in a new directory")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="floati-pypi-") as scratch:
        bank = Path(scratch).resolve()
        artifacts = args.output_dir.resolve() if args.output_dir else bank / "dist"
        artifacts.mkdir()
        home = bank / "home"
        home.mkdir()
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin",
               "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(bank),
               "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
        # The build inputs are resolved independently of the installed CLI.
        build_env = env
        installer = ()
        if args.uv:
            build_env = dict(env, PATH=f"{args.uv.parent}:/usr/bin:/bin")
            installer = ("--installer", "uv")
        run(sys.executable, "-m", "build", *installer, "--outdir", str(artifacts),
            cwd=ROOT, env=build_env)
        wheel, = artifacts.glob("*.whl")
        sdist, = artifacts.glob("*.tar.gz")
        distribution, = distributions(path=[str(wheel)])
        expected_version = distribution.version
        run(sys.executable, "-m", "twine", "check", "--strict", str(wheel), str(sdist),
            cwd=bank, env=env)
        manifest = json.loads((ROOT / "bundle-manifest.v0.json").read_text())
        with ZipFile(wheel) as artifact:
            assert "floati/__init__.py" in artifact.namelist(), artifact.namelist()[:12]
            for item in manifest["files"]:
                payload = artifact.read("floati/_runtime/" + item["path"])
                assert hashlib.sha256(payload).hexdigest() == item["sha256"], item["path"]
        for artifact in (wheel, sdist):
            print(f"{artifact.name} sha256={hashlib.sha256(artifact.read_bytes()).hexdigest()}")
        python = bank / "venv/bin/python"
        if args.uv:
            run(sys.executable, "-m", "venv", "--without-pip", str(bank / "venv"), cwd=bank, env=env)
            run(args.uv, "pip", "install", "--offline", "--no-index", "--no-deps",
                "--python", python, wheel, cwd=bank, env=env)
        else:
            run(sys.executable, "-m", "venv", str(bank / "venv"), cwd=bank, env=env)
            run(python, "-m", "pip", "install", "--no-index", "--no-deps", wheel, cwd=bank, env=env)
        launcher = bank / "venv/bin/floati"
        check_broken_entry_point(python, launcher, bank, env)
        quickstart(launcher, bank, env, expected_version)
        if args.uv:
            user = bank / "tool-home"
            user.mkdir()
            bin_dir = user / ".local/bin"
            tool_env = dict(env, HOME=str(user), UV_TOOL_BIN_DIR=str(bin_dir),
                            PATH=f"{bin_dir}:/usr/bin:/bin", UV_PYTHON_DOWNLOADS="never",
                            UV_OFFLINE="1", UV_NO_INDEX="1", UV_FIND_LINKS=str(artifacts),
                            UV_PYTHON=sys.executable)
            run(args.uv, "tool", "install", "floati", cwd=user, env=tool_env)
            assert (bin_dir / "floati").is_file()
            quickstart("floati", user, tool_env, expected_version)


if __name__ == "__main__":
    main()
