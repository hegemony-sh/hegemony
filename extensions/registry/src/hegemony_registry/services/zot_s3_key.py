# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""zot's own key to the object store, apart from the platform's.

With ``HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID`` and
``HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY`` set, the registry overlay gives zot
that key instead of the platform's ``HEGEMONY_S3_*`` key, which reaches every
bucket. On the bundled object store (``HEGEMONY_S3_INTERNAL_ENABLED``, the
Versity S3 Gateway) the API makes the key an account of the gateway's user
store, with the ``user`` role, which reaches only the buckets it owns, and
makes that account the owner of the registry's bucket. It does so at every
start, so a changed secret takes effect at the next API start (restart the
registry after it). On an object store of the operator's own, the operator
makes such a key; the API only checks it.

Either way the API then checks that the key reaches the registry's bucket,
and warns when it reaches the platform's bucket too: then it keeps nothing
apart.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape

import httpx

if TYPE_CHECKING:
    from apps.api.services.s3_client import S3Connection
    from packages.core.settings import Settings

    from ..settings import RegistrySettings

logger = logging.getLogger(__name__)

#: The gateway role that reaches only the buckets its account owns.
ACCOUNT_ROLE = "user"
#: How long one call of the gateway's admin API may take.
ADMIN_TIMEOUT_SECONDS = 10.0

_CODE_RE = re.compile(r"<Code>([^<]+)</Code>")


def _code(text: str) -> str:
    match = _CODE_RE.search(text)
    return match.group(1) if match else ""


