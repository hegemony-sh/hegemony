"""Create the registry's first table: registry_image_transfers, one image import each.

While the registry was built in, the table was the platform's
``image_transfers``. The platform's 1.0.0 baseline no longer creates that
table and accepts no database from before it, so there is nothing to take
over: this revision creates the table, and its downgrade drops it.

Revision ID: 0001_image_transfers
Revises:
"""

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0001_image_transfers"
down_revision = None
branch_labels = None
depends_on = None

_TABLE = "registry_image_transfers"


def upgrade() -> None:
    """Create registry_image_transfers."""
    bind = op.get_bind()

    empty_list = "'[]'::jsonb" if bind.dialect.name == "postgresql" else "'[]'"
    op.create_table(
        _TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "organizations.id", name=f"fk_{_TABLE}_org_id_organizations", ondelete="CASCADE"
            ),
            nullable=True,
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("namespace", sa.String(length=255), nullable=False),
        sa.Column("repository", sa.String(length=255), nullable=False),
        sa.Column("tag", sa.String(length=128), nullable=False),
        sa.Column("archive_name", sa.String(length=255), nullable=True),
        sa.Column("archive_bytes", sa.BigInteger(), nullable=True),
        sa.Column("digest", sa.String(length=150), nullable=True),
        sa.Column("media_type", sa.String(length=255), nullable=True),
        sa.Column("bytes_total", sa.BigInteger(), nullable=True),
        sa.Column("bytes_done", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("blobs_total", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("blobs_done", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("blobs_skipped", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("notes", JSONB(), nullable=False, server_default=sa.text(empty_list)),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("created_by_sub", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name=f"ck_{_TABLE}_status",
        ),
    )
    op.create_index(f"ix_{_TABLE}_org_created", _TABLE, ["org_id", "created_at"])
    op.create_index(f"ix_{_TABLE}_namespace_created", _TABLE, ["namespace", "created_at"])
    op.create_index(f"ix_{_TABLE}_status", _TABLE, ["status"])


def downgrade() -> None:
    """Drop registry_image_transfers."""
    op.drop_table(_TABLE)
