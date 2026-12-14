# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Let run_sources hold file-repository sources as well as Git ones.

Revision ID: 011_run_source_files
Revises: 010_run_sources
Create Date: 2026-12-13 12:00:00.000000

A step can take a file-repository folder or file as a run source. The run
pins each file it holds (id and SHA-256) when it starts, and stores a tar
archive when a step copies the files into its container.

Adds:
- column run_sources.file_repository_id (FK file_repositories, SET NULL)
- column run_sources.files (JSONB, the pinned files; [] for a Git source)
- index ix_run_sources_file_repository_id

Changes:
- unique constraint uq_run_sources_spec gains kind: a Git repository and a
  file repository may share a name
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "011_run_source_files"
down_revision: str | None = "010_run_sources"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # === Columns ===
    op.add_column(
        "run_sources",
        sa.Column(
            "file_repository_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("file_repositories.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "run_sources",
        sa.Column(
            "files",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )

    # === Constraints ===
    op.drop_constraint("uq_run_sources_spec", "run_sources", type_="unique")
    op.create_unique_constraint(
        "uq_run_sources_spec", "run_sources", ["run_id", "kind", "repository_name", "ref", "path"]
    )

    # === Indexes ===
    op.create_index("ix_run_sources_file_repository_id", "run_sources", ["file_repository_id"])


def downgrade() -> None:
    op.drop_index("ix_run_sources_file_repository_id", table_name="run_sources")
    # File-repository sources cannot be kept: the old constraint and columns
    # describe Git sources only. Their copied archives stay in the object store
    # under <HEGEMONY_S3_PREFIX>/run-sources/<run id>/, since deleting a run
    # finds an archive through its row: remove them there by hand.
    op.execute("DELETE FROM run_sources WHERE kind <> 'git'")
    op.drop_constraint("uq_run_sources_spec", "run_sources", type_="unique")
    op.create_unique_constraint(
        "uq_run_sources_spec", "run_sources", ["run_id", "repository_name", "ref", "path"]
    )
    op.drop_column("run_sources", "files")
    op.drop_column("run_sources", "file_repository_id")
