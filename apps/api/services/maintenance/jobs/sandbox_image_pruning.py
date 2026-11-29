# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that reclaims disk inside the Docker-in-Docker sandbox.

Flow *containers* are reclaimed by the worker's janitor, but the images they
pull and the build cache they produce accumulate in the sandbox's `dind-data`
volume with no GC whatsoever — see `docs/architecture/container-sandbox.md`
(Cleanup and Disk Growth). On a long-lived stack that grows until the host
disk fills, taking the platform services down with it.

Only two categories are swept, chosen because both are regenerable and
neither can be in use by a running step:

- **Dangling images** — untagged layers orphaned when a moving tag is
  re-pulled or an image rebuilt. Tagged images are never touched, so a flow
  cannot lose the image it is about to run. (The daemon also refuses to
  remove an image a container still references.)
- **Build cache** — regenerable by definition; the cost of dropping it is a
  slower next `docker build`, never a broken one.

Stopped containers and inner volumes are deliberately left alone. Containers
belong to `apps/worker/container_cleanup.py`, which applies a grace period
this job cannot see — sweeping them from here would race a step another
worker replica is still provisioning. Volumes can hold flow data.

The daemon is attested before anything is deleted, the same way egress
enforcement attests it before programming firewall rules: a
prune aimed at the wrong endpoint would delete an operator's own images, so
an absent or mismatched sandbox marker deletes nothing.

Every deployment runs the sandbox, so a missing endpoint or token, or a
daemon that answers but does not attest, is a broken stack rather than one
without the feature. The job raises in each case: the run records FAILED and
platform health shows it, where a skip would report a clean sweep of a
sandbox that is never pruned. A daemon that cannot be reached at all raises
too, as the HTTP client's connection error.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.egress import (
    SANDBOX_MARKER_VOLUME,
    SANDBOX_TOKEN_LABEL,
    sandbox_token_matches,
)
from packages.core.settings import get_settings

from .. import JobResult

logger = logging.getLogger(__name__)

# Generous enough to prune a large estate, bounded enough that a wedged
# daemon cannot hold the job's lease open indefinitely.
_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0)


def resolve_engine_base_url(docker_host: str) -> str | None:
    """Return the HTTP base URL of the sandbox daemon, or None when unusable.

    Only plain ``tcp://`` endpoints are supported. The API container has no
    unix socket into the sandbox, and a TLS daemon would need a certificate
    lifecycle this job does not carry. An empty endpoint names no daemon at
    all, and this job never guesses one.
    """
    endpoint = (docker_host or "").strip()
    if not endpoint:
        return None
    parts = urlsplit(endpoint)
    if parts.scheme not in ("tcp", "http"):
        return None
    try:
        host, port = parts.hostname, parts.port
    except ValueError:  # malformed port
        return None
    if not host or not port:
        return None
    # `hostname` strips the brackets an IPv6 literal must keep to be
    # distinguishable from the port separator. The dind overlay assigns the
    # sandbox a fixed IPv6, so a literal endpoint is a configuration an
    # operator can reasonably write.
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


class SandboxNotAttestedError(RuntimeError):
    """The daemon answered but is not the sandbox this stack provisioned."""


async def _require_attested(client: httpx.AsyncClient, base_url: str, token: str) -> None:
    """Raise unless the daemon carries the marker volume with our token.

    A 404 means "no marker, so not our sandbox", and a label that differs
    means another stack's sandbox or a token rotated without restamping the
    marker; both raise :class:`SandboxNotAttestedError`. Anything else — a
    500 from a struggling daemon, a 503 from something in front of it — is a
    failure to *determine* attestation and raises as the HTTP error. Every
    path fails the job run: none of them earns the clean sweep a skip would
    report.
    """
    response = await client.get(f"/volumes/{SANDBOX_MARKER_VOLUME}")
    if response.status_code == httpx.codes.NOT_FOUND:
        raise SandboxNotAttestedError(
            f"the daemon at {base_url} carries no sandbox marker volume "
            f"({SANDBOX_MARKER_VOLUME}), so it is not the attested Docker-in-Docker "
            "sandbox; nothing was pruned"
        )
    response.raise_for_status()
    labels = response.json().get("Labels") or {}
    if not sandbox_token_matches(labels.get(SANDBOX_TOKEN_LABEL), token):
        raise SandboxNotAttestedError(
            f"sandbox marker token mismatch: the daemon at {base_url} was provisioned "
            "with a different token than HEGEMONY_CONTAINER_SANDBOX_TOKEN (compose "
            "sets both from HEGEMONY_SANDBOX_TOKEN); nothing was pruned"
        )


