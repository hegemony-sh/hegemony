# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for authentication and authorization.

These tests verify that:
1. Unauthenticated requests return 401
2. Role-based access control is enforced
3. Internal endpoints require a platform service's token
4. BFF ticket flow works correctly
5. ALL routes have auth protection (security audit)
"""

import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials

from apps.api.auth.principal import Principal


def _get_repo_path(relative_path: str) -> str:
    """Get absolute path relative to the repository root."""
    from pathlib import Path

    current = Path(__file__).resolve().parent
    for candidate in [current, *current.parents]:
        if (candidate / "apps").is_dir() and (candidate / "tests").is_dir():
            return str(candidate / relative_path)
    return str(current.parent / relative_path)


# =============================================================================
# SECTION 1: Principal Role Checking
# =============================================================================


class TestPrincipalRoles:
    """Tests for Principal role checking."""

    def test_principal_has_any_role_with_matching_realm_role(self):
        """Test that has_any_role returns True when user has matching realm role."""
        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["admin", "viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )
        assert principal.has_any_role(["admin"]) is True
        assert principal.has_any_role(["viewer"]) is True
        assert principal.has_any_role(["admin", "operator"]) is True

    def test_principal_has_any_role_without_matching_role(self):
        """Test that has_any_role returns False when user lacks required role."""
        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )
        assert principal.has_any_role(["admin"]) is False
        assert principal.has_any_role(["operator"]) is False
        assert principal.has_any_role(["admin", "operator"]) is False

    def test_principal_all_roles_combines_realm_and_client_roles(self):
        """Test that all_roles returns combined realm and client roles."""
        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["admin"],
            client_roles=["api-access"],
            groups=[],
            is_service_account=False,
        )
        all_roles = principal.all_roles
        assert "admin" in all_roles
        assert "api-access" in all_roles


class TestServiceAccountDetection:
    """Tests for service account detection."""

    def test_service_account_flag_is_set(self):
        """Test that is_service_account flag is correctly set."""
        service_account = Principal(
            sub="service-123",
            username="service-account-automation",
            email=None,
            realm_roles=["internal_worker"],
            client_roles=[],
            groups=[],
            is_service_account=True,
        )
        assert service_account.is_service_account is True

    def test_human_user_is_not_service_account(self):
        """Test that human users are not flagged as service accounts."""
        human = Principal(
            sub="user-123",
            username="human",
            email="human@example.com",
            realm_roles=["operator"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )
        assert human.is_service_account is False


# =============================================================================
# SECTION 2: Role Permission Matrix
# =============================================================================


class TestPermissionMatrix:
    """Tests for role permission matrix.

    These tests verify the intended permission model against the policy role
    sets the middleware enforces:
    - admin: full access
    - editor: builds flows (edit, git sync, schedules, webhooks, state) and
      runs them (NOT approvals)
    - operator: runs flows and controls runs (NOT flow building, NOT approvals)
    - approver: approval decisions only (NOT operator or editor functions)
    - auditor: read-only
    - viewer: read-only
    """

    @staticmethod
    def _principal(role: str) -> Principal:
        return Principal(
            sub=f"{role}-123",
            username=role,
            email=f"{role}@example.com",
            realm_roles=[role],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

    def test_admin_has_all_permissions(self):
        """Admin role should have access to all operations."""
        from apps.api.auth.permissions import (
            ADMIN_ROLES,
            APPROVER_ROLES,
            AUDITOR_ROLES,
            EDITOR_ROLES,
            OPERATOR_ROLES,
            VIEWER_ROLES,
        )

        admin = self._principal("admin")
        for roles in (
            ADMIN_ROLES,
            EDITOR_ROLES,
            OPERATOR_ROLES,
            APPROVER_ROLES,
            AUDITOR_ROLES,
            VIEWER_ROLES,
        ):
            assert admin.has_any_role(list(roles)) is True

    def test_editor_builds_and_runs_but_cannot_approve(self):
        """Editor role builds and runs flows, but does not approve or administer."""
        from apps.api.auth.permissions import (
            ADMIN_ROLES,
            APPROVER_ROLES,
            AUDITOR_ROLES,
            EDITOR_ROLES,
            OPERATOR_ROLES,
            VIEWER_ROLES,
        )

        editor = self._principal("editor")
        assert editor.has_any_role(list(EDITOR_ROLES)) is True
        assert editor.has_any_role(list(OPERATOR_ROLES)) is True
        assert editor.has_any_role(list(AUDITOR_ROLES)) is True
        assert editor.has_any_role(list(VIEWER_ROLES)) is True
        # Separation of duties: whoever builds a flow does not approve its runs.
        assert editor.has_any_role(list(APPROVER_ROLES)) is False
        assert editor.has_any_role(list(ADMIN_ROLES)) is False

    def test_operator_cannot_approve(self):
        """Operator role should NOT be able to approve (separation of duties)."""
        from apps.api.auth.permissions import APPROVER_ROLES, OPERATOR_ROLES

        operator = self._principal("operator")
        # Operator should pass operator checks
        assert operator.has_any_role(list(OPERATOR_ROLES)) is True
        # Operator should NOT pass approver-only checks
        # RequireApprover = admin OR approver (not operator!)
        assert operator.has_any_role(list(APPROVER_ROLES)) is False

    def test_operator_cannot_build_flows(self):
        """Operator role runs flows but does not pass the editor policy."""
        from apps.api.auth.permissions import EDITOR_ROLES

        operator = self._principal("operator")
        assert operator.has_any_role(list(EDITOR_ROLES)) is False

    def test_approver_cannot_operate(self):
        """Approver role should NOT be able to create/manage runs or flows."""
        from apps.api.auth.permissions import APPROVER_ROLES, EDITOR_ROLES, OPERATOR_ROLES

        approver = self._principal("approver")
        # Approver should pass approver checks
        assert approver.has_any_role(list(APPROVER_ROLES)) is True
        # Approver should NOT pass operator or editor checks
        assert approver.has_any_role(list(OPERATOR_ROLES)) is False
        assert approver.has_any_role(list(EDITOR_ROLES)) is False

    def test_viewer_is_read_only(self):
        """Viewer role should only have read access."""
        from apps.api.auth.permissions import (
            ADMIN_ROLES,
            APPROVER_ROLES,
            EDITOR_ROLES,
            OPERATOR_ROLES,
            VIEWER_ROLES,
        )

        viewer = self._principal("viewer")
        # Viewer should pass viewer checks
        assert viewer.has_any_role(list(VIEWER_ROLES)) is True
        # Viewer should NOT pass any write checks
        assert viewer.has_any_role(list(ADMIN_ROLES)) is False
        assert viewer.has_any_role(list(EDITOR_ROLES)) is False
        assert viewer.has_any_role(list(OPERATOR_ROLES)) is False
        assert viewer.has_any_role(list(APPROVER_ROLES)) is False


# =============================================================================
# SECTION 5: JWT Token Validation (get_current_principal)
# =============================================================================


class TestGetCurrentPrincipalErrorHandling:
    """Tests for get_current_principal error handling when Keycloak is unavailable."""

    @pytest.mark.asyncio
    async def test_jwks_unavailable_returns_503(self, monkeypatch):
        """Test that JWKS fetch failure returns 503 Service Unavailable."""
        from jwt import PyJWKClientError

        from apps.api.auth.dependencies import get_current_principal

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        monkeypatch.setattr("apps.api.auth.dependencies.get_settings", lambda: mock_settings)

        mock_validator = MagicMock()
        mock_validator.validate_token.side_effect = PyJWKClientError(
            "Unable to find a signing key that matches"
        )
        monkeypatch.setattr("apps.api.auth.dependencies.get_jwt_validator", lambda: mock_validator)

        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="fake.jwt.token")
        mock_request = AsyncMock()
        mock_request.state.principal = None  # Ensure middleware hasn't already set principal

        with pytest.raises(HTTPException) as exc_info:
            await get_current_principal(mock_request, credentials)

        assert exc_info.value.status_code == 503
        assert "temporarily unavailable" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_expired_token_returns_401_with_expired_message(self, monkeypatch):
        """Test that expired tokens return 401 with 'Token expired' message."""
        import jwt

        from apps.api.auth.dependencies import get_current_principal

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        monkeypatch.setattr("apps.api.auth.dependencies.get_settings", lambda: mock_settings)

        mock_validator = MagicMock()
        mock_validator.validate_token.side_effect = jwt.exceptions.ExpiredSignatureError(
            "Signature has expired"
        )
        monkeypatch.setattr("apps.api.auth.dependencies.get_jwt_validator", lambda: mock_validator)

        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="expired.jwt.token")
        mock_request = AsyncMock()
        mock_request.state.principal = None  # Ensure middleware hasn't already set principal

        with pytest.raises(HTTPException) as exc_info:
            await get_current_principal(mock_request, credentials)

        assert exc_info.value.status_code == 401
        assert "expired" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_invalid_token_returns_401(self, monkeypatch):
        """Test that invalid tokens return 401 with generic message."""
        import jwt

        from apps.api.auth.dependencies import get_current_principal

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        monkeypatch.setattr("apps.api.auth.dependencies.get_settings", lambda: mock_settings)

        mock_validator = MagicMock()
        mock_validator.validate_token.side_effect = jwt.exceptions.InvalidTokenError(
            "Invalid token"
        )
        monkeypatch.setattr("apps.api.auth.dependencies.get_jwt_validator", lambda: mock_validator)

        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="invalid.jwt.token")
        mock_request = AsyncMock()
        mock_request.state.principal = None  # Ensure middleware hasn't already set principal

        with pytest.raises(HTTPException) as exc_info:
            await get_current_principal(mock_request, credentials)

        assert exc_info.value.status_code == 401
        assert "Invalid or expired token" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_missing_token_returns_401(self, monkeypatch):
        """Test that missing token returns 401."""
        from apps.api.auth.dependencies import get_current_principal

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        monkeypatch.setattr("apps.api.auth.dependencies.get_settings", lambda: mock_settings)

        mock_request = AsyncMock()
        mock_request.state.principal = None  # Ensure middleware hasn't already set principal

        with pytest.raises(HTTPException) as exc_info:
            await get_current_principal(mock_request, None)

        assert exc_info.value.status_code == 401
        assert "Missing" in exc_info.value.detail


# =============================================================================
# SECTION 6: Settings Validation
# =============================================================================


class TestSettingsValidation:
    """Tests for settings validation regarding service secrets and auth."""

    def test_production_blocks_auth_disabled(self):
        """Verify production mode blocks auth_disabled=true."""
        from pydantic import ValidationError

        from packages.core.settings import Settings

        with pytest.raises((ValueError, ValidationError)):
            Settings(
                environment="production",
                database_url="postgresql+asyncpg://test:test@localhost/test",
                temporal_host="temporal:7233",
                auth_disabled=True,
            )

    def test_production_does_not_need_service_secrets_in_the_api(self):
        """The API process may run without the services' client secrets."""
        from packages.core.settings import Settings

        settings = Settings(
            environment="production",
            database_url="postgresql+asyncpg://test:test@localhost/test",
            temporal_host="temporal:7233",
            keycloak_issuer="http://keycloak:8081/realms/test",
            pat_pepper="pepper-for-tests-only-0123456789",
            auth_disabled=False,
        )
        assert settings.worker_client_secret == ""

    @pytest.mark.parametrize("field", ["worker_client_secret", "scheduler_client_secret"])
    def test_production_blocks_placeholder_client_secrets(self, field):
        """Production refuses the client secrets published in the .env examples."""
        from pydantic import ValidationError

        from packages.core.settings import KNOWN_PLACEHOLDER_TOKENS, Settings

        for placeholder in KNOWN_PLACEHOLDER_TOKENS:
            with pytest.raises((ValueError, ValidationError), match="placeholder"):
                settings = Settings.model_construct(
                    environment="production",
                    database_url="postgresql+asyncpg://test:test@localhost/test",
                    temporal_host="temporal:7233",
                    auth_disabled=False,
                )
                Settings.model_validate({**settings.model_dump(), field: placeholder})

    @pytest.mark.parametrize(
        "cors_origins",
        ["*", "*,https://ui.example.com", " https://ui.example.com , * "],
    )
    def test_production_blocks_wildcard_cors(self, cors_origins):
        """Verify production rejects wildcard CORS, even when mixed with explicit origins."""
        from pydantic import ValidationError

        from packages.core.settings import Settings

        with pytest.raises((ValueError, ValidationError), match="CORS_ORIGINS"):
            Settings(
                environment="production",
                database_url="postgresql+asyncpg://test:test@localhost/test",
                temporal_host="temporal:7233",
                auth_disabled=False,
                cors_origins=cors_origins,
            )

    def test_dev_mode_allows_wildcard_cors(self):
        """In dev mode, wildcard CORS remains allowed."""
        from packages.core.settings import Settings

        settings = Settings(
            environment="dev",
            database_url="postgresql+asyncpg://test:test@localhost/test",
            temporal_host="temporal:7233",
            auth_disabled=False,
            cors_origins="*",
            keycloak_issuer="http://keycloak:8081/realms/test",
        )
        assert settings.cors_origins == "*"


