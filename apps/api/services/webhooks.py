# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Webhook trigger verification and processing service."""

import hashlib
import hmac
import ipaddress
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import (
    AuditAction,
    RunTriggerSource,
    WebhookAuthMode,
    WebhookTargetType,
)
from packages.core.retry_after import retry_after_headers
from packages.core.settings import get_settings

from ..audit import emit_audit_log
from ..models import Device, FlowDefinition, FlowDefinitionVersion
from ..schemas import RunCreate, WebhookTriggeredRun, WebhookTriggerResponse
from .run_events import RunTriggerOrigin
from .runs import create_run_from_request
from .shared_org import resolve_shared_org_id

if TYPE_CHECKING:
    from ..models import (
        WebhookDelivery as WebhookDeliveryModel,
        WebhookEndpoint as WebhookEndpointModel,
    )

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# In-memory rate-limit buckets (single-instance)
# ---------------------------------------------------------------------------


class _RateLimitBucket:
    """Simple token-bucket rate limiter."""

    __slots__ = ("tokens", "last_refill", "max_tokens", "refill_rate", "last_seen")

    def __init__(self, max_per_minute: int) -> None:
        self.max_tokens = max_per_minute
        self.tokens = float(max_per_minute)
        self.last_refill = time.monotonic()
        self.last_seen = self.last_refill
        self.refill_rate = max_per_minute / 60.0  # tokens per second

    def allow(self) -> bool:
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.max_tokens, self.tokens + elapsed * self.refill_rate)
        self.last_refill = now
        self.last_seen = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False

    def seconds_until_token(self) -> float:
        """Seconds until a refused caller finds a token, if nobody else takes it."""
        # The bucket refills only in allow(); count what it earned since then.
        elapsed = time.monotonic() - self.last_refill
        return max((1.0 - self.tokens) / self.refill_rate - elapsed, 0.0)


_buckets: dict[UUID, _RateLimitBucket] = {}
_BUCKET_TTL_SECONDS = 600
_BUCKET_MAX_ENDPOINTS = 10_000
_rate_limit_mode_logged = False
_next_evict_at = 0.0
_EVICT_INTERVAL_SECONDS = 5.0

# Ingress shedding state (see check_ingress_limit). Kept alongside the delivery
# limiter's state so all mutable module scope lives in one place, but in a
# separate registry: the ingress budget must not spend the delivery limiter's
# tokens, or an accepted request would be charged twice and endpoints would
# start rejecting at half their configured rate.
_ingress_buckets: dict[UUID, _RateLimitBucket] = {}
_next_ingress_evict_at: float = 0.0

# Single shared bucket for the pre-lookup backstop; not keyed, by definition.
_global_ingress_bucket: _RateLimitBucket | None = None


def _evict_stale_buckets(now: float, registry: dict[UUID, _RateLimitBucket] | None = None) -> None:
    """Drop buckets idle past the TTL, then trim the oldest if still over the cap.

    Takes the registry to operate on so the delivery and ingress limiters share
    one eviction policy instead of drifting apart; defaults to _buckets.
    """
    buckets = _buckets if registry is None else registry
    stale_ids = [
        endpoint_id
        for endpoint_id, bucket in buckets.items()
        if now - bucket.last_seen > _BUCKET_TTL_SECONDS
    ]
    for endpoint_id in stale_ids:
        buckets.pop(endpoint_id, None)

    if len(buckets) <= _BUCKET_MAX_ENDPOINTS:
        return

    overflow = len(buckets) - _BUCKET_MAX_ENDPOINTS
    oldest = sorted(buckets.items(), key=lambda item: item[1].last_seen)[:overflow]
    for endpoint_id, _ in oldest:
        buckets.pop(endpoint_id, None)


def check_rate_limit(endpoint_id: UUID, max_per_minute: int) -> bool:
    """Return True if the request is within the rate limit."""
    global _rate_limit_mode_logged
    global _next_evict_at
    if not _rate_limit_mode_logged:
        logger.info(
            "Webhook rate limiter is process-local (single-instance semantics); "
            "use external/shared rate limiting for multi-replica deployments"
        )
        _rate_limit_mode_logged = True

    now = time.monotonic()
    if now >= _next_evict_at:
        _evict_stale_buckets(now)
        _next_evict_at = now + _EVICT_INTERVAL_SECONDS

    bucket = _buckets.get(endpoint_id)
    if bucket is None or bucket.max_tokens != max_per_minute:
        bucket = _RateLimitBucket(max_per_minute)
        _buckets[endpoint_id] = bucket
    else:
        bucket.last_seen = now
    return bucket.allow()


