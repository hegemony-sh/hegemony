# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every model must take an explicit multi-tenancy stance.

New tables cannot silently dodge the org-scoping decision: each table name
must appear in exactly one of the four registries in ``apps.api.tenancy``,
and the table's actual shape must match its claimed classification.
"""

from typing import Any

import apps.api.models  # noqa: F401  (register all models)
from apps.api.db import Base
from apps.api.tenancy import (
    ORG_SCOPED_DERIVED,
    ORG_SCOPED_DIRECT,
    ORG_SCOPED_NULLABLE,
    PLATFORM_GLOBAL,
    OrgScopedMixin,
)

ALL_REGISTRIES = {
    "ORG_SCOPED_DIRECT": ORG_SCOPED_DIRECT,
    "ORG_SCOPED_NULLABLE": ORG_SCOPED_NULLABLE,
    "ORG_SCOPED_DERIVED": ORG_SCOPED_DERIVED,
    "PLATFORM_GLOBAL": PLATFORM_GLOBAL,
}


def _mapped_tables() -> dict[str, Any]:
    return {
        mapper.class_.__tablename__: mapper.class_
        for mapper in Base.registry.mappers
        if hasattr(mapper.class_, "__tablename__")
    }


def test_every_table_is_classified_exactly_once():
    tables = set(_mapped_tables())
    classified: dict[str, list[str]] = {}
    for registry_name, registry in ALL_REGISTRIES.items():
        for table in registry:
            classified.setdefault(table, []).append(registry_name)

    unclassified = tables - set(classified)
    assert not unclassified, (
        f"Tables missing a multi-tenancy classification in apps.api.tenancy: "
        f"{sorted(unclassified)}. Decide whether each is org-scoped (direct/"
        f"nullable/derived) or platform-global and add it to the registry."
    )

    multi = {t: r for t, r in classified.items() if len(r) > 1}
    assert not multi, f"Tables classified in more than one registry: {multi}"

    stale = set(classified) - tables
    assert not stale, f"Registry entries without a mapped table: {sorted(stale)}"


def test_direct_tables_carry_the_mixin_and_not_null_org_id():
    tables = _mapped_tables()
    for table in ORG_SCOPED_DIRECT:
        model = tables[table]
        assert issubclass(model, OrgScopedMixin), f"{table} must inherit OrgScopedMixin"
        col = model.__table__.c["org_id"]
        assert col.nullable is False, f"{table}.org_id must be NOT NULL"
        assert col.foreign_keys, f"{table}.org_id must FK to organizations"


def test_nullable_tables_have_nullable_org_id_without_mixin():
    tables = _mapped_tables()
    for table in ORG_SCOPED_NULLABLE:
        model = tables[table]
        assert not issubclass(model, OrgScopedMixin), (
            f"{table} must not carry OrgScopedMixin (nullable org semantics)"
        )
        col = model.__table__.c["org_id"]
        assert col.nullable is True, f"{table}.org_id must be nullable"


def test_derived_and_platform_tables_have_no_org_column():
    tables = _mapped_tables()
    # These platform-global tables carry an org_id that is a *reference* to a
    # target org (managed cross-org by platform admins), not a tenant stamp
    # that the active-org session net should filter on.
    _org_reference_tables = {"org_memberships", "org_idp_mappings"}
    for table in ORG_SCOPED_DERIVED | PLATFORM_GLOBAL:
        if table in _org_reference_tables:
            continue
        model = tables[table]
        assert "org_id" not in model.__table__.c, (
            f"{table} is classified as derived/platform but has an org_id column — "
            f"update the classification in apps.api.tenancy"
        )
