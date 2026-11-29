# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A stand-in Keycloak token endpoint and clock for the service login's tests.

``install_fake_keycloak`` points ``packages.core.service_auth`` at them: logins
go to :class:`FakeKeycloak`, time comes from :class:`Clock`, and a renewal runs
in place, so a test sees its effect on the next call.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from packages.core import service_auth
from packages.core.settings import get_settings

SECRET = "worker-secret-that-must-never-be-logged"


class FakeKeycloak:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses: list[httpx.Response | Exception] = []
        self.issued = 0
        self.clock = Clock()

    def post(self, url: str, *, data: dict, timeout: float, **kwargs: Any):
        assert "auth" not in kwargs, "credentials go in the form body, not a Basic header"
        self.calls.append({"url": url, "data": data})
        if self.responses:
            result = self.responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        self.issued += 1
        return httpx.Response(200, json={"access_token": f"token-{self.issued}", "expires_in": 300})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def install_fake_keycloak(monkeypatch: pytest.MonkeyPatch) -> FakeKeycloak:
    """Log this process in as a worker against a fresh :class:`FakeKeycloak`.

    Call :func:`packages.core.service_auth.reset_service_token` when the test ends.
    """
    fake = FakeKeycloak()
    monkeypatch.setattr(service_auth.httpx, "post", fake.post)
    monkeypatch.setattr(service_auth.time, "monotonic", fake.clock)
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_disabled", False)
    monkeypatch.setattr(settings, "keycloak_issuer", "http://keycloak:8081/realms/hegemony/")
    monkeypatch.setattr(settings, "worker_client_id", "hegemony-worker")
    monkeypatch.setattr(settings, "worker_client_secret", SECRET)
    monkeypatch.setattr(settings, "scheduler_client_id", "hegemony-scheduler")
    monkeypatch.setattr(settings, "scheduler_client_secret", "scheduler-secret")
    monkeypatch.setattr(service_auth, "_start_renewal", service_auth._renew)
    service_auth.reset_service_token()
    # Restored after the test: the process default is no kind at all.
    monkeypatch.setattr(service_auth._state, "kind", None)
    service_auth.set_service_kind("worker")
    return fake