async def _prune_dangling_images(client: httpx.AsyncClient) -> tuple[int, int]:
    """Remove untagged images; returns (count, bytes reclaimed).

    The ``dangling=true`` filter is Docker's own default here, but it is sent
    explicitly: this endpoint's blast radius is the difference between that
    default and its opposite, and a reader should not have to know which way
    an omitted filter falls.
    """
    response = await client.post(
        "/images/prune", params={"filters": json.dumps({"dangling": ["true"]})}
    )
    response.raise_for_status()
    payload = response.json()
    return len(payload.get("ImagesDeleted") or []), int(payload.get("SpaceReclaimed") or 0)


async def _prune_build_cache(client: httpx.AsyncClient) -> tuple[int, int]:
    """Remove unused build cache; returns (count, bytes reclaimed)."""
    response = await client.post("/build/prune")
    response.raise_for_status()
    payload = response.json()
    return len(payload.get("CachesDeleted") or []), int(payload.get("SpaceReclaimed") or 0)


async def prune_sandbox(
    *,
    base_url: str,
    token: str,
    prune_build_cache: bool,
    transport: httpx.AsyncBaseTransport | None = None,
) -> JobResult:
    """Attest the daemon at ``base_url``, then prune it.

    Raises :class:`SandboxNotAttestedError`, before any prune request, when
    the daemon is not the attested sandbox.

    ``transport`` exists so tests can drive the whole path over
    ``httpx.MockTransport`` instead of a live daemon.
    """
    # trust_env=False for the same reason the pull-progress client sets it:
    # platform containers carry proxy variables that must never intercept
    # traffic to a stack-internal daemon.
    async with httpx.AsyncClient(
        base_url=base_url, timeout=_TIMEOUT, trust_env=False, transport=transport
    ) as client:
        await _require_attested(client, base_url, token)

        images_deleted, image_bytes = await _prune_dangling_images(client)
        cache_deleted, cache_bytes = 0, 0
        if prune_build_cache:
            cache_deleted, cache_bytes = await _prune_build_cache(client)

    total_deleted = images_deleted + cache_deleted
    total_bytes = image_bytes + cache_bytes
    logger.info(
        "Pruned sandbox daemon: %d image(s), %d build cache record(s), %d bytes reclaimed",
        images_deleted,
        cache_deleted,
        total_bytes,
        extra={
            "action": "sandbox_images_pruned",
            "images_deleted": images_deleted,
            "build_cache_deleted": cache_deleted,
            "bytes_reclaimed": total_bytes,
        },
    )
    # The daemon reports only what it removed, never what it considered, so
    # scanned can say nothing more than affected does.
    return JobResult(
        scanned=total_deleted,
        affected=total_deleted,
        notes={
            "images_deleted": images_deleted,
            "image_bytes_reclaimed": image_bytes,
            "build_cache_deleted": cache_deleted,
            "build_cache_bytes_reclaimed": cache_bytes,
            "bytes_reclaimed": total_bytes,
        },
    )


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Prune dangling images and build cache on the attested sandbox daemon."""
    settings = get_settings()

    base_url = resolve_engine_base_url(settings.container_docker_host)
    if base_url is None:
        raise RuntimeError(
            "HEGEMONY_CONTAINER_DOCKER_HOST is empty or not a tcp:// endpoint "
            f"({settings.container_docker_host!r}); the sandbox daemon cannot be "
            "pruned, so dind-data grows until this is fixed"
        )

    token = settings.container_sandbox_token.strip()
    if not token:
        # Same posture as egress enforcement: without the shared token there
        # is no way to prove this endpoint is ours, so nothing is deleted.
        raise RuntimeError(
            "HEGEMONY_CONTAINER_SANDBOX_TOKEN is empty (compose sets it from "
            "HEGEMONY_SANDBOX_TOKEN); the sandbox daemon cannot be attested, so "
            "nothing is pruned"
        )

    return await prune_sandbox(
        base_url=base_url,
        token=token,
        prune_build_cache=settings.maintenance_sandbox_prune_build_cache,
    )
