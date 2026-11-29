# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Service identities on the API's internal routes.

The token check runs on RS256 tokens signed here, shaped like Keycloak's
client-credentials tokens; the route checks run through the middleware.
"""

from __future__ import annotations

import base64
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from apps.api.auth import service_identity
from apps.api.auth.jwt_validator import JWTValidator
from apps.api.auth.service_identity import (
    ServiceAuthUnavailable,
    ServiceTokenRejected,
    identify_service,
    service_may_call,
)
from apps.api.models import AuditLog
from packages.core import get_settings
from tests.service_tokens import SCHEDULER_HEADERS, WORKER_HEADERS, use_service_tokens

INTERNAL_ISSUER = "http://keycloak:8081/realms/hegemony"
PUBLIC_ISSUER = "http://localhost:8081/realms/hegemony"
AUDIENCE = "hegemony-api"


@pytest.fixture(scope="module")
def keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, other


@pytest.fixture
def validator(keys, monkeypatch):
    private, _ = keys
    v = JWTValidator(issuer=INTERNAL_ISSUER, audience=AUDIENCE, public_issuer=PUBLIC_ISSUER)
    v._jwks_client = SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private.public_key())
    )
    monkeypatch.setattr(service_identity, "get_jwt_validator", lambda: v)
    settings = get_settings()
    monkeypatch.setattr(settings, "worker_client_id", "hegemony-worker")
    monkeypatch.setattr(settings, "scheduler_client_id", "hegemony-scheduler")
    return v


def _b64url(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _token(key, **overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": INTERNAL_ISSUER,
        "aud": AUDIENCE,
        "sub": "0b6c-service-account",
        "azp": "hegemony-worker",
        "client_id": "hegemony-worker",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256")


class TestIdentifyService:
    def test_worker_token(self, keys, validator):
        identity = identify_service(_token(keys[0]))
        assert identity.kind == "worker"
        assert identity.client_id == "hegemony-worker"
        assert identity.actor_sub == "service:worker"

    def test_scheduler_token(self, keys, validator):
        token = _token(keys[0], azp="hegemony-scheduler", client_id="hegemony-scheduler")
        assert identify_service(token).kind == "scheduler"

    def test_public_issuer_is_the_same_realm(self, keys, validator):
        assert identify_service(_token(keys[0], iss=PUBLIC_ISSUER)).kind == "worker"

    def test_older_keycloak_client_id_claim(self, keys, validator):
        token = _token(keys[0], client_id=None, clientId="hegemony-worker")
        assert identify_service(token).kind == "worker"

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            # Another of the realm's service accounts, such as the automation client.
            (
                {"azp": "hegemony-automation", "client_id": "hegemony-automation"},
                "service_client_unknown",
            ),
            # A person's token: no client_id claim.
            ({"azp": "hegemony-worker", "client_id": None}, "service_token_not_service_account"),
            # Claims that do not agree.
            (
                {"azp": "hegemony-ui", "client_id": "hegemony-worker"},
                "service_token_not_service_account",
            ),
            ({"aud": "another-api"}, "service_token_invalid"),
            ({"iss": "http://evil.example/realms/hegemony"}, "service_token_invalid"),
            ({"azp": None}, "service_token_invalid"),
            ({"exp": int(time.time()) - 120}, "service_token_expired"),
        ],
    )
    def test_refused(self, keys, validator, overrides, reason):
        with pytest.raises(ServiceTokenRejected) as exc:
            identify_service(_token(keys[0], **overrides))
        assert exc.value.reason == reason

    def test_signed_with_another_key(self, keys, validator):
        with pytest.raises(ServiceTokenRejected) as exc:
            identify_service(_token(keys[1]))
        assert exc.value.reason == "service_token_invalid"

    def test_not_a_jwt(self, validator):
        # The old shared secret, sent as a bearer token, is no JWT at all.
        validator._jwks_client = SimpleNamespace(get_signing_key_from_jwt=jwt.get_unverified_header)
        with pytest.raises(ServiceTokenRejected) as exc:
            identify_service("internal-shared-secret")
        assert exc.value.reason == "service_token_invalid"

    def test_no_keycloak(self, monkeypatch):
        monkeypatch.setattr(service_identity, "get_jwt_validator", lambda: None)
        with pytest.raises(ServiceAuthUnavailable):
            identify_service("anything")

    def test_unknown_signing_key_is_the_tokens_fault(self, validator):
        def unknown(token):
            raise jwt.PyJWKClientError('Unable to find a signing key that matches: "k9"')

        validator._jwks_client = SimpleNamespace(get_signing_key_from_jwt=unknown)
        with pytest.raises(ServiceTokenRejected) as exc:
            identify_service("x.y.z")
        assert exc.value.reason == "service_token_invalid"

    def test_unknown_signing_key_from_the_real_jwks_client(self, keys, validator, monkeypatch):
        """Pins PyJWT's own error for an unknown key id, which the 401/503 split reads.

        A real PyJWKClient whose key set holds another key id: if a PyJWT
        release rewords the error, this fails instead of the API answering
        503 to a token signed with a key the realm does not publish.
        """
        numbers = keys[0].public_key().public_numbers()
        jwk = {
            "kty": "RSA",
            "kid": "published",
            "use": "sig",
            "alg": "RS256",
            "n": _b64url(numbers.n),
            "e": _b64url(numbers.e),
        }
        client = jwt.PyJWKClient("http://keycloak.invalid/certs", cache_jwk_set=False)
        monkeypatch.setattr(client, "fetch_data", lambda: {"keys": [jwk]})
        validator._jwks_client = client

        token = jwt.encode(
            jwt.decode(_token(keys[0]), options={"verify_signature": False}),
            keys[0],
            algorithm="RS256",
            headers={"kid": "rotated-away"},
        )
        with pytest.raises(ServiceTokenRejected) as exc:
            identify_service(token)
        assert exc.value.reason == "service_token_invalid"

    def test_an_empty_key_set_from_the_real_jwks_client_is_the_realms_fault(
        self, keys, validator, monkeypatch
    ):
        """``{"keys": []}`` makes PyJWT raise PyJWKSetError, outside its other errors: 503."""
        client = jwt.PyJWKClient("http://keycloak.invalid/certs", cache_jwk_set=False)
        monkeypatch.setattr(client, "fetch_data", lambda: {"keys": []})
        validator._jwks_client = client
        with pytest.raises(ServiceAuthUnavailable):
            identify_service(_token(keys[0]))

    def test_unusable_key_set_is_the_realms_fault(self, validator):
        def empty(token):
            raise jwt.PyJWKClientError("The JWKS endpoint did not contain any signing keys")

        validator._jwks_client = SimpleNamespace(get_signing_key_from_jwt=empty)
        with pytest.raises(ServiceAuthUnavailable):
            identify_service("x.y.z")

    def test_keycloak_unreachable(self, validator):
        def fail(token):
            raise jwt.PyJWKClientConnectionError("connection refused")

        validator._jwks_client = SimpleNamespace(get_signing_key_from_jwt=fail)
        with pytest.raises(ServiceAuthUnavailable):
            identify_service("x.y.z")


class TestServiceTokensOnUserRoutes:
    """A service token is no user's, even where one issuer serves both (one hostname)."""

    @pytest.fixture
    def single_issuer(self, keys, validator):
        v = JWTValidator(issuer=INTERNAL_ISSUER, audience=AUDIENCE)
        v._jwks_client = validator._jwks_client
        return v

    @pytest.mark.parametrize("client", ["hegemony-worker", "hegemony-scheduler"])
    def test_refused_as_a_user(self, keys, single_issuer, client):
        with pytest.raises(jwt.InvalidTokenError):
            single_issuer.validate_token(_token(keys[0], azp=client, client_id=client))

    def test_a_users_token_still_passes(self, keys, single_issuer):
        principal = single_issuer.validate_token(
            _token(keys[0], azp="hegemony-ui", client_id=None, preferred_username="alice")
        )
        assert principal.sub == "0b6c-service-account"


