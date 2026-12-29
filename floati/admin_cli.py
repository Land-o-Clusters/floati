"""Reconciled registrations for the WS-B and WS-D admin surfaces."""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Tuple

from .admin_registry import RegistryAdminBackend
from .copy import TUI_DOOR_COPY
from .foreign_bus_survey import ForeignBusSurvey
from .ids import uuid7_hex
from .multi_bus_chart import MultiBusHarborChart, render_multi_bus_chart
from .multi_bus_chart import DeclaredRoots
from .node_explain import NodeExplainProjection
from .node_projections import (
    ManagedVerbShape,
    NodeBootProjection,
    NodeTeardownProjection,
)
from .node_wizard import NodeWizard
from .provider_switch import ProviderSwitchWizard
from .role_assignment import RoleStepWizard
from .role_templates import RoleTemplate
from .root import FloatiRoot, resolve_command_root
from .workspace_layout import register_node, retire_node
from .state_receipts import record_state_flush


HandlerResult = Tuple[str, Dict[str, Any], int]
OK = 0
DEGRADED = 35
_NODE_ADD_PLAN_REMEDY = (
    "pass --root ROOT --plan FILE with an absolute JSON object "
    "{node, harness, lifetime, lease_minutes when temporary, "
    "and optional survey and adopt booleans}"
)
_NODE_ADD_FULLY_FLAGGED_REMEDY = TUI_DOOR_COPY[
    "tui.door.node_add_fully_flagged_remedy"
]
_NODE_PROJECTION_ARGUMENTS = (
    "root", "node", "declared_roots", "managed_executable", "profile",
)


def _root(path: str | None) -> FloatiRoot:
    return resolve_command_root(path, create=False)


def _templates(root: FloatiRoot) -> Dict[str, RoleTemplate]:
    from .role_library import RoleTemplateLibrary

    return RoleTemplateLibrary(root).templates()


def _previewed(result: Mapping[str, Any], preview: io.StringIO) -> Dict[str, Any]:
    evidence = dict(result)
    rows = []
    prefix = "ledger preview: "
    for line in preview.getvalue().splitlines():
        if line.startswith(prefix):
            rows.append(json.loads(line[len(prefix) :]))
    evidence["preview_rows"] = rows
    return evidence


def _reject_duplicate_plan_keys(pairs: Iterable[Tuple[str, Any]]) -> Dict[str, Any]:
    from .errors import ProtocolRefusal

    payload: Dict[str, Any] = {}
    for key, value in pairs:
        if key in payload:
            raise ProtocolRefusal(
                "node_add_plan_invalid",
                "plan must not repeat keys",
                _NODE_ADD_PLAN_REMEDY,
            )
        payload[key] = value
    return payload


def _load_node_add_plan(path: str) -> Dict[str, Any]:
    from .errors import ProtocolRefusal

    candidate = Path(path)
    if not candidate.is_absolute():
        raise ProtocolRefusal(
            "node_add_plan_path_not_absolute",
            "plan path must be absolute",
            _NODE_ADD_PLAN_REMEDY,
        )
    try:
        if candidate.is_symlink() or not candidate.is_file():
            raise ProtocolRefusal(
                "node_add_plan_path_invalid",
                "plan path must be a regular file",
                _NODE_ADD_PLAN_REMEDY,
            )
        raw = json.loads(
            candidate.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_plan_keys,
        )
    except ProtocolRefusal:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProtocolRefusal(
            "node_add_plan_invalid",
            "plan must be one readable JSON object",
            _NODE_ADD_PLAN_REMEDY,
        ) from exc
    if not isinstance(raw, dict):
        raise ProtocolRefusal(
            "node_add_plan_invalid",
            "plan must be one JSON object",
            _NODE_ADD_PLAN_REMEDY,
        )
    return raw


def _node_add_from_plan(args: argparse.Namespace) -> HandlerResult:
    from .errors import ProtocolRefusal

    identity_flags = (args.node, args.harness, args.lifetime, args.lease_minutes)
    tide_flags = (
        args.tide_metric,
        args.tide_threshold,
        args.tide_action,
        args.tide_idempotency_key,
    )
    if any(value is not None for value in identity_flags + tide_flags):
        raise ProtocolRefusal(
            "arguments_invalid",
            "node add --plan cannot be combined with identity or tide flags",
            _NODE_ADD_PLAN_REMEDY,
        )
    if args.root is None:
        raise ProtocolRefusal(
            "arguments_invalid",
            "node add --plan requires --root",
            _NODE_ADD_PLAN_REMEDY,
        )
    root = _root(args.root)
    preview = io.StringIO()
    wizard = NodeWizard(
        root,
        RegistryAdminBackend(root, repository=Path.cwd()),
        id_factory=uuid7_hex,
    )
    result = wizard.add_from_plan(_load_node_add_plan(args.plan), preview)
    return "ok", _previewed(result, preview), OK


def _register_node(args: argparse.Namespace) -> HandlerResult:
    evidence = register_node(
        _root(args.root),
        args.node,
        args.harness,
        create_workspace=args.create_workspace,
    )
    return "ok", dict(evidence["registry"], workspace=evidence["workspace"]), OK


