# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The committed contract reads well as a reference, and its public form hides internals."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from apps.api.openapi_docs import (
    INTERNAL_TAGS,
    OPENAPI_TAGS,
    apply_presentation,
    public_openapi,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
METHODS = {"get", "put", "post", "delete", "patch", "head", "options", "trace"}


def _contract() -> dict[str, Any]:
    """The committed contract, which the OpenAPI sync gate keeps equal to the app's."""
    return json.loads((REPO_ROOT / "apps/api/openapi.json").read_text(encoding="utf-8"))


def _operations(schema: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path, method, operation)
        for path, item in schema["paths"].items()
        for method, operation in item.items()
        if method in METHODS
    ]


def test_every_tag_a_route_uses_is_declared_named_and_grouped():
    """A new router's tag needs a catalog row, or ReDoc would not list its operations."""
    schema = _contract()
    declared = {tag["name"]: tag for tag in schema["tags"]}
    grouped = [tag for group in schema["x-tagGroups"] for tag in group["tags"]]
    used = {tag for _, _, operation in _operations(schema) for tag in operation.get("tags", [])}

    assert used == set(declared), "add the tag to _TAG_CATALOG in apps/api/openapi_docs.py"
    assert sorted(grouped) == sorted(declared), "every tag belongs to exactly one group"
    assert [tag["name"] for tag in schema["tags"]] == [tag["name"] for tag in OPENAPI_TAGS]
    for tag in declared.values():
        assert tag["x-displayName"], tag["name"]
        assert tag["description"].endswith("."), tag["name"]


def test_every_operation_has_a_tag():
    untagged = [f"{m.upper()} {p}" for p, m, op in _operations(_contract()) if not op.get("tags")]
    assert untagged == []


def test_internal_token_and_ui_plumbing_operations_are_marked_internal():
    schema = _contract()
    for path, method, operation in _operations(schema):
        internal = operation.get("x-internal") is True
        takes_internal_token = any(
            "ServiceToken" in requirement for requirement in operation.get("security", [])
        )
        if takes_internal_token or INTERNAL_TAGS.intersection(operation.get("tags", [])):
            assert internal, f"{method.upper()} {path}"
    # The two live streams need a stream ticket, and the ticket endpoints are internal.
    assert schema["paths"]["/runs/{run_id}/monitors/stream"]["get"]["x-internal"] is True
    assert schema["paths"]["/bff/runs/{run_id}/events/stream"]["get"]["x-internal"] is True
    # What API users call stays public, the webhook trigger included.
    for path, method in (("/flows", "get"), ("/runs", "post"), ("/hooks/{path_token}", "post")):
        assert "x-internal" not in schema["paths"][path][method]


def test_public_contract_leaves_out_everything_internal():
    schema = _contract()
    before = copy.deepcopy(schema)

    public = public_openapi(schema)

    assert schema == before, "the full contract is not modified"
    operations = _operations(public)
    assert operations
    assert len(operations) < len(_operations(schema))
    for path, method, operation in operations:
        assert "x-internal" not in operation, f"{method.upper()} {path}"
        assert not path.startswith("/internal")
    assert all(_operations({"paths": {path: item}}) for path, item in public["paths"].items())
    names = {tag["name"] for tag in public["tags"]}
    assert not names & INTERNAL_TAGS
    assert [group["name"] for group in public["x-tagGroups"]] == [
        "Workflows",
        "Runs",
        "Inventory",
        "Secrets and access",
        "Integrations",
        "Administration",
    ]
    assert {tag for group in public["x-tagGroups"] for tag in group["tags"]} == names
    assert "ServiceToken" not in public["components"]["securitySchemes"]
    assert "HTTPBearer" in public["components"]["securitySchemes"]


def test_the_committed_contract_carries_no_development_address():
    """The contract is published as documentation: no localhost URL may leak into it."""
    text = (REPO_ROOT / "apps/api/openapi.json").read_text(encoding="utf-8")
    assert "localhost:8081" not in text
    flow = _contract()["components"]["securitySchemes"]["OAuth2"]["flows"]["authorizationCode"]
    assert flow["authorizationUrl"].startswith("https://keycloak.example.com/")


def test_servers_keep_the_proxy_path_first_and_offer_a_host_variable():
    """Swagger UI takes the first server, and "Try it out" needs the /api prefix."""
    servers = _contract()["servers"]
    assert servers[0]["url"] == "/api"
    assert servers[1]["url"] == "https://{host}/api"
    assert servers[1]["variables"]["host"]["default"]


def test_introduction_explains_authentication_and_conventions():
    description = _contract()["info"]["description"]
    for heading in (
        "## Base URL",
        "## How to authenticate",
        "## Organizations",
        "## Lists",
        "## Errors",
    ):
        assert heading in description
    for term in ("hgm_pat_", "X-Org-Id", "per_page", "sort_dir", "deleted_only"):
        assert term in description


def test_an_extension_tag_is_declared_and_listed_under_extensions():
    """ReDoc shows no tag missing from x-tagGroups, so an unknown tag gets a group."""
    schema: dict[str, Any] = {
        "tags": copy.deepcopy(OPENAPI_TAGS),
        "paths": {
            "/flows": {"get": {"tags": ["flows"]}},
            "/registry/images": {"get": {"tags": ["registry"]}},
            "/internal/x": {"post": {"tags": ["flows"], "security": [{"ServiceToken": []}]}},
        },
    }

    result = apply_presentation(schema, ticket_stream_paths=set())

    groups = {group["name"]: group["tags"] for group in result["x-tagGroups"]}
    assert groups["Extensions"] == ["registry"]
    assert list(groups)[-2:] == ["Extensions", "Internal"]
    assert {"name": "registry"} in result["tags"]
    assert result["paths"]["/internal/x"]["post"]["x-internal"] is True
    assert "x-internal" not in result["paths"]["/registry/images"]["get"]
    assert public_openapi(result)["paths"].keys() == {"/flows", "/registry/images"}


async def test_the_api_serves_the_public_contract_and_redoc_reads_it(api_client):
    response = await api_client.get("/openapi.public.json")
    assert response.status_code == 200
    public = response.json()
    assert "/flows" in public["paths"]
    assert not [path for path in public["paths"] if path.startswith("/internal")]
    assert "/auth/bff/ticket" not in public["paths"]

    full = (await api_client.get("/openapi.json")).json()
    assert "/internal/runs/{run_id}" in full["paths"], "Swagger UI keeps the complete contract"

    redoc = await api_client.get("/redoc")
    assert "/api/openapi.public.json" in redoc.text
    swagger = await api_client.get("/docs")
    assert "/api/openapi.json" in swagger.text


def test_an_extension_tag_that_is_already_declared_is_still_grouped():
    schema: dict[str, Any] = {
        "tags": [*copy.deepcopy(OPENAPI_TAGS), {"name": "registry", "description": "Images."}],
        "paths": {"/registry/images": {"get": {"tags": ["registry"]}}},
    }

    result = apply_presentation(schema, ticket_stream_paths=set())

    groups = {group["name"]: group["tags"] for group in result["x-tagGroups"]}
    assert groups["Extensions"] == ["registry"]
    assert [tag for tag in result["tags"] if tag["name"] == "registry"] == [
        {"name": "registry", "description": "Images."}
    ]
