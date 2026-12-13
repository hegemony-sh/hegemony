# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add run_sources: Git sources a run pins when it starts.

Revision ID: 010_run_sources
Revises: 008_add_external_approvals
Create Date: 2026-12-13 00:00:00.000000

A step can take files from a registered Git repository. When a run starts,
the API pins each repository, ref and folder its steps name to one commit
and stores that commit's files as a tar archive in the object store, so the
run's steps and retries all read the same files.

Adds:
- table run_sources
- unique constraint uq_run_sources_spec (run_id, repository_name, ref, path)
- index ix_run_sources_git_repository_id
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "010_run_sources"
down_revision: str | None = "009_add_site_source_object"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # === Tables ===
    op.create_table(
        "run_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column(
            "git_repository_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("git_repositories.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("repository_name", sa.String(255), nullable=False),
        sa.Column("ref", sa.String(255), nullable=False),
        sa.Column("path", sa.String(1024), nullable=False),
        sa.Column("resolved_ref", sa.String(255), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=False),
        sa.Column("object_bucket", sa.String(255), nullable=False),
        sa.Column("object_key", sa.String(500), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "run_id", "repository_name", "ref", "path", name="uq_run_sources_spec"
        ),
    )

    # === Indexes ===
    op.create_index("ix_run_sources_git_repository_id", "run_sources", ["git_repository_id"])


def downgrade() -> None:
    op.drop_index("ix_run_sources_git_repository_id", table_name="run_sources")
    op.drop_table("run_sources")
