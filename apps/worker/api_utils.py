# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared utilities for worker-to-API communication.

Common functions used across handler modules for internal API calls.
"""

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from packages.core.retry_after import MAX_RETRY_AFTER_SECONDS, rate_limit_wait
from packages.core.service_auth import (
    ServiceAuth,
    ServiceLoginError,
    discard_refused_token,
    service_token,
)
from packages.core.settings import get_settings
from packages.core.step_handlers.registry import list_handler_types
from packages.core.version import get_build_info

logger = logging.getLogger(__name__)

_API_TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
_API_RETRY_ATTEMPTS = 4
_API_RETRY_MAX_DELAY_SECONDS = 8
#: How long a keyed write waits while the API answers that the first request
#: with its key is still processed (503 with ``Idempotent-In-Progress``). Its
#: answer is wanted, not a new write: a long first request (an inventory sync)
#: keeps renewing its claim, and giving up early would make the caller treat
#: an applied write as failed.
_IN_PROGRESS_WAIT_SECONDS = 300.0
_IN_PROGRESS_MAX_DELAY_SECONDS = 5.0


def _in_progress(response: httpx.Response) -> bool:
    headers = getattr(response, "headers", None) or {}
    return (
        response.status_code == 503
        and str(headers.get("Idempotent-In-Progress", "")).lower() == "true"
    )


def _backoff(attempt: int) -> float:
    """Seconds before the attempt after ``attempt``, when the API asks for no wait."""
    return float(min(2**attempt, _API_RETRY_MAX_DELAY_SECONDS))


async def _wait_for_first_request(
    attempt: Callable[[], Awaitable[httpx.Response]], response: httpx.Response
) -> httpx.Response:
    """Repeat a keyed write while its first request is still processed, up to a bound."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IN_PROGRESS_WAIT_SECONDS
    while _in_progress(response) and loop.time() < deadline:
        try:
            delay = float(response.headers.get("Retry-After", "1"))
        except ValueError:
            delay = 1.0
        await asyncio.sleep(min(max(delay, 0.1), _IN_PROGRESS_MAX_DELAY_SECONDS))
        try:
            response = await attempt()
        except ServiceLoginError as exc:
            if not exc.transient:
                raise
        except httpx.HTTPError:
            pass  # the next try may get through; the last answer stands
    return response


def get_internal_headers() -> dict[str, str]:
    """Headers for the API's internal routes: this service's own Keycloak token.

    ``Authorization: Bearer`` with the access token of this process's client
    (the worker's, or the scheduler's once it called ``set_service_kind``),
    renewed as it nears expiry (:mod:`packages.core.service_auth`). Empty when
    authentication is off. Raises ``ServiceLoginError`` when no token can be
    had, so the call fails instead of reaching the API without credentials.
    """
    token = service_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


async def get_internal_headers_async() -> dict[str, str]:
    """:func:`get_internal_headers` for async code.

    Runs in a thread, so a login (no usable token, as after a Keycloak outage
    longer than a token's life) or a wait for another thread's login never
    holds up the event loop and the worker's other tasks.
    """
    # Always in a thread: even a cache read can wait on the token lock while
    # another thread logs in, and that wait must not hold up the event loop.
    return await asyncio.to_thread(get_internal_headers)


def internal_auth() -> httpx.Auth:
    """Authentication for an httpx client of the internal routes.

    Use it in place of ``headers=await get_internal_headers_async()`` when building a
    client: it sets the current token on every request, so a client that
    lives longer than one token (shared, or open for a whole step) keeps
    working after the token is renewed.
    """
    return ServiceAuth()


#: Names one internal write, so the API answers a repeat of it without writing
#: again (apps/api/internal_idempotency.py).
IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"


def new_idempotency_key() -> str:
    """A random key for one write that has no name of its own."""
    return uuid.uuid4().hex


async def _attempt_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """The headers of one attempt: those given, else this service's token now.

    Fetched per attempt, inside the retry loop, so a login that fails while
    Keycloak is briefly unreachable is retried like a failed request.
    """
    return headers if headers is not None else await get_internal_headers_async()


async def _send_attempt(
    send: Callable[[dict[str, str]], Awaitable[httpx.Response]],
    headers: dict[str, str] | None,
) -> httpx.Response:
    """One attempt of a retry helper, with this service's token unless headers are given.

    When the API refuses this service's token (401, for example after the
    realm's signing key was rotated), the token is dropped and the request
    sent once more with a new one, as :class:`ServiceAuth` does, and with the
    same limit: at most one such re-login per ``RETRY_SECONDS`` per process,
    a 401 within that window returned as it is. The helpers send JSON or no
    body, so a request can always be sent again.
    """
    sent = await _attempt_headers(headers)
    response = await send(sent)
    refused = sent.get("Authorization", "").removeprefix("Bearer ")
    if (
        headers is None
        and response.status_code == 401
        and refused
        and await asyncio.to_thread(discard_refused_token, refused)
    ):
        response = await send(await _attempt_headers(None))
    return response


