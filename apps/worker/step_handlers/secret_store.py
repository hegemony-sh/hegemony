# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's secret-store services: ``read_secret``, ``write_secret``, ``delete_secret``.

The worker has no write access to the secret backends. Each call goes to the
internal API, which checks the organization's policy, carries the call out on
the default backend and audits it (:mod:`apps.api.services.step_secrets`).
Here the worker:

- refuses a call outside a step, or from a handler that does not declare
  ``writes_secrets``;
- registers every value for redaction from the step's output before it is
  sent, and every value it reads before returning it;
- turns the API's answer into the errors the step SDK names:
  ``PermissionError`` (refused), ``ValueError`` (malformed path or values,
  too large), ``RuntimeError`` (the store or the API cannot be reached, or the
  step or run has ended).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import httpx

from hegemony_step_sdk import SecretWriteResult
from packages.core.settings import get_settings
from packages.core.step_handlers.registry import writes_secrets

from ..step_run_context import StepRunBinding, current_step_run

logger = logging.getLogger(__name__)

#: A write may delete, write and, after a failure, restore: three backend calls.
_TIMEOUT_SECONDS = 60.0


def _bound_step() -> StepRunBinding:
    bound = current_step_run()
    if bound is None:
        raise RuntimeError("the secret store is only available while a step runs")
    if not writes_secrets(bound.handler):
        raise PermissionError(
            f"handler {bound.handler or '(unknown)'} does not declare writes_secrets, so its "
            "steps cannot use the organization's secret store"
        )
    return bound


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or f"HTTP {response.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list):
        # A request validation error: name where, never echo the input.
        problems = []
        for item in detail:
            if isinstance(item, dict):
                where = ".".join(str(part) for part in item.get("loc") or [])
                problems.append(f"{where}: {item.get('msg') or 'invalid'}")
        return "; ".join(problems) or f"HTTP {response.status_code}"
    return str(detail) if detail else f"HTTP {response.status_code}"


async def _call(operation: str, bound: StepRunBinding, body: dict[str, Any]) -> dict[str, Any]:
    from ..api_utils import internal_auth

    settings = get_settings()
    try:
        async with httpx.AsyncClient(
            base_url=settings.api_base_url.rstrip("/"),
            auth=internal_auth(),
            timeout=_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                f"/internal/runs/{bound.run_id}/secrets/{operation}",
                json={"step_run_id": bound.step_run_id, **body},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"the secret store could not be reached: {str(exc) or type(exc).__name__}"
        ) from exc
    if response.status_code == 200:
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError("the secret store answered with something other than JSON") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("the secret store answered with something other than an object")
        return payload
    detail = _detail(response)
    if response.status_code == 403:
        raise PermissionError(detail)
    if response.status_code in (400, 413, 422):
        raise ValueError(detail)
    raise RuntimeError(f"the secret store refused the {operation}: {detail}")


async def read_secret(path: str) -> dict[str, str] | None:
    """Every key of the secret at ``path`` in the run organization's store, or None."""
    from ..secret_registry import register_step_secrets

    bound = _bound_step()
    payload = await _call("read", bound, {"path": path})
    values = payload.get("values")
    if values is None:
        return None
    if not isinstance(values, dict):
        raise RuntimeError("the secret store answered a read without a key map")
    result = {str(key): str(value) for key, value in values.items()}
    register_step_secrets(*result.values())
    return result


async def write_secret(
    path: str, values: Mapping[str, str], *, merge: bool = False
) -> SecretWriteResult:
    """Store ``values`` at ``path`` in the run organization's store."""
    from ..secret_registry import register_step_secrets

    bound = _bound_step()
    if not isinstance(values, Mapping):
        raise ValueError("values must map key names to strings")
    for key, value in values.items():
        if not isinstance(value, str):
            raise ValueError(f"the value of key {key!r} is not a string")
    # Before anything leaves the worker, so no later output carries them.
    register_step_secrets(*values.values())
    payload = await _call(
        "write", bound, {"path": path, "values": dict(values), "merge": bool(merge)}
    )
    keys = payload.get("keys")
    if not isinstance(keys, list):
        raise RuntimeError("the secret store answered a write without the stored keys")
    # Semgrep FP: logs the step, run, secret path and key names; the values are never logged.
    logger.info(  # nosemgrep: python-logger-credential-disclosure
        "Step %s of run %s wrote secret %s (keys: %s, merge: %s)",
        bound.step_id,
        bound.run_id,
        path,
        sorted(str(key) for key in keys),
        merge,
    )
    return SecretWriteResult(
        path=str(payload.get("path") or path),
        reference=str(payload.get("reference") or ""),
        keys=tuple(sorted(str(key) for key in keys)),
        created=payload.get("created") is True,
    )


async def delete_secret(path: str) -> bool:
    """Delete the secret at ``path`` and every version of it; False when there was none."""
    bound = _bound_step()
    payload = await _call("delete", bound, {"path": path})
    deleted = payload.get("deleted") is True
    if deleted:
        # Semgrep FP: logs the step, run and secret path, never a secret value.
        logger.info(  # nosemgrep: python-logger-credential-disclosure
            "Step %s of run %s deleted secret %s", bound.step_id, bound.run_id, path
        )
    return deleted
