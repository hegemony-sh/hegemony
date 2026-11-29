# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step-handler type metadata for the flow editor.

Handler types come from the ``hegemony.step_handlers`` entry-point wheels
(the monitor.* family included). The editor renders each handler's config form
from ``config_schema`` (the handler's pydantic config model as JSON schema with
x_widget/x_show_when/... extensions) — this endpoint replaces the
hand-maintained ``handlerSchemas.ts``. ``control.approval`` is not a handler
(engine-level node type) and never appears here.
"""

from fastapi import APIRouter, HTTPException

from packages.core import plugin_docs, probes as probe_registry
from packages.core.frozen import deep_thaw
from packages.core.step_handlers.registry import list_handler_types

from ...schemas import (
    AUTH_ERROR_RESPONSES,
    StepHandlerDocResponse,
    StepHandlerTargeting,
    StepHandlerTypeInfo,
    StepHandlerTypesResponse,
)

router = APIRouter(prefix="/flows", tags=["flows"])


def _monitor_check_options() -> list[str]:
    """Probe ids usable by background monitors.

    The monitor pipeline persists check ids in enum-typed API/DB columns
    (``MonitorCheckId``), so monitor handlers may only offer the registry ∩
    enum intersection; one-shot ``probe.*`` handlers use the unrestricted
    ``probes`` source. Collapse the enum into the probe registry once those
    columns are widened to plain strings.
    """
    from packages.core.enums import MonitorCheckId

    enum_values = {member.value for member in MonitorCheckId}
    return [probe_id for probe_id in probe_registry.list_probe_ids() if probe_id in enum_values]


# Config-schema fields carrying this marker get their select options filled at
# serve time from a host registry, so plugins add options without a schema edit.
# Flow save/run validation checks the same sources (see lifecycle's
# _step_handler_config_errors), keeping the editor and validation in agreement.
OPTIONS_SOURCES = {
    "probes": probe_registry.list_probe_ids,
    "monitor_checks": _monitor_check_options,
}


def _inject_dynamic_options(schema: dict) -> dict:
    """Fill ``enum`` for schema nodes marked ``x_options_source`` from the host registry.

    Keeps option lists registry-driven: e.g. ``check_type`` offers whatever
    probe types are installed (``hegemony.probes``) rather than a hardcoded set.
    Walks the whole schema (nested ``properties``, ``items``, ``$defs``, and
    anyOf/oneOf/allOf branches) so a marker inside a nested model is filled
    too. Save-time validation covers root-level fields only — the merged step
    config is flat (see lifecycle's ``_dynamic_option_errors``).
    """
    source = schema.get("x_options_source")
    provider = OPTIONS_SOURCES.get(source) if isinstance(source, str) else None
    if provider is not None:
        schema["enum"] = provider()

    for key in ("properties", "$defs"):
        mapping = schema.get(key)
        if isinstance(mapping, dict):
            for child in mapping.values():
                if isinstance(child, dict):
                    _inject_dynamic_options(child)
    items = schema.get("items")
    if isinstance(items, dict):
        _inject_dynamic_options(items)
    for key in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(key)
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict):
                    _inject_dynamic_options(branch)
    return schema


@router.get(
    "/step-handler-types",
    response_model=StepHandlerTypesResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_step_handler_types() -> StepHandlerTypesResponse:
    """List registered step-handler types with metadata and config schemas."""
    documented = plugin_docs.handler_ids_with_docs()
    infos = [
        StepHandlerTypeInfo(
            handler_id=item.handler_id,
            display_name=item.display_name,
            description=item.description or None,
            category=item.category or None,
            supported_kinds=list(item.supported_kinds),
            targeting=StepHandlerTargeting(
                roles=item.targeting.get("roles", True),
                ips=item.targeting.get("ips", True),
                multi_role=item.targeting.get("multi_role", True),
            ),
            config_schema=_inject_dynamic_options(deep_thaw(item.config_schema)),
            default_config=deep_thaw(item.default_config),
            hidden=item.hidden,
            has_docs=item.handler_id in documented,
            container_backed=item.container_backed,
            default_timeout_seconds=item.default_timeout_seconds,
            run_timeout_field=item.run_timeout_field,
            run_timeout_margin_seconds=item.run_timeout_margin_seconds,
        )
        for item in list_handler_types()
    ]
    return StepHandlerTypesResponse(items=infos)


@router.get(
    "/step-handler-types/{handler_id}/docs",
    response_model=StepHandlerDocResponse,
    responses={**AUTH_ERROR_RESPONSES, 404: {"description": "Handler unknown or has no docs"}},
)
async def get_step_handler_doc(handler_id: str) -> StepHandlerDocResponse:
    """The documentation page the handler's installed plugin wheel ships.

    Serves the sanitized Markdown read from the wheel on this instance (see
    ``packages.core.plugin_docs``), so the page always matches the installed
    plugin version and works air-gapped. 404 when the handler is unknown or
    its wheel ships no page for it — the catalog's ``has_docs`` flag tells the
    editor which handlers are worth asking about.
    """
    page = plugin_docs.get_handler_doc(handler_id)
    if page is None:
        raise HTTPException(status_code=404, detail="No documentation for this handler")
    return StepHandlerDocResponse(
        handler_id=page.handler_id,
        markdown=page.markdown,
        source_package=page.source_package,
        distribution=page.distribution,
        version=page.version,
    )
