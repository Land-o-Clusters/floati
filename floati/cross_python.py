"""The Python that a person named for this install: `floati cross python`.

One file in the install's own private folder holds one absolute path. `scripts/floati` reads it before Python starts
and applies the same rules to it. It is never searched for in PATH and never run as shell text.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import secrets
import shlex
import stat
import subprocess
import sys
from typing import NamedTuple, Optional

from .copy import register
from .errors import ProtocolRefusal

FILE = "python"
_LIMIT = 1024
_SECONDS = 20
_OLDEST = (3, 9)
_ASK = ("import json,sys\n"
        "try:\n"
        " import ssl\n"
        " tls=bool(ssl.HAS_TLSv1_3 and ssl.OP_NO_TICKET)\n"
        "except ImportError: tls=False\n"
        "print(json.dumps([sys.version_info[0],sys.version_info[1],tls]))\n")

_VERB = "cross python; DRAFT-OPUS 2026-12-23"
REMEDY = register(
    "cross.tls.remedy", "Choose a Python that has TLS 1.3. Floati remembers it, also for SSH and the background listener. "
    "With uv:\nuv python install 3.13\n"
    '{launcher} cross python "$(uv python find --managed-python 3.13)"\n'
    "Then run the same command again.", "cross enable, pairing, sending and cross python; DRAFT-OPUS 2026-12-23")
_PRIORITY = "FLOATI_PYTHON is set here, and it goes first."
_VARIABLE = register("cross.python.variable", _PRIORITY + " To use the saved Python, run\n"
                     "unset FLOATI_PYTHON", _VERB)
_LOST = register("cross.python.lost", "The Python you chose for cross-machine is not there any more: {path}.", _VERB)
_SILENT = register("cross.python.silent", "The Python you chose for cross-machine did not start: {path}.", _VERB)
_UNSAFE = register("cross.python.unsafe", "Floati does not use the saved Python choice, because this file is not as Floati "
                   "wrote it: {path}.", _VERB)
_SAVED = register("cross.python.saved", "Floati uses this Python from the next command on: {path}.", _VERB)
_FORGOT = register("cross.python.forgotten", "Floati forgot the Python you chose. From the next command on it uses the "
                   "system's own.", _VERB)
_NOTHING = register("cross.python.nothing", "No Python was saved here. Nothing changed.", _VERB)
_FORGOT_OVERRIDE = register("cross.python.forgotten.override", "Floati forgot the Python you chose. " + _PRIORITY,
                            "cross python --forget; OPUS-RULED 2026-12-26")
_USES = register("cross.python.uses", "Cross-machine uses this Python: {path}.", _VERB)
_FROM = {
    "saved": register("cross.python.from.saved", "You chose it with cross python.", _VERB),
    "FLOATI_PYTHON": register("cross.python.from.variable", "FLOATI_PYTHON names it.", _VERB),
    "system": register("cross.python.from.system", "It is the system's own.", _VERB),
    "process": register("cross.python.from.process", "This command was started with it.", _VERB),
}
_WORKS = register("cross.python.works", "It has TLS 1.3, so cross-machine can run.", _VERB)
_RELATIVE = register("cross.python.relative", "Give the full path of a Python, starting with /.", _VERB)
_ABSENT = register("cross.python.absent", "There is no program at {path}.", _VERB)
_OPEN = register("cross.python.open", "Everybody can write to {place}, so anybody could replace this Python. Choose one "
                 "somewhere else.", _VERB)
_REPLACEABLE = register("cross.python.replaceable", "Another account on this computer could replace this Python: {place}. "
                        "Choose one that belongs to you or to the system.", _VERB)
_DEAD = register("cross.python.dead", "This program did not start as a Python: {path}.", _VERB)
_OLD = register("cross.python.old", "This is Python {version}. Floati needs 3.9 or newer.", _VERB)
_NO_TLS = register("cross.python.no_tls", "This Python does not have TLS 1.3: {path}.", _VERB)
_NOT_INSTALLED = register("cross.python.not_installed", "This copy of Floati is not an installed one, so it cannot keep a "
                          "choice.", _VERB)
_USE_INSTALLED = register("cross.python.use_installed", "Run the command with the launcher of your installed Floati: "
                          "DESTINATION/scripts/floati.", _VERB)
_PERSON = register("cross.python.person", "Only a person can choose the Python, in their own terminal.", _VERB)


class Choice(NamedTuple):
    path: Optional[str]
    problem: Optional[str]  # "unsafe", "lost" or None


def _install():
    return Path(__file__).resolve().parents[1]


def remedy():
    """The exact command for this copy, and the variable that would hide its result."""
    launcher = _install() / "scripts" / "floati"
    known = (_install() / ".floati-install").is_dir()
    text = REMEDY.format(launcher=shlex.quote(str(launcher)) if known else "floati")
    return f"{text}\n{_VARIABLE}" if os.environ.get("FLOATI_PYTHON") else text


def saved(install=None):
    """What the file says, under the launcher's rules, or None when there is no file."""
    folder = (_install() if install is None else install) / ".floati-install"
    file = folder / FILE
    try:
        info = file.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return Choice(None, "unsafe")
    try:
        around = folder.lstat()
        if (not stat.S_ISREG(info.st_mode) or not stat.S_ISDIR(around.st_mode) or info.st_nlink != 1
                or info.st_size > _LIMIT + 1 or any(row.st_uid != os.geteuid() or row.st_mode & 0o022 for row in (info, around))):
            return Choice(None, "unsafe")
        descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            if not os.path.samestat(info, os.fstat(descriptor)):
                return Choice(None, "unsafe")
            text = os.fsdecode(handle.read(_LIMIT + 2))
    except OSError:
        return Choice(None, "unsafe")
    path = text[:-1]
    if not text.endswith("\n") or not _one_path(path):
        return Choice(None, "unsafe")
    return Choice(path, None if os.path.isfile(path) and os.access(path, os.X_OK) else "lost")


