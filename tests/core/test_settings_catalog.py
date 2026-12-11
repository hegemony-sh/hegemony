# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The settings catalog classifies every platform setting, and nothing else."""

from __future__ import annotations

import pytest

from packages.core.settings import Settings
from packages.core.settings_catalog import (
    ENV_ONLY_REASONS,
    GROUPS,
    catalog_problems,
    is_secret_name,
    redact_credentials,
    setting_meta,
)


def test_every_setting_is_classified() -> None:
    # A new Settings field must be given a group (and, where it applies, marked
    # secret, environment-only or security-sensitive) in settings_catalog.py.
    assert catalog_problems(set(Settings.model_fields)) == []


def test_catalog_reports_unclassified_and_stale_names() -> None:
    problems = catalog_problems({*Settings.model_fields, "brand_new_setting"} - {"log_level"})

    assert "brand_new_setting is a setting but has no group in the catalog" in problems
    assert "log_level is in the catalog but is not a setting" in problems


def test_every_env_only_reason_has_an_explanation() -> None:
    for name in Settings.model_fields:
        meta = setting_meta(name)
        if meta.env_only is not None:
            assert meta.env_only in ENV_ONLY_REASONS
        assert meta.group in dict(GROUPS)


@pytest.mark.parametrize(
    "name",
    [
        "pat_pepper",
        "pat_pepper_previous",
        "worker_client_secret",
        "scheduler_client_secret",
        "container_sandbox_token",
        "tf_state_encryption_key",
        "s3_secret_access_key",
    ],
)
def test_key_material_is_secret_and_environment_only(name: str) -> None:
    meta = setting_meta(name)

    assert meta.secret
    assert not meta.editable


def test_a_setting_missing_from_the_catalog_is_hidden() -> None:
    meta = setting_meta("not_a_setting")

    assert meta.secret
    assert not meta.editable


@pytest.mark.parametrize(
    ("name", "secret"),
    [
        ("token_key", True),
        ("api_token", True),
        ("client_secret", True),
        ("password", True),
        ("token_public_key_path", False),
        ("backend_url", False),
        ("bucket", False),
        ("monkey_business", False),
    ],
)
def test_secret_names(name: str, secret: bool) -> None:
    assert is_secret_name(name) is secret


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("postgresql+asyncpg://hg:s3cret@db:5432/hg", "postgresql+asyncpg://hg:***@db:5432/hg"),
        ("valkey://:pw@valkey:6379/0", "valkey://:***@valkey:6379/0"),
        ("http://a:1@x,https://b:2@y", "http://a:***@x,https://b:***@y"),
        (
            "postgresql+asyncpg://hegemony:strong,db-password@db:5432/hegemony",
            "postgresql+asyncpg://hegemony:***@db:5432/hegemony",
        ),
        ("valkey://u:p@ss@valkey:6379/0", "valkey://u:***@valkey:6379/0"),
        ("http://a,b:secret@host", "http://a,b:***@host"),
        ("http://host:8080/x,http://u:p@y/z", "http://host:8080/x,http://u:***@y/z"),
        ("http://user@host/path", "http://user@host/path"),
        ("http://host:8080/path", "http://host:8080/path"),
        (42, 42),
        (None, None),
    ],
)
def test_redact_credentials(value: object, expected: object) -> None:
    assert redact_credentials(value) == expected
