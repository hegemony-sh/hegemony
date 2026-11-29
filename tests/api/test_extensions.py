# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Extensions in the API: merged permissions and audit decisions, the 404 gate, the switch.

A fake ``demo`` extension is installed through the registry's entry-point
seam. The platform's own registries are module-level and built at import,
so the tests that need the extension's permissions rebuild them with the
fake installed and patch them in for the test.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import APIRouter, Depends, FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api import audit_coverage
from apps.api.auth import permissions
from apps.api.db import get_db
from apps.api.models import AuditLog, PersonalAccessToken, PlatformExtension
from apps.api.services import api_tokens as pat_svc, extensions as extension_service
from packages.core import get_settings
from packages.core.enums import AuditResourceType
from packages.core.extensions import (
    Extension,
    ExtensionContext,
    ExtensionMenuItem,
    ExtensionPage,
    ExtensionRegistry,
    PageAction,
    PageColumn,
    PageInput,
    PageLink,
    get_extension,
    installed_extensions,
    refused_extensions,
    registry as registry_module,
    reset_extensions_for_tests,
)

DEMO_ACTIONS = {
    "demo:view": {"policy": "viewer", "description": "See the demo items."},
    "demo:manage": {"policy": "admin", "description": "Add demo items."},
}
DEMO_ROUTES = {"demo:view": ["GET /demo/items"], "demo:manage": ["POST /demo/items"]}
DEMO_AUDIT = {"exempt": [{"route": "POST /demo/items", "reason": "the demo changes nothing"}]}


