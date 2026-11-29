# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""CX façade error taxonomy (techspec §9.3, §20)."""

from __future__ import annotations


class ConfigExchangeError(Exception):
    """Base error raised by the CX façade and converted to HTTP responses."""

    code: str = "CONFIG_EXCHANGE_ERROR"
    http_status: int = 400

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class UnsupportedLayoutTransportError(ConfigExchangeError):
    """The requested layout and transport combination is not implemented."""

    code = "UNSUPPORTED_LAYOUT_TRANSPORT"
    http_status = 400


class PlanNotFoundError(ConfigExchangeError):
    """The referenced plan does not exist."""

    code = "PLAN_NOT_FOUND"
    http_status = 404


class PlanExpiredError(ConfigExchangeError):
    """The plan is too old to apply; recompute it against current state."""

    code = "PLAN_EXPIRED"
    http_status = 410


class PlanContentMismatchError(ConfigExchangeError):
    """The bundle changed since the plan was computed, so the plan no longer describes
    it.
    """

    code = "PLAN_CONTENT_MISMATCH"
    http_status = 409


class PlanHasConflictsError(ConfigExchangeError):
    """The plan carries unresolved conflicts and cannot be applied as-is."""

    code = "PLAN_HAS_CONFLICTS"
    http_status = 409


class PlanReplayError(ConfigExchangeError):
    """The plan was already applied; plans are single-use so a retry cannot double-
    apply.
    """

    code = "PLAN_ALREADY_CONSUMED"
    http_status = 409


class DestructiveConfirmationRequiredError(ConfigExchangeError):
    """The plan deletes something and the caller has not confirmed it."""

    code = "DESTRUCTIVE_CONFIRMATION_REQUIRED"
    http_status = 409


class InvalidPayloadError(ConfigExchangeError):
    """The submitted payload does not match the schema for its family."""

    code = "INVALID_PAYLOAD"
    http_status = 400


class PayloadTooLargeError(ConfigExchangeError):
    """The submitted payload exceeds the configured size limit."""

    code = "PAYLOAD_TOO_LARGE"
    http_status = 413


class AccessChangeNotPermittedError(ConfigExchangeError):
    """The bundle changes organizations, memberships, IdP mappings or permission
    overrides that the caller may not change through the matching direct routes.
    """

    code = "ACCESS_CHANGE_NOT_PERMITTED"
    http_status = 403


class StepUpRequiredError(ConfigExchangeError):
    """The bundle makes changes whose direct routes need a fresh sign-in, and the
    caller signed in too long ago. Signing in again and repeating the request
    passes; the response carries the RFC 9470 challenge that asks for it.
    """

    code = "STEP_UP_REQUIRED"
    http_status = 401

    def __init__(self, message: str, *, max_age: int, detail: dict | None = None) -> None:
        super().__init__(message, detail=detail)
        self.max_age = max_age


class ExportBlockedError(ConfigExchangeError):
    """Live state holds something the bundle format cannot represent.

    Raised rather than dropping the entity, so an export never quietly
    produces a bundle that would re-import as less than what is installed.
    """

    code = "EXPORT_BLOCKED"
    http_status = 409
