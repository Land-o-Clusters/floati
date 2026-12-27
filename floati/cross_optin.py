"""Local entry points for the attended cross-machine lifecycle."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shlex
import stat
import sys

from .copy import register
from .cross_attended import approved_completion, approved_start, verified_start
from .cross_authority import Capability
from .cross_coordinates import MAX_INTEGER, semantic
from .cross_installed import InstalledInventory, configured_root
from .cross_journal import BALLAST, BALLAST_INVENTORY, TRAFFIC_LOCK_WAIT, CrossJournal, TeardownProgress
from .cross_keystore import STORE_FOLDER, KeychainStore, ReadOutcome, SecretServiceStore, kept_marker
from .cross_stop import OFF, UNCONFIRMED, disable_advice, disable_argv, marker_gone, off_lines
from .errors import ProtocolRefusal
from .inbound_hold import _answer, _say, _seat_context, _terminal
from .root import FloatiRoot


_ENABLE = Capability("A", verb="enable")
_DISABLE = Capability("L", verb="disable")
_ITEMS = ("configuration", "ballast", "gate", "sentinel", "anchor")


_TERMINAL = "cross enable, disable and unpair on a terminal; OPUS-RULED 2026-12-23"
_ON = register("cross.terminal.enabled", "Cross-machine is on for this folder.", _TERMINAL)
_ON_LISTENING = register("cross.terminal.enabled.listening",
                         "Cross-machine is on for this folder, and it is listening on {address}.", _TERMINAL)
_ON_UNPROVEN = register("cross.terminal.enabled.unproven",
                        "Cross-machine is on for this folder, but the listener has not started.", _TERMINAL)
_ON_UNKNOWN = register("cross.terminal.enabled.unknown",
                       "Cross-machine is on for this folder. Floati could not tell whether the listener has started.",
                       "cross enable on a terminal, the service's process is not known; OPUS-RULED 2026-12-24")
_ON_PARTLY = register("cross.terminal.enabled.partly",
                      "Cross-machine is on for this folder. It is listening on {addresses}, but not on {missing}.",
                      _TERMINAL)
_PAIR_NEXT = register("cross.terminal.pair","To pair with another machine, run {command}.", _TERMINAL)
_NOT_DONE = register("cross.terminal.unfinished",
                     "Turning on cross-machine did not finish. To see the next step, run {command}.", _TERMINAL)
_UNWRITTEN = register("cross.terminal.unwritten", "Turning on cross-machine did not finish. Nothing was changed. "
                      "Run the same command again.", "cross enable on a terminal; OPUS-RULED 2026-12-23")
_STAYS_HERE = "cross disable on a terminal, what stays; OPUS-RULED 2026-12-23"
_STAYS = register("cross.terminal.disabled.stays",
                  "The pairing history stays in this folder, and one marker stays in your key store.", _STAYS_HERE)
_REMOVE_MARKER = register("cross.terminal.disabled.marker",
                          "Only if you never turn cross-machine on again here, remove the marker with this command:",
                          "cross disable on a terminal, the command follows on its own line; OPUS-RULED 2026-12-24")


def _other_sentences(evidence):
    """What an outcome without its own words here already says: detail, remedy and the stop lines."""
    said = [evidence[key] for key in ("detail", "remedy") if isinstance(evidence.get(key), str)]
    return [*said, *evidence.get("stop", []), *evidence.get("remove_by_hand", [])]


def _status_names_a_next_step(root):
    """Whether `cross status`, run now, prints a Floati command. A terminal sends a person there only then."""
    from argparse import Namespace
    from .cross_pair_installed import run_status
    from .errors import FloatiError

    try:
        shown = run_status(Namespace(root=root, repair=False))[1]
    except (FloatiError, OSError):
        return False
    return "floati cross " in "\n".join([shown.get("copy", ""), *shown.get("stop", [])])


def _enable_sentences(args, status, evidence):
    if evidence.get("state") == "preview":
        return _plan_text(evidence["plan"], preview=True).splitlines()
    refused = _store_sentences(args, evidence, _NOT_ON, _enable_words(args)) if status == "refused" else None
    if refused is not None:
        return refused
    said = _other_sentences(evidence)
    if evidence.get("state") == "pending" and not said:
        if _status_names_a_next_step(args.root):
            root = FloatiRoot.open_direct_home(args.root).path
            return [_NOT_DONE.format(command=shlex.join(["floati", "cross", "status", "--root", str(root)]))]
        # A `retry` names another command than the one typed, so the sentence would send a person the wrong way.
        if getattr(args, "nothing_written", False) and "retry" not in evidence:
            return [_UNWRITTEN]
    listener = evidence.get("listener")
    if evidence.get("state") != "enabled" or (listener is not None and not listener["loaded"]):
        return _other_sentences(evidence)
    if listener is None:
        first = _ON
    elif not args.listener_missing:
        first = _ON_LISTENING.format(address=", ".join(listener["listening"]))
    else:
        heard = listener["listening"]
        said = (_ON_PARTLY.format(addresses=", ".join(heard), missing=", ".join(args.listener_missing))
                if heard else _ON_UNPROVEN if args.listener_answered else _ON_UNKNOWN)
        return [said, shlex.join(["floati", "cross", "status", "--root", str(args.root)])]
    role = "join" if listener is None else "show"
    return [first, _PAIR_NEXT.format(command=f"floati cross pair {role} --help")]


def _disable_sentences(args, status, evidence):
    from .cross_stop import OFF

    if status != "ok" or evidence.get("state") != "complete":
        return _other_sentences(evidence)
    lines = [OFF] if evidence.get("copy") == OFF or "stop" not in evidence else list(evidence["stop"])
    lines = [*lines, *(ended["copy"] for ended in evidence.get("pairs_ended", []))]
    if "kept" in evidence and getattr(args, "marker_kept", False):  # Not once the person has removed it.
        lines += [_STAYS, _REMOVE_MARKER, shlex.join(evidence["kept"]["remove"])]
    return lines


def _unpair_sentences(args, status, evidence):
    copy = evidence.get("copy")
    return [copy] if isinstance(copy, str) else _other_sentences(evidence)


_SOURCE_ONLY = register(
    "cross.status.source_only", "Cross-machine needs a Floati that was installed from a source checkout. This one was not.",
    "cross status at a terminal; OPUS-RULED 2026-12-24")
_SOURCE_ONLY_NEXT = register(
    "cross.status.source_only.remedy", 'The README of Floati shows how, under "Install from a source checkout".',
    "cross status at a terminal; OPUS-RULED 2026-12-24")
_NO_STORE = register(
    "cross.status.no_store", "Floati could not use the key store of this machine, so it cannot tell whether cross-machine is on.",
    "cross status at a terminal; OPUS-RULED 2026-12-24")
_NO_STORE_NEXT = {
    "darwin": register(
        "cross.status.no_store.keychain", "Unlock your login keychain, then run: {command}",
        "cross status at a terminal; OPUS-RULED 2026-12-24"),
    "linux": register(
        "cross.status.no_store.secret_service",
        "Check that a Secret Service such as GNOME Keyring runs and is unlocked. Then run: {command}",
        "cross status at a terminal; OPUS-RULED 2026-12-24")}


def not_from_source():
    """Whether this Floati is a package or a checkout. Only one that `floati install` made holds cross-machine records."""
    from .errors import FloatiError
    from .installed_reader import installed_reader_identity

    try:
        return installed_reader_identity() is None
    except (FloatiError, OSError):
        return False


_NOT_ON = register(
    "cross.enable.no_store", "Floati could not use the key store of this machine, so nothing was turned on.",
    "cross enable at a terminal; DRAFT-OPUS 2026-12-24")


_LOCKED = register("cross.enable.locked", "The key store of this machine is locked.", "cross enable; OPUS-RULED 2026-12-24")
_LOCKED_NEXT = register(
    "cross.enable.locked.remedy", "Unlock it, then run this again: {command}", "cross enable; OPUS-RULED 2026-12-24")


def _enable_words(args):
    """This `enable` as it was typed, after `floati cross`."""
    return ["enable", *(["--resume"] if args.resume else []),
            *(word for address in args.listen or () for word in ("--listen", address))]


def _store_sentences(args, evidence, first, words):
    """Why the key store refused, and what to do about it. None for any other outcome, or when the refusal says it itself."""
    if (evidence.get("code") != "cross_key_store_unavailable" or isinstance(evidence.get("remedy"), str)
            or sys.platform not in _NO_STORE_NEXT):
        return None
    if not_from_source():
        return [_SOURCE_ONLY, _SOURCE_ONLY_NEXT]
    again = shlex.join(["floati", "cross", *words[:1], "--root", str(args.root), *words[1:]])
    return [first, _NO_STORE_NEXT[sys.platform].format(command=again)]


def _status_sentences(args, status, evidence):
    """A refusal in words. Every other outcome keeps its record."""
    if status != "refused":
        return []
    words = ["status", *(["--repair"] if args.repair else [])]
    return _store_sentences(args, evidence, _NO_STORE, words) or _other_sentences(evidence)


_NO_PLATFORM = "Cross-machine key storage is unavailable on this platform."


def register_cross(commands):
    from .cross_pair_adapter import register_attended
    from .cross_pair_installed import run_prune, run_status, run_unpair
    from .cross_python import run_python

    family = commands.add_parser("cross", floati_mcp_exposure="never")
    verbs = family.add_subparsers(dest="cross_verb", required=True)
    enable = verbs.add_parser("enable", floati_mcp_exposure="never")
    enable.add_argument("--root", required=True, metavar="ROOT")
    enable.add_argument("--listen", action="append", metavar="ADDRESS")
    mode = enable.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--resume", action="store_true")
    enable.set_defaults(handler=_naming_an_open_folder(_run_enable), person_view=_enable_sentences)
    disable = verbs.add_parser("disable", floati_mcp_exposure="never")
    disable.add_argument("--root", required=True, metavar="ROOT")
    disable.add_argument("--dry-run", action="store_true")
    disable.set_defaults(handler=_naming_an_open_folder(_run_disable), person_view=_disable_sentences)
    qualify = verbs.add_parser("qualify-ssh", floati_mcp_exposure="never")
    qualify.add_argument("--root", required=True, metavar="ROOT")
    qualify.set_defaults(handler=_run_qualify_ssh)
    python = verbs.add_parser("python", floati_mcp_exposure="never")
    choice = python.add_mutually_exclusive_group()
    choice.add_argument("path", nargs="?", metavar="PATH")
    choice.add_argument("--forget", action="store_true")
    python.set_defaults(handler=run_python)
    status = verbs.add_parser("status", floati_mcp_exposure="never")
    status.add_argument("--root", required=True, metavar="ROOT")
    status.add_argument("--repair", action="store_true")
    status.set_defaults(handler=_naming_an_open_folder(run_status), person_view=_status_sentences)
    unpair = verbs.add_parser("unpair", floati_mcp_exposure="never")
    unpair.add_argument("--root", required=True, metavar="ROOT")
    unpair.add_argument("--pair-id", required=True, metavar="PAIR_ID")
    unpair.add_argument("--idempotency-key", metavar="KEY")
    unpair.set_defaults(handler=run_unpair, person_view=_unpair_sentences)
    prune = verbs.add_parser("prune", floati_mcp_exposure="never")
    prune.add_argument("--root", required=True, metavar="ROOT")
    prune.add_argument("--pair-id", required=True, metavar="PAIR_ID")
    prune.add_argument("--archive", required=True, metavar="FILE")
    prune.add_argument("--withdraw", action="store_true")
    prune.set_defaults(handler=run_prune)
    endpoint =verbs.add_parser("endpoint", floati_mcp_exposure="never")
    endpoint.add_argument("--stdio", action="store_true", required=True)
    endpoint.set_defaults(direct_handler=_run_ssh_endpoint, endpoint_mode="stdio")
    listen = verbs.add_parser("listen", floati_mcp_exposure="never")
    listen.set_defaults(handler=_run_listen)
    pair = verbs.add_parser("pair", floati_mcp_exposure="never")
    pair_verbs = pair.add_subparsers(dest="pair_verb", required=True)
    relay = pair_verbs.add_parser("relay", floati_mcp_exposure="never")
    relay.set_defaults(direct_handler=_run_ssh_endpoint, endpoint_mode="relay")
    register_attended(pair_verbs)


_OPEN_FOLDER = register(
    "cross.folder.open.detail", "Other users can open this folder: {folder}. Floati needs it to be private.",
    "cross enable, disable and status; DRAFT-OPUS 2026-12-23")
_OPEN_FOLDER_REMEDY = register(
    "cross.folder.open.remedy", "If you own it, run {command}, then try again.",
    "cross enable, disable and status; DRAFT-OPUS 2026-12-23")
# What a folder that is not private ends in. The folder is named only behind one of these.
_FOLDER_CODES = frozenset({
    "cross_enable_inventory_unproved", "cross_closeout_unproved", "cross_publication_pending",
    "cross_trust_store_pending", "cross_trust_anchor_mismatch"})


def _open_folder(root):
    """The first of Floati's private folders that its own checks refuse for its mode alone, in words. Changes nothing."""
    folders = [(root.tenant_home / "cross", 0o022), (root.tenant_home / STORE_FOLDER, 0o077)]
    try:
        folders.append((_installed_destination() / ".floati-install", 0o022))
    except ProtocolRefusal:
        pass
    for folder, refused in folders:
        try:
            info = folder.lstat()
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & refused:
            command = shlex.join(["chmod", "700", str(folder)])
            return {"detail": _OPEN_FOLDER.format(folder=folder), "remedy": _OPEN_FOLDER_REMEDY.format(command=command)}
    return {}


