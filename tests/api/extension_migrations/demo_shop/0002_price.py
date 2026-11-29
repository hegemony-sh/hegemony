"""Add demo_shop_items.price: the sample extension upgrading its own table.

Revision ID: 0002_price
Revises: 0001_items
"""

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import sqlalchemy as sa
from alembic import op

revision = "0002_price"
down_revision = "0001_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("demo_shop_items", sa.Column("price", sa.Integer, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("demo_shop_items") as batch:
        batch.drop_column("price")
