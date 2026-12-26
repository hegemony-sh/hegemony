# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Built-in ``s3`` storage kind.

Config semantics: an empty config (or absent credential refs) keeps the
repository in *platform-credential mode* — operations use the deployment's
``HEGEMONY_S3_*`` connection and the endpoint must match the platform
endpoint. Setting BOTH credential refs switches the repository to *per-repo
mode*: refs are resolved at use time in the owning org's secret namespace and
any validated endpoint is allowed. ``region``/``external_url`` refine the
per-repo connection only; in platform mode the platform connection is used
wholesale. ``direct_download_url`` works in either mode: it lets targets
fetch the repository's files straight from a web server in front of the
bucket, without logging in (see :func:`direct_download_url`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from packages.core.settings import get_settings

from .registry import StorageConnectionTestOutcome, register_storage_kind

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ...models import FileRepository
    from ..s3_client import S3Connection

logger = logging.getLogger(__name__)

#: Longest reading a repository's two credentials may take together, building the
#: clients of the backends that hold them included.
CREDENTIAL_READ_TIMEOUT_SECONDS = 30.0

_TEST_CONNECTION_TIMEOUT_SECONDS = 10.0
# The timeout above ends the wait, not the thread. With botocore's defaults (60
# seconds a try, five tries) a test of an endpoint that does not answer would
# hold a thread of the shared pool for minutes, and tests repeat unasked.
_TEST_CLIENT_CONFIG: dict[str, Any] = {
    "retries": {"total_max_attempts": 2, "mode": "standard"},
    "connect_timeout": 4,
    "read_timeout": 10,
}

# Matches schemas.GIT_SECRET_REF_MAX_LENGTH — the shared budget for secret
# template refs across subsystems.
_SECRET_REF_MAX_LENGTH = 1024


class S3RepositoryConfig(BaseModel):
    """Per-repository connection settings for the ``s3`` kind."""

    model_config = ConfigDict(extra="forbid")

    access_key_id_ref: str | None = Field(
        None,
        max_length=_SECRET_REF_MAX_LENGTH,
        description=(
            "Secret template ref resolving to the S3 access key id "
            "(resolved in the owning organization's secret namespace)"
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    secret_access_key_ref: str | None = Field(
        None,
        max_length=_SECRET_REF_MAX_LENGTH,
        description=(
            "Secret template ref resolving to the S3 secret access key "
            "(resolved in the owning organization's secret namespace)"
        ),
        json_schema_extra={"x_secret_ref": True},
    )
    region: str | None = Field(
        None,
        max_length=64,
        description="S3 region for per-repo connections (defaults to the platform region)",
    )
    external_url: str | None = Field(
        None,
        max_length=500,
        description=(
            "Client-reachable base URL substituted into presigned URLs for "
            "browser downloads (per-repo connections only)"
        ),
    )
    direct_download_url: str | None = Field(
        None,
        max_length=500,
        description=(
            "Base URL at which targets download this repository's files directly, "
            "WITHOUT logging in: the file's object key is appended to it. Point it at "
            "the bucket's root (a public bucket, or a web server serving the bucket's "
            "directory). Empty: targets download through the API with a short-lived link"
        ),
    )
    allow_insecure_url: bool = Field(
        False,
        description=(
            "Permit http:// and private/loopback endpoints for THIS repository only "
            "(disables the SSRF guard — enable only for trusted, self-contained "
            "networks such as the bundled in-cluster object store)"
        ),
    )

    @field_validator("external_url")
    @classmethod
    def validate_external_url(cls, v: str | None) -> str | None:
        """Require an absolute http(s) URL and drop any trailing slash."""
        if v is None:
            return v
        cleaned = v.strip().rstrip("/")
        parts = urlsplit(cleaned)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("External URL must be an absolute http(s) URL")
        return cleaned

    @field_validator("direct_download_url")
    @classmethod
    def validate_direct_download_url(cls, v: str | None) -> str | None:
        """Require an absolute http(s) URL without query, fragment or credentials."""
        if v is None:
            return v
        cleaned = v.strip().rstrip("/")
        if not cleaned:
            return None
        parts = urlsplit(cleaned)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("Direct download URL must be an absolute http(s) URL")
        # Network devices' HTTP clients often choke on a query string (on a
        # Cisco command line '?' opens the help), and a credential in the
        # address would be handed to every target and every step output.
        if parts.query or parts.fragment or "?" in cleaned or "#" in cleaned:
            raise ValueError("Direct download URL must not have a query string or fragment")
        if parts.username is not None or parts.password is not None:
            raise ValueError("Direct download URL must not carry a user name or password")
        return cleaned

    @model_validator(mode="after")
    def validate_credential_refs(self) -> S3RepositoryConfig:
        """Require both credential refs together, or neither."""
        if bool(self.access_key_id_ref) != bool(self.secret_access_key_ref):
            raise ValueError("access_key_id_ref and secret_access_key_ref must be set together")
        return self


def uses_custom_credentials(config: Mapping[str, Any] | None) -> bool:
    """True when ``config`` switches the repository to per-repo credential mode."""
    if not config:
        return False
    return bool(config.get("access_key_id_ref")) and bool(config.get("secret_access_key_ref"))


def direct_download_url(config: Mapping[str, Any] | None, object_key: str) -> str | None:
    """The address a target downloads ``object_key`` at directly, or None when not set.

    ``<direct_download_url>/<object key>``, each key segment percent-encoded.
    Object keys end with the file's name and carry no query string, so the
    address suits network devices' HTTP clients as the API's own links do.
    """
    base = str((config or {}).get("direct_download_url") or "").strip().rstrip("/")
    if not base:
        return None
    return f"{base}/{quote(object_key.lstrip('/'), safe='/')}"


async def resolve_s3_connection(db: AsyncSession, repo: FileRepository) -> S3Connection:
    """Resolve ``repo``'s connection (platform mode or per-repo refs).

    Per-repo credential refs are resolved in the OWNING org's namespace (see
    ``connections.build_owning_org_resolver``); resolved values live only in
    the returned connection object and locals are dropped in ``finally``.
    """
    from ..s3_client import S3Connection, platform_connection

    config = dict(repo.config or {})
    if not uses_custom_credentials(config):
        return platform_connection()

    from .connections import StorageConnectionError, build_owning_org_resolver

    deadline = time.monotonic() + CREDENTIAL_READ_TIMEOUT_SECONDS
    access_key: str | None = None
    secret_key: str | None = None
    try:
        resolver = await build_owning_org_resolver(
            db, repo, timeout=CREDENTIAL_READ_TIMEOUT_SECONDS
        )

        def read_credentials() -> tuple[str, str]:
            return (
                resolver.resolve_string(str(config["access_key_id_ref"])),
                resolver.resolve_string(str(config["secret_access_key_ref"])),
            )

        # Secret backends answer over blocking clients: read on a thread, so a
        # slow one does not hold up every other request.
        access_key, secret_key = await asyncio.wait_for(
            asyncio.to_thread(read_credentials), timeout=deadline - time.monotonic()
        )
        return S3Connection(
            endpoint_url=repo.endpoint_url,
            region=str(config.get("region") or get_settings().s3_region),
            access_key_id=access_key,
            secret_access_key=secret_key,
            external_url=str(config["external_url"]) if config.get("external_url") else None,
            is_platform=False,
        )
    except TimeoutError as exc:
        raise StorageConnectionError(
            f"File repository '{repo.name}' connection failed (reading its credentials timed out)",
            error_kind="network",
        ) from exc
    finally:
        access_key = None
        secret_key = None


def _outcome_from_exception(exc: Exception) -> StorageConnectionTestOutcome:
    """Map a boto/botocore failure onto the test-connection error taxonomy.

    Messages are built from error codes and exception class names only —
    never from credentials or request parameters.
    """
    from botocore.exceptions import (
        BotoCoreError,
        ClientError,
        ConnectTimeoutError,
        EndpointConnectionError,
    )

    if isinstance(exc, ClientError):
        response = exc.response if isinstance(exc.response, dict) else {}
        code = str((response.get("Error") or {}).get("Code") or "")
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if code in {"InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied", "403"} or (
            status == 403
        ):
            return StorageConnectionTestOutcome(
                ok=False,
                message=f"Authentication failed ({code or status})",
                error_kind="auth",
            )
        if code in {"NoSuchBucket", "404"} or status == 404:
            return StorageConnectionTestOutcome(
                ok=False,
                message="Bucket not found",
                error_kind="bucket_not_found",
            )
        return StorageConnectionTestOutcome(
            ok=False,
            message=f"S3 request failed ({code or status or 'ClientError'})",
            error_kind="unknown",
        )
    if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError)):
        return StorageConnectionTestOutcome(
            ok=False,
            message="Could not connect to the endpoint",
            error_kind="network",
        )
    if isinstance(exc, ValueError):
        # botocore raises ValueError for malformed endpoint URLs.
        return StorageConnectionTestOutcome(
            ok=False,
            message="Endpoint URL is invalid",
            error_kind="endpoint_invalid",
        )
    if isinstance(exc, BotoCoreError):
        return StorageConnectionTestOutcome(
            ok=False,
            message=f"S3 request failed ({type(exc).__name__})",
            error_kind="network",
        )
    return StorageConnectionTestOutcome(
        ok=False,
        message=f"Connection test failed ({type(exc).__name__})",
        error_kind="unknown",
    )


async def test_s3_connection(
    repo: FileRepository, conn: S3Connection
) -> StorageConnectionTestOutcome:
    """Probe bucket reachability and listability with ``conn``'s identity."""
    from ..s3_client import get_s3_client

    def _probe() -> None:
        client = get_s3_client(conn, config_overrides=_TEST_CLIENT_CONFIG)
        client.head_bucket(Bucket=repo.bucket)
        client.list_objects_v2(Bucket=repo.bucket, Prefix=repo.prefix, MaxKeys=1)

    try:
        await asyncio.wait_for(asyncio.to_thread(_probe), timeout=_TEST_CONNECTION_TIMEOUT_SECONDS)
    except TimeoutError:
        return StorageConnectionTestOutcome(
            ok=False, message="Connection timed out", error_kind="network"
        )
    except Exception as exc:  # noqa: BLE001 - mapped onto the outcome taxonomy
        return _outcome_from_exception(exc)
    return StorageConnectionTestOutcome(
        ok=True, message=f"Bucket '{repo.bucket}' is reachable and listable"
    )


register_storage_kind(
    kind="s3",
    display_name="S3-compatible object storage",
    description="Amazon S3 or any S3-compatible endpoint (Versity, Ceph RGW, Garage, …)",
    config_model=S3RepositoryConfig,
    resolve_connection=resolve_s3_connection,
    test_connection=test_s3_connection,
)