def _naming_an_open_folder(handler):
    """Say which folder is not private where that is why `handler` could not go on. Every other cause stays as it is."""
    def run(args):
        try:
            status, evidence, code = handler(args)
        except ProtocolRefusal as refusal:
            named = (_open_folder(FloatiRoot.open_direct_home(args.root)) if refusal.code in _FOLDER_CODES
                     or getattr(refusal, "admission", None) == "provenance_disputed" else {})
            if not named:
                raise
            raise ProtocolRefusal(refusal.code, named["detail"], named["remedy"]) from refusal
        if status == "degraded" and evidence.get("code", "cross_publication_pending") in _FOLDER_CODES:
            evidence = dict(evidence, **_open_folder(FloatiRoot.open_direct_home(args.root)))
        return status, evidence, code
    return run


def _run_qualify_ssh(args):
    from .cross_ssh_producer import qualify_install, refuse

    root = FloatiRoot.open_direct_home(args.root)
    try:
        install = _installed_destination()
        configured, config = configured_root(install)
        if configured.tenant_home != root.tenant_home:
            refuse(root, "install_identity")
        descriptor = _terminal()
    except (ProtocolRefusal, OSError):
        refuse(root, "install_identity")

    def current():
        outside_seat(root)
        return os.tcgetpgrp(descriptor) == os.getpgrp() and _installed_destination() == install

    try:
        try:
            if not current():
                refuse(root, "install_identity")
        except (OSError, ProtocolRefusal):
            refuse(root, "install_identity")
        _, effects = open_backend(root, _plan(root)["store"])
        if effects.metadata != install / ".floati-install":
            refuse(root, "install_identity")
        return qualify_install(root, effects.metadata, config, current)
    finally:
        os.close(descriptor)


