# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract-aware input resolver.

Resolves submitted form values against a :class:`CompiledInterfaceContract`:
  1. Evaluate conditional visibility/enablement/requirement.
  2. Apply default values for absent optional fields.
  3. Coerce and validate each value via the registered field type plugin
     (``resolve_value()`` receives the caller's identity/roles and a DB
     session so plugins can add their own checks).
  4. Build a provenance snapshot for audit.

The resolver is authoritative: the frontend is never trusted. Values for
fields hidden or disabled by conditions are dropped entirely. Device-target
fields are validated separately by the run-creation targeting path.
"""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from typing import Any

from packages.core.templates import contains_jinja

from ...schemas import CompiledInterfaceContract, ConditionExpression
from .base import RequestContext, describe_values_safely, resolve_option_filters
from .registry import FlowInterfaceRegistry
from .validation import condition_regex, file_item_name, has_extension, parse_extensions

logger = logging.getLogger(__name__)


async def _load_global_variables(context: RequestContext) -> dict[str, Any]:
    """Load the run org's variables ({name: value}) for variable-ref validations.

    The same set the run renders ``{{ vars.NAME }}`` from: the org's own
    variables over the shared org's (see :func:`load_org_variables`).
    Returns an empty map when no DB session or no organization is known.
    """
    if context.db is None:
        return {}
    if context.org_id is None:
        logger.warning("Form validation has no organization; variable references resolve empty")
        return {}
    try:
        from ..shared_org import load_org_variables

        return await load_org_variables(context.db, context.org_id)
    except Exception:  # pragma: no cover - defensive; validation degrades gracefully
        logger.warning("Failed to load global variables for validation", exc_info=True)
        return {}


def build_condition_base(
    contract: CompiledInterfaceContract,
    submitted: dict[str, Any],
    *,
    target_selections: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Seed condition evaluation with submitted values and effective defaults.

    Deliberate behaviour: a field's *submitted* value participates in condition
    evaluation even if that field is itself hidden/disabled (and therefore later
    dropped from the resolved inputs). "Dropped" means "not exposed as an input",
    not "erased from the form state". The client evaluates conditions against the
    same raw form state (``evaluateContractCondition`` over ``values``), so the
    two sides agree on which fields show. Changing this to prune hidden fields
    would have to be done identically on both sides — including forward
    references — or it would silently drop values the operator can still see.
    See ``test_resolver_hidden_field_value_still_seeds_downstream_conditions``.
    """
    condition_base: dict[str, Any] = {**(target_selections or {}), **submitted}

    for field_id, field in contract.fields.items():
        if field_id in condition_base and condition_base[field_id] is not None:
            continue
        if field.type == "core.bool":
            condition_base[field_id] = (
                bool(field.default_value) if field.default_value is not None else False
            )
        elif field.default_value is not None:
            condition_base[field_id] = field.default_value

    return condition_base