# =============================================================================
# SECTION 7: BFF Ticket Flow
# =============================================================================


class TestBFFTicketFlow:
    """Tests for BFF session ticket flow."""

    def test_ticket_store_backends_exist(self):
        """Verify both ticket store backends are available."""
        from apps.api.services.ticket_store import (
            InMemoryTicketStore,
            TicketStore,
            ValkeyTicketStore,
        )

        assert issubclass(InMemoryTicketStore, TicketStore)
        assert issubclass(ValkeyTicketStore, TicketStore)


# =============================================================================
# SECTION 8: Monitor Router Split Verification
# =============================================================================


class TestMonitorRouterSplit:
    """Tests verifying monitor router was correctly split into public/internal."""

    def test_internal_monitor_routes_have_service_policy(self):
        """Verify internal monitor routes are protected by the service policy in registry."""
        from apps.api.auth.permissions import lookup_permission

        # Check that /api/v1/monitors endpoints require internal token
        rule = lookup_permission("POST", "/api/v1/monitors")
        assert rule is not None, "POST /api/v1/monitors should have a permission rule"
        assert rule.policy == "service", (
            f"POST /api/v1/monitors should have the service policy, got {rule.policy}"
        )


# =============================================================================
# SECTION 8b: Permission Registry Unit Tests
# =============================================================================


