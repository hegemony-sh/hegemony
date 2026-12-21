# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add audit_sinks and audit_stream_lease: the audit log push stream.

Revision ID: 014_add_audit_sinks
Revises: 013_add_audit_log_seq
Create Date: 2026-12-21 13:00:00.000000

The audit stream sends every numbered audit entry to each configured sink, in
``seq`` order, at least once (``apps/api/services/audit_stream``). A sink keeps
its own checkpoint, ``delivered_seq``, and the state of its last attempt. The
dispatcher runs inside the API; ``audit_stream_lease`` makes sure only one
instance sends at a time.

Adds:
- table audit_sinks, with unique index ix_audit_sinks_name and checks on
  status and delivered_seq
- table audit_stream_lease (one row: the instance that runs the dispatcher)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "014_add_audit_sinks"
down_revision: str | None = "013_add_audit_log_seq"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # === Tables ===
    op.create_table(
        "audit_sinks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("sink_type", sa.String(100), nullable=False),
        sa.Column("event_format", sa.String(32), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("delivered_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'healthy'")),
        sa.Column(
            "consecutive_failures", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('healthy', 'retrying', 'failing')", name="ck_audit_sinks_status"
        ),
        sa.CheckConstraint("delivered_seq >= 0", name="ck_audit_sinks_delivered_seq"),
    )
    op.create_table(
        "audit_stream_lease",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("holder", sa.String(255), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name="ck_audit_stream_lease_single_row"),
    )

    # === Indexes ===
    op.create_index("ix_audit_sinks_name", "audit_sinks", ["name"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_audit_sinks_name", table_name="audit_sinks")
    op.drop_table("audit_stream_lease")
    op.drop_table("audit_sinks")
