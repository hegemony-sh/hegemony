# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``GET /system/version``: the release and build, for signed-in callers only."""

from __future__ import annotations

import pytest

from packages.core import get_settings
from packages.core.version import BUILD_COMMIT_ENV, BUILD_DATE_ENV, HEGEMONY_VERSION

COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.asyncio
async def test_reports_the_release_and_build(api_client, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", True)
    monkeypatch.setenv(BUILD_COMMIT_ENV, COMMIT)
    monkeypatch.setenv(BUILD_DATE_ENV, "2026-11-18T10:00:00Z")

    response = await api_client.get("/system/version")

    assert response.status_code == 200
    assert response.json() == {
        "version": HEGEMONY_VERSION,
        "commit": COMMIT,
        "build_date": "2026-11-18T10:00:00Z",
    }


@pytest.mark.asyncio
async def test_refuses_an_anonymous_caller(api_client, monkeypatch) -> None:
    """The version tells an outsider which known vulnerabilities apply."""
    monkeypatch.setattr(get_settings(), "auth_disabled", False)

    response = await api_client.get("/system/version")

    assert response.status_code == 401
    assert "version" not in response.json()
