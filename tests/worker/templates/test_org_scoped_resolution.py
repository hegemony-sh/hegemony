# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker-side org scoping of template resolution.

Each run resolves with its own organization's variables and can only reach
its own org's secret namespace — regardless of which code path (async step
templates, sync credential resolution) performs the resolution.
"""

import pytest

from apps.worker import template_resolver
from apps.worker.template_resolver import (
    get_run_org_context,
    reset_run_org_context,
    resolve_step_templates,
    set_run_org_context,
)
from packages.core.tenancy import DEFAULT_ORG_ID


class _FakeBackend:
    def __init__(self):
        self.reads: list[str] = []

    def read(self, path: str):
        self.reads.append(path)
        return {"key": "s3cr3t"}


@pytest.fixture(autouse=True)
def _clean_caches():
    template_resolver.clear_resolver_cache()
    yield
    template_resolver.clear_resolver_cache()


class TestRunOrgContext:
    def test_set_and_reset(self):
        assert get_run_org_context() == (None, None, None)
        token = set_run_org_context("org-1", "acme")
        assert get_run_org_context() == ("org-1", "acme", None)
        reset_run_org_context(token)
        assert get_run_org_context() == (None, None, None)

    def test_shared_org_slug_travels_with_the_context(self):
        token = set_run_org_context("org-1", "acme", "shared")
        assert get_run_org_context() == ("org-1", "acme", "shared")
        reset_run_org_context(token)

    def test_empty_strings_mean_unknown(self):
        token = set_run_org_context("", "", "")
        assert get_run_org_context() == (None, None, None)
        reset_run_org_context(token)


class TestPerOrgVariables:
    @pytest.mark.asyncio
    async def test_variables_fetched_per_org_and_cached_separately(self, monkeypatch):
        fetched_orgs: list[str | None] = []

        async def _fake_fetch(org_id):
            fetched_orgs.append(org_id)
            return {"WHOAMI": f"org:{org_id}"}

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

        vars_a = await template_resolver._get_org_variables("org-a", allow_default_fallback=False)
        vars_b = await template_resolver._get_org_variables("org-b", allow_default_fallback=False)
        vars_a_again = await template_resolver._get_org_variables(
            "org-a", allow_default_fallback=False
        )

        assert vars_a == {"WHOAMI": "org:org-a"}
        assert vars_b == {"WHOAMI": "org:org-b"}
        assert vars_a_again == {"WHOAMI": "org:org-a"}
        # One fetch per org; the second org-a read is served from cache.
        assert fetched_orgs == ["org-a", "org-b"]

    @pytest.mark.asyncio
    async def test_a_failed_first_fetch_is_cached_empty_but_reported(self, monkeypatch):
        """Steps get the cached empty set; the approval renderer retries the fetch."""
        results: list[dict | None] = [None, {"TEAM": "netops"}]
        calls: list[str | None] = []

        async def _fake_fetch(org_id):
            calls.append(org_id)
            return results.pop(0)

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

        assert (
            await template_resolver._get_org_variables("org-a", allow_default_fallback=False) == {}
        )
        # Served from the cache for the TTL, as before.
        assert (
            await template_resolver._get_org_variables("org-a", allow_default_fallback=False) == {}
        )
        assert calls == ["org-a"]
        # A caller that must tell a failure apart fetches again.
        assert await template_resolver._try_get_org_variables(
            "org-a", allow_default_fallback=False
        ) == {"TEAM": "netops"}
        assert await template_resolver._get_org_variables(
            "org-a", allow_default_fallback=False
        ) == {"TEAM": "netops"}
        assert calls == ["org-a", "org-a"]

    @pytest.mark.asyncio
    async def test_a_failed_fetch_is_reported_until_one_succeeds(self, monkeypatch):
        async def _fake_fetch(org_id):
            return None

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

        for _ in range(2):
            assert (
                await template_resolver._try_get_org_variables(
                    "org-a", allow_default_fallback=False
                )
                is None
            )

    @pytest.mark.asyncio
    async def test_a_failed_refresh_keeps_last_known_good(self, monkeypatch):
        results: list[dict | None] = [{"TEAM": "netops"}, None]

        async def _fake_fetch(org_id):
            return results.pop(0)

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)
        monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 0)

        await template_resolver._get_org_variables("org-a", allow_default_fallback=False)
        assert await template_resolver._try_get_org_variables(
            "org-a", allow_default_fallback=False
        ) == {"TEAM": "netops"}

    @pytest.mark.asyncio
    async def test_unknown_org_fails_closed_to_empty(self, monkeypatch):
        async def _fake_fetch(org_id):  # pragma: no cover - must not be called
            raise AssertionError("must not fetch variables without an org")

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

        assert await template_resolver._get_org_variables(None, allow_default_fallback=False) == {}

    @pytest.mark.asyncio
    async def test_legacy_default_fallback_fetches_without_org(self, monkeypatch):
        fetched_orgs: list[str | None] = []

        async def _fake_fetch(org_id):
            fetched_orgs.append(org_id)
            return {"LEGACY": "default-org-value"}

        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

        result = await template_resolver._get_org_variables(None, allow_default_fallback=True)
        assert result == {"LEGACY": "default-org-value"}
        assert fetched_orgs == [None]

    def test_variables_endpoint_carries_org_id(self):
        assert template_resolver._variables_endpoint(None) == "/internal/variables"
        assert (
            template_resolver._variables_endpoint("11111111-2222-3333-4444-555555555555")
            == "/internal/variables?org_id=11111111-2222-3333-4444-555555555555"
        )


class TestOrgScopedStepResolution:
    def _patch_backends_and_vars(self, monkeypatch, backend, variables_by_org):
        async def _fake_backends():
            return {"vault": backend}

        async def _fake_fetch(org_id):
            return dict(variables_by_org.get(org_id, {}))

        monkeypatch.setattr(template_resolver, "_get_secret_backends", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api", _fake_fetch)

    @pytest.mark.asyncio
    async def test_own_org_secret_and_vars_resolve(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {"org-a": {"REGION": "eu"}})

        config, _ = await resolve_step_templates(
            {
                "password": "{{ secret('vault://orgs/acme/secrets/db/key') }}",
                "region": "{{ vars.REGION }}",
            },
            {},
            run_id="run-1",
            step_id="step-1",
            org_id="org-a",
            org_slug="acme",
        )

        assert config["password"] == "s3cr3t"
        assert config["region"] == "eu"
        assert backend.reads == ["orgs/acme/secrets/db"]

    @pytest.mark.asyncio
    async def test_foreign_org_secret_ref_is_denied(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="organization namespace"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://orgs/other/secrets/db/key') }}"},
                {},
                run_id="run-1",
                step_id="step-1",
                org_id="org-a",
                org_slug="acme",
            )
        # Denied before any backend I/O.
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_dynamically_built_foreign_path_is_denied(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="organization namespace"):
            await resolve_step_templates(
                {"sneaky": "{{ secret('vault://orgs/' ~ 'other' ~ '/secrets/db/key') }}"},
                {},
                run_id="run-1",
                step_id="step-1",
                org_id="org-a",
                org_slug="acme",
            )
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_legacy_history_without_org_denies_orgs_namespace(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="organization namespace"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://orgs/acme/secrets/db/key') }}"},
                {},
                run_id="run-legacy",
                step_id="step-1",
            )
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_legacy_history_without_org_denies_paths_outside_orgs(self, monkeypatch):
        # With no organization there is no telling whose run this is, so the
        # paths outside orgs/, which belong to the default organization, are
        # denied like every other path.
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="only the default organization"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://kv/legacy/db/key') }}"},
                {},
                run_id="run-legacy",
                step_id="step-1",
            )
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_another_org_is_denied_paths_outside_orgs(self, monkeypatch):
        # Backends are shared by all organizations: without this, a secret
        # stored outside orgs/ would be readable from any organization's flow.
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="only the default organization"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://kv/legacy/db/key') }}"},
                {},
                run_id="run-1",
                step_id="step-1",
                org_id="org-a",
                org_slug="acme",
            )
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_the_default_slug_alone_opens_no_paths_outside_orgs(self, monkeypatch):
        # The organization's id decides, never its slug.
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="only the default organization"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://kv/legacy/db/key') }}"},
                {},
                run_id="run-1",
                step_id="step-1",
                org_id="org-a",
                org_slug="default",
            )
        assert backend.reads == []

    @pytest.mark.asyncio
    async def test_the_default_org_resolves_paths_outside_orgs(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        config, _ = await resolve_step_templates(
            {
                "password": "{{ secret('vault://kv/legacy/db/key') }}",
                "token": "{{ secret('vault://orgs/default/secrets/api/key') }}",
            },
            {},
            run_id="run-1",
            step_id="step-1",
            org_id=DEFAULT_ORG_ID,
            org_slug="default",
        )
        assert config["password"] == "s3cr3t"
        assert config["token"] == "s3cr3t"
        assert sorted(backend.reads) == ["kv/legacy/db", "orgs/default/secrets/api"]

    @pytest.mark.asyncio
    async def test_the_default_org_is_still_kept_out_of_other_namespaces(self, monkeypatch):
        backend = _FakeBackend()
        self._patch_backends_and_vars(monkeypatch, backend, {})

        with pytest.raises(Exception, match="organization namespace"):
            await resolve_step_templates(
                {"password": "{{ secret('vault://orgs/acme/secrets/db/key') }}"},
                {},
                run_id="run-1",
                step_id="step-1",
                org_id=DEFAULT_ORG_ID,
                org_slug="default",
            )
        assert backend.reads == []


class TestSyncResolverOrgKeying:
    def test_sync_cache_is_keyed_per_org(self, monkeypatch):
        fetched_orgs: list[str | None] = []

        def _fake_backends(*, secrets_dir):
            return {}

        def _fake_vars(org_id):
            fetched_orgs.append(org_id)
            return {"WHOAMI": f"org:{org_id}"}

        monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api_sync", _fake_vars)
        monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

        resolver_a = template_resolver.get_template_resolver_sync(
            secrets_dir="/run/secrets", org_id="org-a", org_slug="acme"
        )
        resolver_b = template_resolver.get_template_resolver_sync(
            secrets_dir="/run/secrets", org_id="org-b", org_slug="beta"
        )
        resolver_a_again = template_resolver.get_template_resolver_sync(
            secrets_dir="/run/secrets", org_id="org-a", org_slug="acme"
        )

        assert resolver_a is not resolver_b
        assert resolver_a_again is resolver_a
        assert resolver_a.variables == {"WHOAMI": "org:org-a"}
        assert resolver_b.variables == {"WHOAMI": "org:org-b"}
        assert fetched_orgs == ["org-a", "org-b"]

    def test_sync_resolver_without_org_gets_empty_vars_and_scope(self, monkeypatch):
        def _fake_backends(*, secrets_dir):
            return {"vault": _FakeBackend()}

        def _fake_vars(org_id):  # pragma: no cover - must not be called
            raise AssertionError("must not fetch variables without an org")

        monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api_sync", _fake_vars)
        monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

        resolver = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")
        assert resolver.variables == {}
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key")
        with pytest.raises(ValueError, match="only the default organization"):
            resolver.resolve_dynamic("vault", "kv/legacy/db", "key")

    def test_sync_resolver_reads_ambient_run_org_context(self, monkeypatch):
        def _fake_backends(*, secrets_dir):
            return {"vault": _FakeBackend()}

        def _fake_vars(org_id):
            return {"WHOAMI": f"org:{org_id}"}

        monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api_sync", _fake_vars)
        monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

        token = set_run_org_context("org-a", "acme")
        try:
            resolver = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")
        finally:
            reset_run_org_context(token)

        assert resolver.variables == {"WHOAMI": "org:org-a"}
        assert resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key") == "s3cr3t"
        with pytest.raises(ValueError, match="only the default organization"):
            resolver.resolve_dynamic("vault", "kv/legacy/db", "key")

    def test_sync_resolver_gives_the_default_org_the_paths_outside_orgs(self, monkeypatch):
        def _fake_backends(*, secrets_dir):
            return {"vault": _FakeBackend()}

        monkeypatch.setattr(template_resolver, "_fetch_backends_from_api_sync", _fake_backends)
        monkeypatch.setattr(template_resolver, "_fetch_variables_from_api_sync", lambda org_id: {})
        monkeypatch.setattr(template_resolver, "_BACKEND_CACHE_TTL_SECONDS", 3600)

        token = set_run_org_context(DEFAULT_ORG_ID, "default")
        try:
            resolver = template_resolver.get_template_resolver_sync(secrets_dir="/run/secrets")
        finally:
            reset_run_org_context(token)

        assert resolver.resolve_dynamic("vault", "kv/legacy/db", "key") == "s3cr3t"
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/acme/secrets/db", "key")
        with pytest.raises(ValueError, match="organization namespace"):
            resolver.resolve_dynamic("vault", "orgs/other/secrets/db", "key")
