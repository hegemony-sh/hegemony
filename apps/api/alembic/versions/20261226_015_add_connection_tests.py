# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add the last connection test to secrets_backends and file_repositories.

Revision ID: 015_add_connection_tests
Revises: 014_audit_sinks
Create Date: 2026-12-26 12:00:00.000000

The connection_checks maintenance job tests each secret backend and file
repository and keeps the outcome here, as does a manual connection test.

Adds:
- columns last_tested_at, last_test_ok and last_test_error on secrets_backends
- the same columns on file_repositories
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "015_add_connection_tests"
down_revision: str | None = "014_audit_sinks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("secrets_backends", "file_repositories")


def upgrade() -> None:
    # === Columns ===
    for table in _TABLES:
        op.add_column(
            table, sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.add_column(table, sa.Column("last_test_ok", sa.Boolean(), nullable=True))
        op.add_column(table, sa.Column("last_test_error", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.drop_column(table, "last_test_error")
        op.drop_column(table, "last_test_ok")
        op.drop_column(table, "last_tested_at")