class Hooks:
    """Records the hooks a demo extension ran; ``fail`` names one that raises."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail: str | None = None

    def hook(self, name: str):
        async def run(context: ExtensionContext) -> None:
            assert context.logger.name == f"hegemony.extensions.{context.extension_id}"
            self.calls.append(name)
            if self.fail == name:
                raise RuntimeError(f"{name} broke")

        return run


def _demo_router() -> APIRouter:
    router = APIRouter(prefix="/demo")

    @router.get("/items")
    async def list_items() -> dict[str, list[int]]:
        return {"items": [1, 2]}

    @router.post("/items")
    async def add_item() -> dict[str, bool]:
        return {"ok": True}

    return router


def demo_extension(hooks: Hooks | None = None, **overrides: Any) -> Extension:
    hooks = hooks or Hooks()
    fields: dict[str, Any] = {
        "id": "demo",
        "name": "Demo",
        "description": "A demo extension.",
        "routers": lambda: [_demo_router()],
        "actions": DEMO_ACTIONS,
        "routes": DEMO_ROUTES,
        "audit_coverage": DEMO_AUDIT,
        "on_enable": hooks.hook("on_enable"),
        "on_disable": hooks.hook("on_disable"),
        "startup": hooks.hook("startup"),
        "shutdown": hooks.hook("shutdown"),
    }
    fields.update(overrides)
    return Extension(**fields)


@dataclass
class _EntryPoint:
    name: str
    extension: Extension
    dist: Any = None

    def load(self):
        def register(registry: ExtensionRegistry) -> None:
            registry.register_extension(self.extension)

        return register


@pytest.fixture
def install(monkeypatch) -> Iterator[Any]:
    """Install fake extensions; returns ``install(*extensions)``."""
    points: list[Any] = []
    monkeypatch.setattr(registry_module, "_entry_points", lambda: points)
    reset_extensions_for_tests()
    extension_service.reset_started_for_tests()

    def _install(*extensions: Extension) -> None:
        points.extend(_EntryPoint(extension.id, extension) for extension in extensions)
        reset_extensions_for_tests()

    yield _install
    reset_extensions_for_tests()
    extension_service.reset_started_for_tests()
    audit_coverage._registry.cache_clear()


# ---------------------------------------------------------------------------
# Merging permissions and audit decisions
# ---------------------------------------------------------------------------


def _core_configs() -> tuple[dict[str, Any], dict[str, Any]]:
    import yaml

    with open(permissions._ACTIONS_YAML) as f:
        actions = yaml.safe_load(f)
    with open(permissions._ROUTES_YAML) as f:
        routes = yaml.safe_load(f)
    return actions, routes


def test_an_extensions_permissions_join_the_platforms(install) -> None:
    install(demo_extension())
    actions, rules = permissions._load_registries()
    assert actions["demo:view"].policy_name == "viewer"
    paths = {(rule.path_pattern, rule.action) for rule in rules}
    assert ("/demo/items", "demo:view") in paths
    assert ("/demo/items", "demo:manage") in paths
    assert refused_extensions() == []


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        (
            {"actions": {**DEMO_ACTIONS, "plugin:view": DEMO_ACTIONS["demo:view"]}},
            "plugin:view are already declared",
        ),
        (
            {"routes": {**DEMO_ROUTES, "plugin:view": ["GET /demo/other"]}},
            "routes use action(s) it does not declare: plugin:view",
        ),
        (
            {"routes": {**DEMO_ROUTES, "demo:view": ["GET /settings/plugins"]}},
            "its route GET /settings/plugins overlaps the declared route /settings/plugins",
        ),
        # A literal path under a platform wildcard would win the permission
        # lookup while the platform's handler serves the request.
        (
            {
                "routes": {
                    **DEMO_ROUTES,
                    "demo:manage": ["POST /demo/items", "DELETE /api-tokens/x"],
                }
            },
            "its route DELETE /api-tokens/x overlaps the declared route /api-tokens/{token_id}",
        ),
        (
            {"routes": {**DEMO_ROUTES, "demo:view": ["GET /devices/demo"]}},
            "its route GET /devices/demo can resolve under an organization-scoped prefix",
        ),
        # The template classifies as platform-scoped, /devices/demo-extension does not.
        (
            {"routes": {**DEMO_ROUTES, "demo:view": ["GET /{scope}/demo-extension/settings"]}},
            "can resolve under an organization-scoped prefix",
        ),
        # The path converter spans segments; the permission matcher does not.
        (
            {"routes": {**DEMO_ROUTES, "demo:view": ["GET /demo/files/{name:path}"]}},
            "uses the path converter :path, which the permission check cannot follow",
        ),
        (
            {"actions": {**DEMO_ACTIONS, "demo:view": {"policy": "root", "description": "x"}}},
            "do not fit",
        ),
    ],
)
def test_permissions_that_do_not_fit_refuse_the_extension(install, overrides, reason) -> None:
    install(demo_extension(**overrides), demo_extension(id="other", **_renamed("other")))
    core_actions, core_routes = _core_configs()
    merged_actions, merged_routes = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    [refused] = refused_extensions()
    assert refused.id == "demo"
    assert reason in refused.reason
    assert "demo:manage" not in merged_actions
    # The other extension still merged.
    assert "other:view" in merged_actions and "other:view" in merged_routes


def test_own_routes_overlapping_under_different_actions_are_refused(install) -> None:
    routes = {
        "demo:view": ["GET /demo/items"],
        "demo:manage": ["POST /demo/items", "GET /demo/{id}"],
    }
    install(demo_extension(routes=routes))
    core_actions, core_routes = _core_configs()
    permissions._merge_extension_permissions(core_actions, core_routes, installed_extensions())
    [refused] = refused_extensions()
    assert "its route GET /demo/{id} overlaps the declared route /demo/items" in refused.reason


def test_own_routes_overlapping_under_one_action_are_allowed(install) -> None:
    routes = {**DEMO_ROUTES, "demo:view": ["GET /demo/items", "GET /demo/{id}"]}
    install(demo_extension(routes=routes))
    core_actions, core_routes = _core_configs()
    merged_actions, _ = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    assert refused_extensions() == []
    assert "demo:view" in merged_actions


def test_an_extension_overlapping_an_earlier_one_is_refused(install) -> None:
    clash = _renamed("other") | {"routes": {"other:view": ["GET /demo/{item}"]}}
    install(demo_extension(), demo_extension(id="other", **clash))
    core_actions, core_routes = _core_configs()
    merged_actions, _ = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    [refused] = refused_extensions()
    assert refused.id == "other"
    assert "its route GET /demo/{item} overlaps the declared route /demo/items" in refused.reason
    assert "demo:view" in merged_actions and "other:view" not in merged_actions


# ---------------------------------------------------------------------------
# Organization prefixes
# ---------------------------------------------------------------------------

ORG_ROUTES = {
    "demo:view": ["GET /demo/items", "GET /demo-org/items"],
    "demo:manage": ["POST /demo/items", "DELETE /demo-org/items/{item_id}"],
}


def _org_demo(**overrides: Any) -> Extension:
    fields: dict[str, Any] = {"org_prefixes": ["/demo-org"], "routes": ORG_ROUTES, **overrides}
    return demo_extension(**fields)


def test_routes_under_an_organization_prefix_are_organization_scoped(install) -> None:
    from apps.api.auth.org_scope import classify_route

    install(_org_demo())
    core_actions, core_routes = _core_configs()
    merged_actions, merged_routes = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    assert refused_extensions() == []
    assert "DELETE /demo-org/items/{item_id}" in merged_routes["demo:manage"]
    assert classify_route("/demo-org/items") == "org"
    assert classify_route("/demo-org/items/42") == "org"
    # Its other routes stay platform-scoped, and so does a lookalike path.
    assert classify_route("/demo/items") == "platform"
    assert classify_route("/demo-organization") == "platform"


def test_an_organization_prefix_lasts_only_while_its_extension_runs(install) -> None:
    from apps.api.auth.org_scope import classify_route

    install(_org_demo())
    assert classify_route("/demo-org/items") == "org"
    refuse_extension_for_test("demo")
    assert classify_route("/demo-org/items") == "platform"


def refuse_extension_for_test(extension_id: str) -> None:
    from packages.core.extensions import refuse_extension

    refuse_extension(extension_id, "refused by the test")


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"org_prefixes": ["/devices"]}, "its organization prefix /devices overlaps /devices"),
        (
            {"org_prefixes": ["/devices/demo"]},
            "its organization prefix /devices/demo overlaps /devices",
        ),
        (
            {"org_prefixes": ["/inventory"]},
            "its organization prefix /inventory overlaps /inventory/objects",
        ),
        (
            {"org_prefixes": ["/settings/demo"]},
            "its organization prefix /settings/demo overlaps /settings",
        ),
        ({"org_prefixes": ["/internal"]}, "overlaps /internal"),
        # A platform route already there would turn organization-scoped.
        (
            {"org_prefixes": ["/workers"]},
            "its organization prefix /workers covers the declared route /workers",
        ),
        # Worker callbacks and public hooks cannot resolve an organization.
        (
            {
                "actions": {
                    **DEMO_ACTIONS,
                    "demo:hook": {"policy": "public", "description": "A webhook."},
                },
                "routes": {**ORG_ROUTES, "demo:hook": ["POST /demo-org/hook"]},
            },
            "its route POST /demo-org/hook is under its organization prefix but its action "
            "demo:hook is public",
        ),
    ],
)
def test_organization_prefixes_that_do_not_fit_refuse_the_extension(
    install, overrides, reason
) -> None:
    install(_org_demo(**overrides), demo_extension(id="other", **_renamed("other")))
    core_actions, core_routes = _core_configs()
    merged_actions, _ = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    [refused] = refused_extensions()
    assert refused.id == "demo"
    assert reason in refused.reason
    assert "demo:view" not in merged_actions and "other:view" in merged_actions


def test_a_later_extension_may_not_reach_into_an_earlier_ones_prefix(install) -> None:
    under = _renamed("other") | {"routes": {"other:view": ["GET /demo-org/other"]}}
    covering = _renamed("zeta") | {"org_prefixes": ["/demo"]}
    install(_org_demo(), demo_extension(id="other", **under), demo_extension(id="zeta", **covering))
    core_actions, core_routes = _core_configs()
    merged_actions, _ = permissions._merge_extension_permissions(
        core_actions, core_routes, installed_extensions()
    )
    reasons = {refused.id: refused.reason for refused in refused_extensions()}
    assert (
        "its route GET /demo-org/other can resolve under an organization-scoped prefix"
        in (reasons["other"])
    )
    assert "its organization prefix /demo covers the declared route /demo/items" in reasons["zeta"]
    assert "demo:view" in merged_actions


def test_routes_under_an_organization_prefix_are_mounted(install) -> None:
    def routers() -> list[APIRouter]:
        router = APIRouter(prefix="/demo-org")

        @router.get("/items")
        async def list_items() -> dict[str, list[int]]:
            return {"items": []}

        @router.delete("/items/{item_id}")
        async def delete_item(item_id: int) -> dict[str, int]:
            return {"deleted": item_id}

        return [_demo_router(), router]

    audit = {
        "exempt": [
            {"route": "POST /demo/items", "reason": "the demo changes nothing"},
            {"route": "DELETE /demo-org/items/{item_id}", "reason": "the demo changes nothing"},
        ]
    }
    install(_org_demo(routers=routers, audit_coverage=audit))
    with _registries_with_installed():
        app = FastAPI()
        assert extension_service.mount_extensions(app) == ["demo"]
    assert refused_extensions() == []


def test_a_mounted_route_outside_its_prefixes_must_not_reach_one(install) -> None:
    def stray() -> list[APIRouter]:
        router = APIRouter()

        @router.get("/devices/demo")
        async def stray_route() -> dict[str, str]:
            return {}

        return [_demo_router(), router]

    reason = _mount_refusal(install, _org_demo(routers=stray))
    assert "has no permission action of its own" in reason or "organization-scoped" in reason


@pytest.mark.parametrize(
    ("a", "b", "overlap"),
    [
        ("/demo/items", "/demo/items", True),
        ("/demo/items", "/demo/{item}", True),
        ("/demo/{a}", "/demo/{b}", True),
        ("/demo/items", "/demo/items/{id}", False),
        ("/demo/items", "/other/items", False),
        ("/demo/{id}.json", "/demo/x.json", True),
        ("/demo/{id}.json", "/demo/x.yaml", False),
    ],
)
def test_pattern_overlap(a: str, b: str, overlap: bool) -> None:
    assert permissions._patterns_overlap(a, b) is overlap
    assert permissions._patterns_overlap(b, a) is overlap


@pytest.mark.parametrize(
    ("path", "org_scoped"),
    [
        ("/demo/items", False),
        ("/demo/{item}", False),
        ("/devices", True),
        ("/devices/demo", True),
        ("/{scope}", True),
        ("/{scope}/demo-extension/settings", True),
        ("/inventory/{kind}", True),
        ("/inventory/{kind}/demo", True),
        ("/inventory/providers", False),
    ],
)
def test_may_be_org_scoped(path: str, org_scoped: bool) -> None:
    assert permissions.may_be_org_scoped(path) is org_scoped


@pytest.mark.parametrize(
    ("path", "converter"),
    [
        ("/demo/{id}", None),
        ("/demo/{id:int}", None),
        ("/demo/{id:uuid}/{n:float}", None),
        ("/demo/{name:path}", "path"),
        ("/demo/{name:custom}", "custom"),
    ],
)
def test_unsupported_converter(path: str, converter: str | None) -> None:
    assert permissions.unsupported_converter(path) == converter


def _renamed(prefix: str) -> dict[str, Any]:
    return {
        "name": prefix.title(),
        "routers": None,
        "actions": {f"{prefix}:view": DEMO_ACTIONS["demo:view"]},
        "routes": {f"{prefix}:view": [f"GET /{prefix}/items"]},
        "audit_coverage": {},
    }


def test_audit_decisions_join_the_platforms(install) -> None:
    install(demo_extension())
    own = {policy.key: policy for policy in audit_coverage.load_audit_coverage()}
    merged = audit_coverage._merge_extension_policies(own, installed_extensions())
    assert merged[audit_coverage.normalize_route("POST", "/demo/items")].status == "exempt"
    assert refused_extensions() == []


@pytest.mark.parametrize(
    ("audit", "reason"),
    [
        ({"exempt": [{"route": "POST /demo/items"}]}, "do not parse"),
        ({"audited": [{"route": "POST /demo/items"}]}, "do not parse"),
        (
            {"exempt": [{"route": "PUT /settings/extensions/{x}", "reason": "mine"}]},
            "already classified",
        ),
    ],
)
def test_audit_decisions_that_do_not_fit_refuse_the_extension(install, audit, reason) -> None:
    install(demo_extension(audit_coverage=audit))
    own = {policy.key: policy for policy in audit_coverage.load_audit_coverage()}
    merged = audit_coverage._merge_extension_policies(own, installed_extensions())
    assert merged == own
    [refused] = refused_extensions()
    assert reason in refused.reason


# ---------------------------------------------------------------------------
# Mounting and the 404 gate
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _client(app: FastAPI, db_session) -> AsyncIterator[httpx.AsyncClient]:
    async def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@contextmanager
def _registries_with_installed() -> Iterator[None]:
    """The RBAC and audit registries rebuilt with the installed fakes merged in."""
    with pytest.MonkeyPatch.context() as mp:
        actions, rules = permissions._load_registries()
        mp.setattr(permissions, "ACTION_PERMISSIONS", actions)
        mp.setattr(permissions, "ROUTE_PERMISSIONS", permissions._sort_permissions(rules))
        audit_coverage._registry.cache_clear()
        yield


@pytest.mark.asyncio
async def test_routes_answer_only_while_enabled(install, db_session) -> None:
    install(demo_extension())
    with _registries_with_installed():
        app = FastAPI()
        assert extension_service.mount_extensions(app) == ["demo"]

        async with _client(app, db_session) as client:
            response = await client.get("/demo/items")
            assert response.status_code == 404
            assert response.json()["detail"] == "The Demo extension is not enabled"

            db_session.add(PlatformExtension(id="demo", enabled=True))
            await db_session.commit()
            assert (await client.get("/demo/items")).json() == {"items": [1, 2]}
            assert (await client.post("/demo/items")).status_code == 200

            row = await db_session.get(PlatformExtension, "demo")
            row.enabled = False
            await db_session.commit()
            assert (await client.get("/demo/items")).status_code == 404


@pytest.mark.asyncio
async def test_the_gate_ends_its_read_before_the_handler_runs(install, db_session) -> None:
    def routers() -> list[APIRouter]:
        router = APIRouter(prefix="/demo")

        @router.get("/items")
        async def list_items(db: AsyncSession = Depends(get_db)) -> dict[str, bool]:
            return {"in_transaction": db.in_transaction()}

        return [router]

    install(demo_extension(routers=routers))
    db_session.add(PlatformExtension(id="demo", enabled=True))
    await db_session.commit()
    with _registries_with_installed():
        app = FastAPI()
        assert extension_service.mount_extensions(app) == ["demo"]

        async with _client(app, db_session) as client:
            # The gate read the switch in this session and ended that read.
            assert (await client.get("/demo/items")).json() == {"in_transaction": False}


def _mount_refusal(install, extension: Extension) -> str:
    install(extension)
    with _registries_with_installed():
        app = FastAPI()
        assert extension_service.mount_extensions(app) == []
        assert not any(getattr(route, "path", "").startswith("/demo") for route in app.routes)
    [refused] = refused_extensions()
    return refused.reason


def test_a_route_without_its_own_permission_is_not_mounted(install) -> None:
    elsewhere = demo_extension(
        routes={"demo:view": ["GET /demo/items"], "demo:manage": ["POST /demo/other"]},
        audit_coverage={"exempt": [{"route": "POST /demo/other", "reason": "x"}]},
    )
    reason = _mount_refusal(install, elsewhere)
    assert reason == "its route POST /demo/items has no permission action of its own"


def test_a_mutating_route_without_an_audit_decision_is_not_mounted(install) -> None:
    reason = _mount_refusal(install, demo_extension(audit_coverage={}))
    assert reason == "its route POST /demo/items has no audit decision"


def test_a_failing_routers_call_refuses_the_extension(install) -> None:
    def broken() -> list[Any]:
        raise ImportError("no module named demo_routes")

    reason = _mount_refusal(install, demo_extension(routers=broken))
    assert reason == "its routers() failed: ImportError: no module named demo_routes"


def test_a_routers_result_that_is_not_a_router_refuses_the_extension(install) -> None:
    reason = _mount_refusal(install, demo_extension(routers=lambda: [object()]))
    assert reason == "its routers() returned object, not an APIRouter"


def test_a_mounted_path_converter_spanning_segments_is_refused(install) -> None:
    def spanning() -> list[APIRouter]:
        router = APIRouter(prefix="/demo")

        @router.get("/items")
        async def list_items() -> dict[str, str]:
            return {}

        @router.post("/items")
        async def add_item() -> dict[str, str]:
            return {}

        # Declared below as GET /demo/files/{name}; mounted with :path.
        @router.get("/files/{name:path}")
        async def read_file(name: str) -> dict[str, str]:
            return {"name": name}

        return [router]

    routes = {**DEMO_ROUTES, "demo:view": ["GET /demo/items", "GET /demo/files/{name}"]}
    reason = _mount_refusal(install, demo_extension(routers=spanning, routes=routes))
    assert reason == (
        "its route /demo/files/{name:path} uses a path converter the permission check cannot follow"
    )


def test_a_router_with_its_own_lifespan_is_refused(install) -> None:
    started: list[str] = []

    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        started.append("lifespan")
        yield

    def with_lifespan() -> list[APIRouter]:
        router = _demo_router()
        wrapper = APIRouter(lifespan=lifespan)
        wrapper.include_router(router)
        return [wrapper]

    reason = _mount_refusal(install, demo_extension(routers=with_lifespan))
    assert reason.startswith("a router of it has its own lifespan")
    assert started == []


def test_a_router_composed_of_plain_routers_is_mounted(install, db_session) -> None:
    def composed() -> list[APIRouter]:
        parent = APIRouter()
        parent.include_router(_demo_router())
        return [parent]

    install(demo_extension(routers=composed))
    with _registries_with_installed():
        app = FastAPI()
        assert extension_service.mount_extensions(app) == ["demo"]
    assert refused_extensions() == []


def test_a_nested_router_with_its_own_lifespan_is_refused(install) -> None:
    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        yield

    def nested() -> list[APIRouter]:
        child = APIRouter(lifespan=lifespan)
        child.include_router(_demo_router())
        parent = APIRouter()
        parent.include_router(child)
        return [parent]

    reason = _mount_refusal(install, demo_extension(routers=nested))
    assert reason.startswith("a router of it has its own lifespan")


def test_lifespan_is_empty() -> None:
    @asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        yield

    default = type(APIRouter().lifespan_context)
    composed = APIRouter()
    composed.include_router(APIRouter())
    composed.include_router(APIRouter())
    with_child_lifespan = APIRouter()
    with_child_lifespan.include_router(APIRouter(lifespan=lifespan))

    assert extension_service._lifespan_is_empty(APIRouter().lifespan_context, default)
    assert extension_service._lifespan_is_empty(composed.lifespan_context, default)
    assert not extension_service._lifespan_is_empty(
        APIRouter(lifespan=lifespan).lifespan_context, default
    )
    assert not extension_service._lifespan_is_empty(with_child_lifespan.lifespan_context, default)


def test_a_route_under_a_platform_rule_is_not_mounted(install) -> None:
    def shadowing() -> list[APIRouter]:
        router = APIRouter()

        @router.get("/settings/plugins")
        async def plugins() -> dict[str, str]:
            return {}

        return [router]

    reason = _mount_refusal(install, demo_extension(routers=shadowing))
    assert reason == "its route GET /settings/plugins has no permission action of its own"


# ---------------------------------------------------------------------------
# The switch, through the platform's own routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enabling_and_disabling_runs_hooks_and_is_audited(
    install, api_client, db_session
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))

    listed = (await api_client.get("/settings/extensions")).json()["items"]
    assert [(item["id"], item["state"], item["enabled"]) for item in listed] == [
        ("demo", "disabled", False)
    ]
    assert (await api_client.get("/extensions")).json() == {"items": []}

    response = await api_client.put("/settings/extensions/demo", json={"enabled": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["enabled"], body["name"]) == ("enabled", True, "Demo")
    assert body["updated_at"] is not None
    assert hooks.calls == ["on_enable", "startup"]
    assert extension_service.started_extension_ids() == {"demo"}
    assert (await api_client.get("/extensions")).json()["items"] == [
        {
            "id": "demo",
            "name": "Demo",
            "description": "A demo extension.",
            "version": None,
            "pages": [],
            "menu": [],
        }
    ]

    # The same state again changes nothing and runs nothing.
    again = await api_client.put("/settings/extensions/demo", json={"enabled": True})
    assert again.status_code == 200 and again.json()["enabled"] is True
    assert hooks.calls == ["on_enable", "startup"]
    assert (
        len(
            (
                await db_session.execute(
                    select(AuditLog).where(
                        AuditLog.resource_type == AuditResourceType.PLATFORM_EXTENSION
                    )
                )
            )
            .scalars()
            .all()
        )
        == 1
    )

    response = await api_client.put("/settings/extensions/demo", json={"enabled": False})
    assert response.status_code == 200 and response.json()["state"] == "disabled"
    assert hooks.calls == ["on_enable", "startup", "on_disable", "shutdown"]
    assert extension_service.started_extension_ids() == set()

    entries = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.resource_type == AuditResourceType.PLATFORM_EXTENSION)
                .order_by(AuditLog.ts)
            )
        )
        .scalars()
        .all()
    )
    assert [(entry.event_type, entry.resource_id) for entry in entries] == [
        ("entity.updated", "demo"),
        ("entity.updated", "demo"),
    ]
    assert [(e.details_json["before"], e.details_json["after"]) for e in entries] == [
        ({"enabled": False}, {"enabled": True}),
        ({"enabled": True}, {"enabled": False}),
    ]


@pytest.mark.asyncio
async def test_enabled_extensions_carry_their_pages_and_menu(
    install, api_client, db_session
) -> None:
    page = ExtensionPage(
        id="items",
        title="Items",
        kind="table",
        source="/demo/items",
        columns=(PageColumn("name", "Name"), PageColumn("size", "Size", "bytes")),
        links=(PageLink("New item", "new-item"),),
    )
    form = ExtensionPage(
        id="new-item",
        title="New item",
        kind="form",
        inputs=(PageInput("name", "Name", required=True),),
        submit=PageAction("Create", "POST", "/demo/items", next_page="items"),
    )
    install(
        demo_extension(
            pages=(page, form), menu=(ExtensionMenuItem("Items", "items", "artifacts", "box"),)
        )
    )
    db_session.add(PlatformExtension(id="demo", enabled=True))
    await db_session.commit()

    [item] = (await api_client.get("/extensions")).json()["items"]
    assert item["menu"] == [
        {"label": "Items", "page": "items", "group": "artifacts", "icon": "box"}
    ]
    table, created = item["pages"]
    assert (
        table["id"],
        table["kind"],
        table["source"],
        table["items_key"],
        table["item_key"],
    ) == ("items", "table", "/demo/items", "items", "")
    assert table["columns"] == [
        {"key": "name", "label": "Name", "format": "text"},
        {"key": "size", "label": "Size", "format": "bytes"},
    ]
    assert table["links"] == [{"label": "New item", "page": "new-item", "params": {}, "when": []}]
    assert table["row_link"] is None and table["submit"] is None
    assert table["refresh_seconds"] == 0
    assert created["submit"] == {
        "label": "Create",
        "method": "POST",
        "path": "/demo/items",
        "query": {},
        "confirm": "",
        "destructive": False,
        "next_page": "items",
        "when": [],
        "download": False,
    }
    assert created["inputs"] == [
        {
            "key": "name",
            "label": "Name",
            "type": "text",
            "required": True,
            "options": [],
            "help": "",
            "accept": "",
        }
    ]


@pytest.mark.asyncio
async def test_a_failing_enable_hook_keeps_the_extension_disabled(
    install, api_client, db_session
) -> None:
    hooks = Hooks()
    hooks.fail = "on_enable"
    install(demo_extension(hooks))

    response = await api_client.put("/settings/extensions/demo", json={"enabled": True})
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "The Demo extension's on_enable hook failed: RuntimeError: on_enable broke"
    )
    assert await db_session.get(PlatformExtension, "demo") is None
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_a_failing_startup_leaves_the_extension_enabled(install, api_client) -> None:
    hooks = Hooks()
    hooks.fail = "startup"
    install(demo_extension(hooks))

    response = await api_client.put("/settings/extensions/demo", json={"enabled": True})
    assert response.status_code == 200 and response.json()["enabled"] is True
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_unknown_and_refused_extensions_cannot_be_switched(install, api_client) -> None:
    install(demo_extension(id="old", contract=0, **_renamed("old")))
    unknown = await api_client.put("/settings/extensions/nope", json={"enabled": True})
    assert unknown.status_code == 404
    refused = await api_client.put("/settings/extensions/old", json={"enabled": True})
    assert refused.status_code == 409
    assert "written for extension contract 0" in refused.json()["detail"]

    listed = (await api_client.get("/settings/extensions")).json()["items"]
    assert [(item["id"], item["state"]) for item in listed] == [("old", "refused")]
    assert "contract 0" in listed[0]["reason"]


@pytest.mark.asyncio
async def test_the_body_takes_only_enabled(install, api_client) -> None:
    install(demo_extension())
    response = await api_client.put(
        "/settings/extensions/demo", json={"enabled": True, "force": True}
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Who may switch
# ---------------------------------------------------------------------------


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Org-Id": "default"}


@pytest.mark.asyncio
async def test_only_a_platform_admin_switches_and_everyone_signed_in_lists(
    install, api_client, db_session, default_org, monkeypatch
) -> None:
    install(demo_extension())
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    org_admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    platform_admin = await _pat(db_session, scopes=["admin"], org_id=None)

    assert (await api_client.get("/extensions")).status_code == 401
    assert (await api_client.get("/extensions", headers=_as(viewer))).status_code == 200
    assert (await api_client.get("/settings/extensions", headers=_as(viewer))).status_code == 403

    body = {"enabled": True}
    denied = await api_client.put("/settings/extensions/demo", json=body, headers=_as(org_admin))
    assert denied.status_code == 403
    allowed = await api_client.put(
        "/settings/extensions/demo", json=body, headers=_as(platform_admin)
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["updated_by"] == "bot"


# ---------------------------------------------------------------------------
# Process lifecycle
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory(db_session, monkeypatch):
    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr(extension_service, "async_session_factory", _factory)
    return _factory


@pytest.mark.asyncio
async def test_startup_and_shutdown_run_for_enabled_extensions(
    install, db_session, session_factory
) -> None:
    demo_hooks, other_hooks = Hooks(), Hooks()
    install(
        demo_extension(demo_hooks),
        demo_extension(
            other_hooks,
            id="other",
            **{**_renamed("other"), "startup": other_hooks.hook("startup")},
        ),
    )
    db_session.add(PlatformExtension(id="demo", enabled=True))
    db_session.add(PlatformExtension(id="other", enabled=False))
    await db_session.commit()

    await extension_service.start_extensions(get_settings())
    assert demo_hooks.calls == ["startup"] and other_hooks.calls == []
    assert extension_service.started_extension_ids() == {"demo"}

    await extension_service.stop_extensions(get_settings())
    assert demo_hooks.calls == ["startup", "shutdown"]
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_the_first_enable_creates_the_switch_row_and_a_plain_disable_does_not(
    install, db_session
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    installed = get_extension("demo")
    assert installed is not None
    settings = get_settings()

    # Disabling an extension that was never switched changes nothing; the
    # caller's rollback drops the row the lock needed.
    assert (
        await extension_service.set_enabled(
            db_session, installed, False, updated_by="a", settings=settings
        )
        is None
    )
    await db_session.rollback()
    assert await db_session.get(PlatformExtension, "demo") is None

    switched = await extension_service.set_enabled(
        db_session, installed, True, updated_by="a", settings=settings
    )
    assert switched is not None
    previous, row = switched
    assert previous.enabled is False and previous.updated_by is None
    assert (row.enabled, row.updated_by) == (True, "a")
    assert hooks.calls == ["on_enable"]


@pytest.mark.asyncio
async def test_a_disable_during_startup_ends_stopped(install, db_session) -> None:
    hooks = Hooks()
    release = asyncio.Event()

    async def slow_startup(context: ExtensionContext) -> None:
        hooks.calls.append("startup")
        await release.wait()

    install(demo_extension(hooks, startup=slow_startup))
    installed = get_extension("demo")
    assert installed is not None
    settings = get_settings()

    await extension_service.set_enabled(
        db_session, installed, True, updated_by="a", settings=settings
    )
    await db_session.commit()
    enabling = asyncio.create_task(
        extension_service.apply_in_process(installed, db_session, settings)
    )
    while "startup" not in hooks.calls:
        await asyncio.sleep(0)

    # The disable commits while the enable's startup still runs.
    await extension_service.set_enabled(
        db_session, installed, False, updated_by="b", settings=settings
    )
    await db_session.commit()
    disabling = asyncio.create_task(
        extension_service.apply_in_process(installed, db_session, settings)
    )
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(enabling, disabling)

    assert hooks.calls == ["on_enable", "startup", "on_disable", "shutdown"]
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_an_unreadable_switch_table_starts_nothing(install, monkeypatch) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))

    def _broken() -> Any:
        raise RuntimeError("relation platform_extensions does not exist")

    monkeypatch.setattr(extension_service, "async_session_factory", _broken)
    await extension_service.start_extensions(get_settings())
    assert hooks.calls == []


@pytest.mark.asyncio
async def test_a_failing_startup_at_process_start_does_not_stop_the_others(
    install, db_session, session_factory
) -> None:
    demo_hooks, other_hooks = Hooks(), Hooks()
    demo_hooks.fail = "startup"
    install(
        demo_extension(demo_hooks),
        demo_extension(
            other_hooks,
            id="other",
            **{**_renamed("other"), "startup": other_hooks.hook("startup")},
        ),
    )
    db_session.add_all(
        [PlatformExtension(id="demo", enabled=True), PlatformExtension(id="other", enabled=True)]
    )
    await db_session.commit()

    await extension_service.start_extensions(get_settings())
    assert other_hooks.calls == ["startup"]
    assert extension_service.started_extension_ids() == {"other"}
    assert get_extension("demo") is not None


def _enabling(value: str) -> Any:
    return get_settings().model_copy(update={"extensions_enable": value})


def test_the_enable_setting_names_extensions_in_order_without_repeats() -> None:
    assert extension_service.listed_extension_ids(" demo, ,other,demo ") == ["demo", "other"]
    assert extension_service.listed_extension_ids("") == []


@pytest.mark.asyncio
async def test_the_enable_setting_switches_on_a_never_switched_extension(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    settings = _enabling("demo")

    await extension_service.enable_listed_extensions(settings)
    await extension_service.start_extensions(settings)

    # The Settings switch's way: the enable checks, then this process's startup.
    assert hooks.calls == ["on_enable", "startup"]
    row = await db_session.get(PlatformExtension, "demo")
    assert row is not None
    assert (row.enabled, row.updated_by) == (True, "HEGEMONY_EXTENSIONS_ENABLE")
    entry = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.resource_type == AuditResourceType.PLATFORM_EXTENSION)
        )
    ).scalar_one()
    assert (entry.resource_id, entry.actor_username) == ("demo", "system:extensions-enable")
    assert (entry.actor_auth_method, entry.org_id) == ("system", None)
    assert entry.details_json["before"] == {"enabled": False}
    assert entry.details_json["after"] == {"enabled": True}
    assert entry.details_json["setting"] == "HEGEMONY_EXTENSIONS_ENABLE"

    # The next start finds it switched and leaves it alone.
    await extension_service.enable_listed_extensions(settings)
    assert hooks.calls == ["on_enable", "startup"]


@pytest.mark.asyncio
async def test_the_enable_setting_leaves_an_extension_an_admin_switched_off(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    db_session.add(PlatformExtension(id="demo", enabled=False, updated_by="admin"))
    await db_session.commit()

    await extension_service.enable_listed_extensions(_enabling("demo"))

    assert hooks.calls == []
    row = await db_session.get(PlatformExtension, "demo")
    assert row is not None
    assert (row.enabled, row.updated_by) == (False, "admin")


@pytest.mark.asyncio
async def test_the_enable_setting_keeps_a_switch_made_while_it_starts(
    install, db_engine, monkeypatch
) -> None:
    """Another replica switches it on and an admin off, after this start found no row."""
    hooks = Hooks()
    install(demo_extension(hooks))
    installed = get_extension("demo")
    assert installed is not None
    sessions = async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(extension_service, "async_session_factory", sessions)
    claiming, resume = asyncio.Event(), asyncio.Event()
    ensure_row = extension_service._ensure_row

    async def _paused_first(db: AsyncSession, extension_id: str) -> bool:
        if not claiming.is_set():
            claiming.set()
            await resume.wait()
        return await ensure_row(db, extension_id)

    monkeypatch.setattr(extension_service, "_ensure_row", _paused_first)
    start = asyncio.create_task(extension_service.enable_listed_extensions(_enabling("demo")))
    await asyncio.wait_for(claiming.wait(), 5)
    for enabled in (True, False):
        async with sessions() as db:
            switched = await extension_service.set_enabled(
                db, installed, enabled, updated_by="admin", settings=None
            )
            assert switched is not None
            await db.commit()
    resume.set()
    await asyncio.wait_for(start, 5)

    assert hooks.calls == ["on_enable", "on_disable"]
    async with sessions() as db:
        row = await db.get(PlatformExtension, "demo")
    assert row is not None
    assert (row.enabled, row.updated_by) == (False, "admin")


@pytest.mark.asyncio
async def test_a_failing_enable_check_leaves_it_off_until_the_next_start(
    install, db_session, session_factory, caplog
) -> None:
    hooks = Hooks()
    hooks.fail = "on_enable"
    install(demo_extension(hooks))
    settings = _enabling("demo")

    await extension_service.enable_listed_extensions(settings)
    assert hooks.calls == ["on_enable"]
    # No switch row is left, so the extension still counts as never switched.
    assert await db_session.get(PlatformExtension, "demo") is None
    assert "extension demo stays off: The Demo extension's on_enable hook failed" in caplog.text

    hooks.fail = None
    await extension_service.enable_listed_extensions(settings)
    row = await db_session.get(PlatformExtension, "demo")
    assert row is not None and row.enabled


@pytest.mark.asyncio
async def test_the_enable_setting_logs_unknown_and_refused_extensions(
    install, db_session, session_factory, caplog
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks), demo_extension(id="old", contract=0, **_renamed("old")))

    await extension_service.enable_listed_extensions(_enabling("nope,old,demo"))

    assert "names nope, which is not an installed extension" in caplog.text
    assert "names the extension old, which is refused" in caplog.text
    # The others still go on.
    assert hooks.calls == ["on_enable"]
    assert await db_session.get(PlatformExtension, "old") is None


@pytest.mark.asyncio
async def test_the_enable_setting_never_stops_the_start(install, monkeypatch, caplog) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))

    def _broken() -> Any:
        raise RuntimeError("relation platform_extensions does not exist")

    monkeypatch.setattr(extension_service, "async_session_factory", _broken)
    await extension_service.enable_listed_extensions(_enabling("demo"))
    assert hooks.calls == []
    assert "could not switch on extension demo" in caplog.text


async def _switch_elsewhere(db_session, enabled: bool, **fields: Any) -> None:
    """Another replica's switch: the row changes, this process ran no hook for it."""
    row = await db_session.get(PlatformExtension, "demo")
    if row is None:
        db_session.add(PlatformExtension(id="demo", enabled=enabled, **fields))
    else:
        row.enabled = enabled
        for name, value in fields.items():
            setattr(row, name, value)
    await db_session.commit()