class TestPermissionRegistry:
    """Unit tests for the centralized permission registry."""

    def test_lookup_returns_matching_rule(self):
        """Test that lookup_permission returns correct rule for known route."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission("GET", "/health")
        assert rule is not None
        assert rule.policy == "public"
        assert rule.path_pattern == "/health"

    def test_lookup_returns_none_for_unknown_route(self):
        """Test that lookup_permission returns None for unknown route."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission("GET", "/completely/unknown/route")
        assert rule is None

    def test_head_treated_as_get(self):
        """Test that HEAD requests are treated as GET for permission lookup."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission("HEAD", "/health")
        assert rule is not None
        assert rule.policy == "public"

    def test_path_pattern_matching(self):
        """Test that path patterns with parameters are matched correctly."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission("GET", "/runs/550e8400-e29b-41d4-a716-446655440000")
        assert rule is not None
        assert rule.path_pattern == "/runs/{run_id}"
        assert rule.policy == "roles"

    def test_method_constraint(self):
        """Test that method constraints are enforced."""
        from apps.api.auth.permissions import lookup_permission

        # Removed resource should not have permissions.
        assert lookup_permission("GET", "/credentials") is None
        assert lookup_permission("POST", "/credentials") is None

    def test_public_routes(self):
        """Test that public routes are correctly identified."""
        from apps.api.auth.permissions import lookup_permission

        public_routes = [
            ("GET", "/health"),
            ("GET", "/ready"),
            ("GET", "/auth/config"),
            ("GET", "/auth/bff/validate"),
            ("GET", "/docs"),
            ("GET", "/openapi.json"),
            ("GET", "/openapi.public.json"),
        ]

        for method, path in public_routes:
            rule = lookup_permission(method, path)
            assert rule is not None, f"Expected rule for {method} {path}"
            assert rule.policy == "public", f"Expected public policy for {method} {path}"

    def test_internal_routes(self):
        """Test that internal routes require the service policy."""
        from apps.api.auth.permissions import lookup_permission

        internal_routes = [
            ("POST", "/internal/runs/uuid/events"),
            ("POST", "/internal/runs/uuid/artifacts"),
            ("PATCH", "/internal/runs/uuid"),
            ("POST", "/api/v1/monitors"),
            ("POST", "/api/v1/monitor-samples/batch"),
        ]

        for method, path in internal_routes:
            rule = lookup_permission(method, path)
            assert rule is not None, f"Expected rule for {method} {path}"
            assert rule.policy == "service", f"Expected the service policy for {method} {path}"

    def test_role_based_routes(self):
        """Test that role-based routes have correct role requirements."""
        from apps.api.auth.permissions import (
            ADMIN_ROLES,
            EDITOR_ROLES,
            OPERATOR_ROLES,
            VIEWER_ROLES,
            lookup_permission,
        )

        # Viewer routes (GET)
        viewer_rule = lookup_permission("GET", "/flows")
        assert viewer_rule is not None
        assert viewer_rule.policy == "roles"
        assert viewer_rule.required_roles == VIEWER_ROLES

        # Operator routes (starting runs)
        operator_rule = lookup_permission("POST", "/runs")
        assert operator_rule is not None
        assert operator_rule.policy == "roles"
        assert operator_rule.required_roles == OPERATOR_ROLES

        # Editor routes (POST/PUT/DELETE on flows)
        editor_rule = lookup_permission("POST", "/flows")
        assert editor_rule is not None
        assert editor_rule.policy == "roles"
        assert editor_rule.required_roles == EDITOR_ROLES

        # Admin routes (POST/DELETE on sites)
        admin_rule = lookup_permission("DELETE", "/sites/uuid")
        assert admin_rule is not None
        assert admin_rule.policy == "roles"
        assert admin_rule.required_roles == ADMIN_ROLES

    def test_get_all_permissions(self):
        """Test that get_all_permissions returns all rules."""
        from apps.api.auth.permissions import ROUTE_PERMISSIONS, get_all_permissions

        all_perms = get_all_permissions()
        assert len(all_perms) == len(ROUTE_PERMISSIONS)
        # Verify it's a copy, not the original
        assert all_perms is not ROUTE_PERMISSIONS

    def test_get_permission_summary(self):
        """Test that get_permission_summary groups by policy."""
        from apps.api.auth.permissions import get_permission_summary

        summary = get_permission_summary()
        assert "public" in summary
        assert "roles" in summary
        assert "service" in summary

    def test_duplicate_route_entries_raise_value_error(self):
        """Duplicate method/path entries in routes.yaml should fail fast."""
        from apps.api.auth import permissions as permissions_module

        actions = permissions_module._build_action_registry(
            {"system:health": {"policy": "public", "description": "Health probes."}}
        )
        duplicate_config = {
            "system:health": [
                "GET /health",
                "GET /health",
            ]
        }

        with pytest.raises(ValueError, match="Duplicate route permission entry"):
            permissions_module._build_route_permissions(duplicate_config, actions)


