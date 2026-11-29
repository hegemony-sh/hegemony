# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the Docker-in-Docker sandbox image/build-cache prune job.

The job deletes things, so most of what matters here is what it declines to
do: it must never issue a prune against a daemon it cannot prove is the
provisioned sandbox, and it must never widen past dangling images. Every stack
runs the sandbox, so declining for want of an endpoint, a token, or a daemon
that attests is a broken stack, and the job run has to say so by failing.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import MaintenanceJob
from apps.api.services.maintenance import JobSpec, run_due_jobs
from apps.api.services.maintenance.jobs import sandbox_image_pruning
from apps.api.services.maintenance.jobs.sandbox_image_pruning import (
    SandboxNotAttestedError,
    prune_sandbox,
    resolve_engine_base_url,
)
from packages.core.egress import SANDBOX_MARKER_VOLUME, SANDBOX_TOKEN_LABEL
from packages.core.enums import MaintenanceJobStatus

TOKEN = "sandbox-token-abc"
BASE_URL = "http://dind:2375"
NOW = datetime(2026, 4, 27, 12, tzinfo=UTC)


def _daemon(
    requests: list[httpx.Request],
    *,
    marker: dict[str, Any] | None,
    images: dict[str, Any] | None = None,
    build: dict[str, Any] | None = None,
    prune_status: int = 200,
    marker_status: int = 200,
) -> Callable[[httpx.Request], httpx.Response]:
    """Canned Engine API recording every request it receives."""

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == f"/volumes/{SANDBOX_MARKER_VOLUME}":
            if marker_status != 200:
                return httpx.Response(marker_status, json={"message": "daemon error"})
            if marker is None:
                return httpx.Response(404, json={"message": "no such volume"})
            return httpx.Response(200, json=marker)
        if path == "/images/prune":
            return httpx.Response(prune_status, json=images or {})
        if path == "/build/prune":
            return httpx.Response(prune_status, json=build or {})
        return httpx.Response(500, json={"message": f"unexpected path {path}"})

    return handler


def _paths(requests: list[httpx.Request]) -> list[str]:
    return [request.url.path for request in requests]


@pytest.mark.parametrize(
    ("docker_host", "expected"),
    [
        ("tcp://dind:2375", "http://dind:2375"),
        ("http://dind:2375", "http://dind:2375"),
        ("tcp://172.28.100.10:2375", "http://172.28.100.10:2375"),
        # The dind overlay assigns the sandbox a fixed IPv6; the literal keeps
        # its brackets or the port separator becomes ambiguous.
        ("tcp://[fd00:28:100::10]:2375", "http://[fd00:28:100::10]:2375"),
        # No endpoint, or one this job cannot reach over HTTP: the operator's
        # own daemon must never be pruned by guessing.
        ("", None),
        ("   ", None),
        ("unix:///var/run/docker.sock", None),
        ("ssh://user@host", None),
        ("npipe:////./pipe/docker_engine", None),
        # A TCP endpoint with no port is not addressable
        ("tcp://dind", None),
    ],
)
def test_endpoint_resolution(docker_host: str, expected: str | None) -> None:
    assert resolve_engine_base_url(docker_host) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("docker_host", ["", "   ", "unix:///var/run/docker.sock"])
async def test_missing_sandbox_endpoint_fails_the_job_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, docker_host: str
) -> None:
    """A skip would record SUCCESS for a sandbox that is never pruned.

    Raising is what makes the run FAILED and the job show in platform health.
    """
    monkeypatch.setattr(
        sandbox_image_pruning,
        "get_settings",
        lambda: SimpleNamespace(
            container_docker_host=docker_host,
            container_sandbox_token=TOKEN,
            maintenance_sandbox_prune_build_cache=True,
        ),
    )

    with pytest.raises(RuntimeError, match="HEGEMONY_CONTAINER_DOCKER_HOST"):
        await sandbox_image_pruning.run(db_session, NOW)


