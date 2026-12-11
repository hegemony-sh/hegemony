# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add runs.step_mode.

Revision ID: 007_add_run_step_mode
Revises: 006_rename_ticket_store_settings
Create Date: 2026-12-11 00:00:00.000000

A run started in step mode pauses before each step node, until someone turns
step mode off. The column says whether it is still on, so the run page can
show the step-mode controls. Existing runs were not started in step mode.

Adds:
- column runs.step_mode (boolean, not null, default false)
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007_add_run_step_mode"
down_revision: str | None = "006_rename_ticket_store_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the column, off for every existing run."""
    op.add_column(
        "runs",
        sa.Column("step_mode", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column("runs", "step_mode")
