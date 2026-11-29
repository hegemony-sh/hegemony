# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry extension's lifecycle hooks.

Turning the extension on checks the token signing key, makes the registry's
bucket and gets zot's own S3 key ready when one is set, so a platform admin
learns at once what is missing. While it is on, every API start (and the
start right after turning it on) does the same again, writes the token public
key where zot reads it, and fails the image imports an API stopped in the
middle of. Stopping the API fails the imports still running in it.

Turning the extension off keeps everything: images, transfers, the bucket.
"""

from __future__ import annotations

import asyncio

from packages.core.extensions import ExtensionContext

from .services.registry_tokens import load_signing_key, signer_for, write_public_key
from .settings import RegistrySettings, registry_settings

#: How long turning the extension on waits for the object store to answer.
ENABLE_STORE_WAIT_SECONDS = 10.0


def _settings(context: ExtensionContext) -> RegistrySettings:
    settings = context.extension_settings
    return settings if isinstance(settings, RegistrySettings) else registry_settings()


async def _ensure_bucket(settings: RegistrySettings, *, wait_seconds: float) -> str | None:
    """Make the registry's bucket; returns why it could not, or None.

    zot never creates its bucket, so the API does, whether the object store
    is the internal one or the operator's (the platform's S3 key then needs
    CreateBucket, or the bucket is made beforehand).
    """
    from apps.api.services.storage.bootstrap import bootstrap_buckets

    result = await asyncio.to_thread(
        bootstrap_buckets, buckets=[settings.bucket], wait_seconds=wait_seconds
    )
    if not result.reachable:
        return f"the object store is not reachable, so the bucket {settings.bucket} was not made"
    if result.buckets_refused:
        return (
            f"the object store refused to make the bucket {settings.bucket} "
            "(give the platform's S3 key CreateBucket, or make the bucket beforehand)"
        )
    return None


async def _ensure_zot_s3_key(settings: RegistrySettings) -> str | None:
    """Get zot's own S3 key ready (see :mod:`.services.zot_s3_key`); returns why not, or None."""
    from .services.zot_s3_key import ensure_zot_s3_key

    return await asyncio.to_thread(ensure_zot_s3_key, settings)


def publish_public_key(context: ExtensionContext, settings: RegistrySettings) -> str | None:
    """Write the token public key where zot reads it; returns the path written.

    The overlay shares the directory between the API and zot. Nothing is
    written when the path is empty (a deployment that hands zot the key some
    other way, or the tests).
    """
    path = settings.token_public_key_path.strip()
    if not path:
        return None
    signer = signer_for(settings.token_key)
    try:
        write_public_key(signer.key, path)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write the registry token public key to {path} "
            f"(HEGEMONY_REGISTRY_TOKEN_PUBLIC_KEY_PATH): {exc}. zot reads the key there."
        ) from exc
    context.logger.info(
        "Platform registry: token public key %s written to %s",
        signer.key_id,
        path,
        extra={"key_id": signer.key_id, "path": path},
    )
    return path


async def on_enable(context: ExtensionContext) -> None:
    """Refuse to turn on without a signing key or a bucket; the message says which."""
    settings = _settings(context)
    load_signing_key(settings.token_key)
    problem = await _ensure_bucket(settings, wait_seconds=ENABLE_STORE_WAIT_SECONDS)
    if problem is not None:
        raise RuntimeError(f"The registry needs its bucket: {problem}.")
    problem = await _ensure_zot_s3_key(settings)
    if problem is not None:
        raise RuntimeError(f"zot's own S3 key does not work: {problem}.")


async def startup(context: ExtensionContext) -> None:
    """Get the registry ready in this API process."""
    from .services import image_transfers

    settings = _settings(context)
    load_signing_key(settings.token_key)
    problem = await _ensure_bucket(settings, wait_seconds=60.0)
    if problem is not None:
        # zot cannot store images until the bucket exists, but steps still
        # run (they pull from upstream when the registry does not answer).
        context.logger.warning("Platform registry: %s", problem)
    else:
        # zot does not start while its key does not work; steps go on as above.
        problem = await _ensure_zot_s3_key(settings)
        if problem is not None:
            context.logger.warning("Platform registry: zot's own S3 key does not work: %s", problem)
    publish_public_key(context, settings)
    # An import runs inside the API that accepted it; one still queued or
    # running whose lease ran out has nobody left to finish it.
    await image_transfers.recover_interrupted_transfers()


async def shutdown(context: ExtensionContext) -> None:
    """Fail the imports still running in this process, so their rows say so at once."""
    from .services import image_transfers

    await image_transfers.shutdown()
