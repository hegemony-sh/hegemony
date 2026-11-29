# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the evidence.assert handler."""

import pytest

from hegemony_steps_evidence.assert_check import AssertHandler
from tests.conftest import make_handler_context


def _make_ctx(config, devices_by_role=None):
    return make_handler_context(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="step-1",
        phase="VERIFY",
        kind="CHECK",
        config=config,
        target_roles=list((devices_by_role or {}).keys()),
        target_devices_by_role=devices_by_role or {},
    )


class TestCompareValues:
    """Unit tests for operator semantics in _compare_values."""

    @pytest.fixture
    def handler(self):
        return AssertHandler()

    def test_eq_and_ne(self, handler):
        assert handler._compare_values("a", "a", "eq")[0] is True
        assert handler._compare_values("a", "b", "eq")[0] is False
        assert handler._compare_values("a", "b", "ne")[0] is True
        assert handler._compare_values("a", "a", "ne")[0] is False

    def test_ordering_coerces_numeric_strings(self, handler):
        # "9" > "17" as strings, but numeric coercion must compare 9 < 17
        assert handler._compare_values("9", "17", "gt")[0] is False
        assert handler._compare_values("9", "17", "lt")[0] is True
        assert handler._compare_values("17", "17", "ge")[0] is True
        assert handler._compare_values("17", "17", "le")[0] is True

    def test_ordering_fails_on_values_that_are_not_numbers(self, handler):
        # As text, "beta" > "alpha"; ordering compares numbers only, so a
        # value that is not a number fails the check and says why.
        passed, msg = handler._compare_values("beta", "alpha", "gt")
        assert passed is False
        assert "'beta' is not a number" in msg
        assert handler._compare_values("alpha", "17", "lt")[0] is False

    def test_contains(self, handler):
        assert handler._compare_values("Version 17.3.5", "17.3", "contains")[0] is True
        assert handler._compare_values("Version 17.3.5", "16.9", "contains")[0] is False
        # Non-container actual values never "contain" anything
        assert handler._compare_values(17, "17", "contains")[0] is False

    def test_not_contains(self, handler):
        assert handler._compare_values("all good", "ERROR", "not_contains")[0] is True
        assert handler._compare_values("an ERROR happened", "ERROR", "not_contains")[0] is False
        # Non-container actual values fail conservatively, mirroring contains.
        assert handler._compare_values(17, "17", "not_contains")[0] is False

    def test_not_matches(self, handler):
        assert handler._compare_values("Full/DR", r"(Init|ExStart)", "not_matches")[0] is True
        assert handler._compare_values("ExStart/DR", r"(Init|ExStart)", "not_matches")[0] is False
        assert handler._compare_values(123, r"\d+", "not_matches")[0] is False

    def test_matches_regex(self, handler):
        assert handler._compare_values("uptime is 5 weeks", r"uptime is \d+ weeks", "matches")[0]
        assert not handler._compare_values("uptime unknown", r"\d+ weeks", "matches")[0]
        # Non-string operands never match
        assert handler._compare_values(123, r"\d+", "matches")[0] is False

    def test_unknown_operator_fails(self, handler):
        passed, msg = handler._compare_values("a", "a", "approximately")
        assert passed is False
        assert "Unknown operator" in msg


@pytest.mark.asyncio
async def test_assert_fails_for_unbound_target_role():
    handler = AssertHandler()

    result = await handler.execute(
        _make_ctx(
            {"target_role": "primary", "command": "show version", "expected": "x"},
            devices_by_role={},
        )
    )

    assert result.success is False
    assert "not bound to any device" in (result.error or "")


@pytest.mark.asyncio
async def test_assert_fails_for_device_without_name():
    handler = AssertHandler()

    result = await handler.execute(
        _make_ctx(
            {"target_role": "primary", "command": "show version", "expected": "x"},
            devices_by_role={"primary": [{"id": "device-1", "mgmt_host": "192.0.2.1"}]},
        )
    )

    assert result.success is False
    assert "has no name" in (result.error or "")