async def _get_with_transient_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
) -> httpx.Response:
    """GET with bounded retry for transient worker-to-API failures."""
    response: httpx.Response | None = None
    for attempt in range(_API_RETRY_ATTEMPTS):
        delay = _backoff(attempt)
        try:
            response = await _send_attempt(
                lambda sent: client.get(url, headers=sent, timeout=timeout), headers
            )
            if response.status_code not in _API_TRANSIENT_STATUS_CODES:
                return response
            asked = rate_limit_wait(response) or 0.0
            if asked > MAX_RETRY_AFTER_SECONDS:
                return response
            delay = max(delay, asked)
        except ServiceLoginError as exc:
            # Keycloak briefly unreachable or rate limiting: try again once
            # the login's own pause is over. A refused or missing credential
            # is final. (Before httpx.HTTPError, which it is a kind of.)
            if not exc.transient or attempt == _API_RETRY_ATTEMPTS - 1:
                raise
            delay = max(delay, exc.retry_after)
        except httpx.HTTPError:
            if attempt == _API_RETRY_ATTEMPTS - 1:
                raise

        if attempt < _API_RETRY_ATTEMPTS - 1:
            await asyncio.sleep(delay)

    assert response is not None
    return response


async def _post_json_with_transient_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float,
    idempotency_key: str | None = None,
) -> httpx.Response:
    """POST JSON with bounded retry for transient worker-to-API failures.

    Every attempt carries one ``Idempotency-Key`` (``idempotency_key``, or a
    new random one for this call), so an attempt whose answer was lost is
    not written twice by the next.
    """
    key = idempotency_key or new_idempotency_key()

    async def send_once() -> httpx.Response:
        return await _send_attempt(
            lambda sent: client.post(
                url,
                json=payload or {},
                headers={**sent, IDEMPOTENCY_KEY_HEADER: key},
                timeout=timeout,
            ),
            headers,
        )

    response: httpx.Response | None = None
    for attempt in range(_API_RETRY_ATTEMPTS):
        delay = _backoff(attempt)
        try:
            response = await send_once()
            if _in_progress(response):
                response = await _wait_for_first_request(send_once, response)
                if _in_progress(response):
                    return response  # waited long enough: the caller decides
            if response.status_code not in _API_TRANSIENT_STATUS_CODES:
                return response
            asked = rate_limit_wait(response) or 0.0
            if asked > MAX_RETRY_AFTER_SECONDS:
                return response
            delay = max(delay, asked)
        except ServiceLoginError as exc:
            # Keycloak briefly unreachable or rate limiting: try again once
            # the login's own pause is over. A refused or missing credential
            # is final. (Before httpx.HTTPError, which it is a kind of.)
            if not exc.transient or attempt == _API_RETRY_ATTEMPTS - 1:
                raise
            delay = max(delay, exc.retry_after)
        except httpx.HTTPError:
            if attempt == _API_RETRY_ATTEMPTS - 1:
                raise

        if attempt < _API_RETRY_ATTEMPTS - 1:
            await asyncio.sleep(delay)

    assert response is not None
    return response


async def _delete_with_transient_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
    idempotency_key: str | None = None,
) -> httpx.Response:
    """DELETE with bounded retry for transient worker-to-API failures."""
    key = idempotency_key or new_idempotency_key()

    async def send_once() -> httpx.Response:
        return await _send_attempt(
            lambda sent: client.delete(
                url, headers={**sent, IDEMPOTENCY_KEY_HEADER: key}, timeout=timeout
            ),
            headers,
        )

    response: httpx.Response | None = None
    for attempt in range(_API_RETRY_ATTEMPTS):
        delay = _backoff(attempt)
        try:
            response = await send_once()
            if _in_progress(response):
                response = await _wait_for_first_request(send_once, response)
                if _in_progress(response):
                    return response  # waited long enough: the caller decides
            if response.status_code not in _API_TRANSIENT_STATUS_CODES:
                return response
            asked = rate_limit_wait(response) or 0.0
            if asked > MAX_RETRY_AFTER_SECONDS:
                return response
            delay = max(delay, asked)
        except ServiceLoginError as exc:
            # Keycloak briefly unreachable or rate limiting: try again once
            # the login's own pause is over. A refused or missing credential
            # is final. (Before httpx.HTTPError, which it is a kind of.)
            if not exc.transient or attempt == _API_RETRY_ATTEMPTS - 1:
                raise
            delay = max(delay, exc.retry_after)
        except httpx.HTTPError:
            if attempt == _API_RETRY_ATTEMPTS - 1:
                raise

        if attempt < _API_RETRY_ATTEMPTS - 1:
            await asyncio.sleep(delay)

    assert response is not None
    return response


