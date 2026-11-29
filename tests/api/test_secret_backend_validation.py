# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the shared secret-backend validation service.

Covers the placeholder syntax rules (both quote styles), the nested sensitive-field
policy, and the folder security checks shared by routers and platform-sync adapters.
"""

import random
import re
import time

import pytest

from apps.api.services.secret_backend_validation import (
    SecretBackendValidationError,
    validate_folder_security,
    validate_placeholder_refs,
)


class TestPlaceholderQuoteStyles:
    """Single- and double-quoted placeholders are both valid — the reference-scanning
    regexes already treated them alike, so rejecting one style here was pure drift."""

    def test_single_quoted_placeholders_accepted(self):
        validate_placeholder_refs(
            {
                "token": "{{ env('VAULT_TOKEN') }}",
                "secret_id": "{{ file('secret_id_file') }}",
                "password": "{{ secret('boot://path/key') }}",
            }
        )

    def test_double_quoted_placeholders_accepted(self):
        validate_placeholder_refs(
            {
                "token": '{{ env("VAULT_TOKEN") }}',
                "secret_id": '{{ file("secret_id_file") }}',
                "password": '{{ secret("boot://path/key") }}',
            }
        )

    def test_mismatched_quotes_rejected(self):
        with pytest.raises(SecretBackendValidationError, match="Invalid template"):
            validate_placeholder_refs({"address": "{{ env('VAULT_TOKEN\") }}"})

    def test_env_default_argument_both_styles(self):
        validate_placeholder_refs({"address": "{{ env('VAR', 'fallback') }}"})
        validate_placeholder_refs({"address": '{{ env("VAR", "fallback") }}'})

    def test_env_fallback_value_rejected_in_sensitive_field(self):
        with pytest.raises(SecretBackendValidationError, match="env\\(\\) fallback"):
            validate_placeholder_refs({"token": "{{ env('T', 'hunter2') }}"})
        with pytest.raises(SecretBackendValidationError, match="env\\(\\) fallback"):
            validate_placeholder_refs({"auth": {"token": '{{ env("T", "hunter2") }}'}})

    def test_env_without_fallback_accepted_in_sensitive_field(self):
        validate_placeholder_refs({"token": "{{ env('T') }}"})
        validate_placeholder_refs({"token": "{{ env('T', '') }}"})

    def test_plaintext_sensitive_field_still_rejected(self):
        with pytest.raises(SecretBackendValidationError, match="Sensitive field 'token'"):
            validate_placeholder_refs({"token": "hvs.plaintext"})


class TestNestedSensitiveFields:
    def test_plaintext_in_nested_dict_rejected(self):
        with pytest.raises(SecretBackendValidationError, match="Sensitive field 'token'"):
            validate_placeholder_refs({"auth": {"token": "hvs.plaintext"}})

    def test_invalid_template_in_list_rejected(self):
        with pytest.raises(SecretBackendValidationError, match="Invalid template"):
            validate_placeholder_refs({"servers": ["{{ not_a_helper('x') }}"]})

    def test_valid_nested_placeholders_accepted(self):
        validate_placeholder_refs(
            {"auth": {"token": "{{ env('TOKEN') }}"}, "endpoints": ["https://vault:8200"]}
        )

    def test_sensitive_key_applies_to_list_members(self):
        with pytest.raises(SecretBackendValidationError, match="Sensitive field 'password'"):
            validate_placeholder_refs({"password": ["plaintext-in-list"]})


class TestFolderSecurity:
    @pytest.mark.parametrize(
        "folder",
        [
            "../outside",
            "/absolute/path",
            "a//b",
            "a\\b",
            "a\x00b",
            "%2e%2e/encoded-traversal",
        ],
    )
    def test_unsafe_folders_rejected(self, folder):
        with pytest.raises(SecretBackendValidationError):
            validate_folder_security(folder)

    @pytest.mark.parametrize(
        "folder",
        [
            "orgs/default/secrets/db",
            "Engineering Team/db password",  # backend-native names may contain spaces
        ],
    )
    def test_safe_folders_accepted(self, folder):
        validate_folder_security(folder)


class TestTemplateBlockSplitting:
    """The block splitter matches the lazy-regex reading of a value, in linear time."""

    _LAZY = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)

    def test_matches_the_lazy_regex_reading(self):
        from apps.api.services.secret_backend_validation import _split_template_blocks

        pieces = ["{", "}", "%", "a", " ", "{{", "}}", "{%", "%}", "\n"]
        rng = random.Random(7)
        for _ in range(20_000):
            value = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 24)))
            blocks, outside = _split_template_blocks(value)
            assert blocks == self._LAZY.findall(value), value
            assert outside == self._LAZY.sub("", value), value

    @pytest.mark.parametrize("value", ["{{" * 50_000, "{%" * 50_000, "{{%" * 40_000])
    def test_unclosed_openers_are_handled_quickly(self, value):
        from apps.api.services.secret_backend_validation import _split_template_blocks

        started = time.perf_counter()
        assert _split_template_blocks(value) == ([], value)
        assert time.perf_counter() - started < 1.0
