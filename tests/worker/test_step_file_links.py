# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The worker's ``open_file_download`` service: a step's download link to a stored file.

The internal API is a mock transport that records the requests: what the
worker asks for, that the link's token is redacted before the handler gets
it, that the link is revoked when the handler is done, and how the API's
refusals reach the handler.
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from apps.worker import api_utils
from apps.worker.secret_registry import (
    bind_step_secrets,
    current_step_secrets,
    redact_text,
    reset_step_secrets,
)
from apps.worker.step_handlers import file_links
from apps.worker.step_handlers.services import WorkerHandlerServices
from apps.worker.step_run_context import StepRunBinding, bind_step_run, reset_step_run
from packages.core import get_settings

FILE_ID = "0c7f1ee3-d824-4dea-9c07-bd44e5fe188b"
TOKEN = "hgm_run_Zm9vYmFyYmF6cXV4LTAxMjM0NTY3ODlfYWJjZGVmZ2hpag"
LINK_ID = "5d0f2a53-7c1b-4f0a-9f0e-2f7f0c8f6a11"
FILENAME = "cat9k_iosxe.17.09.05.SPA.bin"
PATH = f"/dl/{TOKEN}/{FILENAME}"
GRANT = {
    "token_id": LINK_ID,
    "path": PATH,
    "url": f"https://hegemony.example.com/api{PATH}",
    "file_id": FILE_ID,
    "filename": FILENAME,
    "size_bytes": 1024,
    "sha256": "ab" * 32,
    "md5": "cd" * 16,
    "expires_at": "2026-11-12T12:10:00+00:00",
}


@pytest.fixture
def step() -> Iterator[None]:
    """A running step with its redaction registry."""
    step_token: contextvars.Token[StepRunBinding | None] = bind_step_run(
        StepRunBinding(
            run_id="run-1",
            step_run_id="sr-1",
            attempt=1,
            step_id="stage",
            handler="netcli.file_download",
        )
    )
    secrets_token = bind_step_secrets()
    try:
        yield
    finally:
        reset_step_secrets(secrets_token)
        reset_step_run(step_token)


#: The pauses the retries asked for, in the order they were asked.
pauses: list[float] = []


@pytest.fixture(autouse=True)
def _reset_pauses() -> None:
    pauses.clear()