def _bucket_retry_headers(bucket: _RateLimitBucket | None) -> dict[str, str]:
    """``Retry-After`` for a request ``bucket`` refused."""
    return retry_after_headers(bucket.seconds_until_token() if bucket else 0)


def rate_limit_retry_headers(endpoint_id: UUID) -> dict[str, str]:
    """``Retry-After`` for a request :func:`check_rate_limit` refused."""
    return _bucket_retry_headers(_buckets.get(endpoint_id))


def ingress_retry_headers(endpoint_id: UUID) -> dict[str, str]:
    """``Retry-After`` for a request :func:`check_ingress_limit` refused."""
    return _bucket_retry_headers(_ingress_buckets.get(endpoint_id))


def global_ingress_retry_headers() -> dict[str, str]:
    """``Retry-After`` for a request :func:`check_global_ingress_limit` refused."""
    return _bucket_retry_headers(_global_ingress_bucket)


# ---------------------------------------------------------------------------
# Ingress shedding
# ---------------------------------------------------------------------------


def check_global_ingress_limit(max_per_minute: int) -> bool:
    """Return True if the request is within the instance-wide webhook budget.

    check_ingress_limit is per-endpoint, so it cannot be charged until the
    endpoint row has been loaded -- a flood aimed at the public path still
    costs one indexed SELECT each. This is charged first, before that lookup,
    so the query is skipped too.

    Shared across every endpoint by construction, so it is sized as a backstop
    (see Settings.webhook_global_ingress_per_minute) rather than a throughput
    limit: one endpoint under load must not be able to shed another's traffic
    at realistic volumes.

    Process-local, with the same single-instance caveat as check_rate_limit.
    """
    global _global_ingress_bucket

    bucket = _global_ingress_bucket
    if bucket is None or bucket.max_tokens != max_per_minute:
        bucket = _RateLimitBucket(max_per_minute)
        _global_ingress_bucket = bucket
    return bucket.allow()


def check_ingress_limit(endpoint_id: UUID, max_per_minute: int) -> bool:
    """Return True if the request is within the pre-authentication ingress budget.

    check_rate_limit runs only after a request has authenticated and been found
    not to be a duplicate, so every rejected request -- bad signature, replayed
    idempotency key, source IP outside the allowlist -- costs a database round
    trip while spending no tokens. Replaying one signed request is therefore
    unmetered work.

    This budget is charged first, before the body is read and before the
    endpoint secret is resolved, so a flood is shed without reaching Postgres or
    the secret backend. It is deliberately a multiple of the endpoint's own
    limit (see Settings.webhook_ingress_limit_multiplier), so ordinary traffic
    -- including duplicate retries that should get 409, and bursts that should
    get 429 -- passes through to the checks that produce those statuses.

    Process-local, with the same single-instance caveat as check_rate_limit.
    """
    global _next_ingress_evict_at

    now = time.monotonic()
    if now >= _next_ingress_evict_at:
        _evict_stale_buckets(now, _ingress_buckets)
        _next_ingress_evict_at = now + _EVICT_INTERVAL_SECONDS

    bucket = _ingress_buckets.get(endpoint_id)
    if bucket is None or bucket.max_tokens != max_per_minute:
        bucket = _RateLimitBucket(max_per_minute)
        _ingress_buckets[endpoint_id] = bucket
    else:
        bucket.last_seen = now
    return bucket.allow()


