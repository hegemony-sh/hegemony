# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Drop stored_files.metadata_json.

Revision ID: 005_drop_stored_file_metadata_json
Revises: 004_add_approval_decisions
Create Date: 2026-11-27 00:00:00.000000

Revision 003 copied each file's metadata into folder_path and attributes,
and nothing has read or written the old column since. The API no longer
accepts or returns metadata_json either, so the column goes.

The downgrade adds it back, filled from the folder and the attributes as
revision 003's own downgrade does, so that downgrade finds the column it
writes. Tags have no place in the old shape and are not copied.

Drops:
- column stored_files.metadata_json
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "005_drop_stored_file_metadata_json"
down_revision: str | None = "004_add_approval_decisions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Drop the column."""
    op.drop_column("stored_files", "metadata_json")


def downgrade() -> None:
    """Add the column back, filled from the folder and the attributes."""
    # A server default fills the existing rows; the baseline declared none,
    # so it goes again once they are filled.
    op.add_column(
        "stored_files",
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.execute(
        """
        UPDATE stored_files
        SET metadata_json = CASE
                WHEN folder_path = '' THEN attributes - 'folder_path'
                ELSE (attributes - 'folder_path')
                     || jsonb_build_object('folder_path', folder_path)
            END
        """
    )
    op.alter_column("stored_files", "metadata_json", server_default=None)
