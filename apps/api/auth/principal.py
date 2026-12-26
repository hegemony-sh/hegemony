# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Principal model representing the authenticated user/service account."""

from dataclasses import dataclass, field


@dataclass
class Principal:
    """Represents an authenticated identity (user or service account).

    Extracted from Keycloak JWT access tokens.
    Contains identity info and roles for authorization decisions.
    """

    # User identifier (from `sub` claim)
    sub: str

    # Username (from `preferred_username` claim)
    username: str

    # Email (from `email` claim, optional)
    email: str | None = None

    # Keycloak realm roles (from `realm_access.roles`)
    realm_roles: list[str] = field(default_factory=list)

    # Client-specific roles (from `resource_access.<client_id>.roles`)
    client_roles: list[str] = field(default_factory=list)

    # IdP groups, from the token claim HEGEMONY_ORG_IDP_GROUP_CLAIM names (default `groups`)
    groups: list[str] = field(default_factory=list)

    # Whether this is a service account (from `client_id` claim presence)
    is_service_account: bool = False

    # Service account client ID (if service account)
    service_account_client_id: str | None = None

    # Explicit platform-administrator classification for principals whose
    # roles do not come directly from Keycloak. ``None`` preserves the JWT
    # behavior of deriving the classification from realm/client roles. PAT
    # validation sets this explicitly so an org-bound ``admin`` scope remains
    # an organization-local role while an unbound admin PAT is platform-wide.
    platform_admin: bool | None = None

    # A platform auditor reads the audit log of every organization and does
    # nothing else across organizations. Only an unbound PAT whose one scope
    # is ``auditor`` is one; PAT validation sets it. See
    # ``org_resolution.PLATFORM_AUDITOR_ACTIONS``.
    platform_auditor: bool = False

    # When the person last signed in at the identity provider, in seconds
    # since the epoch (from the `auth_time` claim). None for callers that do
    # not sign in (tokens, service accounts) and for tokens without the claim.
    # Step-up authentication compares it with the clock.
    auth_time: int | None = None

    @property
    def all_roles(self) -> list[str]:
        """Get all roles (realm + client combined)."""
        return list(set(self.realm_roles + self.client_roles))

    def has_role(self, role: str) -> bool:
        """Check if principal has a specific role."""
        return role in self.all_roles

    def has_any_role(self, roles: list[str]) -> bool:
        """Check if principal has any of the specified roles."""
        return any(role in self.all_roles for role in roles)

    def has_all_roles(self, roles: list[str]) -> bool:
        """Check if principal has all of the specified roles."""
        return all(role in self.all_roles for role in roles)