# ---------------------------------------------------------------------------
# HMAC signature verification
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    raw_body: bytes,
    timestamp: str,
    signature: str,
    secret: str,
) -> bool:
    """Verify HMAC-SHA256 signature with constant-time comparison.

    Signature = HMAC-SHA256(key=secret, msg="{timestamp}.{body}")
    """
    message = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def verify_body_signature_sha512(raw_body: bytes, signature: str, secret: str) -> bool:
    """Verify an HMAC-SHA512 signature of the raw body, as NetBox signs its webhooks.

    Signature = hex HMAC-SHA512(key=secret, msg=body), sent as ``X-Hook-Signature``
    (NetBox's ``generate_signature``). There is no timestamp, so no replay window:
    pair the endpoint with an idempotency key and allowed source IPs.
    """
    candidate = signature.strip().lower()
    if not candidate.isascii():
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, candidate)


# ---------------------------------------------------------------------------
# Replay-window check
# ---------------------------------------------------------------------------


def check_replay_window(timestamp: str, window_seconds: int) -> bool:
    """Return True if the timestamp is within the acceptable replay window."""
    if window_seconds == 0:
        return True
    try:
        ts = int(timestamp)
    except (ValueError, TypeError):
        return False
    now = int(datetime.now(UTC).timestamp())
    return abs(now - ts) <= window_seconds


# ---------------------------------------------------------------------------
# Source-IP allowlist
# ---------------------------------------------------------------------------


def check_source_ip(source_ip: str, allowed_ips: list[str] | None) -> bool:
    """Validate source IP against optional allowlist with CIDR support.

    Returns True if no allowlist is configured or the IP matches at least one
    entry.
    """
    if not allowed_ips:
        return True
    try:
        addr = ipaddress.ip_address(source_ip)
    except ValueError:
        return False
    for entry in allowed_ips:
        try:
            network = ipaddress.ip_network(entry, strict=False)
            if addr in network:
                return True
        except ValueError:
            continue
    return False


# ---------------------------------------------------------------------------
# Idempotency check
# ---------------------------------------------------------------------------


async def check_idempotency(
    db: AsyncSession,
    endpoint_id: UUID,
    idempotency_key: str | None,
) -> "WebhookDeliveryModel | None":
    """Return an existing delivery if the idempotency key was already used."""
    if not idempotency_key:
        return None
    from ..models import WebhookDelivery as WebhookDeliveryModel

    result = await db.execute(
        select(WebhookDeliveryModel).where(
            WebhookDeliveryModel.webhook_endpoint_id == endpoint_id,
            WebhookDeliveryModel.idempotency_key == idempotency_key,
        )
    )
    return result.scalars().first()


# ---------------------------------------------------------------------------
# Delivery record helpers
# ---------------------------------------------------------------------------


def _body_hash(raw_body: bytes) -> str:
    return hashlib.sha256(raw_body).hexdigest()


def _normalized_secret(secret_value: Any | None) -> str | None:
    """Return a non-empty secret string, or None if missing/blank."""
    if secret_value is None:
        return None
    normalized = str(secret_value).strip()
    return normalized if normalized else None


async def create_delivery(
    db: AsyncSession,
    *,
    endpoint_id: UUID,
    idempotency_key: str | None,
    signature_valid: bool,
    source_ip: str | None,
    raw_body: bytes,
    response_status: int,
    error_detail: str | None = None,
    run_ids: list[str] | None = None,
    processing_duration_ms: int | None = None,
) -> tuple["WebhookDeliveryModel", bool]:
    """Create a new WebhookDelivery record.

    Returns (delivery, is_duplicate_conflict).
    """
    from ..models import WebhookDelivery as WebhookDeliveryModel

    delivery = WebhookDeliveryModel(
        id=uuid4(),
        webhook_endpoint_id=endpoint_id,
        idempotency_key=idempotency_key,
        signature_valid=signature_valid,
        source_ip=source_ip,
        request_body_hash=_body_hash(raw_body),
        response_status=response_status,
        error_detail=error_detail,
        run_ids=run_ids or [],
        processing_duration_ms=processing_duration_ms,
    )
    db.add(delivery)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        existing = await check_idempotency(db, endpoint_id, idempotency_key)
        if existing is not None:
            return existing, True
        raise
    return delivery, False


def _decode_webhook_payload(raw_body: bytes) -> dict[str, Any]:
    """Decode webhook JSON payload into a dictionary."""
    if not raw_body:
        return {}

    try:
        decoded = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="Webhook body must be valid JSON") from exc

    if not isinstance(decoded, dict):
        raise HTTPException(status_code=422, detail="Webhook body must be a JSON object")

    return decoded