async def resolve_contract_inputs(
    contract: CompiledInterfaceContract,
    submitted: dict[str, Any],
    context: RequestContext,
    registry: FlowInterfaceRegistry,
    *,
    target_selections: dict[str, Any] | None = None,
    literal: bool = False,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Resolve submitted values against a compiled contract.

    ``target_selections`` carries device-target field values (keyed by field id)
    so conditions that reference a device picker — e.g. "enable this field once a
    device is selected" — can be evaluated even though the device selections are
    routed to ``related_targets`` and never resolved as inputs. Callers that keep
    device fields inside ``submitted`` (e.g. preview-resolve) may omit it.

    A value holding a template is only known once the worker renders it, so
    its checks are warnings. With ``literal`` (a webhook's or a parent flow's
    values, which the worker never renders) a submitted template is plain text
    and every check applies; a field's default is still a template.

    Returns ``(resolved, errors, warnings)``.
    ``errors`` are validation failures; ``warnings`` are non-fatal notices.
    """
    errors: list[str] = []
    warnings: list[str] = []
    resolved: dict[str, Any] = {}

    # Device-target selections seed condition evaluation only — they are never
    # resolved or returned as inputs. ``submitted`` takes precedence so a caller
    # that already includes the device field keeps authority over it.
    condition_base = build_condition_base(
        contract,
        submitted,
        target_selections=target_selections,
    )

    # Loaded lazily on first field that declares validation rules.
    variables: dict[str, Any] | None = None

    for field_id, field in contract.fields.items():
        # Device-target fields route to related_targets (handled by the run
        # creation path), not inputs — they are never resolved as params here.
        if field.routes_to == "related_targets":
            continue

        # Evaluate conditions against already-resolved values where possible;
        # fall back to submitted values (and device selections) for forward
        # references.
        effective_values = {**condition_base, **resolved}

        # visible_when — skip invisible fields entirely
        if field.visible_when and not _eval_condition(field.visible_when, effective_values):
            continue

        # enabled_when — skip disabled fields (treat as invisible for resolution)
        if field.enabled_when and not _eval_condition(field.enabled_when, effective_values):
            continue

        raw_value = submitted.get(field_id)
        # A default comes from the flow's author and is rendered either way.
        value_is_literal = literal and raw_value is not None

        # required_when overrides the static required flag
        is_required = field.required
        if field.required_when:
            is_required = _eval_condition(field.required_when, effective_values)

        # Bool/toggle fields are always semantically present: off means False,
        # on means True. They should never resolve to null just because the UI
        # omitted the key. A configured default seeds the initial form state;
        # otherwise the natural default is False.
        if raw_value is None and field.type == "core.bool":
            raw_value = bool(field.default_value) if field.default_value is not None else False

        # Handle absent values
        if raw_value is None:
            if field.default_value is not None:
                raw_value = field.default_value
            elif is_required:
                errors.append(f"Required field '{field_id}' was not provided")
                continue
            else:
                resolved[field_id] = None
                continue

        # Resolve via field type plugin
        ft = registry.get_field_type(field.type)
        if ft is None:
            # Unknown field type — pass through with a warning
            warnings.append(
                f"Unknown field type '{field.type}' for field '{field_id}'; value passed through"
            )
            resolved[field_id] = raw_value
            continue

        # When the submitted value still contains a Jinja template, its final
        # value is only known after the worker renders it. We therefore cannot
        # authoritatively coerce or validate it here — downgrade any failures to
        # warnings and pass the template through unchanged.
        raw_has_jinja = (
            not value_is_literal and isinstance(raw_value, str) and contains_jinja(raw_value)
        )

        # Settings another field fills in (a file field's folder from a
        # select) are read from the values the conditions see. Their errors
        # are about the other field, so a template in this value does not
        # turn them into warnings.
        try:
            definition = ft.link_definition(field.config, effective_values)
        except ValueError as exc:
            errors.append(f"Field '{field_id}': {exc}")
            continue

        try:
            # A literal value (a webhook's, a parent flow's) is never rendered,
            # so a field type must check it in full, braces and all.
            value_context = replace(context, literal_value=True) if value_is_literal else context
            resolved[field_id] = await ft.resolve_value(raw_value, definition, value_context)
        except ValueError as exc:
            if raw_has_jinja:
                warnings.append(
                    f"Field '{field.label or field_id}': {exc} "
                    "(value contains a template; checked at run time)"
                )
                resolved[field_id] = raw_value
                continue
            errors.append(f"Field '{field_id}': {exc}")
            continue

        # A field type may read an empty submission as nothing chosen (a file
        # field given "" or []): a required field still needs a value.
        if is_required and resolved[field_id] is None:
            errors.append(f"Required field '{field_id}' was not provided")
            continue

        # Per-field validation rules (authoritative, run after type coercion).
        # An empty optional value (a file field given []) skips them, as an
        # omitted one does.
        if (
            resolved[field_id] is not None
            and isinstance(field.config, dict)
            and field.config.get("validations")
        ):
            if variables is None:
                variables = await _load_global_variables(context)
            rule_errors = ft.validate_value(
                resolved[field_id],
                field.config,
                # Another field a rule compares with counts with its default
                # when left empty, whichever order the fields resolve in.
                {**condition_base, **resolved},
                variables,
            )
            for msg in rule_errors:
                if raw_has_jinja:
                    warnings.append(
                        f"Field '{field.label or field_id}': {msg} "
                        "(value contains a template; checked at run time)"
                    )
                else:
                    errors.append(f"Field '{field.label or field_id}': {msg}")

        # What the rules read is final now (a file list the worker renders
        # drops the looked-up files' details here).
        resolved[field_id] = ft.finalize_value(resolved[field_id])

        # Membership for dynamically-sourced selects: the option list is part
        # of the input contract, so a value the source would never offer is
        # rejected — the same guarantee core.static already enforces inside
        # resolve_value. Filters are resolved from the submitted sibling
        # values, so cascade constraints (e.g. datacenter must belong to the
        # chosen region) are enforced too. Values still carrying Jinja
        # templates resolve on the worker and are skipped, mirroring the
        # validation-rule path; sources that cannot determine membership
        # (contains() → None, e.g. third-party plugins) are skipped as well.
        option_source = field.option_source
        if (
            option_source is not None
            and option_source.kind != "core.static"
            and resolved.get(field_id) not in (None, "")
        ):
            source_impl = registry.get_option_source(option_source.kind)
            if source_impl is not None:
                option_filters = resolve_option_filters(option_source, {**submitted, **resolved})
                resolved_value = resolved[field_id]
                candidates = (
                    resolved_value if isinstance(resolved_value, list) else [resolved_value]
                )
                # Batch the check: one lookup/scan answers every selected value.
                checkable: list[str] = []
                for candidate in candidates:
                    if candidate in (None, ""):
                        continue
                    if (
                        not value_is_literal
                        and isinstance(candidate, str)
                        and contains_jinja(candidate)
                    ):
                        continue
                    text = str(candidate)
                    if text not in checkable:
                        checkable.append(text)
                if checkable:
                    verdicts = await source_impl.contains_many(checkable, option_filters, context)
                    rejected = [c for c in checkable if verdicts.get(c) is False]
                    if rejected:
                        # Sources whose values are opaque ids (inventory) name
                        # the offender; ones whose values are already readable
                        # (CSV columns, static lists) fall through to the value.
                        labels = await describe_values_safely(source_impl, rejected, context)
                        for candidate in rejected:
                            label = labels.get(candidate)
                            shown = f"{label!r} ({candidate})" if label else repr(candidate)
                            errors.append(
                                f"Field '{field.label or field_id}': {shown} "
                                "is not one of the allowed options"
                            )

    return resolved, errors, warnings


def build_resolved_snapshot(
    contract: CompiledInterfaceContract,
    resolved: dict[str, Any],
) -> dict[str, Any]:
    """Build a human-readable provenance snapshot for audit storage.

    Each entry carries label + type for display purposes even if the flow
    definition changes later.
    """
    snapshot: dict[str, Any] = {}
    for field_id, value in resolved.items():
        field = contract.fields.get(field_id)
        if field is None:
            snapshot[field_id] = {"value": value}
            continue
        snapshot[field_id] = {
            "label": field.label,
            "type": field.type,
            "value": value,
        }
    return snapshot


def _values_overlap(left: Any, right: Any) -> bool:
    """True when the (scalar-or-list) operands share at least one value.

    Mirrors ``valuesOverlap`` in ``apps/ui/src/lib/validation.ts`` so a
    multi-value source field (multi-select / multi-device) is treated the same
    way on both sides of an ``in`` / ``not_in`` condition.
    """
    left_values = left if isinstance(left, list) else [left]
    right_values = right if isinstance(right, list) else [right]
    return any(value in right_values for value in left_values)


def _as_condition_number(value: Any) -> float | None:
    """Coerce a value to a finite number, or ``None`` when it is not numeric.

    Mirrors ``asFiniteNumber`` in the client: empty/absent/list values are *not*
    numbers (so a numeric comparison against them is false), rather than being
    coerced to ``0`` as the previous implementation did.
    """
    if value is None or value == "" or isinstance(value, list):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _condition_file_names(raw: Any) -> list[str]:
    """The file names a condition's source value holds.

    A repository file value (a reference or a list of them) gives each file's
    name; plain text is read as a file name. Names with a template are left
    out. Mirrors ``conditionFileNames`` in ``apps/ui/src/lib/validation.ts``.
    """
    items = raw if isinstance(raw, list) else [raw]
    names: list[str] = []
    for item in items:
        if isinstance(item, str):
            text = item.strip()
            name = None if not text or contains_jinja(text) else text.rpartition("/")[2]
        else:
            name = file_item_name(item)
        if name:
            names.append(name)
    return names


def _file_names_match(op: str, raw: Any, cv: Any) -> bool:
    """``name_matches`` / ``ext_in``: whether any file the source holds matches.

    A pattern that is not safe to run, or no file at all, does not match.
    """
    names = _condition_file_names(raw)
    if not names:
        return False
    if op == "ext_in":
        extensions = parse_extensions(cv)
        return bool(extensions) and any(has_extension(name, extensions) for name in names)
    pattern = "" if cv is None else str(cv)
    regex = condition_regex(pattern)
    return regex is not None and any(regex.search(name) for name in names)


def _eval_condition(cond: ConditionExpression, values: dict[str, Any]) -> bool:
    """Evaluate a condition expression against a set of current field values.

    Kept aligned with the client evaluator (``evaluateContractCondition`` in
    ``apps/ui/src/lib/validation.ts``): because the resolver silently drops the
    values of fields it deems hidden/disabled, any divergence here would mean a
    field the operator filled in is dropped (or a hidden field is required).
    """
    if cond.conditions is not None:
        # A group: several edges of one kind into the field. An empty group
        # holds, like a field with no condition.
        results = [_eval_condition(child, values) for child in cond.conditions]
        return any(results) if cond.combinator == "OR" and results else all(results)

    raw = values.get(cond.field_id)
    op = cond.operator
    cv = cond.value

    if op == "truthy":
        return bool(raw)
    if op == "falsy":
        return not bool(raw)
    if op == "eq":
        return raw == cv
    if op == "ne":
        return raw != cv
    if op == "in":
        return _values_overlap(raw, cv)
    if op == "not_in":
        return not _values_overlap(raw, cv)
    if op in ("name_matches", "ext_in"):
        return _file_names_match(op, raw, cv)
    if op in ("gt", "lt", "gte", "lte"):
        left = _as_condition_number(raw)
        right = _as_condition_number(cv)
        if left is None or right is None:
            return False
        if op == "gt":
            return left > right
        if op == "lt":
            return left < right
        if op == "gte":
            return left >= right
        return left <= right
    # Unknown operator — mirror the client's truthy fallback (operators are
    # schema-validated upstream, so this is only reachable via hand-built data).
    logger.warning("Unknown condition operator '%s' for field '%s'", op, cond.field_id)
    return bool(raw)
