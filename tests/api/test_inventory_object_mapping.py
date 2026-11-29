# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SDK declarative object mapping (``ObjectFieldMapping`` / ``map_records``).

Exercises the helper a provider author uses to turn fetched source records into
``ObjectDescriptor`` objects when adding a new (code-driven) object type.
"""

from __future__ import annotations

from hegemony_inventory_sdk import (
    ObjectFieldMapping,
    RelationshipMapping,
    extract_path,
    map_record,
    map_records,
)

_MAPPING = ObjectFieldMapping(
    object_type="ip_prefix",
    identity="id",
    name_field="prefix",
    display_name_field="display",
    field_map={"prefix": "prefix", "vlan": "vlan.vid", "description": "description"},
    relationships=(RelationshipMapping(rel="site", target_object_type="site", source="site.slug"),),
)


def test_extract_path_traverses_nested_mappings() -> None:
    record = {"vlan": {"vid": 10}, "flat": "x"}
    assert extract_path(record, "vlan.vid") == 10
    assert extract_path(record, "flat") == "x"
    assert extract_path(record, "missing.deep") is None
    assert extract_path(record, "flat.nope") is None


def test_map_record_extracts_identity_name_and_attributes() -> None:
    record = {
        "id": 42,
        "prefix": "10.0.0.0/24",
        "display": "Core /24",
        "vlan": {"vid": 10},
        "description": "core",
        "site": {"slug": "ams01"},
    }
    obj = map_record(record, _MAPPING, provider_id="netbox:prod")

    assert obj.provider_id == "netbox:prod"
    assert obj.object_type == "ip_prefix"
    assert obj.external_id == "42"  # coerced to a stable string
    assert obj.name == "10.0.0.0/24"
    assert obj.display_name == "Core /24"
    assert obj.attributes == {"prefix": "10.0.0.0/24", "vlan": 10, "description": "core"}
    assert len(obj.relationships) == 1
    rel = obj.relationships[0]
    assert (rel.rel, rel.target_object_type, rel.target_external_id) == ("site", "site", "ams01")


def test_map_record_omits_relationship_when_source_missing() -> None:
    record = {"id": "p1", "prefix": "10.0.1.0/24"}
    obj = map_record(record, _MAPPING, provider_id="netbox:prod")

    assert obj.external_id == "p1"
    assert obj.name == "10.0.1.0/24"
    # vlan/description paths are absent -> None attributes, not an error.
    assert obj.attributes == {"prefix": "10.0.1.0/24", "vlan": None, "description": None}
    assert obj.relationships == ()


def test_map_record_name_falls_back_to_external_id() -> None:
    obj = map_record({"id": "only-id"}, _MAPPING, provider_id="p")
    assert obj.external_id == "only-id"
    assert obj.name == "only-id"


def test_map_records_maps_each_record() -> None:
    records = [
        {"id": "1", "prefix": "10.0.0.0/24"},
        {"id": "2", "prefix": "10.0.1.0/24"},
    ]
    objects = map_records(records, _MAPPING, provider_id="netbox:prod")
    assert [o.external_id for o in objects] == ["1", "2"]
    assert {o.attributes["prefix"] for o in objects} == {"10.0.0.0/24", "10.0.1.0/24"}
