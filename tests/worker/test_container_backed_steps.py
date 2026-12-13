# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker treatment of container-backed handlers, and step-result redaction.

Tool handlers built on container.run's runner declare ``container_backed``; the
worker must prepare their container egress exactly as for container.run, and
never fall back to the worker-side gate that only governs the worker's own
dials. Independently, a step's summary, error and output are persisted
(Temporal history, the step run, later steps' templates), so they are redacted
like evidence.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.egress_enforcement import StepEgress
from apps.worker.flow_activities import StepInput, execute_step
from apps.worker.secret_registry import REDACTED, register_step_secrets
from packages.core.step_handlers import registry


def _step_input(handler_id: str) -> StepInput:
    return StepInput(
        run_id="run-123",
        flow_id="flow-123",
        step_run_id="step-run-456",
        step_id="step-001",
        name="Tool step",
        tags={},
        handler=handler_id,
        config={"egress_mode": "deny-all"},
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
        network_policy={"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}},
    )


class _Handler:
    raw_config_keys = frozenset()

    def __init__(self, result: Any) -> None:
        self.result = result

    async def execute(self, ctx):
        register_step_secrets("hunter2-secret")
        return self.result


async def _run(
    step_input: StepInput,
    handler: _Handler,
    prepare: AsyncMock,
    http_client: AsyncMock | None = None,
):
    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    if http_client is None:
        http_client = AsyncMock()
        http_client.post.return_value = MagicMock(status_code=201)
    with (
        patch("apps.worker.flow_activities._get_http_client", return_value=http_client),
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=(dict(step_input.config), {})),
        ),
        patch("apps.worker.flow_activities._prepare_container_egress", new=prepare),
        patch(
            "apps.worker.flow_activities._emit_step_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._emit_worker_egress_report",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.flow_activities._read_step_egress_baseline",
            new=AsyncMock(return_value={}),
        ),
        patch("apps.worker.flow_activities._save_egress_artifacts", new=AsyncMock()),
        patch("apps.worker.flow_activities._save_egress_policy_artifact", new=AsyncMock()),
        patch("apps.worker.flow_activities.activity", fake_activity),
        patch(
            "apps.worker.flow_activities.bind_log_context",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "apps.worker.flow_activities.tracer.start_as_current_span",
            return_value=contextlib.nullcontext(MagicMock()),
        ),
    ):
        return await execute_step(step_input)


def _ok_result(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "success": True,
        "summary": "ok",
        "error": None,
        "metrics": {},
        "evidence": [],
        "output": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_container_backed_tool_step_gets_container_egress(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler",
        lambda handler_id: handler_id == "tool.run",
    )
    prepare = AsyncMock(return_value=(StepEgress(network="none"), None, None))

    result = await _run(_step_input("tool.run"), _Handler(_ok_result()), prepare)

    assert result.success is True
    prepare.assert_awaited_once()
    assert prepare.await_args is not None
    network_policy, config = prepare.await_args.args[:2]
    assert network_policy == {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}}
    assert config == {"egress_mode": "deny-all"}


@pytest.mark.asyncio
async def test_worker_side_step_keeps_the_worker_gate(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: False
    )
    prepare = AsyncMock(return_value=(StepEgress(), None, None))

    result = await _run(_step_input("netcli.execute"), _Handler(_ok_result()), prepare)

    assert result.success is True
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_container_backed_egress_failure_fails_the_step(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: True
    )
    prepare = AsyncMock(return_value=(StepEgress(), None, "policy network unavailable"))
    handler = _Handler(_ok_result())
    execute = AsyncMock()
    handler.execute = execute  # type: ignore[method-assign]

    result = await _run(_step_input("tool.run"), handler, prepare)

    assert result.success is False
    assert result.error == "policy network unavailable"
    execute.assert_not_awaited()


class _BuildHandler(_Handler):
    """Records what the step dispatch bound for an image build."""

    async def execute(self, ctx):
        from apps.worker.step_handlers.docker_config import current_step_build_network

        self.network = current_step_build_network()
        return self.result


