# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow definition lifecycle endpoints (CRUD, commit, validate, duplicate)."""

import asyncio
import json
import logging
import re
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

# Outcome vocabulary shared with the worker runtime (framework-free module):
# validation and execution must agree on legal source_outcome values.
from apps.worker.flow_graph_runtime import (
    CASE_OUTCOME_PREFIX,
    DEFAULT_LOOP_MAX_ITERATIONS,
    OUTCOME_BRANCH_ERROR,
    OUTCOME_DONE,
    OUTCOME_ELSE,
    OUTCOME_ITERATE,
    OUTCOME_MAX_ITERATIONS,
    OUTCOME_SET_VARS_ERROR,
    OUTCOME_SUCCESS,
)
from packages.core.approval_providers import validate_external_approval
from packages.core.enums import (
    BranchMode,
    FlowGraphNodeType,
    InterfaceProblemSeverity,
    LoopBodyFailurePolicy,
    LoopMode,
    ParallelIterationFailurePolicy,
    SyncMode,
)
from packages.core.flow_definition import graph_size_error
from packages.core.step_handlers import registry as step_handler_registry
from packages.core.step_handlers.registry import (
    handler_run_timeout_seconds,
    has_node_scoped_state,
    is_container_backed_handler,
)
from packages.core.targeting import role_member_selectors
from packages.core.templates import contains_jinja, env_file_refs_error, find_env_file_refs
from packages.core.time_window import (
    TIME_WINDOW_FIELD_TYPE,
    WAIT_WINDOW_HANDLER,
    WINDOW_INPUT_PARAM,
)

from ...audit import emit_audit_log, entity_to_dict, get_actor_info
from ...auth import CurrentPrincipal
from ...db import get_db
from ...draft_revision import compute_draft_revision
from ...models import (
    FlowDefinition as FlowDefinitionModel,
    FlowDefinitionVersion as FlowDefinitionVersionModel,
    GitRepository as GitRepositoryModel,
    Run as RunModel,
    Schedule as ScheduleModel,
    WebhookEndpoint as WebhookEndpointModel,
)
from ...schemas import (
    AUTH_ERROR_RESPONSES,
    MAX_DECISION_OPTIONS,
    PROTECTED_EXPRESSION_HELPER_RE,
    STEP_TRANSPORT_PATTERN,
    ErrorDetail,
    FlowCommitRequest,
    FlowCommitResponse,
    FlowDefinition,
    FlowDefinitionCreate,
    FlowDefinitionListItem,
    FlowDeleteConflictDetail,
    FlowDeleteConflictResponse,
    FlowDeleteReference,
    FlowEgressPolicy,
    FlowGraphDefinition,
    FlowGraphStats,
    FlowLaunchContract,
    FlowManualRunsUpdate,
    FlowNetworkPolicy,
    FlowOutputDefinition,
    FlowPinUpdate,
    FlowRunLimits,
    FlowValidation,
    FlowYamlApplyRequest,
    FlowYamlCheck,
    FlowYamlCheckRequest,
    FlowYamlIssue,
    GitPushStatus,
    InterfaceGraph,
    _collect_roles_from_interface_graph,
    edge_ref,
)
from ...services.egress_admission import (
    CONTAINER_ADMISSION_FIELDS,
    RUN_CONTAINER_HOST_ACCESS_FIELDS,
    has_active_network_policy,
    host_access_attachment_error,
    is_container_admission_node,
    is_enabled_host_access_value,
    iter_run_container_egress_params,
    iter_run_container_nodes,
    node_config_violations,
    step_egress_rule_errors,
    step_egress_widenings,
    step_target_errors,
    step_target_warnings,
    undeclared_container_options,
    unknown_step_handlers,
    unsupported_step_targets,
)
from ...services.flow_interface import compile_interface_graph, get_registry
from ...services.flow_outputs import get_flow_output_definitions
from ...services.flow_serializer import (
    definition_diff_details,
    fold_step_config_into_params,
    serialize_flow_definition,
)
from ...services.flow_versioning import (
    build_persisted_draft_state,
    commit_flow_draft_snapshot,
    host_access_attachment_publication_steps,
    load_draft_attachment_hash_inputs_by_flow,
    load_version_attachment_hash_inputs_by_version,
)
from ...services.shared_org import resolve_shared_org_id
from ...soft_delete import DELETED_ONLY, INCLUDE_DELETED, deleted_filter
from ...tenancy_orm import is_shared_org_row
from ...utils import generate_unique_name
from ._shared import (
    FLOW_DELETE_CONFLICT_RESPONSE,
    FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
    FLOW_LAYOUT_CONFLICT_RESPONSE,
    _build_git_section,
    _delete_flow_layout_owner_or_raise,
    _ensure_flow_api_mutable,
    _sanitize_attachment_archive_name,
    _upsert_flow_layout_owner_or_raise,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/flows", tags=["flows"])

FLOW_AUDIT_FIELDS = [
    "id",
    "name",
    "version",
    "description",
    "tags",
    "pinned",
    "manual_runs_enabled",
    "committed_version",
]
# The graph itself is too large to snapshot, but its digest still makes an
# edit visible as a change in the audit entry.
FLOW_AUDIT_SNAPSHOT_FIELDS = [*FLOW_AUDIT_FIELDS, "definition_json"]
FLOW_AUDIT_DIGEST_FIELDS = ("definition_json",)

_RUN_FLOW_HANDLER = "flow.run"
_RUN_CONTAINER_HOST_ACCESS_FIELDS = RUN_CONTAINER_HOST_ACCESS_FIELDS
# Shared with schemas._validate_condition_expression — one denylist, no drift.
_PROTECTED_NESTED_FLOW_REF_RE = PROTECTED_EXPRESSION_HELPER_RE
_STEP_TRANSPORT_RE = re.compile(STEP_TRANSPORT_PATTERN)


_is_enabled_host_access_value = is_enabled_host_access_value


def _run_container_host_access_violations(definition_json: dict[str, Any]) -> list[str]:
    """List flow nodes that set admin-only run_container host access options."""
    graph = definition_json.get("graph")
    if not isinstance(graph, dict):
        return []
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return []

    violations: list[str] = []
    for node in nodes:
        if not isinstance(node, dict) or not is_container_admission_node(node):
            continue
        params = node.get("params")
        if not isinstance(params, dict):
            continue
        fields = sorted(
            field
            for field in _RUN_CONTAINER_HOST_ACCESS_FIELDS
            if field in params and _is_enabled_host_access_value(field, params[field])
        )
        if fields:
            label = node.get("name") or node.get("id") or "unknown"
            violations.append(f"{label}: {', '.join(fields)}")
    return violations


def _run_container_config_violations(definition_json: dict[str, Any]) -> list[str]:
    """List nodes whose node.config admission refuses (see ``node_config_violations``)."""
    return node_config_violations(definition_json)


_has_active_network_policy = has_active_network_policy


_iter_run_container_nodes = iter_run_container_nodes
_iter_run_container_egress_params = iter_run_container_egress_params


_step_egress_rule_errors = step_egress_rule_errors
_step_egress_widenings = step_egress_widenings


def _ensure_run_container_egress_authorized(
    definition_json: dict[str, Any],
    principal: CurrentPrincipal,
) -> None:
    """Validate step-level egress params and reject non-admin widening.

    Grammar errors are a 400 for everyone (enforcement would fail closed on
    them anyway); widening beyond ``definition_json["network_policy"]`` is a
    403 unless the principal holds the admin role.
    """
    egress_nodes = _iter_run_container_egress_params(definition_json)
    # A restrictive flow-level policy governs every container step, including
    # the ones that declare no egress params of their own — so the
    # host-access conflict below must consider them too. Checking only
    # self-declaring nodes left the common shape (policy on the flow, plain
    # steps underneath) unguarded at save, and the author learned about it
    # only when a run failed at dispatch.
    # Parsed once and kept: the widening check below needs the same model, and
    # validating twice meant two identical try/except blocks raising the same
    # 400 — one of which could drift out of step with the other.
    raw_flow_policy = definition_json.get("network_policy")
    flow_policy: FlowNetworkPolicy | None = None
    flow_policy_restricts = False
    if isinstance(raw_flow_policy, dict):
        try:
            flow_policy = FlowNetworkPolicy.model_validate(raw_flow_policy)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"flow network_policy is invalid: {exc}"
            ) from exc
        flow_policy_restricts = _has_active_network_policy(flow_policy)
    host_access_nodes = (
        _iter_run_container_nodes(definition_json) if flow_policy_restricts else egress_nodes
    )
    if not egress_nodes and not host_access_nodes:
        return

    grammar_errors: list[str] = []
    for label, params in egress_nodes:
        grammar_errors.extend(_step_egress_rule_errors(label, params))
    if grammar_errors:
        raise HTTPException(
            status_code=400,
            detail="container.run egress rules are invalid: " + "; ".join(grammar_errors),
        )

    # An egress policy cannot be enforced on a container that also takes
    # host-access options (host/custom network, docker socket, privileged,
    # host pid, extra mounts) or disables networking outright — those either
    # bypass the policy network or make it meaningless. Reject the combination
    # at save time (a 400 for everyone) rather than only at run dispatch, so
    # authors learn immediately. Mirrors the wheel's own validate_config.
    conflicts: list[str] = []
    for label, params in host_access_nodes:
        fields = sorted(
            field
            for field in _RUN_CONTAINER_HOST_ACCESS_FIELDS
            if _is_enabled_host_access_value(field, params.get(field))
        )
        if params.get("network_disabled") is True:
            fields.append("network_disabled")
        if fields:
            conflicts.append(f"{label}: {', '.join(fields)}")
    if conflicts:
        raise HTTPException(
            status_code=400,
            detail=(
                "container.run egress policies cannot be combined with host-access "
                "options or network_disabled: " + "; ".join(conflicts)
            ),
        )

    if principal.has_role("admin"):
        return

    flow_egress = flow_policy.egress if flow_policy is not None else FlowEgressPolicy()
    widenings: list[str] = []
    for label, params in egress_nodes:
        widenings.extend(_step_egress_widenings(label, params, flow_egress))
    if widenings:
        raise HTTPException(
            status_code=403,
            detail=(
                "container.run egress widening beyond the flow network policy "
                "is restricted to admins: " + "; ".join(widenings)
            ),
        )


def _has_active_run_limits(limits: FlowRunLimits) -> bool:
    """True when at least one admission limit is actually set.

    ``window_seconds`` alone is inert (it only scales ``max_runs_per_window``),
    so a payload carrying nothing but defaults is treated as "no limits" and
    is not persisted.
    """
    return bool(limits.max_concurrent_runs or limits.max_runs_per_window or limits.cooldown_seconds)


def _ensure_run_container_uses_params_only(definition_json: dict[str, Any]) -> None:
    """Reject run_container definitions that rely on unsupported node.config."""
    violations = _run_container_config_violations(definition_json)
    if not violations:
        return

    raise HTTPException(
        status_code=400,
        detail=(
            "container steps take their options from params only "
            "(container.run no longer supports node.config values), and other "
            "steps take no container options; move them into params, or remove "
            "them where the step's handler does not take them, for: " + "; ".join(violations)
        ),
    )


def _ensure_known_step_handlers(definition_json: dict[str, Any]) -> None:
    """Refuse steps with an unknown handler, or options or targets their handler does not take.

    Container admission asks the local handler registry whether a step
    launches a container; for an unknown handler it cannot tell, so authoring
    paths fail closed rather than store what a worker with the wheel would
    run unadmitted. A container option the step's handler does not declare
    does nothing but fail the step at dispatch, so it is refused too, and so
    is a target the handler says it does not take (IP targets, or a second
    target role; see ``step_target_errors``). Stored flows stay readable;
    only a new save is refused.
    """
    unknown = unknown_step_handlers(definition_json)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail="Unknown step handlers (not installed on this API): " + "; ".join(unknown),
        )
    undeclared = undeclared_container_options(definition_json)
    if undeclared:
        raise HTTPException(
            status_code=400,
            detail="Container options the step's handler does not take: " + "; ".join(undeclared),
        )
    unsupported = unsupported_step_targets(definition_json)
    if unsupported:
        raise HTTPException(
            status_code=400,
            detail="Targets the step's handler does not take: " + "; ".join(unsupported),
        )


def _ensure_no_env_file_refs(definition_json: dict[str, Any]) -> None:
    """Reject flow definitions that call the platform-only ``env()``/``file()`` helpers.

    Flows are organization content; the run resolver refuses both helpers
    anyway, so this only turns a later run failure into a clear 422 now.
    """
    found = find_env_file_refs(definition_json, "definition")
    if found:
        raise HTTPException(status_code=422, detail=env_file_refs_error(found))


def _ensure_run_container_host_access_authorized(
    definition_json: dict[str, Any],
    principal: CurrentPrincipal,
) -> None:
    """Reject non-admin attempts to persist high-risk run_container options."""
    if principal.has_role("admin"):
        return

    violations = _run_container_host_access_violations(definition_json)
    if not violations:
        return

    raise HTTPException(
        status_code=403,
        detail=("container host-access options are restricted to admins: " + "; ".join(violations)),
    )


def _scan_protected_nested_flow_refs(obj: object, *, path: str) -> list[str]:
    """Return paths containing helpers that must not be persisted into child run inputs."""
    violations: list[str] = []
    if isinstance(obj, str):
        if _PROTECTED_NESTED_FLOW_REF_RE.search(obj):
            violations.append(path)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            violations.extend(_scan_protected_nested_flow_refs(value, path=f"{path}.{key}"))
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            violations.extend(_scan_protected_nested_flow_refs(value, path=f"{path}[{idx}]"))
    return violations


def _is_static_required_field(field: Any) -> bool:
    return (
        bool(getattr(field, "required", False))
        and getattr(field, "default_value", None) is None
        and getattr(field, "visible_when", None) is None
        and getattr(field, "enabled_when", None) is None
        and getattr(field, "required_when", None) is None
    )


# Budget for the nested-flow cycle check: distinct child flow versions loaded
# per request, and how deep the nesting may go.
_NESTED_FLOW_CHECK_MAX_DEFINITIONS = 256
_NESTED_FLOW_CHECK_MAX_DEPTH = 32


class _NestedFlowCheckTooLarge(Exception):
    """The nested-flow graph exceeds the cycle check's budget."""


@dataclass
class _NestedFlowWalk:
    """Per-request state shared by the nested-flow cycle checks.

    ``resolved`` maps a reference (child flow id, requested version) to the
    loaded ``((flow_id, version), definition)``, or ``None`` when it does not
    resolve, so each reference is queried at most once. ``explored`` maps a
    fully explored flow version to what its subtree reaches, so later visits
    skip it.
    """

    resolved: dict[tuple[UUID, int | None], tuple[tuple[UUID, int], dict[str, Any]] | None] = (
        dataclass_field(default_factory=dict)
    )
    explored: dict[tuple[UUID, int], "_NestedFlowSubtree"] = dataclass_field(default_factory=dict)


@dataclass
class _NestedFlowSubtree:
    """What one flow version's nested-flow subtree reaches.

    ``reached`` holds the flow ids below it; ``height`` counts the nesting
    levels of its longest chain, the flow version itself included.
    """

    reached: frozenset[UUID]
    height: int


@dataclass
class _NestedFlowBelow:
    """Accumulates the children of one definition while it is explored."""

    reached: set[UUID] = dataclass_field(default_factory=set)
    height: int = 0

    def subtree(self) -> _NestedFlowSubtree:
        return _NestedFlowSubtree(reached=frozenset(self.reached), height=self.height + 1)


def _check_explored_subtree(subtree: _NestedFlowSubtree, ancestry: tuple[UUID, ...]) -> bool:
    """Reuse an explored subtree under ``ancestry``: True when it loops back.

    Raises :class:`_NestedFlowCheckTooLarge` when the subtree would nest past
    the depth limit from here, as a fresh walk would.
    """
    if len(ancestry) + subtree.height > _NESTED_FLOW_CHECK_MAX_DEPTH:
        raise _NestedFlowCheckTooLarge
    return not subtree.reached.isdisjoint(ancestry)


async def _definition_has_nested_flow_cycle(
    db: AsyncSession,
    *,
    definition_json: dict[str, Any],
    ancestry: tuple[UUID, ...],
    walk: _NestedFlowWalk,
    below: _NestedFlowBelow | None = None,
) -> bool:
    """Return True when committed nested-flow references loop back to an ancestor.

    Records the flow ids reachable from ``definition_json``, and the height of
    its children's subtrees, in ``below``. Raises
    :class:`_NestedFlowCheckTooLarge` past the walk budget.
    """
    graph = definition_json.get("graph")
    if not isinstance(graph, dict):
        return False

    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return False

    for node in nodes:
        if not isinstance(node, dict) or node.get("handler") != _RUN_FLOW_HANDLER:
            continue

        config = node.get("config") if isinstance(node.get("config"), dict) else {}
        params = node.get("params") if isinstance(node.get("params"), dict) else {}
        settings = {**config, **params}

        raw_child_flow_id = settings.get("flow_id")
        raw_version = settings.get("version")
        if not isinstance(raw_child_flow_id, str) or not raw_child_flow_id.strip():
            continue
        if raw_version is not None and (
            isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1
        ):
            continue

        try:
            child_flow_id = UUID(raw_child_flow_id)
        except ValueError:
            continue

        if child_flow_id in ancestry:
            return True

        ref = (child_flow_id, raw_version)
        if ref not in walk.resolved:
            if len(walk.resolved) >= _NESTED_FLOW_CHECK_MAX_DEFINITIONS:
                raise _NestedFlowCheckTooLarge
            walk.resolved[ref] = await _resolve_nested_flow_ref(db, child_flow_id, raw_version)
        entry = walk.resolved[ref]
        if entry is None:
            continue
        key, child_definition = entry

        subtree = walk.explored.get(key)
        if subtree is None:
            if len(ancestry) >= _NESTED_FLOW_CHECK_MAX_DEPTH:
                raise _NestedFlowCheckTooLarge
            child_below = _NestedFlowBelow()
            if await _definition_has_nested_flow_cycle(
                db,
                definition_json=child_definition,
                ancestry=(*ancestry, child_flow_id),
                walk=walk,
                below=child_below,
            ):
                return True
            subtree = child_below.subtree()
            walk.explored[key] = subtree
        elif _check_explored_subtree(subtree, ancestry):
            # Already explored from another path: it loops back if anything it
            # reaches is an ancestor on this path.
            return True

        if below is not None:
            below.reached.add(child_flow_id)
            below.reached.update(subtree.reached)
            below.height = max(below.height, subtree.height)

    return False