_REPAIR_SEAT_DETAIL = register(
    "cross.repair.seat.detail",
    "Floati could not confirm that you are outside a seat workspace. Repair did not start.",
    "cross status --repair refusal, DRAFT-OPUS 2026-12-22")
_REPAIR_SEAT_REMEDY = register(
    "cross.repair.seat.remedy",
    "Run the same repair command in your own terminal outside all seat workspaces. "
    "If Floati cannot read the workspace map, restore access to it first.",
    "cross status --repair refusal, DRAFT-OPUS 2026-12-22")


def outside_seat(root, *, repair=False):
    if _seat_context(root, Path.cwd().resolve()) is not None:
        if repair:
            raise ProtocolRefusal("cross_human_act_unavailable", _REPAIR_SEAT_DETAIL, _REPAIR_SEAT_REMEDY)
        raise ProtocolRefusal("cross_human_act_unavailable", "Run enable in your own terminal outside a seat workspace.")


# The screen of the design (ENABLE-PANEL, R12.S.1), with the records it leaves out and the prompt it always had.
_PLAN = "cross enable, the plan before its code; DRAFT-OPUS 2026-12-24"
_PLAN_TEXT = register("cross.enable.plan", """\
Turn on cross-machine for this Floati folder: {root}

Floati will create, on this machine only:
  its records                in the folder cross, inside that Floati folder
  a reserve file             keeps room to unpair or turn this off if the disk fills up
  a settings file            in this installation of Floati
  a counter file             keeps track of connection counters for future pairs
  a few {items}  record that cross-machine is on, and let Floati notice an older copy
""", _PLAN)
_PLAN_NEXT = register("cross.enable.plan.next", """\
Turning this on does not pair any machines. You pair them separately on both screens.

If setup is interrupted, check what was saved:
  {command}

Ctrl-C stops here. A typing mistake changes nothing.
""", _PLAN)
_PLAN_ITEMS = {"keychain": "keychain items      ", "secret-service": "Secret Service items"}


