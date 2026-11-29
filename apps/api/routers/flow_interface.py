# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow Interface Builder endpoints.

The interface graph is stored inside ``definition_json["form"]``
(versioned with the flow; edited via the flow editor's Form tab and saved with
the flow draft). The runtime contract is never persisted — it is compiled on
demand from the graph, so it can never go stale relative to the definition.

RBAC is enforced centrally by RBACMiddleware via auth/actions.yaml + auth/routes.yaml.
No ``dependencies=[Require*]`` route guards are used here.
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import InterfaceNodeKind, InterfaceProblemSeverity
from packages.core.settings import get_settings
from packages.core.templates import contains_jinja

from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import Device, FlowAttachment, FlowDefinition, FlowDefinitionVersion
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    CompiledInterfaceContract,
    FieldTypeManifest,
    InterfaceGraph,
    InterfaceGraphResponse,
    InterfaceNode,
    InterfaceOptionsRequest,
    InterfaceOptionsResponse,
    InterfacePreviewResolveRequest,
    InterfacePreviewResolveResponse,
    InterfaceValidateRequest,
    InterfaceValidateResponse,
    OptionSourceManifest,
    ValidationProblem,
)
from ..services.file_refs import (
    REPOSITORY_FILE_FIELD_TYPE,
    FileRefError,
    parse_file_ref,
    readable_repository,
    resolve_file_ref,
)
from ..services.flow_interface import compile_interface_graph, get_registry
from ..services.flow_interface.base import RequestContext, resolve_option_filters
from ..services.flow_interface.option_sources.attachment import (
    coerce_has_header,
    csv_header_columns,
)
from ..services.flow_interface.resolver import resolve_contract_inputs
from ..services.flow_interface.target_queries import (
    check_total_targets,
    field_allows_query,
    is_query_value,
    parse_target_query,
    query_limit,
    resolve_target_query,
)
from ..services.flow_interface.targets import (
    build_target_selections,
    coerce_device_ids,
    filter_active_related_targets,
    filter_available_target_field_related_targets,
    selection_value,
    validate_target_field_membership,
    validate_target_field_rules,
    validate_target_fields,
)
from ..services.inventory.registry import get_object_type

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Flow Interface Builder"])


# ── Registry endpoints ────────────────────────────────────────────────────────


@router.get(
    "/flow-interface/field-types",
    response_model=list[FieldTypeManifest],
    summary="List all registered field types",
    responses=AUTH_ERROR_RESPONSES,
)
async def list_field_types() -> list[FieldTypeManifest]:
    """Return the manifests of all field types in the :func:`get_registry` singleton."""
    return get_registry().list_field_types()


@router.get(
    "/flow-interface/option-sources",
    response_model=list[OptionSourceManifest],
    summary="List all registered option sources",
    responses=AUTH_ERROR_RESPONSES,
)
async def list_option_sources() -> list[OptionSourceManifest]:
    """Return the manifests of all option sources in the :func:`get_registry` singleton."""
    return get_registry().list_option_sources()


# ── Interface graph read ──────────────────────────────────────────────────────


@router.get(
    "/flows/{flow_id}/interface",
    response_model=InterfaceGraphResponse,
    summary="Get the interface graph and compiled contract for a flow",
    responses=AUTH_ERROR_RESPONSES,
)
async def get_interface(
    flow_id: UUID,
    principal: CurrentPrincipal,
    version: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
) -> InterfaceGraphResponse:
    """Return a flow's interface graph and the contract compiled from it.

    Reads the flow's persisted definition (or the requested ``version``).
    The compiled contract is ``None`` when the graph is empty or compiles
    with errors.
    """
    # The flow detail page renders parameters and target roles from this
    # response for soft-deleted flows too, so admit them here.
    flow = await _get_flow_or_404(db, flow_id, include_deleted=True)
    definition = await _load_interface_definition(db, flow, version=version)
    graph = _graph_from_definition(definition)
    contract = _compile_contract(graph)

    return InterfaceGraphResponse(graph=graph, compiled_contract=contract)


# ── Validate ──────────────────────────────────────────────────────────────────


