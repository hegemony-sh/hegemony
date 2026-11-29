# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry's background job: the daily image cleanup.

The platform's maintenance tick runs it while the extension is enabled and
lists it as ``registry:image_retention``; the Retention page's Run now asks
for a run at the next tick. The work is in
:mod:`hegemony_registry.services.retention`, imported only when the job runs,
so this module stays as light as the extension's entry point.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from packages.core.extensions import (
    ExtensionContext,
    ExtensionJob,
    ExtensionJobResult,
    extension_job_name,
)

from .settings import EXTENSION_ID

#: The cleanup's name within the extension.
IMAGE_RETENTION_JOB = "image_retention"
#: The name the platform lists it under, and requests a run by.
IMAGE_RETENTION_JOB_NAME = extension_job_name(EXTENSION_ID, IMAGE_RETENTION_JOB)
#: How often it runs on its own: daily.
IMAGE_RETENTION_INTERVAL_SECONDS = 86400


async def _image_retention(context: ExtensionContext, db: Any, now: datetime) -> ExtensionJobResult:
    from .services.retention import run_retention_job

    return await run_retention_job(context, db, now)


JOBS = (
    ExtensionJob(
        name=IMAGE_RETENTION_JOB,
        description=(
            "Deletes the platform registry's cached copies and build tags the Retention "
            "page's rules remove (Artifacts → Container Images → Retention)."
        ),
        run=_image_retention,
        interval_seconds=IMAGE_RETENTION_INTERVAL_SECONDS,
    ),
)
