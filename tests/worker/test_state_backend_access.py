# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A tf.* step's container reaching managed state through the platform API.

The worker gets a token limited to one state and the current step, hands the
container the backend addresses (and the API's address, which the sandbox
cannot resolve on its own), lets it through the egress policy to the API only,
and revokes the token when the step is done. A step with nothing to apply ends
its run's hold on the state.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from apps.worker.secret_registry import bind_step_secrets, current_step_secrets, reset_step_secrets
from apps.worker.step_handlers import state_backend
from apps.worker.step_handlers.services import WorkerHandlerServices
from packages.core import service_auth
from packages.core.egress import (
    EffectiveEgressPolicy,
    platform_endpoint_rule,
    with_platform_endpoint,
)
from packages.core.settings import get_settings
from packages.core.step_handlers import registry


class _Api:
    """Records the worker's calls to the internal API and answers them."""

    def __init__(self, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.internal_tokens: list[str | None] = []
        self.status = status
        self.revoke_status = 204
        self.release_status = 200
        self.released = True
        self.body = body or {
            "token_id": "7d1f7f4e-0000-4000-8000-000000000001",
            "token": "hgm_run_abcdefghijklmnop",
            "username": "hegemony-run",
            "state_path": "/tf-states/core/state",
            "lock_path": "/tf-states/core/lock",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, payload))
        self.internal_tokens.append(request.headers.get("Authorization"))
        if request.url.path.endswith("/tf-state-hold/release"):
            if self.release_status == 200:
                return httpx.Response(200, json={"released": self.released})
            return httpx.Response(self.release_status, json={"detail": "database is down"})
        if request.method == "DELETE":
            if self.revoke_status == 204:
                return httpx.Response(204)
            return httpx.Response(self.revoke_status, json={"detail": "database is down"})
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def api(monkeypatch) -> _Api:
    api = _Api()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(api.handler), **kwargs)

    monkeypatch.setattr(state_backend.httpx, "AsyncClient", client)
    settings = get_settings()
    monkeypatch.setattr(settings, "api_base_url", "http://api:8000")
    monkeypatch.setattr(settings, "sandbox_api_base_url", "")

    async def resolve(host: str) -> dict[str, str]:
        return {host: "172.20.0.5"}

    monkeypatch.setattr(state_backend, "_extra_hosts", resolve)
    return api


@pytest.mark.asyncio
async def test_access_is_minted_for_the_current_step_and_revoked_after(api):
    step = state_backend.bind_state_backend_step("run-1", "plan")
    secrets = bind_step_secrets()
    try:
        async with WorkerHandlerServices().open_state_backend("core", ttl_seconds=900) as access:
            assert access.address == "http://api:8000/tf-states/core/state"
            assert (
                access.lock_address
                == access.unlock_address
                == "http://api:8000/tf-states/core/lock"
            )
            assert (access.lock_method, access.unlock_method) == ("POST", "DELETE")
            assert access.username == "hegemony-run"
            assert access.extra_hosts == {"api": "172.20.0.5"}
            assert "hgm_run_abcdefghijklmnop" in (current_step_secrets() or set())
    finally:
        reset_step_secrets(secrets)
        state_backend.reset_state_backend_step(step)

    assert api.calls[0] == (
        "POST",
        "/internal/runs/run-1/tf-state-access",
        {"step_id": "plan", "state_name": "core", "ttl_seconds": 900, "hold_until_apply": False},
    )
    assert api.calls[1][:2] == (
        "DELETE",
        "/internal/runs/run-1/tf-state-access/7d1f7f4e-0000-4000-8000-000000000001",
    )


@pytest.mark.asyncio
async def test_a_refused_early_revoke_is_logged(api, caplog):
    """Until the run ends, only this revoke frees the token's locks: a failure must show."""
    api.revoke_status = 500
    step = state_backend.bind_state_backend_step("run-1", "plan")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            async with state_backend.open_state_backend("core", ttl_seconds=60):
                pass
    finally:
        state_backend.reset_state_backend_step(step)

    assert "Could not revoke a managed-state token early" in caplog.text
    assert "HTTP 500: database is down" in caplog.text
    assert "hgm_run_" not in caplog.text


