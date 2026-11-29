# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Which platform service calls an internal route, and what it may call.

The worker and the scheduler each log in to Keycloak with their own
confidential client (OAuth 2.0 client credentials) and send the access token
as ``Authorization: Bearer``. The token's authorized party (``azp``) names the
client, and the client names the kind of service. Nothing the request says
about itself is trusted for this.

Each kind may call only the internal routes ``internal_access.yaml`` lists
for it: an allow-list per route, so a new internal route is refused to every
service until someone says who may call it. Today:

- the scheduler: the routes of ``internal:scheduler`` and
  ``internal:platform_configuration``;
- a worker: every other internal route, and the platform configuration.

Any other Keycloak client, a person's token included, is refused on every
internal route, even one of the platform's own service accounts such as
``hegemony-automation``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, get_args

import jwt
import yaml
from jwt import PyJWKClientConnectionError, PyJWKClientError, PyJWKSetError

from packages.core import get_settings

from .jwt_validator import get_jwt_validator

logger = logging.getLogger(__name__)

ServiceKind = Literal["worker", "scheduler"]
SERVICE_KINDS: frozenset[str] = frozenset(get_args(ServiceKind))

_INTERNAL_ACCESS_YAML = Path(__file__).parent / "internal_access.yaml"


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that refuses a key given twice in one mapping.

    PyYAML keeps the last of two equal keys; for an allow-list that would let
    a second entry for a route silently replace the first.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError(f"internal_access.yaml: {key!r} is listed twice")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@lru_cache(maxsize=1)
def internal_route_access() -> dict[tuple[str, str], frozenset[ServiceKind]]:
    """``internal_access.yaml``: (method, path pattern) -> the kinds that may call it."""
    loader = _UniqueKeyLoader(_INTERNAL_ACCESS_YAML.read_text(encoding="utf-8"))
    try:
        raw = loader.get_single_data()
    finally:
        loader.dispose()
    if not isinstance(raw, dict):
        raise ValueError("internal_access.yaml must map routes to lists of service kinds")
    access: dict[tuple[str, str], frozenset[ServiceKind]] = {}
    for entry, kinds in raw.items():
        method, _, path = str(entry).partition(" ")
        if not path or "," in method or method != method.upper():
            raise ValueError(f"internal_access.yaml: {entry!r} is not 'METHOD /path'")
        if not isinstance(kinds, list) or not set(kinds) <= SERVICE_KINDS:
            raise ValueError(
                f"internal_access.yaml: {entry!r} must list kinds from {sorted(SERVICE_KINDS)}"
            )
        access[(method, path)] = frozenset(kinds)
    return access


@dataclass(frozen=True)
class ServiceIdentity:
    """A platform service, proven by its Keycloak token."""

    kind: ServiceKind
    #: The Keycloak client it logged in with.
    client_id: str
    #: The Keycloak subject of the client's service account.
    subject: str

    @property
    def actor_sub(self) -> str:
        """The actor recorded for this service in the audit log."""
        return f"service:{self.kind}"


class ServiceAuthUnavailable(Exception):
    """Keycloak is not configured or cannot be reached: answer 503, not 401."""


class ServiceTokenRejected(Exception):
    """The token proves no platform service. ``reason`` goes to the audit log."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _client_id_claim(claims: dict[str, Any]) -> str | None:
    # Keycloak puts the client of a service account in ``client_id``; older
    # releases used ``clientId``. A person's token carries neither.
    value = claims.get("client_id") or claims.get("clientId")
    return value if isinstance(value, str) else None


def service_kind_of_client(client_id: str) -> ServiceKind | None:
    """The kind of service a Keycloak client stands for, or None."""
    settings = get_settings()
    if client_id and client_id == settings.worker_client_id:
        return "worker"
    if client_id and client_id == settings.scheduler_client_id:
        return "scheduler"
    return None


def identify_service(token: str) -> ServiceIdentity:
    """The platform service a bearer token proves.

    Raises :class:`ServiceAuthUnavailable` when the token cannot be checked
    at all, and :class:`ServiceTokenRejected` when it proves no service.
    """
    validator = get_jwt_validator()
    if validator is None:
        raise ServiceAuthUnavailable("Keycloak is not configured")
    try:
        claims = validator.validate_service_token(token)
    except PyJWKClientError as exc:
        # A key id the realm does not publish (after one JWKS refresh) is the
        # token's fault: a 401. Anything else the JWKS client raises, a
        # connection failure or a key set it cannot use, is the realm's: 503.
        if not isinstance(exc, PyJWKClientConnectionError) and str(exc).startswith(
            "Unable to find a signing key"
        ):
            raise ServiceTokenRejected("service_token_invalid", "Invalid service token") from exc
        logger.error("JWKS fetch failed while checking a service: %s", type(exc).__name__)
        raise ServiceAuthUnavailable("Keycloak cannot be reached") from exc
    except PyJWKSetError as exc:
        # The realm published a key set with no usable key (``{"keys": []}``):
        # no token could be checked, so the realm's fault, a 503.
        logger.error("Keycloak's key set holds no usable key: %s", type(exc).__name__)
        raise ServiceAuthUnavailable("Keycloak publishes no usable signing key") from exc
    except jwt.exceptions.ExpiredSignatureError as exc:
        raise ServiceTokenRejected("service_token_expired", "Service token expired") from exc
    except jwt.exceptions.InvalidTokenError as exc:
        # The error type only: the library message may quote what was presented.
        logger.warning("Service caller refused: %s", type(exc).__name__)
        raise ServiceTokenRejected("service_token_invalid", "Invalid service token") from exc

    azp = claims.get("azp")
    if not isinstance(azp, str) or _client_id_claim(claims) != azp:
        # A person's token, or one the client did not get for itself.
        raise ServiceTokenRejected(
            "service_token_not_service_account", "Not a platform service token"
        )
    kind = service_kind_of_client(azp)
    if kind is None:
        raise ServiceTokenRejected("service_client_unknown", "Not a platform service token")
    return ServiceIdentity(kind=kind, client_id=azp, subject=str(claims.get("sub", "")))


def service_may_call(kind: ServiceKind, method: str, path_pattern: str) -> bool:
    """Whether a service of this kind may call this route (``routes.yaml`` pattern).

    Fails closed: a route ``internal_access.yaml`` does not list is refused
    to every service.
    """
    return kind in internal_route_access().get((method.upper(), path_pattern), frozenset())
