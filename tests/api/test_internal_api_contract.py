# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The internal API stays usable by a worker one minor release behind the API.

See docs/development/compatibility.md. The snapshot in
``fixtures/internal_api_contract.json`` holds, for every internal route of
``apps/api/auth/internal_access.yaml``, its parameters (keyed
``<in>:<name>``, e.g. ``query:handle``) and the fields of its request body
(nested ones as dotted paths) and of its typed success answer, each with
whether it is required. Against it:

- a route, parameter or body field in the snapshot must still exist: an older
  worker still sends it;
- an answer field in the snapshot must still exist: an older worker reads it;
- nothing optional or new may become required: an older worker does not send it.

Adding a route or an optional field is allowed, but changes the snapshot.
Regenerate it on purpose with ``UPDATE_INTERNAL_API_CONTRACT=1 uv run pytest
tests/api/test_internal_api_contract.py`` and commit the result. Removing
something from the snapshot is a breaking change of the internal API: keep
the old form until no supported worker sends it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

SNAPSHOT = Path(__file__).parent / "fixtures" / "internal_api_contract.json"

Contract = dict[str, dict[str, dict[str, bool]]]


def _resolve(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec["components"]["schemas"][name]
    return schema


def _object_fields(
    spec: dict[str, Any], schema: dict[str, Any], prefix: str, seen: frozenset[str]
) -> dict[str, bool]:
    """Every field of an object schema, nested ones as dotted paths.

    ``a.b`` for an object field, ``a[].b`` inside list items, ``a{}.b`` inside
    the values of a typed map.
    """
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        if name in seen:  # a recursive model: its fields are already listed above
            return {}
        seen = seen | {name}
        schema = _resolve(spec, schema)
    fields: dict[str, bool] = {}
    for key in ("anyOf", "oneOf", "allOf"):
        for part in schema.get(key, []):
            fields.update(_object_fields(spec, part, prefix, seen))
    if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
        fields.update(_object_fields(spec, schema["items"], f"{prefix}[]", seen))
    # A typed map (dict[str, Model]): its values' fields, under "{}". An
    # untyped one (additionalProperties: true) has nothing to list.
    if isinstance(schema.get("additionalProperties"), dict):
        fields.update(_object_fields(spec, schema["additionalProperties"], f"{prefix}{{}}", seen))
    required = set(schema.get("required", []))
    for name, child in schema.get("properties", {}).items():
        path = f"{prefix}.{name}" if prefix else name
        fields[path] = name in required
        fields.update(_object_fields(spec, child, path, seen))
    return fields


def _body_fields(spec: dict[str, Any], operation: dict[str, Any]) -> dict[str, bool]:
    body = operation.get("requestBody")
    if not body:
        return {}
    fields: dict[str, bool] = {"(body)": bool(body.get("required"))}
    for media in body.get("content", {}).values():
        fields.update(_object_fields(spec, media.get("schema", {}), "", frozenset()))
    return fields


def _answer_fields(spec: dict[str, Any], operation: dict[str, Any]) -> dict[str, bool]:
    """The fields of the success answer, when it is typed; ``{}`` for an untyped one."""
    responses = operation.get("responses", {})
    answer = next((responses[code] for code in ("200", "201") if code in responses), None)
    fields: dict[str, bool] = {}
    for media in (answer or {}).get("content", {}).values():
        fields.update(_object_fields(spec, media.get("schema", {}), "", frozenset()))
    return fields


def _parent(field: str) -> str | None:
    """The field that holds ``field``: ``a`` for ``a.b``, ``a[].b`` and ``a{}.b``; None at the top."""
    if "." not in field:
        return None
    head = field.rsplit(".", 1)[0]
    while head.endswith(("[]", "{}")):
        head = head[:-2]
    return head


def _current_contract() -> Contract:
    os.environ.setdefault("OTEL_SDK_DISABLED", "true")
    from apps.api.auth.service_identity import internal_route_access
    from apps.api.main import app

    spec = app.openapi()
    contract: Contract = {}
    for method, path in sorted(internal_route_access()):
        operation = spec["paths"].get(path, {}).get(method.lower())
        if operation is None:
            continue
        params = {
            f"{p['in']}:{p['name']}": bool(p.get("required"))
            for p in operation.get("parameters", [])
        }
        contract[f"{method} {path}"] = {
            "params": params,
            "body": _body_fields(spec, operation),
            "answer": _answer_fields(spec, operation),
        }
    return contract


def _problems(old: Contract, new: Contract) -> list[str]:
    problems = []
    for route, parts in old.items():
        if route not in new:
            problems.append(f"{route}: removed")
            continue
        for part, fields in parts.items():
            now = new[route].get(part, {})
            for name, required in fields.items():
                if name not in now:
                    problems.append(f"{route}: {part} {name!r} removed")
                elif part == "answer":
                    continue  # an older worker reads answer fields; it sends none
                elif now[name] and not required:
                    problems.append(f"{route}: {part} {name!r} became required")
    for route, parts in new.items():
        before = old.get(route)
        if before is None:
            continue
        for part, fields in parts.items():
            if part == "answer":
                continue
            known = before.get(part, {})
            for name, required in fields.items():
                parent = _parent(name)
                # a required field inside a new optional object is not sent by an
                # older worker only together with that object, which it never sends
                if required and name not in known and (parent is None or parent in known):
                    problems.append(f"{route}: new required {part} {name!r}")
    return problems


def test_every_internal_route_is_in_the_openapi_document():
    from apps.api.auth.service_identity import internal_route_access

    assert len(_current_contract()) == len(internal_route_access())


def test_the_internal_api_stays_compatible_with_older_workers():
    current = _current_contract()
    snapshot: Contract = json.loads(SNAPSHOT.read_text())

    # checked against the committed snapshot first: regenerating it must not
    # hide a breaking change
    assert _problems(snapshot, current) == [], (
        "breaking change of the internal API: an older worker would fail "
        "(docs/development/compatibility.md)"
    )
    if os.environ.get("UPDATE_INTERNAL_API_CONTRACT") == "1":
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
        return
    assert current == snapshot, (
        "the internal API grew: regenerate the snapshot with "
        "UPDATE_INTERNAL_API_CONTRACT=1 and commit it"
    )


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ({"GET /x": {"params": {}, "body": {}}}, {}, "GET /x: removed"),
        (
            {"GET /x": {"params": {"a": False}, "body": {}}},
            {"GET /x": {"params": {}, "body": {}}},
            "GET /x: params 'a' removed",
        ),
        (
            {"POST /x": {"params": {}, "body": {"a": False}}},
            {"POST /x": {"params": {}, "body": {"a": True}}},
            "POST /x: body 'a' became required",
        ),
        (
            {"POST /x": {"params": {}, "body": {}}},
            {"POST /x": {"params": {}, "body": {"b": True}}},
            "POST /x: new required body 'b'",
        ),
    ],
)
def test_the_rules(old, new, problem):
    assert _problems(old, new) == [problem]


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        (
            {"GET /x": {"params": {"query:a": False}, "body": {}}},
            {"GET /x": {"params": {"header:a": False}, "body": {}}},
            "GET /x: params 'query:a' removed",
        ),
        (
            {"POST /x": {"params": {}, "body": {"a": False, "a.b": False}}},
            {"POST /x": {"params": {}, "body": {"a": False, "a.b": True}}},
            "POST /x: body 'a.b' became required",
        ),
        (
            {"POST /x": {"params": {}, "body": {"a": False}}},
            {"POST /x": {"params": {}, "body": {"a": False, "a[].c": True}}},
            "POST /x: new required body 'a[].c'",
        ),
    ],
)
def test_parameter_location_and_nested_fields(old, new, problem):
    assert _problems(old, new) == [problem]