# A caller that is not Hegemony -- NetBox firing an event rule, say -- knows its
# own object id and cannot know the device UUID this platform minted for it.
# `related_targets` therefore also accepts a provider-scoped reference, resolved
# against the (provider_id, external_id) pair the inventory sync keys devices on.
#
# The number of them is capped. Each reference costs two bind parameters in the
# lookup below, and the driver refuses a statement with more than 32767; without
# a cap a body well inside the request size limit could exceed that, and the
# resulting driver error is not an HTTPException, so it would escape the handler
# and take the half-written delivery journal row down with it.
MAX_PROVIDER_DEVICE_REFS = 100

# devices.provider_id is String(255) and devices.external_id is String(1024).
# A value longer than its column cannot match any row, so reject it on shape
# rather than sending it to the database.
_PROVIDER_ID_MAX_LENGTH = 255
_EXTERNAL_ID_MAX_LENGTH = 1024


@dataclass(frozen=True)
class _ProviderDeviceRef:
    """A device named the way the system that owns it names it."""

    provider_id: str
    external_id: str


def _parse_provider_device_ref(role: str, raw_target: dict[str, Any]) -> _ProviderDeviceRef:
    """Validate one ``{"provider_id": ..., "external_id": ...}`` object."""
    unknown = set(raw_target) - {"provider_id", "external_id"}
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=(
                f"related_targets['{role}'] device reference has unknown "
                f"key(s): {', '.join(sorted(unknown))}"
            ),
        )

    values: dict[str, str] = {}
    for key, limit in (
        ("provider_id", _PROVIDER_ID_MAX_LENGTH),
        ("external_id", _EXTERNAL_ID_MAX_LENGTH),
    ):
        value = raw_target.get(key)
        if not isinstance(value, str) or not value:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"related_targets['{role}'] device reference needs a non-empty string '{key}'"
                ),
            )
        if len(value) > limit:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"related_targets['{role}'] device reference '{key}' is "
                    f"longer than {limit} characters"
                ),
            )
        values[key] = value

    return _ProviderDeviceRef(provider_id=values["provider_id"], external_id=values["external_id"])


async def _resolve_provider_device_refs(
    db: AsyncSession,
    refs: set[_ProviderDeviceRef],
    *,
    org_id: UUID,
) -> dict[_ProviderDeviceRef, UUID]:
    """Map provider-scoped references onto device ids, within one organization.

    Scoped to the endpoint's own org and nothing else. A device UUID may also
    name a device in the shared organization (see ``_prepare_run_request_payload``),
    but a UUID is unguessable and ``netbox:demo`` plus a small integer is not:
    honouring shared-org rows here would turn a boundary that a caller cannot
    cross by guessing into one that it can.
    """
    if not refs:
        return {}

    pairs = [(ref.provider_id, ref.external_id) for ref in refs]
    rows = (
        await db.execute(
            select(Device.id, Device.provider_id, Device.external_id).where(
                tuple_(Device.provider_id, Device.external_id).in_(pairs),
                Device.org_id == org_id,
                Device.deleted_at.is_(None),
            )
        )
    ).all()

    return {
        _ProviderDeviceRef(provider_id=row.provider_id, external_id=row.external_id): row.id
        for row in rows
    }