async def _resolve_nested_flow_ref(
    db: AsyncSession, child_flow_id: UUID, version: int | None
) -> tuple[tuple[UUID, int], dict[str, Any]] | None:
    """Load the committed definition a nested-flow reference points at, or ``None``."""
    child_flow = (
        await db.execute(
            select(FlowDefinitionModel).where(
                FlowDefinitionModel.id == child_flow_id,
                FlowDefinitionModel.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if child_flow is None:
        return None
    try:
        version_to_load, child_definition = await _load_committed_definition(
            db,
            child_flow,
            version=version,
        )
    except HTTPException:
        return None
    return (child_flow.id, version_to_load), child_definition


async def _validate_run_flow_node(
    db: AsyncSession,
    *,
    parent_flow: FlowDefinitionModel,
    parent_definition: dict[str, Any] | None = None,
    node: dict[str, Any],
    walk: _NestedFlowWalk,
) -> tuple[list[str], list[str]]:
    """Check a flow.run node. *parent_definition* is the parent's definition
    being validated (its form names the roles a mapping may use); the stored
    draft when left out."""
    errors: list[str] = []
    warnings: list[str] = []

    node_id = str(node.get("id") or "unknown")
    label = str(node.get("name") or node_id)
    raw_config = node.get("config")
    raw_params = node.get("params")
    config: dict[str, Any] = raw_config if isinstance(raw_config, dict) else {}
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    settings = {**config, **params}

    protected_paths: list[str] = []
    if "run_name" in settings:
        protected_paths.extend(
            _scan_protected_nested_flow_refs(settings.get("run_name"), path="run_name")
        )
    if "field_mappings" in settings:
        protected_paths.extend(
            _scan_protected_nested_flow_refs(
                settings.get("field_mappings"),
                path="field_mappings",
            )
        )
    for path in protected_paths:
        errors.append(f"Node '{label}' ({node_id}): {path} may not use secret(), env(), or file()")
    if "input_mappings" in settings:
        errors.append(
            f"Node '{label}' ({node_id}): input_mappings is no longer supported; "
            "configure field_mappings"
        )

    raw_child_flow_id = settings.get("flow_id")
    raw_child_flow_name = settings.get("flow_name")
    has_id = isinstance(raw_child_flow_id, str) and raw_child_flow_id.strip()
    has_name = isinstance(raw_child_flow_name, str) and raw_child_flow_name.strip()
    if has_id and has_name:
        errors.append(
            f"Node '{label}' ({node_id}): provide either child flow_id or flow_name, not both"
        )
        return errors, warnings
    if not has_id and not has_name:
        errors.append(f"Node '{label}' ({node_id}): child flow_id or flow_name is required")
        return errors, warnings

    child_flow: FlowDefinitionModel | None = None
    if has_name:
        # Name references resolve at launch time (portable across imports, where
        # UUIDs are assigned by the target instance). At commit time the child
        # may legitimately not exist yet — e.g. bundles imported in an order
        # where the parent lands first — so an unresolved name only warns.
        # Scope resolution to the orgs the child may legally execute from —
        # the parent flow's own org plus the designated shared org (preferring
        # own-org matches) — so a same-named flow in an unrelated org can
        # never satisfy or shadow the reference.
        allowed_org_ids = [parent_flow.org_id]
        shared_org_id = await resolve_shared_org_id(db, exclude_org_id=parent_flow.org_id)
        if shared_org_id is not None:
            allowed_org_ids.append(shared_org_id)
        child_flow = (
            await db.execute(
                select(FlowDefinitionModel)
                .where(
                    FlowDefinitionModel.name == str(raw_child_flow_name).strip(),
                    FlowDefinitionModel.deleted_at.is_(None),
                    FlowDefinitionModel.org_id.in_(allowed_org_ids),
                )
                .order_by(
                    (FlowDefinitionModel.org_id == parent_flow.org_id).desc(),
                    FlowDefinitionModel.version.desc(),
                    FlowDefinitionModel.created_at.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if child_flow is None:
            warnings.append(
                f"Node '{label}' ({node_id}): child flow named "
                f"'{str(raw_child_flow_name).strip()}' not found; the name is resolved "
                "when the step runs"
            )
            return errors, warnings
        # Resolved name references get the full contract validation below,
        # exactly like id references — the mappings must match the child
        # either way.
        child_flow_id = child_flow.id
    else:
        try:
            child_flow_id = UUID(raw_child_flow_id)
        except ValueError:
            errors.append(f"Node '{label}' ({node_id}): child flow_id is not a valid UUID")
            return errors, warnings

    if child_flow_id == parent_flow.id:
        errors.append(f"Node '{label}' ({node_id}): a flow may not directly run itself")

    raw_version = settings.get("version")
    if raw_version is not None and (
        isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1
    ):
        errors.append(f"Node '{label}' ({node_id}): child version must be a positive integer")
        return errors, warnings

    if child_flow is None:
        child_flow = (
            await db.execute(
                select(FlowDefinitionModel).where(
                    FlowDefinitionModel.id == child_flow_id,
                    FlowDefinitionModel.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if child_flow is None:
        errors.append(f"Node '{label}' ({node_id}): child flow not found")
        return errors, warnings

    try:
        _version, definition_json = await _load_committed_definition(
            db,
            child_flow,
            version=raw_version,
        )
    except HTTPException as exc:
        errors.append(f"Node '{label}' ({node_id}): {exc.detail}")
        return errors, warnings

    try:
        contract = _compile_contract_from_definition(definition_json)
    except HTTPException as exc:
        errors.append(f"Node '{label}' ({node_id}): {exc.detail}")
        return errors, warnings

    # The step polls the child until it ends and cancels it when the step's own
    # time limit runs out. A child that waits for a maintenance window can
    # wait for days.
    if settings.get("wait_for_completion", True) is not False and _has_wait_window_node(
        definition_json
    ):
        warnings.append(
            f"Node '{label}' ({node_id}): child flow '{child_flow.name}' waits for a "
            "maintenance window. This step waits for the child and cancels it when the "
            "step's timeout runs out: set the step's timeout longer than the longest wait, "
            "or turn off waiting for completion"
        )

    if child_flow_id != parent_flow.id:
        ancestry = (parent_flow.id, child_flow_id)
        child_key = (child_flow.id, _version)
        walk.resolved.setdefault((child_flow_id, raw_version), (child_key, definition_json))
        subtree = walk.explored.get(child_key)
        try:
            if subtree is None:
                below = _NestedFlowBelow()
                has_cycle = await _definition_has_nested_flow_cycle(
                    db,
                    definition_json=definition_json,
                    ancestry=ancestry,
                    walk=walk,
                    below=below,
                )
                if not has_cycle:
                    walk.explored[child_key] = below.subtree()
            else:
                has_cycle = _check_explored_subtree(subtree, ancestry[:-1])
        except _NestedFlowCheckTooLarge:
            errors.append(
                f"Node '{label}' ({node_id}): child flow '{child_flow.name}' nests too many "
                f"flows to check for cycles (limit {_NESTED_FLOW_CHECK_MAX_DEFINITIONS} flow "
                f"versions, {_NESTED_FLOW_CHECK_MAX_DEPTH} levels)"
            )
        else:
            if has_cycle:
                errors.append(
                    f"Node '{label}' ({node_id}): child flow '{child_flow.name}' creates an indirect nested-flow cycle"
                )

    field_mappings = settings.get("field_mappings")
    if not isinstance(field_mappings, dict):
        errors.append(f"Node '{label}' ({node_id}): field_mappings is required")
        field_mappings = {}
    field_mapping_modes = {"default", "literal", "template"}
    for field_id, mapping in field_mappings.items():
        if not isinstance(field_id, str) or not field_id.strip():
            errors.append(f"Node '{label}' ({node_id}): field_mappings keys must be field ids")
            break
        if not isinstance(mapping, dict):
            errors.append(
                f"Node '{label}' ({node_id}): field_mappings.{field_id} must be an object"
            )
            continue
        mode = mapping.get("mode")
        if mode not in field_mapping_modes:
            errors.append(f"Node '{label}' ({node_id}): field_mappings.{field_id}.mode is invalid")
            continue
        if mode in {"literal", "template"} and "value" not in mapping:
            errors.append(
                f"Node '{label}' ({node_id}): field_mappings.{field_id}.value is required"
            )
        if mode == "template" and (
            not isinstance(mapping.get("value"), str) or not mapping.get("value").strip()
        ):
            errors.append(
                f"Node '{label}' ({node_id}): field_mappings.{field_id}.value must be a template string"
            )

    target_mappings = settings.get("target_mappings")
    if not isinstance(target_mappings, dict):
        errors.append(f"Node '{label}' ({node_id}): target_mappings is required")
        target_mappings = {}
    target_mapping_modes = {"child_default", "parent_role", "none"}

    if parent_definition is None:
        parent_definition = parent_flow.definition_json
    parent_target_roles = _collect_roles_from_interface_graph(
        parent_definition.get("form") if isinstance(parent_definition, dict) else None
    )
    for child_role, mapping in target_mappings.items():
        if not isinstance(child_role, str) or not child_role.strip():
            errors.append(f"Node '{label}' ({node_id}): target_mappings keys must be child roles")
            break
        if not isinstance(mapping, dict):
            errors.append(
                f"Node '{label}' ({node_id}): target_mappings.{child_role} must be an object"
            )
            continue
        mode = mapping.get("mode")
        if mode not in target_mapping_modes:
            errors.append(
                f"Node '{label}' ({node_id}): target_mappings.{child_role}.mode is invalid"
            )
            continue
        parent_role = mapping.get("parent_role_id")
        if mode == "parent_role" and (not isinstance(parent_role, str) or not parent_role.strip()):
            errors.append(
                f"Node '{label}' ({node_id}): target_mappings.{child_role}.parent_role_id is required"
            )
            continue
        if mode == "parent_role" and parent_role not in parent_target_roles:
            errors.append(
                f"Node '{label}' ({node_id}): target mapping for child role '{child_role}' "
                f"references undefined parent role '{parent_role}'"
            )

    if contract is not None:
        child_target_roles = {
            (field.role or field_id): field_id
            for field_id, field in contract.fields.items()
            if field.routes_to == "related_targets"
        }
        for field_id in field_mappings:
            if field_id not in contract.fields:
                errors.append(
                    f"Node '{label}' ({node_id}): field mapping references unknown child field "
                    f"'{field_id}'"
                )
        for child_role in target_mappings:
            if child_role not in child_target_roles:
                errors.append(
                    f"Node '{label}' ({node_id}): target mapping references unknown child role "
                    f"'{child_role}'"
                )

        for field_id, field in contract.fields.items():
            is_static_required = _is_static_required_field(field)
            has_child_default = getattr(field, "default_value", None) is not None

            if field.routes_to == "related_targets":
                role_name = field.role or field_id
                mapping = target_mappings.get(role_name)
                parent_mapped = isinstance(mapping, dict) and mapping.get("mode") == "parent_role"
                satisfies_required = parent_mapped or has_child_default
                if is_static_required and not satisfies_required:
                    errors.append(
                        f"Node '{label}' ({node_id}): required child target role "
                        f"'{role_name}' has no parent role mapping or child default"
                    )
                elif getattr(field, "required", False) and not satisfies_required:
                    warnings.append(
                        f"Node '{label}' ({node_id}): conditional child target role '{role_name}' "
                        "is required in some cases and will be checked when launched"
                    )
                continue

            mapping = field_mappings.get(field_id)
            mapped_value = isinstance(mapping, dict) and mapping.get("mode") in {
                "literal",
                "template",
            }
            satisfies_required = mapped_value or has_child_default
            if is_static_required and not satisfies_required:
                errors.append(
                    f"Node '{label}' ({node_id}): required child input '{field_id}' "
                    "has no literal/template mapping or child default"
                )
            elif getattr(field, "required", False) and not satisfies_required:
                warnings.append(
                    f"Node '{label}' ({node_id}): conditional child field '{field_id}' "
                    "is required in some cases and will be checked when launched"
                )

    return errors, warnings


#: The handler a node of these types runs. The engine knows them by type, and
#: the canvas fills the handler in, but a flow written by hand (a bundle, Git,
#: the YAML tab) may leave it out; the save stores it as the canvas would.
_IMPLIED_HANDLERS: dict[str, str] = {
    FlowGraphNodeType.APPROVAL.value: "control.approval",
    FlowGraphNodeType.DECISION.value: "control.decision",
    FlowGraphNodeType.PAUSE.value: "control.pause",
    FlowGraphNodeType.WAIT_WINDOW.value: WAIT_WINDOW_HANDLER,
}


def _graph_definition_json(graph: FlowGraphDefinition | None) -> dict[str, Any] | None:
    """Dump the request graph for storage.

    An empty canvas-note list is left out, so a graph without notes is stored
    exactly as it was before notes existed and its draft hash does not move.
    Approval, decision, pause and wait-window nodes without a handler get theirs.
    Settings under the deprecated ``config`` key are stored in ``params``
    (:func:`fold_step_config_into_params`).
    """
    if graph is None:
        return None
    dumped = graph.model_dump(mode="json")
    for node in dumped.get("nodes") or []:
        if not node.get("handler") and node.get("type") in _IMPLIED_HANDLERS:
            node["handler"] = _IMPLIED_HANDLERS[node["type"]]
        fold_step_config_into_params(node)
    if not dumped.get("annotations"):
        dumped.pop("annotations", None)
    return dumped


def _base_definition_json(request: FlowDefinitionCreate) -> dict[str, Any]:
    """The stored definition for a create or update request, before the form and outputs.

    Shared by create, update and the YAML preview, so the preview compares a
    committed version and the draft in exactly the shape a save stores.
    """
    return {
        "schema_version": 2,
        "graph": _graph_definition_json(request.graph),
        **(
            {"step_timeout_seconds": request.step_timeout_seconds}
            if request.step_timeout_seconds is not None
            else {}
        ),
        "execution_affinity": request.execution_affinity.value,
        "execution_worker": request.execution_worker,
        **(
            {"notification_templates": request.notification_templates.model_dump(exclude_none=True)}
            if request.notification_templates is not None
            and (request.notification_templates.title or request.notification_templates.body)
            else {}
        ),
        # Admission limits are omitted entirely when every limit is off, so an
        # unlimited flow's definition stays byte-identical to before.
        **(
            {"run_limits": request.run_limits.model_dump()}
            if request.run_limits is not None and _has_active_run_limits(request.run_limits)
            else {}
        ),
        # Same for the network policy: an all-defaults (open, no rules)
        # payload restricts nothing and is not persisted.
        **(
            {"network_policy": request.network_policy.model_dump()}
            if request.network_policy is not None
            and _has_active_network_policy(request.network_policy)
            else {}
        ),
    }


def _apply_interface_graph(
    definition_json: dict[str, Any],
    request: FlowDefinitionCreate,
    *,
    existing_definition: dict[str, Any] | None,
) -> None:
    """Store the form interface graph in ``definition_json``.

    The Flow Interface Builder authoring graph is versioned together with the
    flow by living inside ``definition_json["form"]``; the runtime
    contract is compiled on demand from it and never persisted. When the
    request omits the graph, the existing graph is carried forward so ordinary
    flow saves never wipe the form.
    """

    if request.form is not None:
        try:
            graph = InterfaceGraph.model_validate(request.form)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid interface graph: {exc}") from exc
        # viewport is editor-only pan/zoom state (see InterfaceGraph schema) and
        # is never persisted, so a pan/zoom never dirties the saved form.
        dumped = graph.model_dump(mode="json", exclude={"viewport"})
        # The form graph is written after the definition-wide scan has run, so
        # scan the new graph here: field defaults and note text alike.
        _ensure_no_env_file_refs({"form": dumped})
        definition_json["form"] = dumped
        return

    existing = (existing_definition or {}).get("form")
    if existing:
        definition_json["form"] = existing
        return

    definition_json["form"] = InterfaceGraph(nodes=[], edges=[]).model_dump(
        mode="json", exclude={"viewport"}
    )


def _apply_flow_outputs(
    definition_json: dict[str, Any],
    request: FlowDefinitionCreate,
    *,
    existing_definition: dict[str, Any] | None,
) -> None:
    """Store flow-level output definitions in ``definition_json``."""
    if request.outputs is not None:
        definition_json["outputs"] = {
            output_id: output_def.model_dump(mode="json")
            for output_id, output_def in request.outputs.items()
        }
        return

    existing = (existing_definition or {}).get("outputs")
    definition_json["outputs"] = existing if isinstance(existing, dict) else {}


def _compile_contract_from_definition(
    definition_json: dict[str, Any],
):
    graph_data = definition_json.get("form")
    if not isinstance(graph_data, dict) or not graph_data.get("nodes"):
        return None
    try:
        graph = InterfaceGraph.model_validate(graph_data)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid interface graph: {exc}") from exc
    contract, problems = compile_interface_graph(graph, get_registry())
    errors = [p.message for p in problems if p.severity == InterfaceProblemSeverity.ERROR]
    if errors:
        raise HTTPException(
            status_code=400,
            detail="Flow interface has compile errors: " + "; ".join(errors),
        )
    return contract


async def _load_committed_definition(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    *,
    version: int | None,
) -> tuple[int, dict[str, Any]]:
    version_to_load = version or flow.committed_version
    if version_to_load is None:
        raise HTTPException(status_code=400, detail="Flow has no committed version")
    record = (
        await db.execute(
            select(FlowDefinitionVersionModel).where(
                FlowDefinitionVersionModel.flow_id == flow.id,
                FlowDefinitionVersionModel.version == version_to_load,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise HTTPException(
            status_code=404,
            detail=f"Version {version_to_load} not found for flow {flow.id}",
        )
    definition_json = record.definition_json if isinstance(record.definition_json, dict) else {}
    return version_to_load, definition_json


async def _load_schedule_counts_by_flow(
    db: AsyncSession,
    flow_ids: Sequence[UUID],
) -> dict[UUID, int]:
    """Count the live schedules pointing at each flow.

    One grouped query for the whole page rather than a count per row: the
    list already costs one round trip and this is the second, whatever the
    number of flows.
    """
    if not flow_ids:
        return {}
    rows = (
        await db.execute(
            select(ScheduleModel.flow_id, func.count(ScheduleModel.id))
            .where(
                ScheduleModel.flow_id.in_(flow_ids),
                ScheduleModel.deleted_at.is_(None),
            )
            .group_by(ScheduleModel.flow_id)
        )
    ).all()
    return {flow_id: count for flow_id, count in rows if flow_id is not None}


async def _load_last_run_by_flow(
    db: AsyncSession,
    flow_ids: Sequence[UUID],
) -> dict[UUID, RunModel]:
    """Load the most recent run of each flow.

    Two statements rather than PostgreSQL's DISTINCT ON: a grouped max() for
    the newest timestamp per flow, then the rows at those timestamps. The
    second is an OR-of-AND over ``(flow_id, created_at)`` pairs, the same
    shape the committed-version load above uses and for the same reason - it
    is portable to the SQLite the test suite runs on, and both dialects plan
    it the same way. Keeping both as ordinary ORM selects also keeps them
    inside the session's org scoping rather than hiding one in a subquery.

    Two runs of one flow can share a created_at to the microsecond; the first
    row wins. Which of two simultaneous runs a list row names is not worth a
    tiebreak column.
    """
    if not flow_ids:
        return {}
    latest_rows = (
        await db.execute(
            select(RunModel.flow_id, func.max(RunModel.created_at))
            .where(RunModel.flow_id.in_(flow_ids), RunModel.deleted_at.is_(None))
            .group_by(RunModel.flow_id)
        )
    ).all()
    latest_pairs = [(flow_id, created_at) for flow_id, created_at in latest_rows if flow_id]
    if not latest_pairs:
        return {}

    runs = (
        (
            await db.execute(
                select(RunModel).where(
                    RunModel.deleted_at.is_(None),
                    or_(
                        *[
                            and_(
                                RunModel.flow_id == flow_id,
                                RunModel.created_at == created_at,
                            )
                            for flow_id, created_at in latest_pairs
                        ]
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    last_run_by_flow: dict[UUID, RunModel] = {}
    for run in runs:
        if run.flow_id is not None:
            last_run_by_flow.setdefault(run.flow_id, run)
    return last_run_by_flow


@router.get(
    "",
    response_model=list[FlowDefinitionListItem],
    responses=AUTH_ERROR_RESPONSES,
)
async def list_flows(
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = INCLUDE_DELETED,
    deleted_only: bool = DELETED_ONLY,
) -> list[FlowDefinitionListItem]:
    """List all flow definitions.

    By default, soft-deleted flows are hidden. ``include_deleted=true`` adds
    them; ``deleted_only=true`` lists only them.
    """
    query = (
        select(FlowDefinitionModel)
        .options(selectinload(FlowDefinitionModel.git_repo))
        .order_by(FlowDefinitionModel.name, FlowDefinitionModel.version.desc())
    )
    query = query.where(
        *deleted_filter(
            FlowDefinitionModel.deleted_at,
            include_deleted=include_deleted,
            deleted_only=deleted_only,
        )
    )
    result = await db.execute(query)
    flows = result.scalars().all()

    flow_ids = [flow.id for flow in flows]
    draft_attachment_inputs_by_flow = await load_draft_attachment_hash_inputs_by_flow(
        db,
        flow_ids=flow_ids,
    )
    schedule_counts_by_flow = await _load_schedule_counts_by_flow(db, flow_ids)
    last_run_by_flow = await _load_last_run_by_flow(db, flow_ids)

    # Targeted load of only the committed version row per flow. Previously this
    # endpoint did `selectinload(versions)` and then linearly scanned the full
    # version history to recover one snapshot per flow, which pulled every
    # FlowDefinitionVersion (including potentially large `definition_json`
    # blobs) into memory on every list request. Fetch by `(flow_id, version)`
    # tuples directly instead.
    committed_version_records_by_flow: dict[UUID, FlowDefinitionVersionModel] = {}
    committed_pairs = [
        (flow.id, flow.committed_version) for flow in flows if flow.committed_version is not None
    ]
    if committed_pairs:
        # OR-of-AND keeps this portable across PostgreSQL and SQLite (used in
        # the test suite); both dialects optimize this into the same plan when
        # `(flow_id, version)` is unique-indexed.
        committed_q = select(FlowDefinitionVersionModel).where(
            or_(
                *[
                    and_(
                        FlowDefinitionVersionModel.flow_id == flow_id,
                        FlowDefinitionVersionModel.version == version,
                    )
                    for flow_id, version in committed_pairs
                ]
            )
        )
        committed_rows = (await db.execute(committed_q)).scalars().all()
        for record in committed_rows:
            committed_version_records_by_flow[record.flow_id] = record

    version_attachment_inputs_by_version = await load_version_attachment_hash_inputs_by_version(
        db,
        flow_version_ids=[record.id for record in committed_version_records_by_flow.values()],
    )

    responses = []
    for flow in flows:
        # v2 graph-based: count nodes (exclude start/terminal/fork/join/group for step count)
        graph = flow.definition_json.get("graph", {})
        nodes = graph.get("nodes", [])
        step_node_types = {
            FlowGraphNodeType.STEP.value,
            FlowGraphNodeType.APPROVAL.value,
            FlowGraphNodeType.DECISION.value,
            FlowGraphNodeType.PAUSE.value,
            FlowGraphNodeType.WAIT_WINDOW.value,
        }
        step_count = sum(1 for n in nodes if n.get("type") in step_node_types)

        committed_record = committed_version_records_by_flow.get(flow.id)
        persisted_state = build_persisted_draft_state(
            committed_version=flow.committed_version,
            draft_definition_json=flow.definition_json,
            draft_attachments=draft_attachment_inputs_by_flow.get(flow.id, []),
            committed_definition_json=committed_record.definition_json
            if committed_record
            else None,
            committed_attachments=(
                version_attachment_inputs_by_version.get(committed_record.id, [])
                if committed_record
                else []
            ),
        )

        last_run = last_run_by_flow.get(flow.id)
        responses.append(
            FlowDefinitionListItem(
                id=flow.id,
                name=flow.name,
                version=flow.version,
                description=flow.description,
                tags=flow.tags or {},
                pinned=bool(flow.pinned),
                manual_runs_enabled=bool(flow.manual_runs_enabled),
                step_count=step_count,
                committed_version=flow.committed_version,
                has_draft_changes=persisted_state.is_dirty,
                created_at=flow.created_at,
                updated_at=flow.updated_at,
                deleted_at=flow.deleted_at,
                definition_json=flow.definition_json,
                schedule_count=schedule_counts_by_flow.get(flow.id, 0),
                last_run_id=last_run.id if last_run else None,
                last_run_status=last_run.status if last_run else None,
                # A run still going has no finished_at; showing when it
                # started keeps "last run" from reading as "never run".
                last_run_at=(last_run.finished_at or last_run.started_at or last_run.created_at)
                if last_run
                else None,
                git=_build_git_section(flow),
                shared=is_shared_org_row(flow),
            )
        )
    return responses


@router.get(
    "/{flow_id}",
    response_model=FlowDefinition,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_flow(
    flow_id: UUID,
    db: AsyncSession = Depends(get_db),
    include_deleted: bool = False,
) -> FlowDefinition:
    """Get a flow definition by ID.

    By default, soft-deleted flows return 404. Use include_deleted=true to retrieve.
    """
    query = (
        select(FlowDefinitionModel)
        .options(selectinload(FlowDefinitionModel.git_repo))
        .where(FlowDefinitionModel.id == flow_id)
    )
    if not include_deleted:
        query = query.where(FlowDefinitionModel.deleted_at.is_(None))
    result = await db.execute(query)
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    resp = FlowDefinition.model_validate(flow)
    resp.git = _build_git_section(flow)
    resp.shared = is_shared_org_row(flow)
    return resp


@router.get(
    "/{flow_id}/launch-contract",
    response_model=FlowLaunchContract,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: {"model": ErrorDetail, "description": "Invalid committed launch contract"},
        404: {"model": ErrorDetail, "description": "Flow or version not found"},
    },
)
async def get_flow_launch_contract(
    flow_id: UUID,
    version: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
) -> FlowLaunchContract:
    """Return the committed launch contract for configuring a nested flow run."""
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id,
            FlowDefinitionModel.deleted_at.is_(None),
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    version_to_load, definition_json = await _load_committed_definition(
        db,
        flow,
        version=version,
    )
    compiled_contract = _compile_contract_from_definition(definition_json)
    outputs: dict[str, FlowOutputDefinition] = {}
    for output_id, output_def in get_flow_output_definitions(definition_json).items():
        try:
            outputs[output_id] = FlowOutputDefinition.model_validate(output_def)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Flow output '{output_id}' is invalid: {exc}",
            ) from exc
    return FlowLaunchContract(
        flow_id=flow.id,
        version=version_to_load,
        compiled_contract=compiled_contract,
        outputs=outputs,
    )


@router.post(
    "",
    response_model=FlowDefinition,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def create_flow(
    request: FlowDefinitionCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Create a new flow definition."""
    actor_sub, actor_username = get_actor_info(principal)

    # Get latest version for this flow name
    result = await db.execute(
        select(FlowDefinitionModel)
        .where(FlowDefinitionModel.name == request.name)
        .order_by(FlowDefinitionModel.version.desc())
        .limit(1)
    )
    existing = result.scalar_one_or_none()
    version = (existing.version + 1) if existing else 1

    # Build definition JSON (v2 graph-based only)
    definition_json: dict = _base_definition_json(request)
    _ensure_known_step_handlers(definition_json)
    _ensure_run_container_uses_params_only(definition_json)
    _ensure_no_env_file_refs(definition_json)
    _ensure_run_container_host_access_authorized(definition_json, principal)
    _ensure_run_container_egress_authorized(definition_json, principal)

    # Form interface builder graph (versioned with the flow)
    _apply_interface_graph(definition_json, request, existing_definition=None)
    _apply_flow_outputs(definition_json, request, existing_definition=None)

    now = datetime.now(UTC)
    flow = FlowDefinitionModel(
        id=uuid4(),
        name=request.name,
        version=version,
        description=request.description,
        tags=dict(request.tags),
        definition_json=definition_json,
        committed_version=None,  # Start as draft, user must commit explicitly
        draft_updated_at=now,
        created_at=now,
        created_by=actor_sub,
    )
    db.add(flow)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
    )

    await db.commit()
    await db.refresh(flow)

    logger.info(
        json.dumps(
            {
                "action": "create_flow",
                "flow_id": str(flow.id),
                "name": flow.name,
                "version": flow.version,
            }
        )
    )

    return FlowDefinition.model_validate(flow)


def _pluralize(count: int, singular: str, plural: str | None = None) -> str:
    """Return a singular/plural label for a count."""
    if count == 1:
        return singular
    return plural or f"{singular}s"


async def _build_flow_delete_conflict_detail(
    db: AsyncSession,
    flow: FlowDefinitionModel,
) -> FlowDeleteConflictDetail | None:
    """Return delete-conflict details when a flow is still referenced."""
    schedule_rows = (
        await db.execute(
            select(ScheduleModel.id, ScheduleModel.name)
            .where(
                ScheduleModel.flow_id == flow.id,
                ScheduleModel.deleted_at.is_(None),
            )
            .order_by(ScheduleModel.name.asc(), ScheduleModel.id.asc())
        )
    ).all()

    webhook_rows = (
        await db.execute(
            select(WebhookEndpointModel.id, WebhookEndpointModel.name)
            .where(
                WebhookEndpointModel.flow_id == flow.id,
                WebhookEndpointModel.deleted_at.is_(None),
            )
            .order_by(WebhookEndpointModel.name.asc(), WebhookEndpointModel.id.asc())
        )
    ).all()

    if not schedule_rows and not webhook_rows:
        return None

    schedules = [
        FlowDeleteReference(
            kind="schedule",
            id=schedule_id,
            name=schedule_name,
            route=f"/schedules/{schedule_id}",
        )
        for schedule_id, schedule_name in schedule_rows
    ]
    webhooks = [
        FlowDeleteReference(
            kind="webhook",
            id=webhook_id,
            name=webhook_name,
            route=f"/webhooks/{webhook_id}",
        )
        for webhook_id, webhook_name in webhook_rows
    ]

    reference_parts: list[str] = []
    if schedules:
        reference_parts.append(f"{len(schedules)} {_pluralize(len(schedules), 'schedule')}")
    if webhooks:
        reference_parts.append(
            f"{len(webhooks)} {_pluralize(len(webhooks), 'webhook endpoint', 'webhook endpoints')}"
        )

    detail = (
        f'Flow "{flow.name}" cannot be deleted because it is referenced by '
        f"{' and '.join(reference_parts)}. Update or delete those references first."
    )

    return FlowDeleteConflictDetail(
        detail=detail,
        flow_id=flow.id,
        flow_name=flow.name,
        schedules=schedules,
        webhooks=webhooks,
    )


def _raise_flow_delete_conflict(
    conflict: FlowDeleteConflictDetail,
    *,
    operation: str,
) -> None:
    """Raise a structured 409 response for flow delete conflicts."""
    logger.info(
        json.dumps(
            {
                "action": operation,
                "flow_id": str(conflict.flow_id),
                "schedule_count": len(conflict.schedules),
                "webhook_count": len(conflict.webhooks),
                "outcome": "blocked_by_references",
            }
        )
    )
    raise HTTPException(status_code=409, detail=conflict.model_dump(mode="json"))


async def _lock_flow_for_delete(
    db: AsyncSession,
    flow_id: UUID,
) -> FlowDefinitionModel | None:
    """Lock and return a flow before enforcing delete-time reference guards.

    Schedule and webhook creation paths also lock target flows before attaching
    references. Coordinating on the same row lock keeps the reference check and
    delete mutation inside one serialized transaction boundary.
    """
    result = await db.execute(
        select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id).with_for_update()
    )
    return result.scalar_one_or_none()


def _draft_definition_for_update(
    flow: FlowDefinitionModel,
    request: FlowDefinitionCreate,
    principal: CurrentPrincipal,
) -> dict[str, Any]:
    """The definition a save of *request* would store as *flow*'s draft.

    Runs every save-time check, raising ``HTTPException`` on the first one that
    fails, and writes nothing. Shared by the editor's save and the YAML tab's
    check and apply.
    """
    # Build definition JSON (v2 graph-based only)
    definition_json: dict = _base_definition_json(request)
    _ensure_known_step_handlers(definition_json)
    _ensure_run_container_uses_params_only(definition_json)
    _ensure_no_env_file_refs(definition_json)
    _ensure_run_container_host_access_authorized(definition_json, principal)
    _ensure_run_container_egress_authorized(definition_json, principal)

    # Form interface builder graph: apply from the request when provided,
    # otherwise carry forward the existing graph so this save doesn't wipe it.
    _apply_interface_graph(definition_json, request, existing_definition=flow.definition_json)
    _apply_flow_outputs(definition_json, request, existing_definition=flow.definition_json)
    return definition_json


@router.put(
    "/{flow_id}",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {"description": "The draft changed since base_draft_revision was read"},
    },
)
async def update_flow(
    flow_id: UUID,
    request: FlowDefinitionCreate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
    base_draft_revision: Annotated[
        str | None,
        Query(
            max_length=64,
            description=(
                "The draft_revision (from the flow as loaded) the edit started from. When "
                "given, the save is refused with 409 if the stored draft has changed since, "
                "so a newer draft (saved from the YAML tab or another session) is not "
                "silently replaced."
            ),
        ),
    ] = None,
) -> FlowDefinition:
    """Update an existing flow definition."""
    # Locked until the commit, so the revision check and the write see the
    # same draft, and a YAML apply in progress finishes before this reads it.
    result = await db.execute(
        select(FlowDefinitionModel)
        .where(FlowDefinitionModel.id == flow_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Don't allow updating soft-deleted flows
    if flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow not found")

    _ensure_flow_api_mutable(flow)
    if base_draft_revision is not None and base_draft_revision != _draft_revision(flow):
        raise HTTPException(
            status_code=409,
            detail=(
                "The draft was changed since you loaded it (in the YAML tab or another "
                "session). Reload the page to see it; copy any unsaved edits first."
            ),
        )
    definition_json = _draft_definition_for_update(flow, request, principal)
    return await _store_draft(db, flow, request, definition_json, principal)


def _draft_revision(flow: FlowDefinitionModel) -> str:
    return compute_draft_revision(
        name=flow.name,
        description=flow.description,
        tags=flow.tags,
        definition_json=flow.definition_json,
    )


async def _store_draft(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    request: FlowDefinitionCreate,
    definition_json: dict[str, Any],
    principal: CurrentPrincipal,
    *,
    log_action: str = "update_flow",
) -> FlowDefinition:
    """Write *request* as *flow*'s draft, with *definition_json* from
    :func:`_draft_definition_for_update`, and audit it."""
    # Capture before state for audit. The snapshot digests the definition,
    # which says that it changed; the definition itself is kept beside it so
    # the entry can carry the diff of what changed in it.
    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )
    before_definition = flow.definition_json
    actor_sub, actor_username = get_actor_info(principal)

    # Update fields (this updates the draft, not committed)
    flow.name = request.name
    flow.description = request.description
    # Tags replace wholesale, like name and description: the editor always
    # sends the full set, so an omitted key means "removed", not "unchanged".
    flow.tags = dict(request.tags)
    flow.definition_json = definition_json
    flow.draft_updated_at = datetime.now(UTC)
    flow.updated_by = actor_sub

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
        extra_details=definition_diff_details(before_definition, flow.definition_json) or None,
    )

    # Build the response before the commit releases the row lock: read back
    # after it, the row could already hold another session's save, and the
    # editor would take that save's draft_revision for its own.
    await db.flush()
    await db.refresh(flow)
    response = FlowDefinition.model_validate(flow)
    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": log_action,
                "flow_id": str(response.id),
                "name": response.name,
                "version": response.version,
            }
        )
    )

    return response


@router.delete(
    "/{flow_id}",
    status_code=204,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
        409: FLOW_DELETE_CONFLICT_RESPONSE,
    },
)
async def delete_flow(
    flow_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a flow definition.

    Flows with committed versions are soft-deleted (preserved for history).
    Use permanent delete endpoint to fully remove.
    """
    flow = await _lock_flow_for_delete(db, flow_id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Already soft-deleted
    if flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow not found")

    conflict = await _build_flow_delete_conflict_detail(db, flow)
    if conflict is not None:
        _raise_flow_delete_conflict(conflict, operation="soft_delete_flow")

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before deletion
    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )

    # Soft delete
    flow.deleted_at = datetime.now(UTC)
    flow.deleted_by = actor_sub
    await _delete_flow_layout_owner_or_raise(db, flow_id=flow.id)

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="soft_delete",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "soft_delete_flow",
                "flow_id": str(flow_id),
                "name": flow.name,
            }
        )
    )


@router.post(
    "/{flow_id}/restore",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        400: FLOW_LAYOUT_BAD_REQUEST_RESPONSE,
        409: FLOW_LAYOUT_CONFLICT_RESPONSE,
    },
)
async def restore_flow(
    flow_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Restore a soft-deleted flow."""
    result = await db.execute(select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id))
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    if flow.deleted_at is None:
        raise HTTPException(status_code=400, detail="Flow is not deleted")

    actor_sub, actor_username = get_actor_info(principal)

    flow.deleted_at = None
    flow.deleted_by = None
    flow.updated_by = actor_sub

    try:
        if flow.git_repo_id and flow.git_path and flow.sync_mode != SyncMode.DETACHED:
            owner_repo = (
                await db.execute(
                    select(GitRepositoryModel).where(GitRepositoryModel.id == flow.git_repo_id)
                )
            ).scalar_one_or_none()
            if not owner_repo or owner_repo.deleted_at is not None:
                raise HTTPException(status_code=404, detail="Git repository not found")
            await _upsert_flow_layout_owner_or_raise(
                db,
                flow_id=flow.id,
                git_repo_id=flow.git_repo_id,
                branch=flow.git_branch or owner_repo.branch,
                git_path=flow.git_path,
            )
    except Exception:
        await db.rollback()
        raise

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="entity.restored",
        action="restore",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
        entity=flow,
    )

    await db.commit()
    await db.refresh(flow)

    logger.info(
        json.dumps(
            {
                "action": "restore_flow",
                "flow_id": str(flow_id),
                "name": flow.name,
            }
        )
    )

    return FlowDefinition.model_validate(flow)


@router.delete(
    "/{flow_id}/permanent",
    status_code=204,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {
            "description": "Conflict - flow is still referenced by schedules or webhooks",
            "model": FlowDeleteConflictResponse,
        },
    },
)
async def permanent_delete_flow(
    flow_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Permanently delete a soft-deleted flow.

    This action is irreversible. Admin role required.
    Flow must be soft-deleted first.
    Note: FlowDefinitionVersions will be cascade-deleted due to FK constraint.
    """
    flow = await _lock_flow_for_delete(db, flow_id)
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Must be soft-deleted first
    if flow.deleted_at is None:
        raise HTTPException(
            status_code=400,
            detail="Flow must be soft-deleted first. Use DELETE /{id} to soft-delete.",
        )

    conflict = await _build_flow_delete_conflict_detail(db, flow)
    if conflict is not None:
        _raise_flow_delete_conflict(conflict, operation="permanent_delete_flow")

    actor_sub, actor_username = get_actor_info(principal)

    # Capture state before permanent deletion
    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )

    await _delete_flow_layout_owner_or_raise(db, flow_id=flow.id)

    # Emit audit log before deletion
    await emit_audit_log(
        db=db,
        event_type="entity.deleted",
        action="permanent_delete",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
    )

    await db.delete(flow)
    await db.commit()

    logger.info(
        json.dumps(
            {
                "action": "permanent_delete_flow",
                "flow_id": str(flow_id),
            }
        )
    )


_STEP_REF_RE = re.compile(r"\{\{.*?steps[\.\[]['\"]*?([\w-]+)", re.DOTALL)


def _validate_step_refs(definition_json: dict) -> list[str]:
    """Return warnings for ``steps.<node_id>`` references to non-existent nodes."""
    graph = definition_json.get("graph") or {}
    nodes = graph.get("nodes", [])
    node_ids = {
        n["id"]
        for n in nodes
        if isinstance(n, dict) and n.get("type") in ("step", "approval", "decision") and n.get("id")
    }
    warnings: list[str] = []

    def _scan(obj: object, src_label: str) -> None:
        if isinstance(obj, str):
            for m in _STEP_REF_RE.finditer(obj):
                ref_id = m.group(1)
                if ref_id not in node_ids:
                    warnings.append(f"{src_label}: references non-existent step '{ref_id}'")
        elif isinstance(obj, dict):
            for v in obj.values():
                _scan(v, src_label)
        elif isinstance(obj, list):
            for item in obj:
                _scan(item, src_label)

    for node in nodes:
        if not isinstance(node, dict):
            continue
        label = node.get("name") or node.get("id") or "unknown"
        _scan(node.get("params", {}), label)
        _scan(node.get("config", {}), label)

    return warnings


def _definition_as_saved(flow: FlowDefinitionModel, definition: Any) -> Any:
    """*definition* in the shape a save of it would store.

    A save validates the definition and fills in every field's default (and
    writes canvas positions as decimals); a flow imported from a bundle or Git
    is stored as written. Without this, the YAML preview of an imported version
    and of the same flow saved unchanged would differ on nearly every line. A
    definition that would not pass a save (a legacy shape) is returned as is.
    """
    if not isinstance(definition, dict):
        return definition
    payload = {key: value for key, value in definition.items() if key != "schema_version"}
    payload["name"] = flow.name
    payload["description"] = flow.description
    try:
        request = FlowDefinitionCreate.model_validate(payload)
        saved = _base_definition_json(request)
        _apply_interface_graph(saved, request, existing_definition=definition)
        _apply_flow_outputs(saved, request, existing_definition=definition)
    except (ValidationError, ValueError, HTTPException):
        return definition
    return saved


@router.get(
    "/{flow_id}/yaml-preview",
    response_class=Response,
    responses={
        200: {"content": {"text/yaml": {"schema": {"type": "string"}}}},
        **AUTH_ERROR_RESPONSES,
    },
)
async def get_flow_yaml_preview(
    flow_id: UUID,
    version: int | None = Query(
        None,
        ge=1,
        description="Committed version to preview. Omit to preview the current draft.",
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Return a YAML preview of the flow export bundle.

    The draft by default. With `version`, the definition and attachments of
    that committed version, so a client can compare it with the draft.
    """
    result = await db.execute(
        select(FlowDefinitionModel).where(
            FlowDefinitionModel.id == flow_id,
            FlowDefinitionModel.deleted_at.is_(None),
        )
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    version_record: FlowDefinitionVersionModel | None = None
    if version is not None:
        version_record = (
            await db.execute(
                select(FlowDefinitionVersionModel).where(
                    FlowDefinitionVersionModel.flow_id == flow_id,
                    FlowDefinitionVersionModel.version == version,
                )
            )
        ).scalar_one_or_none()
        if version_record is None:
            raise HTTPException(status_code=404, detail=f"Version {version} not found")

    from ...services.flow_yaml_preview import build_flow_yaml_preview

    stored = version_record.definition_json if version_record is not None else flow.definition_json
    try:
        yaml_content = await build_flow_yaml_preview(
            db,
            flow,
            version=version_record,
            definition=_definition_as_saved(flow, stored),
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    preview_name = f"{_sanitize_attachment_archive_name(flow.name)}.yaml"
    return Response(
        content=yaml_content,
        media_type="text/yaml",
        headers={"Content-Disposition": f'inline; filename="{preview_name}"'},
    )


def _detail_text(detail: Any) -> str:
    """The message of an ``HTTPException`` detail, which may be structured."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return detail["message"]
    return json.dumps(detail, default=str)


async def _editable_flow(
    db: AsyncSession, flow_id: UUID, *, for_update: bool = False
) -> FlowDefinitionModel:
    """The flow to edit as YAML. *for_update* locks its row until the commit.

    The apply compares the stored draft with the text the edit started from
    and then writes; the lock keeps another save from landing in between, so
    two overlapping applies cannot both pass the comparison.
    """
    query = select(FlowDefinitionModel).where(
        FlowDefinitionModel.id == flow_id,
        FlowDefinitionModel.deleted_at.is_(None),
    )
    if for_update:
        query = query.with_for_update().execution_options(populate_existing=True)
    flow = (await db.execute(query)).scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    _ensure_flow_api_mutable(flow)
    return flow


@dataclass
class _YamlEdit:
    check: FlowYamlCheck
    current_yaml: str
    request: FlowDefinitionCreate | None = None
    definition_json: dict[str, Any] | None = None


async def _check_yaml_edit(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    text: str,
    principal: CurrentPrincipal,
) -> _YamlEdit:
    """Everything a save of *text* as *flow*'s draft would check, without saving."""
    from ...services.flow_yaml_edit import FlowYamlError, parse_flow_yaml
    from ...services.flow_yaml_preview import build_flow_yaml_preview

    stored_as_saved = _definition_as_saved(flow, flow.definition_json)
    current_yaml = await build_flow_yaml_preview(db, flow, definition=stored_as_saved)

    def issues(items: Sequence[Any]) -> list[FlowYamlIssue]:
        return [FlowYamlIssue(message=i.message, line=i.line, column=i.column) for i in items]

    try:
        parsed = parse_flow_yaml(text, current_yaml)
    except FlowYamlError as exc:
        return _YamlEdit(FlowYamlCheck(valid=False, errors=issues(exc.issues)), current_yaml)

    try:
        definition_json = _draft_definition_for_update(flow, parsed.request, principal)
    except HTTPException as exc:
        # A refusal for who is asking (admin-only container options) stays a
        # 403, as for a save from the canvas; only problems with the text
        # become issues.
        if exc.status_code in (401, 403):
            raise
        error = parsed.locate.issue_for_message(_detail_text(exc.detail))
        return _YamlEdit(FlowYamlCheck(valid=False, errors=issues([error])), current_yaml)

    # The text names devices and files the way an export does; the draft
    # stores their ids. One that is not found here is left out, with a warning.
    from ...services.sync.serialization.adapters.flow import resolve_references_for_save

    reference_warnings = await resolve_references_for_save(
        db, parsed.request.name or flow.name, definition_json
    )

    # What would stop a commit is worth knowing before saving, but a draft may
    # hold it, as it may when saved from the canvas.
    validation = await _validate_flow_definition(db, flow, definition_json)
    warnings = [
        FlowYamlIssue(
            message=issue.message, line=issue.line, column=issue.column, blocks_commit=blocks
        )
        for messages, blocks in (
            (validation.errors, True),
            (validation.warnings, False),
            (reference_warnings, False),
            (parsed.config_warnings, False),
        )
        for issue in (parsed.locate.issue_for_message(message) for message in messages)
    ]
    request = parsed.request
    # Compared in export form: the export sorts nodes and edges, so the text
    # carries no order, and an unchanged text must not read as a change.
    changed = (
        serialize_flow_definition(definition_json) != serialize_flow_definition(stored_as_saved)
        or request.name != flow.name
        or (request.description or None) != (flow.description or None)
        or dict(request.tags) != dict(flow.tags or {})
    )
    return _YamlEdit(
        FlowYamlCheck(valid=True, warnings=warnings, changed=changed),
        current_yaml,
        request=request,
        definition_json=definition_json,
    )


@router.post(
    "/{flow_id}/yaml/check",
    response_model=FlowYamlCheck,
    responses=AUTH_ERROR_RESPONSES,
)
async def check_flow_yaml(
    flow_id: UUID,
    request: FlowYamlCheckRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowYamlCheck:
    """Check edited flow YAML as the new draft, without saving it.

    The YAML is the flow's YAML preview with edits to the flow's definition,
    name, description or tags. Errors stop a save; warnings say what would
    stop a commit. Each carries the line it is on when known.
    """
    flow = await _editable_flow(db, flow_id)
    edit = await _check_yaml_edit(db, flow, request.yaml, principal)
    return edit.check


@router.put(
    "/{flow_id}/yaml",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {"description": "The draft changed since the edit started"},
        422: {"description": "The YAML cannot be saved; detail.errors lists why"},
    },
)
async def apply_flow_yaml(
    flow_id: UUID,
    request: FlowYamlApplyRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Save edited flow YAML as the flow's draft.

    Runs the same checks as a save from the canvas. Refused with 409 when the
    draft has changed since `base_yaml` was read, and with 422 (listing each
    problem and its line) when the YAML cannot be saved.
    """
    flow = await _editable_flow(db, flow_id, for_update=True)
    edit = await _check_yaml_edit(db, flow, request.yaml, principal)
    if request.base_yaml != edit.current_yaml:
        raise HTTPException(
            status_code=409,
            detail=(
                "The draft has changed since you started editing. Copy your edits, "
                "reload the YAML, and apply them again."
            ),
        )
    if not edit.check.valid or edit.request is None or edit.definition_json is None:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "The YAML cannot be saved.",
                "errors": [issue.model_dump() for issue in edit.check.errors],
            },
        )
    if not edit.check.changed:
        return FlowDefinition.model_validate(flow)
    return await _store_draft(
        db, flow, edit.request, edit.definition_json, principal, log_action="update_flow_yaml"
    )


@router.post(
    "/{flow_id}/commit",
    response_model=FlowCommitResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def commit_flow(
    flow_id: UUID,
    principal: CurrentPrincipal,
    request: FlowCommitRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> FlowCommitResponse:
    """Commit the current draft as a new version.

    Creates an immutable snapshot of the current definition_json.
    Runs will execute this committed version, not the live draft.
    """
    actor_sub, actor_username = get_actor_info(principal)

    # Lock the row to prevent concurrent commits
    result = await db.execute(
        select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id).with_for_update()
    )
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Read-only sync mode: commits must come from Git, not the API/UI.
    if flow.sync_mode == SyncMode.READONLY:
        raise HTTPException(
            status_code=403,
            detail="Flow is in read-only sync mode; commits must be made in the linked Git repository.",
        )

    # Gate commits on control-flow structural validity: an unwired branch case
    # or unpaired loop silently misexecutes at runtime, so it must not be
    # committable. Graphs without control-flow nodes are unaffected.
    # Runs in a thread: the loop analysis compiles the graph, which is CPU work.
    cf_errors = await asyncio.to_thread(_control_flow_commit_errors, flow.definition_json)
    if cf_errors:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Flow has control-flow errors that must be fixed before committing",
                "errors": cf_errors,
            },
        )

    # Gate commits on edge-identity uniqueness: edges are identified by
    # (source, outcome, target, type), and a duplicate silently double-routes
    # a token or double-terminates a monitor at runtime.
    dup_errors = _duplicate_edge_commit_errors(flow.definition_json)
    if dup_errors:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Flow has duplicate edges that must be fixed before committing",
                "errors": dup_errors,
            },
        )

    # Publishing attachments that a host-access step mounts takes the same
    # admin authority as changing that step's host-access options.
    if not principal.has_role("admin"):
        mounted_changes = await host_access_attachment_publication_steps(db, flow)
        if mounted_changes:
            raise HTTPException(
                status_code=403, detail=host_access_attachment_error(mounted_changes)
            )

    # Determine new version number
    current_version = flow.committed_version or 0
    new_version = current_version + 1

    # Get commit message
    message = request.message if request else None
    if not message:
        message = f"Version {new_version}"

    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )
    version_record = await commit_flow_draft_snapshot(
        db,
        flow,
        message=message,
        created_by=actor_sub,
    )
    new_version = version_record.version
    now = version_record.created_at

    # Emit audit log for commit
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="commit",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
        extra_details={"version": new_version, "message": message},
    )

    try:
        await db.commit()
    except IntegrityError as e:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Conflict committing flow; please retry. Another commit may have occurred simultaneously.",
        ) from e

    logger.info(
        json.dumps(
            {
                "action": "commit_flow",
                "flow_id": str(flow_id),
                "name": flow.name,
                "version": new_version,
                "message": message,
            }
        )
    )

    # Enqueue async push if flow is linked, synced, and auto_commit enabled
    git_push_status = None
    if flow.git_repo_id and flow.sync_mode == SyncMode.SYNCED and flow.auto_commit:
        from ...services.sync.flow_git.push import enqueue_async_push

        try:
            push_history = await enqueue_async_push(db, flow=flow, requested_by=actor_sub)
            if push_history:
                await db.commit()
                git_push_status = GitPushStatus(
                    mode="async",
                    status="queued",
                    history_id=push_history.id,
                    message="Push queued for background execution",
                )
        except Exception:
            await db.rollback()
            logger.exception("Failed to enqueue async git push after committing flow")

    return FlowCommitResponse(
        version=new_version,
        message=message,
        committed_at=now,
        warnings=_validate_step_refs(flow.definition_json or {}),
        git_push=git_push_status,
    )


def _interface_graph_input_field_ids(form: Any) -> set[str]:
    """Field ids exposed as ``{{ inputs.X }}`` by the interface graph.

    Form fields live in ``form`` now, not ``definition_json["inputs"]``;
    device-target fields (``inventory.device``) route to ``related_targets`` and
    are not input references, so they are excluded.
    """
    ids: set[str] = set()
    if not isinstance(form, dict):
        return ids
    for node in form.get("nodes", []) or []:
        if not isinstance(node, dict) or node.get("kind") != "field":
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        if data.get("field_type") == "inventory.device":
            continue
        field_id = data.get("field_id")
        if isinstance(field_id, str) and field_id.strip():
            ids.add(field_id.strip())
    return ids


def _is_wait_window_node(node: Any) -> bool:
    """Whether the engine runs this node as a wait for a maintenance window."""
    return isinstance(node, dict) and (
        node.get("type") == FlowGraphNodeType.WAIT_WINDOW.value
        or node.get("handler") == WAIT_WINDOW_HANDLER
    )


def _has_wait_window_node(definition: Any) -> bool:
    graph = definition.get("graph") if isinstance(definition, dict) else None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    return any(_is_wait_window_node(node) for node in nodes or [])


def _time_window_input_fields(form: Any) -> dict[str, bool]:
    """The form's maintenance-window fields (``core.time_window``): id -> required."""
    fields: dict[str, bool] = {}
    if not isinstance(form, dict):
        return fields
    for node in form.get("nodes", []) or []:
        if not isinstance(node, dict) or node.get("kind") != "field":
            continue
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        if data.get("field_type") != TIME_WINDOW_FIELD_TYPE:
            continue
        field_id = data.get("field_id")
        if isinstance(field_id, str) and field_id.strip():
            fields[field_id.strip()] = data.get("required") is True
    return fields


def _wait_window_node_problems(
    node_id: str, node: dict[str, Any], window_inputs: dict[str, bool]
) -> tuple[list[str], list[str]]:
    """Errors and warnings of a wait_window node: it must name a window field of the form."""
    if node.get("type") != FlowGraphNodeType.WAIT_WINDOW.value:
        # The engine runs the handler as a wait whatever the node's type, so
        # a step node carrying it would skip every check a wait node gets.
        return [
            f"Node '{node_id}': the handler '{WAIT_WINDOW_HANDLER}' belongs to a "
            "'Wait for window' node; replace this step with one"
        ], []
    params = node.get("params")
    input_name = params.get(WINDOW_INPUT_PARAM) if isinstance(params, dict) else None
    if not isinstance(input_name, str) or not input_name.strip():
        return [
            f"Node '{node_id}': choose the maintenance-window input it waits for "
            f"(param '{WINDOW_INPUT_PARAM}')"
        ], []
    if input_name not in window_inputs:
        return [
            f"Node '{node_id}': '{input_name}' is not a maintenance-window field of the flow's form"
        ], []
    if not window_inputs[input_name]:
        return [], [
            f"Node '{node_id}': the maintenance-window field '{input_name}' is optional. A "
            "run started without a window fails at this node (its failure outcome): make "
            "the field required unless that is intended"
        ]
    return [], []


def _dynamic_option_errors(handler: str, merged: dict[str, Any]) -> list[str]:
    """Validate registry-driven select fields (``x_options_source``) at save time.

    Such fields are plain strings in the handler's config model (the metadata
    endpoint injects the options from a host registry), so pydantic validation
    alone accepts any value; this checks the merged config against the same
    option sources the editor is served, catching typos before run time.
    """
    from collections.abc import Mapping

    from .handler_types import OPTIONS_SOURCES

    info = step_handler_registry.get_handler_type(handler)
    if info is None:
        return []
    properties = info.config_schema.get("properties")
    if not isinstance(properties, Mapping):
        return []

    errors: list[str] = []
    for key, prop in properties.items():
        if not isinstance(prop, Mapping):
            continue
        source = prop.get("x_options_source")
        provider = OPTIONS_SOURCES.get(source) if isinstance(source, str) else None
        if provider is None:
            continue
        value = merged.get(key)
        if value is None or value == "":
            continue  # absent → the model default applies
        options = provider()
        if value not in options:
            errors.append(f"{key}: '{value}' is not an available option ({', '.join(options)})")
    return errors


def _merged_step_config(handler: str, node: dict[str, Any]) -> dict[str, Any]:
    """The config a step node's handler gets: ``config`` overlaid by ``params``.

    Container-backed handlers read params only (see
    ``_ensure_run_container_uses_params_only``).
    """
    raw_params = node.get("params")
    params = raw_params if isinstance(raw_params, dict) else {}
    if is_container_backed_handler(handler):
        return dict(params)
    raw_config = node.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}
    return {**config, **params}


def _positive_seconds(value: object) -> int | None:
    """``value`` when it is a positive int (not a bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _step_timeout_warnings(
    node_id: str,
    handler: str,
    node: dict[str, Any],
    flow_step_timeout: object = None,
) -> list[str]:
    """Warn when a step's timeout is not the one its settings suggest.

    - A timeout override shorter than the step's own time limit needs: the
      worker raises such a step's timeout to the handler's own limit plus its
      margin (see ``handler_run_timeout_seconds``), so the override does not
      stop the step when it says.
    - No override, and the flow's default step timeout shorter than the
      handler's own default: the flow default replaces the handler default, so
      a long step (an upgrade, a child flow) is stopped well before it would
      have been without it.
    """
    policy = node.get("policy")
    timeout_sec = _positive_seconds(policy.get("timeout_sec") if isinstance(policy, dict) else None)
    info = step_handler_registry.get_handler_type(handler)
    if info is None:
        return []
    needed = (
        handler_run_timeout_seconds(handler, _merged_step_config(handler, node))
        if info.run_timeout_field is not None
        else None
    )
    if timeout_sec is not None:
        if needed is None or timeout_sec >= needed:
            return []
        return [
            f"Node '{node_id}': the timeout override ({timeout_sec} s) is shorter than "
            f"'{info.run_timeout_field}' plus {info.run_timeout_margin_seconds} s, so the "
            f"step's timeout is raised to {needed} s"
        ]
    flow_timeout = _positive_seconds(flow_step_timeout)
    handler_default = info.default_timeout_seconds
    if flow_timeout is None or handler_default is None:
        return []
    effective = flow_timeout if needed is None else max(flow_timeout, needed)
    if effective >= handler_default:
        return []
    return [
        f"Node '{node_id}': the flow's default step timeout ({flow_timeout} s) is shorter "
        f"than the {handler} handler's own default ({handler_default} s), so the step is "
        f"stopped after {effective} s; set the step's timeout override to give it longer"
    ]


#: JSON schema types of a setting that holds one value. The worker renders a
#: step's templates to text, and the handler reads that text as the setting's
#: type; a list or a mapping filled by one template stays text and fails.
_SINGLE_VALUE_TYPES = frozenset({"boolean", "integer", "number", "string", "null"})


def _schema_types(prop: Mapping[str, Any]) -> set[str]:
    """The JSON schema types a setting's property allows (its own, or its ``anyOf``)."""
    types: set[str] = set()
    for option in (prop, *prop.get("anyOf", ())):
        kind = option.get("type") if isinstance(option, Mapping) else None
        if isinstance(kind, str):
            types.add(kind)
        elif isinstance(kind, (list, tuple)):
            types.update(item for item in kind if isinstance(item, str))
    return types


def _stand_in(prop: Mapping[str, Any], types: set[str]) -> tuple[bool, Any]:
    """A value of the setting's type to check in place of a template: ``(found, value)``.

    A text setting is one already, so it takes only a non-empty default: an
    empty one may be what makes the setting required.
    """
    if types <= {"string", "null"} and not prop.get("enum"):
        default = prop.get("default")
        return (True, default) if isinstance(default, str) and default else (False, None)
    if "default" in prop:
        return True, prop["default"]
    if prop.get("enum"):
        return True, prop["enum"][0]
    if "boolean" in types:
        return True, False
    for kind in ("integer", "number"):
        if kind not in types:
            continue
        option = next(
            (
                o
                for o in (prop, *prop.get("anyOf", ()))
                if isinstance(o, Mapping) and o.get("type") == kind
            ),
            prop,
        )
        if isinstance(option.get("minimum"), (int, float)):
            low = option["minimum"]
        elif isinstance(option.get("exclusiveMinimum"), (int, float)):
            low = option["exclusiveMinimum"] + 1
        else:
            low = 1
        return True, int(low) if kind == "integer" else float(low)
    return False, None


def _with_single_value_templates_replaced(handler: str, merged: dict[str, Any]) -> dict[str, Any]:
    """``merged`` with each templated single-value setting replaced by a value of its type.

    The worker renders a step's templates before the handler reads its
    settings, and the handler reads the rendered text as the setting's type:
    ``"{{ inputs.port }}"`` in a whole-number setting works when the step
    runs, though it is no number here. Such a setting is checked with its
    default (or a value of its type) instead, so validation reports what is
    wrong with the step's other settings, not the template. Left as they are:
    a template filling a list or a mapping (it renders to text, which the
    handler refuses when the step runs too), a text setting without a
    non-empty default, and container host-access and egress options, which
    are admitted before rendering and must be written out.
    """
    info = step_handler_registry.get_handler_type(handler)
    properties = info.config_schema.get("properties") if info is not None else None
    if not isinstance(properties, Mapping):
        return merged
    checked = dict(merged)
    for key, value in merged.items():
        if key in CONTAINER_ADMISSION_FIELDS or not (
            isinstance(value, str) and contains_jinja(value)
        ):
            continue
        prop = properties.get(key)
        if not isinstance(prop, Mapping):
            continue
        types = _schema_types(prop)
        if not types or not types <= _SINGLE_VALUE_TYPES:
            continue
        found, stand_in = _stand_in(prop, types)
        if found:
            checked[key] = stand_in
    return checked


def _step_handler_config_errors(node_id: str, handler: str, node: dict[str, Any]) -> list[str]:
    """Validate a step node's handler id and config against the handler registry.

    Mirrors the worker's runtime config merge (``config`` overlaid by ``params``;
    container-backed handlers read params only — see ``_ensure_run_container_uses_params_only``)
    and runs the handler's ``validate_config`` (pydantic config model plus any
    semantic override) plus the registry-driven option check. Unknown handlers
    are hard errors: with the handler wheels auto-installed API-side, an unknown
    id cannot execute on any worker either.
    """
    handler_instance = step_handler_registry.build_handler(handler)
    if handler_instance is None:
        return [f"Node '{node_id}': Unknown handler '{handler}'"]

    merged = _merged_step_config(handler, node)
    checked = _with_single_value_templates_replaced(handler, merged)
    errors = handler_instance.validate_config(checked)
    errors.extend(_dynamic_option_errors(handler, checked))
    # The same template check the worker applies before every run, so
    # validation shows a step that would be refused (handlers built against an
    # SDK without the hook have none).
    template_check = getattr(handler_instance, "template_errors", None)
    if callable(template_check):
        try:
            errors.extend(str(problem) for problem in template_check(merged))
        except Exception:
            logger.exception("template_errors raised for handler %s", handler)
            errors.append("the handler could not check the step's templates")
    return [f"Node '{node_id}': {error}" for error in errors]


# Shared with nested-flow reference scanning — same protected-helper denylist.
_BRANCH_PROTECTED_HELPER_RE = _PROTECTED_NESTED_FLOW_REF_RE


def _branch_outcome_names(node: dict[str, Any]) -> list[str]:
    """All legal source_outcome values for a branch node: cases + else + error."""
    cases = node.get("cases") or []
    outcomes = [
        f"{CASE_OUTCOME_PREFIX}{c.get('id')}" for c in cases if isinstance(c, dict) and c.get("id")
    ]
    outcomes.extend([OUTCOME_ELSE, OUTCOME_BRANCH_ERROR])
    return outcomes


_MISPLACED_DECISION_HANDLER_ERROR = (
    "Node '{node_id}': the control.decision handler belongs to a decision node; "
    "use a node of type 'decision' with its options"
)


def _is_misplaced_decision_handler(node: dict[str, Any]) -> bool:
    """Whether a node that is not a decision node names the decision handler.

    Only a decision node carries the options a decision offers; any other node
    with this handler would ask for approve or reject instead.
    """
    return (
        node.get("type") != FlowGraphNodeType.DECISION.value
        and node.get("handler") == "control.decision"
    )


def _external_approval_errors(node_id: str, node: dict[str, Any]) -> list[str]:
    """Problems with an approval or decision node's ``params.external`` (an approval provider).

    A node without it is decided by a person in Hegemony. With it, the
    provider must be installed and its settings valid
    (:func:`packages.core.approval_providers.validate_external_approval`): a
    flow committed with an unknown provider could never be decided.
    """
    if node.get("type") == FlowGraphNodeType.DECISION.value:
        kind = "decision"
    elif (
        node.get("type") == FlowGraphNodeType.APPROVAL.value
        or node.get("handler") == "control.approval"
    ):
        kind = "approval"
    else:
        return []
    # The worker reads ``config`` overlaid by ``params``
    # (apps/worker/flow_activities.external_approval_setting): check the same.
    config, params = node.get("config"), node.get("params")
    merged = {
        **(config if isinstance(config, dict) else {}),
        **(params if isinstance(params, dict) else {}),
    }
    external = merged.get("external")
    if external is None:
        return []
    problems = validate_external_approval(external, kind=kind, options=node.get("options"))
    return [f"Node '{node_id}': {e}" for e in problems]


def _decision_outcome_names(node: dict[str, Any]) -> list[str]:
    """All legal source_outcome values for a decision node: options + expired + cancelled."""
    options = node.get("options") or []
    outcomes = [
        f"{CASE_OUTCOME_PREFIX}{o.get('id')}"
        for o in options
        if isinstance(o, dict) and o.get("id")
    ]
    outcomes.extend(["expired", "cancelled"])
    return outcomes


def _decision_node_errors(
    node_id: str,
    node: dict[str, Any],
    out_edges: dict[tuple[str, str], list[str]],
    node_ids: Container[str],
) -> list[str]:
    """Validate a decision node's options and that every option is wired.

    A run follows the edge from ``case:<id>`` of the option a person picks; an
    option with no edge would drop the run's token, so it must not commit.
    ``expired`` and ``cancelled`` stay optional, as on an approval node.
    """
    errors: list[str] = []
    options = node.get("options")
    if not isinstance(options, list) or len(options) < 2:
        errors.append(f"Decision node '{node_id}': must offer at least two options")
        return errors
    if len(options) > MAX_DECISION_OPTIONS:
        errors.append(
            f"Decision node '{node_id}': offers {len(options)} options, "
            f"at most {MAX_DECISION_OPTIONS} are allowed"
        )
    seen: set[str] = set()
    for idx, option in enumerate(options):
        option_id = option.get("id") if isinstance(option, dict) else None
        if not option_id:
            errors.append(f"Decision node '{node_id}': option #{idx + 1} is missing an id")
            continue
        if option_id in seen:
            errors.append(f"Decision node '{node_id}': duplicate option id '{option_id}'")
        seen.add(option_id)
    # An edge to a node that does not exist leads nowhere, so it does not count.
    unwired = [
        f"{CASE_OUTCOME_PREFIX}{option_id}"
        for option_id in sorted(seen)
        if not any(
            target in node_ids
            for target in out_edges.get((node_id, f"{CASE_OUTCOME_PREFIX}{option_id}"), [])
        )
    ]
    if unwired:
        errors.append(
            f"Decision node '{node_id}': options without an outgoing edge: {', '.join(unwired)}"
        )
    return errors


def _branch_expression_error(expr: str) -> str | None:
    """Return an error message when a bare Jinja condition is invalid, else None."""
    if _BRANCH_PROTECTED_HELPER_RE.search(expr):
        return "expressions may not use secret(), env(), or file()"
    from jinja2 import TemplateSyntaxError

    from packages.core.templates.filters import CUSTOM_FILTERS
    from packages.core.templates.sandbox import BoundedSandboxedEnvironment

    # Bounded, so compiling never folds an oversized constant. It knows the
    # project's filters, as the worker's expression environment does: Jinja
    # refuses an unknown filter when it compiles, so without them a valid
    # ``regex_replace`` would read as a syntax error.
    env = BoundedSandboxedEnvironment()
    env.filters.update(CUSTOM_FILTERS)
    try:
        env.compile_expression(expr)
    except TemplateSyntaxError as exc:
        return f"invalid expression syntax: {exc.message}"
    return None


def _step_transport_errors(node_id: str, node: dict[str, Any], node_type: str) -> list[str]:
    """Errors in a node's device-transport override.

    Only a step node opens device connections, so only it may carry one, and
    the value must look like a transport id. Drafts and imports store the
    definition without parsing it as :class:`FlowGraphNode`, so this runs in
    full validation and in the commit gate.
    """
    transport = node.get("transport")
    if transport is None:
        return []
    if node_type != FlowGraphNodeType.STEP.value:
        return [f"Node '{node_id}' (type={node_type}): transport is only supported on step nodes"]
    if not isinstance(transport, str) or not _STEP_TRANSPORT_RE.fullmatch(transport):
        return [
            f"Node '{node_id}': transport {transport!r} is not a transport id (letters, "
            "digits, '.', '_' or '-', at most 64 characters)"
        ]
    return []


def _role_member_selector_errors(node_id: str, node: dict[str, Any], node_type: str) -> list[str]:
    """Problems with a node's ``role_member`` target selectors.

    A ``role_member`` selector narrows a role to the devices its ``device``
    value names when the step runs, so it belongs on step nodes only; it may
    not sit beside a ``role`` selector for the same role (that one would
    target the whole role anyway); and its ``device`` template must compile
    and may not call ``secret()``, ``env()`` or ``file()``.
    """
    selectors = node.get("target_selectors")
    members = role_member_selectors(selectors if isinstance(selectors, list) else [])
    if not members:
        return []
    if node_type != FlowGraphNodeType.STEP.value or node.get("handler") == "control.approval":
        return [f"Node '{node_id}': device-by-device targets (role_member) work only on steps"]
    whole_roles = {
        str(selector.get("role", "")).strip()
        for selector in selectors or []
        if isinstance(selector, dict) and selector.get("type") == "role"
    }
    errors: list[str] = []
    for selector in members:
        role = str(selector.get("role", "")).strip()
        device = str(selector.get("device", ""))
        if role in whole_roles:
            errors.append(
                f"Node '{node_id}': target role '{role}' is set both as a whole role "
                "and device by device; keep one"
            )
        if _BRANCH_PROTECTED_HELPER_RE.search(device):
            errors.append(
                f"Node '{node_id}': the device of target role '{role}' may not use "
                "secret(), env(), or file()"
            )
            continue
        if "{{" in device or "{%" in device:
            from jinja2 import TemplateSyntaxError

            from packages.core.templates.filters import CUSTOM_FILTERS
            from packages.core.templates.sandbox import BoundedSandboxedEnvironment

            env = BoundedSandboxedEnvironment()
            env.filters.update(CUSTOM_FILTERS)
            try:
                # Compile, not only parse: an unknown filter or test fails
                # here rather than on the worker when the step runs.
                env.from_string(device)
            except TemplateSyntaxError as exc:
                errors.append(
                    f"Node '{node_id}': the device of target role '{role}' has "
                    f"invalid template syntax: {exc.message}"
                )
    return errors


def _branch_node_errors(
    node_id: str,
    node: dict[str, Any],
    out_edges: dict[tuple[str, str], list[str]],
    node_ids: Container[str],
) -> list[str]:
    """Validate a branch node's cases, mode consistency, expressions, and wiring."""
    errors: list[str] = []
    mode = node.get("branch_mode") or BranchMode.RULES.value
    if mode not in {m.value for m in BranchMode}:
        errors.append(f"Branch node '{node_id}': invalid branch_mode '{mode}'")
        return errors

    cases = node.get("cases")
    if not isinstance(cases, list) or len(cases) == 0:
        errors.append(f"Branch node '{node_id}': must define at least one case")
        return errors

    seen_ids: set[str] = set()
    for idx, case in enumerate(cases):
        if not isinstance(case, dict) or not case.get("id"):
            errors.append(f"Branch node '{node_id}': case #{idx + 1} is missing an id")
            continue
        case_id = str(case["id"])
        if case_id in seen_ids:
            errors.append(f"Branch node '{node_id}': duplicate case id '{case_id}'")
        seen_ids.add(case_id)

        if mode == BranchMode.RULES.value:
            when = case.get("when")
            if not isinstance(when, str) or not when.strip():
                errors.append(
                    f"Branch node '{node_id}': case '{case_id}' is missing a 'when' condition"
                )
            else:
                expr_error = _branch_expression_error(when)
                if expr_error:
                    errors.append(f"Branch node '{node_id}': case '{case_id}' {expr_error}")
        else:
            if case.get("equals") is None:
                errors.append(
                    f"Branch node '{node_id}': case '{case_id}' is missing an 'equals' value"
                )

    if mode == BranchMode.VALUE.value:
        value_expr = node.get("value_expr")
        if not isinstance(value_expr, str) or not value_expr.strip():
            errors.append(f"Branch node '{node_id}': value mode requires 'value_expr'")
        else:
            expr_error = _branch_expression_error(value_expr)
            if expr_error:
                errors.append(f"Branch node '{node_id}': value_expr {expr_error}")

    # Every case outcome and the else outcome must be wired ('error' is optional:
    # unwired means an expression failure fails the run like a failed step). An
    # edge to a node that does not exist leads nowhere, so it does not count.
    unwired = [
        outcome
        for outcome in _branch_outcome_names(node)
        if outcome != OUTCOME_BRANCH_ERROR
        and not any(target in node_ids for target in out_edges.get((node_id, outcome), []))
    ]
    if unwired:
        errors.append(
            f"Branch node '{node_id}': outcomes without an outgoing edge: {', '.join(unwired)}"
        )

    return errors


def _parallel_iterations(node: dict[str, Any]) -> int:
    """Effective concurrent-iteration width of a loop head (1 = sequential).

    Malformed values report as sequential; _loop_parallel_errors raises the
    real complaint about them, and the structural rules must not fire a second
    confusing error on top of it.
    """
    value = node.get("max_parallel_iterations")
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return 1
    return value


def _loop_parallel_errors(node_id: str, node: dict[str, Any], mode: str) -> list[str]:
    """Validate the concurrent-iteration settings of a loop head.

    Parallel iterations are v1-limited to the modes whose iteration set is
    known up front (count / for_each); while/until decide each iteration from
    the previous one's effect, so they cannot be dispatched ahead.
    """
    errors: list[str] = []
    raw = node.get("max_parallel_iterations")
    if raw is not None and (not isinstance(raw, int) or isinstance(raw, bool) or raw < 1):
        errors.append(f"Loop node '{node_id}': max_parallel_iterations must be an integer >= 1")
    elif isinstance(raw, int) and not isinstance(raw, bool) and raw > 100000:
        errors.append(
            f"Loop node '{node_id}': max_parallel_iterations must be an integer <= 100000"
        )

    parallel = _parallel_iterations(node) > 1
    if parallel and mode not in (LoopMode.COUNT.value, LoopMode.FOR_EACH.value):
        errors.append(
            f"Loop node '{node_id}': max_parallel_iterations > 1 is only supported for "
            "count and for_each modes"
        )
    if parallel and node.get("iteration_delay_sec"):
        errors.append(
            f"Loop node '{node_id}': iteration_delay_sec cannot be combined with "
            "max_parallel_iterations > 1"
        )

    policy = node.get("parallel_failure_policy")
    if policy is not None:
        # isinstance first: a stored definition may hold a list/dict here, and
        # an unhashable value would raise from the set membership test rather
        # than report a validation error.
        if not isinstance(policy, str) or policy not in {
            p.value for p in ParallelIterationFailurePolicy
        }:
            errors.append(f"Loop node '{node_id}': invalid parallel_failure_policy '{policy}'")
        elif not parallel:
            errors.append(
                f"Loop node '{node_id}': parallel_failure_policy requires "
                "max_parallel_iterations > 1"
            )
    return errors


def _loop_head_errors(
    node_id: str,
    node: dict[str, Any],
    out_edges: dict[tuple[str, str], list[str]],
) -> list[str]:
    """Validate a loop head's mode, expressions, and required wiring."""
    errors: list[str] = []
    mode = node.get("loop_mode")
    if mode not in {m.value for m in LoopMode}:
        errors.append(f"Loop node '{node_id}': invalid or missing loop_mode")
        return errors

    if mode in (LoopMode.WHILE.value, LoopMode.UNTIL.value):
        cond = node.get("condition")
        if not isinstance(cond, str) or not cond.strip():
            errors.append(f"Loop node '{node_id}': {mode} mode requires a 'condition'")
        else:
            expr_error = _branch_expression_error(cond)
            if expr_error:
                errors.append(f"Loop node '{node_id}': condition {expr_error}")
    elif mode == LoopMode.COUNT.value:
        count = node.get("count")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            errors.append(f"Loop node '{node_id}': count mode requires a non-negative 'count'")
    elif mode == LoopMode.FOR_EACH.value:
        items = node.get("items_expr")
        if not isinstance(items, str) or not items.strip():
            errors.append(f"Loop node '{node_id}': for_each mode requires 'items_expr'")
        else:
            expr_error = _branch_expression_error(items)
            if expr_error:
                errors.append(f"Loop node '{node_id}': items_expr {expr_error}")

    collect = node.get("collect")
    if isinstance(collect, str) and collect.strip():
        expr_error = _branch_expression_error(collect)
        if expr_error:
            errors.append(f"Loop node '{node_id}': collect {expr_error}")

    max_iter = node.get("max_iterations")
    if max_iter is not None and (
        not isinstance(max_iter, int) or isinstance(max_iter, bool) or max_iter < 1
    ):
        errors.append(f"Loop node '{node_id}': max_iterations must be an integer >= 1")

    delay = node.get("iteration_delay_sec")
    if delay is not None and (
        not isinstance(delay, int) or isinstance(delay, bool) or not 0 <= delay <= 3600
    ):
        errors.append(
            f"Loop node '{node_id}': iteration_delay_sec must be an integer between 0 and 3600"
        )
    # count mode: an explicit max_iterations below count silently truncates the
    # loop (it exits via max_iterations before finishing) — surface the
    # contradiction instead of running 'count' semantics that cannot complete.
    if (
        mode == LoopMode.COUNT.value
        and isinstance(max_iter, int)
        and not isinstance(max_iter, bool)
        and isinstance(node.get("count"), int)
        and not isinstance(node.get("count"), bool)
        and node.get("count", 0) > max_iter
    ):
        errors.append(
            f"Loop node '{node_id}': count ({node.get('count')}) exceeds max_iterations "
            f"({max_iter}); the loop would exit via max_iterations before completing"
        )

    # Only on_body_failure='fail' is supported (break/continue are reserved and rejected).
    on_body_failure = node.get("on_body_failure")
    if on_body_failure is not None and on_body_failure != LoopBodyFailurePolicy.FAIL.value:
        errors.append(
            f"Loop node '{node_id}': on_body_failure='{on_body_failure}' is not supported yet "
            "(only 'fail')"
        )

    errors.extend(_loop_parallel_errors(node_id, node, mode))

    if not out_edges.get((node_id, OUTCOME_ITERATE)):
        errors.append(f"Loop node '{node_id}': the 'iterate' outcome must be wired to the body")
    if not out_edges.get((node_id, OUTCOME_DONE)):
        errors.append(f"Loop node '{node_id}': the 'done' outcome must be wired")

    return errors


def _set_vars_errors(node_id: str, node: dict[str, Any]) -> list[str]:
    """Validate a set_vars node's assignments."""
    errors: list[str] = []
    assignments = node.get("assignments")
    if not isinstance(assignments, list) or len(assignments) == 0:
        errors.append(f"Set-vars node '{node_id}': at least one assignment is required")
        return errors
    name_pattern = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,99}$")
    seen: set[str] = set()
    for idx, assignment in enumerate(assignments):
        if not isinstance(assignment, dict):
            errors.append(f"Set-vars node '{node_id}': assignment #{idx + 1} is malformed")
            continue
        name = assignment.get("name")
        if not isinstance(name, str) or not name_pattern.fullmatch(name):
            errors.append(f"Set-vars node '{node_id}': invalid variable name '{name}'")
        elif name in seen:
            errors.append(f"Set-vars node '{node_id}': duplicate variable '{name}'")
        else:
            seen.add(name)
        expr = assignment.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            errors.append(f"Set-vars node '{node_id}': assignment '{name}' has no expression")
        else:
            expr_error = _branch_expression_error(expr)
            if expr_error:
                errors.append(f"Set-vars node '{node_id}': assignment '{name}' {expr_error}")
    return errors


def _parallel_body_errors(
    *,
    head_id: str,
    head: dict[str, Any],
    body: set[str],
    end_id: str | None,
    nodes_by_id: dict[str, dict[str, Any]],
    out_edges: dict[tuple[str, str], list[str]],
    runtime: Any,
) -> list[str]:
    """Body topologies a concurrent loop cannot execute correctly (v1).

    With several iterations in flight the engine scopes per-node execution
    state by the iteration index, but the state fork/join, nested loops and
    set_vars rely on is shared across iterations: join arrivals from different
    iterations would consolidate into one, a nested loop keeps a single
    per-head state, and concurrent run-variable writes race. Steps whose
    handler keeps run state keyed by node id (``node_scoped_state``, e.g.
    tf.plan's working directory) share it across iterations the same way.
    Break edges are rejected because closing the loop mid-flight would abandon
    the iterations still running.
    """
    if _parallel_iterations(head) <= 1:
        return []

    errors: list[str] = []
    forbidden = {
        FlowGraphNodeType.FORK.value: "fork",
        FlowGraphNodeType.JOIN.value: "join",
        FlowGraphNodeType.LOOP.value: "nested loop",
        FlowGraphNodeType.SET_VARS.value: "set_vars",
    }
    for member in sorted(body):
        member_node = nodes_by_id.get(member, {})
        mtype = member_node.get("type")
        # The loop's own end is part of its body; only *other* loop ends
        # indicate a nested loop.
        if mtype == FlowGraphNodeType.LOOP_END.value and member != end_id:
            label = "nested loop"
        else:
            label = forbidden.get(mtype or "", "")
        if label:
            errors.append(
                f"Loop node '{head_id}': {label} '{member}' is not supported inside the body "
                "of a loop with max_parallel_iterations > 1"
            )
        elif has_node_scoped_state(member_node.get("handler")):
            errors.append(
                f"Loop node '{head_id}': step '{member}' ({member_node.get('handler')}) keeps "
                "its run state per step, so it is not supported inside the body of a loop "
                "with max_parallel_iterations > 1; use a sequential loop"
            )

    for member in sorted(body):
        member_node = nodes_by_id.get(member, {})
        for outcome in runtime.node_outcomes(member_node):
            for target in out_edges.get((member, outcome), []):
                if target != head_id and target not in body:
                    errors.append(
                        f"Loop node '{head_id}': break edge from body node '{member}' to "
                        f"'{target}' is not supported with max_parallel_iterations > 1 "
                        "(other iterations would still be running)"
                    )
    return errors


def _loop_structure_errors(
    nodes: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    out_edges: dict[tuple[str, str], list[str]],
    graph: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Validate loop head/end pairing, body containment, and the execution budget.

    Returns (errors, warnings). Uses the compiled runtime to reuse the exact
    body-membership computation the engine relies on.
    """
    errors: list[str] = []
    warnings: list[str] = []

    loop_heads = [n for n in nodes if n.get("type") == FlowGraphNodeType.LOOP.value]
    loop_ends = [n for n in nodes if n.get("type") == FlowGraphNodeType.LOOP_END.value]

    # loop_end -> head reference validation + 1:1 pairing.
    ends_by_head: dict[str, list[str]] = {}
    for end in loop_ends:
        end_id = end.get("id", "")
        ref = end.get("loop_ref")
        if not ref or ref not in nodes_by_id:
            errors.append(f"loop_end '{end_id}': loop_ref '{ref}' does not exist")
            continue
        if nodes_by_id[ref].get("type") != FlowGraphNodeType.LOOP.value:
            errors.append(f"loop_end '{end_id}': loop_ref '{ref}' is not a loop node")
            continue
        ends_by_head.setdefault(ref, []).append(end_id)
        # loop_end must have no outgoing edges (it routes back implicitly).
        if any(src == end_id for (src, _outcome) in out_edges):
            errors.append(f"loop_end '{end_id}': loop_end nodes cannot have outgoing edges")

    for head in loop_heads:
        head_id = head.get("id", "")
        ends = ends_by_head.get(head_id, [])
        if len(ends) == 0:
            errors.append(f"Loop node '{head_id}': no matching loop_end (set loop_ref='{head_id}')")
        elif len(ends) > 1:
            errors.append(
                f"Loop node '{head_id}': multiple loop_end nodes reference it ({', '.join(ends)})"
            )

    if errors:
        # Body analysis is only meaningful once pairing is valid.
        return errors, warnings

    # Compile the runtime to reuse the exact body-membership computation.
    try:
        from apps.worker.flow_graph_runtime import (
            LOOP_EXECUTION_CEILING,
            GraphRuntime,
        )

        runtime = GraphRuntime.compile(graph)
    except Exception as exc:  # pragma: no cover - defensive
        warnings.append(f"Loop analysis skipped (graph did not compile): {exc}")
        return errors, warnings

    for head in loop_heads:
        head_id = head.get("id", "")
        body = runtime.get_loop_body(head_id)
        end_id = runtime.get_loop_end(head_id)
        # The body always contains at least the loop_end; a real body must be
        # reachable from every iterate edge (i.e. the iterate target can reach
        # the loop_end). Otherwise the iterate path escapes and the loop never
        # returns to loop_end.
        iterate_targets = out_edges.get((head_id, OUTCOME_ITERATE), [])
        escaped = [t for t in iterate_targets if t not in body and t != end_id]
        if escaped:
            errors.append(
                f"Loop node '{head_id}': iterate target(s) {', '.join(escaped)} cannot reach the "
                "loop_end (the loop body would never return to the loop head)"
            )
        if not iterate_targets:
            # Also flagged by _loop_head_errors, but keep the analysis honest.
            continue

        # Break legality: a body -> outside edge exits the loop early (break).
        # That is safe only while the body runs a single token at a time; with
        # a fork inside the body a sibling branch could still be running when
        # the breaking token leaves, so break is disallowed there.
        body_has_fork = any(
            nodes_by_id.get(m, {}).get("type") == FlowGraphNodeType.FORK.value for m in body
        )

        errors.extend(
            _parallel_body_errors(
                head_id=head_id,
                head=head,
                body=body,
                end_id=end_id,
                nodes_by_id=nodes_by_id,
                out_edges=out_edges,
                runtime=runtime,
            )
        )

        # Body containment + forbidden topologies (v1 constraints).
        for member in body:
            member_node = nodes_by_id.get(member, {})
            mtype = member_node.get("type")
            # An in-body join must be all-mode + wait so the body fully drains
            # before the loop re-iterates.
            if mtype == FlowGraphNodeType.JOIN.value:
                if (member_node.get("join_mode") or "all") != "all":
                    errors.append(
                        f"Loop node '{head_id}': join '{member}' inside the body must use "
                        "join_mode='all' (other modes can exit before the body drains)"
                    )
                if (member_node.get("cancel_policy") or "wait") != "wait":
                    errors.append(
                        f"Loop node '{head_id}': join '{member}' inside the body must use "
                        "cancel_policy='wait'"
                    )
            # An until_join monitor cannot live inside a loop body.
            handler = member_node.get("handler") or ""
            if member_node.get("type") == FlowGraphNodeType.STEP.value and handler.startswith(
                "monitor."
            ):
                # The settings the worker runs with: config under params.
                settings = _merged_step_config(handler, member_node)
                if settings.get("schedule_mode") == "until_join":
                    errors.append(
                        f"Loop node '{head_id}': until_join monitor '{member}' is not allowed "
                        "inside a loop body"
                    )
            # Boundary edges. A body node may route back to its own head only
            # implicitly (via the loop end) — a direct edge would re-run the
            # current iteration without advancing the index, looping forever.
            # An edge leaving the body is a break: legal unless the body forks.
            for outcome in runtime.node_outcomes(member_node):
                for target in out_edges.get((member, outcome), []):
                    if target == head_id:
                        errors.append(
                            f"Loop node '{head_id}': edge from body node '{member}' back to "
                            "the loop head is not allowed; route to the loop end instead "
                            "(the end port is the only continue path)"
                        )
                    elif target not in body and body_has_fork:
                        errors.append(
                            f"Loop node '{head_id}': break edge from body node '{member}' to "
                            f"'{target}' is not allowed because the loop body contains a fork "
                            "(a parallel branch could still be running when the loop exits)"
                        )

    # Entry containment: the only way into a loop body is through its head
    # (the head arms loop state and pushes the token's loop frame; a token
    # sneaking into the body mid-iteration corrupts the iteration or fails
    # hard at the loop end's frame check).
    for head in loop_heads:
        head_id = head.get("id", "")
        body = runtime.get_loop_body(head_id)
        for (src, _outcome), targets in out_edges.items():
            if src == head_id or src in body:
                continue
            for target in targets:
                if target in body:
                    errors.append(
                        f"Loop node '{head_id}': edge from '{src}' enters the loop body at "
                        f"'{target}'; a loop may only be entered through its head node"
                    )

    # Nesting discipline: two loop bodies must be disjoint or properly nested
    # (one head inside the other's body). Partial overlap means the shared
    # nodes belong to two iteration scopes at once, which the per-iteration
    # reset cannot handle.
    for i, head_a in enumerate(loop_heads):
        a_id = head_a.get("id", "")
        body_a = runtime.get_loop_body(a_id)
        for head_b in loop_heads[i + 1 :]:
            b_id = head_b.get("id", "")
            body_b = runtime.get_loop_body(b_id)
            a_in_b = a_id in body_b
            b_in_a = b_id in body_a
            if a_in_b and b_in_a:
                # Overlapping (non-nested) loops always compute as mutual
                # containment: each head reaches the other's loop end through
                # the shared segment, pulling it into the other's body.
                errors.append(
                    f"Loop nodes '{a_id}' and '{b_id}': bodies overlap (the loops "
                    "mutually contain each other); loops must be disjoint or fully nested"
                )
            elif a_in_b or b_in_a:
                continue  # properly nested
            elif body_a & body_b:
                shared = body_a & body_b
                errors.append(
                    f"Loop nodes '{a_id}' and '{b_id}': bodies overlap without nesting "
                    f"(shared node(s): {', '.join(sorted(shared))}); loops must be "
                    "disjoint or fully nested"
                )

    # Concurrent entry: loop state is per-head (one active pass at a time), so
    # two parallel fork branches must not both lead into the same loop head
    # before a join consolidates them.
    for fork in nodes:
        if fork.get("type") != FlowGraphNodeType.FORK.value:
            continue
        fork_id = fork.get("id", "")
        branch_targets: list[str] = []
        for outcome in runtime.node_outcomes(fork):
            branch_targets.extend(out_edges.get((fork_id, outcome), []))
        if len(branch_targets) < 2:
            continue
        heads_reached: dict[str, list[str]] = {}
        for branch_target in branch_targets:
            visited: set[str] = set()
            stack = [branch_target]
            while stack:
                nid = stack.pop()
                if nid in visited:
                    continue
                visited.add(nid)
                nnode = nodes_by_id.get(nid, {})
                ntype = nnode.get("type")
                if ntype == FlowGraphNodeType.JOIN.value:
                    # A join consolidates the branch; past it is single-token.
                    continue
                if ntype == FlowGraphNodeType.LOOP.value:
                    heads_reached.setdefault(nid, []).append(branch_target)
                for outcome in runtime.node_outcomes(nnode):
                    for nxt in out_edges.get((nid, outcome), []):
                        if nxt not in visited:
                            stack.append(nxt)
        for head_id, branches in heads_reached.items():
            if len(branches) >= 2:
                errors.append(
                    f"Loop node '{head_id}': reachable from multiple parallel branches of "
                    f"fork '{fork_id}' (via {', '.join(branches)}); a loop cannot be "
                    "entered concurrently — join the branches first"
                )

    # Execution-budget estimate: each node executes once per iteration of every
    # loop that encloses it, so its cost is the PRODUCT of the max_iterations of
    # its loop-nesting chain. Summing that product over all nodes captures nested
    # loops multiplicatively (an additive per-head sum badly under-counts).
    def _max_iter(node_id: str) -> int:
        node = nodes_by_id.get(node_id, {})
        raw = node.get("max_iterations")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            return raw
        # Mirror the engine's mode-aware default: count-mode loops iterate
        # their configured count; other modes fall back to the runaway guard.
        if node.get("loop_mode") == "count":
            count = node.get("count")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
                return count
        return DEFAULT_LOOP_MAX_ITERATIONS

    total_budget = 0
    for node in nodes:
        # Group containers are visual-only: the scheduler skips them before
        # the execution counter increments, so they consume no budget. Every
        # other type (including loop_end and terminals) does count — the
        # estimate must mirror the runtime cap it guards.
        if node.get("type") == FlowGraphNodeType.GROUP.value:
            continue
        node_id = node.get("id", "")
        multiplier = 1
        enclosing = runtime.enclosing_loop(node_id)
        guard = 0
        while enclosing is not None and guard < 64:
            multiplier *= _max_iter(enclosing)
            enclosing = runtime.enclosing_loop(enclosing)
            guard += 1
        total_budget += multiplier

    # Reject/warn against the flow's effective cap (its configured budget,
    # clamped to the ceiling, else the runtime default).
    configured = graph.get("max_total_node_executions")
    # Inline isinstance so the type checker narrows `configured` for min();
    # the flag also keys the cap-raise hint below (a malformed value gets the
    # default guidance, not silence).
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        configured_valid = True
        effective_cap = min(configured, LOOP_EXECUTION_CEILING)
    else:
        configured_valid = False
        effective_cap = GraphRuntime.max_total_node_executions  # dataclass default (750)

    if total_budget > effective_cap:
        errors.append(
            f"Loop execution budget too large (~{total_budget} node executions > "
            f"{effective_cap}); reduce max_iterations or loop body size"
            + (
                ""
                if configured_valid
                else f", or raise max_total_node_executions (up to {LOOP_EXECUTION_CEILING})"
            )
        )
    elif total_budget > int(effective_cap * 0.8):
        warnings.append(
            f"Large loop execution budget (~{total_budget} of {effective_cap} node executions); "
            "consider reducing max_iterations or body size to keep run history small"
        )

    in_loop_body = set().union(*(runtime.get_loop_body(h.get("id", "")) for h in loop_heads))
    warnings.extend(_role_member_outside_loop_warnings(nodes, in_loop_body))

    return errors, warnings


#: ``loop.`` / ``loops.`` (or ``loop[``) as a name in a template, not inside another word.
_LOOP_NAME_RE = re.compile(r"(?<![\w.])loops?\s*[.\[]")


def _role_member_outside_loop_warnings(
    nodes: list[dict[str, Any]], in_loop_body: set[str]
) -> list[str]:
    """Warn about ``role_member`` devices that read ``loop`` outside any loop body.

    Outside a loop ``loop`` and ``loops`` are undefined, so such a step fails
    every time it runs. A warning, not an error: the value may sit behind a
    ``default`` filter or an ``is defined`` test that makes it safe.
    """
    warnings: list[str] = []
    for node in nodes:
        node_id = node.get("id", "")
        if node_id in in_loop_body:
            continue
        selectors = node.get("target_selectors")
        for selector in role_member_selectors(selectors if isinstance(selectors, list) else []):
            if _LOOP_NAME_RE.search(str(selector.get("device", ""))):
                warnings.append(
                    f"Node '{node_id}': the device of target role "
                    f"'{selector.get('role')}' reads loop values, but the step is not "
                    "inside a loop body; it fails when it runs"
                )
    return warnings


def _duplicate_edge_errors(edges: list[Any]) -> list[str]:
    """Errors for edges sharing the identity quadruple (source, outcome, target, type).

    Edges have no ids; the quadruple is their identity. Duplicates are always
    a mistake — an execution duplicate routes a second token to the target,
    a termination duplicate stops the same monitor twice. Duplicates cannot
    be created in the editor; they only appear via raw PUT or hand-written
    YAML, so this both gates commits and backs the advisory validation.
    """
    errors: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source = edge.get("source")
        source_outcome = edge.get("source_outcome")
        target = edge.get("target")
        edge_type = edge.get("edge_type") or edge.get("type") or "execution"
        if not (source and source_outcome and target):
            continue
        key = (source, source_outcome, target, edge_type)
        if key in seen:
            kind = " termination" if edge_type == "termination" else ""
            errors.append(f"Duplicate{kind} edge from '{source}' ({source_outcome}) to '{target}'")
        seen.add(key)
    return errors


def _duplicate_edge_commit_errors(definition: dict[str, Any] | None) -> list[str]:
    """Duplicate-edge errors extracted from a raw definition blob (commit gate)."""
    if not isinstance(definition, dict):
        return []
    graph = definition.get("graph")
    if not isinstance(graph, dict):
        return []
    return _duplicate_edge_errors(graph.get("edges") or [])


def _control_flow_commit_errors(definition: dict[str, Any] | None) -> list[str]:
    """Structural control-flow errors that block a commit.

    Full graph validation stays advisory (``POST /flows/{id}/validate``), but a
    branch / loop / set_vars structural error does not fail loudly at runtime —
    an unwired selected case silently drops its token and an unpaired loop head
    never re-arms. Graphs that contain control-flow nodes are therefore gated
    on this subset before they can be committed (and thus run).
    """
    if not isinstance(definition, dict):
        return []
    graph = definition.get("graph")
    if not isinstance(graph, dict):
        return []
    size_error = graph_size_error(graph)
    if size_error:
        return [size_error]
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    # Target selectors that narrow a role by a run-time value are checked on
    # every graph, with or without control-flow nodes.
    member_errors = [
        error
        for n in nodes
        for error in _role_member_selector_errors(n.get("id") or "", n, str(n.get("type") or ""))
    ]
    # And a step's device-transport override.
    member_errors.extend(
        error
        for n in nodes
        for error in _step_transport_errors(n.get("id") or "", n, str(n.get("type") or ""))
    )
    # So is who decides an approval: a node naming an unknown approval provider
    # could never be decided.
    member_errors.extend(
        error for n in nodes for error in _external_approval_errors(n.get("id") or "", n)
    )
    control_types = {
        FlowGraphNodeType.BRANCH.value,
        FlowGraphNodeType.DECISION.value,
        FlowGraphNodeType.LOOP.value,
        FlowGraphNodeType.LOOP_END.value,
        FlowGraphNodeType.SET_VARS.value,
    }
    if not any(n.get("type") in control_types or _is_misplaced_decision_handler(n) for n in nodes):
        return member_errors

    nodes_by_id: dict[str, dict[str, Any]] = {n["id"]: n for n in nodes if n.get("id")}
    out_edges: dict[tuple[str, str], list[str]] = {}
    for edge in graph.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        if (edge.get("edge_type") or edge.get("type")) == "termination":
            continue
        key = (edge.get("source"), edge.get("source_outcome", ""))
        out_edges.setdefault(key, []).append(edge.get("target"))

    errors: list[str] = list(member_errors)
    for node in nodes:
        node_id = node.get("id") or ""
        node_type = node.get("type")
        if node_type == FlowGraphNodeType.BRANCH.value:
            errors.extend(_branch_node_errors(node_id, node, out_edges, nodes_by_id))
        elif node_type == FlowGraphNodeType.DECISION.value:
            errors.extend(_decision_node_errors(node_id, node, out_edges, nodes_by_id))
        elif _is_misplaced_decision_handler(node):
            errors.append(_MISPLACED_DECISION_HANDLER_ERROR.format(node_id=node_id))
        elif node_type == FlowGraphNodeType.LOOP.value:
            errors.extend(_loop_head_errors(node_id, node, out_edges))
        elif node_type == FlowGraphNodeType.SET_VARS.value:
            errors.extend(_set_vars_errors(node_id, node))
    loop_errors, _loop_warnings = _loop_structure_errors(nodes, nodes_by_id, out_edges, graph)
    errors.extend(loop_errors)
    return errors


@router.post(
    "/{flow_id}/validate",
    response_model=FlowValidation,
    responses=AUTH_ERROR_RESPONSES,
)
async def validate_flow(
    flow_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> FlowValidation:
    """Validate a flow definition (v2 graph-based).

    Checks:
    - Exactly one start node exists
    - Node IDs are unique
    - All edges reference valid nodes
    - At least one reachable terminal path exists
    - Cycle detection
    """
    result = await db.execute(select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id))
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")
    return await _validate_flow_definition(db, flow, flow.definition_json)


async def _validate_flow_definition(
    db: AsyncSession,
    flow: FlowDefinitionModel,
    definition: dict[str, Any],
) -> FlowValidation:
    """Run the commit-time checks on *definition* as *flow*'s draft.

    The stored draft by default (:func:`validate_flow`); the YAML tab passes
    the definition it is about to save, so it can show what would block a
    commit before anything is written.
    """
    errors: list[str] = []
    warnings: list[str] = []

    env_file_refs = find_env_file_refs(definition, "definition")
    if env_file_refs:
        errors.append(env_file_refs_error(env_file_refs))
    for output_id, output_def in get_flow_output_definitions(definition).items():
        try:
            FlowOutputDefinition.model_validate(output_def)
        except ValidationError as exc:
            errors.append(f"Flow output '{output_id}' is invalid: {exc}")

    inputs = definition.get("inputs", {})
    # Valid `{{ inputs.X }}` targets: legacy definition inputs plus interface-graph
    # form fields (migrated flows carry their inputs only in the interface graph).
    valid_input_names = set(inputs) | _interface_graph_input_field_ids(definition.get("form"))
    window_inputs = _time_window_input_fields(definition.get("form"))

    graph = definition.get("graph")
    if not graph:
        errors.append("Flow is missing graph definition")
        return FlowValidation(
            valid=False,
            errors=errors,
            warnings=warnings,
            step_count=0,
            input_count=len(valid_input_names),
        )

    # v2 Graph Validation
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    size_error = graph_size_error(graph)
    if size_error:
        errors.append(size_error)
        return FlowValidation(
            valid=False,
            errors=errors,
            warnings=warnings,
            step_count=0,
            input_count=len(valid_input_names),
        )

    # Build node lookup
    node_ids: set[str] = set()
    nodes_by_id: dict[str, dict] = {}
    for node in nodes:
        node_id = node.get("id", "")
        if node_id in node_ids:
            errors.append(f"Duplicate node ID: '{node_id}'")
        node_ids.add(node_id)
        nodes_by_id[node_id] = node

    # Auto-detect start node (must be exactly one node with type='start')
    start_nodes = [n.get("id", "") for n in nodes if n.get("type") == FlowGraphNodeType.START.value]
    if len(start_nodes) == 0:
        errors.append("Graph must contain exactly one 'start' node")
        start_node_id = None
    elif len(start_nodes) > 1:
        errors.append(f"Graph has multiple start nodes: {', '.join(start_nodes)}")
        start_node_id = start_nodes[0]
    else:
        start_node_id = start_nodes[0]

    # Validate edges (exclude termination edges from execution-related checks)
    out_edges: dict[tuple[str, str], list[str]] = {}  # (source, outcome) -> [targets]
    for edge in edges:
        source = edge.get("source")
        target = edge.get("target")
        source_outcome = edge.get("source_outcome", "")
        edge_type = edge.get("edge_type") or edge.get("type")
        edge_label = edge_ref(source, source_outcome, target, edge_type)

        # Skip termination edges from execution-related validations
        if edge_type == "termination":
            continue

        if source not in node_ids:
            errors.append(f"Edge '{edge_label}': source '{source}' not found")
        if target not in node_ids:
            errors.append(f"Edge '{edge_label}': target '{target}' not found")
        if not source_outcome:
            errors.append(f"Edge '{edge_label}': missing source_outcome")
        elif nodes_by_id.get(source, {}).get("type") in (
            FlowGraphNodeType.PAUSE.value,
            FlowGraphNodeType.WAIT_WINDOW.value,
        ) and source_outcome not in {"success", "failure"}:
            source_type = nodes_by_id.get(source, {}).get("type")
            errors.append(
                f"Edge '{edge_label}': {source_type} nodes do not support the "
                f"'{source_outcome}' outcome"
            )
        elif nodes_by_id.get(source, {}).get(
            "type"
        ) == FlowGraphNodeType.BRANCH.value and source_outcome not in set(
            _branch_outcome_names(nodes_by_id.get(source, {}))
        ):
            errors.append(
                f"Edge '{edge_label}': branch node '{source}' has no outcome '{source_outcome}'"
            )
        elif nodes_by_id.get(source, {}).get(
            "type"
        ) == FlowGraphNodeType.DECISION.value and source_outcome not in set(
            _decision_outcome_names(nodes_by_id.get(source, {}))
        ):
            errors.append(
                f"Edge '{edge_label}': decision node '{source}' has no outcome '{source_outcome}'"
            )
        elif nodes_by_id.get(source, {}).get(
            "type"
        ) == FlowGraphNodeType.LOOP.value and source_outcome not in {
            OUTCOME_ITERATE,
            OUTCOME_DONE,
            OUTCOME_MAX_ITERATIONS,
        }:
            errors.append(
                f"Edge '{edge_label}': loop node '{source}' has no outcome '{source_outcome}'"
            )
        elif nodes_by_id.get(source, {}).get(
            "type"
        ) == FlowGraphNodeType.SET_VARS.value and source_outcome not in {
            OUTCOME_SUCCESS,
            OUTCOME_SET_VARS_ERROR,
        }:
            errors.append(
                f"Edge '{edge_label}': set_vars node '{source}' has no outcome '{source_outcome}'"
            )

        # Disallow edges into start node
        if target == start_node_id:
            warnings.append(f"Edge '{edge_label}': edges into start node are not recommended")

        # Build outgoing edges map
        key = (source, source_outcome)
        if key not in out_edges:
            out_edges[key] = []
        out_edges[key].append(target)

    # Build incoming edges map for fan-in validation (exclude termination edges)
    in_edges: dict[str, list[str]] = {}  # target -> [sources]
    for edge in edges:
        edge_type = edge.get("edge_type") or edge.get("type")
        if edge_type == "termination":
            continue
        target = edge.get("target")
        source = edge.get("source")
        if target and source:
            if target not in in_edges:
                in_edges[target] = []
            in_edges[target].append(source)

    # Validate fan-out: only Fork nodes can have multiple outgoing edges per handle
    for (source, outcome), targets in out_edges.items():
        if len(targets) > 1:
            source_node = nodes_by_id.get(source, {})
            if source_node.get("type") != FlowGraphNodeType.FORK.value:
                errors.append(
                    f"Node '{source}': has {len(targets)} outgoing edges from handle '{outcome}', "
                    "but only Fork nodes can have multiple outgoing edges (fan-out)"
                )

    # Check for duplicate edges. Edges carry no id — the quadruple
    # (source, source_outcome, target, type) IS their identity, so two
    # identical quadruples are always a mistake (termination edges included:
    # a duplicate would terminate the same monitor twice).
    errors.extend(_duplicate_edge_errors(edges))

    # Note: We allow step nodes to have multiple incoming edges to support "continue on error"
    # patterns where both success and failure edges from the same source go to the same target.
    # Join and Terminal nodes are explicitly designed for fan-in (multiple branches converging).

    # Validate executable nodes have required fields
    fork_count = 0
    join_count = 0
    group_count = 0
    group_ids: set[str] = set()
    # One walk per request: sibling flow.run nodes reuse each other's lookups.
    nested_flow_walk = _NestedFlowWalk()

    for node in nodes:
        node_id = node.get("id", "unknown")
        node_type = node.get("type")
        errors.extend(_role_member_selector_errors(node_id, node, str(node_type or "")))
        errors.extend(_step_transport_errors(node_id, node, str(node_type or "")))

        if node_type == FlowGraphNodeType.FORK.value:
            fork_count += 1
            # Fork nodes should have at least one outgoing edge
            # (Warning for < 2 is added later for meaningful parallelism)
            fork_edges = []
            for edge in edges:
                if edge.get("source") == node_id:
                    fork_edges.append(edge)
            if len(fork_edges) < 1:
                errors.append(f"Fork node '{node_id}': must have at least one outgoing edge")
            elif len(fork_edges) < 2:
                warnings.append(
                    f"Fork node '{node_id}': has only {len(fork_edges)} outgoing edge(s), "
                    "consider adding more branches for parallelism"
                )

        elif node_type == FlowGraphNodeType.JOIN.value:
            join_count += 1
            # Join nodes must have mode set
            join_mode = node.get("join_mode")
            if not join_mode:
                errors.append(f"Join node '{node_id}': missing 'join_mode' (all or any)")

            # Join nodes should have incoming execution edges (exclude termination edges)
            # Check both "type" and "edge_type" since schema uses edge_type
            incoming_edges = [
                e
                for e in edges
                if e.get("target") == node_id
                and e.get("type") != "termination"
                and e.get("edge_type") != "termination"
            ]
            if len(incoming_edges) < 1:
                errors.append(
                    f"Join node '{node_id}': must have at least one incoming execution edge"
                )

        elif node_type == FlowGraphNodeType.GROUP.value:
            group_count += 1
            group_ids.add(node_id)

        elif node_type == FlowGraphNodeType.BRANCH.value:
            errors.extend(_branch_node_errors(node_id, node, out_edges, nodes_by_id))

        elif node_type == FlowGraphNodeType.LOOP.value:
            errors.extend(_loop_head_errors(node_id, node, out_edges))

        elif node_type == FlowGraphNodeType.SET_VARS.value:
            errors.extend(_set_vars_errors(node_id, node))

        elif node_type == FlowGraphNodeType.LOOP_END.value:
            # Structural pairing/containment validated in _loop_structure_errors.
            pass

        elif node_type in (
            FlowGraphNodeType.STEP.value,
            FlowGraphNodeType.APPROVAL.value,
            FlowGraphNodeType.DECISION.value,
            FlowGraphNodeType.PAUSE.value,
            FlowGraphNodeType.WAIT_WINDOW.value,
        ):
            if node_type == FlowGraphNodeType.DECISION.value:
                errors.extend(_decision_node_errors(node_id, node, out_edges, nodes_by_id))
            elif _is_misplaced_decision_handler(node):
                errors.append(_MISPLACED_DECISION_HANDLER_ERROR.format(node_id=node_id))
            errors.extend(_external_approval_errors(node_id, node))
            if _is_wait_window_node(node):
                window_errors, window_warnings = _wait_window_node_problems(
                    node_id, node, window_inputs
                )
                errors.extend(window_errors)
                warnings.extend(window_warnings)
            handler = node.get("handler", "")
            if not handler or "." not in handler:
                errors.append(f"Node '{node_id}': Invalid handler format '{handler}'")
            elif node_type == FlowGraphNodeType.STEP.value and handler != "control.approval":
                errors.extend(_step_handler_config_errors(node_id, handler, node))
                errors.extend(f"Node '{node_id}': {error}" for error in step_target_errors(node))
                warnings.extend(
                    f"Node '{node_id}': {warning}" for warning in step_target_warnings(node)
                )
                warnings.extend(
                    _step_timeout_warnings(
                        node_id, handler, node, definition.get("step_timeout_seconds")
                    )
                )
                if handler == _RUN_FLOW_HANDLER and isinstance(node, dict):
                    child_errors, child_warnings = await _validate_run_flow_node(
                        db,
                        parent_flow=flow,
                        parent_definition=definition,
                        node=node,
                        walk=nested_flow_walk,
                    )
                    errors.extend(child_errors)
                    warnings.extend(child_warnings)

            # Validate trigger_limit on step nodes only
            trigger_limit = node.get("trigger_limit")
            if trigger_limit is not None:
                if node_type in (
                    FlowGraphNodeType.APPROVAL.value,
                    FlowGraphNodeType.PAUSE.value,
                    FlowGraphNodeType.WAIT_WINDOW.value,
                ):
                    errors.append(
                        f"Node '{node_id}' (type={node_type}): trigger_limit is not supported on {node_type} nodes"
                    )
                elif (
                    isinstance(trigger_limit, bool)
                    or not isinstance(trigger_limit, int)
                    or trigger_limit < 0
                ):
                    errors.append(
                        f"Node '{node_id}' (type={node_type}): trigger_limit must be a non-negative integer, got '{trigger_limit}'"
                    )

            # Check input references in params
            params = node.get("params", {})
            for key, value in params.items():
                if isinstance(value, str) and "{{inputs." in value:
                    matches = re.findall(r"\{\{inputs\.(\w+)\}\}", value)
                    for match in matches:
                        if match not in valid_input_names:
                            errors.append(
                                f"Node '{node_id}': param '{key}' references "
                                f"undefined input '{{{{inputs.{match}}}}}'"
                            )

        # Branch/set_vars support trigger_limit like step nodes (loop back-edges)
        if node_type in (FlowGraphNodeType.BRANCH.value, FlowGraphNodeType.SET_VARS.value):
            trigger_limit = node.get("trigger_limit")
            if trigger_limit is not None and (
                isinstance(trigger_limit, bool)
                or not isinstance(trigger_limit, int)
                or trigger_limit < 0
            ):
                errors.append(
                    f"Node '{node_id}' (type={node_type}): trigger_limit must be a non-negative integer, got '{trigger_limit}'"
                )

        # Reject trigger_limit on node types that do not support it
        if (
            node_type
            not in (
                FlowGraphNodeType.STEP.value,
                FlowGraphNodeType.APPROVAL.value,  # handled above
                FlowGraphNodeType.PAUSE.value,  # handled above
                FlowGraphNodeType.WAIT_WINDOW.value,  # handled above
                FlowGraphNodeType.BRANCH.value,  # handled above
                FlowGraphNodeType.SET_VARS.value,  # handled above
            )
            and node.get("trigger_limit") is not None
        ):
            errors.append(
                f"Node '{node_id}' (type={node_type}): trigger_limit is only valid on "
                "step, branch, and set_vars nodes"
            )

        # Validate scope_id references a valid group
        scope_id = node.get("scope_id")
        if scope_id and scope_id not in node_ids:
            errors.append(f"Node '{node_id}': scope_id '{scope_id}' not found")

    # Validate scope_id references a visual container (group or loop). Note:
    # scope_id is purely visual containment; loop *execution* membership is
    # computed from iterate->loop_end reachability, not scope_id.
    _container_types = {FlowGraphNodeType.GROUP.value, FlowGraphNodeType.LOOP.value}
    for node in nodes:
        scope_id = node.get("scope_id")
        if scope_id:
            referenced_node = nodes_by_id.get(scope_id, {})
            if referenced_node.get("type") not in _container_types:
                errors.append(
                    f"Node '{node.get('id')}': scope_id '{scope_id}' must reference a group or "
                    "loop node"
                )

    # Loop structural validation (head/end pairing, body containment, budget).
    # Runs in a thread: it compiles the graph, which is CPU work.
    loop_errors, loop_warnings = await asyncio.to_thread(
        _loop_structure_errors, nodes, nodes_by_id, out_edges, graph
    )
    errors.extend(loop_errors)
    warnings.extend(loop_warnings)

    # Warn on fork/join imbalance
    if fork_count != join_count and (fork_count > 0 or join_count > 0):
        warnings.append(f"Fork/join imbalance: {fork_count} fork(s) but {join_count} join(s)")

    # Check for terminal path reachability (BFS from start)
    has_terminal_path = False
    has_cycle = False
    unreachable_nodes: set[str] = set(node_ids)

    if start_node_id and start_node_id in node_ids:
        visited: set[str] = set()
        stack: list[tuple[str, set[str]]] = [(start_node_id, set())]

        while stack:
            current, path = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            unreachable_nodes.discard(current)

            current_node = nodes_by_id.get(current, {})
            node_type = current_node.get("type")

            if node_type == FlowGraphNodeType.TERMINAL.value:
                has_terminal_path = True

            # Get outcomes based on node type
            if node_type == FlowGraphNodeType.START.value:
                outcomes = ["start"]
            elif node_type == FlowGraphNodeType.STEP.value:
                outcomes = ["success", "failure", "cancelled"]
            elif node_type == FlowGraphNodeType.APPROVAL.value:
                outcomes = ["approved", "rejected", "expired", "cancelled"]
            elif node_type == FlowGraphNodeType.DECISION.value:
                outcomes = _decision_outcome_names(current_node)
            elif node_type in (
                FlowGraphNodeType.PAUSE.value,
                FlowGraphNodeType.WAIT_WINDOW.value,
            ):
                outcomes = ["success", "failure"]
            elif node_type == FlowGraphNodeType.FORK.value:
                outcomes = ["fork"]
            elif node_type == FlowGraphNodeType.JOIN.value:
                outcomes = ["joined", "join_failed"]
            elif node_type == FlowGraphNodeType.BRANCH.value:
                outcomes = _branch_outcome_names(current_node)
            elif node_type == FlowGraphNodeType.LOOP.value:
                outcomes = [OUTCOME_ITERATE, OUTCOME_DONE, OUTCOME_MAX_ITERATIONS]
            elif node_type == FlowGraphNodeType.SET_VARS.value:
                outcomes = [OUTCOME_SUCCESS, OUTCOME_SET_VARS_ERROR]
            elif node_type == FlowGraphNodeType.LOOP_END.value:
                # loop_end routes back to its head implicitly (no forward edges).
                outcomes = []
            elif node_type == FlowGraphNodeType.GROUP.value:
                # Groups are visual containers, not execution nodes
                # Skip during traversal (children handle their own edges)
                outcomes = []
            else:
                outcomes = []

            for outcome in outcomes:
                targets = out_edges.get((current, outcome), [])
                for target in targets:
                    if target in path:
                        has_cycle = True
                    elif target not in visited:
                        stack.append((target, path | {current}))

    if not has_terminal_path:
        errors.append("No reachable terminal node from start")

    # Filter group nodes from unreachable warning (they are visual containers, not execution nodes)
    unreachable_non_group = {
        nid
        for nid in unreachable_nodes
        if nodes_by_id.get(nid, {}).get("type") != FlowGraphNodeType.GROUP.value
    }
    if unreachable_non_group:
        warnings.append(f"Unreachable nodes: {', '.join(sorted(unreachable_non_group))}")

    if has_cycle:
        warnings.append(
            "Graph contains cycles (guarded by the per-run node-execution budget, default 750)"
        )

    graph_stats = FlowGraphStats(
        node_count=len(nodes),
        edge_count=len(edges),
        has_cycle=has_cycle,
        has_unreachable_nodes=len(unreachable_non_group) > 0,
        fork_count=fork_count,
        join_count=join_count,
        group_count=group_count,
    )

    return FlowValidation(
        valid=len(errors) == 0,
        errors=errors,
        warnings=warnings,
        step_count=0,
        input_count=len(valid_input_names),
        graph_stats=graph_stats,
    )


@router.patch(
    "/{flow_id}/pin",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Flow not found", "model": ErrorDetail},
    },
)
async def set_flow_pinned(
    flow_id: UUID,
    request: FlowPinUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Pin or unpin a flow.

    Deliberately not part of the flow save: a pin is one bit decided from the
    list, and running it through the full update would rewrite the draft
    definition and stamp ``draft_updated_at`` just to move a card. A
    git-read-only flow can still be pinned, because the pin is this
    organization's own ordering and never travels back to the repository.
    """
    result = await db.execute(select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id))
    flow = result.scalar_one_or_none()
    if not flow or flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow not found")

    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )
    actor_sub, actor_username = get_actor_info(principal)

    flow.pinned = request.pinned
    flow.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
    )

    await db.commit()
    await db.refresh(flow)
    return FlowDefinition.model_validate(flow)


@router.patch(
    "/{flow_id}/manual-runs",
    response_model=FlowDefinition,
    responses={
        **AUTH_ERROR_RESPONSES,
        404: {"description": "Flow not found", "model": ErrorDetail},
    },
)
async def set_flow_manual_runs(
    flow_id: UUID,
    request: FlowManualRunsUpdate,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Allow or refuse runs of this flow that a person starts by hand.

    Deliberately not part of the flow save, and deliberately not versioned in
    ``definition_json``: this is the fourth trigger's on/off switch, and it
    behaves like the other three. Pausing a schedule or disabling a webhook
    takes effect at once, without a commit, so this does too -- routing it
    through the full flow update would rewrite the draft and stamp
    ``draft_updated_at`` to flip one bit. Being a column also means it applies
    to every version, so it cannot be walked around by hand-starting an older
    committed version that predates it.

    A git-linked flow can still be switched, the way it can still be pinned,
    and for the same reason: a pull brings the definition, not this
    organization's decision about who may start it. A push does write the switch
    to the repository, and a bundle importing a flow that does not exist here
    yet honours what the bundle says.
    """
    result = await db.execute(select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id))
    flow = result.scalar_one_or_none()
    if not flow or flow.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Flow not found")

    before_state = entity_to_dict(
        flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
    )
    actor_sub, actor_username = get_actor_info(principal)

    flow.manual_runs_enabled = request.manual_runs_enabled
    flow.updated_by = actor_sub

    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action="update",
        outcome="success",
        resource_type="flow",
        resource_id=str(flow.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=before_state,
        after_state=entity_to_dict(
            flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
    )

    await db.commit()
    await db.refresh(flow)
    return FlowDefinition.model_validate(flow)


@router.post(
    "/{flow_id}/duplicate",
    response_model=FlowDefinition,
    status_code=201,
    responses=AUTH_ERROR_RESPONSES,
)
async def duplicate_flow(
    flow_id: UUID,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> FlowDefinition:
    """Duplicate a flow definition.

    Creates a copy of the flow with name 'flow-<timestamp>-<random>' and version 1.
    """
    result = await db.execute(select(FlowDefinitionModel).where(FlowDefinitionModel.id == flow_id))
    flow = result.scalar_one_or_none()
    if not flow:
        raise HTTPException(status_code=404, detail="Flow not found")

    # Generate new name with timestamp and random suffix
    new_name = generate_unique_name("flow")

    # Check if this name already exists and find next version
    result = await db.execute(
        select(FlowDefinitionModel)
        .where(FlowDefinitionModel.name == new_name)
        .order_by(FlowDefinitionModel.version.desc())
        .limit(1)
    )
    existing = result.scalar_one_or_none()
    version = (existing.version + 1) if existing else 1

    # Create new flow with copied definition
    copied_definition = flow.definition_json.copy()
    _ensure_known_step_handlers(copied_definition)
    _ensure_run_container_uses_params_only(copied_definition)
    _ensure_no_env_file_refs(copied_definition)
    _ensure_run_container_host_access_authorized(copied_definition, principal)
    _ensure_run_container_egress_authorized(copied_definition, principal)

    new_flow = FlowDefinitionModel(
        id=uuid4(),
        name=new_name,
        version=version,
        description=flow.description,
        # A duplicate keeps its source's tags: forking a shared template into
        # this org should land it in the same team/domain grouping.
        tags=dict(flow.tags or {}),
        # ...and its manual-run switch, unlike the pin: a copy of a subflow is
        # still a subflow, so it must not silently become hand-startable.
        manual_runs_enabled=flow.manual_runs_enabled,
        definition_json=copied_definition,
        created_at=datetime.now(UTC),
    )
    db.add(new_flow)
    await emit_audit_log(
        db=db,
        event_type="entity.created",
        action="duplicate",
        outcome="success",
        resource_type="flow",
        after_state=entity_to_dict(
            new_flow, FLOW_AUDIT_SNAPSHOT_FIELDS, digest_fields=FLOW_AUDIT_DIGEST_FIELDS
        ),
        extra_details={"source_flow_id": str(flow.id), "source_flow_name": flow.name},
        entity=new_flow,
        actor=principal,
    )
    await db.commit()
    await db.refresh(new_flow)

    logger.info(
        json.dumps(
            {
                "action": "duplicate_flow",
                "source_flow_id": str(flow_id),
                "new_flow_id": str(new_flow.id),
                "name": new_flow.name,
                "version": new_flow.version,
            }
        )
    )

    return FlowDefinition.model_validate(new_flow)
