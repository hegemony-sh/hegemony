# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Target resolution for flow steps.

Three selector types are supported:

- ``role``: resolved at run time from ``related_targets`` via the worker's
  ``target_devices_by_role`` map. No payload is needed from the API.
- ``role_member``: like ``role``, but the worker narrows the role to the
  devices its ``device`` value names when the step runs (for example the
  current item of a for-each loop). No payload is needed from the API either.
- ``ip``: direct address targeting that bypasses the device DB. The API
  flattens the addresses into a deduped list the worker consumes directly.

There is no device/site/tags/composite resolution; roles are the abstraction
flows use for device groups, and concrete devices are bound per run.
"""

from __future__ import annotations

import ipaddress
from typing import Any
from uuid import UUID

from packages.core.targeting import ROLE_MEMBER_SELECTOR, StepTargetResolution


async def resolve_targets(
    selectors: list[dict[str, Any]],
    *,
    run_id: UUID | None = None,
    step_id: str | None = None,
) -> StepTargetResolution:
    """Reduce a step's selectors to a worker-ready payload.

    Returns ``{"ips": [...]}``. Role and role member selectors contribute nothing because the
    worker resolves them at run start from ``related_targets``; only direct
    ``ip`` selectors need to travel through the run record.
    """
    ips: list[str] = []
    seen_ips: set[str] = set()

    for selector in selectors:
        if not isinstance(selector, dict):
            raise ValueError(f"Invalid target selector: {selector!r}")
        sel_type = selector.get("type")
        if sel_type in ("role", ROLE_MEMBER_SELECTOR):
            role = selector.get("role")
            if not isinstance(role, str) or not role.strip():
                raise ValueError("Role selector missing non-empty 'role'")
            if sel_type == ROLE_MEMBER_SELECTOR:
                device = selector.get("device")
                if not isinstance(device, str) or not device.strip():
                    raise ValueError("Role member selector missing non-empty 'device'")
        elif sel_type == "ip":
            raw_addresses = selector.get("addresses")
            if not isinstance(raw_addresses, list) or not raw_addresses:
                raise ValueError("IP selector requires a non-empty 'addresses' list")
            for addr in raw_addresses:
                if not isinstance(addr, str) or not addr.strip():
                    raise ValueError("IP selector addresses must be non-empty strings")
                value = addr.strip()
                try:
                    ipaddress.ip_address(value)
                except ValueError as exc:
                    raise ValueError(f"Invalid IP address: {addr}") from exc
                if value not in seen_ips:
                    seen_ips.add(value)
                    ips.append(value)
        else:
            raise ValueError(
                f"Unsupported target selector type {sel_type!r} "
                f"(run_id={run_id} step_id={step_id}); only 'role', 'role_member' and 'ip' are supported"
            )

    return {"ips": ips}
