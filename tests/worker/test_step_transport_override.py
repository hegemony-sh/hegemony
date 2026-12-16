# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's ``transport`` overrides the device's for that step's connections.

Order: the step's own ``transport``, then the device's
``access_config.ssh.transport``, then the platform default (netmiko).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from apps.api.schemas import FlowGraphNode
from apps.worker.step_handlers.services import WorkerHandlerServices, _select_transport_id
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run
from packages.core.enums import FlowGraphNodeType


def _device(transport: str | None = None) -> dict:
    ssh: dict = {"username_ref": "user-ref", "password_ref": "pass-ref"}
    if transport:
        ssh["transport"] = transport
    return {"id": "lab-1", "mgmt_host": "172.20.30.11", "access_config": {"ssh": ssh}}


@pytest.mark.parametrize(
    ("device_transport", "step_transport", "expected"),
    [
        (None, None, "netmiko"),
        ("scrapli", None, "scrapli"),
        (None, "asyncssh", "asyncssh"),
        ("scrapli", "asyncssh", "asyncssh"),
        ("scrapli", "", "scrapli"),
    ],
)
def test_select_transport_id_prefers_the_step(
    device_transport: str | None, step_transport: str | None, expected: str
) -> None:
    assert _select_transport_id(_device(device_transport), step_transport) == expected


class _FakeTransport:
    supports_host_key_verifier = True

    def __init__(self, spec, **kwargs) -> None:
        pass


@pytest.fixture
def requested(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Transport ids connect() asked the registry for."""
    asked: list[str] = []

    def _get(transport_id: str) -> type:
        asked.append(transport_id)
        return _FakeTransport

    monkeypatch.setattr("packages.core.transports.get_transport_class", _get)
    monkeypatch.setattr(
        "apps.worker.template_resolver.get_run_org_context", lambda: ("org", "slug", "")
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.resolve_template_ref_sync", lambda ref, **kwargs: "value"
    )
    return asked


def _connect_in_step(
    device: dict, step_transport: str | None, transport_id: str | None = None
) -> None:
    token = bind_step_run(
        StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1, transport=step_transport)
    )
    try:
        services = WorkerHandlerServices()
        if transport_id is None:
            services.connect(device)
        else:
            # open_napalm() names its transport through _connect().
            services._connect(device, transport_id=transport_id)
    finally:
        reset_step_run(token)


def test_connect_uses_the_bound_steps_transport(requested: list[str]) -> None:
    _connect_in_step(_device("scrapli"), "asyncssh")
    assert requested[0] == "asyncssh"


def test_connect_keeps_the_devices_transport_without_a_step_override(
    requested: list[str],
) -> None:
    _connect_in_step(_device("scrapli"), None)
    assert requested[0] == "scrapli"


def test_a_transport_the_caller_names_beats_the_step_override(requested: list[str]) -> None:
    """open_napalm() needs the napalm transport whatever the step asks for."""
    _connect_in_step(_device("scrapli"), "asyncssh", transport_id="napalm")
    assert requested[0] == "napalm"


def test_flow_graph_node_accepts_a_transport_id() -> None:
    node = FlowGraphNode(id="s1", type=FlowGraphNodeType.STEP, name="Show", transport="asyncssh")
    assert node.transport == "asyncssh"
    assert FlowGraphNode(id="s1", type=FlowGraphNodeType.STEP, name="Show").transport is None


@pytest.mark.parametrize("bad", ["", "has space", "{{ inputs.t }}", "x" * 65])
def test_flow_graph_node_rejects_a_malformed_transport(bad: str) -> None:
    with pytest.raises(ValidationError):
        FlowGraphNode(id="s1", type=FlowGraphNodeType.STEP, name="Show", transport=bad)