def _internal_routes() -> set[tuple[str, str]]:
    """Every (method, path pattern) of a route with the internal policy."""
    from apps.api.auth.permissions import get_all_permissions

    routes = set()
    for rule in get_all_permissions():
        if rule.policy == "service":
            assert rule.methods, f"internal route {rule.path_pattern} must name its methods"
            routes |= {(method, rule.path_pattern) for method in rule.methods}
    return routes


class TestServiceMayCall:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/internal/runs/{run_id}/events"),
            ("PATCH", "/internal/runs/{run_id}"),
            ("POST", "/api/v1/monitor-samples/batch"),
            ("GET", "/internal/runs/{run_id}/trusted-cas"),
            ("POST", "/internal/workers/heartbeat"),
        ],
    )
    def test_worker_routes(self, method, path):
        assert service_may_call("worker", method, path)
        assert not service_may_call("scheduler", method, path)

    def test_scheduler_routes(self):
        for method, path in [
            ("GET", "/internal/schedules/due"),
            ("POST", "/internal/schedules/{schedule_id}/trigger"),
            ("POST", "/internal/maintenance/tick"),
        ]:
            assert service_may_call("scheduler", method, path)
            assert not service_may_call("worker", method, path)

    def test_both_read_the_platform_configuration(self):
        for kind in ("worker", "scheduler"):
            assert service_may_call(kind, "GET", "/internal/platform-configuration/overrides")

    def test_method_matters(self):
        assert service_may_call("worker", "GET", "/internal/runs/{run_id}")
        assert not service_may_call("worker", "DELETE", "/internal/runs/{run_id}")

    @pytest.mark.parametrize(
        ("method", "path"),
        [("GET", "/api/v1/runs"), ("GET", "/internal/not-listed"), ("POST", "/internal/runs/x")],
    )
    def test_fails_closed(self, method, path):
        assert not service_may_call("worker", method, path)
        assert not service_may_call("scheduler", method, path)

    def test_the_allow_list_names_every_internal_route(self):
        """A new internal route must be given to the services that call it.

        Both ways: every internal route is listed, and every listed route is a
        real internal route (one renamed or removed is taken out of the list).
        """
        from apps.api.auth.service_identity import internal_route_access

        listed = set(internal_route_access())
        routes = _internal_routes()
        assert routes
        assert routes - listed == set(), "list these in apps/api/auth/internal_access.yaml"
        assert listed - routes == set(), "not internal routes: remove from internal_access.yaml"

    def test_every_listed_route_has_a_caller(self):
        from apps.api.auth.service_identity import internal_route_access

        assert all(internal_route_access().values())

    def test_a_malformed_entry_is_refused(self, tmp_path, monkeypatch):
        from apps.api.auth import service_identity

        bad = tmp_path / "internal_access.yaml"
        monkeypatch.setattr(service_identity, "_INTERNAL_ACCESS_YAML", bad)
        for text in (
            '"GET /x": [robot]\n',
            '"GET,POST /x": [worker]\n',
            '"/x": [worker]\n',
            # A route listed twice: the second entry must not quietly replace the first.
            '"GET /x": [worker]\n"GET /x": [scheduler]\n',
        ):
            bad.write_text(text)
            service_identity.internal_route_access.cache_clear()
            with pytest.raises(ValueError):
                service_identity.internal_route_access()
        service_identity.internal_route_access.cache_clear()


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    use_service_tokens(monkeypatch)


