# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device inventory facts, separate from connection and synchronization metadata."""

from copy import deepcopy
from typing import Any


def device_inventory_data(device: Any) -> dict[str, Any]:
    """Read an explicitly linked source, never infer ownership from a device name.

    Relationships are eagerly loaded with the device, so this also works when
    serializing detached run targets. Local copies have no source link.
    """
    source = (
        getattr(device, "source_object", None)
        if getattr(device, "source_object_id", None) is not None
        else None
    )
    # A source from another org or provider is never read. Neither is a soft-deleted
    # one: projection treats a tombstoned object as absent, and a device whose link
    # outlived its object falls back to its own attributes until the next sync
    # re-links it or clears the link.
    if source is not None and (
        source.org_id != device.org_id
        or source.provider_id != device.provider_id
        or getattr(source, "deleted_at", None) is not None
    ):
        source = None
    return {
        "attributes": deepcopy(
            (source.attributes if source is not None else getattr(device, "attributes", None)) or {}
        ),
        "relationships": deepcopy(source.relationships or []) if source is not None else [],
        "source_object_id": source.id if source is not None else None,
        "source_object_type": source.object_type if source is not None else None,
    }
