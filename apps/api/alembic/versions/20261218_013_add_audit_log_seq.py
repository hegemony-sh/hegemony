# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Add audit_logs.seq: a gap-free journal position for the audit log export.

Revision ID: 013_add_audit_log_seq
Revises: 012_file_uploads
Create Date: 2026-12-18 09:00:00.000000

``ts`` is set when an entry is written, not when its transaction commits, so an
entry can appear after one with a later ``ts`` has been read. An export cursor on
``ts`` would skip it. ``seq`` is assigned after commit instead, by the sequencer
(``apps/api/services/audit_sequence.py``), in commit order and with no gaps.

The append-only trigger function is replaced. It still refuses every UPDATE and
DELETE outside retention, except one: an UPDATE that sets ``seq`` on an entry
that has none and changes nothing else. A second numbering, or a change to any
other column, is refused as before.

Entries that exist are numbered here, oldest first by (ts, id).

The highest number given is kept in ``audit_log_sequence`` (one row), apart
from the entries: retention may delete the highest-numbered entries, and the
next number must still follow the highest ever given.

Adds:
- table audit_log_sequence (one row: the highest seq given)
- column audit_logs.seq (BIGINT, nullable)
- unique index ix_audit_logs_seq
- partial index ix_audit_logs_unsequenced on (ts, id) WHERE seq IS NULL
- the seq exception in audit_logs_immutable()
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "013_add_audit_log_seq"
down_revision: str | None = "012_file_uploads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TRIGGER_FUNCTION_WITH_SEQ = """
CREATE OR REPLACE FUNCTION audit_logs_immutable() RETURNS trigger AS $$
BEGIN
    IF current_setting('hegemony.audit_maintenance', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
    -- The sequencer numbers each entry once, after it commits, and changes nothing else.
    IF TG_OP = 'UPDATE' AND OLD.seq IS NULL AND NEW.seq IS NOT NULL
        AND to_jsonb(NEW) - 'seq' = to_jsonb(OLD) - 'seq' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'audit_logs is append-only (% refused); retention runs with hegemony.audit_maintenance = on', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""

# The function as 001_baseline_1_0_0 created it.
TRIGGER_FUNCTION_BASELINE = """
CREATE OR REPLACE FUNCTION audit_logs_immutable() RETURNS trigger AS $$
BEGIN
    IF current_setting('hegemony.audit_maintenance', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'audit_logs is append-only (% refused); retention runs with hegemony.audit_maintenance = on', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""

BACKFILL_SQL = """
UPDATE audit_logs AS entry
SET seq = numbered.seq
FROM (
    SELECT id, row_number() OVER (ORDER BY ts, id) AS seq
    FROM audit_logs
) AS numbered
WHERE entry.id = numbered.id
"""

SEED_SQL = """
INSERT INTO audit_log_sequence (id, last_seq)
SELECT 1, COALESCE(MAX(seq), 0) FROM audit_logs
"""


def upgrade() -> None:
    # === Tables ===
    op.create_table(
        "audit_log_sequence",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("last_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("id = 1", name="ck_audit_log_sequence_single_row"),
    )

    # === Columns ===
    op.add_column("audit_logs", sa.Column("seq", sa.BigInteger(), nullable=True))

    # === Functions ===
    # Before the backfill, which goes through the new exception rather than
    # lifting the trigger.
    op.execute(sa.text(TRIGGER_FUNCTION_WITH_SEQ))

    # === Data ===
    op.execute(sa.text(BACKFILL_SQL))
    op.execute(sa.text(SEED_SQL))

    # === Indexes ===
    op.create_index("ix_audit_logs_seq", "audit_logs", ["seq"], unique=True)
    op.create_index(
        "ix_audit_logs_unsequenced",
        "audit_logs",
        ["ts", "id"],
        postgresql_where=sa.text("seq IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_audit_logs_unsequenced", table_name="audit_logs")
    op.drop_index("ix_audit_logs_seq", table_name="audit_logs")
    op.execute(sa.text(TRIGGER_FUNCTION_BASELINE))
    op.drop_column("audit_logs", "seq")
    op.drop_table("audit_log_sequence")
