# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""JWT validation using Keycloak JWKS endpoint.

Implements secure token validation following OIDC best practices:
- Signature verification using JWKS
- Issuer (iss) validation
- Audience (aud) validation
- Expiration (exp) validation with clock skew tolerance
"""

import logging
import threading
from typing import Any

import jwt
from jwt import PyJWKClient

from packages.core import get_settings

from .principal import Principal

logger = logging.getLogger(__name__)

# Lock for thread-safe singleton initialization
_jwt_validator_lock = threading.Lock()


def _claim_values(value: Any) -> list[str]:
    """A group claim's values: a list of strings, or one string for a single group.

    Anything else (absent, a number, an object) is no groups, so a token that
    carries the claim in an unexpected shape grants no IdP membership.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def _is_platform_service(claims: dict[str, Any]) -> bool:
    """Whether the token was issued to the worker's or the scheduler's client."""
    settings = get_settings()
    clients = {settings.worker_client_id, settings.scheduler_client_id} - {""}
    return claims.get("azp") in clients


class JWTValidator:
    """Validates Keycloak JWT access tokens using JWKS.

    Caches JWKS keys for performance (configurable TTL).
    Thread-safe singleton (initialized on first access via get_jwt_validator).

    Supports dual issuer configuration for Docker environments where:
    - API fetches JWKS from internal URL (keycloak:8081)
    - Tokens are issued with public URL (localhost:8081)
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        jwks_cache_ttl: int = 3600,
        public_issuer: str | None = None,
    ):
        """Initialize JWT validator.

        Args:
            issuer: Internal issuer URL for JWKS fetch (e.g., http://keycloak:8081/realms/hegemony)
            audience: Expected audience claim
            jwks_cache_ttl: JWKS cache TTL in seconds
            public_issuer: Optional public issuer URL for token iss validation
                          (e.g., http://localhost:8081/realms/hegemony)
        """
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.jwks_cache_ttl = jwks_cache_ttl
        # If public_issuer is set, use it for token validation; otherwise use internal issuer
        self.expected_issuer = public_issuer.rstrip("/") if public_issuer else self.issuer

        # JWKS endpoint (standard OIDC path) - use internal issuer for fetching
        self.jwks_uri = f"{self.issuer}/protocol/openid-connect/certs"

        # PyJWKClient handles key caching and rotation
        self._jwks_client = PyJWKClient(
            self.jwks_uri,
            cache_jwk_set=True,
            lifespan=jwks_cache_ttl,
        )

        logger.info(
            f"JWT validator initialized: issuer={self.issuer}, "
            f"expected_issuer={self.expected_issuer}, audience={self.audience}"
        )

    def validate_token(self, token: str) -> Principal:
        """Validate JWT access token and extract Principal.

        Args:
            token: JWT access token string

        Returns:
            Principal object with identity and roles

        Raises:
            jwt.InvalidTokenError: Token validation failed
            jwt.ExpiredSignatureError: Token has expired
            jwt.InvalidAudienceError: Invalid audience claim
            jwt.InvalidIssuerError: Invalid issuer claim
        """
        try:
            # Fetch signing key from JWKS
            signing_key = self._jwks_client.get_signing_key_from_jwt(token)

            # Decode and validate token
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.expected_issuer,
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_aud": True,
                    "verify_iss": True,
                    "require": ["exp", "iat", "sub"],
                },
                leeway=30,  # 30 second clock skew tolerance
            )
            if _is_platform_service(payload):
                # A worker's or the scheduler's token is no user's: it is good
                # on the internal routes only, even where both issuers agree.
                raise jwt.exceptions.InvalidTokenError("a platform service token is not a user's")

            return self._extract_principal(payload)

        except jwt.exceptions.ExpiredSignatureError:
            logger.warning("Token expired")
            raise
        except jwt.exceptions.InvalidAudienceError:
            logger.warning(f"Invalid audience, expected: {self.audience}")
            raise
        except jwt.exceptions.InvalidIssuerError:
            logger.warning(f"Invalid issuer, expected: {self.expected_issuer}")
            raise
        except jwt.exceptions.InvalidTokenError as e:
            logger.warning(f"Token validation failed: {e}")
            raise

    def validate_service_token(self, token: str) -> dict[str, Any]:
        """Validate a platform service's client-credentials token; return its claims.

        Same signature, audience and expiry checks as :meth:`validate_token`.
        The issuer may be either of the realm's two addresses: a service asks
        Keycloak for its token at the internal address (``keycloak:8081``), and
        Keycloak names the address it was asked at as the issuer, while browser
        tokens carry the public one. Both are the same realm, signed with the
        same keys from the same JWKS endpoint.

        Which service it is, is left to the caller (``service_identity``).
        """
        signing_key = self._jwks_client.get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=self.audience,
            issuer=[self.issuer, self.expected_issuer],
            options={
                "verify_signature": True,
                "verify_exp": True,
                "verify_aud": True,
                "verify_iss": True,
                "require": ["exp", "iat", "sub", "azp"],
            },
            leeway=30,
        )

    @staticmethod
    def _get_service_account_client_id(payload: dict[str, Any]) -> str | None:
        """Extract service account client ID from token payload.

        Keycloak uses 'clientId' in some contexts and 'client_id' in others.

        Args:
            payload: Decoded JWT payload

        Returns:
            Client ID if this is a service account token, None otherwise
        """
        return payload.get("clientId") or payload.get("client_id")

    def _extract_principal(self, payload: dict[str, Any]) -> Principal:
        """Extract Principal from validated JWT payload.

        Args:
            payload: Decoded JWT payload

        Returns:
            Principal with identity and roles
        """
        # Extract basic identity
        sub = payload.get("sub", "")
        username = payload.get("preferred_username", payload.get("sub", ""))
        email = payload.get("email")

        # Extract realm roles
        realm_access = payload.get("realm_access", {})
        realm_roles = realm_access.get("roles", [])

        # Extract client roles for our audience
        resource_access = payload.get("resource_access", {})
        client_resource = resource_access.get(self.audience, {})
        client_roles = client_resource.get("roles", [])

        # The caller's IdP groups, from the claim HEGEMONY_ORG_IDP_GROUP_CLAIM
        # names (Keycloak's own is ``groups``). Read per token, so a change
        # under Settings -> Platform Configuration applies at once.
        groups = _claim_values(payload.get(get_settings().org_idp_group_claim))

        # Check if service account
        service_account_client_id = self._get_service_account_client_id(payload)
        is_service_account = service_account_client_id is not None

        # When the person last signed in (step-up authentication). A bool is
        # an int in Python, and anything but a number is no sign-in time.
        auth_time = payload.get("auth_time")
        if isinstance(auth_time, bool) or not isinstance(auth_time, int | float):
            auth_time = None

        return Principal(
            sub=sub,
            username=username,
            email=email,
            realm_roles=realm_roles,
            client_roles=client_roles,
            groups=groups,
            is_service_account=is_service_account,
            service_account_client_id=service_account_client_id,
            auth_time=int(auth_time) if auth_time is not None else None,
        )


# Singleton validator instance
_jwt_validator: JWTValidator | None = None


def reset_jwt_validator() -> None:
    """Reset JWT validator singleton (tests only)."""
    global _jwt_validator
    with _jwt_validator_lock:
        _jwt_validator = None


def get_jwt_validator() -> JWTValidator | None:
    """Get singleton JWT validator instance.

    Returns None if Keycloak is not configured (auth disabled mode).
    Thread-safe initialization using double-checked locking.
    """
    global _jwt_validator

    settings = get_settings()

    # If auth disabled or no issuer configured, return None
    if settings.auth_disabled or not settings.keycloak_issuer:
        return None

    if _jwt_validator is None:
        with _jwt_validator_lock:
            # Double-check after acquiring lock
            if _jwt_validator is None:
                _jwt_validator = JWTValidator(
                    issuer=settings.keycloak_issuer,
                    audience=settings.keycloak_audience,
                    jwks_cache_ttl=settings.keycloak_jwks_cache_ttl,
                    public_issuer=settings.keycloak_public_issuer or None,
                )

    return _jwt_validator
