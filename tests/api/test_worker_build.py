# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Whether a worker is in step with the API: its build and its step handlers."""

from __future__ import annotations

import pytest

from apps.api.services.worker_build import (
    api_handler_ids,
    build_matches,
    missing_handlers,
    worker_build_status,
)
from packages.core.version import UNKNOWN, BuildInfo

API = BuildInfo(version="1.4.0", commit="aaaa111", build_date="2026-11-21")
API_OUTSIDE_AN_IMAGE = BuildInfo(version="1.4.0", commit=UNKNOWN, build_date=UNKNOWN)


@pytest.mark.parametrize(
    ("version", "commit", "expected"),
    [
        ("1.4.0", "aaaa111", True),
        # Another release.
        ("1.3.9", "aaaa111", False),
        # The same release built from another commit: every image of the main
        # branch says the same release, so only the commit tells them apart.
        ("1.4.0", "bbbb222", False),
        # A worker started outside a published image does not know its commit.
        ("1.4.0", UNKNOWN, True),
        ("1.4.0", None, True),
        ("1.4.0", "  ", True),
        # A worker from before it could report.
        (None, None, None),
        ("", "aaaa111", None),
        (UNKNOWN, "aaaa111", None),
    ],
)
def test_build_matches(version: str | None, commit: str | None, expected: bool | None) -> None:
    assert build_matches(version, commit, api=API) is expected


def test_an_api_that_does_not_know_its_commit_compares_releases_only() -> None:
    assert build_matches("1.4.0", "bbbb222", api=API_OUTSIDE_AN_IMAGE) is True
    assert build_matches("1.3.9", "bbbb222", api=API_OUTSIDE_AN_IMAGE) is False


def test_missing_handlers_lists_what_the_api_offers_and_the_worker_lacks() -> None:
    offered = ["shell.run", "container.run", "tf.plan"]

    assert missing_handlers(["shell.run"], offered=offered) == ["container.run", "tf.plan"]
    assert missing_handlers(offered, offered=offered) == []


def test_a_handler_only_the_worker_carries_is_not_a_fault() -> None:
    """Nothing can ask for a step the editor never offers."""
    assert missing_handlers(["shell.run", "site.custom"], offered=["shell.run"]) == []


def test_handlers_not_reported_are_not_known_rather_than_all_missing() -> None:
    assert missing_handlers(None, offered=["shell.run"]) is None
    # An empty list is a report: this worker carries nothing.
    assert missing_handlers([], offered=["shell.run"]) == ["shell.run"]


def test_missing_handlers_defaults_to_the_installed_handlers() -> None:
    offered = api_handler_ids()
    assert offered, "the test environment installs the step-handler wheels"
    lacking = sorted(offered)[0]

    assert missing_handlers(offered - {lacking}) == [lacking]


@pytest.mark.parametrize(
    ("version", "commit", "handlers", "in_step"),
    [
        ("1.4.0", "aaaa111", ["shell.run"], True),
        ("1.3.9", "aaaa111", ["shell.run"], False),
        ("1.4.0", "aaaa111", [], False),
        ("1.4.0", "aaaa111", None, False),
        (None, None, ["shell.run"], False),
        (None, None, None, False),
    ],
)
def test_in_step_needs_both_to_be_known_and_good(
    version: str | None, commit: str | None, handlers: list[str] | None, in_step: bool
) -> None:
    status = worker_build_status(version, commit, handlers, api=API, offered=["shell.run"])

    assert status.in_step is in_step
