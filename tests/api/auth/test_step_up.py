# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step-up authentication: routes that need a recent sign-in.

The permission registry marks the routes (``step_up`` in ``actions.yaml``),
the JWT validator reads when the person signed in (``auth_time``), and
``RBACMiddleware`` refuses an older sign-in with the challenge of RFC 9470.
Tokens and service accounts cannot sign in again and are refused outright
unless the deployment lets them through.
"""

import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import pytest_asyncio

import apps.api.auth.rbac_middleware as rbac_mod
import apps.api.auth.step_up as step_up_mod
from apps.api.auth.jwt_validator import JWTValidator
from apps.api.auth.permissions import (
    RoutePermission,
    _build_action_registry,
    _build_route_permissions,
    _with_policy,
    get_all_permissions,
    lookup_permission,
)
from apps.api.auth.principal import Principal
from apps.api.auth.rbac_middleware import RBACMiddleware
from apps.api.auth.step_up import STEP_UP_CODE, STEP_UP_ERROR
from apps.api.db import get_db
from apps.api.main import app
from packages.core import get_settings

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def _registry(actions: dict, routes: dict) -> list[RoutePermission]:
    return _build_route_permissions(routes, _build_action_registry(actions))


def _action(**extra) -> dict:
    return {"policy": "admin", "description": "Manage things.", **extra}


class TestRegistry:
    def test_the_routes_that_need_a_fresh_sign_in(self):
        """The first set: what a stolen session must not be able to do quietly."""
        flagged = {
            (method, rule.path_pattern)
            for rule in get_all_permissions()
            if rule.step_up
            for method in rule.methods or ()
        }
        assert flagged == {
            ("POST", "/settings/secrets-backends"),
            ("PATCH", "/settings/secrets-backends/{backend_id}"),
            ("DELETE", "/settings/secrets-backends/{backend_id}"),
            ("PUT", "/settings/platform-configuration/{key}"),
            ("DELETE", "/settings/platform-configuration/{key}"),
            ("PUT", "/settings/permissions/override"),
            ("DELETE", "/settings/permissions/override"),
            ("PUT", "/settings/permissions/actions/override"),
            ("DELETE", "/settings/permissions/actions/override"),
            ("PUT", "/settings/permissions/actions/step-up"),
            ("DELETE", "/settings/permissions/actions/step-up"),
            ("POST", "/orgs/{org_ref}/members"),
            ("PATCH", "/orgs/{org_ref}/members/{user_id}"),
            ("DELETE", "/orgs/{org_ref}/members/{user_id}"),
            ("POST", "/api-tokens"),
            ("POST", "/settings/audit-sinks"),
            ("PATCH", "/settings/audit-sinks/{sink_id}"),
            ("DELETE", "/settings/audit-sinks/{sink_id}"),
        }

    def test_reads_of_a_flagged_action_stay_open(self):
        for method, path in [
            ("GET", "/settings/permissions"),
            ("GET", "/api-tokens"),
            ("DELETE", "/api-tokens/00000000-0000-0000-0000-000000000000"),
            ("GET", "/orgs/acme/addable-users"),
        ]:
            rule = lookup_permission(method, path)
            assert rule is not None and not rule.step_up, f"{method} {path}"

    def test_true_flags_every_route_of_the_action(self):
        rules = _registry(
            {"thing:manage": _action(step_up=True)},
            {"thing:manage": ["POST /things", "PATCH,DELETE /things/{id}"]},
        )
        assert all(rule.step_up for rule in rules)

    def test_a_list_flags_only_the_routes_it_names(self):
        rules = _registry(
            {"thing:manage": _action(step_up=["DELETE,PATCH /things/{id}"])},
            {"thing:manage": ["GET,POST /things", "PATCH,DELETE /things/{id}"]},
        )
        assert {rule.path_pattern: rule.step_up for rule in rules} == {
            "/things": False,
            "/things/{id}": True,
        }

    def test_no_field_flags_nothing(self):
        rules = _registry({"thing:manage": _action()}, {"thing:manage": ["POST /things"]})
        assert not rules[0].step_up

    def test_a_route_the_action_does_not_have_is_refused(self):
        with pytest.raises(ValueError, match="does not have"):
            _registry(
                {"thing:manage": _action(step_up=["DELETE /other"])},
                {"thing:manage": ["POST /things"]},
            )

    def test_part_of_a_route_entry_is_refused(self):
        with pytest.raises(ValueError, match="only some methods"):
            _registry(
                {"thing:manage": _action(step_up=["DELETE /things/{id}"])},
                {"thing:manage": ["PATCH,DELETE /things/{id}"]},
            )

    @pytest.mark.parametrize("value", ["yes", [], [1], {"routes": []}])
    def test_any_other_value_is_refused(self, value):
        with pytest.raises(ValueError, match="must be true or a list"):
            _build_action_registry({"thing:manage": _action(step_up=value)})

    @pytest.mark.parametrize("policy", ["public", "service", "custom"])
    def test_a_policy_that_signs_nobody_in_cannot_ask(self, policy):
        with pytest.raises(ValueError, match="signs no person in"):
            _build_action_registry(
                {"thing:manage": {"policy": policy, "description": "x", "step_up": True}}
            )

    def test_an_override_keeps_the_flag(self):
        """Reallocating the action to another role must not drop the check."""
        rule = lookup_permission("POST", "/settings/secrets-backends")
        assert rule is not None
        assert _with_policy(rule, "editor").step_up


# ---------------------------------------------------------------------------
# Token claim
# ---------------------------------------------------------------------------


class TestAuthTimeClaim:
    @staticmethod
    def _principal(**claims) -> Principal:
        validator = JWTValidator("http://kc/realms/hegemony", "hegemony-api")
        return validator._extract_principal({"sub": "u1", **claims})

    def test_auth_time_is_read(self):
        assert self._principal(auth_time=1_700_000_000).auth_time == 1_700_000_000

    def test_a_missing_claim_is_no_sign_in_time(self):
        assert self._principal().auth_time is None

    @pytest.mark.parametrize("value", ["1700000000", True, None, [1]])
    def test_anything_but_a_number_is_no_sign_in_time(self, value):
        assert self._principal(auth_time=value).auth_time is None


# ---------------------------------------------------------------------------
# Middleware decision
# ---------------------------------------------------------------------------

_FLAGGED = RoutePermission(
    path_pattern="/settings/secrets-backends/{backend_id}",
    policy="roles",
    methods=frozenset({"DELETE"}),
    required_roles=frozenset({"admin"}),
    action="secret_backend:manage",
    step_up=True,
)
_PLAIN = RoutePermission(
    path_pattern="/settings/secrets-backends",
    policy="roles",
    methods=frozenset({"GET"}),
    required_roles=frozenset({"admin"}),
    action="secret_backend:view",
)


def _person(age: float | None) -> Principal:
    return Principal(
        sub="u1",
        username="alice",
        realm_roles=["admin"],
        auth_time=None if age is None else int(time.time() - age),
    )


def _request(principal: Principal | None, auth_method: str | None = "jwt"):
    request = MagicMock()
    request.method = "DELETE"
    request.url.path = "/settings/secrets-backends/b1"
    request.state = SimpleNamespace(principal=principal, auth_method=auth_method)
    return request


@pytest.fixture
def step_up_settings(monkeypatch):
    """Settings the middleware reads, with step-up at its defaults."""
    settings = SimpleNamespace(step_up_max_age_seconds=300, step_up_allow_tokens=False)
    monkeypatch.setattr(rbac_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(step_up_mod, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def denials(monkeypatch):
    """The refusals the middleware records in the audit log."""
    recorded: list[dict] = []

    async def _record(request, rule, **kwargs):
        recorded.append(kwargs)

    monkeypatch.setattr(rbac_mod, "record_access_denied", _record)
    return recorded


async def _decide(principal, rule=_FLAGGED, auth_method: str | None = "jwt"):
    async def _app(scope, receive, send):  # pragma: no cover - never reached
        raise AssertionError("the decision alone is under test")

    return await RBACMiddleware(_app)._enforce_step_up(_request(principal, auth_method), rule)


@pytest.mark.asyncio
class TestStepUpDecision:
    async def test_a_recent_sign_in_passes(self, step_up_settings, denials):
        assert await _decide(_person(age=60)) is None
        assert denials == []

    async def test_an_old_sign_in_gets_the_challenge(self, step_up_settings, denials):
        response = await _decide(_person(age=301))

        assert response is not None
        assert response.status_code == 401
        challenge = response.headers["WWW-Authenticate"]
        assert challenge.startswith("Bearer ")
        assert f'error="{STEP_UP_ERROR}"' in challenge
        assert 'max_age="300"' in challenge
        assert response.body == (
            b'{"detail":"This action needs a fresh sign-in",'
            b'"code":"' + STEP_UP_CODE.encode() + b'","max_age":300}'
        )
        # The ordinary first half of a step-up: logged, not an audit entry.
        assert denials == []

    async def test_a_token_without_auth_time_gets_the_challenge(self, step_up_settings):
        response = await _decide(_person(age=None))
        assert response is not None and response.status_code == 401

    async def test_a_sign_in_time_in_the_future_gets_the_challenge(self, step_up_settings):
        """Milliseconds for seconds, say: not "just now", so it must not pass."""
        response = await _decide(_person(age=-3600))
        assert response is not None and response.status_code == 401

    async def test_a_slightly_fast_identity_provider_clock_passes(self, step_up_settings):
        assert await _decide(_person(age=-30)) is None

    async def test_the_window_follows_the_setting(self, step_up_settings):
        step_up_settings.step_up_max_age_seconds = 60
        response = await _decide(_person(age=120))
        assert response is not None
        assert 'max_age="60"' in response.headers["WWW-Authenticate"]

    async def test_zero_turns_it_off(self, step_up_settings):
        step_up_settings.step_up_max_age_seconds = 0
        assert await _decide(_person(age=86_400)) is None
        assert await _decide(_person(age=None), auth_method="pat") is None

    async def test_a_route_that_is_not_flagged_passes(self, step_up_settings):
        assert await _decide(_person(age=86_400), rule=_PLAIN) is None
        assert await _decide(_person(age=86_400), rule=None) is None

    async def test_dev_mode_has_no_sign_in_to_repeat(self, step_up_settings):
        assert await _decide(_person(age=None), auth_method="dev_bypass") is None

    @pytest.mark.parametrize("auth_method", ["pat", "run_token"])
    async def test_a_token_is_refused(self, step_up_settings, denials, auth_method):
        token = Principal(sub="pat:1", username="alice", realm_roles=["admin"])

        response = await _decide(token, auth_method=auth_method)

        assert response is not None
        assert response.status_code == 403
        assert "WWW-Authenticate" not in response.headers
        assert b"access token" in response.body
        assert [d["reason"] for d in denials] == ["step_up_token"]

    async def test_a_service_account_is_refused(self, step_up_settings, denials):
        account = Principal(
            sub="sa1",
            username="service-account-hegemony-automation",
            realm_roles=["admin"],
            is_service_account=True,
            # Even one that carries a sign-in time: nobody typed a code for it.
            auth_time=int(time.time()),
        )

        response = await _decide(account)

        assert response is not None and response.status_code == 403
        assert [d["reason"] for d in denials] == ["step_up_token"]

    async def test_tokens_pass_where_the_deployment_allows_them(self, step_up_settings, denials):
        step_up_settings.step_up_allow_tokens = True
        token = Principal(sub="pat:1", username="alice", realm_roles=["admin"])
        account = Principal(sub="sa1", username="sa", is_service_account=True)

        assert await _decide(token, auth_method="pat") is None
        assert await _decide(account) is None
        assert denials == []

    async def test_allowing_tokens_does_not_excuse_a_person(self, step_up_settings):
        step_up_settings.step_up_allow_tokens = True
        response = await _decide(_person(age=3600))
        assert response is not None and response.status_code == 401

    async def test_a_flagged_rule_without_a_principal_fails_closed(self, step_up_settings, denials):
        response = await _decide(None, auth_method="public")
        assert response is not None and response.status_code == 403
        assert [d["reason"] for d in denials] == ["step_up_rule_misconfigured"]


# ---------------------------------------------------------------------------
# Through the whole middleware
# ---------------------------------------------------------------------------

_BACKEND = "/settings/secrets-backends/00000000-0000-0000-0000-000000000001"


class _Validator:
    """Stands in for Keycloak: the bearer token names the caller."""

    def __init__(self, principals: dict[str, Principal]):
        self._principals = principals

    def validate_token(self, token: str) -> Principal:
        return self._principals[token]


@pytest_asyncio.fixture
async def client(db_session, monkeypatch) -> AsyncGenerator[httpx.AsyncClient, None]:
    async def _get_test_db():
        yield db_session

    @asynccontextmanager
    async def _session_factory():
        yield db_session

    principals = {
        "fresh-admin": _person(age=10),
        "stale-admin": _person(age=3600),
        "stale-viewer": Principal(
            sub="u2", username="bob", realm_roles=["viewer"], auth_time=int(time.time() - 3600)
        ),
    }
    settings = get_settings().model_copy(update={"auth_disabled": False})
    monkeypatch.setattr(rbac_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(step_up_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(rbac_mod, "get_jwt_validator", lambda: _Validator(principals))
    monkeypatch.setattr(rbac_mod, "async_session_factory", _session_factory)
    app.dependency_overrides[get_db] = _get_test_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http
    finally:
        app.dependency_overrides.pop(get_db, None)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
class TestStepUpRequests:
    async def test_an_old_sign_in_is_challenged_before_the_handler(self, client):
        response = await client.delete(_BACKEND, headers=_bearer("stale-admin"))

        assert response.status_code == 401, response.text
        assert STEP_UP_ERROR in response.headers["WWW-Authenticate"]
        assert response.json()["code"] == STEP_UP_CODE

    async def test_a_recent_sign_in_reaches_the_handler(self, client):
        response = await client.delete(_BACKEND, headers=_bearer("fresh-admin"))

        # No such backend: the handler answered, not the middleware.
        assert response.status_code == 404, response.text

    async def test_the_role_is_checked_first(self, client):
        """Only a caller who may do it is asked to sign in again."""
        response = await client.delete(_BACKEND, headers=_bearer("stale-viewer"))

        assert response.status_code == 403, response.text
        assert "WWW-Authenticate" not in response.headers

    async def test_reading_needs_no_fresh_sign_in(self, client):
        response = await client.get("/settings/secrets-backends", headers=_bearer("stale-admin"))

        assert response.status_code == 200, response.text
