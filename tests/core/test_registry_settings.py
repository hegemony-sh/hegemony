# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry's settings: the platform's host name and the extension's own.

HEGEMONY_REGISTRY_HOST stays a platform setting, checked whether or not the
registry extension is installed or on: a container.build step names the
images it keeps in the sandbox under it when no registry runs, so a malformed
host must stop the services at startup. The extension's own settings
(HEGEMONY_REGISTRY_URL, _BUCKET, ...) are checked when the platform discovers
it; settings that do not validate refuse the extension.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hegemony_registry.settings import RegistrySettings


def _settings(**overrides):
    from packages.core.settings import Settings

    return Settings(
        database_url="postgresql+asyncpg://test:test@localhost/test",
        temporal_host="temporal:7233",
        **overrides,
    )


@pytest.mark.parametrize(
    "host",
    ["registry.hegemony.internal", "registry.example.com:5000", "registry:5000", "localhost"],
)
def test_a_registry_host_is_accepted(host: str) -> None:
    assert _settings(registry_host=host).registry_host == host


@pytest.mark.parametrize(
    "host",
    [
        "",
        "  ",
        "https://registry.example.com",
        "registry.example.com/path",
        # A bare word is a Docker Hub namespace, not a registry, to Docker.
        "registry",
    ],
)
def test_a_malformed_registry_host_is_refused(host: str) -> None:
    with pytest.raises((ValueError, ValidationError), match="HEGEMONY_REGISTRY_HOST"):
        _settings(registry_host=host)


def test_the_extension_reads_its_own_variables(monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_REGISTRY_URL", "http://zot.internal:5000/")
    monkeypatch.setenv("HEGEMONY_REGISTRY_BUCKET", " images ")
    monkeypatch.setenv("HEGEMONY_REGISTRY_TRANSFER_DIR", "/var/tmp/imports")
    settings = RegistrySettings()
    assert settings.url == "http://zot.internal:5000"
    assert settings.zot_url == "http://zot.internal:5000"
    assert settings.bucket == "images"
    assert settings.transfer_dir == "/var/tmp/imports"
    monkeypatch.setenv("HEGEMONY_REGISTRY_BACKEND_URL", "https://zot.example.com")
    assert RegistrySettings().zot_url == "https://zot.example.com"


@pytest.mark.parametrize(
    ("field", "value", "variable"),
    [
        ("url", "registry.hegemony.internal", "HEGEMONY_REGISTRY_URL"),
        ("url", "http://registry.hegemony.internal/v2", "HEGEMONY_REGISTRY_URL"),
        # No host, a query, a fragment: a base URL is a scheme and a host only.
        ("url", "http://?token=x", "HEGEMONY_REGISTRY_URL"),
        ("url", "https://zot.example?x=1", "HEGEMONY_REGISTRY_URL"),
        ("url", "https://zot.example#v2", "HEGEMONY_REGISTRY_URL"),
        ("url", "ftp://zot.example", "HEGEMONY_REGISTRY_URL"),
        ("backend_url", "zot:5000", "HEGEMONY_REGISTRY_BACKEND_URL"),
        ("bucket", "  ", "HEGEMONY_REGISTRY_BUCKET"),
    ],
)
def test_the_extension_refuses_settings_that_cannot_work(field, value, variable) -> None:
    with pytest.raises(ValidationError, match=variable):
        RegistrySettings(**{field: value})


SECRET = "zot-store-secret-0123456789abcdef"


def test_zots_own_s3_key_is_read_as_a_pair(monkeypatch) -> None:
    monkeypatch.setenv("HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID", " hegemony-registry ")
    monkeypatch.setenv("HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY", SECRET)
    settings = RegistrySettings()
    assert settings.zot_s3_access_key_id == "hegemony-registry"
    assert settings.zot_s3_secret_access_key == SECRET
    # Unset, zot uses the platform's key.
    assert (
        RegistrySettings(zot_s3_access_key_id="", zot_s3_secret_access_key="").zot_s3_access_key_id
        == ""
    )


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"zot_s3_access_key_id": "hegemony-registry"}, "together"),
        ({"zot_s3_secret_access_key": SECRET}, "together"),
        (
            {"zot_s3_access_key_id": "zot key", "zot_s3_secret_access_key": SECRET},
            "letters, digits",
        ),
        ({"zot_s3_access_key_id": "z/1", "zot_s3_secret_access_key": SECRET}, "letters, digits"),
        ({"zot_s3_access_key_id": "zot", "zot_s3_secret_access_key": "short"}, "at least 16"),
        ({"zot_s3_access_key_id": "zot", "zot_s3_secret_access_key": f" {SECRET}"}, "no space"),
    ],
)
def test_zots_own_s3_key_that_cannot_work_is_refused(values, message) -> None:
    with pytest.raises(ValidationError, match=message):
        RegistrySettings(**values)