def _api(monkeypatch, answer: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    """Route the module's API client to ``answer``; returns the requests it saw."""
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def _client(**kwargs):
        return real_client(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(file_links.httpx, "AsyncClient", _client)

    async def _no_wait(seconds: float) -> None:
        pauses.append(seconds)

    # The calls are retried with a growing pause; the tests do not wait for it.
    monkeypatch.setattr(api_utils.asyncio, "sleep", _no_wait)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000/")
    return seen


def _grant_then_revoke(request: httpx.Request) -> httpx.Response:
    if request.method == "DELETE":
        return httpx.Response(204)
    return httpx.Response(200, json=GRANT)


@pytest.mark.asyncio
async def test_a_step_gets_a_link_and_it_is_revoked_when_the_step_is_done_with_it(
    monkeypatch, step
):
    seen = _api(monkeypatch, _grant_then_revoke)

    async with WorkerHandlerServices().open_file_download(
        f" {FILE_ID} ", ttl_seconds=300
    ) as download:
        assert [request.method for request in seen] == ["POST"]
        assert download.file_id == FILE_ID
        assert download.filename == FILENAME
        assert download.size_bytes == 1024
        assert download.sha256 == "ab" * 32
        assert download.md5 == "cd" * 16
        assert download.url == f"https://hegemony.example.com/api{PATH}"
        # The same link as the worker itself reaches it.
        assert download.worker_url == f"http://api:8000{PATH}"
        assert download.expires_at == "2026-11-12T12:10:00+00:00"

    issue, revoke = seen
    assert issue.url.path == "/internal/runs/run-1/file-links"
    assert json.loads(issue.content) == {
        "step_run_id": "sr-1",
        "file_id": FILE_ID,
        "ttl_seconds": 300,
    }
    assert (revoke.method, revoke.url.path) == (
        "DELETE",
        f"/internal/runs/run-1/file-links/{LINK_ID}",
    )


@pytest.mark.asyncio
async def test_the_links_token_is_redacted_from_what_the_step_reports(monkeypatch, step):
    _api(monkeypatch, _grant_then_revoke)

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        secrets = current_step_secrets() or set()
        echoed = f"copy {download.url} flash:{FILENAME}"

        assert TOKEN in secrets
        assert TOKEN not in redact_text(echoed, secrets)
        assert TOKEN not in repr(download)


@pytest.mark.asyncio
async def test_the_link_is_revoked_when_the_handler_fails(monkeypatch, step):
    seen = _api(monkeypatch, _grant_then_revoke)

    with pytest.raises(RuntimeError, match="device unreachable"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            raise RuntimeError("device unreachable")

    assert [request.method for request in seen] == ["POST", "DELETE"]


@pytest.mark.asyncio
async def test_a_failed_revocation_does_not_fail_the_step(monkeypatch, step):
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json=GRANT)

    _api(monkeypatch, answer)

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        assert download.filename == FILENAME


@pytest.mark.asyncio
async def test_without_an_external_address_the_link_has_no_target_url(monkeypatch, step):
    _api(
        monkeypatch,
        lambda request: (
            httpx.Response(204)
            if request.method == "DELETE"
            else httpx.Response(200, json={**GRANT, "url": None, "md5": None})
        ),
    )

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        assert download.url == ""
        assert download.md5 is None
        assert download.worker_url == f"http://api:8000{PATH}"


@pytest.mark.asyncio
async def test_outside_a_step_the_service_is_not_available(monkeypatch):
    seen = _api(monkeypatch, _grant_then_revoke)

    with pytest.raises(RuntimeError, match="only available while a step runs"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass

    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_id", "ttl_seconds", "match"),
    [
        ("not-a-uuid", 600, "file_id must be the id"),
        (FILE_ID, "600", "ttl_seconds must be a whole number"),
        (FILE_ID, True, "ttl_seconds must be a whole number"),
    ],
)
async def test_a_malformed_request_is_refused_before_the_api_is_asked(
    monkeypatch, step, file_id, ttl_seconds, match
):
    seen = _api(monkeypatch, _grant_then_revoke)

    with pytest.raises(ValueError, match=match):
        async with WorkerHandlerServices().open_file_download(file_id, ttl_seconds=ttl_seconds):
            pass

    assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "detail", "error"),
    [
        (404, f"No file {FILE_ID} in the run's organization's file repositories", LookupError),
        (422, "body.ttl_seconds: Input should be less than or equal to 3600", ValueError),
        (409, "The step is not running", RuntimeError),
        (404, "Run not found", RuntimeError),
        (404, "Step run not found in this run", RuntimeError),
    ],
)
async def test_the_apis_refusals_become_the_sdks_errors(monkeypatch, step, status, detail, error):
    seen = _api(monkeypatch, lambda request: httpx.Response(status, json={"detail": detail}))

    with pytest.raises(error, match=detail.split(" ", 1)[0]):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass

    # Nothing was issued, so nothing is revoked.
    assert [request.method for request in seen] == ["POST"]


