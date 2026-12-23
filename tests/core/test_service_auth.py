# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's and the scheduler's Keycloak login (client credentials)."""

from __future__ import annotations

import httpx
import pytest

from packages.core import service_auth
from packages.core.service_auth import (
    ServiceAuth,
    ServiceLoginError,
    reset_service_token,
    service_token,
    set_service_kind,
)
from packages.core.settings import get_settings
from tests.fake_keycloak import SECRET, install_fake_keycloak


@pytest.fixture
def keycloak(monkeypatch):
    fake = install_fake_keycloak(monkeypatch)
    yield fake
    reset_service_token()


def test_a_process_that_names_no_service_cannot_log_in(keycloak, monkeypatch):
    """No default kind: a new process never logs in as a worker by accident."""
    monkeypatch.setattr(service_auth._state, "kind", None)
    with pytest.raises(ServiceLoginError, match="set_service_kind") as exc:
        service_token()
    assert exc.value.transient is False
    assert keycloak.calls == []


def test_logs_in_with_the_workers_client(keycloak):
    assert service_token() == "token-1"
    [call] = keycloak.calls
    assert call["url"] == "http://keycloak:8081/realms/hegemony/protocol/openid-connect/token"
    assert call["data"] == {
        "grant_type": "client_credentials",
        "client_id": "hegemony-worker",
        "client_secret": SECRET,
    }


def test_scheduler_logs_in_with_its_own_client(keycloak):
    set_service_kind("scheduler")
    assert service_token() == "token-1"
    assert keycloak.calls[0]["data"]["client_id"] == "hegemony-scheduler"
    assert keycloak.calls[0]["data"]["client_secret"] == "scheduler-secret"


def test_token_is_cached_and_renewed_at_half_its_lifetime(keycloak):
    assert service_token() == "token-1"
    keycloak.clock.now += 149
    assert service_token() == "token-1"
    assert len(keycloak.calls) == 1
    keycloak.clock.now += 2
    # Past half its lifetime: the caller still gets the valid token, and the
    # renewal (in place here, a background thread in a process) fetches the next.
    assert service_token() == "token-1"
    assert len(keycloak.calls) == 2
    assert service_token() == "token-2"


def test_a_caller_with_a_valid_token_never_waits_for_keycloak(keycloak, monkeypatch):
    started: list[tuple[str, str, int]] = []
    monkeypatch.setattr(service_auth, "_start_renewal", lambda *args: started.append(args))
    service_token()
    keycloak.clock.now += 200
    assert service_token() == "token-1"
    assert len(keycloak.calls) == 1  # no login on the caller's thread
    assert [args[:2] for args in started] == [("hegemony-worker", SECRET)]
    service_token()
    assert len(started) == 1  # one renewal at a time


def test_keycloak_down_keeps_the_current_token_while_it_is_valid(keycloak):
    service_token()
    keycloak.clock.now += 200
    keycloak.responses.append(httpx.ConnectError("refused"))
    assert service_token() == "token-1"
    assert len(keycloak.calls) == 2  # the renewal was tried and failed
    # No new attempt until the retry delay has passed.
    assert service_token() == "token-1"
    assert len(keycloak.calls) == 2
    # Past the margin before expiry, the old token is no longer used.
    keycloak.clock.now += 70
    keycloak.responses.append(httpx.ConnectError("refused"))
    with pytest.raises(ServiceLoginError, match="cannot be reached"):
        service_token()


def test_refused_login_names_the_client_and_never_the_secret(keycloak):
    keycloak.responses.append(httpx.Response(401, json={"error": "unauthorized_client"}))
    with pytest.raises(ServiceLoginError) as exc:
        service_token()
    message = str(exc.value)
    assert "hegemony-worker" in message
    assert "unauthorized_client" in message
    assert SECRET not in message
    # A failed login is not repeated at once.
    with pytest.raises(ServiceLoginError, match="retrying shortly"):
        service_token()
    assert len(keycloak.calls) == 1


def test_response_without_a_token(keycloak):
    keycloak.responses.append(httpx.Response(200, json={"token_type": "Bearer"}))
    with pytest.raises(ServiceLoginError, match="without a token"):
        service_token()


