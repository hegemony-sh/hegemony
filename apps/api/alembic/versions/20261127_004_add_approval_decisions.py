# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add decision requests to approval_requests.

Revision ID: 004_add_approval_decisions
Revises: 003_add_stored_file_tags_attributes
Create Date: 2026-11-27 00:00:00.000000

A decision node pauses a run like an approval node, but the person picks one
of the node's named options instead of approving or rejecting. Its requests
live in the same table: ``kind`` tells the two apart, the offered options are
kept in ``meta_json`` (key ``options``), and ``chosen_option`` records the id
of the option picked. A decided request has the new status ``DECIDED``.

Adds:
- value DECIDED to the approvalstatus enum type
- column approval_requests.kind (text, 'approval' for existing rows)
- column approval_requests.chosen_option (text, nullable)

The downgrade drops the columns and turns DECIDED rows into APPROVED, since a
PostgreSQL enum value cannot be dropped in place; the type keeps the value.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "004_add_approval_decisions"
down_revision: str | None = "003_add_stored_file_tags_attributes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the enum value and the two columns."""
    # ADD VALUE cannot be used in the transaction that adds it, and nothing
    # here uses it, so it runs in an autocommit block of its own.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'DECIDED' AFTER 'REJECTED'")

    op.add_column(
        "approval_requests",
        sa.Column(
            "kind",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'approval'"),
        ),
    )
    op.add_column(
        "approval_requests",
        sa.Column("chosen_option", sa.String(length=50), nullable=True),
    )


def downgrade() -> None:
    """Drop the columns; DECIDED rows become APPROVED (the enum value stays)."""
    op.execute("UPDATE approval_requests SET status = 'APPROVED' WHERE status = 'DECIDED'")
    op.drop_column("approval_requests", "chosen_option")
    op.drop_column("approval_requests", "kind")
