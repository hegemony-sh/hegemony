# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Runtime tenant confinement for ``secret()`` references.

Templates can build path strings dynamically, so save-time scanning cannot
protect the per-org ``orgs/<slug>/…`` namespaces — resolution is the security
boundary. These tests pin the guard's fail-closed behavior.
"""

import pytest

from packages.core.templates import TemplateResolver, validate_org_secret_path


class _FakeBackend:
    """Records reads; returns a value for any path."""

    def __init__(self):
        self.reads: list[str] = []

    def read(self, path: str):
        self.reads.append(path)
        return {"key": "s3cr3t"}


class TestValidateOrgSecretPath:
    def test_own_org_namespace_allowed(self):
        validate_org_secret_path("orgs/acme/secrets/db/password", "acme")

    def test_foreign_org_namespace_denied(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/other/secrets/db/password", "acme")

    def test_path_outside_orgs_denied_by_default(self):
        # Backends are shared by all organizations, so a path outside orgs/
        # would otherwise be readable by every one of them.
        with pytest.raises(ValueError, match="only the default organization"):
            validate_org_secret_path("kv/legacy/db", "acme")
        with pytest.raises(ValueError, match="only the default organization"):
            validate_org_secret_path("kv/legacy/db", None)

    def test_path_outside_orgs_allowed_for_the_default_organization(self):
        # The caller sets allow_unscoped for the default organization only.
        validate_org_secret_path("kv/legacy/db", "default", allow_unscoped=True)
        validate_org_secret_path("Engineering/Database", "default", allow_unscoped=True)

    def test_allow_unscoped_does_not_open_other_org_namespaces(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/acme/secrets/db", "default", allow_unscoped=True)
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("ORGS/acme/secrets/db", "default", allow_unscoped=True)

    def test_shared_org_scope_does_not_open_paths_outside_orgs(self):
        with pytest.raises(ValueError, match="only the default organization"):
            validate_org_secret_path("kv/legacy/db", "acme", shared_org_slug="shared")

    def test_orgs_namespace_denied_without_org_context(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/acme/secrets/db", None)

    def test_bare_orgs_segment_denied(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs", "acme")

    def test_orgs_casing_variants_are_reserved(self):
        # The platform only writes lowercase orgs/; any casing of the segment
        # is treated as the reserved namespace so casing cannot bypass it.
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("ORGS/other/secrets/db", "acme")
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("Orgs/other/secrets/db", "acme")

    def test_slug_comparison_is_exact(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/Acme/secrets/db", "acme")
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/acme-corp/secrets/db", "acme")

    def test_prefix_lookalike_segment_is_not_org_namespace(self):
        # "orgsfoo" is a different first segment, not the reserved namespace:
        # it is a path outside orgs/, with that rule.
        validate_org_secret_path("orgsfoo/bar/baz", "default", allow_unscoped=True)
        with pytest.raises(ValueError, match="only the default organization"):
            validate_org_secret_path("orgsfoo/bar/baz", "acme")

    @pytest.mark.parametrize(
        "path",
        [
            "orgs//acme/secrets/db",
            "/orgs/acme/secrets/db",
            "orgs/acme/secrets/db/",
            "orgs/./acme/secrets",
            "orgs/acme/../other/secrets",
            "../orgs/acme/secrets",
            "kv//double",
        ],
    )
    def test_ambiguous_segments_denied(self, path):
        # Backends may normalize empty/dot segments, which would make prefix
        # checks bypassable — such paths are rejected outright.
        with pytest.raises(ValueError, match="path segments"):
            validate_org_secret_path(path, "acme")


class TestSharedOrgSecretScope:
    def test_shared_org_namespace_allowed(self):
        validate_org_secret_path("orgs/shared/secrets/db", "acme", shared_org_slug="shared")

    def test_own_org_still_allowed_with_shared_configured(self):
        validate_org_secret_path("orgs/acme/secrets/db", "acme", shared_org_slug="shared")

    def test_third_org_still_denied_with_shared_configured(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/other/secrets/db", "acme", shared_org_slug="shared")

    def test_unknown_org_denies_shared_too(self):
        # No org context means no legitimate run identity — the whole orgs/
        # namespace stays denied, shared org included (fail closed).
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/shared/secrets/db", None, shared_org_slug="shared")

    def test_shared_slug_comparison_is_exact(self):
        with pytest.raises(ValueError, match="organization namespace"):
            validate_org_secret_path("orgs/Shared/secrets/db", "acme", shared_org_slug="shared")


class TestResolverEnforcement:
    def _resolver(self, backend, *, scope, enforce=True, allow_unscoped=False):
        return TemplateResolver(
            backends={"vault": backend},
            secret_org_scope=scope,
            enforce_org_scope=enforce,
            allow_unscoped_secret_paths=allow_unscoped,
        )

    def test_own_org_ref_resolves(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="acme")
        assert resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key") == "s3cr3t"

    def test_foreign_org_ref_denied_before_backend_io(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="acme")
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/other/secrets/db", "key")
        # The guard must run before any backend read: a denied path can never
        # act as an existence oracle.
        assert backend.reads == []

    def test_unknown_scope_denies_whole_orgs_namespace(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope=None)
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key")
        assert backend.reads == []

    def test_path_outside_orgs_denied_before_backend_io(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="acme")
        with pytest.raises(ValueError, match="only the default organization"):
            resolver.resolve_dynamic("vault", "kv/legacy/db", "key")
        assert backend.reads == []

    def test_path_outside_orgs_denied_through_template_rendering(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="acme")
        with pytest.raises(Exception, match="only the default organization"):
            resolver.resolve_string("{{ secret('vault://' ~ 'kv' ~ '/legacy/db/key') }}")
        assert backend.reads == []

    def test_path_outside_orgs_resolves_for_the_default_organization(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="default", allow_unscoped=True)
        assert resolver.resolve_dynamic("vault", "kv/legacy/db", "key") == "s3cr3t"
        assert resolver.resolve_dynamic("vault", "orgs/default/secrets/db", "key") == "s3cr3t"
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key")
        assert backend.reads == ["kv/legacy/db", "orgs/default/secrets/db"]

    def test_allow_unscoped_changes_nothing_without_enforcement(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope=None, enforce=False)
        assert resolver.resolve_dynamic("vault", "kv/legacy/db", "key") == "s3cr3t"

    def test_enforcement_off_preserves_legacy_behavior(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope=None, enforce=False)
        assert resolver.resolve_dynamic("vault", "orgs/other/secrets/db", "key") == "s3cr3t"

    def test_denial_applies_through_template_rendering(self):
        backend = _FakeBackend()
        resolver = self._resolver(backend, scope="acme")
        # Dynamically-constructed foreign path: exactly the bypass save-time
        # scanning cannot catch.
        with pytest.raises(Exception, match="organization namespace"):
            resolver.resolve_string("{{ secret('vault://orgs/' ~ 'other' ~ '/secrets/db/key') }}")
        assert backend.reads == []

    def test_shared_org_scope_resolves_and_stays_confined(self):
        backend = _FakeBackend()
        resolver = TemplateResolver(
            backends={"vault": backend},
            secret_org_scope="acme",
            secret_shared_org_scope="shared",
            enforce_org_scope=True,
        )
        assert resolver.resolve_dynamic("vault", "orgs/shared/secrets/db", "key") == "s3cr3t"
        assert resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key") == "s3cr3t"
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/other/secrets/db", "key")
        assert backend.reads == ["orgs/shared/secrets/db", "orgs/acme/secrets/db"]
