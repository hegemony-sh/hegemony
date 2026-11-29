# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The default organization's identity, as the API and the worker both read it."""

import importlib.util
from pathlib import Path
from uuid import UUID

import pytest

from apps.api.tenancy import DEFAULT_ORG_ID as API_DEFAULT_ORG_ID
from packages.core.tenancy import DEFAULT_ORG_ID, is_default_org

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_the_api_and_the_core_name_the_same_organization():
    assert UUID(DEFAULT_ORG_ID) == API_DEFAULT_ORG_ID


def test_the_baseline_migration_creates_that_organization():
    versions = REPO_ROOT / "apps" / "api" / "alembic" / "versions"
    (baseline,) = versions.glob("*_001_baseline_1_0_0.py")
    spec = importlib.util.spec_from_file_location("baseline_migration", baseline)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.DEFAULT_ORG_ID == DEFAULT_ORG_ID


@pytest.mark.parametrize(
    "org_id",
    [DEFAULT_ORG_ID, UUID(DEFAULT_ORG_ID), DEFAULT_ORG_ID.upper()],
)
def test_the_default_organization_is_recognized(org_id):
    assert is_default_org(org_id)


@pytest.mark.parametrize(
    "org_id",
    [
        None,
        "",
        "default",  # a slug is not an id
        "00000000-0000-0000-0000-000000000002",
        UUID("00000000-0000-0000-0000-0000000000aa"),
    ],
)
def test_any_other_organization_is_not_the_default(org_id):
    assert not is_default_org(org_id)
