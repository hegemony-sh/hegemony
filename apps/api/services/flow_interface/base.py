# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Abstract base classes for flow interface field types and option sources."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ...schemas import (
        CompiledOptionSource,
        FieldTypeManifest,
        InterfaceOptionItem,
        OptionSourceManifest,
    )

# Sentinel compiled from an authored static filter with ``static_value: null``.
# Option sources interpret it as an explicit "value is unset" match (e.g.
# ``parent_id: null`` → root sites only). A plain None cannot be used because
# the options endpoint skips None-valued static filters entirely.
NULL_FILTER_VALUE = "__null__"

logger = logging.getLogger(__name__)


def resolve_option_filters(
    option_source: CompiledOptionSource,
    current_values: dict[str, Any],
) -> dict[str, Any]:
    """Build the filter dict passed to :meth:`OptionSource.fetch`/``contains``.

    Resolves each compiled :class:`OptionFilter` — cascading filters pull the
    named sibling field's value from ``current_values``, static filters use
    their fixed value — and injects the reserved ``__static_options`` /
    ``__source_config`` keys. Shared by the options endpoint and the input
    resolver so option fetching and membership validation can never drift.
    """
    filters: dict[str, Any] = {}
    if option_source.filters:
        for filter_key, opt_filter in option_source.filters.items():
            if opt_filter.from_field and opt_filter.from_field in current_values:
                filters[filter_key] = current_values[opt_filter.from_field]
            elif opt_filter.static_value is not None:
                filters[filter_key] = opt_filter.static_value

    if option_source.static_options:
        filters["__static_options"] = option_source.static_options
    if option_source.config:
        filters["__source_config"] = option_source.config
    return filters


@dataclass
class RequestContext:
    """Context passed to field types and option sources during request handling.

    Carries the authenticated user's identity, their roles, and a live
    database session for RBAC-filtered queries.

    ``flow_id`` / ``flow_version`` identify the flow whose form is being
    resolved. Option sources that read flow-scoped data (e.g. an attachment
    file) need them to locate that data; ``flow_version`` is set when the
    caller pinned a specific committed version so version-scoped reads stay
    consistent with the pinned graph.

    ``org_id`` is the organization the form is resolved for (the run's org).
    Variable references in validation rules read that org's variables only;
    without it they resolve against an empty set.

    ``literal_value`` is set for one value a webhook or a parent flow sent:
    the worker never renders it, so it is checked in full.
    """

    user_subject: str
    user_roles: list[str] = field(default_factory=list)
    db: Any = None  # AsyncSession — typed as Any to avoid circular imports
    flow_id: Any = None  # UUID — typed as Any to avoid a models/uuid import here
    flow_version: int | None = None
    org_id: Any = None  # UUID of the run's organization
    # True while resolving a value a webhook or a parent flow sent: the worker
    # never renders it, so a field type checks it in full instead of deferring
    # a value that looks like a template.
    literal_value: bool = False


@dataclass
class OptionSourceFetchResult:
    """Exact option-source fetch metadata returned to API callers."""

    options: list[InterfaceOptionItem]
    total: int
    truncated: bool = False


class FieldType(ABC):
    """Abstract base class for a registered field type.

    Subclasses must set ``type_id`` as a class attribute and implement
    ``manifest()``.  The remaining methods have safe default implementations.
    """

    type_id: str  # Override in subclass, e.g. "core.text"

    @abstractmethod
    def manifest(self) -> FieldTypeManifest:
        """Return the frontend-safe manifest for this field type."""
        ...

    def validate_definition(self, definition: dict[str, Any]) -> list[str]:
        """Validate a field node's config dict.

        Returns a list of human-readable error strings (empty = valid).
        Called by the compiler when it encounters a node of this type.
        """
        return []

    def validate_value(
        self,
        value: Any,
        definition: dict[str, Any],
        values: dict[str, Any],
        variables: dict[str, Any],
    ) -> list[str]:
        """Validate an already-coerced value against the field's rules.

        ``values`` are all submitted form values (for cross-field rules) and
        ``variables`` is the global-variable map (for variable-ref rules).
        Returns a list of human-readable error strings (empty = valid).
        """
        return []

    def finalize_value(self, value: Any) -> Any:
        """The resolved value as run inputs keep it, after the validation rules ran.

        :meth:`resolve_value` may keep details only the validation rules need;
        the resolver passes its result through this method before storing it.
        The default returns ``value`` unchanged.
        """
        return value

    def validate_default(self, default_value: Any, definition: dict[str, Any]) -> list[str]:
        """Check a field's authored default against its own config.

        Called by the compiler; each returned message becomes a warning, since
        the default is refused only when a run uses it. The default returns
        nothing.
        """
        return []

    def link_definition(self, definition: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        """The field's config with the settings other fields' values fill in.

        A compiled field may take a setting from another field (a file field's
        folder from a select). ``values`` are the form's current values. The
        default returns ``definition`` unchanged.

        Raises ``ValueError`` with a human-readable message when the other
        field's value cannot fill the setting.
        """
        return definition

    async def resolve_value(
        self,
        value: Any,
        definition: dict[str, Any],
        context: RequestContext,
    ) -> Any:
        """Coerce and resolve a submitted value at run-creation time.

        The default implementation is a passthrough.  Override to add type
        coercion or reference expansion. ``context`` carries the caller's
        identity/roles and a DB session for implementations that need them
        (no built-in field type currently performs RBAC checks).

        Raises ``ValueError`` with a human-readable message on invalid input.
        """
        return value


async def describe_values_safely(
    source_impl: OptionSource,
    values: list[str],
    context: RequestContext,
) -> dict[str, str]:
    """Best-effort labels for rejected values, for use in validation errors.

    Wraps :meth:`OptionSource.describe_many` so a source that raises while
    labelling degrades to raw values rather than masking the validation error
    the caller was actually reporting.
    """
    try:
        return await source_impl.describe_many(values, context)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Option source %s failed to label rejected values",
            getattr(source_impl, "kind_id", "?"),
            exc_info=True,
        )
        return {}


