# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's request for a container step's access, and its revocation.

See :mod:`apps.api.services.step_access` for who answers and how. Both routes
are worker callbacks (the internal token), like the run's other callbacks.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.extensions import StepAccessRequest

from ..db import get_db
from ..internal_idempotency import no_store
from ..models import Organization, Run
from ..services import step_access as step_access_service
from ..services.statuses import TERMINAL_RUN_STATUSES

router = APIRouter(prefix="/internal", tags=["internal"])


class StepAccessRequestBody(BaseModel):
    """A worker's request for what a container step gets before it runs."""

    step_id: str = Field(min_length=1, max_length=100)
    ttl_seconds: int = Field(
        default=3600,
        ge=1,
        description=(
            "How long the access should last. The platform clamps it to 1 minute .. 24 "
            "hours; providers may grant less."
        ),
    )
    builds_images: bool = Field(
        default=False,
        description="Whether the step builds an image (its handler declares builds_images).",
    )


class StepRegistryLogin(BaseModel):
    """A login the step's Docker configuration gets for one registry host."""

    registry: str
    username: str
    password: str


class StepImageCache(BaseModel):
    """A registry that keeps copies of the images the step pulls."""

    registry: str = Field(description="Host name image references use.")
    api_url: str = Field(description="Base URL of the registry's HTTP API, from the worker.")
    namespace: str = Field(description="Repository prefix the step reads first and writes under.")
    read_namespaces: list[str] = Field(
        description="Read-only prefixes consulted after `namespace`, in order."
    )


class StepImageBuild(BaseModel):
    """Where an image the step builds goes."""

    registry: str
    namespace: str
    push: bool = Field(description="Whether the build is pushed there, or kept in the sandbox.")


class StepGrant(BaseModel):
    """One provider's grant; ``handle`` revokes it when the step ends."""

    provider: str = Field(description="The id of the extension that granted it.")
    handle: str
    logins: list[StepRegistryLogin]
    image_cache: StepImageCache | None = None
    image_build: StepImageBuild | None = None


class StepAccessProblem(BaseModel):
    """A provider that could not grant access; ``message`` goes to the step's log."""

    provider: str
    message: str


class StepAccessResponse(BaseModel):
    """What a container step gets, from every provider that answered."""

    grants: list[StepGrant]
    problems: list[StepAccessProblem]


@router.post(
    "/runs/{run_id}/step-access",
    dependencies=[Depends(no_store)],  # the answer holds a credential
    response_model=StepAccessResponse,
    responses={
        404: {"description": "Run not found"},
        409: {"description": "The run has ended"},
    },
)
async def open_step_access(
    run_id: UUID, payload: StepAccessRequestBody, db: AsyncSession = Depends(get_db)
) -> StepAccessResponse:
    """Ask every enabled extension that grants step access what a container step gets."""
    run = await db.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise HTTPException(status_code=409, detail="The run has ended")
    org = await db.get(Organization, run.org_id)
    if org is None:
        raise HTTPException(status_code=404, detail="Run not found")
    request = StepAccessRequest(
        run_id=str(run.id),
        step_id=payload.step_id,
        org_id=str(org.id),
        org_slug=org.slug,
        ttl_seconds=step_access_service.clamp_ttl(payload.ttl_seconds),
        builds_images=payload.builds_images,
    )
    granted, problems = await step_access_service.grant_step_access(db, request)
    return StepAccessResponse(
        grants=[
            StepGrant(
                provider=item.provider,
                handle=item.access.handle,
                logins=[
                    StepRegistryLogin(
                        registry=login.registry, username=login.username, password=login.password
                    )
                    for login in item.access.logins
                ],
                image_cache=(
                    StepImageCache(
                        registry=cache.registry,
                        api_url=cache.api_url,
                        namespace=cache.namespace,
                        read_namespaces=list(cache.read_namespaces),
                    )
                    if (cache := item.access.image_cache) is not None
                    else None
                ),
                image_build=(
                    StepImageBuild(
                        registry=build.registry, namespace=build.namespace, push=build.push
                    )
                    if (build := item.access.image_build) is not None
                    else None
                ),
            )
            for item in granted
        ],
        problems=[StepAccessProblem(provider=p.provider, message=p.message) for p in problems],
    )


@router.delete(
    "/runs/{run_id}/step-access/{provider}",
    status_code=204,
    responses={
        204: {"description": "Revoked (or already revoked)"},
        404: {"description": "No installed provider has this id"},
    },
)
async def close_step_access(
    run_id: UUID,
    provider: str = Path(min_length=1, max_length=100),
    handle: str = Query(min_length=1, max_length=200),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Revoke one grant of a container step once the step has ended."""
    try:
        revoked = await step_access_service.revoke_step_access(db, provider, str(run_id), handle)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="The handle is not one this provider issued"
        ) from exc
    if not revoked:
        raise HTTPException(status_code=404, detail="No installed provider has this id")
    return Response(status_code=204)
