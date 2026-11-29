# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Core built-in field types for the Flow Interface Builder."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from packages.core.time_window import (
    TIME_WINDOW_FIELD_TYPE,
    TimeWindowError,
    normalize_time_window,
)

from ....schemas import (
    FieldTypeCapabilities,
    FieldTypeManifest,
    ValidationOpSpec,
)
from ..base import FieldType, RequestContext
from ..validation import ops_for_type, validate_field_value, validate_rule_definitions

_NUMBER_OP_LABELS: dict[str, tuple[str, str]] = {
    # op: (label, operand_kind)
    "eq": ("= equals", "number"),
    "ne": ("≠ not equal", "number"),
    "gt": ("> greater than", "number"),
    "lt": ("< less than", "number"),
    "gte": ("≥ at least", "number"),
    "lte": ("≤ at most", "number"),
    "mod_eq": ("% modulo equals", "number"),
}

_TEXT_OP_LABELS: dict[str, tuple[str, str]] = {
    "eq": ("= equals", "text"),
    "ne": ("≠ not equal", "text"),
    "regex": ("matches regex", "regex"),
    "not_regex": ("does not match regex", "regex"),
    "len_eq": ("length =", "number"),
    "len_gt": ("length >", "number"),
    "len_lt": ("length <", "number"),
    "len_gte": ("length ≥", "number"),
    "len_lte": ("length ≤", "number"),
    "allowed_chars": ("allowed characters", "charset"),
    "forbidden_chars": ("forbidden characters", "charset"),
    "starts_with": ("starts with", "text"),
    "ends_with": ("ends with", "text"),
    "contains": ("contains", "text"),
    "not_contains": ("does not contain", "text"),
    "is_lower": ("is lowercase", "none"),
    "is_upper": ("is uppercase", "none"),
    "single_line": ("is single line", "none"),
    "multi_line": ("is multi line", "none"),
    "is_ipv4": ("is an IPv4 address", "none"),
    "is_ipv6": ("is an IPv6 address", "none"),
    "is_ip": ("is an IP address (v4 or v6)", "none"),
    "is_cidr": ("is a network with prefix (CIDR)", "none"),
    "is_hostname": ("is a host name", "none"),
    "is_mac": ("is a MAC address", "none"),
    "is_email": ("is an e-mail address", "none"),
    "is_url": ("is a web address (http/https)", "none"),
}

_ENUM_OP_LABELS: dict[str, tuple[str, str]] = {
    "eq": ("= equals", "text"),
    "ne": ("≠ not equal", "text"),
}

_MULTI_ENUM_OP_LABELS: dict[str, tuple[str, str]] = {
    "count_eq": ("# selected =", "number"),
    "count_gte": ("# selected ≥", "number"),
    "count_lte": ("# selected ≤", "number"),
    "includes": ("includes option", "text"),
    "excludes": ("excludes option", "text"),
}

_WINDOW_OP_LABELS: dict[str, tuple[str, str]] = {
    "duration_gte": ("is at least this long", "number"),
    "duration_lte": ("is at most this long", "number"),
    "lead_gte": ("starts no sooner than", "number"),
    "lead_lte": ("starts no later than", "number"),
    "weekday_in": ("starts on one of the days", "text"),
    "within_hours": ("lies between the hours", "text"),
}

_WINDOW_OPERAND_DETAILS: dict[str, dict[str, str]] = {
    "duration_gte": {"operand_label": "Minutes"},
    "duration_lte": {"operand_label": "Minutes"},
    "lead_gte": {"operand_label": "Minutes from now"},
    "lead_lte": {"operand_label": "Minutes from now"},
    "weekday_in": {"operand_label": "Days, e.g. sat, sun"},
    "within_hours": {
        "operand_label": "From, e.g. 22:00",
        "operand2_kind": "text",
        "operand2_label": "To, e.g. 06:00",
    },
}