def test_missing_secret_is_named(keycloak, monkeypatch):
    monkeypatch.setattr(get_settings(), "worker_client_secret", "")
    with pytest.raises(ServiceLoginError, match="HEGEMONY_WORKER_CLIENT_SECRET"):
        service_token()
    assert keycloak.calls == []


def test_no_token_when_authentication_is_off(keycloak, monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", True)
    assert service_token() is None
    assert keycloak.calls == []


def test_a_secret_with_plus_and_slash_is_sent_as_is(keycloak, monkeypatch):
    """openssl rand -base64 output; httpx form-encodes it, Keycloak decodes it back."""
    monkeypatch.setattr(get_settings(), "worker_client_secret", "a+b/c=")
    service_token()
    assert keycloak.calls[0]["data"]["client_secret"] == "a+b/c="


def test_a_long_lived_client_sends_the_renewed_token(keycloak):
    """ServiceAuth asks for the token per request, so a shared client never goes stale."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    client.get("http://api/internal/x")
    keycloak.clock.now += 200  # past the renewal point of the first token
    client.get("http://api/internal/x")  # still valid; starts the renewal
    client.get("http://api/internal/x")
    assert seen == ["Bearer token-1", "Bearer token-1", "Bearer token-2"]


def test_a_refused_token_is_replaced_and_the_request_sent_once_more(keycloak):
    """After a realm key rotation the API refuses the cached token: log in again at once."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(401 if len(seen) == 1 else 200)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    assert client.post("http://api/internal/x", json={"a": 1}).status_code == 200
    assert seen == ["Bearer token-1", "Bearer token-2"]


def test_a_second_refusal_is_returned_not_retried(keycloak):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    assert client.get("http://api/internal/x").status_code == 401
    assert calls == 2


@pytest.mark.asyncio
async def test_the_async_flow_replaces_a_refused_token(keycloak):
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(401 if len(seen) == 1 else 200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=ServiceAuth()
    ) as client:
        assert (await client.get("http://api/internal/x")).status_code == 200
    assert seen == ["Bearer token-1", "Bearer token-2"]


@pytest.mark.asyncio
async def test_a_streamed_body_is_not_sent_twice(keycloak):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401)

    async def body():
        yield b"chunk"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=ServiceAuth()
    ) as client:
        response = await client.post("http://api/internal/upload", content=body())
    assert response.status_code == 401
    assert calls == 1


def test_a_renewal_does_not_replace_a_newer_token(keycloak, monkeypatch):
    """A renewal that logged in while the token was refused and replaced keeps the newer one."""
    started: list[tuple] = []
    monkeypatch.setattr(service_auth, "_start_renewal", lambda *args: started.append(args))
    assert service_token() == "token-1"
    keycloak.clock.now += 200  # past the renewal point
    assert service_token() == "token-1"  # starts the renewal (held back here)
    [renewal] = started

    # Meanwhile the API refuses token-1, and a request logs in again at once.
    service_auth.discard_refused_token("token-1")
    assert service_token() == "token-2"

    service_auth._renew(*renewal)  # the older renewal finishes now, with token-3
    assert service_token() == "token-2"


def test_service_auth_sends_nothing_when_authentication_is_off(keycloak, monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", True)
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth()).get("http://api/x")
    assert seen == [None]


@pytest.mark.parametrize(
    ("response", "transient"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.Response(503), True),
        (httpx.Response(429), True),
        (httpx.Response(401, json={"error": "unauthorized_client"}), False),
        (httpx.Response(400, json={"error": "invalid_client"}), False),
    ],
)
def test_a_login_failure_says_whether_trying_again_can_help(keycloak, response, transient):
    keycloak.responses.append(response)
    with pytest.raises(ServiceLoginError) as exc:
        service_token()
    assert exc.value.transient is transient


def test_a_missing_secret_is_not_transient(keycloak, monkeypatch):
    monkeypatch.setattr(get_settings(), "worker_client_secret", "")
    with pytest.raises(ServiceLoginError) as exc:
        service_token()
    assert exc.value.transient is False