def _build_step_input(network_policy: dict[str, Any], config: dict[str, Any]) -> StepInput:
    step_input = _step_input("tool.build")
    step_input.network_policy = network_policy
    step_input.config = config
    return step_input


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_policy", "config", "network"),
    [
        ({"egress": {"mode": "open"}}, {}, "default"),
        (None, {}, "default"),
        ({"egress": {"mode": "open", "deny": ["169.254.169.254/32"]}}, {}, "none"),
        ({"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8"]}}, {}, "none"),
        ({"egress": {"mode": "open"}}, {"egress_mode": "deny-all"}, "none"),
    ],
)
async def test_an_image_build_gets_a_network_only_under_an_open_policy(
    monkeypatch, network_policy, config, network
):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: True
    )
    monkeypatch.setattr("apps.worker.flow_activities.builds_images", lambda handler_id: True)
    prepare_docker = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "apps.worker.step_handlers.docker_config.prepare_step_docker_config", prepare_docker
    )
    prepare = AsyncMock(return_value=(StepEgress(network="none"), None, None))
    handler = _BuildHandler(_ok_result())

    result = await _run(_build_step_input(network_policy, config), handler, prepare)

    assert result.success is True
    # No policy network is provisioned: BuildKit's RUN instructions never join one.
    prepare.assert_not_awaited()
    assert handler.network == network
    prepare_docker.assert_awaited_once()
    assert prepare_docker.await_args is not None
    assert prepare_docker.await_args.kwargs["build"] is True


@pytest.mark.asyncio
async def test_an_unresolvable_policy_fails_an_image_build(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: True
    )
    monkeypatch.setattr("apps.worker.flow_activities.builds_images", lambda handler_id: True)
    handler = _BuildHandler(_ok_result())
    execute = AsyncMock()
    handler.execute = execute  # type: ignore[method-assign]

    result = await _run(
        _build_step_input({"egress": {"mode": "sideways"}}, {}), handler, AsyncMock()
    )

    assert result.success is False
    assert result.error is not None and "unknown mode" in result.error
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_container_steps_do_not_ask_for_the_build_scope(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: True
    )
    monkeypatch.setattr("apps.worker.flow_activities.builds_images", lambda handler_id: False)
    prepare_docker = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "apps.worker.step_handlers.docker_config.prepare_step_docker_config", prepare_docker
    )
    prepare = AsyncMock(return_value=(StepEgress(network="none"), None, None))
    handler = _BuildHandler(_ok_result())

    result = await _run(_step_input("tool.run"), handler, prepare)

    assert result.success is True
    prepare.assert_awaited_once()
    assert prepare_docker.await_args is not None
    assert prepare_docker.await_args.kwargs["build"] is False
    # The binding stays at its fail-closed default for a step that builds nothing.
    assert handler.network == "none"


@pytest.mark.asyncio
async def test_step_summary_error_and_output_are_redacted(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: False
    )
    handler = _Handler(
        _ok_result(
            success=False,
            summary="login as admin with hunter2-secret",
            error="failed: hunter2-secret rejected",
            output={"stdout": "pw=hunter2-secret", "nested": [{"v": "x hunter2-secret"}], "n": 3},
            metrics={"last_prompt": "hunter2-secret#", "attempts": 2},
        )
    )

    result = await _run(_step_input("netcli.execute"), handler, AsyncMock())

    assert "hunter2-secret" not in str(result)
    assert result.summary == f"login as admin with {REDACTED}"
    assert result.error == f"failed: {REDACTED} rejected"
    assert result.output == {
        "stdout": f"pw={REDACTED}",
        "nested": [{"v": f"x {REDACTED}"}],
        "n": 3,
    }
    assert result.metrics == {"last_prompt": f"{REDACTED}#", "attempts": 2}