def _one_path(path):
    return path.startswith("/") and path.isprintable() and len(os.fsencode(path)) <= _LIMIT


def _in_use():
    """The path the launcher started this process on, and where it came from. The launcher says both."""
    started, source = os.environ.get("FLOATI_LAUNCHER_INTERPRETER"), os.environ.get("FLOATI_LAUNCHER_SOURCE")
    known = {"declared": "FLOATI_PYTHON", "saved": "saved", "system": "system", "unusable": "system"}
    return (started, known[source]) if started and source in known else (sys.executable, "process")


def refusal():
    """Cross-machine never goes on with another Python than the one that was chosen. Ordinary commands do.

    Only the launcher's own word counts. A choice saved while this process runs is for the next command.
    """
    if os.environ.get("FLOATI_LAUNCHER_SOURCE") != "unusable":
        return None
    broken = saved()
    if broken is None:
        return None
    text = {"lost": _LOST, None: _SILENT, "unsafe": _UNSAFE}[broken.problem]
    path = _install() / ".floati-install" / FILE if broken.path is None else broken.path
    return ProtocolRefusal("cross_runtime_unsupported", text.format(path=path), remedy())


def _refuse(text, **values):
    return ProtocolRefusal("cross_python_unusable", text.format(**values), remedy())


def _trusted_groups():
    """The groups that may write on the way. Each member of them can become this user or root anyway.

    On a Mac wheel and admin: Homebrew's own folders are open to admin. staff is every account there. Elsewhere root's
    group and this user's own, from the account and not from this session, where newgrp can put any other.
    """
    if sys.platform == "darwin":
        return {0, 80}
    try:
        return {0, pwd.getpwuid(os.geteuid()).pw_gid}
    except KeyError:
        return {0}


def _replaceable(path):
    """Why somebody else could replace this Python, or None. Every step is looked at, each link's own included."""
    owners, groups = {0, os.geteuid()}, _trusted_groups()
    ahead, here, links = [part for part in path.split("/") if part], "/", 0
    while True:
        info = os.lstat(here)
        if info.st_uid not in owners:
            return _REPLACEABLE.format(place=here)
        if stat.S_ISLNK(info.st_mode):  # A link's own mode says nothing. Its folder decides who can change it.
            links += 1
            if links > 40:
                raise OSError("too many links")
            target = os.readlink(here)
            ahead = [part for part in target.split("/") if part] + ahead
            here = "/" if target.startswith("/") else os.path.dirname(here)
            continue
        if info.st_mode & stat.S_IWOTH:
            return _OPEN.format(place=here)
        if info.st_mode & stat.S_IWGRP and info.st_gid not in groups:
            return _REPLACEABLE.format(place=here)
        if not ahead:
            return None
        part = ahead.pop(0)
        here = here if part == "." else os.path.dirname(here) if part == ".." else os.path.join(here, part)