def _plan_text(plan, *, preview=False):
    """What a person reads before they type the code. `--preview` in a pipe gives the same plan as a record."""
    from .cross_listen import panel_lines

    root = plan["root"]
    shown = root if root.isprintable() else json.dumps(root)
    text = _PLAN_TEXT.format(root=shown, items=_PLAN_ITEMS[plan["store"]]) + "\n".join(panel_lines(plan)) + "\n"
    return text if preview else text + _PLAN_NEXT.format(command=shlex.join(["floati", "cross", "status", "--root", root]))


def confirm(start):
    try:
        descriptor = _terminal()
    except ProtocolRefusal:
        raise ProtocolRefusal("cross_human_act_unavailable", "Enable requires a controlling terminal.") from None
    try:
        code = secrets.token_hex(6)
        _say(descriptor, _plan_text(start["plan"]) + f"Type {code} to enable: ")
        return secrets.compare_digest(_answer(descriptor).encode("utf-8"), code.encode("ascii"))
    finally:
        os.close(descriptor)


def open_backend(root, kind, maintenance=False):
    adapter = {"keychain": KeychainStore, "secret-service": SecretServiceStore}.get(kind)
    if adapter is None:
        return _no_store_here()
    store = adapter.probe(root).qualified(maintenance=maintenance)
    return store, InstalledInventory(root, store, _installed_destination())


def repair_store(root):
    """The authorized maintenance caller. `disable` does the same through `_stopping_backend`.

    It runs for a person in their own terminal, admits the store with only
    its unsettled intents excused, and repairs each readable intent under the
    store's maintenance exclusion. A repair can still leave a slot UNKNOWN.
    The public surface that calls this belongs to the installed status command.
    """
    outside_seat(root, repair=True)
    adapter = {"keychain": KeychainStore, "secret-service": SecretServiceStore}.get(_plan(root)["store"])
    if adapter is None:
        return _no_store_here()
    return adapter.probe(root).qualified(maintenance=True).settle_leftovers()


def _installed_destination():
    from .installed_reader import installed_reader_identity
    identity = installed_reader_identity()
    if identity is None:
        raise ProtocolRefusal("cross_key_store_unavailable", _SOURCE_ONLY, _SOURCE_ONLY_NEXT)
    return Path(identity["install_root"])


def _no_store_here():
    raise ProtocolRefusal("cross_key_store_unavailable", _NO_PLATFORM)


def _installed_services():
    destination = _installed_destination()
    root, config = configured_root(destination)
    store, effects = open_backend(root, _plan(root)["store"])
    if effects.metadata != destination / ".floati-install":
        raise ProtocolRefusal("cross_endpoint_unproved", "The installed endpoint destination changed.")
    return _installed_peer(root, store, effects, config)