@router.post(
    "/flows/{flow_id}/interface/validate",
    response_model=InterfaceValidateResponse,
    summary="Validate an interface graph (provided or persisted) without persisting",
    responses=AUTH_ERROR_RESPONSES,
)
async def validate_interface(
    flow_id: UUID,
    principal: CurrentPrincipal,
    body: InterfaceValidateRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> InterfaceValidateResponse:
    """Validate an interface graph without persisting anything.

    Validates ``body.graph`` when provided, otherwise the flow's persisted
    definition. Pure compiler problems are combined with the DB-dependent
    attachment checks (:func:`_attachment_source_problems`) and repository
    file checks (:func:`_repository_file_problems`); the compiled
    contract is returned only when the graph is non-empty and error-free.
    """
    flow = await _get_flow_or_404(db, flow_id)

    graph: InterfaceGraph | None = body.graph if body else None
    if graph is None:
        # Validate the persisted definition the same way runtime compilation
        # loads it (including the legacy-inputs fallback in
        # _graph_from_definition), so this endpoint and run creation agree.
        graph = _graph_from_definition(flow.definition_json or {})

    compiled_contract, problems = compile_interface_graph(graph, get_registry())
    problems = [
        *problems,
        *_object_source_problems(graph),
        *(await _attachment_source_problems(db, flow_id, graph, compiled_contract)),
        *(await _repository_file_problems(db, flow.org_id, graph)),
    ]
    has_errors = any(p.severity == InterfaceProblemSeverity.ERROR for p in problems)
    return InterfaceValidateResponse(
        valid=not has_errors,
        problems=problems,
        compiled_contract=(compiled_contract if not has_errors and graph.nodes else None),
    )


def _object_source_problems(graph: InterfaceGraph) -> list[ValidationProblem]:
    """Authoring warnings for ``inventory.objects`` fields naming a type not registered here.

    Object types come from the installed inventory plugins, so the compiler
    (pure and plugin-agnostic) accepts any name; this reports the ones nothing
    installed declares. A spec is what the builder reads for a type's attributes
    and search fields, not a gate on what a provider may sync, so such a select
    still offers rows an earlier sync stored under that id — usually none.
    """
    problems: list[ValidationProblem] = []
    for node in graph.nodes:
        if node.kind != InterfaceNodeKind.FIELD:
            continue
        cfg = node.data.config if isinstance(node.data.config, dict) else {}
        os_cfg = cfg.get("option_source")
        if not isinstance(os_cfg, dict) or os_cfg.get("kind") != "inventory.objects":
            continue
        source_cfg = os_cfg.get("config")
        object_type = source_cfg.get("object_type") if isinstance(source_cfg, dict) else None
        if not isinstance(object_type, str) or not object_type.strip():
            continue  # the compiler already warns about the missing object_type
        object_type = object_type.strip()
        if get_object_type(object_type) is not None:
            continue
        field_name = node.data.field_id or node.data.label or node.id
        problems.append(
            ValidationProblem(
                severity=InterfaceProblemSeverity.WARNING,
                code="OBJECT_TYPE_UNKNOWN",
                message=(
                    f"Field '{field_name}': inventory object type '{object_type}' is not "
                    f"registered on this instance (no installed plugin declares it); the "
                    f"select offers only rows an earlier sync stored under that id, and "
                    f"nothing at all if there are none"
                ),
                node_id=node.id,
            )
        )
    return problems


#: Most default files the validate endpoint looks up per call (each is a query).
_MAX_DEFAULT_FILE_LOOKUPS = 50


async def _repository_file_problems(
    db: AsyncSession, org_id: UUID, graph: InterfaceGraph
) -> list[ValidationProblem]:
    """Authoring warnings for repository file fields that need the database.

    The repository a field limits files to must exist for the organization
    (its own or the shared one's), and so must each default file. Names with a
    template are left to the run. Each repository name is looked up once.
    """
    problems: list[ValidationProblem] = []
    repositories: dict[str, bool] = {}
    lookups = 0

    async def repository_exists(name: str) -> bool:
        if name not in repositories:
            repositories[name] = await readable_repository(db, org_id, name) is not None
        return repositories[name]

    for node in graph.nodes:
        if node.kind != InterfaceNodeKind.FIELD or node.data.field_type != (
            REPOSITORY_FILE_FIELD_TYPE
        ):
            continue
        cfg = node.data.config if isinstance(node.data.config, dict) else {}
        field_name = _short(node.data.field_id or node.data.label or node.id)
        repository = cfg.get("repository")
        if (
            isinstance(repository, str)
            and repository.strip()
            and not contains_jinja(repository)
            and not await repository_exists(repository.strip())
        ):
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="FILE_REPOSITORY_NOT_FOUND",
                    message=(
                        f"Field '{field_name}': there is no file repository named "
                        f"'{_short(repository.strip())}'; the operator can pick no file"
                    ),
                    node_id=node.id,
                )
            )
        default = node.data.default_value
        items = default if isinstance(default, list) else [default]
        for item in items:
            if item is None or lookups >= _MAX_DEFAULT_FILE_LOOKUPS:
                continue
            try:
                ref = parse_file_ref(item)
            except FileRefError:
                continue  # the compiler reports a default that is not a reference
            if contains_jinja(ref.repository) or contains_jinja(ref.path):
                continue
            lookups += 1
            try:
                await resolve_file_ref(db, org_id, ref)
            except FileRefError as exc:
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.WARNING,
                        code="FILE_DEFAULT_NOT_FOUND",
                        message=f"Field '{field_name}': the default file is not usable: {exc}",
                        node_id=node.id,
                    )
                )
    return problems


