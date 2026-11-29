# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A container step's access: every enabled extension that grants it answers one request.

The worker asks ``POST /internal/runs/{run_id}/step-access`` before a container
step runs. Every enabled extension that declares ``step_access`` answers in id
order; one that fails is reported and the others still grant. When the step
ends the worker hands each grant's handle back, and its extension revokes it,
even when it was disabled in the meantime. (The registry extension's own
grant is tested in ``test_registry_access.py``.)
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import PlatformExtension, Run
from packages.core import get_settings
from packages.core.enums import RunStatus
from packages.core.extensions import (
    Extension,
    ExtensionContext,
    ExtensionRegistry,
    ImageBuildAccess,
    ImageCacheAccess,
    RegistryLogin,
    StepAccess,
    StepAccessRefused,
    StepAccessRequest,
    registry as registry_module,
    reset_extensions_for_tests,
)
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_disabled", False)
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


@dataclass
class _EntryPoint:
    name: str
    extension: Extension
    dist: Any = None

    def load(self):
        def register(registry: ExtensionRegistry) -> None:
            registry.register_extension(self.extension)

        return register


@pytest.fixture
def install(monkeypatch) -> Iterator[Any]:
    points: list[Any] = []
    monkeypatch.setattr(registry_module, "_entry_points", lambda: points)
    reset_extensions_for_tests()

    def _install(*extensions: Extension) -> None:
        points.extend(_EntryPoint(extension.id, extension) for extension in extensions)
        reset_extensions_for_tests()

    yield _install
    reset_extensions_for_tests()


class Provider:
    """A fake extension's step-access hooks; records what they were asked."""

    def __init__(self, answer: Any = None, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.requests: list[StepAccessRequest] = []
        self.revoked: list[tuple[str, str]] = []

    async def grant(
        self, context: ExtensionContext, db: AsyncSession, request: StepAccessRequest
    ) -> Any:
        assert isinstance(db, AsyncSession)
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.answer

    async def revoke(
        self, context: ExtensionContext, db: AsyncSession, run_id: str, handle: str
    ) -> None:
        self.revoked.append((run_id, handle))


def _extension(extension_id: str, provider: Provider) -> Extension:
    return Extension(
        id=extension_id,
        name=extension_id.title(),
        description="",
        step_access=provider.grant,
        revoke_step_access=provider.revoke,
    )


async def _enable(db, *extension_ids: str) -> None:
    for extension_id in extension_ids:
        db.add(PlatformExtension(id=extension_id, enabled=True))
    await db.commit()


async def _run(db, org_id: UUID, status: RunStatus = RunStatus.RUNNING) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="nightly",
        flow_version=1,
        flow_name="Images",
        workflow_id=f"run-{run_id}",
        status=status,
    )
    db.add(run)
    await db.commit()
    return run


async def _ask(api_client, run_id, **body: Any):
    return await api_client.post(
        f"/internal/runs/{run_id}/step-access",
        json={"step_id": "lab", "ttl_seconds": 30, **body},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )


CACHE = ImageCacheAccess(
    registry="mirror.example",
    api_url="http://mirror:5000/",
    namespace="acme",
    read_namespaces=("shared",),
)


@pytest.mark.asyncio
async def test_enabled_extensions_grant_in_id_order(install, api_client, db_session, default_org):
    mirror = Provider(
        StepAccess(
            handle="m-1",
            logins=(RegistryLogin("mirror.example", "step", "s3cret"),),
            image_cache=CACHE,
            image_build=ImageBuildAccess("mirror.example", "acme/builds", push=False),
        )
    )
    logins = Provider(StepAccess(handle="l-1", logins=(RegistryLogin("ghcr.io", "bot", "t0ken"),)))
    quiet = Provider(None)
    install(_extension("mirror", mirror), _extension("logins", logins), _extension("quiet", quiet))
    await _enable(db_session, "mirror", "logins", "quiet")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id, builds_images=True)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["problems"] == []
    assert body["grants"] == [
        {
            "provider": "logins",
            "handle": "l-1",
            "logins": [{"registry": "ghcr.io", "username": "bot", "password": "t0ken"}],
            "image_cache": None,
            "image_build": None,
        },
        {
            "provider": "mirror",
            "handle": "m-1",
            "logins": [{"registry": "mirror.example", "username": "step", "password": "s3cret"}],
            "image_cache": {
                "registry": "mirror.example",
                "api_url": "http://mirror:5000/",
                "namespace": "acme",
                "read_namespaces": ["shared"],
            },
            "image_build": {
                "registry": "mirror.example",
                "namespace": "acme/builds",
                "push": False,
            },
        },
    ]
    # A hook answering None grants nothing and is not a problem.
    [request] = quiet.requests
    assert request == StepAccessRequest(
        run_id=str(run.id),
        step_id="lab",
        org_id=str(default_org.id),
        org_slug=default_org.slug,
        # What the worker asked, clamped to the platform's bounds.
        ttl_seconds=60,
        builds_images=True,
    )


