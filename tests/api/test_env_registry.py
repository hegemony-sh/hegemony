# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the in-memory environment-variable name registry."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from apps.api.services import env_registry


@pytest.fixture(autouse=True)
def _reset_registry() -> Iterator[None]:
    env_registry.reset_for_tests()
    yield
    env_registry.reset_for_tests()


def test_snapshot_api_keys_records_current_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_TEST_API_VAR_1", "value-not-stored")
    monkeypatch.setenv("HEGEMONY_TEST_API_VAR_2", "value-not-stored")
    count = env_registry.snapshot_api_keys()
    assert count >= 2
    keys = env_registry.get_api_keys()
    assert "HEGEMONY_TEST_API_VAR_1" in keys
    assert "HEGEMONY_TEST_API_VAR_2" in keys


def test_record_and_forget_worker_report() -> None:
    env_registry.record_worker_report("worker-a:1", ["HEGEMONY_X", "HEGEMONY_Y"])
    env_registry.record_worker_report("worker-b:2", ["HEGEMONY_Z"])
    reports = dict(env_registry.get_worker_reports())
    assert reports["worker-a:1"] == ["HEGEMONY_X", "HEGEMONY_Y"]
    assert reports["worker-b:2"] == ["HEGEMONY_Z"]
    assert env_registry.forget_worker("worker-a:1") is True
    assert env_registry.forget_worker("worker-a:1") is False  # idempotent
    assert "worker-a:1" not in dict(env_registry.get_worker_reports())


def test_record_worker_report_rejects_empty_id() -> None:
    with pytest.raises(ValueError):
        env_registry.record_worker_report("", ["HEGEMONY_X"])


def test_merged_entries_tags_scope_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    # API has HEGEMONY_API_ONLY and HEGEMONY_SHARED.
    monkeypatch.setenv("HEGEMONY_API_ONLY", "x")
    monkeypatch.setenv("HEGEMONY_SHARED", "x")
    env_registry.snapshot_api_keys()
    # Worker has HEGEMONY_WORKER_ONLY and HEGEMONY_SHARED.
    env_registry.record_worker_report("w1", ["HEGEMONY_WORKER_ONLY", "HEGEMONY_SHARED"])

    by_name = {entry.name: entry.scope for entry in env_registry.merged_entries()}
    assert by_name["HEGEMONY_API_ONLY"] == "api"
    assert by_name["HEGEMONY_WORKER_ONLY"] == "worker"
    assert by_name["HEGEMONY_SHARED"] == "both"


def test_merged_entries_never_includes_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard invariant: serialized entries must not carry any 'value' field."""
    monkeypatch.setenv("HEGEMONY_SECRET_LOOKING_VAR", "super-secret-value")
    env_registry.snapshot_api_keys()
    env_registry.record_worker_report("w1", ["WORKER_SECRET"])
    for entry in env_registry.merged_entries():
        dumped = entry.model_dump()
        assert "value" not in dumped
        assert set(dumped.keys()) == {"name", "scope"}


def test_environment_variables_endpoint_is_admin_only() -> None:
    """`GET /settings/environment-variables` must be admin-gated.

    The endpoint exposes env var *names* across the API and worker processes
    and has no explicit `CurrentPrincipal` dependency on the route handler;
    enforcement is centralized in the route registry
    (`apps/api/auth/routes.yaml`). This test asserts the route is registered
    with the admin policy so that a refactor or accidental edit to
    `routes.yaml`/`actions.yaml` cannot silently downgrade the gate.
    """
    from apps.api.auth.permissions import lookup_permission

    rule = lookup_permission("GET", "/settings/environment-variables")
    assert rule is not None, "GET /settings/environment-variables must be present in routes.yaml"
    assert rule.policy == "roles", (
        f"GET /settings/environment-variables must be role-gated (got policy={rule.policy!r})"
    )
    assert rule.required_roles == frozenset({"admin"}), (
        f"GET /settings/environment-variables must require admin role only "
        f"(got {sorted(rule.required_roles)!r})"
    )
