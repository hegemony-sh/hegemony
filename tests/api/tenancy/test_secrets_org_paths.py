# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Vault folder paths are namespaced by the active organization slug (Phase 5).

Per-org secret isolation is path-based in the shared Vault mount: each org's
secrets live under orgs/<slug>/secrets/... , which the Vault policies already
glob (orgs/*). The default org's slug equals the legacy "default" path
segment, so single-tenant deployments need no Vault data migration.
"""

from uuid import UUID

import pytest
from fastapi import HTTPException

from apps.api.routers.secrets import (
    _generate_folder,
    _reject_foreign_org_namespace,
)
from apps.api.services.secret_backend_validation import is_foreign_org_secret_namespace
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_SLUG, OrgContext

ACME = OrgContext(
    org_id=UUID("00000000-0000-0000-0000-0000000000aa"),
    org_slug="acme",
    org_name="Acme",
    role="admin",
    is_platform_admin=False,
)
DEFAULT = OrgContext(
    org_id=DEFAULT_ORG_ID,
    org_slug=DEFAULT_ORG_SLUG,
    org_name="Default Organization",
    role="admin",
    is_platform_admin=False,
)
#: Paths outside ``orgs/``: a layout of the operator's own, or a 1Password ``vault/item``.
UNSCOPED_FOLDERS = ["legacy/db-creds", "team-secrets/x", "team/app/creds", "Engineering/Database"]


def test_folder_embeds_org_slug():
    assert _generate_folder("default", "SMTP Password") == "orgs/default/secrets/smtp-password"
    assert _generate_folder("acme", "SMTP Password") == "orgs/acme/secrets/smtp-password"


def test_same_name_different_orgs_get_distinct_paths():
    a = _generate_folder("org-a", "db-creds")
    b = _generate_folder("org-b", "db-creds")
    assert a != b
    assert a == "orgs/org-a/secrets/db-creds"
    assert b == "orgs/org-b/secrets/db-creds"


def test_default_org_matches_legacy_segment():
    # Zero Vault data migration: the default org's folder is the pre-tenancy path.
    assert _generate_folder("default", "x").startswith("orgs/default/secrets/")


class TestForeignOrgNamespaceRejection:
    """User-supplied folders (create and claim) may use the org's own prefix,
    never another org's ``orgs/<other>/``, and a path outside ``orgs/`` only
    in the default organization, which owns those paths."""

    @pytest.mark.parametrize(
        "folder",
        ["orgs/acme/secrets/x", "orgs/acme", "orgs/acme/custom/x"],
    )
    def test_own_paths_are_allowed(self, folder):
        _reject_foreign_org_namespace(folder, ACME)  # no raise

    @pytest.mark.parametrize(
        "folder",
        ["orgs/other/secrets/x", "orgs/other", "orgs/acme-evil/x"],
    )
    def test_foreign_org_paths_are_rejected(self, folder):
        with pytest.raises(HTTPException) as exc:
            _reject_foreign_org_namespace(folder, ACME)
        assert exc.value.status_code == 422
        assert exc.value.detail == "Secret folder belongs to another organization"

    @pytest.mark.parametrize("folder", UNSCOPED_FOLDERS)
    def test_paths_outside_orgs_are_rejected_outside_the_default_organization(self, folder):
        with pytest.raises(HTTPException) as exc:
            _reject_foreign_org_namespace(folder, ACME)
        assert exc.value.status_code == 422
        assert "belong to the default organization" in exc.value.detail

    @pytest.mark.parametrize("folder", [*UNSCOPED_FOLDERS, "orgs/default/secrets/x"])
    def test_the_default_organization_may_use_paths_outside_orgs(self, folder):
        _reject_foreign_org_namespace(folder, DEFAULT)  # no raise

    def test_the_default_organization_is_still_kept_out_of_other_namespaces(self):
        with pytest.raises(HTTPException) as exc:
            _reject_foreign_org_namespace("orgs/acme/secrets/x", DEFAULT)
        assert exc.value.detail == "Secret folder belongs to another organization"

    @pytest.mark.parametrize("folder", ["ORGS/acme/secrets/x", "Orgs/default/secrets/x", "orgs"])
    def test_any_casing_of_orgs_is_the_namespace_not_a_custom_layout(self, folder):
        # The runtime resolver reserves every casing of the first segment, so
        # no organization, the default one included, may take such a folder.
        for org in (ACME, DEFAULT):
            with pytest.raises(HTTPException) as exc:
                _reject_foreign_org_namespace(folder, org)
            assert exc.value.detail == "Secret folder belongs to another organization"

    def test_the_default_slug_alone_does_not_make_an_organization_the_default(self):
        # The id decides. An organization that is not the default one gets no
        # paths outside orgs/, whatever its slug is.
        assert is_foreign_org_secret_namespace("legacy/db", "default", org_is_default=False)
        assert not is_foreign_org_secret_namespace("legacy/db", "default", org_is_default=True)
