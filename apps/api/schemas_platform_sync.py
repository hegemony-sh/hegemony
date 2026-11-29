# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pydantic schemas for Platform Sync API routes.

A profile exports the platform's configuration into a Git repository; nothing
here reads configuration back from Git.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from packages.core.defaults import (
    DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED,
    DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED,
)
from packages.core.enums import (
    PlatformSyncOperation,
    PlatformSyncResourceFamily,
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
)

from .schemas import DateTimeUTC

PLATFORM_SYNC_MIN_SCHEDULE_INTERVAL_SECONDS = 60

# Keys a profile carried while Git could still apply configuration to the
# platform. Clients and bundles written then still send them; they mean nothing
# now.
_LEGACY_PROFILE_APPLY_KEYS = ("destructive_policy", "auto_apply_non_destructive")
# Modes that exported, which is all a profile does now.
_LEGACY_EXPORTING_MODES = ("backup", "bidirectional")


def drop_legacy_mode_keys(data: Any) -> Any:
    """Accept a profile written while profiles had a mode.

    ``mode: backup`` and ``mode: bidirectional`` both exported, so they stand
    for the export-only profile every profile now is, and the apply settings
    that came with them are dropped. ``mode: mirror`` read Git into the
    platform and never exported: taking it as an export would start writing
    the platform over the files it read, so it is refused with guidance
    instead of changing what the profile does. An empty ``mode`` (a blanked
    line in old YAML) names no mode and is ignored like a missing one.
    """
    if not isinstance(data, dict):
        return data
    if "mode" not in data and not any(key in data for key in _LEGACY_PROFILE_APPLY_KEYS):
        return data
    data = dict(data)
    for key in _LEGACY_PROFILE_APPLY_KEYS:
        data.pop(key, None)
    if "mode" in data:
        mode = data.pop("mode")
        if mode is not None and mode not in _LEGACY_EXPORTING_MODES:
            raise ValueError(
                f"platform sync profile '{data.get('name', '?')}': mode {mode!r} is no "
                "longer supported. Git no longer applies configuration to the platform; "
                "a profile only exports. Leave out 'mode' to export the platform to this "
                "repository path instead"
            )
    return data


def _validate_and_normalize_base_path(value: str) -> str:
    base_path = value.strip()
    if not base_path:
        raise ValueError("base_path must not be empty")
    if "\x00" in base_path:
        raise ValueError("base_path must not contain null bytes")
    if "\\" in base_path:
        raise ValueError("base_path must not contain backslashes")
    if base_path.startswith("/"):
        raise ValueError("base_path must be relative")
    if ".." in base_path.split("/"):
        raise ValueError("base_path must not contain path traversal")
    return base_path.strip("/")


