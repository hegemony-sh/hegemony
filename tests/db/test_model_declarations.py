# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Declarations in the models that the schema's tests do not reach.

The baseline test (``tests/db/test_migration_baseline_postgresql.py``) compares the
models with a PostgreSQL schema; these concern what only the models decide, or what
that comparison does not look at.
"""

import re

from sqlalchemy import CheckConstraint

from apps.api.models import AuditLog, FileRepository, StepRun
from packages.core.enums import AuditOutcome


def test_the_outcome_check_lists_exactly_the_audit_outcomes() -> None:
    """``audit_logs.outcome`` is a closed set, enforced by a CHECK that the enum must match."""
    table = AuditLog.metadata.tables["audit_logs"]
    [check] = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name == "ck_audit_logs_outcome"
    ]
    assert set(re.findall(r"'([^']+)'", str(check.sqltext))) == {
        member.value for member in AuditOutcome
    }


def test_the_single_default_file_repository_is_enforced_on_sqlite_too() -> None:
    """The test schema comes from the models, so the model-side index must carry ``sqlite_where``.

    Otherwise the one-default-per-organization invariant would be unenforced in the
    whole integration suite.
    """
    table = FileRepository.metadata.tables["file_repositories"]
    index = next(idx for idx in table.indexes if idx.name == "uq_file_repositories_org_default")
    assert index.unique is True
    assert index.dialect_options["postgresql"]["where"] is not None
    assert index.dialect_options["sqlite"]["where"] is not None


def test_model_declares_the_gin_index() -> None:
    """Autogenerate compares no index method, so a btree declared here would pass unseen."""
    table = StepRun.metadata.tables["step_runs"]
    index = next(index for index in table.indexes if index.name == "ix_step_runs_tags_json")
    assert [column.name for column in index.columns] == ["tags_json"]
    assert index.dialect_options["postgresql"]["using"] == "gin"