async def _parse_related_targets(
    raw_value: Any,
    *,
    db: AsyncSession,
    org_id: UUID,
) -> dict[str, list[UUID]]:
    """Validate and normalize related_targets payload into RunCreate shape.

    Each entry is either a device UUID, as before, or a provider-scoped
    reference object. Both come out of here as device UUIDs.

    A reference that names no device in this organization is rejected with a
    400 that repeats the reference. That is the same outcome run creation
    gives an unknown UUID (``related_targets contains unknown device IDs``, a
    deliberately loud failure), so the two spellings fail the same way -- and
    naming the reference is what makes the rejection usable: it lands in the
    delivery journal and the ``webhook.rejected`` audit entry, which is where
    an operator looks when NetBox fires before the sync has caught up.

    This does tell a holder of the endpoint secret whether a given pair exists
    in the endpoint's organization. The secret already grants the ability to
    launch runs against that organization's devices, so the answer is not a
    new capability, and the lookup stays confined to that one organization
    (see ``_resolve_provider_device_refs``).
    """
    if raw_value is None:
        return {}
    if not isinstance(raw_value, dict):
        raise HTTPException(status_code=422, detail="related_targets must be an object")

    # Shape first, database second: everything is validated and the provider
    # references collected before a single query runs.
    #
    # The total is capped as well as the reference count. Every target, UUID
    # or reference, ends up as one bind parameter in the run's device lookup,
    # and a run may not have more targets than inventory_max_run_targets
    # anyway; past the driver's 32767-parameter limit the failure would not be
    # an HTTPException and would take the delivery journal row with it.
    max_targets = int(get_settings().inventory_max_run_targets)
    slots: dict[str, list[UUID | _ProviderDeviceRef]] = {}
    refs: set[_ProviderDeviceRef] = set()
    ref_count = 0
    target_count = 0

    for role, raw_targets in raw_value.items():
        if not isinstance(role, str):
            raise HTTPException(status_code=422, detail="related_targets roles must be strings")
        if not isinstance(raw_targets, list):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"related_targets['{role}'] must be an array of device UUIDs "
                    "or provider references"
                ),
            )

        parsed_targets: list[UUID | _ProviderDeviceRef] = []
        for raw_target in raw_targets:
            target_count += 1
            if target_count > max_targets:
                raise HTTPException(
                    status_code=422,
                    detail=f"related_targets carries more than {max_targets} targets",
                )
            if isinstance(raw_target, dict):
                ref_count += 1
                if ref_count > MAX_PROVIDER_DEVICE_REFS:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "related_targets carries more than "
                            f"{MAX_PROVIDER_DEVICE_REFS} provider device references"
                        ),
                    )
                ref = _parse_provider_device_ref(role, raw_target)
                refs.add(ref)
                parsed_targets.append(ref)
                continue
            try:
                parsed_targets.append(UUID(str(raw_target)))
            except (ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"related_targets['{role}'] contains an invalid UUID",
                ) from exc
        slots[role] = parsed_targets

    resolved = await _resolve_provider_device_refs(db, refs, org_id=org_id)

    parsed: dict[str, list[UUID]] = {}
    unresolved: list[tuple[str, _ProviderDeviceRef]] = []
    for role, targets in slots.items():
        device_ids: list[UUID] = []
        for target in targets:
            if isinstance(target, _ProviderDeviceRef):
                device_id = resolved.get(target)
                if device_id is None:
                    if (role, target) not in unresolved:
                        unresolved.append((role, target))
                    continue
                device_ids.append(device_id)
            else:
                device_ids.append(target)
        parsed[role] = device_ids

    if unresolved:
        detail = _unresolved_refs_detail(unresolved)
        logger.warning(
            "webhook related_targets references %d device(s) not in org %s: %s",
            len(unresolved),
            org_id,
            detail,
        )
        raise HTTPException(status_code=400, detail=detail)
    return parsed


# How many unresolved references the 400 detail spells out. The detail is
# copied into the delivery journal and the audit entry, and an external_id can
# be 1024 characters, so the rest are counted rather than listed.
_MAX_UNRESOLVED_REFS_IN_DETAIL = 10


def _unresolved_refs_detail(unresolved: list[tuple[str, _ProviderDeviceRef]]) -> str:
    """The rejection text for references that named no device."""
    shown = [
        f"{role}: provider_id={ref.provider_id!r} external_id={ref.external_id!r}"
        for role, ref in unresolved[:_MAX_UNRESOLVED_REFS_IN_DETAIL]
    ]
    more = len(unresolved) - len(shown)
    tail = f" (and {more} more)" if more > 0 else ""
    return (
        "related_targets names devices not in this organization's inventory: "
        + "; ".join(shown)
        + tail
    )


async def _resolve_run_inputs(
    payload: dict[str, Any],
    *,
    db: AsyncSession,
    org_id: UUID,
) -> tuple[dict[str, Any], dict[str, list[UUID]]]:
    """Resolve run params and target-role mapping from a webhook payload.

    - if params/related_targets keys are provided, use them explicitly
    - otherwise treat the full payload object as params
    """
    if "params" in payload or "related_targets" in payload:
        params = payload.get("params", {})
        if not isinstance(params, dict):
            raise HTTPException(status_code=422, detail="params must be an object")
        related_targets = await _parse_related_targets(
            payload.get("related_targets"), db=db, org_id=org_id
        )
        return params, related_targets

    return payload, {}