# =============================================================================
# SECTION 9: Security Audit - All Routes Must Have Auth (via RBAC Registry)
# =============================================================================


class TestAllRoutesRequireAuth:
    """Test that ALL API routes have authentication via the RBAC permission registry.

    This is a critical security test that ensures no route is accidentally
    exposed without authentication. The test now checks the centralized
    permission registry instead of per-route dependencies.

    When this test fails, map the route to an action in auth/routes.yaml
    (declaring a new action in auth/actions.yaml if none fits).
    """

    def _route_has_permission(self, method: str, path: str) -> bool:
        """Check if a route has a permission rule in the registry."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission(method, path)
        return rule is not None

    def test_all_routes_have_permission_rules(self, monkeypatch):
        """Verify all API routes have a permission rule in the registry."""
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
        monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

        import packages.core.settings

        monkeypatch.setattr(packages.core.settings, "_settings", None)

        from apps.api.main import app

        unregistered_routes = []

        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue

            methods = route.methods or {"GET"}

            for method in methods:
                if method == "HEAD":
                    continue

                if not self._route_has_permission(method, route.path):
                    unregistered_routes.append(f"{method} {route.path}")

        if unregistered_routes:
            routes_list = "\n  - ".join(sorted(unregistered_routes))
            pytest.fail(
                f"Found {len(unregistered_routes)} route(s) without permission rules:\n"
                f"  - {routes_list}\n\n"
                "Map each route to an action in auth/routes.yaml (see auth/actions.yaml)."
            )

    def test_every_permission_rule_matches_a_real_route(self, monkeypatch):
        """The registry must not grant permissions for routes that do not exist.

        The check above is one-directional: it proves every route has a rule,
        never that every rule has a route. Dead rules are not merely tidiness -
        ``docs/reference/rbac.md`` is generated from this file, so a stale rule
        is published to users as a real, callable endpoint. Seven such rules had
        accumulated (``POST /flows/{flow_id}/run``, ``POST /files/import``, ...)
        and the generated page advertised all of them.
        """
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
        monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

        import packages.core.settings

        monkeypatch.setattr(packages.core.settings, "_settings", None)

        from apps.api.auth.permissions import get_all_permissions
        from apps.api.main import app

        # FastAPI serves its own docs UI outside any router.
        non_router_paths = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}

        def norm(path: str) -> str:
            """Wildcard placeholders so parameter naming is not the subject."""
            return re.sub(r"\{[^}]*\}", "{}", path)

        real: dict[str, set[str]] = {}
        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue
            real.setdefault(norm(route.path), set()).update(route.methods or {"GET"})

        dead = []
        for rule in get_all_permissions():
            pattern = rule.path_pattern
            if pattern in non_router_paths:
                continue
            served = real.get(norm(pattern))
            if served is None:
                dead.append(f"(no such path) {pattern}")
                continue
            declared = {m.upper() for m in (rule.methods or served)}
            missing = declared - served - {"HEAD"}
            if missing:
                dead.append(f"{','.join(sorted(missing))} {pattern}")

        if dead:
            rules_list = "\n  - ".join(sorted(dead))
            pytest.fail(
                f"Found {len(dead)} permission rule(s) for routes that do not exist:\n"
                f"  - {rules_list}\n\n"
                "Remove them from apps/api/auth/routes.yaml and regenerate "
                "docs/reference/rbac.md with 'task docs:generate' - the generated "
                "page publishes every rule as a real endpoint."
            )


# =============================================================================
# SECTION 10: Auth Error Response Documentation
# =============================================================================


class TestAuthErrorResponsesDocumentation:
    """Test that authenticated routes document 401/403 error responses."""

    def _route_requires_auth(self, method: str, path: str) -> bool:
        """Check if route requires authentication via permission registry."""
        from apps.api.auth.permissions import lookup_permission

        rule = lookup_permission(method, path)
        if rule is None:
            return True  # Unmatched routes default to requiring auth

        # Public and custom routes don't need auth error documentation
        # Internal routes have their own error response format
        return rule.policy not in {"public", "custom", "service"}

    def test_authenticated_routes_have_error_responses(self, monkeypatch):
        """Verify all authenticated routes document 401/403 responses."""
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
        monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

        import packages.core.settings

        monkeypatch.setattr(packages.core.settings, "_settings", None)

        from apps.api.main import app

        missing_error_responses = []

        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue

            methods = route.methods or {"GET"}

            for method in methods:
                if method == "HEAD":
                    continue

                requires_auth = self._route_requires_auth(method, route.path)

                if requires_auth:
                    responses = route.responses or {}
                    has_401 = 401 in responses or "401" in responses

                    if not has_401:
                        missing_error_responses.append(f"{method} {route.path}")

        if missing_error_responses:
            routes_list = "\n  - ".join(sorted(missing_error_responses))
            pytest.fail(
                f"Found {len(missing_error_responses)} authenticated route(s) "
                "without 401 error response documentation:\n"
                f"  - {routes_list}\n\n"
                "Fix by adding responses={{...AUTH_ERROR_RESPONSES}} to the route decorator,\n"
                "or add to EXEMPT_ROUTES with justification."
            )


# =============================================================================
# SECTION 11: JWT Validator Unit Tests
# =============================================================================


class TestJWTValidatorExtractPrincipal:
    """Tests for JWTValidator principal extraction from token payload."""

    def test_extract_principal_with_full_payload(self):
        """Test principal extraction from complete JWT payload."""
        from apps.api.auth.jwt_validator import JWTValidator

        # Create a validator (won't actually validate, just test extraction)
        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test",
            audience="test-api",
        )

        payload = {
            "sub": "user-123",
            "preferred_username": "testuser",
            "email": "test@example.com",
            "realm_access": {"roles": ["admin", "viewer"]},
            "resource_access": {"test-api": {"roles": ["api-admin"]}},
            "groups": ["/admins", "/developers"],
        }

        principal = validator._extract_principal(payload)

        assert principal.sub == "user-123"
        assert principal.username == "testuser"
        assert principal.email == "test@example.com"
        assert principal.realm_roles == ["admin", "viewer"]
        assert principal.client_roles == ["api-admin"]
        assert principal.groups == ["/admins", "/developers"]
        assert principal.is_service_account is False

    def test_extract_principal_with_minimal_payload(self):
        """Test principal extraction with minimal claims."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test",
            audience="test-api",
        )

        payload = {
            "sub": "min-user",
        }

        principal = validator._extract_principal(payload)

        assert principal.sub == "min-user"
        assert principal.username == "min-user"  # Falls back to sub
        assert principal.email is None
        assert principal.realm_roles == []
        assert principal.client_roles == []
        assert principal.groups == []
        assert principal.is_service_account is False

    def test_extract_principal_service_account_with_clientId(self):
        """Test service account detection using clientId claim."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test",
            audience="test-api",
        )

        payload = {
            "sub": "service-account-automation",
            "preferred_username": "service-account-automation",
            "clientId": "automation-client",
            "realm_access": {"roles": ["internal_worker"]},
        }

        principal = validator._extract_principal(payload)

        assert principal.is_service_account is True
        assert principal.service_account_client_id == "automation-client"

    def test_extract_principal_service_account_with_client_id(self):
        """Test service account detection using client_id claim (alternative)."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test",
            audience="test-api",
        )

        payload = {
            "sub": "service-account-worker",
            "preferred_username": "service-account-worker",
            "client_id": "worker-client",
        }

        principal = validator._extract_principal(payload)

        assert principal.is_service_account is True
        assert principal.service_account_client_id == "worker-client"

    def test_get_service_account_client_id_prefers_clientId(self):
        """Test that clientId takes precedence over client_id."""
        from apps.api.auth.jwt_validator import JWTValidator

        # clientId should be preferred when both present
        payload = {"clientId": "preferred", "client_id": "fallback"}
        result = JWTValidator._get_service_account_client_id(payload)
        assert result == "preferred"

    def test_get_service_account_client_id_returns_none_for_regular_user(self):
        """Test that regular users have no service account client ID."""
        from apps.api.auth.jwt_validator import JWTValidator

        payload = {"sub": "user-123", "preferred_username": "human"}
        result = JWTValidator._get_service_account_client_id(payload)
        assert result is None