_DEVICE_OP_LABELS: dict[str, tuple[str, str]] = {
    "count_eq": ("# devices =", "number"),
    "count_gte": ("# devices ≥", "number"),
    "count_lte": ("# devices ≤", "number"),
    "platform_in": ("platform is one of", "text"),
    "same_site": ("all at one site", "none"),
    "tag_eq": ("tag equals", "text"),
    "state_in": ("state is one of", "text"),
    "is_synced": ("still in the inventory source", "none"),
}

_DEVICE_OPERAND_DETAILS: dict[str, dict[str, str]] = {
    "platform_in": {"operand_label": "Platforms, e.g. iosxe, nxos"},
    "tag_eq": {"operand_label": "Tag", "operand2_kind": "text", "operand2_label": "Value"},
    "state_in": {"operand_label": "States: active, maintenance, disabled"},
}


def build_op_specs(
    field_type: str,
    labels: dict[str, tuple[str, str]],
    operand_details: dict[str, dict[str, str]] | None = None,
) -> list[ValidationOpSpec]:
    """The designer's operator list for ``field_type``, in catalog order.

    ``labels`` maps an operator to its label and operand kind;
    ``operand_details`` adds the operand inputs' labels (and the second
    operand's kind) where the defaults do not fit.
    """
    specs: list[ValidationOpSpec] = []
    arities = ops_for_type(field_type)
    for op, arity in arities.items():
        label, operand_kind = labels.get(op, (op, "text"))
        details = (operand_details or {}).get(op, {})
        specs.append(
            ValidationOpSpec(
                op=op,
                label=label,
                arity=arity,  # type: ignore[arg-type]
                operand_kind=operand_kind,  # type: ignore[arg-type]
                operand_label=details.get("operand_label"),
                operand2_kind=details.get("operand2_kind", "number"),  # type: ignore[arg-type]
                operand2_label=details.get("operand2_label"),
            )
        )
    return specs


class TextField(FieldType):
    """A free-text input in a flow's run form."""

    type_id = "core.text"

    def manifest(self) -> FieldTypeManifest:
        """Return the Text manifest: default, validation, and multiline support."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Text",
            category="Basic",
            icon="type",
            capabilities=FieldTypeCapabilities(
                supports_default=True,
                supports_validation=True,
                supports_multiline=True,
                validation_ops=build_op_specs(self.type_id, _TEXT_OP_LABELS),
            ),
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check authored validation rules via :func:`validate_rule_definitions`."""
        return validate_rule_definitions(self.type_id, definition)

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the field's rules via the shared :func:`validate_field_value` engine."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Coerce the submitted value to ``str``; ``None`` passes through."""
        return str(value) if value is not None else None


