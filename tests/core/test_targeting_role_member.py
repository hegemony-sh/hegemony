# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for picking a role's devices by a ``role_member`` value."""

from packages.core.targeting import match_role_members, role_member_selectors, selector_roles

ROLE = [
    {"id": "id-1", "name": "nx-01"},
    {"id": "id-2", "name": "nx-02"},
    {"id": "id-3", "name": "nx-03"},
]


def test_a_name_an_id_or_a_record_picks_one_device():
    assert match_role_members(ROLE, "nx-02")["devices"] == [ROLE[1]]
    assert match_role_members(ROLE, "id-3")["devices"] == [ROLE[2]]
    assert match_role_members(ROLE, {"id": "id-1", "name": "other"})["devices"] == [ROLE[0]]


def test_a_list_keeps_role_order_and_drops_repeats():
    match = match_role_members(ROLE, ["nx-03", "id-1", "nx-03"])
    assert match["devices"] == [ROLE[0], ROLE[2]]
    assert match["unknown"] == []


def test_a_device_outside_the_role_is_reported_and_never_picked():
    match = match_role_members(ROLE, ["nx-01", "core-01", {"name": "edge-9"}])
    assert match["devices"] == [ROLE[0]]
    assert match["unknown"] == ["core-01", "edge-9"]


def test_an_empty_list_picks_nothing():
    assert match_role_members(ROLE, []) == {
        "devices": [],
        "unknown": [],
        "ambiguous": [],
        "too_many": False,
    }


def test_selector_helpers():
    selectors = [
        {"type": "role_member", "role": "switches", "device": "{{ loop.item }}"},
        {"type": "role", "role": "peers"},
        {"type": "ip", "addresses": ["192.0.2.1"]},
    ]
    assert selector_roles(selectors) == ["switches", "peers"]
    assert role_member_selectors(selectors) == [selectors[0]]


def test_more_than_the_limit_matches_nothing_rather_than_a_prefix():
    from packages.core.targeting import MAX_ROLE_MEMBER_REFERENCES

    match = match_role_members(ROLE, ["nx-01"] * (MAX_ROLE_MEMBER_REFERENCES + 1))
    assert match == {"devices": [], "unknown": [], "ambiguous": [], "too_many": True}


def test_a_name_two_devices_share_is_ambiguous_and_picks_neither():
    role = [*ROLE, {"id": "id-4", "name": "nx-02"}]
    match = match_role_members(role, ["nx-02", "nx-01"])
    assert match["devices"] == [ROLE[0]]
    assert match["ambiguous"] == ["nx-02"]
    # Selecting by id stays exact.
    assert match_role_members(role, "id-4")["devices"] == [role[3]]


def test_a_record_with_an_id_outside_the_role_does_not_fall_back_to_its_name():
    match = match_role_members(ROLE, {"id": "elsewhere", "name": "nx-01"})
    assert match["devices"] == []
    assert match["unknown"] == ["nx-01"]
