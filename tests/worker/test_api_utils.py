# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for worker internal API helper resilience."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.worker import api_utils


class FakeResponse:
    def __init__(self, status_code: int, payload: object, headers: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"unexpected final status {self.status_code}")

    def json(self) -> object:
        return self._payload


class FakeAsyncClient:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls = 0

    async def __aenter__(self) -> "FakeAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, *args: object, **kwargs: object) -> FakeResponse:
        response = self.responses[self.calls]
        self.calls += 1
        return response


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: FakeAsyncClient) -> None:
    monkeypatch.setattr(
        api_utils,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.example"),
    )
    monkeypatch.setattr(api_utils, "service_token", lambda: "token")
    monkeypatch.setattr(api_utils.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())


@pytest.mark.asyncio
async def test_fetch_run_artifacts_retries_transient_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeAsyncClient(
        [
            FakeResponse(500, {}),
            FakeResponse(200, {"artifacts": [{"id": "artifact-1"}]}),
        ]
    )
    _patch_client(monkeypatch, client)

    artifacts = await api_utils.fetch_run_artifacts("run-1")

    assert artifacts == [{"id": "artifact-1"}]
    assert client.calls == 2


@pytest.mark.asyncio
async def test_fetch_flow_attachments_retries_transient_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeAsyncClient(
        [
            FakeResponse(503, {}),
            FakeResponse(200, [{"filename": "scripts/test.py", "content": "print('ok')"}]),
        ]
    )
    _patch_client(monkeypatch, client)

    attachments = await api_utils.fetch_flow_attachments("flow-1")

    assert attachments == [{"filename": "scripts/test.py", "content": "print('ok')"}]
    assert client.calls == 2


@pytest.mark.asyncio
async def test_fetch_run_attachments_retries_transient_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeAsyncClient(
        [
            FakeResponse(429, {}),
            FakeResponse(200, [{"filename": "inventory.yml", "content": "devices: []"}]),
        ]
    )
    _patch_client(monkeypatch, client)

    attachments = await api_utils.fetch_run_attachments("run-1")

    assert attachments == [{"filename": "inventory.yml", "content": "devices: []"}]
    assert client.calls == 2


@pytest.mark.asyncio
async def test_fetch_run_artifacts_returns_empty_for_unexpected_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeAsyncClient([FakeResponse(200, {"artifacts": {"id": "artifact-1"}})])
    _patch_client(monkeypatch, client)

    assert await api_utils.fetch_run_artifacts("run-1") == []