HEARTBEAT = {"worker_id": "w1", "host_task_queue": "q", "capabilities": []}


@pytest.mark.usefixtures("auth_on")
class TestInternalRoutes:
    @pytest.mark.asyncio
    async def test_worker_calls_its_routes(self, api_client):
        response = await api_client.post(
            "/internal/workers/heartbeat", json=HEARTBEAT, headers=WORKER_HEADERS
        )
        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    async def test_scheduler_is_refused_on_worker_routes_and_audited(self, api_client, db_session):
        response = await api_client.post(
            "/internal/workers/heartbeat", json=HEARTBEAT, headers=SCHEDULER_HEADERS
        )
        assert response.status_code == 403, response.text

        rows = (
            (
                await db_session.execute(
                    select(AuditLog).where(AuditLog.event_type == "authz.denied")
                )
            )
            .scalars()
            .all()
        )
        assert [row.actor_sub for row in rows] == ["service:scheduler"]
        assert rows[0].details_json["reason"] == "service_route_forbidden"

    @pytest.mark.asyncio
    async def test_worker_is_refused_on_scheduler_routes(self, api_client):
        response = await api_client.get("/internal/schedules/due", headers=WORKER_HEADERS)
        assert response.status_code == 403, response.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"X-Internal-Token": "the-old-shared-token"},
            {"Authorization": "Basic d29ya2VyOnNlY3JldA=="},
            {"Authorization": "Bearer not-a-service-token"},
        ],
    )
    async def test_refused_without_a_service_token(self, api_client, headers):
        response = await api_client.post(
            "/internal/workers/heartbeat", json=HEARTBEAT, headers=headers
        )
        assert response.status_code == 401, response.text
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_keycloak_down_is_503(api_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    monkeypatch.setattr(service_identity, "get_jwt_validator", lambda: None)
    response = await api_client.post(
        "/internal/workers/heartbeat", json=HEARTBEAT, headers=WORKER_HEADERS
    )
    assert response.status_code == 503