@pytest.mark.asyncio
async def test_redacted_result_fields_are_reported_without_values(monkeypatch, caplog):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: False
    )
    handler = _Handler(
        _ok_result(
            summary="done",
            output={"stdout": "pw=hunter2-secret", "nested": [{"v": "x hunter2-secret"}]},
        )
    )
    client = AsyncMock()
    client.post.return_value = MagicMock(status_code=201)

    with caplog.at_level("INFO", logger="apps.worker.flow_activities"):
        await _run(_step_input("netcli.execute"), handler, AsyncMock(), client)

    messages = [call.kwargs["json"]["message"] for call in client.post.await_args_list]
    note = f"replaced by {REDACTED} in its result: output.stdout, output.nested[0].v"
    assert any(note in message for message in messages)
    assert "fields=output.stdout, output.nested[0].v" in caplog.text
    assert "hunter2-secret" not in caplog.text
    assert not any("hunter2-secret" in message for message in messages)


@pytest.mark.asyncio
async def test_a_result_without_secrets_reports_nothing(monkeypatch):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: False
    )
    client = AsyncMock()
    client.post.return_value = MagicMock(status_code=201)

    await _run(
        _step_input("netcli.execute"),
        _Handler(_ok_result(output={"stdout": "fine"})),
        AsyncMock(),
        client,
    )

    client.post.assert_not_awaited()


class _RaisingHandler(_Handler):
    async def execute(self, ctx):
        register_step_secrets("hunter2-secret")
        raise ValueError("input_value='hunter2-secret' is not valid")


@pytest.mark.asyncio
async def test_handler_exception_error_is_redacted(monkeypatch, caplog):
    monkeypatch.setattr(
        "apps.worker.flow_activities.is_container_backed_handler", lambda handler_id: False
    )

    with caplog.at_level("ERROR", logger="apps.worker.flow_activities"):
        result = await _run(_step_input("netcli.execute"), _RaisingHandler(None), AsyncMock())

    assert result.success is False
    assert result.summary == "Handler exception: ValueError"
    assert result.error == f"input_value='{REDACTED}' is not valid"
    assert "hunter2-secret" not in caplog.text


class _ToolHandler:
    handler_id = "tool.run"
    container_backed = True


class _WorkerHandler:
    handler_id = "tool.inspect"


class _BuildingHandler:
    handler_id = "tool.build"
    container_backed = True
    builds_images = True


class _NotContainerBuildingHandler:
    handler_id = "tool.odd"
    builds_images = True


def test_registry_reads_container_backed_from_the_handler_class():
    assert registry._type_info_from_class(_ToolHandler).container_backed is True
    assert registry._type_info_from_class(_WorkerHandler).container_backed is False


def test_registry_reads_builds_images_from_the_handler_class(monkeypatch):
    registry.ensure_handlers_loaded()
    for cls in (_ToolHandler, _BuildingHandler, _NotContainerBuildingHandler):
        monkeypatch.setitem(
            registry._HANDLER_TYPES, cls.handler_id, registry._type_info_from_class(cls)
        )

    assert registry._type_info_from_class(_BuildingHandler).builds_images is True
    assert registry._type_info_from_class(_ToolHandler).builds_images is False
    assert registry.builds_images("tool.build") is True
    assert registry.builds_images("tool.run") is False
    # Only a container-backed handler builds on the sandbox.
    assert registry.builds_images("tool.odd") is False
    assert registry.builds_images("no.such_handler") is False
    assert registry.builds_images(None) is False


def test_the_container_wheel_declares_its_build_handler():
    """container.build, where the installed wheel ships it, builds; container.run does not."""
    if registry.get_handler_type("container.build") is None:
        pytest.skip("the installed hegemony-steps-container predates container.build")
    assert registry.is_container_backed_handler("container.build") is True
    assert registry.builds_images("container.build") is True
    assert registry.has_platform_api_access("container.build") is False
    assert registry.builds_images("container.run") is False
    assert registry.builds_images("tf.plan") is False


def test_is_container_backed_handler(monkeypatch):
    registry.ensure_handlers_loaded()
    monkeypatch.setitem(
        registry._HANDLER_TYPES, "tool.run", registry._type_info_from_class(_ToolHandler)
    )
    monkeypatch.setitem(
        registry._HANDLER_TYPES, "tool.inspect", registry._type_info_from_class(_WorkerHandler)
    )

    assert registry.is_container_backed_handler("container.run") is True
    assert registry.is_container_backed_handler("tool.run") is True
    assert registry.is_container_backed_handler("tool.inspect") is False
    assert registry.is_container_backed_handler("no.such_handler") is False
    assert registry.is_container_backed_handler(None) is False
    assert registry.is_container_backed_handler("") is False


