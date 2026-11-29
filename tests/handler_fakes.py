# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared fakes for step-handler unit tests.

Handlers reach host facilities through ``ctx.services`` (the ``HandlerServices``
ABI); tests inject :class:`FakeHandlerServices` into ``HandlerContext.services``
instead of monkeypatching worker modules.
"""

from collections.abc import Callable
from typing import Any

from apps.worker.handler_registry import ContainerRuntime


def _unconfigured(name: str) -> Any:
    def _raise(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"FakeHandlerServices.{name} is not configured in this test")

    return _raise


def _unconfigured_async(name: str) -> Any:
    async def _raise(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"FakeHandlerServices.{name} is not configured in this test")

    return _raise


def _noop_async() -> Any:
    async def _noop(*args: Any, **kwargs: Any) -> None:
        return None

    return _noop


class FakeHandlerServices:
    """``HandlerServices`` stand-in whose ``connect()`` builds fake transports.

    ``transport_factory`` receives the device dict and returns a transport
    object (anything with the ``execute_commands``/``execute_command``/…
    methods the handler under test calls). Every ``connect()`` call is recorded
    in ``connect_calls`` for assertions.

    Template helpers are pass-through. API-backed operations are plain
    ``Any``-typed attributes that raise until a test assigns its own fake:
    ``services.fetch_run = my_async_fake``.
    """

    # API-backed operations, override-prone in tests (assigned in __init__).
    open_api_client: Any
    dispatch_notification: Any
    create_child_run: Any
    fetch_run: Any
    fetch_run_outputs: Any
    cancel_run: Any
    fetch_run_attachments: Any
    fetch_run_step_outputs: Any
    fetch_run_artifacts: Any
    upload_binary_artifact: Any
    open_shell: Any
    run_probe: Any
    enforce_egress: Any
    is_check_registered: Any
    start_monitor: Any
    stop_monitor: Any

    def __init__(self, transport_factory: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self._transport_factory = transport_factory
        self.connect_calls: list[dict[str, Any]] = []
        self.open_api_client = _unconfigured("open_api_client")
        self.dispatch_notification = _unconfigured_async("dispatch_notification")
        self.create_child_run = _unconfigured_async("create_child_run")
        self.fetch_run = _unconfigured_async("fetch_run")
        self.fetch_run_outputs = _unconfigured_async("fetch_run_outputs")
        self.cancel_run = _unconfigured_async("cancel_run")
        self.fetch_run_attachments = _unconfigured_async("fetch_run_attachments")
        self.fetch_run_step_outputs = _unconfigured_async("fetch_run_step_outputs")
        self.fetch_run_artifacts = _unconfigured_async("fetch_run_artifacts")
        self.upload_binary_artifact = _unconfigured_async("upload_binary_artifact")
        self.open_shell = _unconfigured_async("open_shell")
        self.run_probe = _unconfigured_async("run_probe")
        # Permissive by default: handlers that dial their own sockets call
        # this before every connection, and a test that is not about the
        # egress gate should not have to configure one. Tests that *are*
        # assign their own.
        self.enforce_egress = _noop_async()
        self.is_check_registered = _unconfigured("is_check_registered")
        self.start_monitor = _unconfigured_async("start_monitor")
        self.stop_monitor = _unconfigured_async("stop_monitor")

    def connect(
        self,
        device: dict[str, Any],
        *,
        platform: str | None = None,
        connect_timeout: float | None = None,
        command_timeout: float | None = None,
        step_run_id: str | None = None,
    ) -> Any:
        self.connect_calls.append(
            {
                "device": device,
                "platform": platform,
                "connect_timeout": connect_timeout,
                "command_timeout": command_timeout,
                "step_run_id": step_run_id,
            }
        )
        if self._transport_factory is None:
            raise AssertionError("FakeHandlerServices.connect called without a transport_factory")
        return self._transport_factory(device)

    async def resolve_secret_ref(self, ref: str | None, *, source: str) -> str | None:
        return ref

    def validate_secret_ref(
        self, ref: Any, *, field_name: str, required: bool = False
    ) -> str | None:
        if required and not ref:
            raise ValueError(f"{field_name} is required")
        return ref if isinstance(ref, str) else None

    async def render_template(self, template: str) -> str:
        return template

    def contains_template(self, value: str) -> bool:
        return "{{" in value or "{%" in value

    async def format_run_notification(
        self,
        event: str,
        *,
        run_context: dict[str, Any],
        overrides: dict[str, str] | None = None,
        steps: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        overrides = overrides or {}
        return overrides.get("title", event), overrides.get("body", event)

    def container_runtime(self) -> ContainerRuntime:
        return ContainerRuntime(
            docker_bin="docker",
            docker_host="tcp://dind:2375",
            shared_workspaces_enabled=False,
            shared_workspace_root="",
            shared_workspace_volume="",
        )
