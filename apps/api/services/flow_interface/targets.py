# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared device-target routing helpers for the Flow Interface Builder.

Device-target fields (``routes_to == "related_targets"``) carry device ids in
the single form ``params`` payload. Both run creation (``services.runs``) and the
``preview-resolve`` endpoint (``routers.flow_interface``) must split them out of
the inputs, shape them for condition evaluation, and validate them the *same*
way. These helpers are the single source of truth so the preview and the real
run can't drift (previously the device-id coercion, the single/multi shaping, and
the requiredness checks were duplicated three times with subtly different
behaviour).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .base import RequestContext, describe_values_safely, resolve_option_filters
from .resolver import _eval_condition, _load_global_variables, build_condition_base
from .validation import DEVICE_FIELD_TYPE, validate_field_value

if TYPE_CHECKING:
    from ...schemas import CompiledInterfaceContract
    from .registry import FlowInterfaceRegistry


def coerce_device_ids(raw: Any) -> list[UUID]:
    """Coerce a submitted device-field value to a list of device UUIDs.

    Raises ``ValueError`` with a human-readable message on an unparsable id.
    """
    if raw is None or raw == "":
        return []
    values = raw if isinstance(raw, list) else [raw]
    out: list[UUID] = []
    for value in values:
        if value in (None, ""):
            continue
        try:
            out.append(value if isinstance(value, UUID) else UUID(str(value)))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Invalid device id {value!r}") from exc
    return out


def selection_value(multiple: bool, device_ids: list[str]) -> Any:
    """Shape a device field's selection for condition evaluation.

    Multi-select fields keep the list; single-select collapse to the lone id (or
    ``None`` when empty); an over-long single-select keeps the list so
    requiredness / single-selection limits can still flag it downstream.
    """
    if multiple:
        return list(device_ids)
    if not device_ids:
        return None
    if len(device_ids) == 1:
        return device_ids[0]
    return list(device_ids)


def build_target_selections(
    contract: CompiledInterfaceContract,
    related_targets: dict[str, list[UUID]],
) -> dict[str, Any]:
    """Build condition-evaluation values for target-routed interface fields."""
    selections: dict[str, Any] = {}
    for field_id, field in contract.fields.items():
        if field.routes_to != "related_targets":
            continue
        role_name = (field.role or field_id).strip()
        values = [str(device_id) for device_id in related_targets.get(role_name, [])]
        selections[field_id] = selection_value(field.multiple, values)
    return selections


def filter_available_target_field_related_targets(
    contract: CompiledInterfaceContract,
    related_targets: dict[str, list[UUID]],
    available_device_ids: set[UUID],
) -> dict[str, list[UUID]]:
    """Drop unavailable device ids for roles backed by target form fields.

    Target-field defaults are authored as stable device ids, but inventory can
    drift between edit time and run time. A missing default should remain visible
    to the operator as unavailable, not satisfy a required target selection.

    Roles not represented by a target-routed form field are left untouched so
    legacy/API ``related_targets`` payloads still fail loudly on unknown ids.
    """
    target_roles = {
        (field.role or field_id).strip()
        for field_id, field in contract.fields.items()
        if field.routes_to == "related_targets"
    }
    return {
        role: [
            device_id
            for device_id in ids
            if role not in target_roles or device_id in available_device_ids
        ]
        for role, ids in related_targets.items()
    }


def selection_count(value: Any) -> int:
    """Return the number of non-empty selections represented by a field value."""
    if value in (None, ""):
        return 0
    if isinstance(value, list):
        return len([item for item in value if item not in (None, "")])
    return 1


def _iter_active_target_fields(
    contract: CompiledInterfaceContract,
    submitted_inputs: dict[str, Any],
    target_selections: dict[str, Any],
    resolved_inputs: dict[str, Any],
) -> Iterator[tuple[str, Any, dict[str, Any]]]:
    """Yield ``(field_id, field, effective_values)`` for target-routed fields
    whose visibility and enablement conditions currently pass.

    Shared by ``validate_target_fields`` and ``filter_active_related_targets``
    so both evaluate the same condition base and active-field set.
    """
    condition_base = build_condition_base(
        contract,
        submitted_inputs,
        target_selections=target_selections,
    )
    effective_values = {**condition_base, **resolved_inputs}

    for field_id, field in contract.fields.items():
        if field.routes_to != "related_targets":
            continue
        if field.visible_when and not _eval_condition(field.visible_when, effective_values):
            continue
        if field.enabled_when and not _eval_condition(field.enabled_when, effective_values):
            continue
        yield field_id, field, effective_values


def validate_target_fields(
    contract: CompiledInterfaceContract,
    submitted_inputs: dict[str, Any],
    target_selections: dict[str, Any],
    resolved_inputs: dict[str, Any],
) -> list[str]:
    """Validate target-routed fields against visibility and requiredness rules."""
    errors: list[str] = []

    for field_id, field, effective_values in _iter_active_target_fields(
        contract, submitted_inputs, target_selections, resolved_inputs
    ):
        is_required = field.required
        if field.required_when:
            is_required = _eval_condition(field.required_when, effective_values)

        selection = target_selections.get(field_id)
        count = selection_count(selection)
        if is_required and count == 0:
            errors.append(f"Required target field '{field_id}' was not provided")
            continue

        if not field.multiple and isinstance(selection, list) and count > 1:
            errors.append(f"Target field '{field_id}' accepts only one device selection")

    return errors


