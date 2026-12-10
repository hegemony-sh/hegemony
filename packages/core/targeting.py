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


class RoleMemberMatch(TypedDict):
    """The devices of a role one ``role_member`` value names."""

    devices: list[dict[str, Any]]
    unknown: list[str]
    #: Names that more than one device of the role carries; select those by id.
    ambiguous: list[str]
    #: The value names more than :data:`MAX_ROLE_MEMBER_REFERENCES` devices;
    #: nothing is matched and the caller fails the step.
    too_many: bool


#: Longest device reference echoed back in ``unknown``.
_MAX_LABEL_CHARS = 80


def match_role_members(role_devices: list[dict[str, Any]], value: Any) -> RoleMemberMatch:
    """Pick the devices of a role that ``value`` names.

    ``value`` is what the selector's ``device`` rendered to: one reference or
    a list of them. A reference is a device id or name (a string), or a device
    record (a dict, as ``targets.<role>`` lists them). Ids and names are kept
    apart: a string matches a device id first, then a device name; a record
    with an ``id`` matches that id only, and one without matches its
    ``name``. A name that more than one device of the role carries goes to
    ``ambiguous`` rather than picking one of them. Only devices already bound
    to the role can match, so a value can never reach a device the run form
    did not allow. References that match no device of the role go to
    ``unknown``. The caller fails the step on either. The devices keep the
    role's order and appear once. A value naming more than
    :data:`MAX_ROLE_MEMBER_REFERENCES` devices matches nothing and sets
    ``too_many``: cutting the list short would leave devices out silently.
    """
    references = value if isinstance(value, list) else [value]
    if len(references) > MAX_ROLE_MEMBER_REFERENCES:
        return {"devices": [], "unknown": [], "ambiguous": [], "too_many": True}
    by_id: dict[str, int] = {}
    by_name: dict[str, list[int]] = {}
    for index, device in enumerate(role_devices):
        device_id, name = device.get("id"), device.get("name")
        if isinstance(device_id, str) and device_id:
            by_id.setdefault(device_id, index)
        if isinstance(name, str) and name:
            by_name.setdefault(name, []).append(index)

    picked: set[int] = set()
    unknown: list[str] = []
    ambiguous: list[str] = []

    def note(target: list[str], label: str) -> None:
        label = label[:_MAX_LABEL_CHARS]
        if label not in target:
            target.append(label)

    def by_device_name(name: str) -> None:
        hits = by_name.get(name, [])
        if len(hits) == 1:
            picked.add(hits[0])
        elif hits:
            note(ambiguous, name)
        else:
            note(unknown, name)

    for reference in references:
        if isinstance(reference, str) and reference.strip():
            key = reference.strip()
            if key in by_id:
                picked.add(by_id[key])
            else:
                by_device_name(key)
        elif isinstance(reference, dict) and isinstance(reference.get("id"), str):
            key = str(reference["id"]).strip()
            if key in by_id:
                picked.add(by_id[key])
            else:
                # The name only as a label, and only when it is text: a
                # rendered record can hold an undefined value there.
                name = reference.get("name")
                note(unknown, name if isinstance(name, str) and name else key)
        elif isinstance(reference, dict) and isinstance(reference.get("name"), str):
            by_device_name(str(reference["name"]).strip())
        else:
            note(unknown, repr(reference))
    devices = [device for index, device in enumerate(role_devices) if index in picked]
    return {"devices": devices, "unknown": unknown, "ambiguous": ambiguous, "too_many": False}