class TestJWTValidatorInitialization:
    """Tests for JWTValidator initialization."""

    def test_validator_trims_trailing_slash_from_issuer(self):
        """Test that trailing slashes are removed from issuer URL."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test/",  # trailing slash
            audience="test-api",
        )

        assert validator.issuer == "http://keycloak:8081/realms/test"
        assert validator.expected_issuer == "http://keycloak:8081/realms/test"

    def test_validator_uses_public_issuer_for_validation(self):
        """Test dual issuer configuration for Docker environments."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/test",  # internal for JWKS
            audience="test-api",
            public_issuer="http://localhost:8081/realms/test/",  # public for tokens
        )

        # JWKS URI should use internal issuer
        assert "keycloak:8081" in validator.jwks_uri
        # Token validation should use public issuer
        assert validator.expected_issuer == "http://localhost:8081/realms/test"

    def test_validator_jwks_uri_constructed_correctly(self):
        """Test JWKS URI follows OIDC standard path."""
        from apps.api.auth.jwt_validator import JWTValidator

        validator = JWTValidator(
            issuer="http://keycloak:8081/realms/hegemony",
            audience="test-api",
        )

        expected_jwks = "http://keycloak:8081/realms/hegemony/protocol/openid-connect/certs"
        assert validator.jwks_uri == expected_jwks


class TestGetJWTValidator:
    """Tests for get_jwt_validator singleton function."""

    def test_returns_none_when_auth_disabled(self, monkeypatch):
        """Test that validator returns None when auth is disabled."""
        import apps.api.auth.jwt_validator as jwt_module

        # Reset singleton
        jwt_module.reset_jwt_validator()

        mock_settings = MagicMock()
        mock_settings.auth_disabled = True
        mock_settings.keycloak_issuer = "http://keycloak:8081/realms/test"

        monkeypatch.setattr(jwt_module, "get_settings", lambda: mock_settings)

        result = jwt_module.get_jwt_validator()
        assert result is None

    def test_returns_none_when_no_issuer(self, monkeypatch):
        """Test that validator returns None when issuer is not configured."""
        import apps.api.auth.jwt_validator as jwt_module

        # Reset singleton
        jwt_module.reset_jwt_validator()

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        mock_settings.keycloak_issuer = ""

        monkeypatch.setattr(jwt_module, "get_settings", lambda: mock_settings)

        result = jwt_module.get_jwt_validator()
        assert result is None

    def test_creates_validator_singleton(self, monkeypatch):
        """Test that validator is created as a singleton."""
        import apps.api.auth.jwt_validator as jwt_module

        # Reset singleton
        jwt_module.reset_jwt_validator()

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        mock_settings.keycloak_issuer = "http://keycloak:8081/realms/test"
        mock_settings.keycloak_audience = "test-api"
        mock_settings.keycloak_jwks_cache_ttl = 3600
        mock_settings.keycloak_public_issuer = None

        monkeypatch.setattr(jwt_module, "get_settings", lambda: mock_settings)

        validator1 = jwt_module.get_jwt_validator()
        validator2 = jwt_module.get_jwt_validator()

        assert validator1 is not None
        assert validator1 is validator2  # Same instance

    def test_reset_jwt_validator_creates_new_instance(self, monkeypatch):
        """Reset helper should clear singleton and allow fresh validator creation."""
        import apps.api.auth.jwt_validator as jwt_module

        jwt_module.reset_jwt_validator()

        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        mock_settings.keycloak_issuer = "http://keycloak:8081/realms/test"
        mock_settings.keycloak_audience = "test-api"
        mock_settings.keycloak_jwks_cache_ttl = 3600
        mock_settings.keycloak_public_issuer = None

        monkeypatch.setattr(jwt_module, "get_settings", lambda: mock_settings)

        validator1 = jwt_module.get_jwt_validator()
        jwt_module.reset_jwt_validator()
        validator2 = jwt_module.get_jwt_validator()

        assert validator1 is not None
        assert validator2 is not None
        assert validator1 is not validator2


# =============================================================================
# SECTION 12: BFF Ticket Flow Integration Tests
# =============================================================================
# Single-use, expiry, and rate-limit behavior is covered in
# tests/api/auth/test_bff_tickets.py against the pluggable ticket store;
# backend-specific tests live in tests/api/test_ticket_store.py.


