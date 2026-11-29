# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add internal_idempotency_keys: the answers to services' writes named by a key.

Revision ID: 002_add_internal_idempotency_keys
Revises: 001_baseline_1_0_0
Create Date: 2026-11-23 00:00:00.000000

Adds:
- table internal_idempotency_keys (primary key service, key)
- index ix_internal_idempotency_keys_created_at
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "002_add_internal_idempotency_keys"
down_revision: str | None = "001_baseline_1_0_0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table and its index."""
    op.create_table(
        "internal_idempotency_keys",
        sa.Column("service", sa.String(length=32), nullable=False),
        sa.Column("key", sa.String(length=200), nullable=False),
        sa.Column("method", sa.String(length=10), nullable=False),
        sa.Column("path", sa.String(length=2048), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_content_type", sa.String(length=255), nullable=True),
        sa.Column("response_body", sa.LargeBinary(), nullable=True),
        sa.Column("claim_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("alive_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("service", "key"),
    )
    op.create_index(
        "ix_internal_idempotency_keys_created_at",
        "internal_idempotency_keys",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the index and the table."""
    op.drop_index(
        "ix_internal_idempotency_keys_created_at", table_name="internal_idempotency_keys"
    )
    op.drop_table("internal_idempotency_keys")
