# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Link a projected site to its source object, and index object edges.

Revision ID: 009_add_site_source_object
Revises: 008_add_external_approvals
Create Date: 2026-12-12 00:00:00.000000

A site page lists what points at the site: the devices there, and the other
objects whose edges name it (a NetBox prefix or rack at that site, say). The
edges live on the stored source object, so a projected site keeps a link to it,
as a projected device already does. Projection fills the link on the next sync.

The "referenced by" read asks which objects carry an edge to one target. A GIN
index with ``jsonb_path_ops`` serves that containment query
(``relationships @> '[{...}]'``) without reading every object. It is built
CONCURRENTLY, so syncs keep writing objects while it builds.

Adds:
- column sites.source_object_id (uuid, nullable, FK inventory_objects.id ON DELETE SET NULL)
- index ix_sites_source_object_id
- index ix_inventory_objects_relationships_gin (GIN, jsonb_path_ops)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "009_add_site_source_object"
down_revision: str | None = "008_add_external_approvals"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the edge index, then the site link."""
    # === Indexes ===
    # inventory_objects can be large and syncs write to it, so the GIN index is
    # built CONCURRENTLY: writes go on while it builds. That cannot run in a
    # transaction, so it comes first, in an autocommit block of its own; a build
    # that failed half-way leaves an INVALID index, dropped here before a retry.
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_inventory_objects_relationships_gin",
            table_name="inventory_objects",
            if_exists=True,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_inventory_objects_relationships_gin",
            "inventory_objects",
            ["relationships"],
            unique=False,
            postgresql_using="gin",
            postgresql_ops={"relationships": "jsonb_path_ops"},
            postgresql_concurrently=True,
        )

    # === Columns ===
    op.add_column("sites", sa.Column("source_object_id", sa.UUID(), nullable=True))

    # === Constraints ===
    op.create_foreign_key(
        "fk_sites_source_object",
        "sites",
        "inventory_objects",
        ["source_object_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_index("ix_sites_source_object_id", "sites", ["source_object_id"], unique=False)


def downgrade() -> None:
    """Drop the edge index and the site link."""
    op.drop_index("ix_sites_source_object_id", table_name="sites")
    op.drop_constraint("fk_sites_source_object", "sites", type_="foreignkey")
    op.drop_column("sites", "source_object_id")
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_inventory_objects_relationships_gin",
            table_name="inventory_objects",
            postgresql_concurrently=True,
        )
