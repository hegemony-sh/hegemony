# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Framework-agnostic target-resolution payload contracts."""

from typing import Any, TypeAlias, TypedDict


class StepTargetResolution(TypedDict):
    """Resolved per-step targeting payload sent from API to worker."""

    ips: list[str]


StepTargetsResolvedByNode: TypeAlias = dict[str, StepTargetResolution]


#: Selector type that narrows a role to the devices a run-time value names.
ROLE_MEMBER_SELECTOR = "role_member"

#: Most device references one ``role_member`` value may name.
MAX_ROLE_MEMBER_REFERENCES = 500


def selector_roles(selectors: list[Any]) -> list[str]:
    """The distinct role names ``role`` and ``role_member`` selectors name, in order."""
    roles: list[str] = []
    for selector in selectors:
        if not isinstance(selector, dict):
            continue
        if selector.get("type") not in ("role", ROLE_MEMBER_SELECTOR):
            continue
        role = selector.get("role")
        if isinstance(role, str) and role.strip() and role.strip() not in roles:
            roles.append(role.strip())
    return roles


def role_member_selectors(selectors: list[Any]) -> list[dict[str, Any]]:
    """The ``role_member`` selectors of a step, in order."""
    return [
        selector
        for selector in selectors
        if isinstance(selector, dict) and selector.get("type") == ROLE_MEMBER_SELECTOR
    ]


def _reference_keys(reference: Any) -> list[str]:
    """The strings one device reference can match: an id or a name."""
    if isinstance(reference, str):
        value = reference.strip()
        return [value] if value else []
    if isinstance(reference, dict):
        keys = [reference.get("id"), reference.get("name")]
        return [str(key).strip() for key in keys if isinstance(key, str) and key.strip()]
    return []


class RoleMemberMatch(TypedDict):
    """The devices of a role one ``role_member`` value names."""

    devices: list[dict[str, Any]]
    unknown: list[str]
    #: The value names more than :data:`MAX_ROLE_MEMBER_REFERENCES` devices;
    #: nothing is matched and the caller fails the step.
    too_many: bool


#: Longest device reference echoed back in ``unknown``.
_MAX_LABEL_CHARS = 80


def match_role_members(role_devices: list[dict[str, Any]], value: Any) -> RoleMemberMatch:
    """Pick the devices of a role that ``value`` names.

    ``value`` is what the selector's ``device`` rendered to: one reference or
    a list of them. A reference is a device id or name (a string), or a device
    record (a dict with ``id`` or ``name``, as ``targets.<role>`` lists them).
    Only devices already bound to the role can match, so a value can never
    reach a device the run form did not allow. References that match no
    device of the role come back in ``unknown``; the caller fails the step.
    The devices keep the role's order and appear once. A value naming more
    than :data:`MAX_ROLE_MEMBER_REFERENCES` devices matches nothing and sets
    ``too_many``: cutting the list short would leave devices out silently.
    """
    references = value if isinstance(value, list) else [value]
    if len(references) > MAX_ROLE_MEMBER_REFERENCES:
        return {"devices": [], "unknown": [], "too_many": True}
    by_key: dict[str, int] = {}
    for index, device in enumerate(role_devices):
        for key in (device.get("id"), device.get("name")):
            if isinstance(key, str) and key and key not in by_key:
                by_key[key] = index
    picked: set[int] = set()
    unknown: list[str] = []
    for reference in references:
        keys = _reference_keys(reference)
        hit = next((by_key[key] for key in keys if key in by_key), None)
        if hit is None:
            label = (keys[0] if keys else repr(reference))[:_MAX_LABEL_CHARS]
            if label not in unknown:
                unknown.append(label)
        else:
            picked.add(hit)
    devices = [device for index, device in enumerate(role_devices) if index in picked]
    return {"devices": devices, "unknown": unknown, "too_many": False}