@pytest.mark.asyncio
async def test_assert_fails_when_artifact_unavailable():
    handler = AssertHandler()

    # No artifact_step_id/artifact_name configured -> artifact lookup fails
    result = await handler.execute(_make_ctx({"expected": "x", "operator": "contains"}))

    assert result.success is False
    assert result.error == "No artifact names were resolved"


def _serve_artifacts(monkeypatch, handler, contents, fetches=None):
    """Serve the run's artifacts from ``contents`` (name -> text) of step ``step-0``.

    The handler fetches the run's artifacts once per execution; ``fetches``
    records each fetch's run id. A name whose text is None has no artifact.
    """
    artifacts = [
        {"step_id": "step-0", "name": name, "content_text": text}
        for name, text in contents.items()
        if text is not None
    ]

    async def fake_fetch_run_artifacts(ctx):
        if fetches is not None:
            fetches.append(ctx.run_id)
        return artifacts

    monkeypatch.setattr(handler, "_fetch_run_artifacts", fake_fetch_run_artifacts)


@pytest.mark.asyncio
async def test_assert_passes_against_artifact_content(monkeypatch):
    handler = AssertHandler()
    fetches: list[str] = []
    _serve_artifacts(
        monkeypatch,
        handler,
        {"router-1:show version": "Cisco IOS XE Software, Version 17.3.5"},
        fetches,
    )

    result = await handler.execute(
        _make_ctx(
            {
                "artifact_step_id": "step-0",
                "target_role": "primary",
                "command": "show version",
                "expected": "17.3.5",
                "operator": "contains",
            },
            devices_by_role={"primary": [{"id": "device-1", "name": "router-1"}]},
        )
    )

    assert fetches == ["run-1"]
    assert result.success is True
    assert len(result.evidence) == 1
    assert result.evidence[0]["content_json"]["passed"] is True
    assert result.evidence[0]["content_json"]["artifact_name"] == "router-1:show version"


@pytest.mark.asyncio
async def test_assert_checks_every_device_for_target(monkeypatch):
    handler = AssertHandler()
    fetches: list[str] = []
    _serve_artifacts(
        monkeypatch,
        handler,
        {
            "router-1:show version": "Cisco IOS XE Software, Version 17.9.4",
            "router-2:show version": "Cisco IOS XE Software, Version 16.12.8",
        },
        fetches,
    )

    result = await handler.execute(
        _make_ctx(
            {
                "artifact_step_id": "step-0",
                "target_role": "primary",
                "command": "show version",
                "expected": "17.9.4",
                "operator": "contains",
            },
            devices_by_role={
                "primary": [
                    {"id": "device-1", "name": "router-1"},
                    {"id": "device-2", "name": "router-2"},
                ]
            },
        )
    )

    # One fetch of the run's artifacts serves both devices.
    assert fetches == ["run-1"]
    assert result.success is False
    assert "router-2:show version" in (result.error or "")
    assert [entry["content_json"]["passed"] for entry in result.evidence] == [True, False]


@pytest.mark.asyncio
async def test_assert_keeps_aggregating_when_one_artifact_fetch_fails(monkeypatch):
    handler = AssertHandler()
    _serve_artifacts(
        monkeypatch,
        handler,
        {
            "router-1:show version": "Cisco IOS XE Software, Version 17.9.4",
            "router-2:show version": None,
        },
    )

    result = await handler.execute(
        _make_ctx(
            {
                "artifact_step_id": "step-0",
                "target_role": "primary",
                "command": "show version",
                "expected": "17.9.4",
                "operator": "contains",
            },
            devices_by_role={
                "primary": [
                    {"id": "device-1", "name": "router-1"},
                    {"id": "device-2", "name": "router-2"},
                ]
            },
        )
    )

    assert result.success is False
    assert result.error is not None
    assert "router-2:show version: could not fetch artifact content" in result.error
    assert len(result.evidence) == 1
    assert result.evidence[0]["content_json"]["artifact_name"] == "router-1:show version"
    assert result.evidence[0]["content_json"]["passed"] is True