# ---------------------------------------------------------------------------
# Main trigger orchestrator
# ---------------------------------------------------------------------------


async def process_webhook_trigger(
    db: AsyncSession,
    endpoint: "WebhookEndpointModel",
    *,
    raw_body: bytes,
    timestamp: str | None,
    signature: str | None,
    auth_header: str | None,
    idempotency_key: str | None,
    source_ip: str | None,
    resolve_secret_value: Any | None = None,
    hook_signature: str | None = None,
    response_headers: dict[str, str] | None = None,
) -> tuple[WebhookTriggerResponse | None, "WebhookDeliveryModel", int]:
    """Verify and execute a webhook trigger.

    Returns (response | None, delivery_record, http_status). A 429 adds its
    ``Retry-After``, when the wait is known, to ``response_headers``.
    The caller is responsible for committing the session and returning the
    HTTP response.
    """
    start = time.monotonic()
    log_ctx: dict[str, Any] = {
        "webhook_endpoint_id": str(endpoint.id),
        "source_ip": source_ip,
    }

    # ── 1. Signature verification ──────────────────────────────────────
    sig_valid = False
    if endpoint.auth_mode == WebhookAuthMode.HMAC_SHA256:
        if not timestamp or not signature:
            logger.warning("Missing signature headers", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Missing X-Hegemony-Signature or X-Hegemony-Timestamp header",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        if not check_replay_window(timestamp, endpoint.replay_window_seconds):
            logger.warning("Timestamp outside replay window", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Timestamp outside replay window",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        # Resolve secret value
        resolved_secret = _normalized_secret(resolve_secret_value)
        if resolved_secret is None:
            logger.warning("No secret configured for HMAC endpoint", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Webhook secret not configured or not resolvable",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        sig_valid = verify_webhook_signature(raw_body, timestamp, signature, resolved_secret)
        if not sig_valid:
            logger.warning("Invalid HMAC signature", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Invalid HMAC signature",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401
    elif endpoint.auth_mode == WebhookAuthMode.HMAC_SHA512:
        # NetBox's signature: hex HMAC-SHA512 of the raw body in X-Hook-Signature.
        failure: str | None = None
        resolved_secret = _normalized_secret(resolve_secret_value)
        if not hook_signature or not hook_signature.strip():
            failure = "Missing X-Hook-Signature header"
        elif resolved_secret is None:
            failure = "Webhook secret not configured or not resolvable"
        else:
            sig_valid = verify_body_signature_sha512(raw_body, hook_signature, resolved_secret)
            if not sig_valid:
                failure = "Invalid HMAC-SHA512 signature"
        if failure is not None:
            logger.warning(failure, extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail=failure,
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401
    elif endpoint.auth_mode == WebhookAuthMode.BEARER:
        resolved_secret = _normalized_secret(resolve_secret_value)
        if resolved_secret is None:
            logger.warning("No secret configured for bearer endpoint", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Webhook secret not configured or not resolvable",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        if not auth_header or not auth_header.startswith("Bearer "):
            logger.warning("Missing bearer authorization header", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Missing Authorization: Bearer <token> header",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        token = auth_header.removeprefix("Bearer ").strip()
        if not token:
            logger.warning("Empty bearer token", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Webhook secret not configured or not resolvable",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401

        sig_valid = hmac.compare_digest(token, resolved_secret)
        if not sig_valid:
            logger.warning("Invalid bearer token", extra=log_ctx)
            delivery, is_duplicate = await create_delivery(
                db,
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                signature_valid=False,
                source_ip=source_ip,
                raw_body=raw_body,
                response_status=401,
                error_detail="Invalid bearer token",
            )
            if is_duplicate:
                return None, delivery, 409
            return None, delivery, 401
    else:
        logger.warning("Unsupported webhook auth mode", extra=log_ctx)
        delivery, is_duplicate = await create_delivery(
            db,
            endpoint_id=endpoint.id,
            idempotency_key=idempotency_key,
            signature_valid=False,
            source_ip=source_ip,
            raw_body=raw_body,
            response_status=401,
            error_detail="Unsupported webhook authentication mode",
        )
        if is_duplicate:
            return None, delivery, 409
        return None, delivery, 401

    # ── 2. Source IP check ─────────────────────────────────────────────
    if not check_source_ip(source_ip or "", endpoint.allowed_source_ips_json):
        logger.warning("Source IP not in allowlist", extra={**log_ctx, "source_ip": source_ip})
        delivery, is_duplicate = await create_delivery(
            db,
            endpoint_id=endpoint.id,
            idempotency_key=idempotency_key,
            signature_valid=sig_valid,
            source_ip=source_ip,
            raw_body=raw_body,
            response_status=403,
            error_detail="Source IP not in allowlist",
        )
        if is_duplicate:
            return None, delivery, 409
        return None, delivery, 403

    # ── 3. Idempotency ─────────────────────────────────────────────────
    existing = await check_idempotency(db, endpoint.id, idempotency_key)
    if existing is not None:
        logger.info("Duplicate idempotency key", extra={**log_ctx, "delivery_id": str(existing.id)})
        return None, existing, 409

    # ── 4. Rate limit ──────────────────────────────────────────────────
    if not check_rate_limit(endpoint.id, endpoint.rate_limit_per_minute):
        logger.warning("Rate limit exceeded", extra=log_ctx)
        delivery, _ = await create_delivery(
            db,
            endpoint_id=endpoint.id,
            # Not recorded: the caller is told to retry, and a stored key would
            # answer that retry with 409 although nothing ran.
            idempotency_key=None,
            signature_valid=sig_valid,
            source_ip=source_ip,
            raw_body=raw_body,
            response_status=429,
            error_detail="Rate limit exceeded",
        )
        if response_headers is not None:
            response_headers.update(rate_limit_retry_headers(endpoint.id))
        return None, delivery, 429

    # ── 5. Resolve the linked flow ─────────────────────────────────────
    if endpoint.flow_id is None:
        delivery, is_duplicate = await create_delivery(
            db,
            endpoint_id=endpoint.id,
            idempotency_key=idempotency_key,
            signature_valid=sig_valid,
            source_ip=source_ip,
            raw_body=raw_body,
            response_status=422,
            error_detail="No linked flow",
        )
        if is_duplicate:
            return None, delivery, 409
        return None, delivery, 422

    # Persist pending delivery before triggering so run execution never
    # starts without a journal entry.
    delivery, is_duplicate = await create_delivery(
        db,
        endpoint_id=endpoint.id,
        idempotency_key=idempotency_key,
        signature_valid=sig_valid,
        source_ip=source_ip,
        raw_body=raw_body,
        response_status=202,
        error_detail=None,
    )
    if is_duplicate:
        return None, delivery, 409

    flow = await db.get(FlowDefinition, endpoint.flow_id)
    if flow is None or flow.deleted_at is not None:
        delivery.response_status = 422
        delivery.error_detail = f"Linked flow not found or deleted: {endpoint.flow_id}"
        delivery.processing_duration_ms = int((time.monotonic() - start) * 1000)
        return None, delivery, 422
    # Tenant integrity: the target flow must belong to the endpoint's org
    # or be a shared-org flow (read-only templates every org may run).
    # Links are org-validated at config time; this guards legacy rows.
    shared_org_id = await resolve_shared_org_id(db, exclude_org_id=endpoint.org_id)
    if flow.org_id != endpoint.org_id and flow.org_id != shared_org_id:
        delivery.response_status = 422
        delivery.error_detail = (
            f"Linked flow is not in the endpoint's organization: {endpoint.flow_id}"
        )
        delivery.processing_duration_ms = int((time.monotonic() - start) * 1000)
        return None, delivery, 422

    try:
        payload_obj = _decode_webhook_payload(raw_body)
    except HTTPException as exc:
        delivery.response_status = 422
        delivery.error_detail = str(exc.detail)
        delivery.processing_duration_ms = int((time.monotonic() - start) * 1000)
        return None, delivery, 422

    # Phase 1: Validate flow inputs before creating the run.
    configured_flow_version = endpoint.flow_version
    try:
        flow_params, flow_related_targets = await _resolve_run_inputs(
            payload_obj, db=db, org_id=endpoint.org_id
        )
        version_to_run = flow.committed_version
        if configured_flow_version is not None:
            requested_version_result = await db.execute(
                select(FlowDefinitionVersion.flow_id).where(
                    FlowDefinitionVersion.flow_id == flow.id,
                    FlowDefinitionVersion.version == configured_flow_version,
                )
            )
            if requested_version_result.scalar_one_or_none() is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Configured flow version {configured_flow_version} not found for "
                        f"flow '{flow.name}'"
                    ),
                )
            version_to_run = configured_flow_version
        if version_to_run is None:
            raise HTTPException(
                status_code=400,
                detail=f"Flow '{flow.name}' has no committed version. Commit the flow first.",
            )
    except HTTPException as exc:
        delivery.response_status = exc.status_code
        delivery.error_detail = str(exc.detail) if exc.detail else "Payload validation failed"
        delivery.processing_duration_ms = int((time.monotonic() - start) * 1000)
        return None, delivery, exc.status_code

    # Phase 2: Inputs validated — create the run.
    triggered_runs: list[WebhookTriggeredRun] = []
    try:
        create_response = await create_run_from_request(
            db,
            RunCreate(
                flow_id=flow.id,
                version=version_to_run,
                name=None,
                related_targets=flow_related_targets,
                params=flow_params,
            ),
            created_by="webhook",
            run_org_id=endpoint.org_id,
            trigger_source=RunTriggerSource.WEBHOOK,
            trigger_origin=RunTriggerOrigin(id=endpoint.id, name=endpoint.name),
        )
    except HTTPException as exc:
        delivery.response_status = exc.status_code
        detail = str(exc.detail) if exc.detail else "Flow trigger failed"
        delivery.error_detail = detail
        if exc.status_code == 429:
            # The flow's run limits: nothing ran, so free the key for the retry.
            delivery.idempotency_key = None
            if response_headers is not None:
                response_headers.update(exc.headers or {})
        delivery.processing_duration_ms = int((time.monotonic() - start) * 1000)
        return None, delivery, exc.status_code

    triggered_runs.append(
        WebhookTriggeredRun(
            target_type=WebhookTargetType.FLOW,
            target_id=flow.id,
            target_name=flow.name,
            run_id=create_response.run_id,
            workflow_id=create_response.workflow_id,
            flow_id=flow.id,
            flow_name=flow.name,
        )
    )

    await emit_audit_log(
        db=db,
        event_type="run.started",
        action=AuditAction.START,
        outcome="success",
        resource_type="run",
        resource_id=str(create_response.run_id),
        actor_sub="system:webhook",
        actor_username="webhook",
        # The public hook route authenticates the endpoint, not a user, so no
        # request org context exists to derive this from; without it the entry
        # would be stored unscoped and vanish from the owning org's audit log.
        org_id=endpoint.org_id,
        after_state={
            "run_id": str(create_response.run_id),
            "workflow_id": create_response.workflow_id,
            "webhook_endpoint_id": str(endpoint.id),
            "webhook_endpoint_name": endpoint.name,
            "flow_id": str(flow.id),
            "flow_name": flow.name,
            "trigger_type": "webhook",
        },
        extra_details={"trigger_source": RunTriggerSource.WEBHOOK.value},
    )
    elapsed_ms = int((time.monotonic() - start) * 1000)

    # ── 6. Upgrade pending delivery to success ────────────────────────
    delivery.response_status = 202
    delivery.error_detail = None
    delivery.run_ids = [str(item.run_id) for item in triggered_runs]
    delivery.processing_duration_ms = elapsed_ms

    # Update last triggered timestamp
    endpoint.last_triggered_at = datetime.now(UTC)

    log_ctx["delivery_id"] = str(delivery.id)
    log_ctx["run_ids"] = [str(item.run_id) for item in triggered_runs]
    logger.info("Webhook trigger accepted", extra=log_ctx)

    response = WebhookTriggerResponse(
        delivery_id=delivery.id,
        triggered_runs=triggered_runs,
    )
    return response, delivery, 202
