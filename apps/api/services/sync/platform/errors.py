# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform-sync error vocabulary.

Every failure carries a stable code, so the UI can react to the kind of problem
rather than parsing prose, and an HTTP status derived from that code in one place
instead of at each raise site.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException


@dataclass(frozen=True)
class ErrorSpec:
    """The HTTP status and default wording registered for one error code."""

    status_code: int
    default_detail: str


_ERROR_SPECS: dict[str, ErrorSpec] = {
    "PROFILE_DISABLED": ErrorSpec(409, "Platform sync profile is disabled"),
    "MODE_NOT_SUPPORTED": ErrorSpec(409, "Operation is not supported for this resource family"),
    "OPERATION_IN_PROGRESS": ErrorSpec(
        409, "Another platform sync operation is already in progress"
    ),
    "PATH_UNSAFE": ErrorSpec(400, "Unsafe path detected in bundle"),
    "BUNDLE_INVALID": ErrorSpec(400, "Platform sync bundle is invalid"),
    "PROFILE_NOT_FOUND": ErrorSpec(404, "Platform sync profile not found"),
    "OPERATOR_ACTION_REQUIRED": ErrorSpec(409, "Operator action is required"),
    "GIT_ERROR": ErrorSpec(502, "Git operation failed"),
    "GIT_REPO_NOT_FOUND": ErrorSpec(404, "Git repository for profile is not available"),
    "GIT_PUSH_CONFLICT": ErrorSpec(409, "Git push conflicted with the remote branch"),
    "STALE_REMOTE": ErrorSpec(409, "Remote branch has changed since the last sync"),
    "GIT_AUTH_ERROR": ErrorSpec(401, "Git authentication failed"),
    "GIT_NETWORK_ERROR": ErrorSpec(502, "Git network operation failed"),
    "GIT_BRANCH_NOT_FOUND": ErrorSpec(404, "Git branch was not found"),
    "SECRET_BACKEND_UNAVAILABLE": ErrorSpec(503, "Secret backend is unavailable"),
    "INTERNAL_ERROR": ErrorSpec(500, "Platform sync operation failed"),
}


class PlatformSyncError(Exception):
    """A platform-sync failure identified by a stable code.

    The code selects the HTTP status and default wording; ``detail`` overrides the
    wording and ``metadata`` carries structured context for the UI.
    """

    def __init__(
        self,
        code: str,
        detail: str | None = None,
        *,
        status_code: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        spec = _ERROR_SPECS.get(code, _ERROR_SPECS["INTERNAL_ERROR"])
        self.code = code
        self.detail = detail or spec.default_detail
        self.status_code = status_code or spec.status_code
        self.metadata = metadata or {}
        super().__init__(self.detail)

    def to_http_exception(self) -> HTTPException:
        """Convert to an :class:`HTTPException` whose detail carries the structured payload.

        The payload holds ``detail`` and ``code``, plus ``meta`` when metadata
        is present, so the UI receives the stable code rather than prose alone.
        """
        payload: dict[str, Any] = {"detail": self.detail, "code": self.code}
        if self.metadata:
            payload["meta"] = self.metadata
        return HTTPException(status_code=self.status_code, detail=payload)


def ensure(condition: bool, code: str, detail: str | None = None) -> None:
    """Raise :class:`PlatformSyncError` with ``code`` unless ``condition`` holds."""
    if not condition:
        raise PlatformSyncError(code, detail)
