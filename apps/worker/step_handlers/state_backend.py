# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Managed-state access for a step's container (``services.open_state_backend``).

The worker asks the API for a token limited to one state and this step, hands
the container the HTTP backend addresses (``HEGEMONY_SANDBOX_API_BASE_URL``,
default ``HEGEMONY_API_BASE_URL``), and revokes the token when the step is
done; the run's end revokes it again. The token is registered for redaction.

A step can also end its run's hold on a state early
(``services.release_state_hold``), when its apply has nothing to apply.

A sandbox container may not resolve the platform's service names (the
sandbox daemon's default bridge has no stack DNS), so the worker resolves the
API host itself and the container gets it as an ``/etc/hosts`` entry.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from hegemony_step_sdk import StateBackendAccess
from packages.core.egress import platform_endpoint_rule
from packages.core.settings import get_settings

logger = logging.getLogger(__name__)

# The (run id, step id) the executing activity serves; set around the handler.
_current_step: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "hegemony_state_backend_step", default=None
)


def bind_state_backend_step(run_id: str, step_id: str) -> contextvars.Token:
    """Bind the executing step, for the duration of its handler."""
    return _current_step.set((run_id, step_id))


def reset_state_backend_step(token: contextvars.Token) -> None:
    """Undo :func:`bind_state_backend_step`."""
    _current_step.reset(token)


def sandbox_api_base_url() -> str:
    """The API base URL as step containers reach it."""
    settings = get_settings()
    return (settings.sandbox_api_base_url.strip() or settings.api_base_url).rstrip("/")


def _host_and_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    if not parts.hostname:
        raise ValueError(f"the sandbox API URL {url!r} names no host")
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def sandbox_api_egress_rule() -> str:
    """The egress allow rule for the API endpoint step containers call."""
    return platform_endpoint_rule(*_host_and_port(sandbox_api_base_url()))


async def _extra_hosts(host: str) -> dict[str, str]:
    """``{host: IPv4}`` so the container can resolve the API; empty for an IP or on failure."""
    try:
        ipaddress.ip_address(host)
        return {}
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        logger.warning("Could not resolve the sandbox API host %s: %s", host, exc)
        return {}
    return {host: str(infos[0][4][0])} if infos else {}


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list):
        # A request validation error: one "where: what" per problem.
        return "; ".join(_validation_problem(item) for item in detail) or response.text[:200]
    return str(detail) if detail else response.text[:200]


def _validation_problem(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item)
    where = ".".join(str(part) for part in item.get("loc") or [])
    message = str(item.get("msg") or "invalid")
    return f"{where}: {message}" if where else message


def _warn_if_cut_short(
    expires_at: Any, ttl_seconds: int, run_id: str, step_id: str, name: str
) -> None:
    """Log when the API granted less time than asked (it caps a token's life)."""
    try:
        expires = datetime.fromisoformat(str(expires_at))
    except ValueError:
        return
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    granted = (expires - datetime.now(UTC)).total_seconds()
    if granted < ttl_seconds - 60:
        logger.warning(
            "Managed state %r: the token ends in %d s, before the step's %d s; "
            "the step cannot save the state after that (run_id=%s, step_id=%s)",
            name,
            int(granted),
            ttl_seconds,
            run_id,
            step_id,
        )


def _bound_step() -> tuple[str, str]:
    step = _current_step.get()
    if step is None:
        raise RuntimeError("managed state is only available while a step runs")
    return step


@asynccontextmanager
async def open_state_backend(
    name: str, *, ttl_seconds: int, hold_until_apply: bool = False
) -> AsyncIterator[StateBackendAccess]:
    """Short-lived access to the run org's managed state ``name`` for this step.

    ``hold_until_apply``: the step's lock also holds the state for the run until
    the run applies or ends (a tf.plan step's "Hold the state until apply").
    """
    from ..api_utils import internal_auth
    from ..secret_registry import register_step_secrets

    run_id, step_id = _bound_step()
    settings = get_settings()
    async with httpx.AsyncClient(
        base_url=settings.api_base_url.rstrip("/"), auth=internal_auth(), timeout=30
    ) as client:
        try:
            response = await client.post(
                f"/internal/runs/{run_id}/tf-state-access",
                json={
                    "step_id": step_id,
                    "state_name": name,
                    "ttl_seconds": ttl_seconds,
                    "hold_until_apply": hold_until_apply,
                },
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"managed state is not available: {exc}") from exc
        if response.status_code != 200:
            raise RuntimeError(f"managed state is not available: {_detail(response)}")
        grant = response.json()
        token = str(grant["token"])
        register_step_secrets(token)
        _warn_if_cut_short(grant.get("expires_at"), ttl_seconds, run_id, step_id, name)

        base = sandbox_api_base_url()
        host, _port = _host_and_port(base)
        access = StateBackendAccess(
            address=base + str(grant["state_path"]),
            lock_address=base + str(grant["lock_path"]),
            unlock_address=base + str(grant["lock_path"]),
            username=str(grant["username"]),
            password=token,
            extra_hosts=await _extra_hosts(host),
        )
        try:
            yield access
        finally:
            revoke = f"/internal/runs/{run_id}/tf-state-access/{grant['token_id']}"
            try:
                response = await client.delete(revoke)
                problem = (
                    None
                    if response.is_success
                    else f"HTTP {response.status_code}: {_detail(response)}"
                )
            except httpx.HTTPError as exc:
                # A failed service login (Keycloak down) is no reason to fail a
                # step whose work is done: the run's end revokes the token.
                problem = str(exc) or type(exc).__name__
            if problem is not None:
                # The run's end revokes it and frees its locks; until then they stay held.
                # Semgrep FP: logs a connection error or the API's status and detail, never
                # the token.
                logger.warning(  # nosemgrep: python-logger-credential-disclosure
                    "Could not revoke a managed-state token early (run_id=%s, step_id=%s): %s",
                    run_id,
                    step_id,
                    problem,
                )


async def release_state_hold(name: str, *, taken_by: str | None = None) -> bool:
    """End this run's hold on the managed state ``name`` early; True when one was released.

    For a plan that failed or has nothing to apply: no apply lock will be
    taken and released, which is what otherwise ends the hold. With
    ``taken_by``, only a hold that step of the run took ends. Best effort: a
    failure is logged and answers False, and the run's end releases the hold
    anyway.
    """
    from ..api_utils import internal_auth

    run_id, step_id = _bound_step()
    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.api_base_url.rstrip("/"), auth=internal_auth(), timeout=30
        ) as client:
            response = await client.post(
                f"/internal/runs/{run_id}/tf-state-hold/release",
                json={"step_id": step_id, "state_name": name}
                | ({"taken_by": taken_by} if taken_by is not None else {}),
            )
    except httpx.HTTPError as exc:
        problem = str(exc) or type(exc).__name__
    else:
        if response.status_code == 200:
            # An answer without a yes or no is a failed call too, not the
            # step's failure: the run's end releases the hold anyway.
            try:
                body = response.json()
            except ValueError:
                body = None
            released = body.get("released") if isinstance(body, dict) else None
            if isinstance(released, bool):
                return released
            problem = "HTTP 200 without a released flag"
        else:
            problem = f"HTTP {response.status_code}: {_detail(response)}"
    logger.warning(
        "Could not end the run's hold on managed state %r early (run_id=%s, step_id=%s): %s",
        name,
        run_id,
        step_id,
        problem,
    )
    return False
