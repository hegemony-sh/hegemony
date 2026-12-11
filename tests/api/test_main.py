# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for API startup helpers."""

import pytest

from apps.api.main import _should_warn_for_memory_ticket_store


@pytest.mark.parametrize(
    ("ticket_store", "environment"),
    [
        ("memory", "staging"),
        ("memory", "prod"),
        ("memory", "production"),
        ("MEMORY", "prod"),
    ],
)
def test_memory_ticket_store_warning_in_production_like_environments(
    ticket_store: str, environment: str
) -> None:
    """Production-like environments should warn about the in-memory ticket store."""
    assert _should_warn_for_memory_ticket_store(ticket_store, environment)


@pytest.mark.parametrize(
    ("ticket_store", "environment"),
    [
        ("memory", "dev"),
        ("memory", "qa"),
        ("valkey", "staging"),
        ("valkey", "prod"),
    ],
)
def test_memory_ticket_store_warning_skips_non_matching_cases(
    ticket_store: str, environment: str
) -> None:
    """Only the in-memory backend in production-like envs should trigger the warning."""
    assert not _should_warn_for_memory_ticket_store(ticket_store, environment)