def _installed_peer(root, store, effects, config):
    """The installed traffic composition for an admitted store and its read-back configuration."""
    from .cross_peer import InstalledPeer, RefusingPairMaterial
    from .registry import Registry

    effects.launch_config = config
    return _compose_peer(root, store, effects)


def open_peer(root):
    """The installed peer services for one explicit root: a local ask or send to a peer.

    Only `open_backend` admits the store, so this refuses exactly where it does.
    """
    store, effects = open_backend(root, _plan(root)["store"])
    return _compose_peer(root, store, effects)


def _compose_peer(root, store, effects):
    from dataclasses import replace
    from .cross_pair_material import InstalledPairMaterial
    from .cross_peer import InstalledPeer
    from .cross_ssh_producer import dial_remedy
    from .cross_ssh_qualification import installed_ssh_runtime
    from .inbound_hold import settled_decision
    from .registry import Registry

    def open_journal(**providers):
        # The hold ledger proves a remote rejection's accounting (R6.5 lock order: journal, then hold).
        providers.setdefault("hold_source", lambda candidate: settled_decision(root, candidate))
        providers.setdefault("retirement_source", Registry(root).with_retirement)
        return _journal(root, store, effects, approve=lambda phase, body: False, **providers)[0]

    # Only an admitted store reaches the traffic composition. Its pair material
    # is the installed reader of what the attended ceremony produced.
    material = InstalledPairMaterial(root, store)
    ssh = replace(installed_ssh_runtime(effects.metadata), unqualified_detail=dial_remedy(root))
    peer = InstalledPeer(open_journal, effects, material, senders=lambda: Registry(root).active_node_ids(),
                         ssh_runtime=ssh)
    material.journal = peer.journal
    return peer


def _run_listen(args):
    """The installed LAN listener. It runs only from its unit (NET-LAN-1b) and only past the store gate."""
    from .cross_listen import run_listen

    return "ok", run_listen(handle_sigterm=True), 0


def _run_ssh_endpoint(args):
    from .cli import CONFIGURATION_REFUSED
    from .cross_endpoint import run_endpoint

    try:
        run_endpoint(args.endpoint_mode, _installed_services, 0, 1)
    except ProtocolRefusal as exc:
        # Stdout is the peer's binary protocol. Only a local typed reason goes to stderr.
        print(exc.code, file=sys.stderr)
        return CONFIGURATION_REFUSED
    return 0


def _plan(root, listen=()):
    """The attended plan. A listen plan names each approved bind and requests this platform's unit."""
    from .cross_listen import bind_spec

    if sys.platform not in {"darwin", "linux"}:
        _no_store_here()
    store = "keychain" if sys.platform == "darwin" else "secret-service"
    binds = sorted({bind_spec(address) for address in listen})
    unit = "none" if not binds else ("launchd" if store == "keychain" else "systemd-user")
    return {"listen": binds, "root": str(root.path), "store": store, "unit": unit}


def _preview(plan):
    from .cross_listen import panel_lines

    return {"state": "preview", "plan": plan, "items": list(_ITEMS), "unit_requested": plan["unit"] != "none",
            "panel": panel_lines(plan)}


def _latest_start(records):
    return next((semantic(row) for row in reversed(records) if row.get("phase") == "enable_started"), None)


def _phases(records, start):
    if start is None:
        return set()
    return {row.get("phase") for row in records if row.get("enable_id") == start["enable_id"]}


def _inventory(records, start):
    return [
        {key: row[key] for key in ("item", "phase", "token", "proof_sha256")}
        for row in records if row.get("kind") == "cross_inventory_item"
        and row.get("enable_id") == start["enable_id"]
    ] if start is not None else []


class _EnableInventory:
    def __init__(self, effects):
        self.effects = effects

    def expected(self, item, start):
        return self.effects.expected(item, start)

    def read(self, item, start):
        if item == "ballast":
            return self.journal.inspect_enable_ballast(start)
        return self.effects.read(item, start, self.expected(item, start))

    def create(self, item, start):
        if item == "ballast":
            self.journal.provision_enable_ballast(start)
        else:
            self.effects.create(item, start)


def _journal(root, store, effects, *, approve, **providers):
    inventory = _EnableInventory(effects)
    providers.setdefault("verify_endpoint", getattr(effects, "verify_endpoint", None))
    journal = CrossJournal.for_root(root, provenance=store, anchor_store=store.anchor, quota_store=store.quota,
                                    enable_inventory=inventory, enable_approval=approve, **providers)
    if isinstance(effects, InstalledInventory):
        effects.journal = journal
    inventory.journal = journal
    return journal, inventory


def _pending(code, **evidence):
    return "degraded", {"state": "pending", "code": code, **evidence}, 35


def _completed_enable(journal, inventory, start, view):
    completion = approved_completion(start)
    if view.pending or _latest_start(view.records) != start or "disable_started" in _phases(view.records, start):
        return None
    if not any(semantic(row) == completion for row in view.records):
        return None
    proofs = {row["item"]: row["proof_sha256"] for row in _inventory(view.records, start)
              if row["phase"] == "created" and row["token"] == start["token"]}
    if set(proofs) != {*_ITEMS, "unit"}:
        return None
    for item, proof in proofs.items():
        if item != "anchor" and inventory.read(item, start) != ("owned", proof):
            return None
    # Recheck the anchored position after measuring material. A stop, restore,
    # or unresolved independent write during observation invalidates the result.
    if journal.read_committed(require_settled=True) != view:
        return None
    return view