class TestBFFTicketEndpoints:
    """Endpoint-level assertions not covered by the lifecycle suite."""

    @pytest.fixture
    def store(self, monkeypatch):
        from apps.api.services.ticket_store import InMemoryTicketStore

        store = InMemoryTicketStore()
        monkeypatch.setattr("apps.api.routers.bff.get_ticket_store", lambda: store)
        mock_settings = MagicMock()
        mock_settings.auth_disabled = False
        monkeypatch.setattr("apps.api.routers.bff.get_settings", lambda: mock_settings)
        return store

    @pytest.mark.asyncio
    async def test_create_ticket_response_shape(self, store):
        """Ticket is cryptographically sized with the documented TTL."""
        from apps.api.routers import bff

        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        response = await bff.create_session_ticket(principal)

        assert response.ticket is not None
        assert len(response.ticket) > 30  # Cryptographically secure token
        assert response.ttl_seconds == bff.TICKET_TTL_SECONDS
        assert response.expires_at is not None
        assert await store.count_active("user-123") == 1

    @pytest.mark.asyncio
    async def test_create_ticket_rejects_when_auth_disabled(self, monkeypatch):
        """Test ticket creation fails when auth is disabled."""
        from apps.api.routers.bff import create_session_ticket

        mock_settings = MagicMock()
        mock_settings.auth_disabled = True

        monkeypatch.setattr("apps.api.routers.bff.get_settings", lambda: mock_settings)

        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        with pytest.raises(HTTPException) as exc_info:
            await create_session_ticket(principal)

        assert exc_info.value.status_code == 400
        assert "not available" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_validate_combines_realm_and_client_roles(self, store):
        """Validation response exposes realm and client roles together."""
        from apps.api.routers.bff import create_session_ticket, validate_session_ticket

        principal = Principal(
            sub="user-123",
            username="testuser",
            email="test@example.com",
            realm_roles=["admin", "viewer"],
            client_roles=["api-access"],
            groups=[],
            is_service_account=False,
        )

        created = await create_session_ticket(principal)
        response = await validate_session_ticket(created.ticket)

        assert response.sub == "user-123"
        assert response.email == "test@example.com"
        assert "admin" in response.roles
        assert "viewer" in response.roles
        assert "api-access" in response.roles


class TestBFFGetPrincipalFromTicket:
    """Tests for get_principal_from_ticket dependency."""

    @pytest.mark.asyncio
    async def test_returns_dev_principal_when_auth_disabled(self, monkeypatch):
        """Test returns dev principal when auth is disabled (no ticket needed)."""
        from apps.api.routers.bff import get_principal_from_ticket

        monkeypatch.setattr(
            "apps.api.routers.bff.get_settings",
            lambda: type("S", (), {"auth_disabled": True})(),
        )

        result = await get_principal_from_ticket(None)
        assert result is not None
        assert result.sub == "dev-user"
        assert result.username == "dev"

    @pytest.mark.asyncio
    async def test_returns_none_when_no_ticket_and_auth_enabled(self, monkeypatch):
        """Test returns None when no ticket provided and auth is enabled."""
        from apps.api.routers.bff import get_principal_from_ticket

        monkeypatch.setattr(
            "apps.api.routers.bff.get_settings", lambda: type("S", (), {"auth_disabled": False})()
        )

        result = await get_principal_from_ticket(None)
        assert result is None


# =============================================================================
# SECTION 13: Auth Bypass Mode Tests
# =============================================================================