# ── resolve_device_credentials ──────────────────────────────────────────────

_REFS = {
    "{{ secret('vault://orgs/default/secrets/lab/user') }}": "netops",
    "{{ secret('vault://orgs/default/secrets/lab/pass') }}": "p4ssw0rd-value",
    "{{ secret('vault://orgs/default/secrets/lab/enable') }}": "en4ble-value",
    "{{ secret('vault://orgs/default/secrets/lab/key') }}": "-----BEGIN KEY-----",
    "{{ secret('vault://orgs/default/secrets/lab/empty') }}": "",
    "{{ secret('vault://orgs/default/secrets/lab/short') }}": "q7Z",
}


def _device(**access: Any) -> dict[str, Any]:
    return {"id": "d1", "name": "r1", "mgmt_host": "10.0.0.1", "access_config": access}


@pytest.fixture
def _fake_refs(monkeypatch):
    async def fake_resolve(value: str, *, source: str = "", **kwargs: Any) -> str | None:
        return _REFS.get(value, value)

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fake_refs")
async def test_resolve_device_credentials_resolves_and_registers_secrets():
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        reset_step_secrets,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices

    device = _device(
        ssh={
            "username_ref": "{{ secret('vault://orgs/default/secrets/lab/user') }}",
            "password_ref": "{{ secret('vault://orgs/default/secrets/lab/pass') }}",
        },
        enable={"password_ref": "{{ secret('vault://orgs/default/secrets/lab/enable') }}"},
        jump_host={
            "host": "bastion",
            "port": 2222,
            "username": "jump",
            "private_key_ref": "{{ secret('vault://orgs/default/secrets/lab/key') }}",
        },
    )
    token = bind_step_secrets()
    try:
        creds = await WorkerHandlerServices().resolve_device_credentials(device)
        registered = set(current_step_secrets() or set())
    finally:
        reset_step_secrets(token)

    assert creds.username == "netops"
    assert creds.password == "p4ssw0rd-value"
    assert creds.enable_password == "en4ble-value"
    assert creds.private_key == ""
    assert creds.jump_host is not None
    assert (creds.jump_host.host, creds.jump_host.port) == ("bastion", 2222)
    assert creds.jump_host.username == "jump"
    assert creds.jump_host.private_key == "-----BEGIN KEY-----"
    # Every secret joins the redaction registry; the username does not.
    assert {"p4ssw0rd-value", "en4ble-value", "-----BEGIN KEY-----"} <= registered
    assert "netops" not in registered


@pytest.fixture
def _observed_refs(monkeypatch):
    """Resolve refs through the real Jinja helpers, so the observer runs."""
    from apps.worker.secret_registry import install_resolver_observer
    from packages.core.templates import create_jinja_env, set_secret_observer

    values = {
        "user": "netops",
        "jumpuser": "bastion-login",
        "pass": "p4ssw0rd-value",
        "key": "-----BEGIN KEY-----",
    }

    class _Resolver:
        variables: dict = {}

        def resolve_dynamic(self, backend_tag, path, key):
            return values[key]

    env = create_jinja_env(cast(Any, _Resolver()))

    async def fake_resolve(value: str, *, source: str = "", **kwargs: Any) -> str | None:
        return env.from_string(value).render()

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref", fake_resolve)
    install_resolver_observer()
    yield
    set_secret_observer(None)
    install_resolver_observer()