@pytest.mark.asyncio
async def test_assert_failure_reports_evidence_and_custom_message(monkeypatch):
    handler = AssertHandler()
    _serve_artifacts(monkeypatch, handler, {"output": "Version 16.9.1"})

    result = await handler.execute(
        _make_ctx(
            {
                "artifact_step_id": "step-0",
                "artifact_name": "output",
                "expected": "17.3.5",
                "operator": "contains",
                "message": "Device must run 17.3.5",
            }
        )
    )

    assert result.success is False
    assert result.error == "Device must run 17.3.5"
    assert result.evidence[0]["content_json"]["passed"] is False
    assert result.evidence[0]["content_json"]["actual"] == "Version 16.9.1"


# FRR-style OSPF neighbor table with one adjacency stuck in ExStart — the
# motivating case for line scope: whole-output contains "Full" passes, but
# "every neighbor row contains Full" must not.
_NEIGHBORS_ONE_STUCK = """\
Neighbor ID     Pri State           Up Time         Dead Time Address         Interface
10.255.255.2      1 Full/DR         4m11s             34.077s 10.0.0.2        eth0:10.0.0.1
10.255.255.3      1 ExStart/BDR     0m02s             39.001s 10.0.1.2        eth1:10.0.1.1
"""
_NEIGHBOR_ROW_FILTER = r"^\s*\d+\.\d+\.\d+\.\d+"


class TestLineScope:
    """Line-scope semantics of _assert_content."""

    @pytest.fixture
    def handler(self):
        return AssertHandler()

    def test_output_scope_keeps_old_behavior(self, handler):
        passed, _, detail = handler._assert_content(
            _NEIGHBORS_ONE_STUCK, "Full", "contains", "output", "", 1
        )
        assert passed is True
        assert detail == {"match_scope": "output"}

    def test_line_scope_requires_every_selected_line(self, handler):
        passed, msg, detail = handler._assert_content(
            _NEIGHBORS_ONE_STUCK, "Full", "contains", "lines", _NEIGHBOR_ROW_FILTER, 1
        )
        assert passed is False
        assert "ExStart" in detail["first_failed_line"]
        assert detail["lines_selected"] == 2
        assert detail["lines_passed"] == 1

    def test_min_lines_blocks_vacuous_pass(self, handler):
        header_only = "Neighbor ID     Pri State           Up Time\n"
        passed, msg, _ = handler._assert_content(
            header_only, "Full", "contains", "lines", _NEIGHBOR_ROW_FILTER, 1
        )
        assert passed is False
        assert "expected at least 1" in msg

    def test_invalid_line_filter_fails_cleanly(self, handler):
        passed, msg, _ = handler._assert_content(
            _NEIGHBORS_ONE_STUCK, "Full", "contains", "lines", "([", 1
        )
        assert passed is False
        assert "Invalid line_filter regex" in msg


@pytest.mark.asyncio
async def test_assert_line_scope_end_to_end(monkeypatch):
    """execute() wires match_scope/line_filter/min_lines through to the check."""
    handler = AssertHandler()
    _serve_artifacts(monkeypatch, handler, {"router-1:show ip ospf neighbor": _NEIGHBORS_ONE_STUCK})

    config = {
        "artifact_step_id": "step-0",
        "target_role": "primary",
        "command": "show ip ospf neighbor",
        "expected": "Full",
        "operator": "contains",
        "match_scope": "lines",
        "line_filter": _NEIGHBOR_ROW_FILTER,
        "min_lines": 1,
    }
    devices = {"primary": [{"id": "device-1", "name": "router-1"}]}

    result = await handler.execute(_make_ctx(config, devices_by_role=devices))
    assert result.success is False
    content = result.evidence[0]["content_json"]
    assert content["match_scope"] == "lines"
    assert content["lines_selected"] == 2
    assert content["lines_passed"] == 1
    assert "ExStart" in content["first_failed_line"]

    # The same config against a healthy table passes.
    healthy = _NEIGHBORS_ONE_STUCK.replace("ExStart/BDR ", "Full/BDR    ")
    _serve_artifacts(monkeypatch, handler, {"router-1:show ip ospf neighbor": healthy})
    result = await handler.execute(_make_ctx(config, devices_by_role=devices))
    assert result.success is True
