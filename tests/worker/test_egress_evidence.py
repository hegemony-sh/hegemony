# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's evidence names the egress policy it ran under.

``execute_step`` saves the ``egress-policy`` artifact from the values it
enforced. Each test here has the handler read what was actually bound for it
(the worker gate's policy, the container's network, the build's network) and
checks the record against that. The container path's firewall rules are
checked against what the sandbox programs in ``test_egress_enforcement.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.worker.egress_enforcement import StepEgress
from apps.worker.egress_evidence import EgressPolicyRecord, declared_by
from apps.worker.secret_registry import REDACTED, register_step_secrets
from packages.core.egress import (
    EffectiveEgressPolicy,
    egress_network_name,
    egress_policy_digest,
)
from packages.core.settings import get_settings

_ALLOW = {"egress": {"mode": "allow-listed", "allow": ["10.0.0.0/8:22/tcp"], "deny": ["10.9.9.9"]}}


@pytest.mark.parametrize(
    ("flow_policy", "step_params", "sources"),
    [
        (None, {}, ()),
        ({"egress": {"mode": "deny-all"}}, {}, ("flow",)),
        (None, {"egress_mode": "deny-all"}, ("step",)),
        ({"egress": {"mode": "open"}}, {"egress_mode": "deny-all"}, ("flow", "step")),
        # Resolution ignores a step's lists without a mode, so they declare nothing.
        (None, {"egress_allow": ["10.0.0.0/8"], "egress_deny": ["10.9.9.9"]}, ()),
        ({"egress": "deny-all"}, {"egress_mode": ""}, ()),
    ],
)
def test_the_sources_are_what_resolution_reads(flow_policy, step_params, sources):
    assert declared_by(flow_policy, step_params) == sources


def test_a_policy_nobody_declared_is_not_recorded():
    record = EgressPolicyRecord(EffectiveEgressPolicy(), (), "worker_gate")

    assert record.artifact() is None


@pytest.mark.parametrize("enforcement", ["none", "no_network", "network_disabled", "worker_gate"])
def test_only_a_sandbox_firewall_records_programmed_rules(enforcement):
    policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:22/tcp",))
    record = EgressPolicyRecord(policy, ("flow",), enforcement, enforced_rules=policy)

    content = record.artifact()

    assert content is not None
    assert "enforced_allow" not in content and "enforced_deny" not in content


# --- execute_step saves the record --------------------------------------------------------


def _step_input(network_policy: dict[str, Any] | None, config: dict[str, Any] | None = None):
    from apps.worker.flow_activities import StepInput

    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="step-run-1",
        step_id="s1",
        name="Policied step",
        tags={"phase": "VERIFY", "kind": "ACTION"},
        handler="fake.step",
        config=config or {},
        params={},
        timeout_seconds=60,
        target_devices_by_role={},
        network_policy=network_policy,
    )


async def _execute(
    handler: Any, step_input: Any, saved: list[dict[str, Any]] | None = None
) -> tuple[Any, list[dict[str, Any]]]:
    """Run ``execute_step``; returns its output and the ``egress-policy`` artifacts it saved."""
    from apps.worker.flow_activities import execute_step

    saved = [] if saved is None else saved

    async def fake_save_artifact(*, artifact, **kwargs):
        if artifact["name"] == "egress-policy":
            saved.append(artifact)
        return True

    fake_activity = MagicMock()
    fake_activity.info.return_value = MagicMock(attempt=1)
    with (
        patch("apps.worker.flow_activities._stamp_step_worker_id", new=AsyncMock()),
        patch(
            "apps.worker.flow_activities.step_handler_registry.build_handler",
            return_value=handler,
        ),
        patch(
            "apps.worker.template_resolver.resolve_step_templates",
            new=AsyncMock(return_value=(dict(step_input.config), {})),
        ),
        patch("apps.worker.flow_activities._save_artifact", new=fake_save_artifact),
        patch("apps.worker.flow_activities._get_http_client", return_value=AsyncMock()),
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
            new=AsyncMock(return_value=None),
        ),
        patch(
            "apps.worker.step_handlers.docker_config.prepare_step_docker_config",
            new=AsyncMock(return_value=None),
        ),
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
        output = await execute_step(step_input)
    return output, saved


class _Observing:
    """A handler that notes what the dispatch bound for it, then ends as told."""

    raw_config_keys = frozenset()

    def __init__(self, *, error: BaseException | None = None, secret: str = "") -> None:
        self.error = error
        self.secret = secret
        self.policy: EffectiveEgressPolicy | None = None
        self.network = ""
        self.build_network = ""

    async def execute(self, ctx):
        from apps.worker.egress_enforcement import current_step_docker_network
        from apps.worker.egress_gate import current_step_egress_policy
        from apps.worker.step_handlers.docker_config import current_step_build_network

        self.policy = current_step_egress_policy()
        self.network = current_step_docker_network()
        self.build_network = current_step_build_network()
        if self.secret:
            register_step_secrets(self.secret)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            success=True, summary="ok", error=None, metrics={}, evidence=[], output=None
        )