@pytest.mark.asyncio
async def test_a_plan_can_ask_to_hold_the_state_until_apply(api):
    """The token's lock then also holds the state for the run (see the API's store)."""
    step = state_backend.bind_state_backend_step("run-1", "plan")
    services = WorkerHandlerServices()
    try:
        async with services.open_state_backend("core", ttl_seconds=900, hold_until_apply=True):
            pass
    finally:
        state_backend.reset_state_backend_step(step)
    assert api.calls[0][2] == {
        "step_id": "plan",
        "state_name": "core",
        "ttl_seconds": 900,
        "hold_until_apply": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [True, False])
async def test_a_step_ends_its_runs_hold_early(api, monkeypatch, released):
    """tf.apply with nothing to apply: the API answers whether the run held the state."""
    monkeypatch.setattr(service_auth, "service_token", lambda: "internal-secret")
    api.released = released
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        assert await WorkerHandlerServices().release_state_hold("core") is released
    finally:
        state_backend.reset_state_backend_step(step)

    assert api.calls == [
        (
            "POST",
            "/internal/runs/run-1/tf-state-hold/release",
            {"step_id": "apply", "state_name": "core"},
        )
    ]
    assert api.internal_tokens == ["Bearer internal-secret"]


@pytest.mark.asyncio
async def test_a_step_names_the_step_whose_hold_it_ends(api):
    """tf.apply names its plan step, so a hold another plan took stays."""
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        assert await WorkerHandlerServices().release_state_hold("core", taken_by="plan") is True
    finally:
        state_backend.reset_state_backend_step(step)

    assert api.calls == [
        (
            "POST",
            "/internal/runs/run-1/tf-state-hold/release",
            {"step_id": "apply", "state_name": "core", "taken_by": "plan"},
        )
    ]


@pytest.mark.asyncio
async def test_a_failed_early_hold_release_is_logged_not_raised(api, caplog):
    """The run's end releases the hold anyway: the step must not fail over it."""
    api.release_status = 500
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            assert await state_backend.release_state_hold("core") is False
    finally:
        state_backend.reset_state_backend_step(step)
    assert "Could not end the run's hold on managed state 'core' early" in caplog.text
    assert "HTTP 500: database is down" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"released": "yes"}', b"{}"])
async def test_a_malformed_early_hold_release_answer_is_logged_not_raised(
    monkeypatch, caplog, body
):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        state_backend.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(answer), **kw),
    )
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            assert await state_backend.release_state_hold("core") is False
    finally:
        state_backend.reset_state_backend_step(step)
    assert "HTTP 200 without a released flag" in caplog.text


@pytest.mark.asyncio
async def test_an_unreachable_api_does_not_fail_an_early_hold_release(monkeypatch, caplog):
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        state_backend.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(unreachable), **kw),
    )
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            assert await state_backend.release_state_hold("core") is False
    finally:
        state_backend.reset_state_backend_step(step)
    assert "connection refused" in caplog.text


@pytest.mark.asyncio
async def test_no_hold_release_outside_a_step():
    with pytest.raises(RuntimeError, match="while a step runs"):
        await state_backend.release_state_hold("core")


@pytest.mark.asyncio
@pytest.mark.parametrize(("granted", "warned"), [(3600, True), (90000, False), (None, False)])
async def test_a_token_shorter_than_the_step_is_logged(api, caplog, granted, warned):
    """The API caps a token's life; the step must not find out only when a save fails."""
    if granted is not None:
        expires = datetime.now(UTC) + timedelta(seconds=granted)
        api.body = {**api.body, "expires_at": expires.isoformat()}
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            async with WorkerHandlerServices().open_state_backend("core", ttl_seconds=90000):
                pass
    finally:
        state_backend.reset_state_backend_step(step)
    assert ("before the step's 90000 s" in caplog.text) is warned