async def validate_target_field_membership(
    contract: CompiledInterfaceContract,
    submitted_inputs: dict[str, Any],
    target_selections: dict[str, Any],
    resolved_inputs: dict[str, Any],
    context: RequestContext,
    registry: FlowInterfaceRegistry,
) -> list[str]:
    """Enforce option-source filters on device-target selections.

    Device fields route to ``related_targets`` and so are skipped by the input
    resolver's membership check, but their option source can still be narrowed
    by a cascading ``options_filter`` edge or a fixed filter (e.g. "devices at
    the chosen site"). Without this the constraint would exist only in the
    picker UI, and a direct API/schedule/webhook payload could target a device
    the form would never have offered.
    """
    errors: list[str] = []

    for field_id, field, _effective_values in _iter_active_target_fields(
        contract, submitted_inputs, target_selections, resolved_inputs
    ):
        option_source = field.option_source
        if option_source is None or not option_source.filters:
            continue
        source_impl = registry.get_option_source(option_source.kind)
        if source_impl is None:
            continue

        selection = target_selections.get(field_id)
        candidates = selection if isinstance(selection, list) else [selection]
        checkable: list[str] = []
        for candidate in candidates:
            if candidate in (None, ""):
                continue
            text = str(candidate)
            if text not in checkable:
                checkable.append(text)
        if not checkable:
            continue

        option_filters = resolve_option_filters(
            option_source, {**submitted_inputs, **resolved_inputs}
        )
        verdicts = await source_impl.contains_many(checkable, option_filters, context)
        rejected = [c for c in checkable if verdicts.get(c) is False]
        if not rejected:
            continue
        # Name the offenders. A UUID tells the operator nothing about which
        # device they actually picked, and the id is still shown alongside so
        # the message stays actionable for API callers.
        labels = await describe_values_safely(source_impl, rejected, context)
        for candidate in rejected:
            errors.append(
                f"Target field '{field.label or field_id}': device "
                f"{_describe(candidate, labels)} is not one of the allowed targets"
            )

    return errors


def device_rule_facts(device: Any) -> dict[str, Any]:
    """What a device target rule reads of a device (a ``Device`` row)."""
    # Loaded here: the compiler imports this module and must not pull the
    # inventory services in.
    from ..inventory.tags import effective_tags

    return {
        "id": str(device.id),
        "name": device.display_name or device.name or device.hostname or str(device.id),
        "platform": device.platform,
        "site_id": str(device.site_id) if device.site_id else None,
        "tags": effective_tags(device.tags, device.tags_local),
        "maintenance_state": getattr(device.maintenance_state, "value", device.maintenance_state),
        "sync_status": device.sync_status,
    }


async def validate_target_field_rules(
    contract: CompiledInterfaceContract,
    submitted_inputs: dict[str, Any],
    target_selections: dict[str, Any],
    resolved_inputs: dict[str, Any],
    devices_by_id: Mapping[str, Any],
    context: RequestContext,
) -> list[str]:
    """Check each active device field's validation rules on its picked devices.

    ``devices_by_id`` maps a device id (text) to its ``Device`` row; the ids a
    query matched are in the selections already. A device that is not in the
    map (it does not exist) is left to the unknown-device check: the count
    rules still count it, the others skip it.
    """
    errors: list[str] = []
    variables: dict[str, Any] | None = None
    for field_id, field, effective_values in _iter_active_target_fields(
        contract, submitted_inputs, target_selections, resolved_inputs
    ):
        config = field.config if isinstance(field.config, dict) else {}
        if not config.get("validations"):
            continue
        selection = target_selections.get(field_id)
        ids = selection if isinstance(selection, list) else [selection]
        picked = [str(device_id) for device_id in ids if device_id not in (None, "")]
        if not picked:
            continue  # nothing picked: the required check speaks for it
        devices = [
            device_rule_facts(devices_by_id[device_id]) if device_id in devices_by_id else device_id
            for device_id in picked
        ]
        if variables is None:
            variables = await _load_global_variables(context)
        for message in validate_field_value(
            field_type=DEVICE_FIELD_TYPE,
            config=config,
            value=devices,
            values={**effective_values, **resolved_inputs},
            variables=variables,
        ):
            errors.append(f"Target field '{field.label or field_id}': {message}")
    return errors


def _describe(value: str, labels: dict[str, str]) -> str:
    """Render a rejected value as ``Name (id)``, or just the id when unnamed."""
    label = labels.get(value)
    return f"{label} ({value})" if label else value


def filter_active_related_targets(
    contract: CompiledInterfaceContract,
    related_targets: dict[str, list[UUID]],
    submitted_inputs: dict[str, Any],
    target_selections: dict[str, Any],
    resolved_inputs: dict[str, Any],
) -> dict[str, list[UUID]]:
    """Return related targets for currently visible + enabled target fields.

    The resolver drops hidden/disabled input fields; target-routed fields need
    the same final pruning before devices are queried and persisted. Conditions
    are still evaluated from the submitted condition base so this mirrors
    ``validate_target_fields`` and the input resolver.

    Only roles backed by an active device field survive: a ``related_targets``
    entry whose role has no visible+enabled device field in the contract is
    dropped (the device field is the single source of truth for targeting).
    """
    active_roles: set[str] = set()
    for field_id, field, _effective_values in _iter_active_target_fields(
        contract, submitted_inputs, target_selections, resolved_inputs
    ):
        role_name = (field.role or field_id).strip()
        if role_name:
            active_roles.add(role_name)

    return {role: ids for role, ids in related_targets.items() if role in active_roles}
