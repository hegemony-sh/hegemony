# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker plumbing for the container.run Docker-in-Docker daemon selector.

Three invariants are pinned here:

- ``WorkerHandlerServices.container_runtime()`` copies the
  ``container_docker_host`` setting into ``ContainerRuntime.docker_host`` so the
  handler learns which daemon to target.
- It refuses an empty setting, naming ``HEGEMONY_CONTAINER_DOCKER_HOST``:
  container steps must only ever run on the sandbox. The container plugin
  refuses an empty ``docker_host`` too, but the platform does not rely on it.
- It refuses an endpoint this process has not attested as the sandbox: after
  a degraded start the endpoint may answer before the worker has checked its
  marker, and an answer alone proves nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest


def _fake_settings(**overrides):
    base = dict(
        docker_bin="docker",
        shared_workspaces_enabled=False,
        shared_workspace_root="/data/shared",
        shared_workspace_volume="",
        container_docker_host="",
        run_artifact_max_file_size_bytes=52_428_800,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_container_runtime_propagates_docker_host(
    monkeypatch: pytest.MonkeyPatch, sandbox_attested: str
) -> None:
    from apps.worker.step_handlers.services import WorkerHandlerServices

    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=sandbox_attested),
    )

    runtime = WorkerHandlerServices().container_runtime()

    assert runtime.docker_host == sandbox_attested
    assert runtime.docker_bin == "docker"


@pytest.mark.parametrize("empty", ["", "   "])
def test_container_runtime_refuses_an_empty_docker_host(
    monkeypatch: pytest.MonkeyPatch, empty: str
) -> None:
    """No runtime at all rather than one that would reach the host daemon.

    Worker startup already refuses this configuration; this is the per-step
    guard for a path that bypasses it.
    """
    from apps.worker.step_handlers.services import WorkerHandlerServices

    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=empty),
    )

    with pytest.raises(RuntimeError, match="HEGEMONY_CONTAINER_DOCKER_HOST is empty"):
        WorkerHandlerServices().container_runtime()


def test_container_runtime_refuses_an_unattested_sandbox(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """A configured endpoint is not enough: this process must have attested it.

    After a degraded start the worker attests the sandbox in the background;
    a container step dispatched before that must not run on whatever happens
    to answer at the endpoint.
    """
    from apps.worker.step_handlers.services import WorkerHandlerServices

    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=sandbox_docker_host),
    )

    with pytest.raises(RuntimeError, match="Docker-in-Docker sandbox at .* is not attested"):
        WorkerHandlerServices().container_runtime()


def test_container_runtime_refusal_says_why_the_sandbox_is_not_attested(
    monkeypatch: pytest.MonkeyPatch, sandbox_docker_host: str
) -> None:
    """The background attestation's last failure rides along with the refusal.

    A step that only says "not attested yet" leaves the run's reader with
    nothing to fix; the endpoint typo or DNS failure behind it is known.
    """
    from apps.worker.egress_enforcement import SANDBOX_ATTESTATION
    from apps.worker.step_handlers.services import WorkerHandlerServices

    monkeypatch.setattr(
        SANDBOX_ATTESTATION, "last_error", "lookup dind on 127.0.0.11:53: no such host"
    )
    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=sandbox_docker_host),
    )

    with pytest.raises(
        RuntimeError, match="not attested yet.*Last attempt: lookup dind on 127.0.0.11:53"
    ):
        WorkerHandlerServices().container_runtime()


def test_container_runtime_refuses_an_endpoint_other_than_the_attested_one(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_docker_host: str,
    mark_sandbox_attested: Callable[[str], None],
) -> None:
    """The attestation belongs to the endpoint that passed it, not to the process."""
    from apps.worker.step_handlers.services import WorkerHandlerServices

    mark_sandbox_attested("tcp://another-sandbox:2375")
    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=sandbox_docker_host),
    )

    with pytest.raises(RuntimeError, match="not attested"):
        WorkerHandlerServices().container_runtime()


def test_container_runtime_reads_step_policy_network(
    monkeypatch: pytest.MonkeyPatch, sandbox_attested: str
) -> None:
    """The dispatch-prepared egress network reaches the handler via the runtime."""
    from apps.worker.egress_enforcement import (
        reset_step_docker_network,
        set_step_docker_network,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices

    monkeypatch.setattr(
        "packages.core.settings.get_settings",
        lambda: _fake_settings(container_docker_host=sandbox_attested),
    )

    token = set_step_docker_network("hegemony-egress-0123456789abcdef")
    try:
        runtime = WorkerHandlerServices().container_runtime()
    finally:
        reset_step_docker_network(token)

    assert runtime.docker_network == "hegemony-egress-0123456789abcdef"
    # The binding is step-scoped: outside it the runtime is policy-free again.
    assert WorkerHandlerServices().container_runtime().docker_network == ""