@pytest.mark.asyncio
async def test_a_switch_made_in_another_replica_is_followed(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    settings = get_settings()
    await extension_service.start_extensions(settings)
    assert hooks.calls == []

    await _switch_elsewhere(db_session, True)
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup"]
    assert extension_service.started_extension_ids() == {"demo"}
    # Nothing changed since: nothing runs.
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup"]

    await _switch_elsewhere(db_session, False)
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup", "shutdown"]
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_a_failing_startup_is_tried_again_only_once_the_switch_changes(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    hooks.fail = "startup"
    install(demo_extension(hooks))
    settings = get_settings()

    await _switch_elsewhere(db_session, True)
    await extension_service.reconcile_extensions(settings)
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup"]
    assert extension_service.started_extension_ids() == set()

    await _switch_elsewhere(db_session, False)
    await extension_service.reconcile_extensions(settings)
    hooks.fail = None
    await _switch_elsewhere(db_session, True)
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup", "startup"]
    assert extension_service.started_extension_ids() == {"demo"}


@pytest.mark.asyncio
async def test_an_off_and_on_missed_in_between_restarts_the_extension(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    settings = get_settings()
    first = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    await _switch_elsewhere(db_session, True, updated_at=first)
    await extension_service.reconcile_extensions(settings)

    # Disabled and enabled again elsewhere between two passes: this process
    # stops and starts it, as if it had seen both.
    await _switch_elsewhere(db_session, True, updated_at=first + timedelta(minutes=1))
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup", "shutdown", "startup"]
    assert extension_service.started_extension_ids() == {"demo"}


@pytest.mark.asyncio
async def test_a_failing_shutdown_is_tried_again_on_the_next_pass(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    settings = get_settings()
    await _switch_elsewhere(db_session, True)
    await extension_service.reconcile_extensions(settings)

    hooks.fail = "shutdown"
    await _switch_elsewhere(db_session, False)
    await extension_service.reconcile_extensions(settings)
    # Whatever it was to stop may still run: it stays started.
    assert extension_service.started_extension_ids() == {"demo"}
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup", "shutdown", "shutdown"]

    hooks.fail = None
    await extension_service.reconcile_extensions(settings)
    await extension_service.reconcile_extensions(settings)
    assert hooks.calls == ["startup", "shutdown", "shutdown", "shutdown"]
    assert extension_service.started_extension_ids() == set()


@pytest.mark.asyncio
async def test_a_switch_this_process_applied_is_not_applied_again(
    install, api_client, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    response = await api_client.put("/settings/extensions/demo", json={"enabled": True})
    assert response.status_code == 200, response.text

    await extension_service.reconcile_extensions(get_settings())
    assert hooks.calls == ["on_enable", "startup"]


@pytest.mark.asyncio
async def test_an_unreadable_switch_table_is_read_again_on_the_next_pass(
    install, db_session, monkeypatch
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    db_session.add(PlatformExtension(id="demo", enabled=True))
    await db_session.commit()

    def _broken() -> Any:
        raise RuntimeError("could not connect to the database")

    monkeypatch.setattr(extension_service, "async_session_factory", _broken)
    await extension_service.start_extensions(get_settings())
    assert hooks.calls == []

    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr(extension_service, "async_session_factory", _factory)
    await extension_service.reconcile_extensions(get_settings())
    assert hooks.calls == ["startup"]


@pytest.mark.asyncio
async def test_the_loop_follows_switches_by_polling_without_postgresql(
    install, db_session, session_factory
) -> None:
    hooks = Hooks()
    install(demo_extension(hooks))
    await _switch_elsewhere(db_session, True)
    settings = SimpleNamespace(
        database_url="sqlite+aiosqlite:///:memory:", extension_reconcile_seconds=0.01
    )

    loop = asyncio.create_task(extension_service.reconcile_loop(settings))
    try:
        async with asyncio.timeout(5):
            while "startup" not in hooks.calls:
                await asyncio.sleep(0.01)
    finally:
        loop.cancel()
        with suppress(asyncio.CancelledError):
            await loop
    assert extension_service.started_extension_ids() == {"demo"}


@pytest.mark.asyncio
async def test_hooks_get_the_extensions_own_settings(install) -> None:
    class DemoSettings:
        def __init__(self) -> None:
            self.mode = "strict"

    seen: list[Any] = []

    async def on_enable(context: ExtensionContext) -> None:
        seen.append(context.extension_settings)

    install(demo_extension(settings=DemoSettings, on_enable=on_enable))
    installed = get_extension("demo")
    assert installed is not None
    await extension_service.run_hook(installed, "on_enable", get_settings())
    [own] = seen
    assert isinstance(own, DemoSettings) and own.mode == "strict"
    # Built once, at discovery: every hook gets the same instance.
    assert own is installed.settings