class _PostRecorder:
    """An httpx client stand-in that keeps what was posted."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, object]]] = []

    async def __aenter__(self) -> "_PostRecorder":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def post(self, url: str, *, json: dict[str, object], **_kwargs: object) -> FakeResponse:
        self.posts.append((url, json))
        return FakeResponse(200, {})


@pytest.mark.asyncio
async def test_heartbeat_reports_the_build_and_the_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API compares these with its own to spot a worker out of step."""
    client = _PostRecorder()
    monkeypatch.setattr(
        api_utils,
        "get_settings",
        lambda: SimpleNamespace(api_base_url="http://api.example"),
    )
    monkeypatch.setattr(api_utils, "service_token", lambda: "token")
    monkeypatch.setattr(api_utils.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(
        api_utils,
        "get_build_info",
        lambda: SimpleNamespace(version="1.4.0", commit="aaaa111", build_date="2026-11-21"),
    )
    monkeypatch.setattr(
        api_utils,
        "list_handler_types",
        lambda: [SimpleNamespace(handler_id="tf.plan"), SimpleNamespace(handler_id="shell.run")],
    )

    await api_utils.post_worker_heartbeat("w-1", "hegemony-host-w-1", ["containers"])

    assert client.posts == [
        (
            "/internal/workers/heartbeat",
            {
                "worker_id": "w-1",
                "host_task_queue": "hegemony-host-w-1",
                "capabilities": ["containers"],
                "version": "1.4.0",
                "build_commit": "aaaa111",
                "handlers": ["shell.run", "tf.plan"],
            },
        )
    ]


@pytest.mark.asyncio
async def test_async_headers_are_built_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A login, or a wait for another thread's login, must not hold up the loop."""
    import threading

    threads: list[str] = []

    def headers() -> dict[str, str]:
        threads.append(threading.current_thread().name)
        return {"Authorization": "Bearer t"}

    monkeypatch.setattr(api_utils, "get_internal_headers", headers)
    assert await api_utils.get_internal_headers_async() == {"Authorization": "Bearer t"}
    assert threads[0] != threading.current_thread().name


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "delete"])
async def test_retry_helpers_retry_a_transient_login_failure(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    from packages.core.service_auth import ServiceLoginError

    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    calls = 0

    async def request(*args: object, **kwargs: object) -> FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServiceLoginError("The last Keycloak login failed; retrying shortly")
        return FakeResponse(200, {})

    client = SimpleNamespace(get=request, delete=request)
    helper = (
        api_utils._get_with_transient_retries
        if method == "get"
        else api_utils._delete_with_transient_retries
    )
    response = await helper(client, "/internal/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert response.status_code == 200
    assert calls == 2


@pytest.mark.asyncio
async def test_retry_helpers_do_not_retry_a_refused_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.core.service_auth import ServiceLoginError

    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    calls = 0

    async def request(*args: object, **kwargs: object) -> FakeResponse:
        nonlocal calls
        calls += 1
        raise ServiceLoginError("refused", transient=False)

    with pytest.raises(ServiceLoginError):
        await api_utils._delete_with_transient_retries(
            SimpleNamespace(delete=request),  # type: ignore[arg-type]
            "/internal/x",
            headers={},
            timeout=1,
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_helpers_fetch_the_token_inside_each_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without headers, a login that fails while Keycloak is briefly down is retried."""
    from packages.core.service_auth import ServiceLoginError

    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    logins = 0

    async def headers() -> dict[str, str]:
        nonlocal logins
        logins += 1
        if logins == 1:
            raise ServiceLoginError("Keycloak cannot be reached: ConnectError")
        return {"Authorization": "Bearer t"}

    monkeypatch.setattr(api_utils, "get_internal_headers_async", headers)
    sent: list[dict[str, str]] = []

    async def get(url: str, *, headers: dict[str, str], timeout: float) -> FakeResponse:
        sent.append(headers)
        return FakeResponse(200, {})

    response = await api_utils._get_with_transient_retries(
        SimpleNamespace(get=get),  # type: ignore[arg-type]
        "/internal/x",
        timeout=1,
    )
    assert response.status_code == 200
    assert sent == [{"Authorization": "Bearer t"}]
    assert logins == 2


class _UploadClient:
    def __init__(self, posts: list[str]) -> None:
        self.posts = posts

    async def __aenter__(self) -> "_UploadClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def post(self, url: str, **kwargs: object) -> FakeResponse:
        self.posts.append(url)
        return FakeResponse(201, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [True, False])
async def test_artifact_upload_and_a_failed_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path, transient: bool
) -> None:
    """A transient login failure is retried; a refused credential returns False at once."""
    from packages.core.service_auth import ServiceLoginError

    artifact = tmp_path / "report.bin"
    artifact.write_bytes(b"data")
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        api_utils, "get_settings", lambda: SimpleNamespace(api_base_url="http://api.example")
    )
    posts: list[str] = []
    monkeypatch.setattr(api_utils.httpx, "AsyncClient", lambda **kwargs: _UploadClient(posts))
    logins = 0

    async def headers() -> dict[str, str]:
        nonlocal logins
        logins += 1
        if logins == 1:
            raise ServiceLoginError("login failed", transient=transient)
        return {"Authorization": "Bearer t"}

    monkeypatch.setattr(api_utils, "get_internal_headers_async", headers)
    uploaded = await api_utils.upload_binary_artifact(
        run_id="run-1", file_path=str(artifact), name="report.bin"
    )
    assert uploaded is transient
    assert logins == (2 if transient else 1)
    assert posts == (["/internal/runs/run-1/artifacts/upload"] if transient else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [True, False])
async def test_child_run_cancel_stays_best_effort_when_the_login_fails(
    monkeypatch: pytest.MonkeyPatch, transient: bool
) -> None:
    """A failed service login makes the cancel return False, not raise."""
    from packages.core.service_auth import ServiceLoginError

    def refuse() -> str:
        raise ServiceLoginError("no login", transient=transient)

    client = FakeAsyncClient([])
    client.post = client.get  # type: ignore[method-assign]
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(api_utils, "service_token", refuse)

    assert await api_utils.cancel_internal_run("run-1") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post", "delete"])
async def test_retry_helpers_log_in_again_after_a_refused_token(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A 401 for this service's own token drops it and sends the request once more."""
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    tokens = iter(["old", "new"])
    monkeypatch.setattr(api_utils, "service_token", lambda: next(tokens))
    dropped: list[str] = []

    def discard(refused: str) -> bool:
        dropped.append(refused)
        return True

    monkeypatch.setattr(api_utils, "discard_refused_token", discard)
    sent: list[str] = []

    async def request(url: str, **kwargs: object) -> FakeResponse:
        authorization = kwargs["headers"]["Authorization"]  # type: ignore[index]
        sent.append(authorization)
        return FakeResponse(401 if authorization == "Bearer old" else 200, {})

    client = SimpleNamespace(get=request, post=request, delete=request)
    helper = {
        "get": api_utils._get_with_transient_retries,
        "post": api_utils._post_json_with_transient_retries,
        "delete": api_utils._delete_with_transient_retries,
    }[method]
    response = await helper(client, "/internal/x", timeout=1)  # type: ignore[arg-type]
    assert response.status_code == 200
    assert sent == ["Bearer old", "Bearer new"]
    assert dropped == ["old"]


@pytest.mark.asyncio
async def test_retry_helpers_return_a_401_for_headers_the_caller_gave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def get(url: str, **kwargs: object) -> FakeResponse:
        nonlocal calls
        calls += 1
        return FakeResponse(401, {})

    response = await api_utils._get_with_transient_retries(
        SimpleNamespace(get=get),  # type: ignore[arg-type]
        "/internal/x",
        headers={"Authorization": "Bearer theirs"},
        timeout=1,
    )
    assert response.status_code == 401
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post", "delete"])
async def test_retry_helpers_log_in_again_once_per_window_on_a_persistent_401(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """With the real login: an API that refuses every new token costs one re-login
    per RETRY_SECONDS, and no request is sent more than twice."""
    from packages.core import service_auth
    from tests.fake_keycloak import install_fake_keycloak

    keycloak = install_fake_keycloak(monkeypatch)
    try:
        sent: list[str] = []

        async def request(url: str, **kwargs: object) -> FakeResponse:
            sent.append(kwargs["headers"]["Authorization"])  # type: ignore[index]
            return FakeResponse(401, {})

        client = SimpleNamespace(get=request, post=request, delete=request)
        helper = {
            "get": api_utils._get_with_transient_retries,
            "post": api_utils._post_json_with_transient_retries,
            "delete": api_utils._delete_with_transient_retries,
        }[method]
        for _ in range(6):
            response = await helper(client, "/internal/x", timeout=1)  # type: ignore[arg-type]
            assert response.status_code == 401
        assert len(keycloak.calls) == 2
        assert sent == ["Bearer token-1", "Bearer token-2"] + ["Bearer token-2"] * 5

        keycloak.clock.now += service_auth.RETRY_SECONDS
        sent.clear()
        await helper(client, "/internal/x", timeout=1)  # type: ignore[arg-type]
        assert len(keycloak.calls) == 3
        assert sent == ["Bearer token-2", "Bearer token-3"]
    finally:
        service_auth.reset_service_token()


@pytest.mark.asyncio
async def test_retry_helpers_still_recover_from_a_key_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.core import service_auth
    from tests.fake_keycloak import install_fake_keycloak

    keycloak = install_fake_keycloak(monkeypatch)
    try:
        sent: list[str] = []

        async def get(url: str, **kwargs: object) -> FakeResponse:
            authorization = kwargs["headers"]["Authorization"]  # type: ignore[index]
            sent.append(authorization)
            return FakeResponse(401 if authorization == "Bearer token-1" else 200, {})

        response = await api_utils._get_with_transient_retries(
            SimpleNamespace(get=get),  # type: ignore[arg-type]
            "/internal/x",
            timeout=1,
        )
        assert response.status_code == 200
        assert sent == ["Bearer token-1", "Bearer token-2"]
        assert len(keycloak.calls) == 2
    finally:
        service_auth.reset_service_token()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "delete"])
async def test_every_attempt_of_a_write_carries_one_idempotency_key(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A retried write keeps its key, so an attempt whose answer was lost is not applied twice."""
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    keys: list[str] = []

    async def request(url: str, **kwargs: object) -> FakeResponse:
        keys.append(kwargs["headers"]["Idempotency-Key"])  # type: ignore[index]
        return FakeResponse(503 if len(keys) < 3 else 200, {})

    helper = (
        api_utils._post_json_with_transient_retries
        if method == "post"
        else api_utils._delete_with_transient_retries
    )
    client = SimpleNamespace(post=request, delete=request)
    await helper(client, "/internal/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert len(keys) == 3 and len(set(keys)) == 1

    keys.clear()
    await helper(client, "/internal/x", headers={}, timeout=1, idempotency_key="named")  # type: ignore[arg-type]
    assert set(keys) == {"named"}


@pytest.mark.asyncio
async def test_two_calls_of_a_write_get_different_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    keys: list[str] = []

    async def post(url: str, **kwargs: object) -> FakeResponse:
        keys.append(kwargs["headers"]["Idempotency-Key"])  # type: ignore[index]
        return FakeResponse(200, {})

    client = SimpleNamespace(post=post)
    await api_utils._post_json_with_transient_retries(client, "/x", headers={}, timeout=1)  # type: ignore[arg-type]
    await api_utils._post_json_with_transient_retries(client, "/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert len(set(keys)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "delete"])
async def test_a_write_waits_while_its_first_request_is_processed(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """An in-progress 503 is asked again past the usual four attempts, for the first answer."""
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(api_utils.asyncio, "sleep", sleep)
    busy = {"Retry-After": "1", "Idempotent-In-Progress": "true"}
    calls: list[str] = []

    async def request(url: str, **kwargs: object) -> FakeResponse:
        calls.append(kwargs["headers"]["Idempotency-Key"])  # type: ignore[index]
        return FakeResponse(503, {}, busy) if len(calls) < 8 else FakeResponse(201, {"ok": 1})

    helper = (
        api_utils._post_json_with_transient_retries
        if method == "post"
        else api_utils._delete_with_transient_retries
    )
    client = SimpleNamespace(post=request, delete=request)
    response = await helper(client, "/internal/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert response.status_code == 201
    assert len(calls) == 8 and len(set(calls)) == 1
    assert sleeps == [1.0] * 7


@pytest.mark.asyncio
async def test_the_wait_for_a_first_request_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(api_utils, "_IN_PROGRESS_WAIT_SECONDS", 0.0)
    busy = {"Idempotent-In-Progress": "true"}

    async def post(url: str, **kwargs: object) -> FakeResponse:
        return FakeResponse(503, {}, busy)

    client = SimpleNamespace(post=post)
    response = await api_utils._post_json_with_transient_retries(
        client,  # type: ignore[arg-type]
        "/x",
        headers={},
        timeout=1,
    )
    assert response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post", "delete"])
@pytest.mark.parametrize(
    ("status", "retry_after", "waits"),
    [
        (429, "7", [7.0]),
        (429, "0", [1.0]),
        (429, "Wed, 21 Oct 9999999999 07:28:00 GMT", [1.0]),
        (429, None, [1.0]),
        (429, "9" * 400, []),
        (429, "3600", []),  # too long to sit out: the 429 is the answer
        (503, "7", [1.0]),  # an outage keeps the usual back-off
    ],
)
async def test_a_rate_limited_call_waits_as_asked(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    status: int,
    retry_after: str | None,
    waits: list[float],
) -> None:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(api_utils.asyncio, "sleep", sleep)
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    answers = [FakeResponse(status, {}, headers), FakeResponse(200, {})]

    async def request(url: str, **kwargs: object) -> FakeResponse:
        return answers.pop(0)

    helper = {
        "get": api_utils._get_with_transient_retries,
        "post": api_utils._post_json_with_transient_retries,
        "delete": api_utils._delete_with_transient_retries,
    }[method]
    client = SimpleNamespace(**{method: request})
    response = await helper(client, "/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert response.status_code == (200 if waits else 429)
    assert sleeps == waits


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "delete"])
async def test_an_ordinary_503_after_the_wait_is_still_retried(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """In-progress, then an ordinary 503, then 201: the transient retry still applies."""
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    answers = [
        FakeResponse(503, {}, {"Idempotent-In-Progress": "true"}),
        FakeResponse(503, {}),
        FakeResponse(201, {"ok": 1}),
    ]

    async def request(url: str, **kwargs: object) -> FakeResponse:
        return answers.pop(0)

    helper = (
        api_utils._post_json_with_transient_retries
        if method == "post"
        else api_utils._delete_with_transient_retries
    )
    client = SimpleNamespace(post=request, delete=request)
    response = await helper(client, "/internal/x", headers={}, timeout=1)  # type: ignore[arg-type]
    assert response.status_code == 201


def _patch_archive_server(monkeypatch: pytest.MonkeyPatch, answers: list) -> list[int]:
    """Serve a run source archive from ``answers``, one (status, body, sha) per request.

    A fourth item in an answer is its ``Retry-After``.
    """
    import httpx

    real_client = httpx.AsyncClient
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status, body, sha, *retry_after = answers[len(seen)]
        seen.append(status)
        headers = {} if sha is None else {"X-Hegemony-Sha256": sha}
        if retry_after:
            headers["Retry-After"] = retry_after[0]
        return httpx.Response(status, content=body, headers=headers)

    monkeypatch.setattr(
        api_utils, "get_settings", lambda: SimpleNamespace(api_base_url="http://api.example")
    )
    monkeypatch.setattr(api_utils, "internal_auth", lambda: None)
    monkeypatch.setattr(api_utils.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(
        api_utils.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    return seen


@pytest.mark.asyncio
async def test_run_source_download_retries_a_transient_status_and_checks_the_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import hashlib

    body = b"tar bytes"
    sha = hashlib.sha256(body).hexdigest()
    seen = _patch_archive_server(monkeypatch, [(503, b"", ""), (200, body, sha)])
    dest = tmp_path / "source.tar"

    assert await api_utils.download_run_source("run", "src", dest) == sha
    assert dest.read_bytes() == body
    assert seen == [503, 200]


@pytest.mark.asyncio
async def test_run_source_download_waits_as_long_as_a_rate_limit_asks(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import hashlib

    body = b"tar bytes"
    sha = hashlib.sha256(body).hexdigest()
    seen = _patch_archive_server(monkeypatch, [(429, b"", None, "7"), (200, body, sha)])
    sleep = AsyncMock()
    monkeypatch.setattr(api_utils.asyncio, "sleep", sleep)

    assert await api_utils.download_run_source("run", "src", tmp_path / "source.tar") == sha
    assert seen == [429, 200]
    sleep.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_run_source_download_gives_up_when_a_rate_limit_asks_too_long(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import httpx

    seen = _patch_archive_server(monkeypatch, [(429, b"", None, "3600")])

    with pytest.raises(httpx.HTTPStatusError):
        await api_utils.download_run_source("run", "src", tmp_path / "source.tar")
    assert seen == [429]


@pytest.mark.asyncio
async def test_run_source_download_outlasts_the_pause_after_a_refused_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import hashlib

    from packages.core.service_auth import ServiceLoginError

    body = b"tar bytes"
    sha = hashlib.sha256(body).hexdigest()
    _patch_archive_server(monkeypatch, [(200, body, sha)])
    sleep = AsyncMock()
    monkeypatch.setattr(api_utils.asyncio, "sleep", sleep)
    logins = 0

    def auth() -> None:
        nonlocal logins
        logins += 1
        if logins == 1:
            raise ServiceLoginError("rate limited", transient=True, retry_after=20.0)

    monkeypatch.setattr(api_utils, "internal_auth", auth)

    assert await api_utils.download_run_source("run", "src", tmp_path / "source.tar") == sha
    sleep.assert_awaited_once_with(20.0)


@pytest.mark.asyncio
async def test_run_source_download_refuses_an_archive_with_another_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen = _patch_archive_server(monkeypatch, [(200, b"tampered", "0" * 64)])
    dest = tmp_path / "source.tar"

    with pytest.raises(api_utils.RunSourceDownloadError):
        await api_utils.download_run_source("run", "src", dest)
    assert not dest.exists()
    assert seen == [200]


@pytest.mark.asyncio
async def test_run_source_download_refuses_an_archive_without_a_sha(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    seen = _patch_archive_server(monkeypatch, [(200, b"anything", None)])
    dest = tmp_path / "source.tar"

    with pytest.raises(api_utils.RunSourceDownloadError, match="without a checksum"):
        await api_utils.download_run_source("run", "src", dest)
    assert not dest.exists()
    assert seen == [200]
