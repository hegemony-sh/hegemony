# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Runs never read the worker's environment or secrets directory; backend configs still do."""

from __future__ import annotations

from typing import Any

import pytest

from apps.worker import template_resolver


def test_run_resolver_refuses_env_and_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HEGEMONY_WORKER_CLIENT_SECRET", "worker-client-secret-value")
    (tmp_path / "hegemony_vault_worker_secret_id").write_text("approle-secret")
    resolver = template_resolver._build_resolver_from_backends(
        {}, {}, str(tmp_path), org_slug="acme"
    )
    jinja_env = template_resolver.create_jinja_env(resolver)
    resolver.set_jinja_env(jinja_env)

    with pytest.raises(ValueError, match=r"env\(\) is only available"):
        resolver.resolve_string("{{ env('HEGEMONY_WORKER_CLIENT_SECRET') }}")
    with pytest.raises(ValueError, match=r"file\(\) is only available"):
        resolver.resolve_string("{{ file('hegemony_vault_worker_secret_id') }}")


async def test_step_templates_cannot_read_worker_env(monkeypatch, tmp_path):
    """The real run resolver, driven through step-template resolution, refuses env()."""
    monkeypatch.setenv("HEGEMONY_WORKER_CLIENT_SECRET", "worker-client-secret-value")

    async def _run_resolver(**_kwargs):
        return template_resolver._build_resolver_from_backends(
            {}, {}, str(tmp_path), org_slug="acme"
        )

    monkeypatch.setattr(template_resolver, "get_template_resolver", _run_resolver)

    with pytest.raises(ValueError, match=r"env\(\) is only available") as exc:
        await template_resolver.resolve_step_templates(
            {"env": {"TOKEN": "{{ env('HEGEMONY_WORKER_CLIENT_SECRET') }}"}},
            {},
            run_id="run-1",
            step_id="step-1",
            org_slug="acme",
        )

    assert "worker-client-secret-value" not in str(exc.value)


@pytest.mark.parametrize("ref", ["{{ env('SSH_USER') }}", "{{ file('ssh_user') }}"])
def test_validate_template_ref_refuses_env_and_file(ref):
    with pytest.raises(ValueError, match=r"Invalid secret reference 'username_ref'"):
        template_resolver.validate_template_ref(ref, field_name="username_ref")


@pytest.mark.parametrize(
    "ref",
    [
        "literal-value",
        "{{ secret('vault://orgs/acme/secrets/ssh/username') }}",
        "{{ vars.SSH_USER }}",
    ],
)
def test_validate_template_ref_accepts_org_refs(ref):
    assert template_resolver.validate_template_ref(ref, field_name="username_ref") == ref


def test_backend_config_still_resolves_env(monkeypatch, tmp_path):
    """Secret backend configs are platform configuration: env() keeps working there."""
    from packages.core.secret_backends import registry as reg

    monkeypatch.setenv("HEGEMONY_TEST_BACKEND_TOKEN", "backend-token")
    (tmp_path / "backend_role_id").write_text("role-id")
    captured: dict[str, Any] = {}

    class _Client:
        def __init__(self, config: dict[str, Any]) -> None:
            captured.update(config)

        def read(self, path: str):  # pragma: no cover - not exercised here
            return None

    reg.ensure_backends_loaded()
    reg.SecretBackendRegistry().register_backend_type(
        backend_type="worker_env_file_test",
        display_name="EnvFile",
        description="d",
        factory=_Client,
        config_schema={"type": "object"},
    )
    try:
        backends = template_resolver._build_backends_from_payload(
            {
                "boot": {
                    "type": "worker_env_file_test",
                    "config": {
                        "token": "{{ env('HEGEMONY_TEST_BACKEND_TOKEN') }}",
                        "role_id": "{{ file('backend_role_id') }}",
                    },
                }
            },
            secrets_dir=str(tmp_path),
        )
        assert set(backends) == {"boot"}
        assert captured == {"token": "backend-token", "role_id": "role-id"}
    finally:
        reg._BACKEND_TYPES.pop("worker_env_file_test", None)
        template_resolver.clear_resolver_cache()
