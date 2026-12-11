# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's named run access for step plugins (hegemony_step_sdk.run_access)."""

from __future__ import annotations

from typing import Any

import pytest

from apps.worker import api_utils
from apps.worker.secret_registry import bind_step_secrets, register_step_secrets, reset_step_secrets
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

RUN = "3f6b2c1e-0000-4000-8000-000000000001"
DEST = "3f6b2c1e-0000-4000-8000-0000000000d1"


@pytest.fixture
def bound_step():
    token = bind_step_run(
        StepRunBinding(run_id=RUN, step_run_id="sr-1", attempt=1, step_id="notify")
    )
    yield
    reset_step_run(token)


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
async def test_the_destination_is_read_for_the_steps_own_run(monkeypatch):
    asked: list[tuple[str, str]] = []

    async def fetch(run_id: str, destination_id: str) -> dict[str, Any] | None:
        asked.append((run_id, destination_id))
        return {"id": destination_id}

    monkeypatch.setattr(api_utils, "fetch_run_notification_destination", fetch)
    assert await WorkerHandlerServices().fetch_notification_destination(DEST) == {"id": DEST}
    assert asked == [(RUN, DEST)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
async def test_an_event_is_recorded_on_the_steps_own_run(monkeypatch):
    posted: list[tuple[str, dict]] = []

    async def post(run_id: str, event: dict) -> None:
        posted.append((run_id, event))

    monkeypatch.setattr(api_utils, "post_run_event", post)
    await WorkerHandlerServices().emit_run_event(
        "sent", kind="notification", attrs={"a": 1}, phase="post"
    )
    assert posted == [
        (
            RUN,
            {
                "step_run_id": "sr-1",
                "step_id": "notify",
                "phase": "post",
                "kind": "notification",
                "message": "sent",
                "attrs": {"a": 1},
            },
        )
    ]


@pytest.mark.asyncio
async def test_outside_a_step_there_is_no_run():
    with pytest.raises(RuntimeError, match="only available while a step runs"):
        await WorkerHandlerServices().emit_run_event("sent")
    with pytest.raises(RuntimeError, match="only available while a step runs"):
        await WorkerHandlerServices().fetch_notification_destination(DEST)


class _Response:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [(_Response(200, {"id": DEST}), {"id": DEST}), (_Response(404), None)],
)
async def test_the_scoped_route_is_asked(monkeypatch, response, expected):
    asked: list[str] = []

    async def get(client: object, url: str, **kwargs: object) -> _Response:
        asked.append(url)
        return response

    monkeypatch.setattr(api_utils, "_get_with_transient_retries", get)
    assert await api_utils.fetch_run_notification_destination(RUN, DEST) == expected
    assert asked == [f"/internal/runs/{RUN}/notification-destinations/{DEST}"]


@pytest.mark.asyncio
async def test_a_refused_event_raises(monkeypatch):
    async def post(client: object, url: str, **kwargs: object) -> _Response:
        return _Response(403)

    monkeypatch.setattr(api_utils, "_post_json_with_transient_retries", post)
    with pytest.raises(RuntimeError):
        await api_utils.post_run_event("run-1", {"message": "x"})


def test_the_registry_reads_central_only(monkeypatch):
    """The SDK's ``central_only`` handler flag, which zone routing will read."""
    from packages.core.step_handlers import registry

    class Platform:
        handler_id = "test.platform"
        central_only = True

    class Device:
        handler_id = "test.device"

    class SecretWriter:  # a release from before the flag
        handler_id = "test.secret-writer"
        writes_secrets = True

    class InventorySync:
        handler_id = "test.inventory-sync"
        syncs_inventory = True

    for handler_class in (Platform, Device, SecretWriter, InventorySync):
        info = registry._type_info_from_class(handler_class)
        monkeypatch.setitem(registry._HANDLER_TYPES, info.handler_id, info)

    assert registry.central_only("test.platform") is True
    assert registry.central_only("test.device") is False
    assert registry.central_only("test.secret-writer") is True
    assert registry.central_only("test.inventory-sync") is True
    assert registry.central_only("test.unknown") is False
    assert registry.central_only(None) is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
@pytest.mark.parametrize(
    "destination_id",
    ["../../../notification-destinations/" + DEST, f"../../../runs/{RUN}/x/{DEST}", "d1", ""],
)
async def test_an_id_that_is_not_a_uuid_never_reaches_the_url(monkeypatch, destination_id):
    """A path in the id could leave the run's own route (the old unscoped one, or another run's)."""

    async def fetch(run_id: str, destination_id: str) -> None:
        raise AssertionError("no request may be made")

    monkeypatch.setattr(api_utils, "fetch_run_notification_destination", fetch)
    assert await WorkerHandlerServices().fetch_notification_destination(destination_id) is None


