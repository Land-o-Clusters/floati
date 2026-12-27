"""What `floati setup` says to a person at a terminal. A pipe gets the record instead."""
from __future__ import annotations

import shlex

from .copy import register

_SURFACE = "floati setup on a terminal; DRAFT-OPUS 2026-12-23"


def _say(key, text):
    return register("setup.screen." + key, text, _SURFACE)


_HARNESS = {"claude": "Claude Code", "codex": "Codex", "cursor": "Cursor", "zcode": "zcode"}
_WRITES = _say("writes", "Floati will write {count} files. It has written nothing yet.")
_FOLDER = _say("folder", "{count} in {folder}{what}")
_FLEET = _say("folder.fleet", " (the new fleet)")
_WAITER = _say("folder.waiter", " (the program that the hook runs)")
_SKILL = _say("folder.skill", " (a skill for {harness})")
_HOOK = _say("hook", "{harness} will run this command when a turn ends:")
_HOOKS = _say("hooks", "{harness} will run these commands when a turn ends:")
_HOOK_NEW = _say("hook.new", "The hook goes into a new file, {path}.")
_HOOK_ADDED = _say("hook.added", "The hook is added to {path}. What is already in that file stays.")
_NO_HOOK = _say("hook.none", "This installs no hook, so new messages do not wake {harness}.")
_UNTOUCHED = _say("untouched", "Everything else stays as it is: your projects, your other hooks and your "
                  "{harness} settings. Nothing is started.")
_CONFIRM = _say("confirm", "To go ahead, run:")
_DONE = _say("done", "Done. The new fleet is in {root}.")
_OPEN = _say("open", "Next, open {harness} in {workspace}.")
_TRUST = _say("trust", "In Codex, open Settings, then Hooks, and trust the Floati Stop hook. "
              "Then relaunch Codex. It does not run the hook before that.")
_UNDO = _say("undo", "To take the hook out again, run:")
_UNWIRED = _say("unwired", "Removed what setup added to Codex. The fleet and its messages stay in {root}.")
_OLDER = _say("older", "This demo is from before Floati 0.2.4. Floati can only prove that this Codex hook belongs to it:")
_NO_RECORD = _say("older.missing", "This demo has no setup record. Floati can only prove that this Codex hook belongs to it:")
_ONLY_HOOK = _say("older.only", "Going ahead takes that hook out of {path} and changes nothing else.")
_TAKEN = _say("older.taken", "The hook of this demo is gone from {path}. The rest of that file is unchanged.")
_KEPT = _say("older.kept", "These stay, because another Floati fleet on this account may use them:")
_KEPT_COMMAND = _say("older.kept.command", "If you have no other fleet here, you can remove them:")
_REMOVED = _say("removed", "Removed the setup in {root}.")


def _command(*words):
    return ["", "  " + shlex.join(["floati", "setup", *map(str, words)])]


def _what(folder, root, harness):
    if str(folder) == root:
        return _FLEET
    if folder.name == "waiter":
        return _WAITER
    return _SKILL.format(harness=harness) if folder.parent.name == "skills" else ""


def _preview(args, evidence):
    shown = args.shown
    harness = _HARNESS[evidence["seat"]]
    width = max(len(str(count)) for _folder, count in shown["folders"])
    lines = [_WRITES.format(count=len(evidence["files"])), ""]
    for folder, count in shown["folders"]:
        lines.append("  " + _FOLDER.format(count=str(count).rjust(width), folder=folder,
                                           what=_what(folder, evidence["root"], harness)))
    for path, existed, commands in shown["hooks"]:
        lines += ["", (_HOOK if len(commands) == 1 else _HOOKS).format(harness=harness), ""]
        lines += ["  " + command for command in commands]
        lines += ["", (_HOOK_ADDED if existed else _HOOK_NEW).format(path=path)]
    if not shown["hooks"]:
        lines += ["", _NO_HOOK.format(harness=harness)]
    words = ["--root", evidence["root"], "--seat", evidence["seat"], "--session", args.session]
    if evidence["executable"] is not None:
        words += ["--executable", evidence["executable"]]
    if args.hook is not None:
        words += ["--hook", args.hook]
    return [*lines, "", _UNTOUCHED.format(harness=harness), "", _CONFIRM,
            *_command(*words, "--confirm", evidence["confirmation"])]


def _installed(args, evidence):
    harness = _HARNESS[evidence["seat"]]
    lines = [_DONE.format(root=evidence["root"]), "", _OPEN.format(harness=harness, workspace=evidence["workspace"])]
    if args.hook == "codex":
        lines += [_TRUST, "", _UNDO, *_command("--root", evidence["root"], "--unwire")]
    return lines


def _older(evidence):
    kept = [*("", _KEPT, ""), *("  " + path for path in evidence["kept"])] if evidence["kept"] else []
    if evidence["state"] == "preview":
        lines = [_NO_RECORD if evidence["reason"] == "setup_record_missing" else _OLDER, ""]
        lines += ["  " + hook["command"] for entry in evidence["hook_entries"] for hook in entry["hooks"]]
        return [*lines, "", _ONLY_HOOK.format(path=evidence["hooks_path"]), *kept, "", _CONFIRM,
                *_command("--root", evidence["root"], "--unwire", "--confirm", evidence["confirmation"])]
    lines = [_TAKEN.format(path=evidence["hooks_path"]), *kept]
    if evidence["kept"]:
        lines += ["", _KEPT_COMMAND, "", "  " + shlex.join(["rm", "-r", *evidence["kept"]])]
    return lines


def setup_screen(args, status, evidence):
    """The lines for one outcome. An empty list leaves the record on the screen."""
    if status != "ok":
        return [evidence[key] for key in ("detail", "remedy") if isinstance(evidence.get(key), str)]
    state = evidence["state"]
    if "kept" in evidence:
        return _older(evidence)
    if state == "preview":
        return _preview(args, evidence)
    if state == "installed":
        return _installed(args, evidence)
    return [{"unwired": _UNWIRED, "removed": _REMOVED}[state].format(root=evidence["root"])]