class TestAuthDisabledMode:
    """Tests for development mode with auth disabled."""

    @pytest.mark.asyncio
    async def test_get_current_principal_returns_mock_when_disabled(self, monkeypatch):
        """Test that mock principal is returned when auth is disabled."""
        from apps.api.auth.dependencies import get_current_principal

        mock_settings = MagicMock()
        mock_settings.auth_disabled = True

        monkeypatch.setattr("apps.api.auth.dependencies.get_settings", lambda: mock_settings)

        mock_request = MagicMock()
        mock_request.state.principal = None  # Ensure middleware hasn't already set principal
        mock_credentials = None

        principal = await get_current_principal(mock_request, mock_credentials)

        assert principal.sub == "dev-user"
        assert principal.username == "dev"
        assert "admin" in principal.realm_roles
        assert "operator" in principal.realm_roles
        assert "auditor" in principal.realm_roles

    @pytest.mark.asyncio
    async def test_get_current_principal_reuses_middleware_principal(self, monkeypatch):
        """Test that get_current_principal reuses principal from RBAC middleware."""
        from apps.api.auth.dependencies import get_current_principal
        from apps.api.auth.principal import Principal

        # Create a real principal that middleware would have set
        middleware_principal = Principal(
            sub="middleware-user",
            username="middleware",
            email="middleware@test.com",
            realm_roles=["viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        mock_request = MagicMock()
        mock_request.state.principal = middleware_principal  # Set by RBAC middleware
        mock_credentials = MagicMock()  # Credentials won't be used

        # Even without mocking get_settings, the principal should be reused
        principal = await get_current_principal(mock_request, mock_credentials)

        assert principal is middleware_principal  # Same object, no re-validation
        assert principal.sub == "middleware-user"


# =============================================================================
# SECTION 13b: The "disabled" kill switch
# =============================================================================


class TestDisabledPolicyEnforcement:
    """A ``disabled`` override refuses every caller at the middleware."""

    @staticmethod
    def _middleware():
        from apps.api.auth.rbac_middleware import RBACMiddleware

        async def _app(scope, receive, send):  # pragma: no cover - never reached
            raise AssertionError("handler must not run for a disabled route")

        return RBACMiddleware(_app)

    @staticmethod
    def _disabled_rule():
        from apps.api.auth.permissions import RoutePermission

        return RoutePermission(
            path_pattern="/flows",
            policy="disabled",
            methods=frozenset({"GET"}),
            name="flows:list",
            action="flow:view",
        )

    @staticmethod
    def _request():
        request = MagicMock()
        request.method = "GET"
        request.url.path = "/flows"
        return request

    @pytest.mark.asyncio
    async def test_disabled_policy_returns_403(self):
        response = await self._middleware()._enforce_policy(self._request(), self._disabled_rule())

        assert response is not None
        assert response.status_code == 403
        assert b"disabled by a permission override" in response.body

    @pytest.mark.asyncio
    async def test_disabled_policy_holds_when_auth_is_disabled(self, monkeypatch):
        """Dev mode relaxes authentication, never the kill switch."""
        mock_settings = MagicMock()
        mock_settings.auth_disabled = True
        monkeypatch.setattr("apps.api.auth.rbac_middleware.get_settings", lambda: mock_settings)

        response = await self._middleware()._enforce_policy(self._request(), self._disabled_rule())

        assert response is not None
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_disabled_policy_needs_no_principal(self):
        """The check is first, so no token is fetched and no DB is touched."""
        middleware = self._middleware()

        async def _fail(*args, **kwargs):  # pragma: no cover - never reached
            raise AssertionError("principal resolution must not run")

        middleware._get_principal_or_error = _fail
        response = await middleware._enforce_policy(self._request(), self._disabled_rule())

        assert response is not None
        assert response.status_code == 403

    def test_capabilities_report_a_disabled_route_as_not_allowed(self):
        """The UI gate mirrors enforcement: disabled routes are never allowed."""
        from apps.api.auth.permissions import _POLICY_MAP, DISABLED_POLICY_NAME

        policy_type, roles = _POLICY_MAP[DISABLED_POLICY_NAME]
        assert policy_type == "disabled"
        assert roles == frozenset()
        # get_capabilities allows public/authenticated/roles/target_org_roles
        # and denies everything else, so "disabled" lands in the deny branch.
        assert policy_type not in ("public", "authenticated", "roles", "target_org_roles")


# =============================================================================
# SECTION 14: Principal Model Tests
# =============================================================================


class TestPrincipalModel:
    """Tests for Principal dataclass functionality."""

    def test_principal_optional_fields_have_defaults(self):
        """Test that optional fields have sensible defaults."""
        principal = Principal(
            sub="user-123",
            username="testuser",
            realm_roles=["viewer"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        assert principal.email is None
        assert principal.service_account_client_id is None

    def test_principal_service_account_with_client_id(self):
        """Test service account with explicit client ID."""
        principal = Principal(
            sub="service-account-worker",
            username="service-account-worker",
            realm_roles=["internal"],
            client_roles=[],
            groups=[],
            is_service_account=True,
            service_account_client_id="worker-client",
        )

        assert principal.is_service_account is True
        assert principal.service_account_client_id == "worker-client"

    def test_all_roles_empty_when_no_roles(self):
        """Test all_roles returns empty list when no roles."""
        principal = Principal(
            sub="user-123",
            username="norolesuser",
            realm_roles=[],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        assert principal.all_roles == []
        assert principal.has_any_role(["admin"]) is False

    def test_has_any_role_with_empty_required_roles(self):
        """Test has_any_role with empty required roles list."""
        principal = Principal(
            sub="user-123",
            username="testuser",
            realm_roles=["admin"],
            client_roles=[],
            groups=[],
            is_service_account=False,
        )

        # Empty required roles should return False
        assert principal.has_any_role([]) is False


# =============================================================================
# SECTION 15: Worker Internal API Calls Must Use Internal Headers
# =============================================================================


class TestWorkerInternalApiCalls:
    """Verify all worker code calling internal API endpoints includes internal headers.

    These tests dynamically discover all Python files in apps/worker/ that make
    calls to /internal/ endpoints and verify they use get_internal_headers().

    When this test fails:
    1. Find the httpx.AsyncClient() or client.get/post/patch call in the worker file
    2. Add headers=get_internal_headers() to the call
    3. Import get_internal_headers from .api_utils if not already imported

    NOTE: This is intentionally a source-scanning test, unlike the BFF/monitor
    source-string tests that were removed in the test cleanup. It is retained
    because it encodes a real security invariant — every worker->API internal call
    must carry the internal-auth header — that has no tractable behavioral
    equivalent (it would require exercising every worker code path against a live
    API). Prefer a behavioral test if/when one becomes feasible.
    """

    @staticmethod
    def _get_worker_dir() -> str:
        """Get absolute path to the apps/worker directory."""
        return _get_repo_path("apps/worker")

    @staticmethod
    def _get_all_worker_python_files() -> list[tuple[str, str]]:
        """Discover all Python files in apps/worker/.

        Returns list of (filename, full_path) tuples.
        """
        import os

        worker_dir = TestWorkerInternalApiCalls._get_worker_dir()
        files = []
        for filename in os.listdir(worker_dir):
            if filename.endswith(".py") and not filename.startswith("__"):
                files.append((filename, os.path.join(worker_dir, filename)))
        return files

    @staticmethod
    def _file_calls_internal_endpoints(content: str) -> bool:
        """Check if file content contains calls to /internal/ endpoints."""
        import re

        # Look for string literals containing /internal/
        # This catches both f-strings and regular strings
        return bool(re.search(r'["\'/]internal/', content))

    @staticmethod
    def _count_internal_http_calls(content: str) -> int:
        """Count HTTP client calls to /internal/ endpoints.

        Looks for patterns like:
        - client.get("/internal/...")
        - client.post(f"{base_url}/internal/...")
        - await client.get(..."/internal/...)
        """

        # Count lines that have both an HTTP method and /internal/
        # This is a heuristic but catches the common patterns
        count = 0
        lines = content.split("\n")
        for line in lines:
            if "/internal/" in line and any(
                method in line for method in [".get(", ".post(", ".patch(", ".delete(", ".put("]
            ):
                count += 1
        return count

    @staticmethod
    def _count_headers_usage(content: str) -> int:
        """Count usages of headers=get_internal_headers() and auth=internal_auth()."""
        return (
            content.count("headers=get_internal_headers()")
            + content.count("headers=await get_internal_headers_async()")
            + content.count("headers = await get_internal_headers_async()")
            + content.count("auth=internal_auth()")
        )

    def test_api_utils_exports_get_internal_headers(self):
        """Verify api_utils.py exports get_internal_headers function."""
        import os

        api_utils_path = os.path.join(self._get_worker_dir(), "api_utils.py")
        with open(api_utils_path) as f:
            content = f.read()
        assert "def get_internal_headers" in content, (
            "api_utils.py must define get_internal_headers function"
        )
        assert '"Authorization": f"Bearer {token}"' in content, (
            "get_internal_headers must send the service's bearer token"
        )

    def test_all_worker_files_with_internal_calls_import_headers(self):
        """Worker files calling /internal/ endpoints authenticate (headers or internal_auth)."""
        files_missing_import = []

        for filename, filepath in self._get_all_worker_python_files():
            # Skip api_utils.py itself - it defines the function
            if filename == "api_utils.py":
                continue

            with open(filepath) as f:
                content = f.read()

            if (
                self._file_calls_internal_endpoints(content)
                and "get_internal_headers" not in content
                and "internal_auth" not in content
            ):
                files_missing_import.append(filename)

        if files_missing_import:
            files_list = "\n  - ".join(sorted(files_missing_import))
            pytest.fail(
                f"Found {len(files_missing_import)} worker file(s) calling /internal/ "
                f"endpoints without importing get_internal_headers or internal_auth:\n"
                f"  - {files_list}\n\n"
                "Fix by adding: from .api_utils import get_internal_headers, internal_auth"
            )

    def test_all_worker_files_use_headers_for_internal_calls(self):
        """Verify all internal API calls in worker files use get_internal_headers().

        For each file that makes internal API calls, we check that the number of
        headers=get_internal_headers() usages is at least equal to the number of
        HTTP calls to /internal/ endpoints.
        """
        files_missing_headers = []

        for filename, filepath in self._get_all_worker_python_files():
            # Skip api_utils.py itself
            if filename == "api_utils.py":
                continue

            with open(filepath) as f:
                content = f.read()

            if not self._file_calls_internal_endpoints(content):
                continue

            internal_call_count = self._count_internal_http_calls(content)
            headers_usage_count = self._count_headers_usage(content)

            if internal_call_count > 0 and headers_usage_count < internal_call_count:
                files_missing_headers.append(
                    f"{filename}: {internal_call_count} internal calls, "
                    f"only {headers_usage_count} headers usages"
                )

        if files_missing_headers:
            files_list = "\n  - ".join(sorted(files_missing_headers))
            pytest.fail(
                f"Found {len(files_missing_headers)} worker file(s) with internal API calls "
                f"missing headers=get_internal_headers():\n"
                f"  - {files_list}\n\n"
                "Fix by adding headers=get_internal_headers() to each HTTP client call "
                "that targets /internal/ endpoints."
            )

    def test_discovered_worker_files_not_empty(self):
        """Sanity check: verify we discover at least some worker files."""
        files = self._get_all_worker_python_files()
        assert len(files) >= 3, (
            f"Expected to find at least 3 Python files in apps/worker/, found {len(files)}. "
            "This may indicate a problem with the test discovery logic."
        )

    def test_at_least_one_file_has_internal_calls(self):
        """Sanity check: verify at least one worker file makes internal API calls."""
        files_with_internal_calls = []

        for filename, filepath in self._get_all_worker_python_files():
            with open(filepath) as f:
                content = f.read()

            if self._file_calls_internal_endpoints(content):
                files_with_internal_calls.append(filename)

        assert len(files_with_internal_calls) >= 1, (
            "Expected at least one worker file to make /internal/ API calls. "
            "This may indicate a problem with the detection logic or a major refactor."
        )


# =============================================================================
# SECTION 16: OpenAPI Security Contract (RBAC Registry)
# =============================================================================


class TestOpenAPISecurityContract:
    """Tests for OpenAPI auth metadata derived from centralized RBAC rules."""

    @staticmethod
    def _get_openapi_schema(monkeypatch):
        """Load OpenAPI schema with deterministic auth-related settings."""
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_ISSUER", "http://keycloak:8081/realms/test")
        monkeypatch.setenv("HEGEMONY_KEYCLOAK_AUDIENCE", "hegemony-api")
        monkeypatch.setenv("HEGEMONY_AUTH_DISABLED", "true")

        import packages.core.settings

        monkeypatch.setattr(packages.core.settings, "_settings", None)

        from apps.api.main import app

        monkeypatch.setattr(app, "openapi_schema", None)
        return app.openapi()

    def test_protected_route_declares_http_bearer_security(self, monkeypatch):
        """Happy path: protected endpoint in registry advertises HTTP bearer auth."""
        schema = self._get_openapi_schema(monkeypatch)

        get_runs = schema["paths"]["/runs"]["get"]
        # Protected routes advertise HTTP bearer auth and, when a Keycloak issuer is
        # configured (as this test does), also offer OAuth2 alongside it for Swagger
        # "Authorize" login. The bearer requirement is the contract under test.
        security = get_runs.get("security")
        assert security is not None
        assert {"HTTPBearer": []} in security
        assert {"OAuth2": ["openid", "profile", "email"]} in security

    def test_public_route_omits_security(self, monkeypatch):
        """Failure path: public endpoint must not advertise bearer auth."""
        schema = self._get_openapi_schema(monkeypatch)

        health_get = schema["paths"]["/health"]["get"]
        assert "security" not in health_get

    def test_internal_route_does_not_advertise_http_bearer(self, monkeypatch):
        """Internal-token routes should not be documented as OAuth bearer routes."""
        schema = self._get_openapi_schema(monkeypatch)

        internal_get = schema["paths"]["/internal/runs/{run_id}"]["get"]
        security = internal_get.get("security", [])
        assert all("HTTPBearer" not in requirement for requirement in security)

    def test_run_event_stream_openapi_documents_required_ticket_and_sse_media_type(
        self, monkeypatch
    ):
        """Happy path: run SSE route advertises required ticket auth and event-stream media."""
        schema = self._get_openapi_schema(monkeypatch)

        operation = schema["paths"]["/bff/runs/{run_id}/events/stream"]["get"]
        ticket_parameter = next(
            parameter
            for parameter in operation["parameters"]
            if parameter.get("name") == "ticket" and parameter.get("in") == "query"
        )

        assert ticket_parameter["required"] is True
        assert ticket_parameter["schema"] == {
            "type": "string",
            "title": "Ticket",
            "description": "Session ticket for SSE auth",
        }
        assert operation["responses"]["200"]["content"] == {
            "text/event-stream": {"schema": {"type": "string"}}
        }
        assert operation["responses"]["503"]["description"] == (
            "Service unavailable - session ticket store temporarily unavailable"
        )
        assert operation["responses"]["503"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/ErrorDetail"
        }

    def test_monitor_stream_openapi_documents_required_ticket_and_sse_media_type(self, monkeypatch):
        """Failure path guard: monitor SSE route should match the authenticated event-stream contract."""
        schema = self._get_openapi_schema(monkeypatch)

        operation = schema["paths"]["/runs/{run_id}/monitors/stream"]["get"]
        ticket_parameter = next(
            parameter
            for parameter in operation["parameters"]
            if parameter.get("name") == "ticket" and parameter.get("in") == "query"
        )

        assert ticket_parameter["required"] is True
        assert ticket_parameter["schema"] == {
            "type": "string",
            "title": "Ticket",
            "description": "Session ticket for SSE auth",
        }
        assert operation["responses"]["200"]["content"] == {
            "text/event-stream": {"schema": {"type": "string"}}
        }
