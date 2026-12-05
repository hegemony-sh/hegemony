# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A notification a step formats shows the run's flow version.

``flow.notify`` passes the run's name and flow name but not the flow
version, so the default message read "Flow: Tests (v)". The host fills the
version from the step run the handler executes in.
"""

from __future__ import annotations

import pytest

from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run

RUN_CONTEXT = {"id": "run-1", "name": "run-1", "flow_name": "Tests", "status": "running"}


@pytest.fixture(autouse=True)
def _no_resolver(monkeypatch) -> None:
    async def _unavailable(**_kwargs):
        raise RuntimeError("no secret backends in this test")

    monkeypatch.setattr("apps.worker.template_resolver.get_template_resolver", _unavailable)


async def _format(run_context: dict, flow_version: int | None) -> str:
    token = bind_step_run(
        StepRunBinding(run_id="run-1", step_run_id="sr-1", attempt=1, flow_version=flow_version)
    )
    try:
        _title, body = await WorkerHandlerServices().format_run_notification(
            "notification.sent", run_context=run_context
        )
    finally:
        reset_step_run(token)
    return body


@pytest.mark.asyncio
async def test_version_comes_from_the_step_run() -> None:
    body = await _format(dict(RUN_CONTEXT), flow_version=4)

    assert "Flow: Tests (v4)" in body


@pytest.mark.asyncio
async def test_a_version_the_handler_passes_wins() -> None:
    body = await _format({**RUN_CONTEXT, "flow_version": 9}, flow_version=4)

    assert "Flow: Tests (v9)" in body


@pytest.mark.asyncio
async def test_unknown_version_still_renders() -> None:
    body = await _format(dict(RUN_CONTEXT), flow_version=None)

    assert "Flow: Tests (v)" in body
