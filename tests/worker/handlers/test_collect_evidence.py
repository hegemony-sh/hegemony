# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the netcli.collect_evidence handler."""

import pytest

from hegemony_steps_netcli.collect_evidence import CollectEvidenceHandler
from tests.conftest import make_handler_context


def _make_ctx(commands):
    return make_handler_context(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="PREPARE",
        kind="CHECK",
        config={"commands": commands},
        target_roles=["primary"],
        target_devices_by_role={
            "primary": [{"id": "device-1", "name": "router-1", "mgmt_host": "1.1.1.1"}]
        },
    )


@pytest.mark.asyncio
async def test_collect_evidence_rejects_non_string_commands():
    handler = CollectEvidenceHandler()

    result = await handler.execute(_make_ctx(commands=["show version", 123]))

    assert result.success is False
    assert result.summary == "Invalid commands configuration"
    assert "non-empty strings" in (result.error or "")


@pytest.mark.asyncio
async def test_collect_evidence_rejects_blank_commands():
    handler = CollectEvidenceHandler()

    result = await handler.execute(_make_ctx(commands=["show version", "   "]))

    assert result.success is False
    assert result.summary == "Invalid commands configuration"
    assert "non-empty strings" in (result.error or "")


@pytest.mark.asyncio
async def test_collect_evidence_rejects_non_list_commands():
    handler = CollectEvidenceHandler()

    result = await handler.execute(_make_ctx(commands="show version"))

    assert result.success is False
    assert result.summary == "Invalid commands configuration"
    assert "list of strings" in (result.error or "")