@pytest.mark.asyncio
async def test_the_helper_refuses_an_id_that_is_not_a_uuid():
    with pytest.raises(ValueError):
        await api_utils.fetch_run_notification_destination(RUN, "../../x")


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
async def test_the_steps_secrets_are_redacted_from_the_event(monkeypatch):
    posted: list[dict] = []

    async def post(run_id: str, event: dict) -> None:
        posted.append(event)

    monkeypatch.setattr(api_utils, "post_run_event", post)
    token = bind_step_secrets()
    try:
        register_step_secrets("hunter2-secret")
        await WorkerHandlerServices().emit_run_event(
            "token hunter2-secret sent", attrs={"auth": "Bearer hunter2-secret", "n": 1}
        )
    finally:
        reset_step_secrets(token)
    [event] = posted
    assert "hunter2-secret" not in event["message"]
    assert "hunter2-secret" not in str(event["attrs"])
    assert event["attrs"]["n"] == 1


APPROVAL = "6f1c2b9a-3d4e-4f50-8a61-7b8c9d0e1f23"


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
@pytest.mark.parametrize(
    ("response", "expected"),
    [(_Response(200, {"status": "APPROVED"}), "APPROVED"), (_Response(404), None)],
)
async def test_an_approval_check_is_reported(monkeypatch, response, expected):
    posted: list[tuple[str, object]] = []

    async def post(client: object, url: str, **kwargs: object) -> _Response:
        posted.append((url, kwargs.get("payload")))
        return response

    monkeypatch.setattr(api_utils, "_post_json_with_transient_retries", post)
    report = {"ref": "HAPPR-1", "verdict": None}
    assert await WorkerHandlerServices().report_external_approval_check(APPROVAL, report) == (
        expected
    )
    # The step run comes from the step's binding: the API checks it is the approval's.
    assert posted == [
        (f"/internal/approvals/{APPROVAL}/external-check", {**report, "step_run_id": "sr-1"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [_Response(422), _Response(200, {}), _Response(200, [])])
async def test_a_refused_or_unclear_approval_check_raises(monkeypatch, response):
    """Only a status, or a 404 (None), may end the watch."""

    async def post(client: object, url: str, **kwargs: object) -> _Response:
        return response

    monkeypatch.setattr(api_utils, "_post_json_with_transient_retries", post)
    with pytest.raises(RuntimeError):
        await api_utils.report_external_approval_check(APPROVAL, {})


@pytest.mark.asyncio
async def test_an_approval_id_that_is_not_a_uuid_makes_no_request(monkeypatch):
    async def post(client: object, url: str, **kwargs: object) -> None:
        raise AssertionError("no request may be made")

    monkeypatch.setattr(api_utils, "_post_json_with_transient_retries", post)
    assert await WorkerHandlerServices().report_external_approval_check("../../x", {}) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_step")
async def test_the_steps_secrets_are_redacted_from_an_approval_check(monkeypatch):
    """The API keeps a check's error and comment on the approval and in the run log."""
    reported: list[dict] = []

    async def report(approval_id: str, payload: dict) -> str:
        reported.append(payload)
        return "PENDING"

    monkeypatch.setattr(api_utils, "report_external_approval_check", report)
    token = bind_step_secrets()
    try:
        register_step_secrets("hunter2-secret")
        await WorkerHandlerServices().report_external_approval_check(
            APPROVAL,
            {
                "ref": "OPS-1",
                "error": "401 for token hunter2-secret",
                "error_permanent": True,
                "verdict": {"state": "approved", "comment": "ok hunter2-secret"},
            },
        )
    finally:
        reset_step_secrets(token)
    [payload] = reported
    assert "hunter2-secret" not in str(payload)
    assert payload["step_run_id"] == "sr-1"
    assert payload["ref"] == "OPS-1"
    assert payload["error_permanent"] is True


@pytest.mark.asyncio
async def test_a_report_comes_only_from_a_running_step(monkeypatch):
    async def report(approval_id: str, payload: dict) -> str:
        raise AssertionError("no request may be made")

    monkeypatch.setattr(api_utils, "report_external_approval_check", report)
    with pytest.raises(RuntimeError, match="only available while a step runs"):
        await WorkerHandlerServices().report_external_approval_check(APPROVAL, {})