def _written(root, inventory, store):
    """What turning on writes: this folder's cross-machine files, the installation's records and the key store.

    Lock files and empty folders do not count. None where this cannot be read, so nothing is claimed then."""
    metadata = getattr(inventory, "metadata", None)
    if metadata is None:
        return None
    try:
        files = {}
        for folder in (root.tenant_home / "cross", root.tenant_home / STORE_FOLDER, metadata):
            for path in sorted(folder.rglob("*")):
                if path.suffix != ".lock" and path.is_file():
                    files[str(path)] = path.read_bytes()
        return files, store.read(root), [store.observe(slot) for slot in ("anchor", "sentinel", "quota-migration")]
    except (OSError, ProtocolRefusal):
        return None


def require_tls():
    """For enable, before the approval and any write, and for pairing: without TLS 1.3 no pair can ever be made."""
    from .cross_lan_tls import TlsRuntime

    TlsRuntime.current().require()


def _run_enable(args):
    root = FloatiRoot.open_direct_home(args.root)
    disk = CrossJournal.for_root(root)
    plan = _plan(root, args.listen or ())
    if args.preview:
        return "ok", _preview(plan), 0
    require_tls()
    outside_seat(root)
    from .cross_channel import require_channel_directory

    require_channel_directory(disk.directory)  # FLOATI-CROSS-SOCKET-PATH-1: refuse where the words are read

    observation = disk.inspect_disk()
    prior = _latest_start(observation.records)
    phases = _phases(observation.records, prior)
    store, inventory = open_backend(root, plan["store"])
    if store.observe("anchor").outcome is ReadOutcome.LOCKED:
        # Before the code: a start that a locked store then stops could be finished only with `disable`.
        verb, *rest = _enable_words(args)
        raise ProtocolRefusal("cross_key_store_unavailable", _LOCKED, _LOCKED_NEXT.format(
            command=shlex.join(["floati", "cross", verb, "--root", str(root.path), *rest])))

    def approve(phase, body):
        if body != start or CrossJournal.for_root(root).directory != disk.directory:
            return False
        if phase in {"start", "enable_started"}:
            return (
                not args.resume
                and (prior is not None or store.prove_unbound())
                and store.observe("anchor").outcome is ReadOutcome.CONFIRMED_ABSENT
            )
        return phase == "enable_complete"

    journal, enable_inventory = _journal(root, store, inventory, approve=approve)
    if args.resume:
        if prior is None or prior.get("schema_version") not in (1, 2) or prior.get("plan") != plan or "disable_started" in phases:
            raise ProtocolRefusal("cross_enable_approval_invalid", "Resume requires the original enable plan and a current continuation.")
        start = prior
    else:
        if "disable_started" in phases and "disable_complete" not in phases:
            return _pending("cross_closeout_unproved", step="disable", retry=disable_argv(root))
        if prior is not None and "disable_complete" not in phases:
            raise ProtocolRefusal("cross_enable_approval_invalid", "Resume the pending enable or disable it before starting another.")
        # A used root's folder shows its start, and a new root's shows none. Otherwise this is another copy.
        marker = store.read(root)
        guidance = _MISMATCH if marker == ("established" if prior is None else "never_established") else {}
        if prior is None and (marker != "never_established" or not store.prove_unbound()):
            args.nothing_written = True
            return _pending("cross_publication_pending", step="provenance", **guidance)
        if prior is not None and (journal.read_stopped().pending or prior.get("schema_version") not in (1, 2)):
            args.nothing_written = True
            return _pending("cross_publication_pending", step="provenance", **guidance)
        generation = 1 if prior is None else prior["enable_generation"] + 1
        if generation > MAX_INTEGER:
            raise ProtocolRefusal("cross_enable_generation_invalid", "The enable generation is exhausted.")
        if store.observe("anchor").outcome is not ReadOutcome.CONFIRMED_ABSENT:
            args.nothing_written = True
            return _pending("cross_trust_store_pending")
        start = approved_start(secrets.token_hex(16), generation, secrets.token_hex(16), plan, schema_version=2)
        if confirm(start) is not True:
            raise ProtocolRefusal("cross_human_act_unavailable", "Enable was declined.")
        outside_seat(root)

    before = _written(root, inventory, store)

    def stopped(code, **evidence):
        args.nothing_written = before is not None and _written(root, inventory, store) == before
        return _pending(code, **evidence)

    try:
        view = None
        if args.resume and "enable_complete" in phases:
            view = _completed_enable(journal, enable_inventory, start, journal.read_committed())
        if view is None:
            if not args.resume:
                journal.create(start["enable_id"], enable_generation=start["enable_generation"], attended=start)
            result = journal.append(_ENABLE, approved_completion(start))
            if result.status not in {"committed", "existing"}:
                return stopped(result.code or "cross_publication_pending", step="enable_complete")
            view = journal.read_committed(require_settled=True)
    except (OSError, ProtocolRefusal) as exc:
        if getattr(exc, "code", None) == "cross_closeout_unproved":
            return _pending(exc.code, step="disable", retry=disable_argv(root))
        return stopped(getattr(exc, "code", "cross_publication_pending"), step="enable")
    if _latest_start(view.records) != start or "disable_started" in _phases(view.records, start):
        return _pending("cross_enable_approval_invalid", step="enable")
    evidence = {"state": "enabled", "enable_id": start["enable_id"], "inventory": _inventory(view.records, start)}
    if start["plan"]["unit"] != "none":
        # The unit loads only after a complete enable (NET-LAN-1b-ii).
        from .cross_unit import start_listener

        started, args.listener_answered = start_listener(inventory, start)
        evidence.update(started)
        args.listener_missing = [address for address in start["plan"]["listen"]
                                 if address not in evidence["listener"]["listening"]]
        if not evidence["listener"]["loaded"]:
            return "degraded", evidence, 35
    return "ok", evidence, 0