def _admin(
    platform: S3Connection,
    path: str,
    query: dict[str, str] | None = None,
    body: bytes = b"",
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[int, str]:
    """One call of the gateway's admin API, signed with the platform's (root) key.

    Returns the HTTP status and the error code of the answer (empty when it
    has none). Raises ``httpx.HTTPError`` when the gateway does not answer.
    """
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    url = platform.endpoint_url.rstrip("/") + path
    if query:
        url += "?" + urlencode(query)
    request = AWSRequest(
        method="PATCH",
        url=url,
        data=body,
        headers={"X-Amz-Content-Sha256": hashlib.sha256(body).hexdigest()},
    )
    SigV4Auth(
        Credentials(platform.access_key_id, platform.secret_access_key), "s3", platform.region
    ).add_auth(request)
    with httpx.Client(transport=transport, timeout=ADMIN_TIMEOUT_SECONDS) as client:
        response = client.request("PATCH", url, content=body, headers=dict(request.headers.items()))
    return response.status_code, _code(response.text)


def _answer(status: int, code: str) -> str:
    return f"{code} (HTTP {status})" if code else f"HTTP {status}"


def make_gateway_account(
    platform: S3Connection,
    access_key_id: str,
    secret_access_key: str,
    bucket: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> str | None:
    """Make the account on the bundled gateway and give it the bucket; returns why not, or None.

    The account is created, or its secret and role are set again when it
    exists; then it is made the owner of ``bucket``. Every step is safe to
    repeat.
    """
    key = escape(access_key_id)
    secret = escape(secret_access_key)
    try:
        status, code = _admin(
            platform,
            "/create-user",
            body=(
                f"<Account><Access>{key}</Access><Secret>{secret}</Secret>"
                f"<Role>{ACCOUNT_ROLE}</Role></Account>"
            ).encode(),
            transport=transport,
        )
        if status == 409 or code == "XAdminUserExists":
            status, code = _admin(
                platform,
                "/update-user",
                {"access": access_key_id},
                (
                    f"<MutableProps><Secret>{secret}</Secret>"
                    f"<Role>{ACCOUNT_ROLE}</Role></MutableProps>"
                ).encode(),
                transport=transport,
            )
        if status >= 300:
            return f"the gateway did not make the account {access_key_id}: {_answer(status, code)}"
        status, code = _admin(
            platform,
            "/change-bucket-owner/",
            {"bucket": bucket, "owner": access_key_id},
            transport=transport,
        )
        if status >= 300:
            return (
                f"the gateway did not make {access_key_id} the owner of the bucket {bucket}: "
                f"{_answer(status, code)}"
            )
    except httpx.HTTPError as exc:
        return f"the gateway's admin API did not answer: {exc}"
    return None


def _reach(client: Any, bucket: str) -> str:
    """``ok``, or the S3 error code of listing ``bucket`` (``unreachable`` without an answer)."""
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        client.list_objects_v2(Bucket=bucket, MaxKeys=1)
    except ClientError as exc:
        error = exc.response.get("Error") or {}
        return str(error.get("Code") or "error")
    except BotoCoreError:
        return "unreachable"
    return "ok"


def _refusal(code: str, access_key_id: str, bucket: str) -> str:
    if code == "InvalidAccessKeyId":
        return f"the object store does not know the key {access_key_id}"
    if code == "SignatureDoesNotMatch":
        return (
            f"the object store refuses the secret of the key {access_key_id} "
            "(HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY)"
        )
    if code in ("AccessDenied", "403"):
        return f"the key {access_key_id} may not use the bucket {bucket}"
    if code == "NoSuchBucket":
        return f"the bucket {bucket} does not exist"
    if code == "unreachable":
        return "the object store is not reachable"
    return f"the object store answered {code} for the key {access_key_id}"


def ensure_zot_s3_key(
    registry: RegistrySettings,
    settings: Settings | None = None,
    *,
    platform: S3Connection | None = None,
    transport: httpx.BaseTransport | None = None,
    client_factory: Callable[[S3Connection], Any] | None = None,
) -> str | None:
    """Get zot's own key ready and check it; returns why it does not work, or None.

    Nothing to do while ``HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID`` is unset: zot
    then stores under the platform's key. Synchronous (boto3 and httpx);
    callers on the event loop run it in a thread. ``platform`` is the
    platform's connection (``HEGEMONY_S3_*`` when omitted); ``transport`` and
    ``client_factory`` stand in for the gateway and the S3 client in tests.
    """
    from apps.api.services.s3_client import get_s3_client, platform_connection
    from apps.api.services.storage.bootstrap import BOOTSTRAP_CLIENT_CONFIG
    from packages.core.settings import get_settings

    if not registry.zot_s3_access_key_id:
        return None
    settings = settings or get_settings()
    if platform is None:
        try:
            platform = platform_connection()
        except ValueError as exc:
            return str(exc)
    access_key_id = registry.zot_s3_access_key_id
    if access_key_id == platform.access_key_id:
        return (
            "HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID is the platform's own key "
            "(HEGEMONY_S3_ACCESS_KEY_ID); give zot a key of its own, or leave it unset"
        )
    zot = replace(
        platform,
        access_key_id=access_key_id,
        secret_access_key=registry.zot_s3_secret_access_key,
        external_url=None,
        is_platform=False,
    )

    made = None
    if settings.s3_internal_enabled:
        made = make_gateway_account(
            platform,
            access_key_id,
            registry.zot_s3_secret_access_key,
            registry.bucket,
            transport=transport,
        )

    def connect(conn: S3Connection) -> Any:
        if client_factory is not None:
            return client_factory(conn)
        return get_s3_client(conn, config_overrides=BOOTSTRAP_CLIENT_CONFIG)

    client = connect(zot)
    reach = _reach(client, registry.bucket)
    if reach != "ok":
        problem = _refusal(reach, access_key_id, registry.bucket)
        return f"{problem} ({made})" if made else problem
    if made:
        # A store with the internal flag that is not the bundled gateway, and a
        # key its operator made: the key works, which is what counts.
        logger.info(
            "Platform registry: zot's S3 key %s works, though the API did not set it up: %s",
            access_key_id,
            made,
            extra={"access_key_id": access_key_id},
        )
    platform_bucket = settings.s3_bucket
    if (
        platform_bucket
        and platform_bucket != registry.bucket
        and _reach(client, platform_bucket) == "ok"
    ):
        logger.warning(
            "Platform registry: zot's S3 key %s reaches the platform's bucket %s too, so it "
            "keeps nothing apart; limit it to the bucket %s",
            access_key_id,
            platform_bucket,
            registry.bucket,
            extra={"access_key_id": access_key_id},
        )
    return None
