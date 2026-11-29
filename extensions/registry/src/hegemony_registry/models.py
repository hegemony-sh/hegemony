# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry's own tables: image imports and retention rules.

``registry_image_transfers`` holds one image import each,
``registry_retention_policies`` the rules the image cleanup applies. They are
apart from the platform's models: the registry's migrations (``migrations/``)
create them, and the platform's migrate command applies them. ``org_id``
refers to ``organizations.id``; the migrations make that a foreign key, so the
models, whose metadata does not hold the platform's tables, leave it out.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from uuid import UUID as UUIDType, uuid4

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

_DateTimeTZ = DateTime(timezone=True)


class RegistryBase(DeclarativeBase):
    """The registry's own tables, apart from the platform's."""


class ImageTransferStatus(str, Enum):
    """An image import's state. ``queued`` waits for a free slot in the API."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ImageTransfer(RegistryBase):
    """One image import: an uploaded archive pushed into the platform registry.

    The import pushes the image an OCI image layout archive holds under
    ``repository:tag``. It runs in the background inside the API that
    accepted the upload, which renews ``lease_expires_at`` while it works: a
    row still ``queued`` or ``running`` with an expired lease belongs to an
    API that stopped, and is marked failed at the next startup. A download
    streamed straight to the browser is not a transfer; the audit log
    records it.

    ``org_id`` is the organization whose namespace the image is in, and is
    NULL for the ``global`` namespace (a platform admin's transfer).
    """

    __tablename__ = "registry_image_transfers"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    org_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    namespace: Mapped[str] = mapped_column(String(255), nullable=False)
    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    tag: Mapped[str] = mapped_column(String(128), nullable=False)
    # The uploaded archive's name as the browser sent it (display only).
    archive_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    archive_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # The manifest the tag points at after the import.
    digest: Mapped[str | None] = mapped_column(String(150), nullable=True)
    media_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bytes_total: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bytes_done: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    blobs_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    blobs_done: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Blobs the registry already held, so the import did not upload them again.
    blobs_skipped: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    notes: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_sub: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        _DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(_DateTimeTZ, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(_DateTimeTZ, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(_DateTimeTZ, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(_DateTimeTZ, nullable=True)


#: The scope of the platform-wide retention rules, the only one so far. An
#: organization's own rules, should they come, take ``org:<organization id>``.
PLATFORM_SCOPE = "platform"


class RetentionPolicy(RegistryBase):
    """The rules the image cleanup applies, saved on the Retention page.

    One row per scope: ``platform`` (``org_id`` NULL) holds the rules for every
    namespace. With no row the defaults apply (see
    :mod:`hegemony_registry.services.retention`). A count or a number of days
    of 0 means "none kept" and "never", as the page explains.
    """

    __tablename__ = "registry_retention_policies"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    org_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Cached copies of upstream images (orgs/<slug>/<host>/..., global/<host>/...).
    cache_unused_days: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_keep_newest: Mapped[int] = mapped_column(Integer, nullable=False)
    # The run-<id> tags container.build gives every image it builds.
    run_tags_max_age_days: Mapped[int] = mapped_column(Integer, nullable=False)
    run_tags_keep_newest: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        _DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        _DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_sub: Mapped[str | None] = mapped_column(String(255), nullable=True)