@pytest.mark.asyncio
async def test_an_async_client_logs_in_off_the_event_loop(keycloak, monkeypatch):
    """Without a usable token the login is a blocking request: not on the loop's thread."""
    import threading

    login_threads: list[str] = []
    real_login = service_auth._login

    def login(client_id: str, secret: str):
        login_threads.append(threading.current_thread().name)
        return real_login(client_id, secret)

    monkeypatch.setattr(service_auth, "_login", login)
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    loop_thread = threading.current_thread().name
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=ServiceAuth()
    ) as client:
        await client.get("http://api/internal/x")  # no token yet: logs in off the loop
        await client.get("http://api/internal/x")  # cached: no login at all
    assert seen == ["Bearer token-1", "Bearer token-1"]
    assert len(login_threads) == 1
    assert login_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_concurrent_requests_during_a_slow_login_leave_the_loop_free(keycloak, monkeypatch):
    """Two requests wait for one slow login in threads; other coroutines keep running."""
    import asyncio
    import time as real_time

    real_login = service_auth._login

    def slow_login(client_id: str, secret: str):
        real_time.sleep(0.3)
        return real_login(client_id, secret)

    monkeypatch.setattr(service_auth, "_login", slow_login)
    # The fixture freezes time.monotonic, which asyncio's own clock uses too:
    # let time run here, or no sleep below would ever end.
    monkeypatch.setattr(service_auth.time, "monotonic", real_time.perf_counter)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=request.headers.get("Authorization", ""))

    tick_task = asyncio.create_task(ticker())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=ServiceAuth()
    ) as client:
        first, second = await asyncio.gather(
            client.get("http://api/internal/a"), client.get("http://api/internal/b")
        )
    tick_task.cancel()
    assert first.text == second.text == "Bearer token-1"
    assert len(keycloak.calls) == 1  # the second waited for the first login
    assert ticks >= 10  # about 30 ticks in 0.3 s if the loop stayed free


def test_the_pause_after_a_refused_login_stays_final(keycloak):
    """A refused credential is not made transient by the pause that follows it."""
    keycloak.responses.append(httpx.Response(401, json={"error": "unauthorized_client"}))
    with pytest.raises(ServiceLoginError) as first:
        service_token()
    with pytest.raises(ServiceLoginError, match="retrying shortly") as during_pause:
        service_token()
    assert first.value.transient is False
    assert during_pause.value.transient is False


@pytest.mark.parametrize(("retry_after", "pause"), [("20", 20), ("1", 5), ("3600", 30)])
def test_a_rate_limited_login_pauses_as_asked(keycloak, retry_after, pause):
    keycloak.responses.append(httpx.Response(429, headers={"Retry-After": retry_after}))
    with pytest.raises(ServiceLoginError):
        service_token()
    keycloak.clock.now += pause - 1
    with pytest.raises(ServiceLoginError, match="retrying shortly") as during_pause:
        service_token()
    assert during_pause.value.retry_after == pytest.approx(1)  # what is left of the pause
    keycloak.clock.now += 1
    assert service_token() == "token-1"


@pytest.mark.parametrize("call", ["get", "post", "delete", "upload"])
@pytest.mark.parametrize(("retry_after", "pause"), [("20", 20), ("3600", 30)])
async def test_worker_calls_outlast_a_rate_limited_login(
    keycloak, monkeypatch, tmp_path, call, retry_after, pause
):
    from apps.worker import api_utils

    keycloak.responses.append(httpx.Response(429, headers={"Retry-After": retry_after}))
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        keycloak.clock.now += seconds

    def api(request):
        assert request.headers["Authorization"] == "Bearer token-1"
        return httpx.Response(201)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(api_utils.asyncio, "sleep", sleep)
    monkeypatch.setattr(
        api_utils.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(api)),
    )
    if call == "upload":
        artifact = tmp_path / "report.bin"
        artifact.write_bytes(b"data")
        assert await api_utils.upload_binary_artifact(
            run_id="run-1", file_path=str(artifact), name="report.bin"
        )
    else:
        helper = {
            "get": api_utils._get_with_transient_retries,
            "post": api_utils._post_json_with_transient_retries,
            "delete": api_utils._delete_with_transient_retries,
        }[call]
        async with api_utils.httpx.AsyncClient(base_url="http://api") as client:
            assert (await helper(client, "/internal/x", timeout=1)).status_code == 201
    assert slept == [pause]


