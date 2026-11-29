# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add folder_path, tags and attributes to stored_files.

Revision ID: 003_add_stored_file_tags_attributes
Revises: 002_add_internal_idempotency_keys
Create Date: 2026-11-26 00:00:00.000000

A stored file's free-form ``metadata_json`` held two things: the file's
folder (key ``folder_path``) and anything else a client sent. Each gets a
column of its own, as devices have: the folder in ``folder_path``, the rest
in ``attributes``, and a new ``tags`` map beside them. The upgrade copies
every row's metadata into the new columns.

``metadata_json`` stays, unread and no longer written, so this revision only
adds; a later one drops it. The downgrade writes the folder and the
attributes back into it. Tags have no place in the old shape and are lost.

Adds:
- column stored_files.folder_path (text, '' for the repository root)
- column stored_files.tags (JSONB key=value map)
- column stored_files.attributes (JSONB)
- index ix_stored_files_repository_folder (file_repository_id, folder_path)
- GIN index ix_stored_files_tags_gin on tags
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "003_add_stored_file_tags_attributes"
down_revision: str | None = "002_add_internal_idempotency_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the columns, copy the metadata into them, then index them."""
    # === Columns ===
    op.add_column(
        "stored_files",
        sa.Column(
            "folder_path",
            sa.String(length=500),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    # The JSONB columns take a server default only while existing rows are
    # filled; the models declare none (as Device.tags), so it goes again below.
    for name in ("tags", "attributes"):
        op.add_column(
            "stored_files",
            sa.Column(
                name,
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
        )

    # === Data ===
    # The API always stored the folder normalized (no surrounding slashes, at
    # most 500 characters). A value it did not write -- not text, or too long
    # once trimmed -- leaves the file at the root; that value stays in
    # attributes, so nothing is lost.
    op.execute(
        """
        UPDATE stored_files
        SET folder_path = CASE
                WHEN jsonb_typeof(metadata_json -> 'folder_path') = 'string'
                     AND length(btrim(metadata_json ->> 'folder_path', '/')) <= 500
                THEN btrim(metadata_json ->> 'folder_path', '/')
                ELSE ''
            END,
            attributes = CASE
                WHEN jsonb_typeof(metadata_json) <> 'object' THEN '{}'::jsonb
                WHEN jsonb_typeof(metadata_json -> 'folder_path') = 'string'
                     AND length(btrim(metadata_json ->> 'folder_path', '/')) <= 500
                THEN metadata_json - 'folder_path'
                ELSE metadata_json
            END
        """
    )
    for name in ("tags", "attributes"):
        op.alter_column("stored_files", name, server_default=None)

    # === Indexes ===
    op.create_index(
        "ix_stored_files_repository_folder",
        "stored_files",
        ["file_repository_id", "folder_path"],
        unique=False,
    )
    op.create_index(
        "ix_stored_files_tags_gin",
        "stored_files",
        ["tags"],
        unique=False,
        postgresql_using="gin",
    )


def downgrade() -> None:
    """Write the folder and attributes back into metadata_json, then drop the columns."""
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
    op.drop_index("ix_stored_files_tags_gin", table_name="stored_files")
    op.drop_index("ix_stored_files_repository_folder", table_name="stored_files")
    op.drop_column("stored_files", "attributes")
    op.drop_column("stored_files", "tags")
    op.drop_column("stored_files", "folder_path")