@pytest.mark.asyncio
async def test_an_unreachable_api_is_a_runtime_error(monkeypatch, step):
    def answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _api(monkeypatch, answer)

    with pytest.raises(RuntimeError, match="could not be requested"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass


@pytest.mark.asyncio
async def test_an_answer_without_a_download_path_is_a_runtime_error(monkeypatch, step):
    _api(monkeypatch, lambda request: httpx.Response(200, json={**GRANT, "path": "/dl/"}))

    with pytest.raises(RuntimeError, match="without a download path"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass


@pytest.mark.asyncio
async def test_a_link_whose_answer_cannot_be_read_is_revoked_not_left_to_expire(monkeypatch, step):
    seen = _api(
        monkeypatch,
        lambda request: (
            httpx.Response(204)
            if request.method == "DELETE"
            else httpx.Response(200, json={**GRANT, "size_bytes": "a lot"})
        ),
    )

    with pytest.raises(RuntimeError, match="unexpected body"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass

    assert [request.method for request in seen] == ["POST", "DELETE"]
    assert seen[1].url.path == f"/internal/runs/run-1/file-links/{LINK_ID}"
    # The token was registered before the body was read any further.
    assert TOKEN in (current_step_secrets() or set())


@pytest.mark.asyncio
async def test_a_transient_failure_of_the_link_request_is_retried(monkeypatch, step):
    answers = iter([httpx.Response(503), httpx.Response(429), httpx.Response(200, json=GRANT)])

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204) if request.method == "DELETE" else next(answers)

    seen = _api(monkeypatch, answer)

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        assert download.filename == FILENAME

    assert [request.method for request in seen] == ["POST", "POST", "POST", "DELETE"]
    assert pauses == [1, 2]


@pytest.mark.asyncio
async def test_a_link_request_that_keeps_failing_gives_up_after_four_attempts(monkeypatch, step):
    seen = _api(monkeypatch, lambda request: httpx.Response(503, json={"detail": "starting"}))

    with pytest.raises(RuntimeError, match="refused"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass

    assert [request.method for request in seen] == ["POST"] * 4
    assert pauses == [1, 2, 4]


@pytest.mark.asyncio
async def test_a_transient_failure_of_the_revocation_is_retried(monkeypatch, step):
    revocations = iter([httpx.Response(502), httpx.Response(204)])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return next(revocations)
        return httpx.Response(200, json=GRANT)

    seen = _api(monkeypatch, answer)

    async with WorkerHandlerServices().open_file_download(FILE_ID):
        pass

    assert [request.method for request in seen] == ["POST", "DELETE", "DELETE"]


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried(monkeypatch, step):
    seen = _api(
        monkeypatch,
        lambda request: httpx.Response(409, json={"detail": "The step is not running"}),
    )

    with pytest.raises(RuntimeError, match="not running"):
        async with WorkerHandlerServices().open_file_download(FILE_ID):
            pass

    assert [request.method for request in seen] == ["POST"]
    assert pauses == []


@pytest.mark.asyncio
async def test_a_step_names_the_file_by_repository_and_path_and_gets_its_place_and_metadata(
    monkeypatch, step
):
    grant = {
        **GRANT,
        "repository": "Firmware",
        "repository_id": "7a1c0f3e-0b6e-4a52-9d1e-0b9d3f6f2a10",
        "file_path": f"iosxe/{FILENAME}",
        "folder": "iosxe",
        "content_type": "application/octet-stream",
        "sha512": "ef" * 64,
        "metadata": {"version": "17.9.5"},
        "tags": {"role": "firmware"},
        "attributes": {"version": "17.9.5"},
    }

    def _answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=grant)

    seen = _api(monkeypatch, _answer)

    async with WorkerHandlerServices().open_file_download(
        repository=" Firmware ", path=f"iosxe/{FILENAME}"
    ) as download:
        assert download.repository == "Firmware"
        assert download.repository_id == grant["repository_id"]
        assert download.path == f"iosxe/{FILENAME}"
        assert download.folder == "iosxe"
        assert download.content_type == "application/octet-stream"
        assert download.sha512 == "ef" * 64
        assert download.metadata == {"version": "17.9.5"}
        assert download.tags == {"role": "firmware"}
        assert download.attributes == {"version": "17.9.5"}

    assert json.loads(seen[0].content) == {
        "step_run_id": "sr-1",
        "repository": "Firmware",
        "path": f"iosxe/{FILENAME}",
        "ttl_seconds": 600,
    }


@pytest.mark.asyncio
async def test_an_older_api_answer_still_gives_the_file_its_name_as_its_path(monkeypatch, step):
    _api(monkeypatch, _grant_then_revoke)

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        assert download.path == FILENAME
        assert download.repository == ""
        assert download.metadata == {}
        assert (download.tags, download.attributes) == ({}, {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "naming",
    [
        {},
        {"repository": "Firmware"},
        {"path": "a.bin"},
        {"repository": " ", "path": "a.bin"},
        {"file_id": FILE_ID, "repository": "Firmware", "path": "a.bin"},
    ],
)
async def test_the_file_is_named_by_id_or_by_repository_and_path(monkeypatch, step, naming):
    seen = _api(monkeypatch, _grant_then_revoke)

    with pytest.raises(ValueError):
        async with WorkerHandlerServices().open_file_download(**naming):
            pass

    assert seen == []


@pytest.mark.asyncio
async def test_an_api_before_tags_gives_its_metadata_as_the_attributes(monkeypatch, step):
    """An API older than tags sends only ``metadata``; it stands for the attributes."""
    grant = {**GRANT, "metadata": {"version": "17.6.1"}}

    def _answer(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=grant)

    _api(monkeypatch, _answer)

    async with WorkerHandlerServices().open_file_download(FILE_ID) as download:
        assert download.attributes == {"version": "17.6.1"}
        assert download.tags == {}


# ── Links for a file-repository source's pinned files ────────────────────────

SECOND_ID = "7a1c2e33-1d2f-4c55-8f0e-0d4b1f2a3c44"
SECOND_TOKEN = "hgm_run_c2Vjb25kLXRva2VuLWZvci10aGUtc2Vjb25kLWZpbGUtMDEy"
SECOND_LINK_ID = "6e1f3b64-8d2c-4a1b-9e0f-3a8f1d9e7b22"
PINNED = [
    {"id": FILE_ID, "path": FILENAME, "size_bytes": 1024, "sha256": "ab" * 32},
    {"id": SECOND_ID, "path": "17.9/b.bin", "size_bytes": 4, "sha256": "ef" * 32},
]


def _grant_each(request: httpx.Request) -> httpx.Response:
    """Grant a link for whichever file is asked; revoke any."""
    if request.method == "DELETE":
        return httpx.Response(204)
    if json.loads(request.content)["file_id"] == SECOND_ID:
        path = f"/dl/{SECOND_TOKEN}/b.bin"
        return httpx.Response(
            200,
            json={
                **GRANT,
                "token_id": SECOND_LINK_ID,
                "path": path,
                "file_id": SECOND_ID,
                "filename": "b.bin",
                "size_bytes": 4,
                "sha256": "ef" * 32,
            },
        )
    return httpx.Response(200, json=GRANT)


@pytest.mark.asyncio
async def test_a_sources_files_get_links_on_the_address_containers_reach_the_api_at(
    monkeypatch, step
):
    seen = _api(monkeypatch, _grant_each)
    monkeypatch.setattr(get_settings(), "sandbox_api_base_url", "http://10.0.0.5:8000/")

    async with WorkerHandlerServices().open_source_links(PINNED, ttl_seconds=900) as links:
        assert [(link.path, link.url) for link in links.links] == [
            (FILENAME, f"http://10.0.0.5:8000{PATH}"),
            ("17.9/b.bin", f"http://10.0.0.5:8000/dl/{SECOND_TOKEN}/b.bin"),
        ]
        assert [link.sha256 for link in links.links] == ["ab" * 32, "ef" * 32]
        # An address needs no /etc/hosts entry.
        assert links.extra_hosts == {}
        # Both tokens are secrets of the step before the handler sees a link.
        assert {TOKEN, SECOND_TOKEN} <= (current_step_secrets() or set())
        assert TOKEN not in repr(links)
        assert [json.loads(r.content)["ttl_seconds"] for r in seen] == [900, 900]

    assert sorted(r.url.path for r in seen if r.method == "DELETE") == sorted(
        [
            f"/internal/runs/run-1/file-links/{LINK_ID}",
            f"/internal/runs/run-1/file-links/{SECOND_LINK_ID}",
        ]
    )


@pytest.mark.asyncio
async def test_a_file_that_changed_since_the_run_started_fails_and_its_links_are_revoked(
    monkeypatch, step
):
    seen = _api(monkeypatch, _grant_each)
    changed = [PINNED[0], {**PINNED[1], "sha256": "00" * 32}]

    with pytest.raises(RuntimeError, match="changed since the run started"):
        async with WorkerHandlerServices().open_source_links(changed):
            pytest.fail("no links for a run whose files changed")

    # The links already issued, the changed file's included, are revoked.
    assert len([r for r in seen if r.method == "DELETE"]) == 2


@pytest.mark.asyncio
async def test_a_pinned_file_that_is_gone_is_a_runtime_error(monkeypatch, step):
    _api(monkeypatch, lambda request: httpx.Response(404, json={"detail": "No file x"}))

    with pytest.raises(RuntimeError, match="no longer in its repository"):
        async with WorkerHandlerServices().open_source_links(PINNED[:1]):
            pytest.fail("no link for a deleted file")


@pytest.mark.parametrize(
    "entry",
    [{"id": "not-a-uuid", "path": "a", "sha256": "ab"}, {"id": FILE_ID, "sha256": "ab"}, "x"],
)
@pytest.mark.asyncio
async def test_a_malformed_pinned_file_is_refused_before_the_api_is_asked(monkeypatch, step, entry):
    seen = _api(monkeypatch, _grant_each)

    with pytest.raises(ValueError):
        async with WorkerHandlerServices().open_source_links([entry]):
            pass
    assert seen == []
