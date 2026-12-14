# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for secret reference parsing and resolution.

Tests cover:
- Jinja template resolution (env, file, secret, var helpers)
- parse_secret_uri validation
- Redaction of secrets in dicts
- Worker integration patterns
"""

import os
import sys
from typing import Any

import pytest
from jinja2 import UndefinedError

# ==============================================================================
# Path workaround for testing secrets module in isolation
# ==============================================================================
# The path manipulation below avoids importing packages.core.__init__ which pulls
# in OpenTelemetry and other heavy dependencies. This allows running secret-
# specific tests quickly without requiring all core dependencies.
#
# Long-term fixes:
# 1. Make OpenTelemetry import lazy/conditional in packages.core.__init__
# 2. Restructure packages.core to allow importing templates.parser and
#    templates.resolver without triggering side effects
# 3. Move templates module to a separate package that doesn't depend on core
#
# When core is refactored to avoid side effects on import, this workaround
# can be removed and the imports changed to:
#   from packages.core.templates.parser import ...
#   from packages.core.templates.resolver import ...
# ==============================================================================
_templates_path = os.path.join(
    os.path.dirname(__file__), "..", "..", "packages", "core", "templates"
)
if _templates_path not in sys.path:
    sys.path.insert(0, os.path.dirname(_templates_path))

# Ensure we don't accidentally reuse a stale `templates` module from sys.modules.
if "templates" in sys.modules:
    _cached_templates = sys.modules["templates"]
    # Check if the cached module originates from our expected path
    _cached_origin = getattr(
        getattr(_cached_templates, "__spec__", None), "origin", None
    ) or getattr(_cached_templates, "__file__", None)
    _is_ours = _cached_origin and os.path.normpath(_templates_path) in os.path.normpath(
        _cached_origin
    )
    if not _is_ours:
        # Purge the stale module and all its submodules
        for _key in [k for k in sys.modules if k == "templates" or k.startswith("templates.")]:
            del sys.modules[_key]

# Below imports use type:ignore - they work at runtime due to sys.path manipulation above
from templates.parser import (  # noqa: E402  # type: ignore[import-not-found]
    contains_jinja,
    is_jinja_expression,
    jinja_expression_source,
    parse_secret_uri,
)
from templates.resolver import (  # noqa: E402  # type: ignore[import-not-found]
    TemplateResolver,
    create_jinja_env,
    redact_secrets_in_dict,
)


class TestContainsJinja:
    """Tests for contains_jinja() function."""

    def test_jinja_expression_detected(self):
        assert contains_jinja("{{ env('VAR') }}")
        assert contains_jinja("prefix {{ env('VAR') }} suffix")
        assert contains_jinja("{{ secret('vault://path/key') }}")

    def test_plain_string_not_detected(self):
        assert not contains_jinja("just a regular string")
        assert not contains_jinja("password123")

    def test_non_string_not_detected(self):
        assert not contains_jinja(123)
        assert not contains_jinja(None)
        assert not contains_jinja(["list"])

    def test_block_spanning_line_break_detected(self):
        """Regression: a block with a real newline used to go unrendered.

        A double-quoted YAML string turns ``\\n`` into a real line break, so
        the only block in ``join('\\n')`` spans two lines.
        """
        assert contains_jinja("{{ items | join('\n') }}")
        assert contains_jinja("{{ items\n   | join(',') }}")
        assert contains_jinja("{%\n  if x\n%}yes{% endif %}")

    def test_single_line_behaviour_unchanged(self):
        assert contains_jinja("{{ a }}\n{{ b }}")
        assert contains_jinja("{% if x %}\nyes\n{% endif %}")
        assert not contains_jinja("line one\nline two {{ not closed\nline three")
        assert not contains_jinja("}} closes before {{ opens")
        assert not contains_jinja("{ a }\n{ b }")

    def test_literal_braces_across_lines_count_as_template(self):
        """A ``{{`` with a ``}}`` on a later line is a template, as Jinja reads it.

        Text meant literally needs ``{% raw %}`` (documented in the flows guide).
        """
        assert contains_jinja("f() {{\n  echo hi\n}}")


class TestIsJinjaExpression:
    """Tests for is_jinja_expression() function."""

    def test_full_expression_detected(self):
        assert is_jinja_expression("{{ env('VAR') }}")
        assert is_jinja_expression("{{ secret('vault://path/key') }}")
        assert is_jinja_expression("{{ file('filename') }}")
        assert is_jinja_expression("{{ vars.NAME }}")

    def test_embedded_expression_not_full(self):
        assert not is_jinja_expression("prefix {{ env('VAR') }}")
        assert not is_jinja_expression("{{ env('VAR') }} suffix")

    def test_plain_string_rejected(self):
        assert not is_jinja_expression("just text")
        assert not is_jinja_expression("env://REJECTED")

    @pytest.mark.parametrize(
        ("value", "source"),
        [
            # A literal's closing brace may touch ``}}``.
            ("{{ {'id': x}}}", " {'id': x}"),
            # ``}}`` inside a string does not end the expression.
            ("{{ '}}' }}", " '}}' "),
            ("{{ {'a': {'b': 1}}}}", " {'a': {'b': 1}}"),
            # Whitespace control is part of the delimiters, not the source.
            ("{{- x -}}", " x "),
            # Jinja drops one trailing line break, as the old pattern allowed.
            ("{{ x }}\n", " x "),
            # Text that does not lex still reads as one expression, so
            # compiling it reports the syntax error.
            ("{{ 'unclosed }}", " 'unclosed "),
        ],
    )
    def test_the_lexer_reads_the_whole_expression(self, value, source):
        assert is_jinja_expression(value)
        assert jinja_expression_source(value) == source

    @pytest.mark.parametrize(
        "value",
        [
            "{{ a }} {{ b }}",
            "{{ a }}{{ b }}",
            "{{ a }}{# note #}",
            "{% if a %}{{ a }}{% endif %}",
            " {{ a }}",
            "{{ a }} ",
            "{{ a }}\n\n",
            # ``-`` strips the whitespace from the tokens, not from the value.
            " {{- a }}",
            "\n{{- a }}",
            "{{ a -}} ",
            "{{ a -}}\n\n",
            "{{ a",
            "",
        ],
    )
    def test_anything_but_one_whole_expression_is_rejected(self, value):
        assert not is_jinja_expression(value)
        assert jinja_expression_source(value) is None


class TestParseSecretUri:
    """Tests for parse_secret_uri() function."""

    def test_basic_secret_uri(self):
        tag, path, key = parse_secret_uri("vault://orgs/default/secrets/db/password")
        assert tag == "vault"
        assert path == "orgs/default/secrets/db"
        assert key == "password"

    def test_simple_path(self):
        tag, path, key = parse_secret_uri("my_backend://secret/key")
        assert tag == "my_backend"
        assert path == "secret"
        assert key == "key"

    def test_no_path_raises(self):
        with pytest.raises(ValueError, match="path and key"):
            parse_secret_uri("vault://key")

    def test_empty_path_raises(self):
        with pytest.raises(ValueError, match="non-empty path and key"):
            parse_secret_uri("vault:///key")

    def test_reserved_scheme_rejected(self):
        with pytest.raises(ValueError, match="(?i)reserved|not a valid"):
            parse_secret_uri("http://rejected.com/key")

    def test_env_scheme_rejected(self):
        with pytest.raises(ValueError, match="(?i)reserved"):
            parse_secret_uri("env://REJECTED")

    def test_file_scheme_rejected(self):
        with pytest.raises(ValueError, match="(?i)reserved"):
            parse_secret_uri("file://REJECTED")

    def test_var_scheme_rejected(self):
        with pytest.raises(ValueError, match="(?i)reserved"):
            parse_secret_uri("var://REJECTED")


class TestTemplateResolverEnv:
    """env() via Jinja on a platform-configuration resolver (``allow_env_and_file``)."""

    def test_resolve_env_via_jinja(self):
        """{{ env('VAR') }} should resolve from os.environ."""
        resolver = TemplateResolver(allow_env_and_file=True)
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)

        os.environ["TEST_SECRET_VAR"] = "test-value"
        try:
            result = resolver.resolve_string("{{ env('TEST_SECRET_VAR') }}")
            assert result == "test-value"
        finally:
            del os.environ["TEST_SECRET_VAR"]

    def test_resolve_env_with_default(self):
        """{{ env('VAR', 'default') }} should use default when var not set."""
        resolver = TemplateResolver(allow_env_and_file=True)
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)

        os.environ.pop("UNSET_TEST_VAR", None)

        result = resolver.resolve_string("{{ env('UNSET_TEST_VAR', 'fallback-value') }}")
        assert result == "fallback-value"

    def test_resolve_env_missing_no_default(self):
        """{{ env('VAR') }} should fail when var not set and no default."""
        resolver = TemplateResolver(allow_env_and_file=True)
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)

        os.environ.pop("MISSING_VAR", None)

        with pytest.raises(ValueError, match="is not set"):
            resolver.resolve_string("{{ env('MISSING_VAR') }}")


class TestTemplateResolverVarViaJinja:
    """Tests for global variable resolution via {{ vars.NAME }} Jinja syntax."""

    @staticmethod
    def _make_resolver(variables: dict[str, Any]) -> TemplateResolver:
        """Build a TemplateResolver wired with a Jinja env exposing *variables*."""
        resolver = TemplateResolver(variables=variables)
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)
        return resolver

    def test_resolve_var_via_jinja(self):
        resolver = self._make_resolver({"SMTP_HOST": "smtp.example.com"})
        result = resolver.resolve_string("{{ vars.SMTP_HOST }}")
        assert result == "smtp.example.com"

    def test_resolve_var_missing_raises(self):
        resolver = self._make_resolver({})
        with pytest.raises(UndefinedError):
            resolver.resolve_string("{{ vars.MISSING }}")

    def test_resolve_var_typed_value_via_jinja_is_string(self):
        """Jinja renders everything as string."""
        resolver = self._make_resolver({"CONFIG": {"enabled": True, "retries": 3}})
        result = resolver.resolve_string("{{ vars.CONFIG }}")
        assert isinstance(result, str)

    def test_resolve_multi_level_variable_reference(self):
        """Variable referencing another variable should resolve transitively."""
        resolver = self._make_resolver(
            {
                "SMTP_HOST": "{{ vars.RELAY_HOST }}",
                "RELAY_HOST": "smtp.example.com",
            }
        )
        result = resolver.resolve_string("{{ vars.SMTP_HOST }}")
        assert result == "smtp.example.com"

    def test_resolve_three_level_variable_chain(self):
        """Three-level chain: A -> B -> C -> value."""
        resolver = self._make_resolver(
            {
                "A": "{{ vars.B }}",
                "B": "{{ vars.C }}",
                "C": "final_value",
            }
        )
        result = resolver.resolve_string("{{ vars.A }}")
        assert result == "final_value"

    def test_resolve_self_referencing_variable_does_not_loop(self):
        """Self-referencing variable should not cause infinite loop."""
        resolver = self._make_resolver({"LOOP": "{{ vars.LOOP }}"})
        # LazyVars detects the cycle and returns the raw value.
        result = resolver.resolve_string("{{ vars.LOOP }}")
        assert isinstance(result, str)

    def test_mixed_content_variable_resolved(self):
        """A variable value with embedded {{ vars.X }} is resolved via LazyVars."""
        resolver = self._make_resolver(
            {
                "HOST": "example.com",
                "URL": "https://{{ vars.HOST }}:8080",
            }
        )
        result = resolver.resolve_string("{{ vars.URL }}")
        assert result == "https://example.com:8080"

    def test_circular_variable_pair_does_not_loop(self):
        """Circular A→B→A should not cause infinite loop."""
        resolver = self._make_resolver(
            {
                "A": "{{ vars.B }}",
                "B": "{{ vars.A }}",
            }
        )
        # Neither can fully resolve; they stabilise without looping.
        result = resolver.resolve_string("{{ vars.A }}")
        # The exact output depends on resolution order but must not raise.
        assert isinstance(result, str)

    def test_mixed_content_multi_ref(self):
        """Variable with multiple {{ vars.X }} refs resolves all of them."""
        resolver = self._make_resolver(
            {
                "PROTO": "https",
                "HOST": "example.com",
                "PORT": "8080",
                "URL": "{{ vars.PROTO }}://{{ vars.HOST }}:{{ vars.PORT }}",
            }
        )
        result = resolver.resolve_string("{{ vars.URL }}")
        assert result == "https://example.com:8080"

    def test_mixed_content_with_filter(self):
        """Jinja filters work inside variable values via LazyVars."""
        resolver = self._make_resolver(
            {
                "HOST": "example.com",
                "UPPER": "{{ vars.HOST | upper }}",
            }
        )
        result = resolver.resolve_string("{{ vars.UPPER }}")
        assert result == "EXAMPLE.COM"

    def test_mixed_content_chained(self):
        """Chain of mixed-content variables resolves transitively."""
        resolver = self._make_resolver(
            {
                "HOST": "example.com",
                "HOST_PORT": "{{ vars.HOST }}:8080",
                "URL": "https://{{ vars.HOST_PORT }}",
            }
        )
        result = resolver.resolve_string("{{ vars.URL }}")
        assert result == "https://example.com:8080"

    def test_mixed_content_circular_safe(self):
        """Circular mixed-content variables must not infinite-loop."""
        resolver = self._make_resolver(
            {
                "A": "x-{{ vars.B }}",
                "B": "y-{{ vars.A }}",
            }
        )
        result = resolver.resolve_string("{{ vars.A }}")
        assert isinstance(result, str)

    def test_mixed_content_missing_ref_raises(self):
        """Undefined var ref inside a variable value raises UndefinedError."""
        resolver = self._make_resolver(
            {
                "URL": "https://{{ vars.MISSING }}:8080",
            }
        )
        with pytest.raises(UndefinedError):
            resolver.resolve_string("{{ vars.URL }}")

    def test_get_returns_value_of_variable_named_like_internal_attribute(self):
        """vars.get() reads only the variable map, whatever the variable is called."""
        resolver = self._make_resolver(
            {"_jinja_env": "env-value", "_raw": "raw-value", "_cache": "cache-value"}
        )
        result = resolver.resolve_string(
            "{{ vars.get('_jinja_env') }}|{{ vars.get('_raw') }}|{{ vars.get('_cache') }}"
        )
        assert result == "env-value|raw-value|cache-value"

    def test_get_unknown_internal_attribute_name_returns_default(self):
        """A name that is not a variable gets the default, even if it is an attribute."""
        resolver = self._make_resolver({"HOST": "example.com"})
        result = resolver.resolve_string(
            "{{ vars.get('_jinja_env', 'none') }}|{{ vars.get('_raw', 'none') }}"
        )
        assert result == "none|none"

    def test_items_yields_variable_values_only(self):
        """vars.items() yields the stored values for every variable name."""
        resolver = self._make_resolver(
            {"_jinja_env": "x", "_raw": "y", "HOST": "h", "URL": "https://{{ vars.HOST }}"}
        )
        result = resolver.resolve_string(
            "{% for k, v in vars.items() %}{{ k }}={{ v }};{% endfor %}"
        )
        assert result == "_jinja_env=x;_raw=y;HOST=h;URL=https://h;"
        lazy = resolver.jinja_env.globals["vars"]
        assert all(isinstance(v, str) for _, v in lazy.items())

    def test_underscore_variable_value_is_rendered(self):
        """A variable with a leading underscore still gets lazy Jinja rendering."""
        resolver = self._make_resolver({"HOST": "example.com", "_cache": "{{ vars.HOST }}:80"})
        result = resolver.resolve_string("{{ vars.get('_cache') }}")
        assert result == "example.com:80"


class TestTemplateResolverRecursive:
    """Tests for recursive value resolution."""

    def test_resolve_nested_dict(self):
        """Nested dicts with template refs should resolve correctly."""
        resolver = TemplateResolver(variables={"NESTED": "nested-value"})
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)

        value = {
            "plain": "string",
            "secret": "{{ vars.NESTED }}",
            "nested": {"inner": "{{ vars.NESTED }}"},
        }
        result = resolver.resolve_value(value)

        assert result["plain"] == "string"
        assert result["secret"] == "nested-value"
        assert result["nested"]["inner"] == "nested-value"

    def test_resolve_list(self):
        """Lists with template refs should resolve correctly."""
        resolver = TemplateResolver(variables={"ITEM": "list-value"})
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)

        value = ["plain", "{{ vars.ITEM }}", {"key": "{{ vars.ITEM }}"}]
        result = resolver.resolve_value(value)

        assert result[0] == "plain"
        assert result[1] == "list-value"
        assert result[2]["key"] == "list-value"


class TestJinjaHelpers:
    """Tests for Jinja helper exposure in secret resolver."""

    def test_create_jinja_env_exposes_all_helpers(self):
        """Jinja environment should expose secret(), env(), and file() helpers."""
        env = create_jinja_env(TemplateResolver())

        assert "secret" in env.globals
        assert "env" in env.globals
        assert "file" in env.globals

    def test_env_helper_resolves_env_var(self):
        """{{ env('VAR') }} should resolve from os.environ on a platform-config resolver."""
        os.environ["TEST_JINJA_ENV"] = "resolved-value"
        try:
            resolver = TemplateResolver(allow_env_and_file=True)
            jinja_env = create_jinja_env(resolver)
            resolver.set_jinja_env(jinja_env)
            result = resolver.resolve_string("{{ env('TEST_JINJA_ENV') }}")
            assert result == "resolved-value"
        finally:
            del os.environ["TEST_JINJA_ENV"]

    def test_env_helper_with_default(self):
        """{{ env('VAR', 'default') }} should use default when var not set."""
        os.environ.pop("UNSET_JINJA_VAR", None)
        resolver = TemplateResolver(allow_env_and_file=True)
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)
        result = resolver.resolve_string("{{ env('UNSET_JINJA_VAR', 'fallback') }}")
        assert result == "fallback"


class TestRedactSecretsInDict:
    """Tests for redacting secrets in dicts for logging."""

    def test_redact_sensitive_keys(self):
        """Keys containing 'password', 'secret', etc. should be redacted."""
        data = {
            "username": "admin",
            "password": "super-secret",
            "api_key": "key-123",
            "database_url": "postgres://...",
        }

        result = redact_secrets_in_dict(data)

        assert result["username"] == "admin"
        assert result["password"] == "***REDACTED***"
        assert result["api_key"] == "***REDACTED***"
        assert result["database_url"] == "postgres://..."

    def test_redact_secret_refs(self):
        """Secret reference strings should be redacted."""
        data = {
            "config": "{{ secret('vault_local://path/to/secret/key') }}",
            "env_secret": "{{ env('SECRET_VAR') }}",
            "plain": "just a string",
        }

        result = redact_secrets_in_dict(data)

        assert result["config"] == "***REDACTED***"
        assert result["env_secret"] == "***REDACTED***"
        assert result["plain"] == "just a string"

    def test_redact_nested(self):
        """Nested dicts should be redacted recursively."""
        data = {
            "auth": {
                "token": "secret-token",
                "user": "admin",
            },
        }

        result = redact_secrets_in_dict(data)

        # Key-based redaction takes precedence: when the key itself suggests
        # sensitive content (e.g., "auth"), redact the entire value, even if
        # it's a nested dict.
        assert result["auth"] == "***REDACTED***"


class TestWorkerSecretsIntegration:
    """Tests for worker secrets resolver integration.

    These tests verify that the TemplateResolver correctly resolves
    secrets in step config and params, which is the core functionality
    used by the worker's resolve_step_templates activity.
    """

    def test_resolve_step_templates_with_variable_refs(self):
        """TemplateResolver should resolve variable references in config/params."""
        config = {
            "url": "https://api.example.com",
            "auth_token": "{{ vars.API_TOKEN }}",
        }
        params = {
            "user": "admin",
            "password": "{{ vars.API_TOKEN }}",
        }

        resolver = TemplateResolver(variables={"API_TOKEN": "secret-token-123"})
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)
        resolved_config = resolver.resolve_value(config)
        resolved_params = resolver.resolve_value(params)

        assert resolved_config["url"] == "https://api.example.com"
        assert resolved_config["auth_token"] == "secret-token-123"
        assert resolved_params["user"] == "admin"
        assert resolved_params["password"] == "secret-token-123"

    def test_resolve_step_templates_with_nested_refs(self):
        """Nested config with references should resolve recursively."""
        config = {
            "headers": {
                "Authorization": "{{ vars.NESTED_SECRET }}",
                "Content-Type": "application/json",
            },
            "options": ["plain", "{{ vars.NESTED_SECRET }}"],
        }

        resolver = TemplateResolver(variables={"NESTED_SECRET": "nested-value"})
        jinja_env = create_jinja_env(resolver)
        resolver.set_jinja_env(jinja_env)
        resolved = resolver.resolve_value(config)

        assert resolved["headers"]["Authorization"] == "nested-value"
        assert resolved["headers"]["Content-Type"] == "application/json"
        assert resolved["options"][0] == "plain"
        assert resolved["options"][1] == "nested-value"

    def test_resolve_step_templates_plain_values_unchanged(self):
        """Plain values without references should pass through unchanged."""
        config = {
            "timeout": 30,
            "retries": 3,
            "enabled": True,
            "tags": ["tag1", "tag2"],
        }

        resolver = TemplateResolver()
        resolved = resolver.resolve_value(config)

        assert resolved["timeout"] == 30
        assert resolved["retries"] == 3
        assert resolved["enabled"] is True
        assert resolved["tags"] == ["tag1", "tag2"]


class TestSecretNameValidation:
    """Tests for secret name validation and sanitization logic.

    These tests verify the validation patterns used in the secrets router.
    Note: We can't import the actual router functions here due to module naming
    conflicts (our 'secrets' package conflicts with Python's stdlib 'secrets').
    Instead, we replicate the validation logic to verify correctness.
    """

    def test_validate_rejects_path_traversal(self):
        """Names with '..' should be rejected."""
        from urllib.parse import unquote

        def validate_name(name: str) -> bool:
            """Replicate the validation logic from the router."""
            decoded = unquote(name)
            if "\x00" in decoded:
                return False
            if "\\" in decoded:
                return False
            if ".." in decoded:
                return False
            return not (decoded.startswith("/") or decoded.startswith("\\"))

        invalid_names = [
            "../../../etc/passwd",
            "secret../other",
            "..hidden",
        ]
        for name in invalid_names:
            assert not validate_name(name), f"Expected '{name}' to be rejected"

    def test_validate_rejects_absolute_paths(self):
        """Names starting with '/' should be rejected."""
        from urllib.parse import unquote

        def validate_name(name: str) -> bool:
            decoded = unquote(name)
            return not (decoded.startswith("/") or decoded.startswith("\\"))

        invalid_names = [
            "/etc/passwd",
            "/var/log/app.log",
        ]
        for name in invalid_names:
            assert not validate_name(name), f"Expected '{name}' to be rejected"

    def test_validate_rejects_backslashes(self):
        """Names with backslashes should be rejected."""
        from urllib.parse import unquote

        def validate_name(name: str) -> bool:
            decoded = unquote(name)
            return "\\" not in decoded

        assert not validate_name("secret\\path")

    def test_validate_rejects_null_bytes(self):
        """Names with null bytes should be rejected."""

        def validate_name(name: str) -> bool:
            return "\x00" not in name

        assert not validate_name("secret\x00hidden")

    def test_validate_rejects_encoded_traversal(self):
        """URL-encoded path traversal should be rejected."""
        from urllib.parse import unquote

        def validate_name(name: str) -> bool:
            decoded = unquote(name)
            return ".." not in decoded

        # %2e = .
        assert not validate_name("%2e%2e/secret")

    def test_validate_accepts_valid_names(self):
        """Valid names should pass validation."""
        from urllib.parse import unquote

        def validate_name(name: str) -> bool:
            decoded = unquote(name)
            if "\x00" in decoded:
                return False
            if "\\" in decoded:
                return False
            if ".." in decoded:
                return False
            return not (decoded.startswith("/") or decoded.startswith("\\"))

        valid_names = [
            "database-password",
            "api_key",
            "my.secret.with.dots",
            "simple",
            "CamelCase",
            "with-numbers-123",
            "underscore_name",
        ]
        for name in valid_names:
            assert validate_name(name), f"Expected '{name}' to be accepted"

    def test_generate_folder_format(self):
        """Folder paths should follow the expected format."""

        def generate_folder(org_id, name: str) -> str:
            org_slug = str(org_id) if org_id else "default"
            safe_name = name.lower().replace(" ", "-").replace("/", "-")
            return f"orgs/{org_slug}/secrets/{safe_name}"

        # Test with default org
        folder = generate_folder(None, "my-secret")
        assert folder == "orgs/default/secrets/my-secret"

        # Test sanitization
        folder = generate_folder(None, "My Secret Name")
        assert folder == "orgs/default/secrets/my-secret-name"

        # Test slash replacement
        folder = generate_folder(None, "path/to/secret")
        assert folder == "orgs/default/secrets/path-to-secret"


class TestCustomJinjaFilters:
    """Tests for Ansible-inspired custom Jinja2 filters."""

    def _render(self, template_str: str, **ctx: object) -> str:
        env = create_jinja_env(TemplateResolver())
        tmpl = env.from_string(template_str)
        return tmpl.render(**ctx)

    # ── bool filter ──────────────────────────────────────────────────

    @pytest.mark.parametrize(
        "input_val,expected",
        [
            ("true", "True"),
            ("True", "True"),
            ("TRUE", "True"),
            ("yes", "True"),
            ("Yes", "True"),
            ("1", "True"),
            ("on", "True"),
            ("false", "False"),
            ("False", "False"),
            ("no", "False"),
            ("0", "False"),
            ("off", "False"),
            ("", "False"),
        ],
    )
    def test_bool_filter_values(self, input_val: str, expected: str) -> None:
        result = self._render("{{ val | bool }}", val=input_val)
        assert result == expected

    def test_bool_filter_invalid_raises(self) -> None:
        with pytest.raises(ValueError, match="Cannot convert"):
            self._render("{{ val | bool }}", val="maybe")

    def test_bool_filter_with_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_BOOL_FILTER", "yes")
        resolver = TemplateResolver(allow_env_and_file=True)
        env = create_jinja_env(resolver)
        resolver.set_jinja_env(env)
        result = resolver.resolve_string("{{ env('TEST_BOOL_FILTER') | bool }}")
        assert result == "True"

    # ── quote filter ─────────────────────────────────────────────────

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("nginx", "nginx"),
            ("/opt/app-1.2", "/opt/app-1.2"),
            ("a b", "'a b'"),
            ("nginx; rm -rf ~", "'nginx; rm -rf ~'"),
            ("it's", "'it'\"'\"'s'"),
            ("$(id)", "'$(id)'"),
            ("", "''"),
            (None, "''"),
            (8080, "8080"),
        ],
    )
    def test_quote_filter_makes_one_literal_shell_word(self, value: object, expected: str) -> None:
        import shlex

        rendered = self._render("{{ val | quote }}", val=value)
        assert rendered == expected
        # A POSIX shell reads it back as exactly one word with the original text.
        assert shlex.split(rendered) == ["" if value is None else str(value)]

    @pytest.mark.parametrize("value", ["ok\nid #", "ok\rid", "trailing\n"])
    def test_quote_filter_refuses_a_line_break(self, value: str) -> None:
        """Step commands are split into lines after rendering, which would cut the word."""
        with pytest.raises(ValueError, match="line break"):
            self._render("{{ val | quote }}", val=value)

    # ── ternary filter ───────────────────────────────────────────────

    def test_ternary_true(self) -> None:
        assert self._render("{{ val | ternary('yes', 'no') }}", val=True) == "yes"

    def test_ternary_false(self) -> None:
        assert self._render("{{ val | ternary('yes', 'no') }}", val=False) == "no"

    def test_ternary_none_with_none_val(self) -> None:
        assert self._render("{{ val | ternary('yes', 'no', 'unknown') }}", val=None) == "unknown"

    # ── regex_replace filter ─────────────────────────────────────────

    def test_regex_replace(self) -> None:
        result = self._render("{{ val | regex_replace('[0-9]+', 'NUM') }}", val="port 8080 host")
        assert result == "port NUM host"

    # ── regex_search filter ──────────────────────────────────────────

    def test_regex_search_match(self) -> None:
        result = self._render(r"{{ val | regex_search('\\d+') }}", val="port 8080 host")
        assert result == "8080"

    def test_regex_search_no_match(self) -> None:
        result = self._render(r"{{ val | regex_search('\\d+') }}", val="no digits")
        assert result == ""

    # ── mandatory filter ─────────────────────────────────────────────

    def test_mandatory_passes_when_set(self) -> None:
        assert self._render("{{ val | mandatory }}", val="hello") == "hello"

    def test_mandatory_raises_when_none(self) -> None:
        with pytest.raises(ValueError, match="value is required"):
            self._render("{{ val | mandatory }}", val=None)

    def test_mandatory_raises_when_empty(self) -> None:
        with pytest.raises(ValueError, match="value is required"):
            self._render("{{ val | mandatory }}", val="  ")

    def test_mandatory_custom_message(self) -> None:
        with pytest.raises(ValueError, match="HOST must be set"):
            self._render("{{ val | mandatory('HOST must be set') }}", val="")

    # ── filters registered in env ────────────────────────────────────

    def test_all_custom_filters_registered(self) -> None:
        env = create_jinja_env(TemplateResolver())
        for name in ("bool", "ternary", "regex_replace", "regex_search", "mandatory"):
            assert name in env.filters, f"Filter '{name}' not registered"