@pytest.mark.asyncio
@pytest.mark.usefixtures("_observed_refs")
async def test_resolve_device_credentials_keeps_secret_stored_usernames_unregistered():
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        reset_step_secrets,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices

    device = _device(
        ssh={
            "username_ref": "{{ secret('vault://orgs/default/secrets/lab/user') }}",
            "password_ref": "{{ secret('vault://orgs/default/secrets/lab/pass') }}",
        },
        jump_host={
            "host": "bastion",
            "username_ref": "{{ secret('vault://orgs/default/secrets/lab/jumpuser') }}",
            "private_key_ref": "{{ secret('vault://orgs/default/secrets/lab/key') }}",
        },
    )
    token = bind_step_secrets()
    try:
        creds = await WorkerHandlerServices().resolve_device_credentials(device)
        registered = set(current_step_secrets() or set())
    finally:
        reset_step_secrets(token)

    assert creds.username == "netops"
    assert creds.jump_host is not None
    assert creds.jump_host.username == "bastion-login"
    assert registered == {"p4ssw0rd-value", "-----BEGIN KEY-----"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fake_refs")
async def test_resolve_device_credentials_accepts_key_only_login():
    from apps.worker.step_handlers.services import WorkerHandlerServices

    creds = await WorkerHandlerServices().resolve_device_credentials(
        _device(
            ssh={
                "username_ref": "admin",
                "private_key_ref": "{{ secret('vault://orgs/default/secrets/lab/key') }}",
            }
        )
    )
    assert creds.private_key == "-----BEGIN KEY-----"
    assert creds.password == ""


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fake_refs")
@pytest.mark.parametrize(
    ("access", "message"),
    [
        ({"ssh": {"password_ref": "x"}}, "username_ref"),
        ({"ssh": {"username_ref": "admin"}}, "password_ref"),
        (
            {
                "ssh": {
                    "username_ref": "admin",
                    "password_ref": "{{ secret('vault://orgs/default/secrets/lab/empty') }}",
                }
            },
            "neither a resolvable password nor a private key",
        ),
        (
            {
                "ssh": {"username_ref": "admin", "password_ref": "pw"},
                "jump_host": {
                    "host": "bastion",
                    "username": "jump",
                    "password_ref": "{{ secret('vault://orgs/default/secrets/lab/empty') }}",
                },
            },
            "jump host bastion has neither",
        ),
    ],
)
async def test_resolve_device_credentials_refuses_broken_references(access, message):
    from apps.worker.step_handlers.services import WorkerHandlerServices

    with pytest.raises(ValueError, match=message):
        await WorkerHandlerServices().resolve_device_credentials(_device(**access))


_SHORT = "{{ secret('vault://orgs/default/secrets/lab/short') }}"
_PASS = "{{ secret('vault://orgs/default/secrets/lab/pass') }}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fake_refs")
@pytest.mark.parametrize(
    ("access", "message"),
    [
        (
            {"ssh": {"username_ref": "admin", "password_ref": _SHORT}},
            "device r1: access_config.ssh.password_ref",
        ),
        (
            {"ssh": {"username_ref": "admin", "private_key_ref": _SHORT}},
            "device r1: access_config.ssh.private_key_ref",
        ),
        (
            {
                "ssh": {"username_ref": "admin", "password_ref": _PASS},
                "enable": {"password_ref": _SHORT},
            },
            "device r1: access_config.enable.password_ref",
        ),
        (
            {
                "ssh": {"username_ref": "admin", "password_ref": _PASS},
                "jump_host": {"host": "bastion", "username": "jump", "password_ref": _SHORT},
            },
            "jump host bastion: access_config.jump_host.password_ref",
        ),
        (
            {
                "ssh": {"username_ref": "admin", "password_ref": _PASS},
                "jump_host": {"host": "bastion", "username": "jump", "private_key_ref": _SHORT},
            },
            "jump host bastion: access_config.jump_host.private_key_ref",
        ),
    ],
    ids=["device-password", "device-key", "enable-secret", "jump-password", "jump-key"],
)
async def test_resolve_device_credentials_refuses_a_credential_below_the_redaction_floor(
    access, message
):
    """No credential shorter than the redaction floor is handed out or registered."""
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        reset_step_secrets,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices

    token = bind_step_secrets()
    try:
        with pytest.raises(ValueError, match=message) as caught:
            await WorkerHandlerServices().resolve_device_credentials(_device(**access))
        registered = set(current_step_secrets() or ())
    finally:
        reset_step_secrets(token)

    assert "q7Z" not in str(caught.value)
    assert "q7Z" not in registered
