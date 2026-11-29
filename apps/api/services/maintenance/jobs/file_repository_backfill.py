# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job ensuring every active org has its internal file repository.

New orgs are provisioned at creation time; this sweep covers orgs that predate
that wiring or whose creation-time provisioning failed transiently. It runs as
a periodic job (not at startup) so a storage hiccup never delays boot, and a
partially failed sweep is reported as a FAILED job run instead of a
success-looking log line.

The sweep also re-runs the bucket bootstrap for the bundled object store, so a
store that was down at API startup (host boot order, a restored volume) gets
its buckets without an API restart. An unreachable store is recorded in the
job notes rather than failing the run: uploads already surface that.
"""

import asyncio
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from .. import JobResult


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Provision missing per-org internal file repositories; fail on any miss."""
    settings = get_settings()
    if not settings.s3_internal_enabled:
        return JobResult(notes={"skipped": "s3_internal_disabled"})

    # The provisioning helpers live in the repositories router module; a lazy
    # import avoids a services -> routers edge at module load.
    from ....routers.repositories import ensure_org_file_repositories
    from ...storage.bootstrap import bootstrap_buckets

    # No wait: a periodic sweep must not stall on a store that is down.
    buckets = await asyncio.to_thread(bootstrap_buckets, wait_seconds=0)

    ensured, failed = await ensure_org_file_repositories(db)
    if failed:
        # Successfully provisioned orgs are already committed; raising marks
        # this run FAILED so the gap is visible in maintenance health instead
        # of being masked. Per-org details are in the warning logs.
        raise RuntimeError(
            f"{failed} of {ensured + failed} active organization(s) failed internal "
            "file-repository provisioning"
        )
    return JobResult(scanned=ensured, affected=ensured, notes={"object_store": buckets.as_notes()})