async def fetch_flow_attachments(flow_id: str) -> list[dict]:
    """Fetch all attachments for a flow from the internal API.

    Returns list of dicts with keys: filename, content.
    """
    if not flow_id or not flow_id.strip():
        return []
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/flows/{flow_id}/attachments",
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()


async def fetch_run_attachments(run_id: str) -> list[dict]:
    """Fetch the attachments resolved for a run from the internal API.

    Returns list of dicts with keys: filename, content.
    """
    if not run_id or not run_id.strip():
        return []
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/attachments",
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()


async def fetch_run_sources(run_id: str) -> list[dict]:
    """The Git sources a run pinned when it started, from the internal API.

    Each is a dict with ``id``, ``kind``, ``repository``, ``ref``, ``path``,
    ``resolved_ref``, ``commit_sha``, ``size_bytes``, ``sha256`` and ``file_count``.
    """
    if not run_id or not run_id.strip():
        return []
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/sources",
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()


class RunSourceDownloadError(Exception):
    """A run source's archive could not be downloaded intact."""


async def download_run_source(run_id: str, source_id: str, dest: Path) -> str:
    """Download a run source's tar archive to ``dest`` and return its SHA-256.

    Streams to disk, so a large source never sits in memory. Retries
    transient failures like the other internal reads (a ``Retry-After`` on
    HTTP 429 included), and refuses an archive
    whose SHA-256 differs from the one the API names
    (:class:`RunSourceDownloadError`, not retried: the stored archive is wrong).
    """
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    url = f"/internal/runs/{run_id}/sources/{source_id}/archive"
    for attempt in range(_API_RETRY_ATTEMPTS):
        last = attempt == _API_RETRY_ATTEMPTS - 1
        delay = _backoff(attempt)
        try:
            async with (
                httpx.AsyncClient(base_url=base_url, auth=internal_auth()) as client,
                client.stream("GET", url, timeout=300) as resp,
            ):
                asked = rate_limit_wait(resp) or 0.0
                if (
                    resp.status_code in _API_TRANSIENT_STATUS_CODES
                    and not last
                    and asked <= MAX_RETRY_AFTER_SECONDS
                ):
                    delay = max(delay, asked)
                    await resp.aclose()
                else:
                    resp.raise_for_status()
                    expected = resp.headers.get("X-Hegemony-Sha256", "").strip().lower()
                    if not expected:
                        # Without the API's checksum nothing proves these are
                        # the pinned files: refuse rather than trust the body.
                        await resp.aclose()
                        raise RunSourceDownloadError(
                            f"Run source {source_id} archive came without a checksum"
                        )
                    digest = hashlib.sha256()
                    with dest.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(1024 * 1024):
                            digest.update(chunk)
                            fh.write(chunk)
                    actual = digest.hexdigest()
                    if actual != expected:
                        dest.unlink(missing_ok=True)
                        raise RunSourceDownloadError(
                            f"Run source {source_id} archive checksum mismatch"
                        )
                    return actual
        except httpx.HTTPStatusError:
            raise
        except ServiceLoginError as exc:
            if not exc.transient or last:
                raise
            delay = max(delay, exc.retry_after)
        except httpx.HTTPError:
            if last:
                raise
        await asyncio.sleep(delay)
    raise RunSourceDownloadError(f"Run source {source_id} could not be downloaded")


async def fetch_run_artifacts(run_id: str) -> list[dict]:
    """Fetch the evidence artifacts produced during a run.

    Returns list of dicts with keys: id, step_id, name, kind, content_text, content_json.
    """
    if not run_id or not run_id.strip():
        return []
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}",
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            return []
        artifacts = payload.get("artifacts", [])
        return artifacts if isinstance(artifacts, list) else []


async def fetch_run_step_outputs(run_id: str) -> dict[str, dict[str, Any]]:
    """Fetch completed step outputs for a run.

    Returns a dict keyed by step_id containing compact step output summaries.
    """
    if not run_id or not run_id.strip():
        return {}
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/step-outputs",
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            return {}
        step_outputs = payload.get("step_outputs", {})
        return step_outputs if isinstance(step_outputs, dict) else {}