@pytest.mark.asyncio
async def test_missing_sandbox_endpoint_is_recorded_as_a_failed_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through the runner: the raise lands as FAILED with its reason."""
    monkeypatch.setattr(
        sandbox_image_pruning,
        "get_settings",
        lambda: SimpleNamespace(
            container_docker_host="",
            container_sandbox_token=TOKEN,
            maintenance_sandbox_prune_build_cache=True,
        ),
    )
    registry = {
        "sandbox_image_pruning": JobSpec(
            name="sandbox_image_pruning",
            interval_seconds=300,
            handler=sandbox_image_pruning.run,
            lease_seconds=60,
        )
    }

    tick = await run_due_jobs(db_session, now=NOW, registry=registry)

    assert [(item.name, item.status) for item in tick.ran] == [
        ("sandbox_image_pruning", MaintenanceJobStatus.FAILED)
    ]
    row = await db_session.get(MaintenanceJob, "sandbox_image_pruning")
    assert row is not None
    assert "HEGEMONY_CONTAINER_DOCKER_HOST" in (row.last_error or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "   "])
async def test_missing_token_fails_the_job_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setattr(
        sandbox_image_pruning,
        "get_settings",
        lambda: SimpleNamespace(
            container_docker_host="tcp://dind:2375",
            container_sandbox_token=token,
            maintenance_sandbox_prune_build_cache=True,
        ),
    )

    with pytest.raises(RuntimeError, match="HEGEMONY_CONTAINER_SANDBOX_TOKEN"):
        await sandbox_image_pruning.run(db_session, NOW)


@pytest.mark.asyncio
async def test_daemon_without_marker_volume_fails_and_is_never_pruned() -> None:
    """A daemon that answers without the marker is not ours: fail, delete nothing.

    Recording a skip would report a clean sweep of a sandbox that is never
    pruned, so the job raises and the run records FAILED.
    """
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(_daemon(requests, marker=None))

    with pytest.raises(SandboxNotAttestedError, match="no sandbox marker volume"):
        await prune_sandbox(
            base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
        )

    # The attestation probe is the only call that may reach an unproven daemon
    assert _paths(requests) == [f"/volumes/{SANDBOX_MARKER_VOLUME}"]


@pytest.mark.asyncio
async def test_marker_token_mismatch_fails_and_is_never_pruned() -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(requests, marker={"Labels": {SANDBOX_TOKEN_LABEL: "a-different-stack"}})
    )

    with pytest.raises(SandboxNotAttestedError, match="token mismatch"):
        await prune_sandbox(
            base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
        )

    assert _paths(requests) == [f"/volumes/{SANDBOX_MARKER_VOLUME}"]


@pytest.mark.asyncio
async def test_unattested_daemon_is_recorded_as_a_failed_run(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through the runner: an answering, unattested daemon lands as FAILED."""
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(requests, marker={"Labels": {SANDBOX_TOKEN_LABEL: "a-different-stack"}})
    )
    monkeypatch.setattr(
        sandbox_image_pruning,
        "get_settings",
        lambda: SimpleNamespace(
            container_docker_host="tcp://dind:2375",
            container_sandbox_token=TOKEN,
            maintenance_sandbox_prune_build_cache=True,
        ),
    )
    real_prune = sandbox_image_pruning.prune_sandbox

    async def prune_over_mock(**kwargs: Any):
        return await real_prune(**kwargs, transport=transport)

    monkeypatch.setattr(sandbox_image_pruning, "prune_sandbox", prune_over_mock)
    registry = {
        "sandbox_image_pruning": JobSpec(
            name="sandbox_image_pruning",
            interval_seconds=300,
            handler=sandbox_image_pruning.run,
            lease_seconds=60,
        )
    }

    tick = await run_due_jobs(db_session, now=NOW, registry=registry)

    assert [(item.name, item.status) for item in tick.ran] == [
        ("sandbox_image_pruning", MaintenanceJobStatus.FAILED)
    ]
    row = await db_session.get(MaintenanceJob, "sandbox_image_pruning")
    assert row is not None
    assert "token mismatch" in (row.last_error or "")
    assert _paths(requests) == [f"/volumes/{SANDBOX_MARKER_VOLUME}"]