def test_the_pause_is_measured_from_the_end_of_a_slow_failure(keycloak, monkeypatch):
    real_post = keycloak.post

    def slow_failure(*args, **kwargs):
        keycloak.clock.now += 10  # the attempt itself took 10 seconds
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(service_auth.httpx, "post", slow_failure)
    with pytest.raises(ServiceLoginError):
        service_token()
    monkeypatch.setattr(service_auth.httpx, "post", real_post)
    keycloak.clock.now += 4  # within the pause that began when the attempt ended
    with pytest.raises(ServiceLoginError, match="retrying shortly"):
        service_token()
    keycloak.clock.now += 2
    assert service_token() == "token-1"


@pytest.mark.asyncio
async def test_a_monitor_end_write_outlasts_the_login_pause(keycloak, monkeypatch):
    """Keycloak down at the first try and back in time: the real pause, not a fake error."""
    from apps.worker import monitor_handlers

    async def advance(seconds: float) -> None:
        keycloak.clock.now += seconds

    monkeypatch.setattr(monitor_handlers.asyncio, "sleep", advance)
    keycloak.responses.append(httpx.ConnectError("refused"))

    async def write() -> str | None:
        return service_token()

    assert (
        await monitor_handlers._with_end_write_retries(write, "the end of monitor m") == "token-1"
    )
    assert len(keycloak.calls) == 2  # one failed login, one after the pause


def _always_refused(sent: list[str | None]):
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(401)

    return handler


def test_a_persistent_401_logs_in_again_once_per_retry_window(keycloak):
    """An API that refuses every new token (a client id, audience or issuer it does
    not accept) costs one re-login per RETRY_SECONDS, not one per request."""
    sent: list[str | None] = []
    client = httpx.Client(transport=httpx.MockTransport(_always_refused(sent)), auth=ServiceAuth())
    for _ in range(10):
        assert client.get("http://api/internal/x").status_code == 401
    # The first login, and one re-login after the first refusal.
    assert len(keycloak.calls) == 2
    # The first request was sent twice, every other one once, with the new token.
    assert sent == ["Bearer token-1", "Bearer token-2"] + ["Bearer token-2"] * 9

    keycloak.clock.now += service_auth.RETRY_SECONDS
    sent.clear()
    assert client.get("http://api/internal/x").status_code == 401
    assert len(keycloak.calls) == 3
    assert sent == ["Bearer token-2", "Bearer token-3"]


def test_a_401_in_the_window_keeps_the_cached_token(keycloak):
    """A suppressed refusal drops nothing: the next call needs no login either."""
    sent: list[str | None] = []
    client = httpx.Client(transport=httpx.MockTransport(_always_refused(sent)), auth=ServiceAuth())
    client.get("http://api/internal/x")
    client.get("http://api/internal/x")
    assert service_token() == "token-2"
    assert len(keycloak.calls) == 2


@pytest.mark.asyncio
async def test_the_async_flow_logs_in_again_once_per_retry_window(keycloak):
    sent: list[str | None] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_always_refused(sent)), auth=ServiceAuth()
    ) as client:
        for _ in range(5):
            assert (await client.get("http://api/internal/x")).status_code == 401
        assert len(keycloak.calls) == 2
        assert len(sent) == 6

        keycloak.clock.now += service_auth.RETRY_SECONDS
        await client.get("http://api/internal/x")
    assert len(keycloak.calls) == 3
    assert len(sent) == 8


def test_key_rotation_still_logs_in_and_resends_once(keycloak):
    """The case the re-login is for: one 401 for the old key, then a new token works."""
    sent: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(401 if request.headers["Authorization"] == "Bearer token-1" else 200)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    assert client.get("http://api/internal/x").status_code == 200
    assert client.get("http://api/internal/x").status_code == 200
    assert sent == ["Bearer token-1", "Bearer token-2", "Bearer token-2"]
    assert len(keycloak.calls) == 2