class NumberField(FieldType):
    """A numeric input in a flow's run form."""

    type_id = "core.number"

    def manifest(self) -> FieldTypeManifest:
        """Return the Number manifest: default, validation, and subtype support."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Number",
            category="Basic",
            icon="hash",
            capabilities=FieldTypeCapabilities(
                supports_default=True,
                supports_validation=True,
                supports_subtype=True,
                validation_ops=build_op_specs(self.type_id, _NUMBER_OP_LABELS),
            ),
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check authored validation rules via :func:`validate_rule_definitions`."""
        return validate_rule_definitions(self.type_id, definition)

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the field's rules via the shared :func:`validate_field_value` engine."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Coerce the submitted value to a number, honouring the ``subtype`` config.

        Subtype ``int`` requires an integral value, ``float`` always yields a
        float, and no subtype keeps integral inputs as ``int``. ``None`` passes
        through.

        Raises:
            ValueError: If the value is not a finite number, or subtype ``int``
                receives a fractional value.
        """
        if value is None:
            return None
        subtype = definition.get("subtype")
        try:
            fval = float(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Expected a number, got: {value!r}") from exc

        if not math.isfinite(fval):
            raise ValueError(f"Expected a finite number, got: {value!r}")

        if subtype == "int":
            if not fval.is_integer():
                raise ValueError(f"Expected an integer, got: {value!r}")
            return int(fval)
        if subtype == "float":
            return fval
        # No subtype: preserve int when the input has no fractional part.
        return int(fval) if fval.is_integer() else fval


class BoolField(FieldType):
    """A toggle in a flow's run form, yielding a boolean."""

    type_id = "core.bool"

    def manifest(self) -> FieldTypeManifest:
        """Return the Toggle manifest, declaring only default-value support."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Toggle",
            category="Choices",
            icon="toggle-left",
            capabilities=FieldTypeCapabilities(supports_default=True),
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Coerce the submitted value to ``bool``.

        Accepts real booleans, the numbers ``0``/``1``, and the strings
        ``true``/``false``, ``1``/``0``, ``yes``/``no``, ``on``/``off``
        (case-insensitive).

        Raises:
            ValueError: If the value is none of the accepted forms (``None``
                included — this field has no unset state).
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            # Tolerate JSON/form numerics: 0/1 are the only valid boolean values.
            if value == 0:
                return False
            if value == 1:
                return True
            raise ValueError(f"Expected a boolean, got: {value!r}")
        if isinstance(value, str):
            if value.lower() in ("true", "1", "yes", "on"):
                return True
            if value.lower() in ("false", "0", "no", "off"):
                return False
        raise ValueError(f"Expected a boolean, got: {value!r}")


def _static_option_values(definition: dict[str, Any]) -> set[str] | None:
    """Return the allowed value set for a ``core.static`` option source.

    Returns ``None`` when membership cannot (or should not) be enforced server
    side: a dynamic source (e.g. ``inventory.devices``) whose options are not
    known without a query, or a static source with no configured options. Values
    mirror :class:`StaticOptionSource` (``value`` falling back to ``label``).
    """
    os_config = definition.get("option_source")
    if not isinstance(os_config, dict):
        return None
    if os_config.get("kind", "core.static") != "core.static":
        return None
    static = os_config.get("static_options")
    if not isinstance(static, list) or not static:
        return None
    return {str(opt.get("value", opt.get("label", ""))) for opt in static if isinstance(opt, dict)}


class EnumField(FieldType):
    """A single-choice select in a flow's run form."""

    type_id = "core.enum"

    def manifest(self) -> FieldTypeManifest:
        """Return the Select manifest: option-source, default, and validation support."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Select",
            category="Basic",
            icon="chevron-down",
            capabilities=FieldTypeCapabilities(
                supports_options=True,
                supports_default=True,
                supports_validation=True,
                validation_ops=build_op_specs(self.type_id, _ENUM_OP_LABELS),
            ),
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check authored validation rules via :func:`validate_rule_definitions`."""
        return validate_rule_definitions(self.type_id, definition)

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the field's rules via the shared :func:`validate_field_value` engine."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Enforce static-option membership on the submitted value.

        Only ``core.static`` option sources are checked (see
        :func:`_static_option_values`); dynamic sources and ``None`` pass
        through unchanged.

        Raises:
            ValueError: If the value is not one of the configured static options.
        """
        if value is None:
            return None
        allowed = _static_option_values(definition)
        if allowed is not None and str(value) not in allowed:
            raise ValueError(f"{value!r} is not one of the allowed options")
        return value


class MultiEnumField(FieldType):
    """A multiple-choice select in a flow's run form, yielding a list."""

    type_id = "core.multi_enum"

    def manifest(self) -> FieldTypeManifest:
        """Return the Multi Select manifest, adding multiple-selection support."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Multi Select",
            category="Choices",
            icon="list",
            capabilities=FieldTypeCapabilities(
                supports_options=True,
                supports_multiple=True,
                supports_default=True,
                supports_validation=True,
                validation_ops=build_op_specs(self.type_id, _MULTI_ENUM_OP_LABELS),
            ),
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check authored validation rules via :func:`validate_rule_definitions`."""
        return validate_rule_definitions(self.type_id, definition)

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the field's rules via the shared :func:`validate_field_value` engine."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Normalise the value to a list and enforce static-option membership.

        A scalar is wrapped in a single-element list. As with
        :class:`EnumField`, membership is only enforced for ``core.static``
        option sources; ``None`` passes through.

        Raises:
            ValueError: If any element is not one of the configured static
                options.
        """
        if value is None:
            return None
        values = value if isinstance(value, list) else [value]
        allowed = _static_option_values(definition)
        if allowed is not None:
            invalid = [v for v in values if str(v) not in allowed]
            if invalid:
                raise ValueError(f"{invalid!r} are not allowed options")
        return values


class InventoryDeviceField(FieldType):
    """Device-target field.

    Unlike ordinary fields, its submitted value routes to ``related_targets``
    (the device-targeting path) rather than ``inputs``. One device field maps to
    one target role, so step ``target_selectors`` keep resolving devices at run
    time.
    """

    type_id = "inventory.device"

    def manifest(self) -> FieldTypeManifest:
        """Return the Device target manifest, routing values to ``related_targets``.

        Defaults the option source to ``inventory.devices`` and marks the field
        as a target role rather than an ordinary input.
        """
        return FieldTypeManifest(
            type=self.type_id,
            label="Device target",
            category="Targets",
            icon="server",
            capabilities=FieldTypeCapabilities(
                supports_options=True,
                supports_multiple=True,
                supports_default=True,
                supports_validation=True,
                is_target_role=True,
                routes_to="related_targets",
                validation_ops=build_op_specs(
                    self.type_id, _DEVICE_OP_LABELS, _DEVICE_OPERAND_DETAILS
                ),
            ),
            default_config={"option_source": {"kind": "inventory.devices"}},
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check the device-query settings and the authored validation rules.

        The rules run at run creation on the devices it loaded (see
        :func:`~..targets.validate_target_field_rules`), not in
        ``validate_value``: a device field never reaches the input resolver.
        """
        config = definition if isinstance(definition, dict) else {}
        errors: list[str] = []
        if "allow_query" in config and not isinstance(config["allow_query"], bool):
            errors.append("allow_query must be true or false")
        limit = config.get("query_max_devices")
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        ):
            errors.append("query_max_devices must be a whole number of at least 1")
        errors.extend(validate_rule_definitions(self.type_id, config))
        return errors


