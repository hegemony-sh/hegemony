---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

name: new-migration
description: "Create an Alembic database migration in Hegemony (apps/api/alembic/versions): naming, revision chain, template and the PostgreSQL baseline test. Use whenever a task changes a database model or the schema."
argument-hint: "Describe the schema change (table, columns, constraints)"
---
Create a new Alembic migration for Hegemony.

> All commands below assume the working directory is the **repository root**.

## Steps

1. Read the migration guide at `docs/development/migrations.md`
2. Find the latest migration file:

   ```bash
   ls apps/api/alembic/versions/*.py | sort -V | tail -5
   ```

3. Note the highest NNN sequence number and its revision ID.
4. Create the new migration file at `apps/api/alembic/versions/` using:
   - File name: `YYYYMMDD_NNN_<description>.py` (today's date, NNN+1)
   - Revision ID: `NNN_<short_description>`
   - `down_revision`: previous migration's revision ID
5. Use the exact template from migrations.md — include docstring, proper imports, upgrade/downgrade.
6. Verify the chain: `task db:history`
7. Run the PostgreSQL baseline test, which upgrades an empty database with the whole chain and compares it with the models (`HEGEMONY_TEST_DATABASE_URL` names a PostgreSQL server): `uv run pytest tests/db/test_migration_baseline_postgresql.py -p no:cacheprovider`. What it does not compare (primary keys, an index's access method, defaults no model declares, triggers and the view; see "The chain must equal the models" in migrations.md) needs an assertion of its own in the new revision's test

## Requirements

- The user will describe what the migration should do (add table, add column, etc.)
- Follow all conventions from migrations.md precisely
- The chain starts at the 1.0.0 baseline `001_baseline_1_0_0` (never edit it); the first revision after it is `002_*`
- `audit_logs` is append-only (a database trigger refuses UPDATE/DELETE); a data migration that must touch it runs `SET LOCAL hegemony.audit_maintenance = 'on'` first (revisions may name that setting; application code may not, apart from the retention path in `apps/api/audit.py`)