# DRAFT-OPUS 2026-12-22
_MISMATCH_DETAIL = register(
    "cross.disable.mismatch.detail",
    "Floati cannot confirm that cross-machine is off. This folder's records do not match this machine's key store.",
    "cross disable result; DRAFT-OPUS 2026-12-22")
_MISMATCH_REMEDY = register(
    "cross.disable.mismatch.remedy",
    "If you restored an older copy, use the current copy of this folder on this machine before you try again. "
    "If you cannot identify the current copy, keep the folder and ask for help.",
    "cross disable result; DRAFT-OPUS 2026-12-22")
_MISMATCH = {"detail": _MISMATCH_DETAIL, "remedy": _MISMATCH_REMEDY}
_END_THERE = register(
    "cross.disable.other_machine",
    "On the other machine, run {command} to end the old pair there. ROOT is the Floati folder on that machine.",
    "cross disable result, for each pair it ended")


def _pairs_ended(records, start):
    """The pairs that this stop ended. The other machine still holds each one, and its name, until somebody ends it there."""
    ended = {row["pair_id"] for row in records if row["kind"] == "cross_pair_revoked" and row.get("cause") == "disable"
             and row.get("enable_id") == start["enable_id"]}
    from .cross_inbox import unfinished_of
    from .cross_pair_installed import NOT_FINISHED, NOT_FINISHED_SINGLE, counted

    result = []
    for row in records:
        if row["kind"] == "cross_pair_active" and row["pair_id"] in ended:
            command, left = f"floati cross unpair --root ROOT --pair-id {row['pair_id']}", unfinished_of(records, row["pair_id"])
            said = [_END_THERE.format(command=command)]
            if left:
                said.append(counted(NOT_FINISHED, NOT_FINISHED_SINGLE, left, label=row["label"]))
            result.append({"label": row["label"], "pair_id": row["pair_id"], "not_finished": left, "copy": " ".join(said)})
    return result


_DISCARDED = register(
    "cross.disable.discarded",
    "Turning on cross-machine use never finished, so Floati removed that attempt. You can turn it on again.",
    "cross disable result; DRAFT-OPUS 2026-12-23")
_KEPT_FILE = register(
    "cross.disable.kept_file",
    "Floati cannot tell whose this file is, so it keeps it: {file}. If nothing else uses it, move it to another "
    "folder and run the same command again.",
    "cross disable result; DRAFT-OPUS 2026-12-23")


def _by_hand(root, records, files=()):
    """The folders and files that keep a stop pending until a person looks at them, when there are any."""
    from .cross_pair_material import kept_folders

    kept = [*kept_folders(root.tenant_home / "cross", records), *(_KEPT_FILE.format(file=path) for path in files)]
    return {"remove_by_hand": kept} if kept else {}


def _disputed_files(journal, inventory, start, progress):
    if progress.disputed == "ballast":
        return [journal.directory / name for name in (BALLAST, BALLAST_INVENTORY) if (journal.directory / name).exists()]
    if progress.disputed in ("configuration", "gate"):
        return inventory.unattributed(progress.disputed, start)
    return getattr(inventory, "kept", [])


def _stopping_backend(root, kind):
    """The store for a stop, after it finished what a dead writer left there. The person need not know about repair."""
    store, inventory = open_backend(root, kind, True)
    try:
        store.settle_leftovers()
    except (OSError, ProtocolRefusal):
        pass  # A live writer or a damaged entry. Each slot still answers for itself below.
    return store, inventory


