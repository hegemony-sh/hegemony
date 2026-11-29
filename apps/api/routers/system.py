# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""System router: which release and build of Hegemony the instance runs.

``GET /system/version`` is for signed-in callers only (``system:version`` in
auth/actions.yaml). A version number tells an anonymous visitor which known
vulnerabilities apply, so it stays off the public probes.
"""

from fastapi import APIRouter

from packages.core.version import get_build_info

from ..schemas import AUTH_ERROR_RESPONSES, VersionInfo

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/version", response_model=VersionInfo, responses=AUTH_ERROR_RESPONSES)
async def get_version() -> VersionInfo:
    """The Hegemony release this instance runs, with the commit and date of its build.

    The web UI shows it in the user menu and compares it with its own version,
    to tell when the browser holds a UI from another release.
    """
    build = get_build_info()
    return VersionInfo(version=build.version, commit=build.commit, build_date=build.build_date)
