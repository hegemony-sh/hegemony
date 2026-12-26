# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fixtures shared by the worker test package."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def _nothing_cancelled_outside_a_workflow(monkeypatch):
    """Let engine code run outside Temporal: there, nobody has cancelled the run.

    Inside a real workflow the question still goes to Temporal.
    """
    from temporalio import workflow

    ask_temporal = workflow.cancellation_reason
    monkeypatch.setattr(
        workflow, "cancellation_reason", lambda: ask_temporal() if workflow.in_workflow() else None
    )


@pytest.fixture(autouse=True)
def _disable_engine_api_pull(monkeypatch):
    """Force container.run pulls onto the mocked-CLI path in unit tests.

    The handler's Engine-API streaming pull (``stream_pull``) would otherwise
    dial the real docker socket on developer machines — and behave differently
    on socketless CI. Every ``execute()`` test in this package silently relies
    on this stub: with it in place the handler emits one ``pull_fallback``
    event and runs the ``docker pull`` CLI path its tests already mock.
    """
    from hegemony_steps_container import pull_progress, run as container_run

    monkeypatch.setattr(
        container_run,
        "stream_pull",
        AsyncMock(side_effect=pull_progress.EnginePullUnsupported("disabled in tests")),
    )


@pytest.fixture
def sandbox_docker_host() -> str:
    """The sandbox daemon endpoint tests configure ``container_docker_host`` to.

    One source for every test that patches the setting and then asserts the
    value reached a subprocess: the point of those tests is that *whatever* is
    configured propagates unchanged, so the endpoint literal belongs in one
    place rather than repeated on both sides of each assertion, where a typo
    would read as a passing round trip.
    """
    return "tcp://dind:2375"


@pytest.fixture(autouse=True)
def _no_platform_settings_startup_retries(monkeypatch):
    """Give up at once when a test's worker cannot reach the API at startup.

    In production the worker retries for about a minute; a test that starts
    the worker with no API would otherwise wait that long.
    """
    import apps.worker.platform_settings as platform_settings

    monkeypatch.setattr(platform_settings, "STARTUP_RETRY_DELAYS", ())


@pytest.fixture(autouse=True)
def _sandbox_not_attested() -> Iterator[None]:
    """Start and end every test with no sandbox attested in this process.

    The attestation is process-wide state that only a successful marker check
    writes, so a test that attests a fake sandbox must not leave the next
    test (in the same xdist worker) with container steps already enabled, or
    with a failure it recorded quoted in the next test's refusal.
    """
    from apps.worker.egress_enforcement import SANDBOX_ATTESTATION

    SANDBOX_ATTESTATION.endpoint = SANDBOX_ATTESTATION.last_error = ""
    yield
    SANDBOX_ATTESTATION.endpoint = SANDBOX_ATTESTATION.last_error = ""


@pytest.fixture
def mark_sandbox_attested(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Mark an endpoint attested, as a successful startup attestation would.

    ``WorkerHandlerServices.container_runtime()`` refuses every container step
    until the process has attested the configured daemon, so a test that
    legitimately builds a runtime says which endpoint it treats as attested,
    instead of the refusal being switched off wholesale.
    """
    from apps.worker.egress_enforcement import SANDBOX_ATTESTATION

    def mark(docker_host: str) -> None:
        monkeypatch.setattr(SANDBOX_ATTESTATION, "endpoint", docker_host)

    return mark


@pytest.fixture
def sandbox_attested(sandbox_docker_host: str, mark_sandbox_attested: Callable[[str], None]) -> str:
    """:func:`sandbox_docker_host`, marked attested; returns the endpoint."""
    mark_sandbox_attested(sandbox_docker_host)
    return sandbox_docker_host


class FakeHostKeyApi:
    """The internal API's SSH host-key routes in memory (``apps.api.services.ssh_host_keys``).

    ``keys`` maps ``(host, port)`` to the OpenSSH lines the organization
    trusts; ``exempt`` holds the hosts whose key may change; ``calls``
    records every operation the worker made, in order.
    """

    def __init__(self) -> None:
        self.mode = "accept_new"
        self.keys: dict[tuple[str, int], list[str]] = {}
        self.exempt: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, dict]] = []
        #: The step run each call was made for.
        self.bound: list = []

    @staticmethod
    def fingerprint(line: str) -> str:
        import asyncssh

        return asyncssh.import_public_key(line).get_fingerprint("sha256")

    def _entry(self, line: str) -> dict:
        return {
            "key_type": line.split()[0],
            "public_key": line,
            "fingerprint": self.fingerprint(line),
        }

    async def __call__(self, operation: str, _bound, body: dict) -> dict:
        from apps.worker.host_key_trust import HostKeyNotTrustedError

        self.calls.append((operation, dict(body)))
        self.bound.append(_bound)
        target = (body["host"].lower(), body["port"])
        stored = self.keys.setdefault(target, [])
        exempt = self.mode != "off" and target in self.exempt
        if operation == "trust":
            keys = [] if self.mode == "off" else stored
            return {
                "mode": self.mode,
                "host": target[0],
                "port": target[1],
                "keys": [self._entry(line) for line in keys],
                "exempt": exempt,
            }
        if operation == "learn":
            line = body["public_key"]
            if line in stored:
                return {"status": "known", "fingerprint": self.fingerprint(line)}
            if stored and exempt:
                replaced = [self.fingerprint(old) for old in stored]
                stored[:] = [line]
                return {
                    "status": "changed",
                    "fingerprint": self.fingerprint(line),
                    "replaced": replaced,
                }
            if stored:
                raise HostKeyNotTrustedError(f"{target[0]}:{target[1]} trusts another key")
            stored.append(line)
            return {"status": "learned", "fingerprint": self.fingerprint(line)}
        if operation == "mismatch":
            return {"detail": f"The SSH host key of {target[0]}:{target[1]} does not match"}
        raise AssertionError(f"unexpected operation {operation}")

    def operations(self) -> list[str]:
        return [operation for operation, _body in self.calls]


@pytest.fixture
def ssh_algorithm_record() -> Iterator[None]:
    """A running step's record of what its SSH hops agree on.

    Read it with ``apps.worker.ssh_algorithms.current_step_ssh_connections()``.
    """
    from apps.worker import ssh_algorithms

    token = ssh_algorithms.begin_step_ssh_recording()
    try:
        yield
    finally:
        ssh_algorithms.reset_step_ssh_recording(token)


@pytest.fixture
def host_key_api(monkeypatch) -> Iterator[FakeHostKeyApi]:
    """A running step whose SSH host-key checks answer from :class:`FakeHostKeyApi`."""
    from apps.worker import host_key_trust
    from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

    api = FakeHostKeyApi()
    monkeypatch.setattr(host_key_trust, "_call", api)
    token = bind_step_run(
        StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1, step_id="collect")
    )
    try:
        yield api
    finally:
        reset_step_run(token)
