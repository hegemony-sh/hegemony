# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry extension's own settings, from ``HEGEMONY_REGISTRY_*``.

The platform builds them once, when it discovers the extension, and refuses
the extension with the validation errors when they do not validate. The
registry's host name is not here: ``HEGEMONY_REGISTRY_HOST`` stays a platform
setting, because the worker names the images a build step keeps in the
sandbox under it with or without the registry.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: The extension's id: its entry-point name, its routes' gate and its audit entries.
EXTENSION_ID = "registry"


def _base_url(value: str, variable: str, what: str) -> str:
    """``value`` without a trailing slash, when it is an HTTP(S) base URL with a host.

    No path, query or fragment: the clients add their own paths to it.
    """
    url = value.strip().rstrip("/")
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            f"{variable} must be {what}: http:// or https://, a host, and no path, query "
            f"or fragment, got '{value}'."
        )
    return url


#: An S3 access key id zot's own key may have: what stores hand out, and safe in
#: the gateway admin API's query strings.
_S3_ACCESS_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{3,128}$")

#: A duration as zot's configuration took it: hours, minutes and seconds, each
#: optional but in that order (720h, 1h30m), or a bare 0.
_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def duration_days(value: str) -> int:
    """A duration such as ``720h`` in whole days, rounded up; ``0`` is 0.

    Raises ValueError for anything else.
    """
    text = value.strip()
    if text == "0":
        return 0
    match = _DURATION_RE.fullmatch(text)
    if not text or match is None:
        raise ValueError(
            "HEGEMONY_REGISTRY_CACHE_RETENTION must be a duration in hours, minutes and "
            f"seconds, such as 720h, or 0 for never; got {value!r}."
        )
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return -(-total // 86400)


class RegistrySettings(BaseSettings):
    """What the platform registry needs, read from ``HEGEMONY_REGISTRY_*``."""

    model_config = SettingsConfigDict(
        env_prefix="HEGEMONY_REGISTRY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    url: str = Field(
        default="http://registry.hegemony.internal",
        description=(
            "Base URL the worker reaches the platform registry's HTTP API at, scheme "
            "included, no path. Env: HEGEMONY_REGISTRY_URL"
        ),
    )
    backend_url: str = Field(
        default="",
        description=(
            "Base URL the API reaches zot at for the Container Images pages (listing and "
            "deleting, with tokens the API signs itself). Empty: HEGEMONY_REGISTRY_URL, "
            "which is zot on the compose network. Set it only for a registry the API "
            "reaches by another address. Scheme included, no path. "
            "Env: HEGEMONY_REGISTRY_BACKEND_URL"
        ),
    )
    token_key: str = Field(
        default="",
        # Never shown in Settings -> Platform Configuration, only whether it is set.
        json_schema_extra={"secret": True},
        description=(
            "Key the API signs the registry's bearer tokens with: a secret of at least 32 "
            "characters (openssl rand -hex 32) the Ed25519 key is derived from, or a "
            "PEM-encoded Ed25519 private key. zot verifies tokens with the matching public "
            "key, which the API writes when the extension starts (see "
            "HEGEMONY_REGISTRY_TOKEN_PUBLIC_KEY_PATH). The extension cannot be turned on "
            "without it. Rotate by changing it and restarting api, then registry. "
            "Env: HEGEMONY_REGISTRY_TOKEN_KEY"
        ),
    )
    token_public_key_path: str = Field(
        default="",
        description=(
            "File the API writes the registry token public key (PEM) to when the extension "
            "is turned on and at every API start while it is on, where zot reads it (its "
            "bearer cert setting); the registry overlay shares the directory between the "
            "two. Empty: not written. Env: HEGEMONY_REGISTRY_TOKEN_PUBLIC_KEY_PATH"
        ),
    )
    bucket: str = Field(
        default="hegemony-registry",
        description=(
            "Bucket the platform registry stores images in, created when the extension is "
            "turned on and at every API start while it is on (with an external object "
            "store, the platform's S3 key then needs CreateBucket, or create the bucket "
            "beforehand). Env: HEGEMONY_REGISTRY_BUCKET"
        ),
    )
    zot_s3_access_key_id: str = Field(
        default="",
        description=(
            "zot's own S3 access key, in place of the platform's HEGEMONY_S3_ACCESS_KEY_ID, "
            "which reaches every bucket. On the bundled object store the API makes it an "
            "account that reaches only the registry's bucket, at every start; with an "
            "external object store, make such a key yourself. Empty: zot uses the "
            "platform's key. Set it with HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY. "
            "Env: HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID"
        ),
    )
    zot_s3_secret_access_key: str = Field(
        default="",
        # Never shown in Settings -> Platform Configuration, only whether it is set.
        json_schema_extra={"secret": True},
        description=(
            "Secret of zot's own S3 key (HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID), at least 16 "
            "characters (openssl rand -hex 32). After changing it, restart api, then registry. "
            "Env: HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY"
        ),
    )
    transfer_max_upload_bytes: int = Field(
        default=1_073_741_824,  # 1 GiB
        ge=1_048_576,
        description=(
            "Largest image archive the API takes as an upload (Container Images → Import "
            "image), in bytes. The web image's own limit on that route is 2 GiB, so a larger "
            "value only helps clients that reach the API directly. "
            "Env: HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES"
        ),
    )
    transfer_dir: str = Field(
        default="",
        description=(
            "Directory where the API keeps uploaded image archives until their images are "
            "pushed. It needs room for the largest uploads in flight; files are removed when "
            "the import ends and at startup. Empty: the system's temporary directory. "
            "Env: HEGEMONY_REGISTRY_TRANSFER_DIR"
        ),
    )

    cache_retention: str = Field(
        default="720h",
        description=(
            'Starting value of the Retention page\'s "Delete a cached copy nobody used for" '
            "(Artifacts → Container Images → Retention), until a platform admin saves the "
            "page: a duration in hours, minutes and seconds such as 720h (30 days, rounded up "
            "to whole days), or 0 for never. Env: HEGEMONY_REGISTRY_CACHE_RETENTION"
        ),
    )

    @field_validator("url")
    @classmethod
    def _url_is_a_base_url(cls, value: str) -> str:
        return _base_url(value, "HEGEMONY_REGISTRY_URL", "the registry's base URL")

    @field_validator("backend_url")
    @classmethod
    def _backend_url_is_a_base_url(cls, value: str) -> str:
        if not value.strip():
            return ""
        return _base_url(value, "HEGEMONY_REGISTRY_BACKEND_URL", "zot's base URL")

    @field_validator("bucket")
    @classmethod
    def _bucket_is_named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("HEGEMONY_REGISTRY_BUCKET must name the bucket the registry uses.")
        return value.strip()

    @field_validator("zot_s3_access_key_id")
    @classmethod
    def _s3_access_key_id_is_plain(cls, value: str) -> str:
        key = value.strip()
        if key and not _S3_ACCESS_KEY_RE.fullmatch(key):
            raise ValueError(
                "HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID must be 3 to 128 letters, digits, dots, "
                f"dashes or underscores, got '{value}'."
            )
        return key

    @model_validator(mode="after")
    def _s3_key_is_whole(self) -> RegistrySettings:
        if bool(self.zot_s3_access_key_id) != bool(self.zot_s3_secret_access_key):
            raise ValueError(
                "Set HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID and HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY "
                "together (zot's own S3 key), or neither (zot uses the platform's key)."
            )
        if self.zot_s3_secret_access_key and (
            len(self.zot_s3_secret_access_key) < 16
            or self.zot_s3_secret_access_key != self.zot_s3_secret_access_key.strip()
        ):
            raise ValueError(
                "HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY must be at least 16 characters with no "
                "space at either end (openssl rand -hex 32)."
            )
        return self

    @field_validator("cache_retention")
    @classmethod
    def _cache_retention_is_a_duration(cls, value: str) -> str:
        duration_days(value)
        return value.strip()

    @property
    def cache_retention_days(self) -> int:
        """``cache_retention`` in whole days, rounded up; 0 means never."""
        return duration_days(self.cache_retention)

    @property
    def zot_url(self) -> str:
        """Where the API reaches zot: the backend URL, else the registry URL."""
        return self.backend_url or self.url


def registry_settings() -> RegistrySettings:
    """The settings the platform built for the installed extension.

    Outside a platform that discovered the extension (a script, a test that
    imports a module directly), settings read from the environment now.
    """
    from packages.core.extensions import get_extension

    installed = get_extension(EXTENSION_ID)
    if installed is not None and isinstance(installed.settings, RegistrySettings):
        return installed.settings
    return RegistrySettings()
