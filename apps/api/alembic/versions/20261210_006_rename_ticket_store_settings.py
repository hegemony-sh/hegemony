# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Rename the stored session-ticket store timeouts to their Valkey names.

Revision ID: 006_rename_ticket_store_settings
Revises: 005_drop_stored_file_metadata_json
Create Date: 2026-12-10 00:00:00.000000

The shared session-ticket store moved to Valkey, and its settings were
renamed with it. Two of them can be changed under Settings -> Platform
Configuration, so a platform admin may have stored a value under the old
name. An override under a name the platform no longer knows would stop
every stored override from applying, so the rows take the new names.

A row already stored under the new name wins: the old one is dropped.

Updates:
- rows of platform_setting_overrides, by key
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "006_rename_ticket_store_settings"
down_revision: str | None = "005_drop_stored_file_metadata_json"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Old key -> new key.
_RENAMED = {
    "bff_ticket_redis_socket_connect_timeout_seconds": (
        "bff_ticket_valkey_socket_connect_timeout_seconds"
    ),
    "bff_ticket_redis_socket_timeout_seconds": "bff_ticket_valkey_socket_timeout_seconds",
}


def _rename(pairs: dict[str, str]) -> None:
    for old, new in pairs.items():
        params = {"old": old, "new": new}
        op.execute(
            sa.text(
                "DELETE FROM platform_setting_overrides WHERE key = :old "
                "AND EXISTS (SELECT 1 FROM platform_setting_overrides WHERE key = :new)"
            ).bindparams(**params)
        )
        op.execute(
            sa.text("UPDATE platform_setting_overrides SET key = :new WHERE key = :old").bindparams(
                **params
            )
        )


def upgrade() -> None:
    """Store the overrides under the new names."""
    _rename(_RENAMED)


def downgrade() -> None:
    """Store them under the old names again."""
    _rename({new: old for old, new in _RENAMED.items()})
