# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""HEGEMONY_API_WORKERS: how many API server processes run.

One Python process uses at most one CPU, so more processes let the API use
more of the machine. In dev the server reloads on code changes, which uvicorn
does with one process only. In production several processes need the Valkey
ticket store: an in-memory ticket made by one process is unknown to the
others, so a live update stream would fail whenever it reached another one.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from apps.api.run import _process_options

_BASE = {
    "database_url": "postgresql+asyncpg://test:test@localhost/test",
    "temporal_host": "temporal:7233",
}
_PRODUCTION = {
    **_BASE,
    "environment": "production",
    "auth_disabled": False,
    "pat_pepper": "x" * 44,
    "keycloak_issuer": "https://keycloak.example.com/realms/hegemony",
}


def _settings(**overrides):
    from packages.core.settings import Settings

    return Settings(**overrides)


def test_one_process_by_default() -> None:
    assert _settings(**_BASE, auth_disabled=True).api_workers == 1


@pytest.mark.parametrize("environment", ["production", "perf", "staging"])
def test_outside_dev_the_server_runs_that_many_processes(environment: str) -> None:
    assert _process_options(environment, 4) == {"reload": False, "workers": 4}


def test_dev_reloads_with_one_process_whatever_the_setting() -> None:
    assert _process_options("dev", 4) == {"reload": True, "workers": 1}


@pytest.mark.parametrize("value", [0, -1, 65])
def test_a_count_out_of_range_is_refused(value: int) -> None:
    with pytest.raises(ValidationError):
        _settings(**_BASE, auth_disabled=True, api_workers=value)


def test_production_refuses_several_processes_with_in_memory_tickets() -> None:
    with pytest.raises(ValidationError, match="HEGEMONY_BFF_TICKET_STORE='valkey'"):
        _settings(**_PRODUCTION, api_workers=2)


def test_production_takes_several_processes_with_the_valkey_ticket_store() -> None:
    settings = _settings(
        **_PRODUCTION,
        api_workers=4,
        bff_ticket_store="valkey",
        HEGEMONY_BFF_TICKET_VALKEY_URL="valkey://valkey:6379/0",
    )
    assert settings.api_workers == 4


def test_production_takes_one_process_with_in_memory_tickets() -> None:
    assert _settings(**_PRODUCTION).api_workers == 1


def test_outside_production_in_memory_tickets_allow_several_processes() -> None:
    """The load-test stack runs several processes without Valkey (no SSE there)."""
    assert (
        _settings(**_BASE, auth_disabled=True, environment="perf", api_workers=4).api_workers == 4
    )