class OptionSource(ABC):
    """Abstract base class for a registered option source.

    Option sources are independent of field types so that, e.g.,
    ``inventory.devices`` can back both ``inventory.device`` fields and
    plain ``core.enum`` fields that happen to pull from inventory.
    """

    kind_id: str  # Override in subclass, e.g. "inventory.devices"

    @abstractmethod
    def manifest(self) -> OptionSourceManifest:
        """Return the frontend-safe manifest for this option source."""
        ...

    def validate_config(self, config: dict[str, Any] | None) -> list[str]:
        """Validate a field's per-source ``option_source.config`` dict.

        Returns human-readable problem strings (empty = valid). Called by the
        compiler, so implementations must be pure (no DB access) — DB-dependent
        checks (e.g. "does the attachment exist?") belong in the validate
        endpoint.
        """
        return []

    async def contains(
        self,
        value: str,
        filters: dict[str, Any],
        context: RequestContext,
    ) -> bool | None:
        """Whether ``value`` is currently one of this source's options.

        ``filters`` is the resolved dict exactly as :meth:`fetch` receives it
        (cascading values from the submitted form state, static filter values,
        and the reserved ``__static_options`` / ``__source_config`` keys), so
        membership honours the same constraints as the option list itself.

        Return ``None`` when membership cannot be determined (the default) —
        callers must then skip the check, keeping third-party sources that
        predate this hook working unchanged. Return ``False`` to reject the
        submitted value.
        """
        return None

    async def contains_many(
        self,
        values: list[str],
        filters: dict[str, Any],
        context: RequestContext,
    ) -> dict[str, bool | None]:
        """Batch form of :meth:`contains` for multi-select membership checks.

        Returns a verdict per value. The default delegates to
        :meth:`contains` once per value; sources that can answer with a single
        lookup or scan should override this.
        """
        return {value: await self.contains(value, filters, context) for value in values}

    async def describe_many(
        self,
        values: list[str],
        context: RequestContext,
    ) -> dict[str, str]:
        """Human-readable labels for ``values``, for use in error messages.

        Sources whose values are opaque identifiers (a device UUID, say) should
        override this so a rejected selection can be reported by name instead
        of by id. Return a label per value that can be named; omit the rest —
        callers fall back to the raw value, so returning ``{}`` (the default) is
        always safe and keeps third-party sources working unchanged.

        Deliberately takes no ``filters``: this is called precisely *because* a
        value failed a filtered membership check, so a filtered lookup would
        find nothing. Labelling looks the value up on identity alone.
        """
        return {}

    @abstractmethod
    async def fetch(
        self,
        filters: dict[str, Any],
        search: str | None,
        limit: int,
        context: RequestContext,
    ) -> OptionSourceFetchResult:
        """Fetch options, applying filters and optional text search.

        ``filters`` is a dict of ``{filter_key: resolved_value}`` where the
        values have already been taken from the submitted form state by the
        caller.  Item visibility follows the platform's access model: today
        any authenticated user with form access may list inventory (matching
        ``GET /devices``); implementations that expose more sensitive data
        must filter using ``context.user_roles`` / ``context.db``.
        """
        ...