# Keys policy digests where a test stands in for the worker's own preparation.
_DIGEST_KEY = "unit-test-token"


def _container_steps(monkeypatch: pytest.MonkeyPatch, *, builds: bool = False) -> None:
    monkeypatch.setattr("apps.worker.flow_activities.is_container_backed_handler", lambda _: True)
    monkeypatch.setattr("apps.worker.flow_activities.builds_images", lambda _: builds)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network_policy",
    [
        {"egress": {"mode": "open"}},
        {"egress": {"mode": "open", "deny": ["169.254.169.254/32"]}},
        _ALLOW,
        {"egress": {"mode": "deny-all"}},
    ],
    ids=["open", "open-with-deny", "allow-listed", "deny-all"],
)
async def test_a_worker_step_records_the_policy_its_gate_enforced(network_policy):
    handler = _Observing()

    output, [artifact] = await _execute(handler, _step_input(network_policy))

    assert output.success is True
    assert handler.policy is not None
    assert artifact["kind"] == "egress_report"
    assert artifact["content_json"] == {
        "mode": handler.policy.mode,
        "allow": list(handler.policy.allow),
        "deny": list(handler.policy.deny),
        "sources": ["flow"],
        "enforcement": "worker_gate",
    }


@pytest.mark.asyncio
async def test_a_worker_step_ignores_step_egress_settings_and_says_so():
    """Worker steps have no step-level egress: neither the gate nor the record reads it."""
    handler = _Observing()

    _, [artifact] = await _execute(
        handler, _step_input({"egress": {"mode": "open"}}, {"egress_mode": "deny-all"})
    )

    assert handler.policy == EffectiveEgressPolicy(mode="open")
    assert (artifact["content_json"]["mode"], artifact["content_json"]["sources"]) == (
        "open",
        ["flow"],
    )


