# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""env()/file() are platform-configuration helpers: refused unless a resolver opts in."""

from __future__ import annotations

import pytest

from packages.core.templates import (
    TemplateResolver,
    create_jinja_env,
    env_file_refs_error,
    find_env_file_refs,
    uses_env_or_file,
)


def _resolver(**kwargs) -> TemplateResolver:
    resolver = TemplateResolver(**kwargs)
    resolver.set_jinja_env(create_jinja_env(resolver))
    return resolver


class TestRefusedByDefault:
    def test_env_is_refused_and_the_value_never_appears(self, monkeypatch):
        monkeypatch.setenv("HEGEMONY_TEST_PLATFORM_TOKEN", "platform-token-value")

        with pytest.raises(ValueError, match=r"env\(\) is only available") as exc:
            _resolver().resolve_string("{{ env('HEGEMONY_TEST_PLATFORM_TOKEN') }}")

        assert "platform-token-value" not in str(exc.value)
        assert "HEGEMONY_TEST_PLATFORM_TOKEN" not in str(exc.value)

    def test_env_default_is_refused_too(self, monkeypatch):
        """No existence oracle: the default fallback never runs either."""
        monkeypatch.delenv("HEGEMONY_TEST_UNSET", raising=False)

        with pytest.raises(ValueError, match=r"env\(\) is only available"):
            _resolver().resolve_string("{{ env('HEGEMONY_TEST_UNSET', 'fallback') }}")

    def test_file_is_refused_for_an_existing_file(self, tmp_path):
        (tmp_path / "hegemony_vault_worker_secret_id").write_text("approle-secret")

        with pytest.raises(ValueError, match=r"file\(\) is only available") as exc:
            _resolver(secrets_dir=str(tmp_path)).resolve_string(
                "{{ file('hegemony_vault_worker_secret_id') }}"
            )

        assert "approle-secret" not in str(exc.value)

    def test_refused_through_a_variable(self, monkeypatch):
        """A variable's template is org content too: it cannot smuggle env() in."""
        monkeypatch.setenv("HEGEMONY_TEST_PLATFORM_TOKEN", "platform-token-value")
        resolver = _resolver(variables={"A": "{{ env('HEGEMONY_TEST_PLATFORM_TOKEN') }}"})

        with pytest.raises(ValueError, match=r"env\(\) is only available"):
            resolver.resolve_string("{{ vars.A }}")

    def test_refused_when_the_name_is_built_dynamically(self, monkeypatch):
        """Save-time scans can miss computed names; the runtime guard cannot."""
        monkeypatch.setenv("HEGEMONY_TEST_PLATFORM_TOKEN", "platform-token-value")
        resolver = _resolver(variables={"NAME": "HEGEMONY_TEST_PLATFORM_TOKEN"})

        with pytest.raises(ValueError, match=r"env\(\) is only available"):
            resolver.resolve_string("{{ (env)(vars.NAME) }}")

    def test_org_scoped_resolver_refuses_as_well(self, monkeypatch):
        monkeypatch.setenv("HEGEMONY_TEST_PLATFORM_TOKEN", "platform-token-value")
        resolver = _resolver(secret_org_scope="acme", enforce_org_scope=True)

        with pytest.raises(ValueError, match=r"env\(\) is only available"):
            resolver.resolve_string("{{ env('HEGEMONY_TEST_PLATFORM_TOKEN') }}")


class TestAllowedForPlatformConfiguration:
    def test_env_resolves(self, monkeypatch):
        monkeypatch.setenv("HEGEMONY_TEST_BACKEND_TOKEN", "backend-token")

        resolver = _resolver(allow_env_and_file=True)

        assert resolver.resolve_string("{{ env('HEGEMONY_TEST_BACKEND_TOKEN') }}") == (
            "backend-token"
        )

    def test_file_resolves(self, tmp_path):
        (tmp_path / "backend_token").write_text("file-token")

        resolver = _resolver(secrets_dir=str(tmp_path), allow_env_and_file=True)

        assert resolver.resolve_string("{{ file('backend_token') }}") == "file-token"


class TestScanner:
    @pytest.mark.parametrize(
        "text",
        [
            "{{ env('X') }}",
            "{{ env ('X', 'default') }}",
            "prefix {{ file('name') }} suffix",
            "{% if env('X') %}yes{% endif %}",
            "{{ env('X') | bool }}",
            "{{\n  file('multi')\n}}",
        ],
    )
    def test_detects_calls(self, text):
        assert uses_env_or_file(text)

    @pytest.mark.parametrize(
        "text",
        [
            "plain text with env('X') outside a block",
            "{{ secret('vault://orgs/acme/secrets/db/password') }}",
            "{{ vars.env }}",
            "{{ obj.file('x') }}",
            "{{ profile('x') }}",
            "{{ 'read the file (x)' }}",
            "{% for file in files %}{{ file }}{% endfor %}",
            "",
        ],
    )
    def test_ignores_everything_else(self, text):
        assert not uses_env_or_file(text)

    def test_reports_nested_locations(self):
        value = {
            "ssh": {"username_ref": "{{ env('SSH_USER') }}", "port": 22},
            "items": ["ok", "{{ file('key') }}"],
            "safe": "{{ secret('vault://orgs/acme/secrets/a/b') }}",
        }

        assert find_env_file_refs(value) == ["$.ssh.username_ref", "$.items[1]"]
        assert find_env_file_refs(value, "access_config") == [
            "access_config.ssh.username_ref",
            "access_config.items[1]",
        ]

    def test_error_names_the_fields_and_the_fix(self):
        message = env_file_refs_error(["config_json.smtp_host_ref"])

        assert "'config_json.smtp_host_ref'" in message
        assert "only available in platform configuration" in message
        assert "{{ secret('backend://path/key') }}" in message

    def test_error_truncates_long_lists(self):
        message = env_file_refs_error([f"$.f{i}" for i in range(8)])

        assert "'$.f4'" in message
        assert "'$.f5'" not in message
        assert "and 3 more" in message
