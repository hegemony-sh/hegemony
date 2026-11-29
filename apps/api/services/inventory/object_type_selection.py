# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A provider config's choice of object types to sync, validated against its plugin."""

from __future__ import annotations

from collections.abc import Iterable

from .registry import get_provider_type_info

CORE_RESOURCES = frozenset({"device", "site"})


def served_object_types(provider_type: str) -> list[str] | None:
    """Object types (beyond devices and sites) the provider type declares it serves.

    ``None`` when the type is not registered here, so a caller can tell "serves
    nothing else" from "no plugin installed to ask".
    """
    info = get_provider_type_info(provider_type)
    if info is None:
        return None
    return sorted(
        {str(resource) for resource in info.supported_resources if resource not in CORE_RESOURCES}
    )


def normalize_object_type_selection(
    provider_type: str, selection: Iterable[str] | None, *, discovered: Iterable[str] = ()
) -> list[str] | None:
    """Normalize an ``object_types`` selection: ``None`` = every served type.

    Entries are stripped, deduplicated and sorted. When the provider type is
    registered, every entry must be a type it serves; ``ValueError`` names the
    offenders and what the type does serve.

    ``discovered`` widens that to what *this* provider found when it described itself.
    A plugin's ``supported_resources`` is a property of the provider type and identical
    for every instance of it, so on its own it can never admit the families that make
    discovery worth doing -- a NetBox plugin's models, a later release's tables. Which
    is why it is the caller that passes them: the question is about one provider, and
    this module can only see the type.
    """
    if selection is None:
        return None
    wanted = sorted(
        {value.strip() for value in selection if isinstance(value, str) and value.strip()}
    )
    served = served_object_types(provider_type)
    if served is None:
        return wanted
    # Devices and sites are excluded from both halves. They are not optional extras a
    # selection turns on and off -- they are the platform's own tables, and whether a
    # provider fills them from its own contract or from a bound family is the provider's
    # answer, not an operator's tick box. Discovery reports them like any other family,
    # so without this they would become nameable here through the discovered half alone.
    allowed = set(served) | {
        cleaned
        for value in discovered
        if isinstance(value, str) and (cleaned := value.strip()) and cleaned not in CORE_RESOURCES
    }
    unknown = [value for value in wanted if value not in allowed]
    if unknown:
        offered = ", ".join(sorted(allowed)) or "no object types beyond devices and sites"
        raise ValueError(
            f"object_types: {', '.join(unknown)} not served by the {provider_type} "
            f"provider (it serves: {offered})"
        )
    return wanted