def _retire_node(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    evidence = retire_node(root, args.node)
    # F2-RETIRED-HOME-DISARM-1: retiring disarms every hook config the
    # node's recorded old homes still hold for this root, with a receipt.
    from .retired_home_disarm import disarm_retired_homes

    disarm_retired_homes(
        root, args.node, new_home=None,
        idempotency_key="retire-" + args.node,
    )
    return "ok", dict(evidence["registry"], workspace=evidence["workspace"]), OK


def _node_add(args: argparse.Namespace) -> HandlerResult:
    plan = getattr(args, "plan", None)
    required_values = (args.root, args.node, args.harness, args.lifetime)
    option_values = (
        args.lease_minutes,
        args.tide_metric,
        args.tide_threshold,
        args.tide_action,
        args.tide_idempotency_key,
    )
    if plan is not None:
        return _node_add_from_plan(args)
    interactive = not any(value is not None for value in required_values + option_values)
    if not interactive and not all(value is not None for value in required_values):
        from .errors import ProtocolRefusal

        raise ProtocolRefusal(
            "arguments_invalid",
            TUI_DOOR_COPY["tui.door.node_add_shape_invalid"],
            _NODE_ADD_FULLY_FLAGGED_REMEDY,
        )
    if interactive:
        from .tui_doors import DoorTerminalIOError, require_door_terminal

        try:
            require_door_terminal(
                sys.stdin,
                sys.stderr,
                remedy=_NODE_ADD_FULLY_FLAGGED_REMEDY,
            )
        except DoorTerminalIOError as exc:
            from .errors import ProtocolRefusal

            raise ProtocolRefusal(
                "door_terminal_io_failed",
                TUI_DOOR_COPY["tui.door.terminal_io_failed"],
                _NODE_ADD_FULLY_FLAGGED_REMEDY,
            ) from exc
    root = _root(args.root)
    tide_values = (args.tide_metric, args.tide_threshold, args.tide_action)
    if any(value is not None for value in tide_values) and not all(
        value is not None for value in tide_values
    ):
        from .errors import ProtocolRefusal

        raise ProtocolRefusal(
            "arguments_invalid",
            TUI_DOOR_COPY["tui.door.tide_fields_incomplete"],
        )
    if all(value is not None for value in tide_values):
        from .tide_catalog import policy_metric_for
        from .tide_policy import normalize_threshold

        normalize_threshold(
            args.tide_threshold,
            policy_metric_for(args.harness, args.tide_metric),
        )
    preview = io.StringIO()
    wizard = NodeWizard(
        root,
        RegistryAdminBackend(root, repository=Path.cwd()),
        id_factory=uuid7_hex,
    )
    if interactive:
        from .tui_doors import DoorTerminalIOError, run_node_add_door

        try:
            result = run_node_add_door(
                wizard,
                output=preview,
                input_stream=sys.stdin,
                terminal_output=sys.stderr,
            )
        except DoorTerminalIOError as exc:
            from .errors import ProtocolRefusal

            raise ProtocolRefusal(
                "door_terminal_io_failed",
                TUI_DOOR_COPY["tui.door.terminal_io_failed"],
                _NODE_ADD_FULLY_FLAGGED_REMEDY,
            ) from exc
        return "ok", _previewed(result, preview), OK
    values = [args.node, args.harness, args.lifetime]
    if args.lease_minutes is not None:
        values.append(str(args.lease_minutes))
    result = wizard.add_from_keys(values, preview)
    if all(value is not None for value in tide_values):
        from .tide_policy import TidePolicyLedger

        result["tide_policy"] = TidePolicyLedger(root).set(
            args.node,
            args.tide_metric,
            args.tide_threshold,
            args.tide_action,
            idempotency_key=args.tide_idempotency_key
            or "node-add-tide-" + uuid7_hex(),
        )
    return "ok", _previewed(result, preview), OK


def _node_retire(args: argparse.Namespace) -> HandlerResult:
    if args.instance is not None:
        from .lane_scaling import LaneScalingService, load_role_profiles

        profiles = load_role_profiles(Path(__file__).parents[1] / "roles" / "profiles")
        result = LaneScalingService(_root(args.root), profiles).retire(
            actor=args.actor,
            instance=args.instance,
            drain=args.drain,
        )
        return "ok", result, OK
    if args.drain:
        from .errors import ProtocolRefusal

        raise ProtocolRefusal(
            "arguments_invalid", "--drain composes only with --instance"
        )
    root = _root(args.root)
    preview = io.StringIO()
    result = NodeWizard(
        root, RegistryAdminBackend(root), id_factory=uuid7_hex
    ).retire_from_keys([args.node], preview)
    # F2-RETIRED-HOME-DISARM-1: retiring disarms every hook config the
    # node's recorded old homes still hold for this root, with a receipt.
    from .retired_home_disarm import disarm_retired_homes

    disarm_retired_homes(
        root, args.node, new_home=None, idempotency_key="node-retire-" + args.node
    )
    return "ok", _previewed(result, preview), OK


def _node_drain(args: argparse.Namespace) -> HandlerResult:
    from .events import EventLog

    result = EventLog(_root(args.root)).empty_inbox(
        args.node, acting_session_id=args.session
    )
    return "ok", result, OK


def _node_questions(args: argparse.Namespace) -> HandlerResult:
    from .ask_wait import has_active_wait
    from .bus_epoch import epoch_guard, without_epoch_turnstile_creation
    from .colleague_frame import framed_messages
    from .events import EventLog
    from .registry import Registry
    from .seat_declaration import require_declared_coordinate

    root = _root(args.root)
    identity = require_declared_coordinate(Path.cwd(), args.recipient, root)
    # Exclude native writers and other probes without creating lock files.
    with without_epoch_turnstile_creation(), epoch_guard(root, exclusive=True):
        recipient = Registry(root).resolve_node_id(args.recipient)
        records, _ = EventLog(root).compatible_event_records(snapshot=True)
        pending = {}
        expired = set()
        for row in records:
            if row["kind"] == "ask_question" and row["recipient"] == recipient:
                pending[row["id"]] = {
                    key: row[key] for key in ("id", "sender", "recipient", "repo", "sha", "doc", "note")
                }
            elif row["kind"] in {"ask_answer", "ask_decline"}:
                pending.pop(row["reply_to"], None)
            elif row["kind"] == "ask_timeout" and row["reply_to"] in pending:
                expired.add(row["reply_to"])
        visible = [question for key, question in pending.items()
                   if key not in expired or has_active_wait(root, key)]
    from .cross_inbox import listed_from_other_machines, remote_questions

    # NET-CROSS-1e-iii: questions from another machine are listed as data, without their note.
    local = framed_messages(visible)
    remote, pending = listed_from_other_machines(remote_questions, root, recipient, local=bool(local))
    evidence = {**identity, "questions": local + remote}
    if pending:
        evidence["remote_pending"] = pending
        if not local:  # An empty list would say nobody asked.
            return "degraded", evidence, DEGRADED
    return "ok", evidence, OK


def _node_spawn(args: argparse.Namespace) -> HandlerResult:
    from .lane_scaling import LaneScalingService, load_role_profiles

    profiles = load_role_profiles(Path(__file__).parents[1] / "roles" / "profiles")
    result = LaneScalingService(_root(args.root), profiles).spawn(
        actor=args.actor,
        profile_name=args.lane_profile,
        ordinal=args.ordinal,
    )
    return "ok", result, OK


def _node_person(args: argparse.Namespace) -> HandlerResult:
    from .persons import Persons

    record = Persons(_root(args.root)).record(
        args.node, args.person if args.person_command == "set" else None,
    )
    return "ok", record, OK


def _node_switch(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    preview = io.StringIO()
    result = ProviderSwitchWizard(
        root, RegistryAdminBackend(root), id_factory=uuid7_hex
    ).switch_from_keys([args.node, args.harness, args.model], preview)
    return "ok", _previewed(result, preview), OK


def _answer_values(template: RoleTemplate, raw_answers: Iterable[str]) -> list[str]:
    supplied: Dict[str, str] = {}
    for raw in raw_answers:
        key, separator, value = raw.partition("=")
        if not separator or not key or key in supplied:
            from .errors import ProtocolRefusal

            raise ProtocolRefusal(
                "role_answer_invalid", "role answers must be unique key=value pairs"
            )
        supplied[key] = value
    expected = {question.key for question in template.questions}
    if set(supplied) != expected:
        from .errors import ProtocolRefusal

        raise ProtocolRefusal(
            "role_answer_invalid", "role answers must exactly match the template questions"
        )
    return [supplied[question.key] for question in template.questions]


def _node_role(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    templates = _templates(root)
    wizard = RoleStepWizard(root, RegistryAdminBackend(root), templates, id_factory=uuid7_hex)
    if args.template is None:
        if args.answers:
            from .errors import ProtocolRefusal
            raise ProtocolRefusal("role_answer_invalid", "--answer requires an explicit --template",
                remedy="omit --answer for the role interview, or supply --template with all its answers")
        wizard.backend.active_node(args.node)
        sys.stderr.write("Available role templates: " + ", ".join(sorted(templates)) + "\n")
        result = wizard.assign_plain(sys.stdin, sys.stderr, node_id=args.node,
            expected_predecessor=args.expected_predecessor)
        return "ok", result, OK
    template = templates.get(args.template)
    if template is None:
        from .errors import ProtocolRefusal

        raise ProtocolRefusal("role_template_unknown", "selected role template is not in this root library",
            remedy="pass --template a role that role list shows for this --root")
    preview = io.StringIO()
    values = [args.node, args.template, *_answer_values(template, args.answers)]
    result = wizard.assign_from_keys(
        values, preview, expected_predecessor=args.expected_predecessor
    )
    return "ok", _previewed(result, preview), OK


def _node_role_clear(args: argparse.Namespace) -> HandlerResult:
    from .fleet_design import clear_node_role

    return "ok", clear_node_role(_root(args.root), args.node, args.idempotency_key), OK


def _role_list(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    return "ok", {"roles": sorted(_templates(root))}, OK


def _role_show(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    templates = _templates(root)
    template = templates.get(args.role)
    if template is None:
        from .errors import ProtocolRefusal

        raise ProtocolRefusal("role_template_unknown", "selected role template is not in this root library",
            remedy="name a role that role list shows for this --root")
    return "ok", {"template": template.record, "sha256": template.digest}, OK


def _node_prompts(args: argparse.Namespace) -> HandlerResult:
    from .lifecycle_prompts import project_prompts

    artifact = project_prompts(_root(args.root), args.as_node, args.harness, Path(args.out))
    return "ok", artifact, OK



def _role_write(args: argparse.Namespace) -> HandlerResult:
    from .role_library import RoleTemplateLibrary
    from .role_templates import _reject_duplicate_keys
    from .errors import ProtocolRefusal
    import re

    library = RoleTemplateLibrary(_root(args.root))
    key = args.idempotency_key
    if args.role_command == 'new':
        result = library.new(args.name, from_role=args.from_role, idempotency_key=key)
    elif args.role_command == 'import':
        result = library.import_file(Path(args.from_file), idempotency_key=key)
    else:
        changes = None
        if args.set_fields is not None:
            changes = {}
            for supplied in args.set_fields:
                field, separator, value = supplied.partition('=')
                if not separator or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', field):
                    raise ProtocolRefusal('role_template_invalid', 'edit fields require field=value',
                        remedy='pass --set as field=value with a lowercase field name')
                if field in changes:
                    raise ProtocolRefusal('role_template_invalid', 'edit field is repeated: ' + field,
                        remedy='pass each --set field at most once')
                try:
                    parsed = json.loads(value, object_pairs_hook=_reject_duplicate_keys,
                        parse_constant=lambda value: (_ for _ in ()).throw(ValueError('non-finite number')))
                except json.JSONDecodeError:
                    if value[:1] in ('[', '{', '"'):
                        raise ProtocolRefusal('role_template_invalid', field + ' must contain valid JSON',
                            remedy='pass the --set value as valid JSON, or as bare text that does not start with a quote or bracket')
                    parsed = value
                except ValueError:
                    raise ProtocolRefusal('role_template_invalid', field + ' must contain strict JSON',
                        remedy='pass a finite JSON number and no duplicate object keys in the --set value')
                changes[field] = parsed
        result = library.edit(args.name, changes=changes,
            from_file=Path(args.from_file) if args.from_file is not None else None,
            idempotency_key=key)
    return 'ok', result, OK


def _role_validate(args: argparse.Namespace) -> HandlerResult:
    from .role_library import RoleTemplateLibrary

    template = RoleTemplateLibrary(_root(args.root)).validate_file(Path(args.from_file))
    return 'ok', {'template': template.record, 'sha256': template.digest}, OK



def _role_transfer_architect(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    templates = _templates(root)
    result = RegistryAdminBackend(root).transfer_architect(
        to=args.to,
        idempotency_key=args.idempotency_key,
        declared_templates=templates,
    )
    return "ok", result, OK


def _quota_collect(args: argparse.Namespace) -> HandlerResult:
    from .errors import ProtocolRefusal
    from .quota import QuotaLedger
    from .quota_adapters import (
        MAX_PROVIDER_PAYLOAD_BYTES,
        adapter_for,
        collect_codex_app_server,
    )

    root = _root(args.root)
    adapter = adapter_for(args.provider)
    if args.provider == "openai_codex":
        if args.executable is None:
            raise ProtocolRefusal(
                "quota_executable_required",
                "Codex quota collection requires one explicit local executable",
            )
        receipt = collect_codex_app_server(
            Path(args.executable),
            observed_at=args.observed_at,
            idempotency_key=args.idempotency_key,
        )
    else:
        if args.executable is not None:
            raise ProtocolRefusal(
                "quota_executable_not_supported",
                "only Codex quota collection accepts an executable",
            )
        if args.provider in {"anthropic_claude_code", "google_gemini"}:
            payload = sys.stdin.buffer.read(MAX_PROVIDER_PAYLOAD_BYTES + 1)
            if len(payload) > MAX_PROVIDER_PAYLOAD_BYTES:
                raise ProtocolRefusal(
                    "quota_payload_oversized", "provider testimony exceeds one MiB"
                )
        else:
            payload = b""
        receipt = adapter.observe(
            payload,
            observed_at=args.observed_at,
            idempotency_key=args.idempotency_key,
        )
    row = QuotaLedger(root).append(receipt)
    return "ok", {
        "provider": receipt.provider,
        "receipt": receipt.to_dict(),
        "ledger_record_id": row["id"],
    }, OK


def _quota_show(args: argparse.Namespace) -> HandlerResult:
    from .quota import QuotaLedger
    from .quota_adapters import adapter_for

    root = _root(args.root)
    adapter_for(args.provider)
    latest = QuotaLedger(root).latest_record(args.provider)
    if latest is None:
        return "no_result", {"provider": args.provider, "receipt": None}, 32
    record_id, receipt = latest
    return "ok", {
        "provider": args.provider,
        "receipt": receipt.to_dict(),
        "ledger_record_id": record_id,
    }, OK


def _quota_provider_choices() -> Tuple[str, ...]:
    from .quota_adapters import adapter_roster

    return tuple(adapter.provider for adapter in adapter_roster())


def _chart(args: argparse.Namespace) -> HandlerResult:
    if not args.declared_roots:
        from .errors import ProtocolRefusal

        raise ProtocolRefusal("arguments_invalid", "chart requires --declared-roots")
    chart = MultiBusHarborChart(args.declared_roots)
    artifact = chart.artifact()
    if not args.json:
        if args.live:
            from .tui_chart import run_live_harbor_map

            run_live_harbor_map(
                snapshot_loader=chart.artifact,
                input_stream=sys.stdin,
                output_stream=sys.stderr,
            )
        else:
            sys.stderr.write(render_multi_bus_chart(artifact))
            sys.stderr.flush()
    return "ok", artifact, OK


def _chart_add_root(args: argparse.Namespace) -> HandlerResult:
    result = DeclaredRoots(args.declared_roots).add_root(
        bus_id=args.bus_id,
        root=args.root_path,
        architect_node=args.architect_node,
        downstream=args.downstream,
    )
    return "ok", result, OK


def _chart_remove_root(args: argparse.Namespace) -> HandlerResult:
    result = DeclaredRoots(args.declared_roots).remove_root(bus_id=args.bus_id)
    return "ok", result, OK


def _chart_timings(args: argparse.Namespace) -> HandlerResult:
    from .timings import derive_chart

    return "ok", derive_chart(
        _root(args.root),
        command=args.timing_command,
        since=args.since,
    ), OK


def _survey(args: argparse.Namespace) -> HandlerResult:
    artifact = ForeignBusSurvey(
        args.declared_roots,
        search_paths=args.search_paths,
        hooks_path=args.hooks_path,
        targets_paths=args.targets_paths,
    ).run()
    return "ok", artifact, OK


class _LiveNodeProjectionSource:
    """Read all mutable projection inputs at each call boundary."""

    def __init__(
        self,
        root: FloatiRoot,
        declared_roots: str,
        managed_executable: str,
        profile: str,
    ) -> None:
        self.root = root
        self.backend = RegistryAdminBackend(root)
        self.declarations = DeclaredRoots(declared_roots)
        self.managed_executable = managed_executable
        self.profile = profile
        self._registry_cut = None

    def _cut(self, node=None):
        from .registry_prefix import read_cut, RELATIVE
        from .send_prefix import _identity
        from .root import validate_identifier
        if node is not None:
            node = validate_identifier(node, "node")
        cut = self._registry_cut
        if (cut is None or (node is not None and cut.node != node)
                or cut.identity != _identity(self.root.resolve_relative(RELATIVE))):
            cut = self._registry_cut = read_cut(self.root, node)
        return cut

    def _enrich(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        node_id = str(record["node_id"])
        role = self.backend.role_record(node_id)
        return self._project_node(record, role)

    @staticmethod
    def _project_node(record: Mapping[str, Any], role: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "tenant_id": record["tenant_id"],
            "node_id": str(record["node_id"]),
            "role": role["template_role"],
            "harness": record["role"],
            "state": record["state"],
        }

    def active_node(self, node_id: str) -> Mapping[str, object]:
        record, role = self.backend.projection_node(self._cut(node_id), node_id)
        return self._project_node(record, role)

    def active_nodes(self) -> list[Mapping[str, object]]:
        return self.backend.projection_roster(self._cut())

    def role_record(self, node_id: str) -> Mapping[str, object]:
        _record, role = self.backend.projection_node(self._cut(node_id), node_id)
        return role

    def declared_roots(self) -> tuple[Dict[str, Any], ...]:
        return tuple(
            {
                "bus_id": declaration["bus_id"],
                "root": str(declaration["root"]),
                "architect_node": declaration["architect_node"],
                "downstream": list(declaration["downstream"]),
            }
            for declaration in self.declarations.load()
        )

    def wake_status(self, node_id: str) -> str:
        self.backend.projection_node(self._cut(node_id), node_id)
        return "none"

    def managed_verbs(self, node_id: str, harness: str) -> ManagedVerbShape:
        active, _role = self.backend.projection_node(self._cut(node_id), node_id)
        if active["role"] != harness:
            from .errors import ProtocolRefusal

            raise ProtocolRefusal(
                "node_projection_managed_bus_invalid",
                "managed bus harness does not match the live registry",
            )
        return ManagedVerbShape(
            harness=harness,
            executable=self.managed_executable,
            profile=self.profile,
        )


def _projection_source(args: argparse.Namespace, root: FloatiRoot) -> _LiveNodeProjectionSource:
    return _LiveNodeProjectionSource(
        root,
        args.declared_roots,
        args.managed_executable,
        args.profile,
    )


def _node_boot(args: argparse.Namespace) -> HandlerResult:
    if args.session is None:
        root = _root(args.root)
        projection = NodeBootProjection(
            root, args.node, _projection_source(args, root), _templates(root)
        )
        return "ok", projection.project(), OK
    from .node_turnover import NodeTurnover
    service = NodeTurnover.from_workspace(Path.cwd(), node=args.node, root=args.root)
    return "ok", service.boot(args.session, runtime=args.runtime,
        hooks=args.hooks, destination=args.destination,
        acknowledge_stop_hook_change=args.acknowledge_stop_hook_change), OK


def _node_teardown(args: argparse.Namespace) -> HandlerResult:
    if args.session is None:
        root = _root(args.root)
        projection = NodeTeardownProjection(
            root, args.node, _projection_source(args, root), _templates(root)
        )
        return "ok", projection.project(), OK
    from .node_turnover import NodeTurnover
    service = NodeTurnover.from_workspace(Path.cwd(), node=args.node, root=args.root)
    return "ok", service.teardown(args.session, repo=args.repo, doc=args.doc), OK


def _node_explain(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    projection = NodeExplainProjection(
        root, args.node, _projection_source(args, root), _templates(root)
    )
    return "ok", projection.project(), OK


def _node_prep_clear(args: argparse.Namespace) -> HandlerResult:
    from .prep_clear import PrepClear

    receipt = PrepClear(_root(args.root)).clear(
        args.actor,
        Path(args.workspace),
        args.session,
        repo=args.repo,
        doc=args.doc,
        note=args.note,
        idempotency_key=args.idempotency_key
        or "prep-clear-cli-" + uuid7_hex(),
        complement=args.complement,
        to=args.to,
        git_executable=args.git_executable,
    )
    return "ok", receipt, OK


def _state_flush(args: argparse.Namespace) -> HandlerResult:
    root = _root(args.root)
    RegistryAdminBackend(root).active_node(args.node)
    receipt = dict(
        record_state_flush(root, args.node, prior_mtime_ns=args.prior_mtime_ns)
    )
    from .errors import ProtocolRefusal
    from .tide import TideEvaluator

    try:
        TideEvaluator(
            root,
            source_sha="f2b587634cfc6d6a52cc24bd02bfd978919c359b",
        ).observe_state_flush(receipt)
    except ProtocolRefusal as exc:
        if exc.code != "tide_directive_absent":
            raise
    return "ok", receipt, OK


def _require_cursor_harness(harness: str) -> None:
    from .errors import ProtocolRefusal

    if harness != "cursor":
        raise ProtocolRefusal(
            "cursor_wait_harness_unsupported",
            "only the cursor harness is admitted on this verb",
            remedy="pass --harness cursor",
        )


def _echo_cursor_wait_refusal(exc: "ProtocolRefusal") -> "ProtocolRefusal":
    """Say one line on stderr about a configuration-time hook refusal.

    CUR-2 Am.1, channel policy: stdout on this verb is the Cursor hook body,
    so a typed floati artifact printed there is read by Cursor as an empty
    body and is invisible to the person who mistyped the install. The
    artifact stays on stdout because it is the program's typed answer and
    because a stop hook that printed prose there would be worse; the same
    refusal is echoed on stderr, which Cursor shows in the hook output pane
    and which a shell install prints straight to the terminal.
    """

    try:
        sys.stderr.write(
            "[floati] cursor stop hook refused: "
            f"{exc.code}: {exc.detail}\n"
        )
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    return exc


def _wake_wait(args: argparse.Namespace) -> int:
    from .cursor_wait import CURSOR_LOOP_LIMIT, run_cursor_stop_wait
    from .errors import ProtocolRefusal
    from .root import validate_identifier

    if args.harness == "claude":
        from .claude_hook_install import run_claude_stop_wait

        return run_claude_stop_wait(args)
    if args.harness != "zcode":
        _require_cursor_harness(args.harness)
    validate_identifier(args.actor, field="node")
    if sys.stdin.isatty():
        raise _echo_cursor_wait_refusal(
            ProtocolRefusal(
                "wait_payload_absent",
                "no harness stop payload was supplied on standard input",
                "pipe the Cursor stop payload as JSON on standard input",
            )
        )
    try:
        decoded = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        decoded = None
    if not isinstance(decoded, dict):
        raise _echo_cursor_wait_refusal(
            ProtocolRefusal(
                "wait_payload_invalid",
                "the harness stop payload on standard input is not a JSON object",
                "pipe one JSON object naming status",
            )
        )
    limit = args.loop_limit
    if args.harness == "zcode":
        from .zcode_hook_install import run_zcode_stop_wait

        return run_zcode_stop_wait(root=Path(args.root), node=args.actor,
            payload=decoded, stdout=sys.stdout, stderr=sys.stderr,
            poll_seconds=float(args.poll_seconds))
    try:
        return run_cursor_stop_wait(
            root=Path(args.root),
            node=args.actor,
            runtime=Path(args.runtime),
            deadline_seconds=float(args.deadline_seconds),
            poll_seconds=float(args.poll_seconds),
            hook_timeout_seconds=float(args.hook_timeout_seconds),
            payload=dict(decoded),
            stdout=sys.stdout,
            loop_limit=CURSOR_LOOP_LIMIT if limit is None else int(limit),
        )
    except ProtocolRefusal as exc:
        raise _echo_cursor_wait_refusal(exc)


def _hook_relay(args: argparse.Namespace) -> int:
    from .claude_hook_relay import run_claude_relay
    return run_claude_relay(args)


def _hook_install(args: argparse.Namespace) -> HandlerResult:
    from .errors import ProtocolRefusal
    from .lifecycle_prompts import REPOSITORY_ROOT

    if args.runtime is None:
        # The Floati that runs this command, as `floati setup` uses it.
        args.runtime = str(REPOSITORY_ROOT)
    if args.t3_gates is not None:
        from .t3_hook_install import install_t3_hook

        if args.harness != "claude" or args.prepare_only or any(
                getattr(args, name) is not None for name in
                ("actor", "workspace", "destination", "hook_timeout_seconds",
                 "wait_deadline_seconds", "acknowledge_stop_hook_change")):
            raise ProtocolRefusal("t3_hook_options_invalid",
                                  "Use the T3 gate settings without seat or waiter options.")
        return "ok", install_t3_hook(root=args.root, runtime=args.runtime, settings=args.hooks,
                                     gate_path=args.t3_gates, confirmation=args.confirm), OK
    if args.confirm is not None:
        raise ProtocolRefusal("t3_hook_options_invalid", "--confirm requires --t3-gates.")

    if args.prepare_only:
        if args.harness != "codex" or args.actor is not None or args.workspace is not None or args.wait_deadline_seconds is not None:
            raise ProtocolRefusal("arguments_invalid",
                "--prepare-only is Codex global Stop preparation; it takes no seat or wait deadline",
                remedy="use --harness codex and omit --as, --workspace and --wait-deadline-seconds")
        missing = [name for name in ("hooks", "destination", "hook_timeout_seconds",
            "acknowledge_stop_hook_change") if getattr(args, name) is None]
        if missing:
            raise ProtocolRefusal("codex_hook_install_coordinates_missing",
                "Codex hook preparation requires explicit " + ", ".join("--" + name.replace("_", "-") for name in missing),
                remedy="pass the exact hook preparation command printed by seat add")
        from .codex_hook_install import CodexHookInstaller
        evidence = CodexHookInstaller(source_root=Path(args.runtime), bus_home=Path(args.root),
            hooks_path=Path(args.hooks), destination=Path(args.destination)).prepare(
                hook_timeout_seconds=args.hook_timeout_seconds,
                acknowledge_stop_hook_change=args.acknowledge_stop_hook_change)
        return "ok", evidence, OK
    if args.actor is None or args.workspace is None:
        raise ProtocolRefusal("arguments_invalid", "seat hook install requires --as and --workspace",
            remedy="pass both seat coordinates, or use --prepare-only for a Codex global Stop hook")
    if args.harness == "claude":
        from .claude_hook_install import install_claude_hook

        if any(getattr(args, name) is not None for name in (
                "destination", "hook_timeout_seconds", "wait_deadline_seconds",
                "acknowledge_stop_hook_change")):
            raise ProtocolRefusal("claude_hook_options_invalid",
                "Claude uses the shared hold constant and only an explicit --hooks settings path",
                remedy="remove Codex-only flags; pass --hooks as the explicit Claude settings path")
        return "ok", install_claude_hook(workspace=Path(args.workspace),
            root=Path(args.root), node=args.actor, runtime=Path(args.runtime),
            hooks=None if args.hooks is None else Path(args.hooks)), OK

    codex_options = ("hooks", "destination", "hook_timeout_seconds",
        "wait_deadline_seconds", "acknowledge_stop_hook_change")
    if args.harness == "codex":
        missing = [name for name in codex_options if getattr(args, name) is None]
        if missing:
            raise ProtocolRefusal("codex_hook_install_coordinates_missing",
                "Codex hook install requires explicit " + ", ".join(
                    "--" + name.replace("_", "-") for name in missing),
                remedy="pass every named Codex installation coordinate explicitly; no home or destination is inferred")
        from .codex_hook_install import CodexHookInstaller

        evidence = CodexHookInstaller(source_root=Path(args.runtime),
            bus_home=Path(args.root), hooks_path=Path(args.hooks),
            destination=Path(args.destination)).install(Path(args.workspace), args.actor,
                hook_timeout_seconds=args.hook_timeout_seconds,
                wait_deadline_seconds=args.wait_deadline_seconds,
                acknowledge_stop_hook_change=args.acknowledge_stop_hook_change,
                include_host_observers=True)
        return "ok", evidence, OK
    if any(getattr(args, name) is not None for name in codex_options):
        raise ProtocolRefusal("cursor_hook_install_codex_options",
            "Codex-only hook installation flags cannot be used for Cursor",
            remedy="remove Codex-only flags when using --harness cursor")
    if args.harness == "zcode":
        from .zcode_hook_install import install_zcode_hook

        evidence = install_zcode_hook(
            workspace=Path(args.workspace),
            root=Path(args.root),
            node=args.actor,
            runtime=Path(args.runtime),
        )
        return "ok", evidence, OK
    from .cursor_wait import install_cursor_hook

    _require_cursor_harness(args.harness)
    evidence = install_cursor_hook(
        workspace=Path(args.workspace),
        root=Path(args.root),
        node=args.actor,
        runtime=Path(args.runtime),
    )
    return "ok", evidence, OK


def _hook_uninstall(args: argparse.Namespace) -> HandlerResult:
    from .errors import ProtocolRefusal
    from .lifecycle_prompts import REPOSITORY_ROOT

    if args.runtime is None:
        # The Floati that runs this command, as `hook install` uses it.
        args.runtime = str(REPOSITORY_ROOT)
    if args.harness == "claude":
        from .claude_hook_install import uninstall_claude_hook

        return "ok", uninstall_claude_hook(
            hooks=None if args.hooks is None else Path(args.hooks),
            root=None if args.root is None else Path(args.root), node=args.actor), OK
    if args.harness == "zcode" and args.hooks is not None:
        from .zcode_hook_install import remove_zcode_hook

        return "ok", remove_zcode_hook(hooks_path=Path(args.hooks),
            root=None if args.root is None else Path(args.root), node=args.actor), OK
    if args.hooks is not None:
        raise ProtocolRefusal("hook_uninstall_options_invalid",
            "--hooks is not used for Cursor",
            remedy="remove --hooks and pass --workspace with the project folder")
    missing = [flag for flag, value in (("--root", args.root), ("--as", args.actor),
        ("--workspace", args.workspace)) if value is None]
    if missing:
        raise ProtocolRefusal("arguments_invalid",
            f"{args.harness} uninstall also needs " + ", ".join(missing),
            remedy="pass the missing flags" + (", or only --hooks with the project's .zcode/hooks.json"
                if args.harness == "zcode" else ""))
    if args.harness == "cursor":
        from .cursor_user_hook import uninstall_cursor_seat_marker

        evidence = uninstall_cursor_seat_marker(
            workspace=Path(args.workspace),
            root=Path(args.root),
            node=args.actor,
            runtime=Path(args.runtime),
        )
        return "ok", evidence, OK
    if args.harness != "zcode":
        raise ProtocolRefusal(
            "zcode_hook_uninstall_harness_unsupported",
            "only the zcode harness can uninstall this project Stop hook",
            remedy="pass --harness zcode",
        )
    from .zcode_hook_install import uninstall_zcode_hook

    evidence = uninstall_zcode_hook(
        workspace=Path(args.workspace),
        root=Path(args.root),
        node=args.actor,
        runtime=Path(args.runtime),
    )
    return "ok", evidence, OK


def _wake_pause(args: argparse.Namespace) -> HandlerResult:
    from .wake_control import WakeController

    artifact = WakeController(_root(args.root)).pause(
        args.actor,
        args.session,
        idempotency_key=args.idempotency_key
        or "wake-cli-pause-" + uuid7_hex(),
    )
    return "ok", artifact, OK


def _wake_resume(args: argparse.Namespace) -> HandlerResult:
    from .doctor_disk_watch import attach_disk_watch_report
    from .wake_control import WakeController

    root = _root(args.root)
    artifact = WakeController(root).resume(
        args.actor,
        args.session,
        idempotency_key=args.idempotency_key
        or "wake-cli-resume-" + uuid7_hex(),
    )
    return "ok", attach_disk_watch_report(root, artifact), OK


def _wake_status(args: argparse.Namespace) -> HandlerResult:
    from .doctor_disk_watch import attach_disk_watch_report
    from .wake_control import WakeController

    root = _root(args.root)
    return "ok", attach_disk_watch_report(root, WakeController(root).status(args.actor, args.session)), OK


def _seat_board(args: argparse.Namespace) -> HandlerResult:
    from .seat_board import SeatBoard
    result = SeatBoard(_root(args.root)).board(args.actor, Path(args.workspace),
        args.session,
        idempotency_key=args.idempotency_key, take_over=args.take_over)
    return "ok", result, OK


def _seat_teardown(args: argparse.Namespace) -> HandlerResult:
    from .seat_teardown import SeatTeardown
    result = SeatTeardown(_root(args.root)).teardown(args.actor, Path(args.home), args.session,
        repo=args.repo, doc=args.doc, idempotency_key=args.idempotency_key)
    return "ok", result, OK


def _seat_migrate(args: argparse.Namespace) -> HandlerResult:
    from .seat_migration import migrate
    receipt = migrate(_root(args.root), args.actor, Path(args.workspace),
        idempotency_key=args.idempotency_key, coordinator=args.coordinator)
    return "ok", receipt, OK


def _seat_add(args: argparse.Namespace) -> HandlerResult:
    from .seat_onboarding import add
    from .errors import ProtocolRefusal
    import subprocess
    try:
        result = add(_root(args.root), home=Path(args.home), source=Path(args.source),
            gateway_config=Path(args.gateway_config), codex_config=Path(args.codex_config),
            transport=args.transport, coordinator=args.coordinator, repo=args.repo,
            mode=args.mode, node=args.node, profile=args.profile,
            codex_executable=args.codex_executable, warm_build_script=args.warm_build_script,
            rehome=args.rehome, codex_hooks=args.codex_hooks)
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ProtocolRefusal("seat_onboard_io_failed", "seat preparation could not complete: " + str(exc),
            remedy="inspect the named home's private ownership record and logs; run seat remove with the same root/home to recover before retrying") from exc
    return "ok", result, OK


def _seat_remove(args: argparse.Namespace) -> HandlerResult:
    from .seat_onboarding import remove
    from .errors import ProtocolRefusal
    import subprocess
    try:
        result = remove(_root(args.root), home=Path(args.home))
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ProtocolRefusal("seat_onboard_io_failed", "seat removal could not complete: " + str(exc),
            remedy="preserve the named ownership record and retry seat remove with the same root/home after correcting the I/O failure") from exc
    return "ok", result, OK


def _seat_retire(args: argparse.Namespace) -> HandlerResult:
    from .codex_wait_contract import live_claimed_trees
    from .row_tree_retire import offer_row_trees

    root = _root(args.root)
    try:
        claimed = live_claimed_trees(root)
    except OSError:
        return "ok", offer_row_trees(root, apply=False, derivation_failed=True), OK
    return "ok", offer_row_trees(root, apply=args.apply, claimed_trees=claimed), OK


def _wake_arm(args: argparse.Namespace) -> HandlerResult:
    from .codex_wait_contract import CodexWaitConsentLedger, CodexWaitSessionLedger, resolve_participant
    from .errors import ProtocolRefusal

    root = _root(args.root)
    participant = resolve_participant(root.tenant_home, Path(args.workspace))
    if participant is None or participant.root.tenant_home != root.tenant_home:
        raise ProtocolRefusal(
            "codex_wait_participant_unresolved",
            "no waiter workspace binding for this workspace; install the waiter through the governed path, then arm",
        )
    if participant.binding.node_id != args.actor:
        raise ProtocolRefusal(
            "codex_wait_actor_mismatch",
            "acting node does not own this workspace binding",
        )
    consent = CodexWaitConsentLedger(root).require_armed(participant.binding)
    artifact = CodexWaitSessionLedger(root).arm(
        participant.binding,
        consent,
        args.session,
        idempotency_key=args.idempotency_key,
        take_over=args.take_over,
    )
    return "ok", artifact, OK


def _wake_daemon_coordinate(args: argparse.Namespace):
    from .wake_daemon_contract import DaemonCoordinate

    return DaemonCoordinate(_root(args.root), args.actor, args.harness)


def _wake_daemon_manager(coordinate):
    launcher = Path(__file__).resolve().parents[1] / "scripts" / "floati"
    if sys.platform.startswith("linux"):
        from .wake_daemon_systemd import SystemdUserUnitManager

        return SystemdUserUnitManager(coordinate, installed_launcher=launcher)
    from .wake_daemon_launchd import LaunchAgentManager

    return LaunchAgentManager(coordinate, installed_launcher=launcher)


def _wake_daemon_display(artifact: Mapping[str, Any]) -> str:
    from .copy import (
        WAKE_DAEMON_FILE_KEPT_DISPLAY,
        WAKE_DAEMON_INSTALLED_DISPLAY,
        WAKE_DAEMON_NOT_REMOVED_DISPLAY,
        WAKE_DAEMON_REMOVED_DISPLAY,
        WAKE_DAEMON_REVOKED_DISPLAY,
        WAKE_DAEMON_RUNNING_DISPLAY,
        WAKE_DAEMON_STOPPED_DISPLAY,
        WAKE_DAEMON_SYSTEMD_INSTALLED_DISPLAY,
        WAKE_DAEMON_SYSTEMD_REMOVED_DISPLAY,
        WAKE_DAEMON_UNKNOWN_DISPLAY,
    )

    if artifact.get("job_file_kept"):
        kept = (WAKE_DAEMON_NOT_REMOVED_DISPLAY if artifact.get("state") == "stop_unproven"
                else WAKE_DAEMON_FILE_KEPT_DISPLAY)
        return kept.format(path=artifact["plist_path"], command=artifact["remedy"])
    state = artifact.get("state")
    systemd = sys.platform.startswith("linux")
    return {
        "installed": (
            WAKE_DAEMON_SYSTEMD_INSTALLED_DISPLAY if systemd else WAKE_DAEMON_INSTALLED_DISPLAY
        ),
        "running": WAKE_DAEMON_RUNNING_DISPLAY,
        "stopped": WAKE_DAEMON_STOPPED_DISPLAY,
        "removed": WAKE_DAEMON_SYSTEMD_REMOVED_DISPLAY if systemd else WAKE_DAEMON_REMOVED_DISPLAY,
        "revoked": WAKE_DAEMON_REVOKED_DISPLAY,
    }.get(state, WAKE_DAEMON_UNKNOWN_DISPLAY)


def _bind_resume_probe(
    coordinate,
    args: argparse.Namespace,
    executable: Path,
    workspace: Path,
    session: str,
) -> Optional[str]:
    """WD-R5b (Am.1): a turn-costing resume probe is a consent surface, not a
    silent cost. Bind offers it - showing what will run and what it costs -
    and asks; --yes is the exception, not the interface. Declining produces a
    recorded absence (resume_unproven); probe failure refuses the bind."""
    from .errors import ProtocolRefusal
    from .wake_daemon import WAKE_BREAKER_REMEDY
    from .wake_daemon_adapters import (
        PROBE_DEADLINE_SECONDS,
        PROBE_REASON,
        resume_probe_class,
        wake_adapter_for,
    )
    import time

    if resume_probe_class(coordinate.harness) != "costs_one_turn":
        return None
    adapter = wake_adapter_for(
        coordinate.root,
        coordinate.node_id,
        coordinate.harness,
        zcode_node_executable=args.zcode_node_executable,
        zcode_entry_executable=args.zcode_entry_executable,
    )
    if not getattr(args, "yes", False):
        sys.stderr.write(
            "floati wake daemon bind: this adapter's resume probe costs one turn.\n"
            f"It will run ONE resume against session {session!r} (bounded at "
            f"{PROBE_DEADLINE_SECONDS}s)\nto prove the session can wake before "
            "binding. Run the probe now? [y/N]: "
        )
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().casefold()
        if answer not in ("y", "yes"):
            return "resume_unproven"
    started = time.monotonic()
    result = adapter.probe_resume(
        executable, workspace, session, PROBE_REASON, PROBE_DEADLINE_SECONDS
    )
    observed = round(time.monotonic() - started, 3)
    if result.outcome != "woke":
        excerpt = result.stderr_excerpt
        if coordinate.harness == "zcode":
            from .adapters.zcode import zcode_startup_refusal

            refusal = zcode_startup_refusal(executable, excerpt)
            if refusal is not None:
                raise refusal
        excerpt_clause = (
            ", stderr={0}".format(excerpt) if isinstance(excerpt, str) and excerpt else ""
        )
        if (coordinate.harness == "zcode" and isinstance(excerpt, str)
                and "无法定位 CLI ZCode Built-in Provider Config" in excerpt):
            raise ProtocolRefusal(
                "wake_bind_provider_config_missing",
                f"zcode resume probe could not locate its builtin provider config; "
                f"stderr={excerpt}",
                remedy=(
                    "restore config/provider/zcode-builtin.json beside the declared "
                    "ZCode resource tree and retry the bind probe"
                ),
            )
        raise ProtocolRefusal(
            "wake_bind_target_unresumable",
            f"resume probe failed after {observed}s "
            f"(outcome={result.outcome}, reason={result.reason_code}{excerpt_clause}); "
            f"{WAKE_BREAKER_REMEDY}",
        )
    return "resume_proven"


def _wake_daemon_bind(args: argparse.Namespace) -> HandlerResult:
    from .copy import (
        WAKE_DAEMON_BOUND_DISPLAY, WAKE_DAEMON_GROK_BOUND_DISPLAY,
        WAKE_DAEMON_ZCODE_BOUND_DISPLAY,
    )
    from .wake_daemon_adapters import adapter_contract_digest, resume_probe_class
    from .wake_daemon_contract import AdapterBindingStore

    coordinate = _wake_daemon_coordinate(args)
    if coordinate.harness == "codex":
        from .wake_daemon_adapters import refresh_codex_daemon_binding

        artifact = refresh_codex_daemon_binding(
            coordinate, session_id=args.session, workspace=Path(args.workspace),
            executable=Path(args.executable), binding_epoch=args.binding_epoch,
        )
        return "ok", artifact, OK
    # WD-R5a: an adapter that declares no resume_probe class cannot be bound.
    probe_class = resume_probe_class(coordinate.harness)
    workspace_path = Path(args.workspace)
    executable_path = Path(args.executable)
    resume_state = (
        None
        if probe_class != "costs_one_turn"
        else _bind_resume_probe(
            coordinate, args, executable_path, workspace_path, args.session
        )
    )
    artifact = AdapterBindingStore(coordinate.root).write(
        coordinate,
        session_id=args.session,
        workspace=workspace_path,
        executable=executable_path,
        adapter_version="1",
        adapter_digest=adapter_contract_digest(coordinate.harness),
        binding_epoch=args.binding_epoch,
        resume_state=resume_state,
    )
    artifact["display"] = {
        "cursor": WAKE_DAEMON_BOUND_DISPLAY,
        "grok-build": WAKE_DAEMON_GROK_BOUND_DISPLAY,
        "zcode": WAKE_DAEMON_ZCODE_BOUND_DISPLAY,
    }[coordinate.harness]
    return "ok", artifact, OK


def _wake_daemon_consent(args: argparse.Namespace) -> HandlerResult:
    from .copy import WAKE_DAEMON_CONSENTED_DISPLAY
    from .wake_daemon_adapters import adapter_contract_digest
    from .wake_daemon_contract import DaemonConsentLedger

    coordinate = _wake_daemon_coordinate(args)
    artifact = DaemonConsentLedger(coordinate.root).consent(
        coordinate,
        adapter_version="1",
        adapter_digest=adapter_contract_digest(coordinate.harness),
        min_poll_seconds=args.min_poll_seconds,
        max_poll_seconds=args.max_poll_seconds,
        max_backoff_seconds=args.max_backoff_seconds,
        activation_epoch=args.activation_epoch,
        idempotency_key="wake-daemon-cli-consent-" + uuid7_hex(),
    )
    artifact["display"] = WAKE_DAEMON_CONSENTED_DISPLAY
    return "ok", artifact, OK


def _wake_daemon_install(args: argparse.Namespace) -> HandlerResult:
    artifact = _wake_daemon_manager(_wake_daemon_coordinate(args)).install()
    artifact["display"] = _wake_daemon_display(artifact)
    return "ok", artifact, OK


def _wake_daemon_start(args: argparse.Namespace) -> HandlerResult:
    artifact = _wake_daemon_manager(_wake_daemon_coordinate(args)).start()
    artifact["display"] = _wake_daemon_display(artifact)
    return "ok", artifact, OK


def _wake_daemon_status(args: argparse.Namespace) -> HandlerResult:
    from .copy import (
        WAKE_DAEMON_INACTIVE_DISPLAY, WAKE_DAEMON_MAYBE_RUNNING_DISPLAY, WAKE_DAEMON_STILL_RUNNING_DISPLAY,
    )
    from .errors import ProtocolRefusal
    from .wake_daemon_contract import DaemonConsentLedger
    from .wake_daemon_launchd import daemon_command, observe_without_consent

    coordinate = _wake_daemon_coordinate(args)
    consents = DaemonConsentLedger(coordinate.root)
    try:
        consents.require_active(coordinate)
    except ProtocolRefusal as exc:
        if exc.code != "wake_daemon_consent_absent":
            raise
        artifact = {
            "schema_version": 0,
            "state": "inactive",
            "node_id": coordinate.node_id,
            "harness": coordinate.harness,
            "coordinate_digest": coordinate.digest,
            "display": WAKE_DAEMON_INACTIVE_DISPLAY,
        }
        if consents.last(coordinate) is None:
            return "ok", artifact, OK
        # A withdrawn consent says nothing about the job: the stop may not have been proven.
        manager = _wake_daemon_manager(coordinate)
        observed = observe_without_consent(manager)
        if observed not in (None, "stopped"):
            artifact.update(state=observed, display=_wake_daemon_display({"state": observed}))
            if os.path.lexists(manager.plist_path):
                command = daemon_command("revoke", coordinate)
                said = WAKE_DAEMON_STILL_RUNNING_DISPLAY if observed == "running" else WAKE_DAEMON_MAYBE_RUNNING_DISPLAY
                artifact.update(plist_path=str(manager.plist_path), remedy=command, display=said.format(command=command))
        return "ok", artifact, OK
    from .wake_daemon_contract import binding_problem

    artifact = _wake_daemon_manager(coordinate).status()
    artifact["display"] = _wake_daemon_display(artifact)
    problem = binding_problem(coordinate)
    if problem is not None:
        remedy = getattr(problem, "remedy", None)
        if not isinstance(remedy, str):
            remedy = daemon_command("stop", coordinate)
        artifact.update(reason_code=problem.code, remedy=remedy,
                        display=f"{artifact['display']} {problem.detail} {remedy}")
    return "ok", artifact, OK


def _wake_daemon_stop(args: argparse.Namespace) -> HandlerResult:
    artifact = _wake_daemon_manager(_wake_daemon_coordinate(args)).stop()
    artifact["display"] = _wake_daemon_display(artifact)
    return "ok", artifact, OK


def _wake_daemon_remove(args: argparse.Namespace) -> HandlerResult:
    artifact = _wake_daemon_manager(_wake_daemon_coordinate(args)).remove()
    artifact["display"] = _wake_daemon_display(artifact)
    return "ok", artifact, OK


def _wake_daemon_revoke(args: argparse.Namespace) -> HandlerResult:
    artifact = _wake_daemon_manager(_wake_daemon_coordinate(args)).revoke(
        idempotency_key="wake-daemon-cli-revoke-" + uuid7_hex()
    )
    artifact["display"] = _wake_daemon_display(artifact)
    return "ok", artifact, OK


def _startup_retire_recorded_with_prefix_predecessor(
    coordinate: object,
    *,
    consent: Mapping[str, Any],
    activation_epoch: int,
    key: str,
) -> bool:
    """True when this key is already spent and differs only by predecessor.

    Pre-fix serve (3c83f002) wrote a non-null predecessor. The R1 pin writes
    None. That is the same retirement; decide() must stay closed for every
    other field.
    """

    from .jsonl import read_records_snapshot
    from .wake_daemon_contract import DAEMON_KINDS, _schema_version
    from .wake_daemon_roll import lifecycle_relative

    proposed = {
        "schema_version": _schema_version(coordinate.harness),
        "tenant_id": coordinate.root.tenant_id,
        "kind": "wake_daemon_lifecycle_receipt",
        "node_id": coordinate.node_id,
        "harness": coordinate.harness,
        "coordinate_digest": coordinate.digest,
        "daemon_instance_id": "daemon-serve-startup",
        "activation_epoch": int(activation_epoch),
        "event": "stopped",
        "state": "stopped",
        "reason_code": "wake_daemon_epoch_moved",
        "adapter_digest": str(consent["adapter_digest"]),
        "plist_digest": None,
        "session_digest": None,
        "predecessor_receipt_id": None,
        "idempotency_key": key,
    }
    for existing in read_records_snapshot(
        coordinate.root,
        lifecycle_relative(coordinate.node_id),
        allowed_kinds=DAEMON_KINDS,
    ):
        if existing.get("idempotency_key") != key:
            continue
        differing = [
            field for field in proposed if existing.get(field) != proposed.get(field)
        ]
        return differing == ["predecessor_receipt_id"]
    return False


def _wake_daemon_serve(args: argparse.Namespace) -> HandlerResult:
    from .errors import ProtocolRefusal
    from .wake_daemon import terminal_serve_refusal

    try:
        return _serve_supervised(args)
    except ProtocolRefusal as exc:
        if not terminal_serve_refusal(exc):
            raise
        # No validated ledger may exist at startup. Leave the reason on
        # the supervisor stream without creating a root or granting consent.
        return "ok", {"schema_version": 0, "state": "stopped", "reason_code": exc.code}, OK


def _serve_supervised(args: argparse.Namespace) -> HandlerResult:
    from .wake_daemon import WakeDaemon, maintain_supervisor_logs
    from .errors import ProtocolRefusal
    from .wake_daemon_adapters import wake_adapter_for
    from .wake_daemon_contract import DaemonConsentLedger, DaemonLifecycleLedger

    coordinate = _wake_daemon_coordinate(args)
    # A fault before the first poll can otherwise grow both supervisor
    # streams on every restart. Use the same receipted rotation as serve.
    try:
        maintain_supervisor_logs(coordinate.root, coordinate.digest, startup=True)
    except (ProtocolRefusal, OSError):
        # Do not mask the startup outcome. A running job reports rotation
        # failures through its existing held-refusal path.
        pass
    consent = DaemonConsentLedger(coordinate.root).require_active(coordinate)
    if consent["activation_epoch"] != args.activation_epoch:
        # WD-2 (P4): a supervisor whose activation epoch moved is retired,
        # not refused. Raising here is the measured crash loop - the plist's
        # KeepAlive relaunches a non-zero exit every ThrottleInterval
        # seconds forever (36,722 refusals in one seat's stderr). One typed
        # lifecycle receipt, then a clean exit ends it.
        # WAKE-RETIRE-KEY-1: pin predecessor None. A KeepAlive spawn under
        # the same stale/active pair must replay that receipt (exit 0), not
        # conflict because the last lifecycle id moved. A different pair is
        # a different key. A different payload on this key still conflicts.
        # R2 / C5: a pre-fix retirement already spent this key with a
        # non-null predecessor. That shape is the retirement; do not
        # rewrite it. decide() still refuses any other field change.
        key = (
            f"serve-startup-retired-{coordinate.digest[:16]}"
            f"-{args.activation_epoch}-{int(consent['activation_epoch'])}"
        )
        if not _startup_retire_recorded_with_prefix_predecessor(
            coordinate, consent=consent, activation_epoch=int(args.activation_epoch), key=key
        ):
            DaemonLifecycleLedger(coordinate.root).record(
                coordinate,
                daemon_instance_id="daemon-serve-startup",
                activation_epoch=int(args.activation_epoch),
                event="stopped",
                state="stopped",
                reason_code="wake_daemon_epoch_moved",
                adapter_digest=str(consent["adapter_digest"]),
                plist_digest=None,
                session_digest=None,
                predecessor_receipt_id=None,
                idempotency_key=key,
            )
        return (
            "ok",
            {
                "schema_version": 0,
                "state": "stopped",
                "reason_code": "wake_daemon_epoch_moved",
                "node_id": coordinate.node_id,
                "harness": coordinate.harness,
                "coordinate_digest": coordinate.digest,
                "activation_epoch": int(args.activation_epoch),
                "active_activation_epoch": int(consent["activation_epoch"]),
            },
            OK,
        )
    stop = threading.Event()
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
    try:
        WakeDaemon(
            coordinate,
            wake_adapter_for(
                coordinate.root,
                coordinate.node_id,
                coordinate.harness,
                zcode_node_executable=args.zcode_node_executable,
                zcode_entry_executable=args.zcode_entry_executable,
            ),
        ).serve(stop.is_set, sleep=stop.wait)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return "ok", {"schema_version": 0, "state": "stopped"}, OK


def _add_wake_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", required=True)
    parser.add_argument("--as", dest="actor", required=True, metavar='NODE')
    parser.add_argument("--session", required=True)


def _add_wake_daemon_identity(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", required=True)
    parser.add_argument("--as", dest="actor", required=True, metavar='NODE')
    parser.add_argument(
        "--harness", choices=("codex", "cursor", "grok-build", "zcode"), required=True
    )


def _add_zcode_executable_declarations(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--zcode-node-executable", metavar='EXE')
    parser.add_argument("--zcode-entry-executable", metavar='EXE')


def _add_projection_arguments(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--root", required=required)
    parser.add_argument("--node", required=required, metavar='NODE')
    parser.add_argument("--declared-roots", required=required, metavar='FILE')
    parser.add_argument("--managed-executable", required=required, metavar='EXE')
    parser.add_argument("--profile", required=required, metavar='PROFILE')
    parser.add_argument("--json", action="store_true")


def register_admin_commands(commands: argparse._SubParsersAction) -> None:
    """Register every reconciled WS-B/WS-D command exactly once."""

    node = commands.add_parser("node")
    node_commands = node.add_subparsers(dest="node_command", required=True)

    person = node_commands.add_parser("person")
    person_commands = person.add_subparsers(dest="person_command", required=True)
    for operation in ("set", "clear"):
        person_operation = person_commands.add_parser(operation)
        person_operation.add_argument("--root", required=True)
        person_operation.add_argument("--node", required=True)
        if operation == "set":
            person_operation.add_argument("--person", required=True)
        person_operation.set_defaults(handler=_node_person)

    add = node_commands.add_parser("add")
    add.add_argument("--root")
    add.add_argument("--node", metavar='NODE')
    add.add_argument("--harness")
    add.add_argument("--lifetime", choices=("permanent", "temporary"))
    add.add_argument("--lease-minutes", type=int, metavar='N')
    add.add_argument("--tide-metric", metavar='METRIC')
    add.add_argument("--tide-threshold", metavar='VALUE')
    add.add_argument("--tide-action", choices=("recommend", "direct"))
    add.add_argument("--tide-idempotency-key", metavar='KEY')
    add.add_argument("--plan", metavar='FILE')
    add.set_defaults(handler=_node_add)

    spawn = node_commands.add_parser("spawn")
    spawn.add_argument("--root", required=True)
    spawn.add_argument("--as", dest="actor", required=True, metavar='NODE')
    spawn.add_argument("--profile", dest="lane_profile", required=True, metavar='PROFILE')
    spawn.add_argument("--ordinal", type=int, metavar='N')
    spawn.set_defaults(handler=_node_spawn)

    retire = node_commands.add_parser("retire")
    retire.add_argument("--root", required=True)
    retire_target = retire.add_mutually_exclusive_group(required=True)
    retire_target.add_argument("--node", metavar='NODE')
    retire_target.add_argument("--instance")
    retire.add_argument("--as", dest="actor", metavar='NODE')
    retire.add_argument("--drain", action="store_true")
    retire.set_defaults(handler=_node_retire)

    drain = node_commands.add_parser("drain")
    drain.add_argument("--root", required=True)
    drain.add_argument("--node", required=True)
    drain.add_argument("--session", required=True)
    drain.set_defaults(handler=_node_drain)

    questions = node_commands.add_parser("questions")
    questions.add_argument("--root", required=True)
    questions.add_argument("--as", dest="recipient", required=True, metavar="NODE")
    questions.set_defaults(handler=_node_questions)

    switch = node_commands.add_parser("switch")
    switch.add_argument("--root", required=True)
    switch.add_argument("--node", required=True, metavar='NODE')
    switch.add_argument("--harness", required=True)
    switch.add_argument("--model", required=True)
    switch.set_defaults(handler=_node_switch)

    role_step = node_commands.add_parser("role")
    role_step.add_argument("--root", required=True)
    role_step.add_argument("--node", required=True, metavar='NODE')
    role_step.add_argument("--template")
    role_step.add_argument("--answer", dest="answers", action="append", default=[])
    role_step.add_argument("--expected-predecessor")
    role_step.set_defaults(handler=_node_role)

    role_clear = node_commands.add_parser("role-clear")
    role_clear.add_argument("--root", required=True)
    role_clear.add_argument("--node", required=True, metavar="NODE")
    role_clear.add_argument("--idempotency-key", required=True, metavar="KEY")
    role_clear.set_defaults(handler=_node_role_clear)

    boot = node_commands.add_parser("boot",
        floati_required_without_session=_NODE_PROJECTION_ARGUMENTS)
    _add_projection_arguments(boot, required=False)
    boot.add_argument('--session', metavar='SESSION')
    boot.add_argument('--runtime', metavar='RUNTIME')
    boot.add_argument('--hooks', '--settings', metavar='HOOKS')
    boot.add_argument('--destination', metavar='DESTINATION')
    boot.add_argument('--acknowledge-stop-hook-change')
    boot.set_defaults(handler=_node_boot)

    teardown = node_commands.add_parser("teardown",
        floati_required_without_session=_NODE_PROJECTION_ARGUMENTS,
        floati_required_with_session=("repo", "doc"))
    _add_projection_arguments(teardown, required=False)
    teardown.add_argument('--session', metavar='SESSION')
    teardown.add_argument('--repo', metavar='REPO')
    teardown.add_argument('--doc', metavar='DOC')
    teardown.set_defaults(handler=_node_teardown)

    explain = node_commands.add_parser("explain")
    _add_projection_arguments(explain)
    explain.set_defaults(handler=_node_explain)

    prep_clear = node_commands.add_parser("prep-clear")
    prep_clear.add_argument("--root", required=True)
    prep_clear.add_argument("--as", dest="actor", required=True)
    prep_clear.add_argument("--session", required=True)
    prep_clear.add_argument("--workspace", required=True)
    prep_clear.add_argument("--repo", required=True)
    prep_clear.add_argument("--doc", required=True)
    prep_clear.add_argument("--note", required=True)
    prep_clear.add_argument("--complement")
    prep_clear.add_argument("--to")
    prep_clear.add_argument("--idempotency-key")
    prep_clear.add_argument("--git-executable")
    prep_clear.set_defaults(handler=_node_prep_clear)

    state_flush = node_commands.add_parser("state-flush")
    state_flush.add_argument("--root", required=True)
    state_flush.add_argument("--node", required=True, metavar='NODE')
    state_flush.add_argument("--prior-mtime-ns", type=int, metavar='N')
    state_flush.set_defaults(handler=_state_flush)

    prompts = node_commands.add_parser("prompts")
    prompts.add_argument("--root", required=True)
    prompts.add_argument("--as", required=True, dest="as_node", metavar="NODE")
    prompts.add_argument("--harness", required=True, metavar="HARNESS")
    prompts.add_argument("--out", required=True, metavar="DIR")
    prompts.set_defaults(handler=_node_prompts)

    role = commands.add_parser("role")
    role_commands = role.add_subparsers(dest="role_command", required=True)
    role_list = role_commands.add_parser("list")
    role_list.add_argument("--root", required=True)
    role_list.set_defaults(handler=_role_list)
    role_show = role_commands.add_parser("show")
    role_show.add_argument("--root", required=True)
    role_show.add_argument("role", metavar="ROLE")
    role_show.set_defaults(handler=_role_show)
    role_transfer = role_commands.add_parser("transfer-architect")
    role_transfer.add_argument("--root", required=True)
    role_transfer.add_argument("--to", required=True, metavar="NODE")
    role_transfer.add_argument("--idempotency-key", required=True, dest="idempotency_key")
    role_transfer.set_defaults(handler=_role_transfer_architect)

    role_new = role_commands.add_parser('new')
    role_new.add_argument('--root', required=True, metavar='ROOT')
    role_new.add_argument('--name', required=True, metavar='ROLE')
    role_new.add_argument('--from', dest='from_role', required=True, metavar='ROLE')
    role_new.add_argument('--idempotency-key', required=True, metavar='KEY')
    role_new.set_defaults(handler=_role_write)

    role_import = role_commands.add_parser('import')
    role_import.add_argument('--root', required=True, metavar='ROOT')
    role_import.add_argument('--from', dest='from_file', required=True, metavar='PATH')
    role_import.add_argument('--idempotency-key', required=True, metavar='KEY')
    role_import.set_defaults(handler=_role_write)

    role_edit = role_commands.add_parser('edit')
    role_edit.add_argument('--root', required=True, metavar='ROOT')
    role_edit.add_argument('--name', required=True, metavar='ROLE')
    edit_input = role_edit.add_mutually_exclusive_group(required=True)
    edit_input.add_argument('--set', dest='set_fields', action='append', metavar='FIELD=VALUE')
    edit_input.add_argument('--from', dest='from_file', metavar='PATH')
    role_edit.add_argument('--idempotency-key', required=True, metavar='KEY')
    role_edit.set_defaults(handler=_role_write)

    role_validate = role_commands.add_parser('validate')
    role_validate.add_argument('--root', required=True, metavar='ROOT')
    role_validate.add_argument('--from', dest='from_file', required=True, metavar='PATH')
    role_validate.set_defaults(handler=_role_validate)

    quota = commands.add_parser("quota")
    quota_commands = quota.add_subparsers(dest="quota_command", required=True)
    quota_collect = quota_commands.add_parser("collect")
    quota_collect.add_argument("--root", required=True)
    quota_collect.add_argument(
        "--provider",
        choices=_quota_provider_choices(),
        required=True,
    )
    quota_collect.add_argument("--observed-at", required=True, metavar='TIMESTAMP')
    quota_collect.add_argument("--idempotency-key", required=True, metavar='KEY')
    quota_collect.add_argument("--executable", metavar='EXE')
    quota_collect.set_defaults(handler=_quota_collect)
    quota_show = quota_commands.add_parser("show")
    quota_show.add_argument("--root", required=True)
    quota_show.add_argument(
        "--provider",
        choices=_quota_provider_choices(),
        required=True,
    )
    quota_show.set_defaults(handler=_quota_show)

    chart = commands.add_parser("chart")
    chart.add_argument("--declared-roots", metavar='FILE')
    chart.add_argument("--live", action="store_true")
    chart.add_argument("--json", action="store_true")
    chart.set_defaults(handler=_chart, json=False, live=False)
    chart_commands = chart.add_subparsers(dest="chart_command")
    add_root = chart_commands.add_parser("add-root")
    add_root.add_argument("--declared-roots", required=True, metavar='FILE')
    add_root.add_argument("--bus-id", required=True, metavar='ID')
    add_root.add_argument("--root", dest="root_path", required=True, metavar='PATH')
    add_root.add_argument("--architect-node", required=True, metavar='NODE')
    add_root.add_argument("--downstream", action="append", default=[], metavar='ID')
    add_root.set_defaults(handler=_chart_add_root)
    remove_root = chart_commands.add_parser("remove-root")
    remove_root.add_argument("--declared-roots", required=True, metavar='FILE')
    remove_root.add_argument("--bus-id", required=True, metavar='ID')
    remove_root.set_defaults(handler=_chart_remove_root)
    chart_timings = chart_commands.add_parser("timings")
    chart_timings.add_argument("--root", required=True, metavar="ROOT")
    chart_timings.add_argument("--command", dest="timing_command", metavar="C")
    chart_timings.add_argument("--since", metavar="ISO")
    chart_timings.set_defaults(handler=_chart_timings)

    survey = commands.add_parser("survey")
    survey.add_argument("--declared-roots", required=True, metavar='FILE')
    survey.add_argument("--search-path", dest="search_paths", action="append", default=[], metavar='PATH')
    survey.add_argument("--hooks", dest="hooks_path", metavar='PATH')
    survey.add_argument("--targets", dest="targets_paths", action="append", default=[], metavar='PATH')
    survey.add_argument("--json", action="store_true")
    survey.set_defaults(handler=_survey)

    seat = commands.add_parser("seat")
    seat_commands = seat.add_subparsers(dest="seat_command", required=True)
    add = seat_commands.add_parser("add")
    for option, metavar in (("root", "ROOT"), ("home", "PATH"), ("source", "PATH"),
            ("gateway-config", "PATH"), ("codex-config", "PATH"),
            ("transport", "TRANSPORT"), ("coordinator", "NODE"), ("repo", "REPO")):
        add.add_argument("--" + option, required=True, metavar=metavar)
    add.add_argument("--mode", choices=("desktop", "cli"), default="desktop")
    add.add_argument("--node", metavar="NODE")
    add.add_argument("--profile", metavar="PROFILE")
    add.add_argument("--codex-executable", metavar="EXE")
    add.add_argument("--codex-hooks", metavar="PATH")
    add.add_argument("--warm-build-script", metavar="FILE")
    add.add_argument("--rehome", action="store_true")
    add.set_defaults(handler=_seat_add, artifact_schema_version=1)
    remove = seat_commands.add_parser("remove")
    remove.add_argument("--root", required=True, metavar="ROOT")
    remove.add_argument("--home", required=True, metavar="PATH")
    remove.set_defaults(handler=_seat_remove, artifact_schema_version=1)
    board = seat_commands.add_parser("board")
    board.add_argument("--root", metavar="ROOT", required=True)
    board.add_argument("--as", metavar="NODE", dest="actor", required=True)
    board.add_argument("--workspace", metavar="PATH", required=True)
    board.add_argument("--session", metavar="SESSION", required=True)
    board.add_argument("--idempotency-key", metavar="KEY", required=True)
    board.add_argument("--take-over", action="store_true")
    board.set_defaults(handler=_seat_board, artifact_schema_version=1)
    teardown = seat_commands.add_parser("teardown")
    teardown.add_argument("--root", required=True)
    teardown.add_argument("--as", dest="actor", required=True, metavar='NODE')
    teardown.add_argument("--home", required=True, metavar='HOME')
    teardown.add_argument("--session", required=True, metavar='SESSION')
    teardown.add_argument("--repo", required=True, metavar='REPO')
    teardown.add_argument("--doc", required=True, metavar='DOC')
    teardown.add_argument("--idempotency-key", required=True, metavar='KEY')
    teardown.set_defaults(handler=_seat_teardown, artifact_schema_version=1)
    migrate = seat_commands.add_parser("migrate")
    migrate.add_argument("--root", metavar="ROOT", required=True)
    migrate.add_argument("--as", metavar="NODE", dest="actor", required=True)
    migrate.add_argument("--workspace", metavar="PATH", required=True)
    migrate.add_argument("--idempotency-key", metavar="KEY", required=True)
    migrate.add_argument("--coordinator", metavar="NODE")
    migrate.set_defaults(handler=_seat_migrate, artifact_schema_version=1)
    retire = seat_commands.add_parser("retire")
    retire.add_argument("--root", required=True, metavar="ROOT")
    retire.add_argument("--apply", action="store_true")
    retire.set_defaults(handler=_seat_retire, artifact_schema_version=1)

    hook = commands.add_parser("hook")
    hook_commands = hook.add_subparsers(dest="hook_command", required=True)
    hook_relay = hook_commands.add_parser("relay", help=argparse.SUPPRESS, floati_public=False)
    from .claude_hook_relay import add_relay_arguments
    add_relay_arguments(hook_relay)
    hook_relay.set_defaults(direct_handler=_hook_relay)
    hook_install = hook_commands.add_parser("install")
    hook_install.add_argument("--harness", choices=("cursor", "codex", "zcode", "claude"), required=True)
    hook_install.add_argument("--root", required=True)
    hook_install.add_argument("--as", dest="actor", metavar="NODE")
    hook_install.add_argument("--workspace")
    hook_install.add_argument("--prepare-only", action="store_true")
    hook_install.add_argument("--runtime")
    hook_install.add_argument("--hooks", "--settings")
    hook_install.add_argument("--destination")
    hook_install.add_argument("--hook-timeout-seconds", type=int)
    hook_install.add_argument("--wait-deadline-seconds", type=int)
    hook_install.add_argument("--acknowledge-stop-hook-change")
    hook_install.add_argument("--t3-gates")
    hook_install.add_argument("--confirm")
    hook_install.set_defaults(handler=_hook_install)
    hook_uninstall = hook_commands.add_parser("uninstall")
    hook_uninstall.add_argument("--harness", choices=("cursor", "zcode", "claude"), required=True)
    hook_uninstall.add_argument("--hooks", "--settings")
    hook_uninstall.add_argument("--root")
    hook_uninstall.add_argument("--as", dest="actor", metavar="NODE")
    hook_uninstall.add_argument("--workspace")
    hook_uninstall.add_argument("--runtime")
    hook_uninstall.set_defaults(handler=_hook_uninstall)

    wake = commands.add_parser("wake")
    wake_commands = wake.add_subparsers(dest="wake_command", required=True)
    wake_pause = wake_commands.add_parser(
        "pause",
        floati_mcp_exposure="governed",
        floati_mcp_required=("idempotency_key",),
    )
    _add_wake_identity(wake_pause)
    wake_pause.add_argument("--idempotency-key", metavar='KEY')
    wake_pause.set_defaults(handler=_wake_pause)
    wake_resume = wake_commands.add_parser(
        "resume",
        floati_mcp_exposure="governed",
        floati_mcp_required=("idempotency_key",),
    )
    _add_wake_identity(wake_resume)
    wake_resume.add_argument("--idempotency-key", metavar='KEY')
    wake_resume.set_defaults(handler=_wake_resume)
    wake_status = wake_commands.add_parser("status")
    _add_wake_identity(wake_status)
    wake_status.set_defaults(handler=_wake_status)
    wake_arm = wake_commands.add_parser("arm")
    _add_wake_identity(wake_arm)
    wake_arm.add_argument("--workspace", required=True)
    wake_arm.add_argument("--idempotency-key", required=True, metavar='KEY')
    wake_arm.add_argument("--take-over", action="store_true")
    wake_arm.set_defaults(handler=_wake_arm)

    wake_wait = wake_commands.add_parser("wait")
    wake_wait.add_argument("--harness", choices=("cursor", "zcode", "claude"), required=True)
    wake_wait.add_argument("--root", required=True)
    wake_wait.add_argument("--as", dest="actor", required=True, metavar="NODE")
    wake_wait.add_argument("--runtime", required=True)
    wake_wait.add_argument(
        "--deadline-seconds", type=float, default=1500.0, metavar="N"
    )
    wake_wait.add_argument(
        "--hook-timeout-seconds", type=float, default=1800.0, metavar="N"
    )
    wake_wait.add_argument("--poll-seconds", type=float, default=3.0, metavar="N")
    wake_wait.add_argument("--loop-limit", type=int, default=None, metavar="N")
    wake_wait.set_defaults(direct_handler=_wake_wait)

    wake_daemon = wake_commands.add_parser("daemon")
    daemon_commands = wake_daemon.add_subparsers(
        dest="wake_daemon_command", required=True
    )
    daemon_consent = daemon_commands.add_parser("consent")
    _add_wake_daemon_identity(daemon_consent)
    daemon_consent.add_argument("--min-poll-seconds", type=int, required=True, metavar='N')
    daemon_consent.add_argument("--max-poll-seconds", type=int, required=True, metavar='N')
    daemon_consent.add_argument("--max-backoff-seconds", type=int, required=True, metavar='N')
    daemon_consent.add_argument("--activation-epoch", type=int, required=True, metavar='N')
    daemon_consent.set_defaults(handler=_wake_daemon_consent)

    daemon_bind = daemon_commands.add_parser("bind")
    _add_wake_daemon_identity(daemon_bind)
    daemon_bind.add_argument("--session", required=True)
    daemon_bind.add_argument("--workspace", required=True)
    daemon_bind.add_argument("--executable", required=True, metavar='EXE')
    daemon_bind.add_argument("--binding-epoch", type=int, required=True, metavar='N')
    daemon_bind.add_argument(
        "--yes", action="store_true",
        help="consent to the turn-costing resume probe without the interactive ask",
    )
    _add_zcode_executable_declarations(daemon_bind)
    daemon_bind.set_defaults(handler=_wake_daemon_bind)

    for operation, handler in (
        ("install", _wake_daemon_install),
        ("start", _wake_daemon_start),
        ("status", _wake_daemon_status),
        ("stop", _wake_daemon_stop),
        ("remove", _wake_daemon_remove),
        ("revoke", _wake_daemon_revoke),
    ):
        daemon_operation = daemon_commands.add_parser(operation)
        _add_wake_daemon_identity(daemon_operation)
        daemon_operation.set_defaults(handler=handler)

    daemon_serve = daemon_commands.add_parser(
        "serve", help=argparse.SUPPRESS, floati_public=False
    )
    _add_wake_daemon_identity(daemon_serve)
    daemon_serve.add_argument("--activation-epoch", type=int, required=True, metavar='N')
    _add_zcode_executable_declarations(daemon_serve)
    daemon_serve.set_defaults(handler=_wake_daemon_serve)

    from .uninstall import register_cli as register_uninstall

    register_uninstall(commands)


def register_legacy_workspace_options(
    register: argparse.ArgumentParser, retire: argparse.ArgumentParser
) -> None:
    """Bind the existing public verbs to the B2 composition contract."""

    register.add_argument("--create-workspace", action="store_true")
    register.set_defaults(handler=_register_node)
    retire.set_defaults(handler=_retire_node)
