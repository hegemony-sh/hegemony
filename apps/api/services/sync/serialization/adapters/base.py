# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The adapter contract every resource family implements.

Adapters are asked to export their rows, validate incoming payloads, and classify a
desired payload against what is live. Families that this slice cannot sync are still
registered, as UnsupportedAdapter, so asking for one fails with a reason instead of
quietly yielding an empty export.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Set
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncChangeKind, PlatformSyncResourceFamily

from ...platform.errors import PlatformSyncError


@dataclass(slots=True)
class AdapterExportItem:
    """One exported record: its family, natural key, path in the bundle, and payload."""

    family: PlatformSyncResourceFamily
    natural_key: str
    relative_path: str
    payload: dict[str, Any]


class PlatformSyncAdapter(ABC):
    """Base class binding one resource family to its payload model.

    Subclasses declare ``family`` and implement ``payload_model`` and the
    export/apply halves. Override ``export_payload_model`` when the internal payload
    model is wider than what may leave the platform - DB-derived columns and secret
    references must not reach a portable bundle.
    """

    family: PlatformSyncResourceFamily
    supported: bool = True
    support_reason: str | None = None

    @abstractmethod
    def payload_model(self) -> type[BaseModel]:
        """Return the pydantic model that payloads of this family must satisfy."""

    def export_payload_model(self) -> type[BaseModel]:
        """Strict model used to validate exported payloads in the envelope.

        Defaults to ``payload_model()``. Adapters whose internal payload
        model is wider than the canonical export contract (e.g. exposes
        DB-derived fields or secrets that must not be serialized into a
        portable bundle) override this to return the narrower export
        shape.
        """
        return self.payload_model()

    def validate(self, payload: dict[str, Any]) -> BaseModel:
        """Parse ``payload`` through :meth:`payload_model`, returning the validated instance."""
        return self.payload_model().model_validate(payload)

    def check_payload(self, payload: dict[str, Any]) -> None:
        """Refuse an incoming payload that :meth:`apply_upsert` would refuse, without the DB.

        Called for a changed item in a preview and before apply, so a preview
        reports the same item errors as the import. Not called on exports or
        live state, which :meth:`validate` also reads: an exported value the
        import would refuse (a redacted credential) must stay readable there.
        The default accepts everything.
        """
        return None

    def diff(self, desired: BaseModel, live: dict[str, Any] | None) -> PlatformSyncChangeKind:
        """Classify ``desired`` against the ``live`` payload.

        CREATE when nothing is live, NOOP when the dumped model equals the live
        dict exactly, UPDATE otherwise.
        """
        if live is None:
            return PlatformSyncChangeKind.CREATE
        if desired.model_dump() == live:
            return PlatformSyncChangeKind.NOOP
        return PlatformSyncChangeKind.UPDATE

    @abstractmethod
    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every live row of this family as a bundle-ready item."""

    async def export_named_items(
        self, db: AsyncSession, names: Set[str]
    ) -> list[AdapterExportItem]:
        """Export at least the live rows called ``names``, each as :meth:`export_items` would.

        For comparing a few entries with live state. The default exports them
        all; a family whose rows are costly to export overrides it.
        """
        return await self.export_items(db)

    @abstractmethod
    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, Any]]:
        """Return the live payloads keyed by natural key, for diffing against desired state."""

    @abstractmethod
    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, Any]
    ) -> list[Any] | None:
        """Create or update the row for ``natural_key`` from ``payload``.

        May return deferred actions (e.g. secret-backend writes) that the engine
        runs only after the surrounding DB transaction commits.
        """


class UnsupportedAdapter(PlatformSyncAdapter):
    """Stands in for a family this slice cannot sync.

    Every operation raises MODE_NOT_SUPPORTED carrying the reason, so an unsupported
    family is a visible refusal rather than an empty result.
    """

    supported = False

    def __init__(self, family: PlatformSyncResourceFamily, reason: str) -> None:
        self.family = family
        self.support_reason = reason

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Raise ``MODE_NOT_SUPPORTED`` — an unsupported family exports nothing."""
        raise PlatformSyncError(
            "MODE_NOT_SUPPORTED",
            detail=f"Resource family '{self.family.value}' is not supported in this slice",
            metadata={"family": self.family.value, "reason": self.support_reason},
        )

    def payload_model(self) -> type[BaseModel]:
        """Raise ``MODE_NOT_SUPPORTED`` — this family has no payload model in this slice."""
        raise PlatformSyncError(
            "MODE_NOT_SUPPORTED",
            detail=f"Resource family '{self.family.value}' has no payload model in this slice",
            metadata={"family": self.family.value, "reason": self.support_reason},
        )

    def validate(self, payload: dict[str, Any]) -> BaseModel:
        """Raise ``MODE_NOT_SUPPORTED`` instead of validating."""
        raise PlatformSyncError(
            "MODE_NOT_SUPPORTED",
            detail=f"Resource family '{self.family.value}' cannot be validated in this slice",
            metadata={"family": self.family.value, "reason": self.support_reason},
        )

    def diff(self, desired: BaseModel, live: dict[str, Any] | None) -> PlatformSyncChangeKind:
        """Raise ``MODE_NOT_SUPPORTED`` instead of classifying a change."""
        raise PlatformSyncError(
            "MODE_NOT_SUPPORTED",
            detail=f"Resource family '{self.family.value}' cannot be diffed in this slice",
            metadata={"family": self.family.value, "reason": self.support_reason},
        )

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, Any]]:
        """Return an empty mapping — the one operation here that does not raise.

        Keeps a caller that reads live state for every family working, so the
        refusal surfaces on the specific unsupported items instead.
        """
        return {}

    async def apply_upsert(
        self, db: AsyncSession, natural_key: str, payload: dict[str, Any]
    ) -> list[Any] | None:
        """Raise ``MODE_NOT_SUPPORTED`` instead of writing anything."""
        raise PlatformSyncError(
            "MODE_NOT_SUPPORTED",
            detail=f"Resource family '{self.family.value}' cannot be safely applied in this slice",
            metadata={"family": self.family.value, "reason": self.support_reason},
        )
