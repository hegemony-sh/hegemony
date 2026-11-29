"""Give the image cleanup its rules: registry_retention_policies.

One row per scope: ``platform`` holds the rules for every namespace, saved on
the Retention page (Artifacts → Container Images). ``org_id`` is NULL for it;
it is there for an organization's own rules, which would take the scope
``org:<organization id>``. Without a row the cleanup applies its defaults.

Revision ID: 0002_retention_policies
Revises: 0001_image_transfers
"""

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0002_retention_policies"
down_revision = "0001_image_transfers"
branch_labels = None
depends_on = None

_TABLE = "registry_retention_policies"
_COUNTS = (
    "cache_unused_days",
    "cache_keep_newest",
    "run_tags_max_age_days",
    "run_tags_keep_newest",
)


def upgrade() -> None:
    """Create the table, empty: the defaults apply until a platform admin saves the page."""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column(
            "org_id",
            UUID(as_uuid=True),
            sa.ForeignKey(
                "organizations.id", name=f"fk_{_TABLE}_org_id_organizations", ondelete="CASCADE"
            ),
            nullable=True,
        ),
        *(sa.Column(name, sa.Integer(), nullable=False) for name in _COUNTS),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(length=255), nullable=True),
        sa.Column("updated_by_sub", sa.String(length=255), nullable=True),
        sa.UniqueConstraint("scope", name=f"uq_{_TABLE}_scope"),
        *(sa.CheckConstraint(f"{name} >= 0", name=f"ck_{_TABLE}_{name}") for name in _COUNTS),
    )


def downgrade() -> None:
    """Drop the table; the cleanup's saved rules are lost."""
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