_MESSAGE_NAME_CHARS = 64
_MESSAGE_HEADER_COLUMNS = 10


def _short(text: str, limit: int = _MESSAGE_NAME_CHARS) -> str:
    """Shorten ``text`` for a validation message (ellipsis past ``limit`` chars)."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _header_summary(columns: list[str]) -> str:
    """Summarise a CSV header for a message: the first few names, then a count."""
    shown = ", ".join(_short(column) for column in columns[:_MESSAGE_HEADER_COLUMNS])
    hidden = len(columns) - _MESSAGE_HEADER_COLUMNS
    return f"{shown} and {hidden} more" if hidden > 0 else shown


async def _attachment_source_problems(
    db: AsyncSession,
    flow_id: UUID,
    graph: InterfaceGraph,
    contract: CompiledInterfaceContract | None = None,
) -> list[ValidationProblem]:
    """DB-dependent authoring warnings for attachment-backed option sources.

    The compiler is pure, so checks that need the flow's attachment set live
    here: the referenced file must exist in the draft, the configured columns
    must appear in its header row, and — when the compiled ``contract`` is
    supplied — every filter key feeding the field (options_filter edges and
    fixed filters) must be a real column, or the cascade filters everything
    out at run time.
    """
    problems: list[ValidationProblem] = []

    # Collect the referenced filenames first: one IN query serves every node,
    # and a file shared by several fields is read once (the graph allows up to
    # 2000 nodes, so per-node full-content reads would be abusable).
    requested: list[tuple[InterfaceNode, str, dict]] = []
    for node in graph.nodes:
        if node.kind != InterfaceNodeKind.FIELD:
            continue
        cfg = node.data.config if isinstance(node.data.config, dict) else {}
        os_cfg = cfg.get("option_source")
        if not isinstance(os_cfg, dict) or os_cfg.get("kind") != "attachment.csv":
            continue
        source_cfg = os_cfg.get("config")
        if not isinstance(source_cfg, dict):
            continue
        filename = str(source_cfg.get("filename") or "").strip()
        if not filename:
            continue  # the compiler already warns about the missing filename
        requested.append((node, filename, source_cfg))

    if not requested:
        return problems

    rows = await db.execute(
        select(FlowAttachment.filename, FlowAttachment.content).where(
            FlowAttachment.flow_id == flow_id,
            FlowAttachment.filename.in_({filename for _, filename, _ in requested}),
        )
    )
    contents: dict[str, str] = {name: body for name, body in rows.all()}
    # Each (file, delimiter) header is parsed once and summarised once, however
    # many fields reference it.
    headers: dict[tuple[str, str], tuple[set[str], str]] = {}

    for node, filename, source_cfg in requested:
        content = contents.get(filename)
        field_name = node.data.field_id or node.data.label or node.id
        if content is None:
            problems.append(
                ValidationProblem(
                    severity=InterfaceProblemSeverity.WARNING,
                    code="ATTACHMENT_NOT_FOUND",
                    message=(
                        f"Field '{_short(field_name)}': attachment '{_short(filename)}' "
                        f"does not exist on this flow; the select will offer no options"
                    ),
                    node_id=node.id,
                )
            )
            continue

        delimiter = source_cfg.get("delimiter") or ","
        if not isinstance(delimiter, str) or len(delimiter) != 1:
            delimiter = ","
        if not coerce_has_header(source_cfg.get("has_header", True)):
            continue
        header = headers.get((filename, delimiter))
        if header is None:
            header_columns = csv_header_columns(content, delimiter)
            header = (set(header_columns), _header_summary(header_columns))
            headers[(filename, delimiter)] = header
        columns, header_text = header
        for config_key in ("value_column", "label_column", "description_column"):
            column = str(source_cfg.get(config_key) or "").strip()
            if column and column not in columns:
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.WARNING,
                        code="CSV_COLUMN_UNKNOWN",
                        message=(
                            f"Field '{_short(field_name)}': column '{_short(column)}' "
                            f"({config_key}) not found in '{_short(filename)}' "
                            f"(header: {header_text})"
                        ),
                        node_id=node.id,
                    )
                )

        # Filter keys (cascading edges + fixed filters) must name real columns:
        # an unknown key silently filters every row out at run time. The keys
        # come from the compiled contract so edge-value fallbacks (blank value
        # → source field id) are resolved exactly like the runtime does.
        compiled_field = contract.fields.get(node.data.field_id or "") if contract else None
        compiled_source = compiled_field.option_source if compiled_field else None
        for filter_key in (compiled_source.filters or {}) if compiled_source else {}:
            if filter_key not in columns:
                problems.append(
                    ValidationProblem(
                        severity=InterfaceProblemSeverity.WARNING,
                        code="CSV_FILTER_UNKNOWN",
                        message=(
                            f"Field '{_short(field_name)}': filter key '{_short(filter_key)}' "
                            f"is not a column of '{_short(filename)}' (header: {header_text}); "
                            f"the cascade would leave no options"
                        ),
                        node_id=node.id,
                    )
                )
    return problems


# ── Dynamic options ───────────────────────────────────────────────────────────


@router.post(
    "/flows/{flow_id}/interface/options",
    response_model=InterfaceOptionsResponse,
    summary="Fetch dynamic options for a field (cascading filters, text search)",
    responses=AUTH_ERROR_RESPONSES,
)
async def get_field_options(
    flow_id: UUID,
    body: InterfaceOptionsRequest,
    principal: CurrentPrincipal,
    version: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
) -> InterfaceOptionsResponse:
    """Fetch dynamic options for one field of a flow's compiled contract.

    Resolves cascading and fixed filters from ``body.current_values`` via
    :func:`resolve_option_filters`, then queries the field's option source
    with the caller's search text and limit. A field without an option
    source yields an empty result.

    Raises:
        HTTPException: 404 when the flow or field is unknown; 400 when the
            flow has no valid contract or the option source kind is not
            registered.
    """
    version = _normalize_optional_version(version)
    flow = await _get_flow_or_404(db, flow_id)

    definition = await _load_interface_definition(db, flow, version=version)
    contract = _load_contract(definition)
    if contract is None:
        raise HTTPException(status_code=400, detail="Flow has no valid interface contract")

    field = contract.fields.get(body.field_id)
    if field is None:
        raise HTTPException(
            status_code=404, detail=f"Field '{body.field_id}' not found in contract"
        )

    if field.option_source is None:
        return InterfaceOptionsResponse(options=[], total=0)

    registry = get_registry()
    os_impl = registry.get_option_source(field.option_source.kind)
    if os_impl is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown option source kind '{field.option_source.kind}'",
        )

    # Resolve cascading + static filters and inject the reserved keys — shared
    # with the resolver's membership validation so the two can't drift.
    filters = resolve_option_filters(field.option_source, body.current_values)

    ctx = RequestContext(
        user_subject=principal.sub,
        user_roles=list(principal.all_roles),
        db=db,
        flow_id=flow_id,
        flow_version=version,
    )
    result = await os_impl.fetch(filters, body.search, body.limit, ctx)
    return InterfaceOptionsResponse(
        options=result.options,
        total=result.total,
        truncated=result.truncated,
    )


# ── Preview-resolve ───────────────────────────────────────────────────────────


@router.post(
    "/flows/{flow_id}/interface/preview-resolve",
    response_model=InterfacePreviewResolveResponse,
    summary="Dry-run resolve submitted form values against the compiled contract",
    responses=AUTH_ERROR_RESPONSES,
)
async def preview_resolve(
    flow_id: UUID,
    body: InterfacePreviewResolveRequest,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    version: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
) -> InterfacePreviewResolveResponse:
    """Dry-run resolve submitted form values against a flow's compiled contract.

    Normalizes device-target selections the way run creation does (defaulted
    target roles are filtered down to devices that still exist, and a device
    query becomes the devices it matches in the caller's organization now),
    resolves the contract inputs, and runs target-field and membership
    validation — all without creating a run or persisting anything.

    Raises:
        HTTPException: 404 when the flow does not exist; 400 when it has no
            valid interface contract.
    """
    version = _normalize_optional_version(version)
    flow = await _get_flow_or_404(db, flow_id)
    definition = await _load_interface_definition(db, flow, version=version)
    contract = _load_contract(definition)
    if contract is None:
        raise HTTPException(status_code=400, detail="Flow has no valid interface contract")

    ctx = RequestContext(
        user_subject=principal.sub,
        user_roles=list(principal.all_roles),
        db=db,
        flow_id=flow_id,
        flow_version=version,
        org_id=org.org_id,
    )
    target_queries: dict[str, tuple[str, dict[str, object]]] = {}
    (
        submitted_values,
        target_selections,
        related_targets,
        default_target_roles,
        errors,
    ) = _normalize_preview_targets(contract, body.submitted_values, target_queries=target_queries)
    query_failures: dict[str, str] = {}
    if target_queries:
        queried, query_failures = await _resolve_preview_queries(
            db, contract, target_queries, org.org_id
        )
        related_targets = {**related_targets, **queried}
        target_selections = build_target_selections(contract, related_targets)
    default_related_device_ids = {
        device_id
        for role_name, device_ids in related_targets.items()
        if role_name in default_target_roles
        for device_id in device_ids
    }
    if default_related_device_ids:
        available_device_ids = set(
            (await db.execute(select(Device.id).where(Device.id.in_(default_related_device_ids))))
            .scalars()
            .all()
        )
        filtered_defaults = filter_available_target_field_related_targets(
            contract,
            {
                role_name: related_targets[role_name]
                for role_name in default_target_roles
                if role_name in related_targets
            },
            available_device_ids,
        )
        related_targets = {**related_targets, **filtered_defaults}
        target_selections = build_target_selections(contract, related_targets)

    resolved, resolution_errors, warnings = await resolve_contract_inputs(
        contract,
        submitted_values,
        ctx,
        get_registry(),
        target_selections=target_selections,
    )
    errors.extend(resolution_errors)
    if target_queries:
        # As at run creation: a query's refusal counts only while its field is
        # active, and the active roles together stay within the run cap.
        active_roles = filter_active_related_targets(
            contract, related_targets, submitted_values, target_selections, resolved
        )
        errors.extend(message for role, message in query_failures.items() if role in active_roles)
        try:
            check_total_targets(active_roles, int(get_settings().inventory_max_run_targets))
        except ValueError as exc:
            errors.append(str(exc))
    errors.extend(validate_target_fields(contract, submitted_values, target_selections, resolved))
    errors.extend(
        await validate_target_field_membership(
            contract, submitted_values, target_selections, resolved, ctx, get_registry()
        )
    )
    errors.extend(
        await validate_target_field_rules(
            contract,
            submitted_values,
            target_selections,
            resolved,
            await _load_preview_devices(db, related_targets, org.org_id),
            ctx,
        )
    )

    return InterfacePreviewResolveResponse(
        resolved=resolved,
        errors=errors,
        warnings=warnings,
        related_targets={
            role: [str(device_id) for device_id in device_ids]
            for role, device_ids in related_targets.items()
        },
    )


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _load_preview_devices(
    db: AsyncSession, related_targets: dict[str, list[UUID]], org_id: UUID
) -> dict[str, Device]:
    """The picked devices a device field's rules read, scoped like run targets.

    The caller's organization plus the shared one; a deleted device or one of
    another organization is not loaded (its id then counts only for the count
    rules, as at run creation, where it is refused as unknown).
    """
    device_ids = {device_id for ids in related_targets.values() for device_id in ids}
    if not device_ids:
        return {}
    from ..services.shared_org import resolve_shared_org_id

    org_ids = [org_id]
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
    if shared_org_id is not None:
        org_ids.append(shared_org_id)
    rows = (
        (
            await db.execute(
                select(Device).where(
                    Device.id.in_(device_ids),
                    Device.org_id.in_(org_ids),
                    Device.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    return {str(device.id): device for device in rows}


async def _get_flow_or_404(
    db: AsyncSession, flow_id: UUID, *, include_deleted: bool = False
) -> FlowDefinition:
    """Load a flow or raise 404.

    ``include_deleted`` is for endpoints the read-only flow detail page calls:
    it loads soft-deleted flows so they can be reviewed and restored, so its
    sub-resources have to load too. Endpoints that feed editing or launching
    keep the default and stay strict.
    """
    query = select(FlowDefinition).where(FlowDefinition.id == flow_id)
    if not include_deleted:
        query = query.where(FlowDefinition.deleted_at.is_(None))
    result = await db.execute(query)
    flow = result.scalar_one_or_none()
    if flow is None:
        raise HTTPException(status_code=404, detail="Flow not found")
    return flow


async def _load_interface_definition(
    db: AsyncSession,
    flow: FlowDefinition,
    *,
    version: int | None = None,
) -> dict:
    version = _normalize_optional_version(version)
    if version is None:
        return flow.definition_json or {}

    result = await db.execute(
        select(FlowDefinitionVersion).where(
            FlowDefinitionVersion.flow_id == flow.id,
            FlowDefinitionVersion.version == version,
        )
    )
    version_record = result.scalar_one_or_none()
    if version_record is None:
        raise HTTPException(status_code=404, detail=f"Version {version} not found")

    return version_record.definition_json or {}


def _graph_from_definition(definition: dict) -> InterfaceGraph:
    if "form" in definition:
        raw_graph = definition.get("form")
        try:
            return InterfaceGraph.model_validate({} if raw_graph is None else raw_graph)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Flow interface graph is invalid") from exc

    return InterfaceGraph(nodes=[], edges=[])


def _compile_contract(graph: InterfaceGraph) -> CompiledInterfaceContract | None:
    if not graph.nodes:
        return None

    contract, problems = compile_interface_graph(graph, get_registry())
    if any(p.severity == InterfaceProblemSeverity.ERROR for p in problems):
        return None
    return contract


def _load_contract(definition: dict) -> CompiledInterfaceContract | None:
    """Compile a runtime contract from a definition payload.

    Returns None when the definition has no interface graph (and no legacy
    inputs) or when the resulting graph has compile errors.
    """
    try:
        graph = _graph_from_definition(definition)
    except HTTPException:
        logger.warning("Invalid interface graph stored in flow definition", exc_info=True)
        return None

    return _compile_contract(graph)


def _normalize_optional_version(version: object) -> int | None:
    """Return a plain ``int | None`` for FastAPI query defaults.

    Route functions are occasionally invoked directly in tests, in which case a
    FastAPI ``Query(None)`` default can reach this helper unchanged. Normalize
    such objects back to their underlying Python default so direct calls behave
    the same way as real HTTP requests.
    """
    if version is None or isinstance(version, int):
        return version

    default = getattr(version, "default", None)
    if default is None or isinstance(default, int):
        return default

    return None


def _normalize_preview_targets(
    contract: CompiledInterfaceContract,
    submitted_values: dict[str, object],
    *,
    target_queries: dict[str, tuple[str, dict[str, object]]] | None = None,
) -> tuple[dict[str, object], dict[str, object], dict[str, list[UUID]], set[str], list[str]]:
    """Normalize device-target field selections for preview resolution.

    The runtime resolver evaluates conditions against field ids, while run
    creation ultimately persists device-target selections as ``related_targets``.
    Normalize those target selections first so preview condition checks match the
    run-creation path, especially for single-select device fields submitted as
    one-element arrays by the UI.

    A device query (submitted, or the field's default) leaves its role empty
    and is recorded in ``target_queries`` as ``role -> (field id, filters)``
    for the caller to resolve; without ``target_queries`` it is an error.
    """
    resolution_inputs = dict(submitted_values)
    target_selections: dict[str, object] = {}
    related_targets: dict[str, list[UUID]] = {}
    related_target_fields: dict[str, str] = {}
    default_target_roles: set[str] = set()
    errors: list[str] = []

    for field_id, field in contract.fields.items():
        if field.routes_to != "related_targets":
            continue

        role_name = (field.role or field_id).strip()
        raw_value = resolution_inputs.pop(field_id, None)
        used_default = False
        if (raw_value is None or raw_value == "") and field.default_value is not None:
            raw_value = field.default_value
            used_default = True

        query_used = False
        if raw_value is None or raw_value == "":
            device_ids: list[UUID] = []
        elif is_query_value(raw_value):
            device_ids = []
            if target_queries is None or not field_allows_query(field):
                errors.append(
                    f"Field '{field_id}': this device field takes device ids, not a query"
                )
            else:
                try:
                    target_queries[role_name] = (field_id, parse_target_query(raw_value))
                    query_used = True
                except ValueError as exc:
                    errors.append(f"Field '{field_id}': {exc}")
        else:
            try:
                device_ids = coerce_device_ids(raw_value)
            except ValueError as exc:
                errors.append(f"Field '{field_id}': {exc}")
                device_ids = []
        device_id_strings = [str(device_id) for device_id in device_ids]

        if role_name in related_targets:
            errors.append(
                f"Field '{field_id}': duplicate target role '{role_name}' already used by field "
                f"'{related_target_fields[role_name]}'"
            )
        else:
            related_targets[role_name] = device_ids
            related_target_fields[role_name] = field_id
            if used_default and not query_used:
                default_target_roles.add(role_name)

        target_selections[field_id] = selection_value(field.multiple, device_id_strings)

    return resolution_inputs, target_selections, related_targets, default_target_roles, errors


async def _resolve_preview_queries(
    db: AsyncSession,
    contract: CompiledInterfaceContract,
    target_queries: dict[str, tuple[str, dict[str, object]]],
    org_id: UUID,
) -> tuple[dict[str, list[UUID]], dict[str, str]]:
    """The devices each queried role matches now, as run creation would find them.

    Scoped like run targets: the caller's organization plus the shared one.
    Also returns, by role, why a query would refuse the run (no match, too
    many), for the caller to report once it knows which fields are active.
    """
    from ..services.shared_org import resolve_shared_org_id

    org_ids = [org_id]
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
    if shared_org_id is not None:
        org_ids.append(shared_org_id)
    max_run_targets = int(get_settings().inventory_max_run_targets)
    resolved: dict[str, list[UUID]] = {}
    failures: dict[str, str] = {}
    for role_name, (field_id, filters) in target_queries.items():
        limit = query_limit(contract.fields[field_id], max_run_targets)
        try:
            resolved[role_name] = await resolve_target_query(db, filters, org_ids, limit=limit)
        except ValueError as exc:
            failures[role_name] = f"Field '{field_id}': {exc}"
            resolved[role_name] = []
    return resolved, failures