@pytest.mark.asyncio
async def test_a_container_step_records_the_rules_it_launched_under(monkeypatch):
    _container_steps(monkeypatch)
    programmed = EffectiveEgressPolicy(
        mode="allow-listed", allow=("10.0.0.0/8:22/tcp",), deny=("10.9.9.9",)
    )
    plans: list[EffectiveEgressPolicy] = []

    async def prepare(policy, emit, identity):
        plans.append(policy)
        return StepEgress(
            network=egress_network_name(egress_policy_digest(policy, _DIGEST_KEY)),
            mac="02:42:ac:1f:00:5a",
            rules=programmed,
        )

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)
    handler = _Observing()

    _, [artifact] = await _execute(
        handler,
        _step_input(_ALLOW, {"egress_mode": "allow-listed", "egress_allow": ["10.0.0.0/8:22/tcp"]}),
    )

    [policy] = plans
    content = artifact["content_json"]
    assert handler.network == egress_network_name(egress_policy_digest(policy, _DIGEST_KEY))
    assert "network" not in content
    assert (content["mode"], content["allow"], content["deny"]) == (
        policy.mode,
        list(policy.allow),
        list(policy.deny),
    )
    assert content["sources"] == ["flow", "step"]
    assert content["enforcement"] == "sandbox_firewall"
    assert (content["enforced_allow"], content["enforced_deny"]) == (
        ["10.0.0.0/8:22/tcp"],
        ["10.9.9.9"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_policy", "config", "network", "enforcement"),
    [
        ({"egress": {"mode": "deny-all"}}, {}, "none", "no_network"),
        ({"egress": {"mode": "open"}}, {}, "", "none"),
        (_ALLOW, {"network_disabled": True}, "", "network_disabled"),
    ],
    ids=["deny-all", "open", "network-disabled"],
)
async def test_a_container_step_without_firewall_rules_says_how_it_ran(
    monkeypatch, network_policy, config, network, enforcement
):
    _container_steps(monkeypatch)
    handler = _Observing()

    _, [artifact] = await _execute(handler, _step_input(network_policy, config))

    assert handler.network == network
    assert artifact["content_json"]["enforcement"] == enforcement
    assert "network" not in artifact["content_json"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("network_policy", "build_network", "enforcement"),
    [
        ({"egress": {"mode": "open"}}, "default", "none"),
        ({"egress": {"mode": "open", "deny": ["169.254.169.254/32"]}}, "none", "no_network"),
        (_ALLOW, "none", "no_network"),
    ],
    ids=["open", "open-with-deny", "allow-listed"],
)
async def test_an_image_build_records_whether_it_got_a_network(
    monkeypatch, network_policy, build_network, enforcement
):
    _container_steps(monkeypatch, builds=True)
    handler = _Observing()

    _, [artifact] = await _execute(handler, _step_input(network_policy))

    assert handler.build_network == build_network
    assert artifact["content_json"]["enforcement"] == enforcement


@pytest.mark.asyncio
@pytest.mark.parametrize("container", [False, True], ids=["worker", "container"])
async def test_a_step_without_a_declared_policy_saves_no_record(monkeypatch, container):
    if container:
        _container_steps(monkeypatch)

    output, saved = await _execute(_Observing(), _step_input(None))

    assert output.success is True
    assert saved == []


@pytest.mark.asyncio
async def test_a_refused_step_saves_no_record(monkeypatch):
    """The step never launched, so it ran under no policy at all."""
    _container_steps(monkeypatch)
    handler = _Observing()
    execute = AsyncMock()
    handler.execute = execute  # type: ignore[method-assign]

    output, saved = await _execute(
        handler, _step_input({"egress": {"mode": "deny-all"}}, {"privileged": True})
    )

    assert output.success is False
    execute.assert_not_awaited()
    assert saved == []


@pytest.mark.asyncio
async def test_a_failed_step_still_saves_the_record():
    output, saved = await _execute(
        _Observing(error=RuntimeError("the device closed the session")), _step_input(_ALLOW)
    )

    assert output.success is False
    assert [artifact["content_json"]["mode"] for artifact in saved] == ["allow-listed"]


@pytest.mark.asyncio
async def test_a_cancelled_step_still_saves_the_record():
    saved: list[dict[str, Any]] = []

    with pytest.raises(asyncio.CancelledError):
        await _execute(_Observing(error=asyncio.CancelledError()), _step_input(_ALLOW), saved)

    assert [artifact["content_json"]["mode"] for artifact in saved] == ["allow-listed"]


@pytest.mark.asyncio
async def test_the_record_holds_no_secret(monkeypatch):
    """A rule's address can come from a resolved secret; the record is redacted like evidence.

    Nothing else in it can carry one: the keys are the policy, where it came
    from and how it was enforced, never the sandbox's endpoint, its token or a
    credential, nor the name of the policy network.
    """
    _container_steps(monkeypatch)
    monkeypatch.setattr(get_settings(), "container_sandbox_token", "sandbox-token-value")
    digests: list[str] = []

    async def prepare(policy, emit, identity):
        digests.append(egress_policy_digest(policy, "sandbox-token-value"))
        return StepEgress(network=egress_network_name(digests[-1]), rules=policy)

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)

    _, [artifact] = await _execute(
        _Observing(secret="10.66.77.88"),
        _step_input(
            {"egress": {"mode": "allow-listed", "allow": ["10.66.77.88/32:22/tcp"]}},
            {"image": "registry.example/tool:1"},
        ),
    )

    content = artifact["content_json"]
    assert content["allow"] == [f"{REDACTED}:22/tcp"]
    assert content["enforced_allow"] == [f"{REDACTED}:22/tcp"]
    serialized = json.dumps(artifact)
    assert "10.66.77.88" not in serialized
    assert "sandbox-token-value" not in serialized
    [digest] = digests
    assert digest[:16] not in serialized
    assert set(content) == {
        "mode",
        "allow",
        "deny",
        "sources",
        "enforcement",
        "enforced_allow",
        "enforced_deny",
    }


# --- the platform API endpoint -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flow_allow", "platform_rule"),
    [([], "api:8000"), (["api:8000"], None)],
    ids=["added", "already-allowed"],
)
async def test_the_record_names_the_api_endpoint_the_platform_added(
    monkeypatch, flow_allow, platform_rule
):
    """A step that keeps its state on the platform gets the API endpoint in its policy.

    Neither the flow nor the step declared that rule, so the record says where
    it came from, and only when the platform did add it.
    """
    from apps.worker import flow_activities

    async def prepare(policy, emit, identity):
        return StepEgress(network="hegemony-egress-x", rules=policy)

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000")
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "")

    _, record, error = await flow_activities._prepare_container_egress(
        {"egress": {"mode": "allow-listed", "allow": flow_allow}},
        {"state": "managed"},
        None,
        "step#1",
        platform_api=True,
    )

    assert error is None and record is not None
    content = record.artifact()
    assert content is not None
    assert content["allow"] == ["api:8000"]
    assert content["sources"] == ["flow"]
    assert content.get("platform_api_rule") == platform_rule