class PlatformSyncProfileBase(BaseModel):
    """Shared fields for profile create/update payloads."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(None, max_length=4000)
    git_repo_id: UUID
    branch: str = Field(..., min_length=1, max_length=255)
    base_path: str = Field(..., min_length=1, max_length=1024)
    enabled: bool = DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED
    schedule_enabled: bool = DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED
    schedule_interval_seconds: int | None = Field(
        None, ge=PLATFORM_SYNC_MIN_SCHEDULE_INTERVAL_SECONDS
    )
    included_families: list[PlatformSyncResourceFamily] = Field(default_factory=list)
    excluded_families: list[PlatformSyncResourceFamily] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_mode_keys(cls, data: Any) -> Any:
        """Drop the keys of an exporting mode; refuse ``mode: mirror``.

        See :func:`drop_legacy_mode_keys`.
        """
        return drop_legacy_mode_keys(data)

    @field_validator("base_path")
    @classmethod
    def validate_base_path(cls, value: str) -> str:
        """Reject unsafe ``base_path`` values and strip surrounding slashes.

        Delegates to :func:`_validate_and_normalize_base_path`: empty, absolute,
        traversing, backslash- or NUL-containing paths raise ``ValueError``.
        """
        return _validate_and_normalize_base_path(value)

    @model_validator(mode="after")
    def validate_schedule_semantics(self) -> PlatformSyncProfileBase:
        """Require an interval when the schedule is enabled; clear any inert one when disabled."""
        if self.schedule_enabled and self.schedule_interval_seconds is None:
            raise ValueError("schedule_interval_seconds is required when schedule_enabled=true")
        if not self.schedule_enabled and self.schedule_interval_seconds is not None:
            # Intentional normalization in this after-validator: disabled schedules
            # should not retain inert interval values in persisted profile state.
            self.schedule_interval_seconds = None
        return self

    @model_validator(mode="after")
    def validate_family_filters(self) -> PlatformSyncProfileBase:
        """Reject any overlap between ``included_families`` and ``excluded_families``."""
        overlap = set(self.included_families).intersection(set(self.excluded_families))
        if overlap:
            overlap_values = ", ".join(sorted(member.value for member in overlap))
            raise ValueError(f"included_families and excluded_families overlap: {overlap_values}")
        return self


class PlatformSyncProfileCreate(PlatformSyncProfileBase):
    """Request payload for creating a platform sync profile."""


class PlatformSyncProfileUpdate(BaseModel):
    """Patch payload for updating an existing platform sync profile."""

    name: str | None = Field(None, min_length=1, max_length=255)
    description: str | None = Field(None, max_length=4000)
    git_repo_id: UUID | None = None
    branch: str | None = Field(None, min_length=1, max_length=255)
    base_path: str | None = Field(None, min_length=1, max_length=1024)
    enabled: bool | None = None
    schedule_enabled: bool | None = None
    schedule_interval_seconds: int | None = Field(
        None, ge=PLATFORM_SYNC_MIN_SCHEDULE_INTERVAL_SECONDS
    )
    included_families: list[PlatformSyncResourceFamily] | None = None
    excluded_families: list[PlatformSyncResourceFamily] | None = None

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_mode_keys(cls, data: Any) -> Any:
        """Drop the keys of an exporting mode; refuse ``mode: mirror``.

        See :func:`drop_legacy_mode_keys`.
        """
        return drop_legacy_mode_keys(data)

    @field_validator("base_path")
    @classmethod
    def validate_base_path(cls, value: str | None) -> str | None:
        """Apply the base-path safety checks; ``None`` (field omitted) passes through."""
        if value is None:
            return None
        return _validate_and_normalize_base_path(value)

    @model_validator(mode="after")
    def validate_family_filters(self) -> PlatformSyncProfileUpdate:
        """Reject family overlap only when the patch provides both filter lists."""
        if self.included_families is None or self.excluded_families is None:
            return self
        overlap = set(self.included_families).intersection(set(self.excluded_families))
        if overlap:
            overlap_values = ", ".join(sorted(member.value for member in overlap))
            raise ValueError(f"included_families and excluded_families overlap: {overlap_values}")
        return self


class PlatformSyncProfileRead(BaseModel):
    """Read model for platform sync profiles."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str | None
    git_repo_id: UUID
    branch: str
    base_path: str
    enabled: bool
    schedule_enabled: bool
    schedule_interval_seconds: int | None
    included_families: list[PlatformSyncResourceFamily]
    excluded_families: list[PlatformSyncResourceFamily]
    last_export_sha: str | None
    last_bundle_hash: str | None
    last_run_id: UUID | None
    last_run_status: PlatformSyncRunStatus | None
    last_run_at: DateTimeUTC | None
    last_error: str | None
    created_at: DateTimeUTC
    updated_at: DateTimeUTC | None
    created_by: str | None
    updated_by: str | None
    deleted_at: DateTimeUTC | None


class PlatformSyncProfileListItem(BaseModel):
    """List model for profile index pages."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    git_repo_id: UUID
    branch: str
    base_path: str
    enabled: bool
    schedule_enabled: bool
    schedule_interval_seconds: int | None
    last_run_status: PlatformSyncRunStatus | None
    last_run_at: DateTimeUTC | None
    deleted_at: DateTimeUTC | None


class PlatformSyncRunRead(BaseModel):
    """Read model for platform sync run details."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    profile_id: UUID
    git_repo_id: UUID
    operation: PlatformSyncOperation
    trigger_source: PlatformSyncTriggerSource
    actor_user_id: UUID | None
    requested_by: str | None
    status: PlatformSyncRunStatus
    started_at: DateTimeUTC
    finished_at: DateTimeUTC | None
    duration_ms: int | None
    git_branch: str
    git_path: str
    source_sha: str | None
    result_sha: str | None
    counts: dict[str, int]
    summary_json: dict[str, Any]
    error_message: str | None
    notes: dict[str, Any] | None


class PlatformSyncRunListItem(BaseModel):
    """Compact list model for profile run history."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    operation: PlatformSyncOperation
    trigger_source: PlatformSyncTriggerSource
    status: PlatformSyncRunStatus
    started_at: DateTimeUTC
    finished_at: DateTimeUTC | None
    duration_ms: int | None
    source_sha: str | None

    result_sha: str | None
    counts: dict[str, int]


class PlatformSyncExportRequest(BaseModel):
    """Request payload for manual export trigger."""

    model_config = ConfigDict(extra="forbid")


class PlatformSyncOperationResponse(BaseModel):
    """Accepted response for the platform-sync export endpoint."""

    accepted: bool = True
    profile_id: UUID
    operation: PlatformSyncOperation
    queued_run_id: UUID | None = None
    message: str