class TimeWindowField(FieldType):
    """A maintenance window in a flow's run form: a start and an end time.

    The value is ``{"start", "end", "timezone"}`` (see
    :mod:`packages.core.time_window`). The form sends wall-clock times in the
    chosen zone; this field stores them as UTC instants, so a
    ``wait_window`` node in the flow reads the same window whatever zone the
    worker runs in. A window that has already ended is refused when the run
    is created: the run could only fail at its ``wait_window`` node.
    """

    type_id = TIME_WINDOW_FIELD_TYPE

    def manifest(self) -> FieldTypeManifest:
        """Return the Maintenance window manifest (no default: a fixed time would go stale)."""
        return FieldTypeManifest(
            type=self.type_id,
            label="Maintenance window",
            category="Scheduling",
            icon="calendar-clock",
            capabilities=FieldTypeCapabilities(
                supports_default=False,
                supports_validation=True,
                validation_ops=build_op_specs(
                    self.type_id, _WINDOW_OP_LABELS, _WINDOW_OPERAND_DETAILS
                ),
            ),
        )

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Check authored validation rules via :func:`validate_rule_definitions`."""
        return validate_rule_definitions(self.type_id, definition)

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Evaluate the window's rules (length, lead time, days, hours of the day)."""
        return validate_field_value(
            field_type=self.type_id,
            config=definition,
            value=value,
            values=values,
            variables=variables,
        )

    async def resolve_value(
        self, value: Any, definition: dict[str, Any], context: RequestContext
    ) -> Any:
        """Normalize the window to UTC instants and refuse one that has ended.

        Raises:
            ValueError: If the value is not a window, its zone is unknown, it
                ends before it starts, or it has already ended.
        """
        if value is None:
            return None
        try:
            window = normalize_time_window(value)
        except TimeWindowError as exc:
            raise ValueError(str(exc)) from exc
        if window.has_ended(datetime.now(UTC)):
            raise ValueError("The maintenance window has already ended")
        return window.as_value()
