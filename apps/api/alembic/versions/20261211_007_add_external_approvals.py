# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add external approvals to approval_requests.

Revision ID: 007_add_external_approvals
Revises: 006_rename_ticket_store_settings
Create Date: 2026-12-11 00:00:00.000000

An approval or decision node can be decided by an external system (Jira,
ServiceNow) through an approval provider instead of a person in Hegemony.
The worker checks the provider on a schedule and reports every check; the
row keeps who decides it and what the last check saw.

Adds:
- column approval_requests.source (text, 'internal' for existing rows)
- column approval_requests.external_provider (text, nullable)
- column approval_requests.external_ref (text, nullable)
- column approval_requests.external_url (text, nullable)
- column approval_requests.external_checked_at (timestamptz, nullable)
- column approval_requests.external_error (text, nullable)
- check constraint ck_approval_requests_source
- check constraint ck_approval_requests_external_provider
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007_add_external_approvals"
down_revision: str | None = "006_rename_ticket_store_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the columns and their constraints."""
    # === Columns ===
    op.add_column(
        "approval_requests",
        sa.Column(
            "source",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'internal'"),
        ),
    )
    op.add_column(
        "approval_requests",
        sa.Column("external_provider", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "approval_requests",
        sa.Column("external_ref", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "approval_requests",
        sa.Column("external_url", sa.Text(), nullable=True),
    )
    op.add_column(
        "approval_requests",
        sa.Column("external_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "approval_requests",
        sa.Column("external_error", sa.Text(), nullable=True),
    )

    # === Constraints ===
    op.create_check_constraint(
        "ck_approval_requests_source",
        "approval_requests",
        "source IN ('internal', 'external')",
    )
    op.create_check_constraint(
        "ck_approval_requests_external_provider",
        "approval_requests",
        "(source = 'external') = (external_provider IS NOT NULL)",
    )


def downgrade() -> None:
    """Drop the constraints and the columns."""
    op.drop_constraint(
        "ck_approval_requests_external_provider", "approval_requests", type_="check"
    )
    op.drop_constraint("ck_approval_requests_source", "approval_requests", type_="check")
    op.drop_column("approval_requests", "external_error")
    op.drop_column("approval_requests", "external_checked_at")
    op.drop_column("approval_requests", "external_url")
    op.drop_column("approval_requests", "external_ref")
    op.drop_column("approval_requests", "external_provider")
    op.drop_column("approval_requests", "source")