def test_requests_holding_the_same_refused_token_share_one_login(keycloak):
    """Concurrent requests sent with token-1: the first refusal logs in, the others
    take the newer cached token, at no login and outside the window."""
    assert service_token() == "token-1"
    assert service_auth._token_after_refusal("token-1") == "token-2"
    assert service_auth._token_after_refusal("token-1") == "token-2"
    assert service_auth._token_after_refusal("token-1") == "token-2"
    assert len(keycloak.calls) == 2


def test_a_refusal_while_another_request_logs_in_shares_its_login(keycloak):
    """Between one request dropping the token and its login, a second refusal of
    the same token waits for that login (it runs under the lock), not its own."""
    assert service_token() == "token-1"
    assert service_auth.discard_refused_token("token-1") is True
    assert service_auth.discard_refused_token("token-1") is True  # dropped already
    assert service_token() == "token-2"
    assert service_token() == "token-2"
    assert len(keycloak.calls) == 2


def test_a_newer_token_is_used_after_the_window_too(keycloak):
    """Retrying with an already replaced token does not count against the window."""
    service_token()
    assert service_auth._token_after_refusal("token-1") == "token-2"
    keycloak.clock.now += service_auth.RETRY_SECONDS
    # A late refusal of token-1 takes token-2, so token-2's own refusal still may log in.
    assert service_auth._token_after_refusal("token-1") == "token-2"
    assert service_auth._token_after_refusal("token-2") == "token-3"
    assert len(keycloak.calls) == 3


def test_reset_clears_the_retry_window(keycloak):
    service_token()
    assert service_auth._token_after_refusal("token-1") == "token-2"
    assert service_auth._token_after_refusal("token-2") is None
    reset_service_token()
    assert service_token() == "token-3"
    assert service_auth._token_after_refusal("token-3") == "token-4"


def test_a_refusal_driven_login_is_logged_once(keycloak, caplog):
    sent: list[str | None] = []
    client = httpx.Client(transport=httpx.MockTransport(_always_refused(sent)), auth=ServiceAuth())
    with caplog.at_level("WARNING", logger="packages.core.service_auth"):
        for _ in range(4):
            client.get("http://api/internal/x")
    refused = [r for r in caplog.records if getattr(r, "action", "") == "service_token_refused"]
    assert len(refused) == 1
    message = refused[0].getMessage()
    assert "hegemony-worker" in message
    assert "token-" not in message
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_streamed_request_is_not_resent_but_the_next_request_logs_in(keycloak):
    """A streamed body cannot be sent twice; its 401 still drops the refused token."""
    sent: list[tuple[str | None, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        authorization = request.headers.get("Authorization")
        sent.append((authorization, "upload" in request.url.path))
        return httpx.Response(401 if authorization == "Bearer token-1" else 200)

    async def body():
        yield b"chunk"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=ServiceAuth()
    ) as client:
        first = await client.post("http://api/internal/upload", content=body())
        second = await client.post("http://api/internal/upload", content=body())
    assert first.status_code == 401
    assert second.status_code == 200
    assert sent == [("Bearer token-1", True), ("Bearer token-2", True)]
    assert len(keycloak.calls) == 2


def test_a_refused_streamed_request_drops_the_token_in_the_sync_flow(keycloak):
    sent: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Authorization"))
        return httpx.Response(401 if request.headers["Authorization"] == "Bearer token-1" else 200)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    assert client.post("http://api/internal/upload", content=iter([b"chunk"])).status_code == 401
    assert client.post("http://api/internal/upload", content=iter([b"chunk"])).status_code == 200
    assert sent == ["Bearer token-1", "Bearer token-2"]


def test_no_idempotency_key_is_added_and_a_callers_key_is_kept_on_the_resend(keycloak):
    """Only a caller that repeats a write names it; a key it set survives the 401 resend."""
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.headers.get("Idempotency-Key")))
        refused = request.headers["Authorization"] == "Bearer token-1"
        return httpx.Response(401 if refused else 200)

    client = httpx.Client(transport=httpx.MockTransport(handler), auth=ServiceAuth())
    client.post("http://api/internal/x", json={}, headers={"Idempotency-Key": "named"})
    assert seen == [("POST", "named"), ("POST", "named")]

    seen.clear()
    client.post("http://api/internal/x", json={})
    assert seen == [("POST", None)]
