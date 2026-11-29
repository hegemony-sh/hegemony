# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every mutating route must carry an audit decision, and audited ones must emit.

The audit analogue of ``tests/api/auth/test_auth.py::TestAllRoutesRequireAuth``:
the registry in ``apps/api/audit_coverage.yaml`` is checked in both directions
(a route without an entry fails; an entry without a route fails), the
``known_gaps`` backlog may only shrink, and every ``audited`` route must
statically reach an audit emitter. Run with ``task test:audit:coverage``.
"""

import textwrap
from collections.abc import Iterable
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute

from apps.api.audit import emit_audit_log
from apps.api.audit_coverage import (
    AUDIT_EMITTERS,
    MUTATING_METHODS,
    RouteAuditPolicy,
    get_all_route_policies,
    load_audit_coverage,
    normalize_route,
)
from tests.api.audit.audit_callgraph import reaches_emitter

# The ratchet: routes that change state and are not audited yet. Edit this
# number downward only, in the PR that closes the gap.
KNOWN_GAPS_BASELINE = 0

REGISTRY_PATH = Path("apps/api/audit_coverage.yaml")


def served_routes(app: FastAPI) -> list[tuple[str, str, object]]:
    """``(method, path, endpoint)`` for every APIRoute of ``app``, whatever its method."""
    routes: list[tuple[str, str, object]] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in sorted(route.methods or ()):
            routes.append((method, route.path, route.endpoint))
    return routes


def mutating_routes(app: FastAPI) -> list[tuple[str, str, object]]:
    """``(method, path, endpoint)`` for every mutating APIRoute of ``app``."""
    return [
        (method, path, endpoint)
        for method, path, endpoint in served_routes(app)
        if method in MUTATING_METHODS
    ]


def find_unclassified(
    routes: Iterable[tuple[str, str, object]], policies: Iterable[RouteAuditPolicy]
) -> list[str]:
    """Routes with no registry entry, as ``METHOD /path``."""
    keys = {policy.key for policy in policies}
    return sorted(
        f"{method} {path}"
        for method, path, _ in routes
        if normalize_route(method, path) not in keys
    )


def find_dead_entries(
    routes: Iterable[tuple[str, str, object]], policies: Iterable[RouteAuditPolicy]
) -> list[str]:
    """Registry entries whose route the app does not serve."""
    served = {normalize_route(method, path) for method, path, _ in routes}
    return sorted(policy.route for policy in policies if policy.key not in served)


@pytest.fixture
def api_routes(monkeypatch):
    monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
    monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
    monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

    import packages.core.settings

    monkeypatch.setattr(packages.core.settings, "_settings", None)

    from apps.api.main import app

    routes = mutating_routes(app)
    assert len(routes) > 100, "route table looks wrong - has the app layout changed?"
    return routes


@pytest.fixture
def all_api_routes(api_routes):
    """Every served route, for the gates that must also see an audited read."""
    from apps.api.main import app

    return served_routes(app)


class TestAuditCoverageRegistry:
    def test_every_mutating_route_is_classified(self, api_routes):
        missing = find_unclassified(api_routes, get_all_route_policies())
        if missing:
            listed = "\n  - ".join(missing)
            pytest.fail(
                f"Found {len(missing)} mutating route(s) without an audit decision:\n"
                f"  - {listed}\n\n"
                f"Add each to {REGISTRY_PATH}: under 'audited' once the handler calls "
                "emit_audit_log, under 'exempt' with a reason when nothing durable "
                "changes, or under 'known_gaps' naming the change that will close it. "
                "See docs/development/audit-logging.md."
            )

    def test_every_entry_matches_a_real_route(self, all_api_routes):
        dead = find_dead_entries(all_api_routes, get_all_route_policies())
        if dead:
            listed = "\n  - ".join(dead)
            pytest.fail(
                f"Found {len(dead)} registry entr(y/ies) for routes that do not exist:\n"
                f"  - {listed}\n\n"
                f"Remove them from {REGISTRY_PATH} and regenerate "
                "docs/reference/audit-events.md with 'task docs:generate'."
            )

    def test_known_gaps_only_shrink(self):
        gaps = [p for p in get_all_route_policies() if p.status == "known_gaps"]
        assert len(gaps) <= KNOWN_GAPS_BASELINE, (
            f"known_gaps grew to {len(gaps)} (baseline {KNOWN_GAPS_BASELINE}). New "
            "state-changing routes must be audited when they land; the backlog only shrinks."
        )

    def test_non_audited_entries_carry_reasons(self):
        for policy in get_all_route_policies():
            if policy.status != "audited":
                assert policy.reason, f"{policy.route} ({policy.status}) has no reason"
            else:
                assert policy.resource_type and policy.actions and policy.snapshot

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ("misc:\n  - route: POST /x\n    reason: r\n", "unknown section"),
            (
                "audited:\n  - route: POST /x\n    resource_type: site\n    actions: [create]\n",
                "snapshot",
            ),
            (
                "audited:\n  - route: POST /x\n    actions: [create]\n    snapshot: after\n",
                "resource_type",
            ),
            (
                "audited:\n  - route: POST /x\n    resource_type: site\n"
                "    actions: [create]\n    snapshot: sometimes\n",
                "snapshot must be one of",
            ),
            ("exempt:\n  - route: POST /x\n", "reason is required"),
            ("exempt:\n  - route: GET /x\n    reason: r\n", "only mutating"),
            ("known_gaps:\n  - route: GET /x\n    reason: r\n", "only mutating"),
            (
                "audited:\n  - route: OPTIONS /x\n    resource_type: site\n"
                "    actions: [create]\n    snapshot: after\n",
                "only mutating",
            ),
            (
                "exempt:\n  - route: POST /x/{a}\n    reason: r\nknown_gaps:\n"
                "  - route: POST /x/{b}\n    reason: r\n",
                "appears in both",
            ),
            (
                "audited:\n  - route: POST /x\n    resource_type: site\n    actions: [create]\n"
                "    snapshot: after\n    emitter: not a name\n",
                "dotted name",
            ),
        ],
    )
    def test_loader_rejects_malformed_registries(self, tmp_path, body, message):
        path = tmp_path / "audit_coverage.yaml"
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        with pytest.raises(ValueError, match=message):
            load_audit_coverage(path)

    def test_gate_functions_catch_negative_cases(self):
        """A throwaway app proves the checks fail on what they must fail on."""
        router = APIRouter()

        @router.post("/zz")
        async def create_zz() -> dict[str, str]:  # pragma: no cover - never called
            return {}

        app = FastAPI()
        app.include_router(router)
        routes = mutating_routes(app)
        assert find_unclassified(routes, []) == ["POST /zz"]
        dead = RouteAuditPolicy(method="POST", path="/nope/{id}", status="exempt", reason="r")
        assert find_dead_entries(routes, [dead]) == ["POST /nope/{id}"]
        ok = RouteAuditPolicy(method="POST", path="/zz", status="exempt", reason="r")
        assert find_unclassified(routes, [ok]) == []
        assert find_dead_entries(routes, [ok]) == []


# --- reachability fixtures --------------------------------------------------


async def _fixture_helper(db) -> None:
    await emit_audit_log(db, "entity.created", "create", "success")


async def _fixture_emits_directly(db) -> None:
    await emit_audit_log(db, "entity.created", "create", "success")


async def _fixture_emits_via_helper(db) -> None:
    await _fixture_helper(db)


async def _fixture_never_emits(db) -> None:
    return None


async def _fixture_defines_but_never_calls(db) -> None:
    """The emitter is inside a helper this function never calls."""

    async def _unused() -> None:  # pragma: no cover - deliberately not called
        await emit_audit_log(db, "entity.created", "create", "success")

    return None


async def _fixture_emits_inside_a_lambda_never_called(db) -> None:
    _unused = lambda: emit_audit_log(db, "entity.created", "create", "success")  # noqa: E731
    return None


async def _fixture_emits_in_an_argument(db) -> None:
    """A call nested in another call's arguments is still this function's."""
    print(await emit_audit_log(db, "entity.created", "create", "success"))


class TestEmitterReachability:
    def test_declared_emitters_are_importable_and_reach_emit_audit_log(self):
        import importlib

        for dotted in sorted(AUDIT_EMITTERS):
            module_name, _, attr = dotted.rpartition(".")
            module = importlib.import_module(module_name)
            func = getattr(module, attr, None)
            assert callable(func), f"{dotted} is not an importable function"
            if dotted == "apps.api.audit.emit_audit_log":
                continue
            assert reaches_emitter(func, {"apps.api.audit.emit_audit_log"}) is not None, (
                f"{dotted} is listed in AUDIT_EMITTERS but never calls emit_audit_log"
            )

    def test_audited_routes_reach_an_emitter(self, all_api_routes):
        by_key = {p.key: p for p in get_all_route_policies()}
        unreached = []
        for method, path, endpoint in all_api_routes:
            policy = by_key.get(normalize_route(method, path))
            if policy is None or policy.status != "audited":
                continue
            terminals = set(AUDIT_EMITTERS)
            if policy.emitter:
                terminals.add(policy.emitter)
            if reaches_emitter(endpoint, terminals) is None:
                unreached.append(f"{method} {path} -> {endpoint.__module__}.{endpoint.__name__}")
        if unreached:
            listed = "\n  - ".join(sorted(unreached))
            pytest.fail(
                f"{len(unreached)} route(s) are registered as audited but no call path "
                f"from the handler reaches an audit emitter:\n  - {listed}\n\n"
                "Call emit_audit_log from the handler (or a helper it calls), or add an "
                f"'emitter:' hint to the entry in {REGISTRY_PATH} when the call goes "
                "through something the static walk cannot follow."
            )

    def test_reachability_fixtures(self):
        terminals = {"apps.api.audit.emit_audit_log"}
        direct = reaches_emitter(_fixture_emits_directly, terminals)
        assert direct is not None and direct[-1] == "apps.api.audit.emit_audit_log"
        via = reaches_emitter(_fixture_emits_via_helper, terminals)
        assert via is not None and len(via) == 3, via
        assert reaches_emitter(_fixture_never_emits, terminals) is None

    def test_an_emitter_in_a_scope_that_is_never_entered_does_not_count(self):
        """Otherwise a route could satisfy the gate while emitting nothing."""
        terminals = {"apps.api.audit.emit_audit_log"}
        assert reaches_emitter(_fixture_defines_but_never_calls, terminals) is None
        assert reaches_emitter(_fixture_emits_inside_a_lambda_never_called, terminals) is None

    def test_a_call_in_an_argument_still_counts(self):
        """Narrowing to the outer scope must not narrow to the outer statement."""
        terminals = {"apps.api.audit.emit_audit_log"}
        assert reaches_emitter(_fixture_emits_in_an_argument, terminals) is not None


class TestAlsoRecords:
    """A route whose failure path names a different object declares it."""

    def test_every_declared_resource_type_is_in_the_vocabulary(self):
        from packages.core.enums import AuditResourceType
        from packages.core.extensions import extension_audit_vocabulary

        known = {member.value for member in AuditResourceType} | extension_audit_vocabulary()[0]
        for policy in get_all_route_policies():
            for value in policy.also_records:
                assert value in known, (
                    f"{policy.route}: also_records {value!r} is not a resource type"
                )

    def test_the_primary_type_may_not_be_repeated(self, tmp_path):
        registry = tmp_path / "audit_coverage.yaml"
        registry.write_text(
            "audited:\n"
            "  - route: POST /things\n"
            "    resource_type: run\n"
            "    also_records: [run]\n"
            "    actions: [start]\n"
            "    snapshot: after\n"
            "exempt: []\n"
            "known_gaps: []\n"
        )
        with pytest.raises(ValueError, match="repeats the primary"):
            load_audit_coverage(registry)

    def test_a_non_list_is_refused(self, tmp_path):
        registry = tmp_path / "audit_coverage.yaml"
        registry.write_text(
            "audited:\n"
            "  - route: POST /things\n"
            "    resource_type: run\n"
            "    also_records: schedule\n"
            "    actions: [start]\n"
            "    snapshot: after\n"
            "exempt: []\n"
            "known_gaps: []\n"
        )
        with pytest.raises(ValueError, match="also_records must be a list"):
            load_audit_coverage(registry)
