# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the shell.execute handler (exercised through the installed wheel)."""

from hegemony_step_sdk import ShellResult
from hegemony_steps_shell.execute import ShellExecuteHandler
from tests.conftest import make_handler_context
from tests.handler_fakes import FakeHandlerServices

DEVICE = {
    "id": "srv-1",
    "name": "web-1",
    "mgmt_host": "192.0.2.10",
    "access_config": {"ssh": {"username_ref": "deploy", "password_ref": "deploy-pass"}},
}


class _FakeShellTransport:
    """ShellTransport stand-in returning queued results per run() call."""

    def __init__(self, results: list[ShellResult]) -> None:
        self._results = list(results)
        self.commands: list[str] = []
        self.closed = False

    async def run(self, command: str, *, timeout: float | None = None) -> ShellResult:
        self.commands.append(command)
        result = self._results.pop(0)
        return ShellResult(
            command=command,
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    async def close(self) -> None:
        self.closed = True


def _make_ctx(config, transport, devices=None):
    services = FakeHandlerServices()

    async def open_shell(device, *, connect_timeout=None):
        return transport

    services.open_shell = open_shell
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
        services=services,
    )


def _ok(stdout: str = "") -> ShellResult:
    return ShellResult(command="", exit_code=0, stdout=stdout, stderr="")


def _fail(code: int, stderr: str = "") -> ShellResult:
    return ShellResult(command="", exit_code=code, stdout="", stderr=stderr)


async def test_shell_execute_runs_commands_and_chains_stdout():
    transport = _FakeShellTransport([_ok("linux host\n"), _ok("42% used\n")])
    handler = ShellExecuteHandler()

    result = await handler.execute(_make_ctx({"commands": ["uname -a", "df -h /var"]}, transport))

    assert result.success is True
    assert transport.commands == ["uname -a", "df -h /var"]
    assert transport.closed is True
    assert [e["name"] for e in result.evidence] == ["uname -a", "df -h /var"]
    assert "linux host" in result.output["stdout"]
    assert result.metrics["total_executions"] == 2


async def test_shell_execute_fail_fast_stops_after_nonzero_exit():
    transport = _FakeShellTransport([_fail(2, "boom"), _ok()])
    handler = ShellExecuteHandler()

    result = await handler.execute(
        _make_ctx({"commands": ["false", "echo never"], "fail_fast": True}, transport)
    )

    assert result.success is False
    assert transport.commands == ["false"]
    assert "exit 2" in (result.error or "")
    assert result.evidence[0]["content_json"]["exit_code"] == 2
    assert transport.closed is True


async def test_shell_execute_continues_without_fail_fast():
    transport = _FakeShellTransport([_fail(1), _ok("done\n")])
    handler = ShellExecuteHandler()

    result = await handler.execute(
        _make_ctx({"commands": ["false", "echo done"], "fail_fast": False}, transport)
    )

    assert result.success is False
    assert transport.commands == ["false", "echo done"]
    assert result.metrics["total_executions"] == 2


async def test_shell_execute_wraps_interpreter_and_env():
    transport = _FakeShellTransport([_ok()])
    handler = ShellExecuteHandler()

    result = await handler.execute(
        _make_ctx(
            {"commands": ["echo $APP"], "shell": "bash", "env": {"APP": "prod"}},
            transport,
        )
    )

    assert result.success is True
    assert transport.commands == ["env APP=prod bash -c 'echo $APP'"]
    # Evidence records the original command, not the wrapped one
    assert result.evidence[0]["content_json"]["command"] == "echo $APP"


async def test_shell_execute_reports_connect_failures_per_device():
    services = FakeHandlerServices()

    async def open_shell(device, *, connect_timeout=None):
        raise OSError("connection refused")

    services.open_shell = open_shell
    ctx = make_handler_context(
        run_id="r",
        flow_id="f",
        step_run_id="sr",
        step_id="s",
        phase="EXECUTE",
        kind="ACTION",
        config={"commands": ["true"]},
        target_roles=["primary"],
        target_devices_by_role={"primary": [DEVICE]},
        services=services,
    )
    result = await ShellExecuteHandler().execute(ctx)

    assert result.success is False
    assert "connection refused" in (result.error or "")
    assert result.evidence[0]["name"] == "Error (web-1)"
