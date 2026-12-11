# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The session-ticket store's settings under their Valkey names, and the older ones.

The shared store is Valkey. A deployment set up before the rename still sets
the older store name and variables; those keep working, and a variable under
the new name wins over its older one.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from packages.core.settings import Settings

_BASE: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://test:test@localhost/test",
    "temporal_host": "temporal:7233",
    "auth_disabled": True,
    # Read only the environment the test sets, never a developer's .env file.
    "_env_file": None,
}
_OLD_PREFIX = "HEGEMONY_BFF_TICKET_REDIS_"
_NEW_PREFIX = "HEGEMONY_BFF_TICKET_VALKEY_"


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for prefix in (_OLD_PREFIX, _NEW_PREFIX):
        for suffix in ("URL", "SOCKET_CONNECT_TIMEOUT_SECONDS", "SOCKET_TIMEOUT_SECONDS"):
            monkeypatch.delenv(prefix + suffix, raising=False)
    monkeypatch.delenv("HEGEMONY_BFF_TICKET_STORE", raising=False)


def test_the_valkey_store_reads_the_valkey_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "valkey")
    monkeypatch.setenv(_NEW_PREFIX + "URL", "valkey://valkey:6379/0")
    monkeypatch.setenv(_NEW_PREFIX + "SOCKET_TIMEOUT_SECONDS", "7")
    settings = Settings(**_BASE)
    assert settings.bff_ticket_store == "valkey"
    assert settings.bff_ticket_valkey_url == "valkey://valkey:6379/0"
    assert settings.bff_ticket_valkey_socket_timeout_seconds == 7.0


def test_the_older_store_name_and_variables_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "Redis")
    monkeypatch.setenv(_OLD_PREFIX + "URL", "valkey://old:6379/0")
    monkeypatch.setenv(_OLD_PREFIX + "SOCKET_CONNECT_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv(_OLD_PREFIX + "SOCKET_TIMEOUT_SECONDS", "9")
    settings = Settings(**_BASE)
    assert settings.bff_ticket_store == "valkey"
    assert settings.bff_ticket_valkey_url == "valkey://old:6379/0"
    assert settings.bff_ticket_valkey_socket_connect_timeout_seconds == 3.0
    assert settings.bff_ticket_valkey_socket_timeout_seconds == 9.0


def test_a_valkey_variable_wins_over_its_older_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_OLD_PREFIX + "URL", "valkey://old:6379/0")
    monkeypatch.setenv(_NEW_PREFIX + "URL", "valkey://new:6379/0")
    assert Settings(**_BASE).bff_ticket_valkey_url == "valkey://new:6379/0"


def test_the_valkey_store_needs_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "valkey")
    with pytest.raises(ValidationError, match="HEGEMONY_BFF_TICKET_VALKEY_URL is required"):
        Settings(**_BASE)


def test_an_unknown_store_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_BFF_TICKET_STORE", "memcached")
    with pytest.raises(ValidationError, match="must be 'memory' or 'valkey'"):
        Settings(**_BASE)