@pytest.mark.asyncio
async def test_a_disabled_extension_is_not_asked(install, api_client, db_session, default_org):
    provider = Provider(StepAccess(handle="h"))
    install(_extension("mirror", provider))
    run = await _run(db_session, default_org.id)
    answer = await _ask(api_client, run.id)
    assert answer.json() == {"grants": [], "problems": []}
    assert provider.requests == []


@pytest.mark.parametrize(
    ("provider", "message"),
    [
        (
            Provider(error=RuntimeError("the password is hunter2")),
            "The Broken extension could not grant access (RuntimeError)",
        ),
        (
            Provider(error=StepAccessRefused("the mirror is read-only today")),
            "The Broken extension could not grant access (the mirror is read-only today)",
        ),
        # A hook's own timeout is not the platform's: named by its type only.
        (
            Provider(error=TimeoutError("the password is hunter2")),
            "The Broken extension could not grant access (TimeoutError)",
        ),
        (Provider({"handle": "h"}), "it answered dict, not a StepAccess"),
        (Provider(StepAccess(handle="a/b")), "its handle is not 1 to 200 characters"),
        (
            Provider(StepAccess(handle="h", logins=(RegistryLogin("ghcr.io", "bot", ""),))),
            "a login without a registry, user name or password",
        ),
        (
            Provider(StepAccess(handle="h", image_build=ImageBuildAccess("r.example", "acme"))),
            "an image build target for a step that builds no image",
        ),
        (
            # A text is not a list of namespaces, though each letter is text.
            Provider(
                StepAccess(
                    handle="h",
                    image_cache=ImageCacheAccess(
                        "mirror.example",
                        "http://mirror:5000",
                        "acme",
                        read_namespaces="shared",
                    ),
                )
            ),
            "its image cache lacks a registry, an API URL or a namespace",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_failing_provider_is_reported_and_the_others_still_grant(
    install, api_client, db_session, default_org, provider, message
):
    good = Provider(StepAccess(handle="g", logins=(RegistryLogin("ghcr.io", "bot", "t0ken"),)))
    install(_extension("broken", provider), _extension("good", good))
    await _enable(db_session, "broken", "good")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id)
    assert answer.status_code == 200
    body = answer.json()
    [problem] = body["problems"]
    assert problem["provider"] == "broken"
    assert message in problem["message"]
    # What a hook was given stays out of the step's log.
    assert "hunter2" not in problem["message"]
    assert [grant["provider"] for grant in body["grants"]] == ["good"]


class _Clock:
    """A monotonic clock that moves only when a hook says it spent time."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


async def _no_lock(_db, _run_id) -> None:
    """Stands in for the run lock where a test is not about it."""


class _Slow(Provider):
    """A hook that writes, then waits longer than the platform gives it.

    With a ``clock``, it moves the clock by ``spends`` seconds before it
    writes: the time it used up, whatever the runner takes around it. A busy
    runner can take longer to flush the write than the hook's whole budget,
    and a hook cancelled before it moved the clock would leave its time
    unspent for the providers after it.
    """

    def __init__(self, row_id: str, clock: _Clock | None = None, spends: float = 0.0) -> None:
        super().__init__()
        self.row_id = row_id
        self.clock = clock
        self.spends = spends

    async def grant(self, context, db, request):
        self.requests.append(request)
        if self.clock is not None:
            self.clock.now += self.spends
        db.add(PlatformExtension(id=self.row_id, enabled=False))
        await db.flush()
        await asyncio.sleep(5)
        return StepAccess(handle="never")


@pytest.mark.asyncio
async def test_a_slow_provider_is_cut_off_and_the_rest_still_grant(
    install, api_client, db_session, default_org, monkeypatch
):
    from apps.api.services import step_access as service

    monkeypatch.setattr(service, "PROVIDER_TIMEOUT_SECONDS", 0.2)
    good = Provider(StepAccess(handle="g", logins=(RegistryLogin("ghcr.io", "bot", "t0ken"),)))
    install(_extension("a-slow", _Slow("ghost")), _extension("b-good", good))
    await _enable(db_session, "a-slow", "b-good")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert [grant["provider"] for grant in body["grants"]] == ["b-good"]
    assert body["problems"] == [
        {
            "provider": "a-slow",
            "message": "The A-Slow extension could not grant access "
            "(it did not answer within 0.2 seconds)",
        }
    ]
    # What the slow hook wrote was rolled back with its lock.
    assert await db_session.get(PlatformExtension, "ghost") is None


@pytest.mark.asyncio
async def test_providers_the_time_no_longer_covers_are_not_asked(
    install, api_client, db_session, default_org, monkeypatch
):
    from apps.api.services import step_access as service

    monkeypatch.setattr(service, "PROVIDER_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(service, "TOTAL_TIMEOUT_SECONDS", 0.3)
    # The budgets are counted on the service's clock, which only the slow
    # hooks move, by what each was given: what is left for the next one does
    # not depend on how long a busy runner takes to roll the first one back.
    clock = _Clock()
    monkeypatch.setattr(service, "time", clock)
    # Each hook's budget is real time too, and taking the run's lock comes out
    # of it. On a busy runner the lock alone can outlast the 0.1 seconds left
    # for the second hook, which is then cut off before it spends its time,
    # and the third is asked. The lock is not what this test is about.
    monkeypatch.setattr(service, "_lock_live_run", _no_lock)
    late = Provider(StepAccess(handle="l"))
    install(
        _extension("a-slow", _Slow("ghost-a", clock, spends=0.2)),
        _extension("b-slow", _Slow("ghost-b", clock, spends=0.1)),
        _extension("c-late", late),
    )
    await _enable(db_session, "a-slow", "b-slow", "c-late")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["grants"] == []
    problems = {problem["provider"]: problem["message"] for problem in body["problems"]}
    assert "did not answer within 0.2 seconds" in problems["a-slow"]
    # The second gets only what is left of the total.
    assert "did not answer within 0.1 seconds" in problems["b-slow"]
    assert problems["c-late"] == (
        "The C-Late extension was not asked: the providers before it used up the time"
    )
    assert late.requests == []


@pytest.mark.asyncio
async def test_hooks_run_scoped_to_the_runs_organization(
    install, api_client, db_session, default_org
):
    from apps.api.tenancy import UNSCOPED, current_org_id

    seen: list[Any] = []

    class Scoped(Provider):
        async def grant(self, context, db, request):
            seen.append(current_org_id.get())
            return StepAccess(handle="h-1")

        async def revoke(self, context, db, run_id, handle):
            seen.append(current_org_id.get())

    install(_extension("mirror", Scoped()))
    await _enable(db_session, "mirror")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id)
    assert answer.status_code == 200, answer.text
    revoked = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/mirror",
        params={"handle": "h-1"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert revoked.status_code == 204
    assert seen == [default_org.id, default_org.id]
    assert current_org_id.get() is UNSCOPED


@pytest.mark.asyncio
async def test_a_run_that_ends_while_providers_grant_is_refused_to_the_rest(
    install, api_client, db_session, default_org
):
    """Each provider is asked with the run locked and checked, not only the first."""
    from sqlalchemy import update

    later = Provider(StepAccess(handle="l-1"))

    class Ending(Provider):
        async def grant(self, context, db, request):
            # The run ends once this provider's work is committed.
            await db.execute(
                update(Run).where(Run.id == UUID(request.run_id)).values(status=RunStatus.CANCELLED)
            )
            return StepAccess(handle="e-1")

    install(_extension("a-ending", Ending()), _extension("b-later", later))
    await _enable(db_session, "a-ending", "b-later")
    run = await _run(db_session, default_org.id)

    answer = await _ask(api_client, run.id)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert [grant["provider"] for grant in body["grants"]] == ["a-ending"]
    assert body["problems"] == [
        {
            "provider": "b-later",
            "message": "The B-Later extension could not grant access (the run has ended)",
        }
    ]
    assert later.requests == []


@pytest.mark.asyncio
async def test_a_grant_is_revoked_by_its_extension_even_once_disabled(
    install, api_client, db_session, default_org
):
    provider = Provider(StepAccess(handle="h-1"))
    install(_extension("mirror", provider))
    run = await _run(db_session, default_org.id)

    revoked = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/mirror",
        params={"handle": "h-1"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert revoked.status_code == 204
    assert provider.revoked == [(str(run.id), "h-1")]

    unknown = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/nobody",
        params={"handle": "h-1"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert unknown.status_code == 404

    anonymous = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/mirror", params={"handle": "h-1"}
    )
    assert anonymous.status_code == 401


@pytest.mark.asyncio
async def test_a_registry_handle_that_is_not_a_token_id_is_refused(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    answer = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/registry",
        params={"handle": "not-a-uuid"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert answer.status_code == 422
