# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add file_uploads: resumable uploads into a file repository.

Revision ID: 012_file_uploads
Revises: 011_run_source_files
Create Date: 2026-12-15 09:00:00.000000

The browser can send a file in chunks (the tus protocol) and carry on after a
dropped connection. Each unfinished upload is a row here; its chunks are the
parts of an S3 multipart upload. The file_upload_expiry maintenance job
discards rows, and their parts, once they expire.

Adds:
- table file_uploads (FK file_repositories CASCADE, FK stored_files SET NULL)
- indexes on file_repository_id, stored_file_id and expires_at
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "012_file_uploads"
down_revision: str | None = "011_run_source_files"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # === Tables ===
    op.create_table(
        "file_uploads",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "file_repository_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("file_repositories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("file_type", sa.String(50), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=True),
        sa.Column("folder_path", sa.String(500), nullable=False),
        sa.Column("tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attributes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("length", sa.BigInteger(), nullable=False),
        sa.Column("received", sa.BigInteger(), nullable=False),
        sa.Column("staging_key", sa.String(500), nullable=False),
        sa.Column("multipart_upload_id", sa.String(1024), nullable=False),
        sa.Column("parts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "stored_file_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("stored_files.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )

    # === Indexes ===
    op.create_index(
        "ix_file_uploads_file_repository_id", "file_uploads", ["file_repository_id"]
    )
    op.create_index("ix_file_uploads_stored_file_id", "file_uploads", ["stored_file_id"])
    op.create_index("ix_file_uploads_expires_at", "file_uploads", ["expires_at"])


def downgrade() -> None:
    # Unfinished uploads are lost: their parts stay in the object store as
    # incomplete multipart uploads under <prefix>/.uploads/ until the store's
    # own lifecycle rule (if any) or an operator aborts them.
    op.drop_index("ix_file_uploads_expires_at", table_name="file_uploads")
    op.drop_index("ix_file_uploads_stored_file_id", table_name="file_uploads")
    op.drop_index("ix_file_uploads_file_repository_id", table_name="file_uploads")
    op.drop_table("file_uploads")