@pytest.mark.asyncio
async def test_the_sandbox_url_setting_changes_what_the_container_calls(api, monkeypatch):
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "https://10.1.2.3:8443/")
    step = state_backend.bind_state_backend_step("run-1", "plan")
    try:
        async with state_backend.open_state_backend("core", ttl_seconds=60) as access:
            assert access.address == "https://10.1.2.3:8443/tf-states/core/state"
    finally:
        state_backend.reset_state_backend_step(step)
    assert state_backend.sandbox_api_egress_rule() == "10.1.2.3:8443/tcp"


@pytest.mark.asyncio
async def test_a_refusal_carries_the_api_reason(monkeypatch):
    api = _Api(status=503, body={"detail": "no key to encrypt it with"})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        state_backend.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(api.handler), **kw),
    )
    step = state_backend.bind_state_backend_step("run-1", "plan")
    try:
        with pytest.raises(RuntimeError, match="no key to encrypt it with"):
            async with state_backend.open_state_backend("core", ttl_seconds=60):
                pass
    finally:
        state_backend.reset_state_backend_step(step)


@pytest.mark.asyncio
async def test_a_validation_refusal_reads_as_field_and_problem(monkeypatch):
    api = _Api(
        status=422,
        body={
            "detail": [
                {
                    "type": "string_too_long",
                    "loc": ["body", "step_id"],
                    "msg": "String should have at most 100 characters",
                    "input": "x" * 101,
                },
                {"type": "missing", "loc": ["body", "state_name"], "msg": "Field required"},
            ]
        },
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        state_backend.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(api.handler), **kw),
    )
    step = state_backend.bind_state_backend_step("run-1", "plan")
    try:
        with pytest.raises(RuntimeError) as err:
            async with state_backend.open_state_backend("core", ttl_seconds=60):
                pass
    finally:
        state_backend.reset_state_backend_step(step)
    assert str(err.value) == (
        "managed state is not available: "
        "body.step_id: String should have at most 100 characters; "
        "body.state_name: Field required"
    )


@pytest.mark.asyncio
async def test_no_access_outside_a_step():
    with pytest.raises(RuntimeError, match="while a step runs"):
        async with state_backend.open_state_backend("core", ttl_seconds=60):
            pass


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (EffectiveEgressPolicy(mode="open"), EffectiveEgressPolicy(mode="open")),
        (
            EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8",), deny=("1.2.3.4",)),
            EffectiveEgressPolicy(
                mode="allow-listed", allow=("10.0.0.0/8", "api:8000"), deny=("1.2.3.4",)
            ),
        ),
        (
            EffectiveEgressPolicy(mode="deny-all"),
            EffectiveEgressPolicy(mode="allow-listed", allow=("api:8000",)),
        ),
    ],
)
def test_the_platform_endpoint_is_let_through_any_mode(policy, expected):
    assert with_platform_endpoint(policy, "api:8000") == expected


def test_platform_endpoint_rules():
    assert platform_endpoint_rule("api", 8000) == "api:8000"
    assert platform_endpoint_rule("172.20.0.5", 8000) == "172.20.0.5:8000/tcp"
    assert platform_endpoint_rule("fd00::5", 443) == "[fd00::5]:443/tcp"
    with pytest.raises(ValueError):
        platform_endpoint_rule("bad host", 80)


@pytest.mark.asyncio
async def test_tf_steps_get_the_api_endpoint_in_their_egress(monkeypatch):
    from apps.worker import flow_activities

    captured: dict[str, Any] = {}

    async def prepare(effective, emit, identity):
        captured["policy"] = effective
        from apps.worker.egress_enforcement import StepEgress

        return StepEgress(network="hegemony-egress-x")

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000")
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "")
    _, _, error = await flow_activities._prepare_container_egress(
        {"egress": {"mode": "deny-all"}}, {}, None, "step#1", platform_api=True
    )
    assert error is None
    assert captured["policy"] == EffectiveEgressPolicy(mode="allow-listed", allow=("api:8000",))


