# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the netcli.execute handler."""

import pytest

from hegemony_steps_netcli.execute import ExecuteCLIActionHandler
from hegemony_transport_netmiko import SSHResult
from tests.conftest import make_handler_context
from tests.handler_fakes import FakeHandlerServices

DEVICE = {
    "id": "device-1",
    "name": "router-1",
    "mgmt_host": "192.0.2.1",
    "access_config": {"ssh": {"username_ref": "admin", "password_ref": "admin-pass"}},
}


def _make_ctx(config, devices=None, services=None):
    return make_handler_context(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="EXECUTE",
        kind="ACTION",
        config=config,
        target_roles=["primary"],
        target_devices_by_role={"primary": devices if devices is not None else [DEVICE]},
        services=services or FakeHandlerServices(lambda device: _FakeTransport()),
    )


class _FakeTransport:
    """Transport stand-in returning canned results for execute_commands."""

    results: list[SSHResult] = []
    commands_seen: list[list[str]] = []

    def __init__(self, **kwargs):
        pass

    async def execute_commands(self, commands):
        type(self).commands_seen.append(list(commands))
        return type(self).results


@pytest.fixture
def fake_transport():
    _FakeTransport.results = []
    _FakeTransport.commands_seen = []
    return _FakeTransport


@pytest.mark.asyncio
async def test_execute_cli_fails_without_target_devices():
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(_make_ctx({"commands": ["show version"]}, devices=[]))

    assert result.success is False
    assert result.summary == "Missing target device"


@pytest.mark.asyncio
async def test_execute_cli_fails_without_commands():
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(_make_ctx({}))

    assert result.success is False
    assert result.summary == "Missing command configuration"


def test_is_config_command_set():
    handler = ExecuteCLIActionHandler()

    assert handler._is_config_command_set(["configure terminal", "hostname r1"]) is True
    assert handler._is_config_command_set(["conf t", "hostname r1"]) is True
    assert handler._is_config_command_set(["show version"]) is False
    assert handler._is_config_command_set([]) is False


@pytest.mark.asyncio
async def test_execute_cli_show_commands_create_per_command_artifacts(fake_transport):
    fake_transport.results = [
        SSHResult(command="show version", output="IOS XE 17.3.5", exit_code=0),
        SSHResult(command="show ip route", output="Gateway of last resort", exit_code=0),
    ]
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(_make_ctx({"commands": ["show version", "show ip route"]}))

    assert result.success is True
    assert result.metrics["command_count"] == 2
    assert [e["name"] for e in result.evidence] == ["show version", "show ip route"]
    assert "IOS XE 17.3.5" in result.output["stdout"]


@pytest.mark.asyncio
async def test_execute_cli_config_commands_create_consolidated_artifact(fake_transport):
    fake_transport.results = [
        SSHResult(command="configure terminal", output="", exit_code=0),
        SSHResult(command="hostname r1", output="r1(config)#", exit_code=0),
        SSHResult(command="end", output="", exit_code=0),
    ]
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(
        _make_ctx({"commands": ["configure terminal", "hostname r1", "end"]})
    )

    assert result.success is True
    assert len(result.evidence) == 1
    assert result.evidence[0]["name"] == "Configuration"
    # Mode wrapper commands are filtered out of the recorded command list
    assert result.evidence[0]["content_json"]["commands"] == ["hostname r1"]


@pytest.mark.asyncio
async def test_execute_cli_reports_failed_command(fake_transport):
    fake_transport.results = [
        SSHResult(
            command="show version",
            output="% Invalid input detected",
            exit_code=1,
            error="% Invalid input detected",
        ),
    ]
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(_make_ctx({"commands": ["show version"]}))

    assert result.success is False
    assert "% Invalid input detected" in result.summary
    assert "% Invalid input detected" in (result.error or "")
    assert result.evidence[0]["content_json"]["success"] is False
    assert result.evidence[0]["content_json"]["error"] == "% Invalid input detected"


@pytest.mark.asyncio
async def test_execute_cli_does_not_promote_raw_output_to_top_level_errors(fake_transport):
    fake_transport.results = [
        SSHResult(
            command="show running-config",
            output="username admin secret 9 $9$very-secret-hash",
            exit_code=1,
            error=None,
        ),
    ]
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(_make_ctx({"commands": ["show running-config"]}))

    assert result.success is False
    assert "very-secret-hash" not in result.summary
    assert "very-secret-hash" not in (result.error or "")
    assert "show running-config" not in result.summary
    assert "show running-config" not in (result.error or "")
    assert "exit code 1" in result.summary
    assert "exit code 1" in (result.error or "")
    assert result.evidence[0]["content_text"] == "username admin secret 9 $9$very-secret-hash"


@pytest.mark.asyncio
async def test_execute_cli_reports_device_without_mgmt_host(fake_transport):
    handler = ExecuteCLIActionHandler()

    result = await handler.execute(
        _make_ctx(
            {"commands": ["show version"]},
            devices=[{"id": "device-1", "name": "router-1"}],
        )
    )

    assert result.success is False
    assert "no mgmt_host configured" in (result.error or "")


@pytest.mark.asyncio
async def test_execute_cli_records_transport_errors_as_evidence():
    class _ExplodingTransport(_FakeTransport):
        async def execute_commands(self, commands):
            raise ConnectionError("connection refused")

    handler = ExecuteCLIActionHandler()

    result = await handler.execute(
        _make_ctx(
            {"commands": ["show version"]},
            services=FakeHandlerServices(lambda device: _ExplodingTransport()),
        )
    )

    assert result.success is False
    assert "connection refused" in (result.error or "")
    assert result.evidence[0]["name"] == "Error (router-1)"