async def create_child_flow_run(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a child flow run through the internal API."""
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _post_json_with_transient_retries(
            client,
            "/internal/runs",
            payload=payload,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}


async def fetch_internal_run(run_id: str) -> dict[str, Any]:
    """Fetch a compact internal run status payload."""
    if not run_id or not run_id.strip():
        return {}
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}",
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else {}


async def fetch_run_outputs(run_id: str) -> dict[str, Any]:
    """Fetch evaluated flow outputs for a terminal run."""
    if not run_id or not run_id.strip():
        return {}
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/outputs",
            timeout=30,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload if isinstance(payload, dict) else {}


async def fetch_run_notification_destination(
    run_id: str, destination_id: str
) -> dict[str, Any] | None:
    """A notification destination the run's steps may send to; None when there is none.

    The API keeps it to the run's own organization and the shared one, and
    answers an unknown, disabled or other organization's destination alike.
    Raises ``RuntimeError`` for any other answer, and ``ValueError`` for an id
    or run id that is not a UUID (which could change the URL's path).
    """
    run_id, destination_id = str(UUID(str(run_id))), str(UUID(str(destination_id)))
    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.api_base_url.rstrip("/")) as client:
        resp = await _get_with_transient_retries(
            client,
            f"/internal/runs/{run_id}/notification-destinations/{destination_id}",
            timeout=30,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(
                f"the API refused the notification destination (HTTP {resp.status_code})"
            )
        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError("the API answered without a notification destination")
        return payload


async def post_run_event(run_id: str, event: dict[str, Any]) -> None:
    """Record ``event`` on the run (``POST /internal/runs/{run_id}/events``).

    Raises ``RuntimeError`` when the API does not record it.
    """
    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.api_base_url.rstrip("/")) as client:
        resp = await _post_json_with_transient_retries(
            client, f"/internal/runs/{run_id}/events", payload=event, timeout=30
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"the API did not record the run event (HTTP {resp.status_code})")


async def report_external_approval_check(approval_id: str, report: dict[str, Any]) -> str | None:
    """Report one check of an external approval; return the approval's status after it.

    ``POST /internal/approvals/{approval_id}/external-check``. None when the
    approval does not exist. Raises ``RuntimeError`` for any other refusal,
    and ``ValueError`` for an id that is not a UUID (which could change the
    URL's path).
    """
    approval_id = str(UUID(str(approval_id)))
    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.api_base_url.rstrip("/")) as client:
        resp = await _post_json_with_transient_retries(
            client,
            f"/internal/approvals/{approval_id}/external-check",
            payload=report,
            timeout=30,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(
                f"the API did not record the approval check (HTTP {resp.status_code})"
            )
        try:
            status = resp.json().get("status")
        except (ValueError, AttributeError) as exc:
            raise RuntimeError("the API's answer to the approval check was not understood") from exc
        if not isinstance(status, str) or not status:
            # None means "no such approval" and ends the watch: this must not.
            raise RuntimeError("the API's answer to the approval check named no status")
        return status


async def cancel_internal_run(run_id: str) -> bool:
    """Best-effort cancellation for a child run."""
    if not run_id or not run_id.strip():
        return False
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    async with httpx.AsyncClient(base_url=base_url) as client:
        try:
            resp = await _post_json_with_transient_retries(
                client,
                f"/internal/runs/{run_id}/cancel",
                payload={},
                timeout=30,
            )
            return resp.status_code < 400
        except httpx.HTTPError:
            logger.warning("Failed to cancel child run via internal API", extra={"run_id": run_id})
            return False


async def upload_binary_artifact(
    run_id: str,
    name: str,
    file_path: str,
    *,
    step_run_id: str | None = None,
    step_id: str | None = None,
    phase: str | None = None,
    content_type: str | None = None,
    kind: str = "downloadable_file",
    target_role: str | None = None,
    device_id: str | None = None,
) -> bool:
    """Upload a binary/downloadable artifact file to the internal API.

    Streams the file at ``file_path`` to ``POST /internal/runs/{run_id}/artifacts/upload``
    which stores it in object storage and records a downloadable ``RunArtifact``.

    Returns True on success (HTTP 201). Best-effort: returns False on failure
    instead of raising, so callers can treat artifact upload as non-fatal.
    """
    if not run_id or not run_id.strip():
        return False

    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    file_hasher = hashlib.sha256()
    try:
        with open(file_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                file_hasher.update(chunk)
    except OSError as exc:
        logger.error(
            "Failed to hash binary artifact before upload",
            extra={
                "run_id": run_id,
                "step_run_id": step_run_id,
                "step_id": step_id,
                "artifact_name": name,
                "error": repr(exc),
            },
        )
        return False

    idempotency_seed = "|".join(
        [
            str(run_id),
            step_run_id or "",
            step_id or "",
            phase or "",
            target_role or "",
            device_id or "",
            name,
            file_hasher.hexdigest(),
        ]
    )
    idempotency_key = hashlib.sha256(idempotency_seed.encode("utf-8")).hexdigest()

    data: dict[str, str] = {"name": name, "kind": kind, "idempotency_key": idempotency_key}
    if step_run_id:
        data["step_run_id"] = step_run_id
    if step_id:
        data["step_id"] = step_id
    if phase:
        data["phase"] = phase
    if content_type:
        data["content_type"] = content_type
    if target_role:
        data["target_role"] = target_role
    if device_id:
        data["device_id"] = device_id

    last_status_code: int | None = None

    for attempt in range(_API_RETRY_ATTEMPTS):
        delay = _backoff(attempt)
        try:
            with open(file_path, "rb") as fh:
                files = {
                    "file": (name, fh, content_type or "application/octet-stream"),
                }
                async with httpx.AsyncClient(base_url=base_url) as client:
                    resp = await client.post(
                        f"/internal/runs/{run_id}/artifacts/upload",
                        data=data,
                        files=files,
                        # Per attempt, so a login that fails while Keycloak is
                        # briefly unreachable is retried like the upload.
                        headers=await get_internal_headers_async(),
                        timeout=120,
                    )
            last_status_code = resp.status_code
            if resp.status_code == 201:
                return True
            if resp.status_code not in _API_TRANSIENT_STATUS_CODES:
                logger.error(
                    "Failed to upload binary artifact",
                    extra={
                        "run_id": run_id,
                        "step_run_id": step_run_id,
                        "step_id": step_id,
                        "device_id": device_id,
                        "artifact_name": name,
                        "status_code": resp.status_code,
                    },
                )
                return False
            asked = rate_limit_wait(resp) or 0.0
            if asked > MAX_RETRY_AFTER_SECONDS:
                break
            delay = max(delay, asked)
        except (httpx.HTTPError, OSError) as exc:
            # A refused or missing credential will not pass: stop at once.
            final = isinstance(exc, ServiceLoginError) and not exc.transient
            if final or attempt == _API_RETRY_ATTEMPTS - 1:
                logger.error(
                    "Failed to upload binary artifact"
                    if final
                    else "Failed to upload binary artifact after retries",
                    extra={
                        "run_id": run_id,
                        "step_run_id": step_run_id,
                        "step_id": step_id,
                        "device_id": device_id,
                        "artifact_name": name,
                        "attempts": _API_RETRY_ATTEMPTS,
                        "error": repr(exc),
                    },
                )
                return False
            if isinstance(exc, ServiceLoginError):
                delay = max(delay, exc.retry_after)

        if attempt < _API_RETRY_ATTEMPTS - 1:
            await asyncio.sleep(delay)

    logger.error(
        "Failed to upload binary artifact after transient HTTP retries",
        extra={
            "run_id": run_id,
            "step_run_id": step_run_id,
            "step_id": step_id,
            "device_id": device_id,
            "artifact_name": name,
            "attempts": _API_RETRY_ATTEMPTS,
            "status_code": last_status_code,
        },
    )
    return False


async def post_worker_heartbeat(
    worker_id: str,
    host_task_queue: str,
    capabilities: list[str],
) -> None:
    """Upsert this worker's heartbeat row via the internal API.

    Every heartbeat also says which build this worker runs and which step
    handlers it carries, so the API can tell a worker that is out of step
    with it (another release, or a step the editor offers and this worker
    cannot run). Both are read on each call: they cost nothing, and a
    handler registered after the first beat is then reported by the next.

    Best-effort: callers should swallow exceptions so a transient API outage
    never crashes the worker.
    """
    settings = get_settings()
    base_url = settings.api_base_url.rstrip("/")
    headers = await get_internal_headers_async()
    build = get_build_info()
    async with httpx.AsyncClient(base_url=base_url) as client:
        resp = await client.post(
            "/internal/workers/heartbeat",
            headers=headers,
            json={
                "worker_id": worker_id,
                "host_task_queue": host_task_queue,
                "capabilities": capabilities,
                "version": build.version,
                "build_commit": build.commit,
                "handlers": sorted(info.handler_id for info in list_handler_types()),
            },
            timeout=10,
        )
        resp.raise_for_status()