def test_tf_handlers_declare_platform_api_access():
    assert registry.has_platform_api_access("tf.plan")
    assert registry.has_platform_api_access("tf.apply")
    assert not registry.has_platform_api_access("container.run")
    assert not registry.has_platform_api_access("ansible.playbook")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"state": "managed"}, EffectiveEgressPolicy(mode="allow-listed", allow=("api:8000",))),
        # tf.apply has no state option: it follows its plan step's choice.
        ({"plan_step": "plan"}, EffectiveEgressPolicy(mode="allow-listed", allow=("api:8000",))),
        # State in the configuration's own backend, or none: no token, no route.
        ({"state": "backend"}, EffectiveEgressPolicy(mode="deny-all")),
        ({"state": "ephemeral"}, EffectiveEgressPolicy(mode="deny-all")),
    ],
)
async def test_the_api_endpoint_follows_the_steps_state_option(monkeypatch, config, expected):
    from apps.worker import flow_activities
    from apps.worker.egress_enforcement import StepEgress

    captured: dict[str, Any] = {}

    async def prepare(effective, emit, identity):
        captured["policy"] = effective
        return StepEgress(network="hegemony-egress-x")

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000")
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "")
    step_egress, _, error = await flow_activities._prepare_container_egress(
        {"egress": {"mode": "deny-all"}}, config, None, "step#1", platform_api=True
    )
    assert error is None
    assert captured["policy"] == expected


def _keycloak_down() -> None:
    raise service_auth.ServiceLoginError("Keycloak cannot be reached: ConnectError")


@pytest.mark.asyncio
async def test_a_failed_service_login_at_revocation_is_logged_not_raised(api, caplog, monkeypatch):
    """The step's work is done: a login failure (Keycloak down) must not fail it."""
    step = state_backend.bind_state_backend_step("run-1", "plan")
    try:
        with caplog.at_level("WARNING", logger=state_backend.logger.name):
            async with state_backend.open_state_backend("core", ttl_seconds=60):
                # The token expired during the step and Keycloak is down now.
                monkeypatch.setattr(service_auth, "service_token", _keycloak_down)
    finally:
        state_backend.reset_state_backend_step(step)

    assert "Could not revoke a managed-state token early" in caplog.text
    assert "Keycloak cannot be reached" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_service_login_at_hold_release_returns_false(api, caplog, monkeypatch):
    monkeypatch.setattr(service_auth, "service_token", _keycloak_down)
    step = state_backend.bind_state_backend_step("run-1", "apply")
    try:
        assert await WorkerHandlerServices().release_state_hold("core") is False
    finally:
        state_backend.reset_state_backend_step(step)
    assert api.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            {"sources": [{"kind": "file", "repository": "images", "delivery": "link"}]},
            EffectiveEgressPolicy(mode="allow-listed", allow=("api:8000",)),
        ),
        # Copied files reach the container through the worker: no route.
        (
            {"sources": [{"kind": "file", "repository": "images"}]},
            EffectiveEgressPolicy(mode="deny-all"),
        ),
        (
            {"sources": [{"kind": "git", "repository": "netops"}]},
            EffectiveEgressPolicy(mode="deny-all"),
        ),
    ],
)
async def test_a_step_taking_source_files_by_link_reaches_the_api_whatever_its_handler(
    monkeypatch, config, expected
):
    from apps.worker import flow_activities
    from apps.worker.egress_enforcement import StepEgress

    captured: dict[str, Any] = {}

    async def prepare(effective, emit, identity):
        captured["policy"] = effective
        return StepEgress(network="hegemony-egress-x")

    monkeypatch.setattr("apps.worker.egress_enforcement.prepare_step_egress", prepare)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000")
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "")
    _, _, error = await flow_activities._prepare_container_egress(
        {"egress": {"mode": "deny-all"}}, config, None, "step#1", platform_api=False
    )
    assert error is None
    assert captured["policy"] == expected