@pytest.mark.asyncio
async def test_unreachable_daemon_fails_the_job_run() -> None:
    """No answer at all is a connection error, and it fails the run the same way."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(httpx.ConnectError):
        await prune_sandbox(
            base_url=BASE_URL,
            token=TOKEN,
            prune_build_cache=True,
            transport=httpx.MockTransport(refuse),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label",
    [
        TOKEN,
        # dind-init stamps a quoted HEGEMONY_SANDBOX_TOKEN verbatim, so the
        # label can carry whitespace the stripped setting does not. The worker
        # attests that daemon; the job must agree rather than fail every run.
        f"{TOKEN} ",
        f"\t{TOKEN}\n",
    ],
)
async def test_attested_daemon_prunes_dangling_images_and_build_cache(label: str) -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(
            requests,
            marker={"Labels": {SANDBOX_TOKEN_LABEL: label}},
            images={
                "ImagesDeleted": [{"Deleted": "sha256:aaa"}, {"Deleted": "sha256:bbb"}],
                "SpaceReclaimed": 1_500,
            },
            build={"CachesDeleted": ["cache-1"], "SpaceReclaimed": 500},
        )
    )

    result = await prune_sandbox(
        base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
    )

    assert _paths(requests) == [
        f"/volumes/{SANDBOX_MARKER_VOLUME}",
        "/images/prune",
        "/build/prune",
    ]
    # Tagged images must stay: the filter is what keeps a flow from losing the
    # image it is about to run.
    image_prune = requests[1]
    assert json.loads(image_prune.url.params["filters"]) == {"dangling": ["true"]}

    assert result.affected == 3
    assert result.scanned == 3
    assert result.notes == {
        "images_deleted": 2,
        "image_bytes_reclaimed": 1_500,
        "build_cache_deleted": 1,
        "build_cache_bytes_reclaimed": 500,
        "bytes_reclaimed": 2_000,
    }


@pytest.mark.asyncio
async def test_build_cache_is_left_alone_when_disabled() -> None:
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(
            requests,
            marker={"Labels": {SANDBOX_TOKEN_LABEL: TOKEN}},
            images={"ImagesDeleted": [{"Deleted": "sha256:aaa"}], "SpaceReclaimed": 10},
        )
    )

    result = await prune_sandbox(
        base_url=BASE_URL, token=TOKEN, prune_build_cache=False, transport=transport
    )

    assert "/build/prune" not in _paths(requests)
    assert result.notes["build_cache_deleted"] == 0
    assert result.notes["bytes_reclaimed"] == 10


@pytest.mark.asyncio
async def test_empty_prune_response_reports_nothing_reclaimed() -> None:
    """A daemon with nothing to reclaim answers with an empty body."""
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(requests, marker={"Labels": {SANDBOX_TOKEN_LABEL: TOKEN}})
    )

    result = await prune_sandbox(
        base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
    )

    assert result.affected == 0
    assert result.notes["bytes_reclaimed"] == 0


@pytest.mark.asyncio
async def test_daemon_error_surfaces_so_the_job_run_is_marked_failed() -> None:
    """A refused prune must not read as a successful sweep in job health."""
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(
        _daemon(
            requests,
            marker={"Labels": {SANDBOX_TOKEN_LABEL: TOKEN}},
            prune_status=500,
        )
    )

    with pytest.raises(httpx.HTTPStatusError):
        await prune_sandbox(
            base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
        )


@pytest.mark.asyncio
async def test_unreadable_marker_fails_rather_than_reporting_a_skip() -> None:
    """A daemon that errors has not told us it is unattested.

    Mapping a 500 onto "not our sandbox" would record the job run as SUCCESS,
    so a sandbox that never gets pruned would look healthy indefinitely.
    """
    requests: list[httpx.Request] = []
    transport = httpx.MockTransport(_daemon(requests, marker=None, marker_status=500))

    with pytest.raises(httpx.HTTPStatusError):
        await prune_sandbox(
            base_url=BASE_URL, token=TOKEN, prune_build_cache=True, transport=transport
        )

    assert _paths(requests) == [f"/volumes/{SANDBOX_MARKER_VOLUME}"]
