# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Service tokens for tests of the API's internal routes.

The real check validates a Keycloak token (``apps/api/auth/service_identity``,
covered with signed tokens in ``tests/api/auth/test_service_identity.py``).
Route tests only need "this bearer token is the worker" or "is the
scheduler", so this swaps the token check for a fixed table.
"""

from __future__ import annotations

import pytest

from apps.api.auth import rbac_middleware
from apps.api.auth.service_identity import ServiceIdentity, ServiceTokenRejected

WORKER_TOKEN = "test-worker-service-token"
SCHEDULER_TOKEN = "test-scheduler-service-token"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


WORKER_HEADERS = bearer(WORKER_TOKEN)
SCHEDULER_HEADERS = bearer(SCHEDULER_TOKEN)


def use_service_tokens(
    monkeypatch: pytest.MonkeyPatch,
    *,
    worker: str = WORKER_TOKEN,
    scheduler: str = SCHEDULER_TOKEN,
) -> None:
    """Make ``worker`` and ``scheduler`` the bearer tokens of those services."""
    table = {
        worker: ServiceIdentity(kind="worker", client_id="hegemony-worker", subject="svc-worker"),
        scheduler: ServiceIdentity(
            kind="scheduler", client_id="hegemony-scheduler", subject="svc-scheduler"
        ),
    }

    def identify(token: str) -> ServiceIdentity:
        try:
            return table[token]
        except KeyError:
            raise ServiceTokenRejected("service_token_invalid", "Invalid service token") from None

    monkeypatch.setattr(rbac_middleware, "identify_service", identify)