def _start_once(path):
    """The version and TLS 1.3, from that Python itself, or None when it does not start as one."""
    try:
        run = subprocess.run([path, "-I", "-S", "-B", "-c", _ASK], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env={}, cwd="/", timeout=_SECONDS, check=False)
        major, minor, tls = json.loads(run.stdout)
        return ((major, minor), tls is True) if run.returncode == 0 and type(major) is type(minor) is int else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def check(path):
    """Refuse a path that cross-machine could not use, each cause in its own words."""
    if not _one_path(path):
        raise _refuse(_RELATIVE)
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise _refuse(_ABSENT, path=path)
    try:
        why = _replaceable(path)
    except OSError:
        raise _refuse(_ABSENT, path=path) from None
    if why is not None:
        raise ProtocolRefusal("cross_python_unusable", why, remedy())
    found = _start_once(path)
    if found is None:
        raise _refuse(_DEAD, path=path)
    version, tls = found
    if version < _OLDEST:
        raise _refuse(_OLD, version="%d.%d" % version)
    if not tls:
        raise _refuse(_NO_TLS, path=path)


def _metadata():
    from .cross_optin import _installed_destination

    try:
        return _installed_destination() / ".floati-install"
    except ProtocolRefusal:
        raise ProtocolRefusal("cross_python_unusable", _NOT_INSTALLED, _USE_INSTALLED) from None


def _by_a_person():
    from .inbound_hold import _terminal
    from .seat_declaration import SEAT_MARKER

    here = Path.cwd().resolve()
    seat = any(os.path.lexists(folder / SEAT_MARKER) for folder in (here, *here.parents))
    try:
        os.close(_terminal())
    except ProtocolRefusal:
        seat = True
    if seat:
        raise ProtocolRefusal("cross_human_act_unavailable", _PERSON,
                              "Run this in your own terminal, outside every seat workspace.")


def _save(metadata, path):
    from .cross_installed import _create, _directory

    name = f".{FILE}.{secrets.token_hex(8)}"
    with _directory(metadata) as fd:
        try:
            _create(fd, name, os.fsencode(path) + b"\n")
            os.replace(name, FILE, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        except BaseException:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
            raise


def _forget(metadata):
    from .cross_installed import _directory

    with _directory(metadata) as fd:
        try:
            os.unlink(FILE, dir_fd=fd)  # The entry itself. A link's target stays.
        except FileNotFoundError:
            return False
        os.fsync(fd)
    return True


def _no_longer_holds():
    """The saved Python passed when it was chosen. An owner or a mode can change later, and only this command looks."""
    choice = saved()
    if choice is None or choice.problem is not None:
        return None
    try:
        return _replaceable(choice.path)
    except OSError:
        return None


def run_python(args):
    from .cross_lan_tls import TlsRuntime

    if args.forget or args.path is not None:
        metadata = _metadata()
        _by_a_person()
        if args.forget:
            gone = _forget(metadata)
            text = _FORGOT if gone else _NOTHING
            if os.environ.get("FLOATI_PYTHON"):
                text = _FORGOT_OVERRIDE if gone else f"{_NOTHING} {_PRIORITY}"
            return "ok", {"state": "forgotten" if gone else "nothing_saved", "copy": text}, 0
        check(args.path)
        _save(metadata, args.path)
        hidden = bool(os.environ.get("FLOATI_PYTHON"))
        text = _SAVED.format(path=args.path)
        return "ok", {"state": "saved", "python": args.path, "copy": f"{text}\n{_VARIABLE}" if hidden else text}, 0
    path, source = _in_use()
    evidence = {"state": "read", "python": path, "source": source, "copy": f"{_USES.format(path=path)} {_FROM[source]}"}
    try:
        TlsRuntime.current().require()
    except ProtocolRefusal as refused:
        return "degraded", {**evidence, "works": False, "copy": refused.detail, "remedy": refused.remedy}, 35
    evidence.update(works=True, copy=f"{evidence['copy']} {_WORKS}")
    why = _no_longer_holds()
    if why is None:
        return "ok", evidence, 0
    return "degraded", {**evidence, "copy": f"{evidence['copy']}\n{why}", "remedy": remedy()}, 35
