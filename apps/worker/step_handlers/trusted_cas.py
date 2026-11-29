# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's trusted CAs: ``trusted_ca_certificates``.

The CA certificates the run organization's admins trust, which steps that
verify TLS add to the worker's system store. The worker never names the
organization: it asks the internal API for the bundle of the step's run, and
the API looks up the run's own organization. For a flow shared from the shared
organization that is the organization that runs it; the shared
organization's list never applies to another organization's run, and two
lists are never combined.

The answer is kept for the step attempt that asked (from
:func:`begin_step_trusted_cas` to :func:`end_step_trusted_cas`, which the
step dispatch calls around the handler), so a step that sends many requests
(the ``netbox.*`` steps) asks once and sees one list throughout, and a list
an admin changes applies from the next attempt on. Only running attempts are
held; a failed fetch is not kept, so the next call asks again.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

import httpx

from packages.core.settings import get_settings

from ..step_run_context import StepRunBinding, current_step_run

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _AttemptBundle:
    """One running attempt's bundle: fetched once, under its own lock."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pem: str | None = None


#: The running step attempts, by cancellation key (``step_run_id#attempt``).
_attempts: dict[str, _AttemptBundle] = {}


def begin_step_trusted_cas(binding: StepRunBinding) -> None:
    """Hold a bundle slot for ``binding``'s attempt until :func:`end_step_trusted_cas`."""
    _attempts[binding.cancellation_key] = _AttemptBundle()


def end_step_trusted_cas(binding: StepRunBinding) -> None:
    """Forget ``binding``'s attempt; idempotent."""
    _attempts.pop(binding.cancellation_key, None)


def clear_cache() -> None:
    """Forget every running attempt's bundle (tests)."""
    _attempts.clear()


async def fetch_run_trusted_cas(run_id: str) -> str:
    """The PEM bundle of the run organization's trusted CAs (``""`` for none).

    Raises ``RuntimeError`` when the API cannot answer: a step must not
    verify against less than its organization trusts without saying so.
    """
    from ..api_utils import _get_with_transient_retries

    settings = get_settings()
    try:
        async with httpx.AsyncClient(base_url=settings.api_base_url.rstrip("/")) as client:
            response = await _get_with_transient_retries(
                client,
                f"/internal/runs/{run_id}/trusted-cas",
                timeout=30,
            )
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"the trusted CAs could not be fetched: {str(exc) or type(exc).__name__}"
        ) from exc
    if response.status_code != 200:
        raise RuntimeError(f"the API refused the trusted CAs (HTTP {response.status_code})")
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError("the API answered with something other than JSON") from exc
    pem = body.get("pem") if isinstance(body, dict) else None
    if not isinstance(pem, str):
        raise RuntimeError("the API answered without a PEM bundle")
    return pem


async def trusted_ca_certificates() -> str:
    """The trusted CAs of the executing step's run organization, as PEM text."""
    bound = current_step_run()
    if bound is None or not bound.run_id:
        raise RuntimeError("the trusted CAs are only available while a step runs")
    slot = _attempts.get(bound.cancellation_key)
    if slot is None:
        # Not dispatched by the worker's step loop: nothing holds a slot.
        return await fetch_run_trusted_cas(bound.run_id)
    async with slot.lock:
        if slot.pem is None:
            slot.pem = await fetch_run_trusted_cas(bound.run_id)
            logger.debug(
                "Fetched the trusted CAs for step %s of run %s (%d bytes)",
                bound.step_id,
                bound.run_id,
                len(slot.pem),
            )
        return slot.pem