def _run_disable(args):
    root = FloatiRoot.open_direct_home(args.root)
    disk = CrossJournal.for_root(root)
    disk.lock_wait = TRAFFIC_LOCK_WAIT  # A busy listener must not make a stop refuse, from its first look on.
    view = disk.read_committed() if args.dry_run else disk.inspect_disk()
    start = _latest_start(view.records)
    if not args.dry_run:
        start = disk.visible_start() or start  # A kill can leave a newer start that is visible but not sealed.
    if args.dry_run:
        return "ok", {"state": "preview", "journal": view.state,
                      "inventory": _inventory(view.records, start)}, 0
    if start is None or "disable_complete" in _phases(view.records, start):
        # Nothing left to tear down: an orphan unit of this root is the only thing disable can remove.
        from .cross_unit import remove_orphan_unit

        orphan = remove_orphan_unit(root)
        if orphan is not None and not orphan["removed"]:
            return _pending("cross_closeout_unproved", step="orphan_unit", orphan_unit=orphan, retry=[
                "floati", "cross", "disable", "--root", str(root.path)])
        if orphan is not None:
            return "ok", {"state": "complete", "orphan_unit": orphan}, 0
    if start is None:
        if disk.directory.is_dir():
            store, inventory = _stopping_backend(root, _plan(root)["store"])
            try:
                cleared = _journal(root, store, inventory, approve=lambda phase, body: False)[0].discard_first_files(_DISABLE)
            except (OSError, ProtocolRefusal) as exc:
                code = getattr(exc, "code", None)
                return _pending(code or "cross_closeout_unproved", step="disable", stop=[UNCONFIRMED],
                                **(_MISMATCH if code == "cross_closeout_unproved" else {}))
            if cleared is None:  # The marker says this folder was used, and it shows no start.
                raise ProtocolRefusal("cross_closeout_unproved", _MISMATCH_DETAIL, _MISMATCH_REMEDY)
            return "ok", {"state": "complete", **({"stop": [_DISCARDED]} if cleared else {})}, 0
        raise ProtocolRefusal("cross_closeout_unproved", "Local history does not establish a scoped teardown.")
    if start.get("schema_version") not in (1, 2):
        raise ProtocolRefusal("cross_closeout_unproved", "Local history requires a qualified legacy teardown.")
    if verified_start(start)["plan"]["root"] != str(root.tenant_home):
        raise ProtocolRefusal("cross_closeout_attribution_unproved",
                              "The recorded enable belongs to a different root and key-store namespace.")
    store, inventory = _stopping_backend(root, start["plan"]["store"])
    journal, _ = _journal(root, store, inventory, approve=lambda phase, body: False)
    journal.lock_wait = TRAFFIC_LOCK_WAIT
    progress = TeardownProgress()
    try:
        result = journal.teardown_disable(_DISABLE, start, effects=inventory, progress=progress)
        # A retired anchor cannot make an admission read settled. The scoped
        # teardown verifies publication under exclusion before we read its receipt.
        view = journal.inspect_disk()
        observed = store.observe("anchor")
        anchor_absent = observed.outcome is ReadOutcome.CONFIRMED_ABSENT
    except (OSError, ProtocolRefusal) as exc:
        code = getattr(exc, "code", "cross_closeout_unproved")
        guidance = _MISMATCH if code == "cross_trust_anchor_mismatch" else {}
        return _pending(code, step="disable", stop=[UNCONFIRMED], **guidance,
                        journal="pending", independent_denial="unknown", physical_teardown="pending",
                        **_by_hand(root, view.records, store.foreign_entries()), **progress.evidence())
    phases = _phases(view.records, start)
    stop = _latest_start(view.records) == start and "disable_started" in phases
    off = result["state"] == "complete" and journal.read_off() is not None
    args.marker_kept = not marker_gone(store, root)
    advice = dict(disable_advice(root, view, start, result, progress, observed, off=off, marker=args.marker_kept),
                  **({"copy": OFF} if off else {}))
    if result["state"] == "complete" and anchor_absent and _latest_start(view.records) == start:
        receipt = next((row for row in reversed(view.records) if row["kind"] == "cross_teardown_receipt"
                        and row.get("enable_id") == start["enable_id"]
                        and row.get("enable_generation") == start["enable_generation"]
                        and row.get("outcome") == "complete"), None)
        if receipt is not None and "disable_complete" in phases:
            ended = _pairs_ended(view.records, start)
            if "enable_complete" not in phases:
                advice["stop"] = [_DISCARDED]
            elif off:
                advice.update(stop=off_lines(view.records, ended, marker=args.marker_kept), stop_detail=advice["stop"])
            return "ok", {"state": "complete", "enable_id": start["enable_id"], **advice,
                          "independent_denial": "confirmed", "physical_teardown": "complete",
                          "receipt": semantic(receipt), "kept": kept_marker(root, start["plan"]["store"]),
                          "pairs_ended": ended}, 0
    measured_absent = (progress.inventory or {}).get("anchor", {}).get("class") == "confirmed_absent"
    return _pending(result.get("code", "cross_closeout_record_pending"),
                    step=result.get("step", "inventory"), **advice,
                    limiting_resource=result.get("limiting_resource"),
                    journal="published" if stop else "pending",
                    independent_denial="confirmed" if stop and anchor_absent and measured_absent else "unknown",
                    physical_teardown="pending",
                    enable_id=start["enable_id"], through_seq=view.through_seq,
                    **_by_hand(root, view.records, [*_disputed_files(journal, inventory, start, progress),
                                                    *store.foreign_entries()]),
                    **progress.evidence())