def test_a_required_field_of_a_new_optional_object_is_allowed():
    old = {"POST /x": {"params": {}, "body": {"a": False}}}
    new = {"POST /x": {"params": {}, "body": {"a": False, "n": False, "n.k": True}}}
    assert _problems(old, new) == []


def test_nested_fields_are_read_from_referenced_models():
    spec = {
        "components": {
            "schemas": {
                "Outer": {
                    "type": "object",
                    "required": ["items"],
                    "properties": {
                        "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
                        "meta": {
                            "anyOf": [{"$ref": "#/components/schemas/Item"}, {"type": "null"}]
                        },
                    },
                },
                "Item": {
                    "type": "object",
                    "required": ["k"],
                    "properties": {
                        "k": {"type": "string"},
                        "self": {"$ref": "#/components/schemas/Item"},
                    },
                },
            }
        }
    }
    operation = {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Outer"}}},
        }
    }
    assert _body_fields(spec, operation) == {
        "(body)": True,
        "items": True,
        "items[].k": True,
        "items[].self": False,
        "meta": False,
        "meta.k": True,
        "meta.self": False,
    }


def test_new_routes_and_optional_fields_are_allowed():
    old = {"POST /x": {"params": {}, "body": {"a": True}}}
    new = {
        "POST /x": {"params": {"query:q": False}, "body": {"a": True, "b": False}},
        "GET /y": {"params": {"path:z": True}, "body": {}},
    }
    assert _problems(old, new) == []


def test_an_answer_field_may_not_be_removed_but_may_be_added_or_become_required():
    old = {"GET /x": {"params": {}, "body": {}, "answer": {"artifacts": False, "id": True}}}
    new = {
        "GET /x": {"params": {}, "body": {}, "answer": {"id": True, "artifacts": True, "n": True}}
    }
    assert _problems(old, new) == []
    assert _problems(old, {"GET /x": {"params": {}, "body": {}, "answer": {"id": True}}}) == [
        "GET /x: answer 'artifacts' removed"
    ]


def test_fields_inside_a_typed_map_are_listed():
    """dict[str, Model] values, as in step-outputs; an untyped map lists nothing."""
    spec = {
        "components": {
            "schemas": {
                "Summary": {
                    "type": "object",
                    "required": ["output"],
                    "properties": {"output": {"type": "string"}, "ok": {"type": "boolean"}},
                },
            }
        }
    }
    schema = {
        "type": "object",
        "properties": {
            "step_outputs": {
                "type": "object",
                "additionalProperties": {"$ref": "#/components/schemas/Summary"},
            },
            "free": {"type": "object", "additionalProperties": True},
        },
    }
    assert _object_fields(spec, schema, "", frozenset()) == {
        "step_outputs": False,
        "step_outputs{}.output": True,
        "step_outputs{}.ok": False,
        "free": False,
    }


def test_a_removed_or_newly_required_map_value_field_is_caught():
    old = {
        "GET /x": {"params": {}, "body": {}, "answer": {"m": True, "m{}.output": True}},
        "POST /y": {"params": {}, "body": {"m": False, "m{}.k": False}, "answer": {}},
    }
    new = {
        "GET /x": {"params": {}, "body": {}, "answer": {"m": True}},
        "POST /y": {
            "params": {},
            "body": {"m": False, "m{}.k": True, "m{}.n": True},
            "answer": {},
        },
    }
    assert _problems(old, new) == [
        "GET /x: answer 'm{}.output' removed",
        "POST /y: body 'm{}.k' became required",
        "POST /y: new required body 'm{}.n'",
    ]
