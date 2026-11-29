# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the registry extension makes in the object store when it starts, for the round-trip job.

In a deployment the registry extension makes the registry's bucket when it
starts and, with ``HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID`` set, zot's own account
in the bundled gateway's user store, owning the bucket. The registry
round-trip job runs this against its gateway, with the same settings, before
it starts zot under that account, so zot stores under exactly what the API
makes::

    HEGEMONY_S3_ENDPOINT_URL=http://127.0.0.1:9000 \\
    HEGEMONY_S3_ACCESS_KEY_ID=... HEGEMONY_S3_SECRET_ACCESS_KEY=... \\
    HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID=... HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY=... \\
    uv run python -m tests.integration.registry_store_setup
"""

from __future__ import annotations

import os

# The platform settings insist on these; nothing here uses them.
os.environ.setdefault("HEGEMONY_DATABASE_URL", "postgresql+asyncpg://x:x@localhost/x")
os.environ.setdefault("HEGEMONY_TEMPORAL_HOST", "localhost:7233")
os.environ.setdefault("HEGEMONY_AUTH_DISABLED", "true")


def main() -> int:
    from apps.api.services.storage.bootstrap import bootstrap_buckets
    from hegemony_registry.services.zot_s3_key import ensure_zot_s3_key
    from hegemony_registry.settings import RegistrySettings

    registry = RegistrySettings()
    made = bootstrap_buckets(buckets=[registry.bucket], wait_seconds=30)
    if not made.reachable or made.buckets_refused:
        print(f"The bucket {registry.bucket} was not made: {made.as_notes()}")
        return 1
    problem = ensure_zot_s3_key(registry)
    if problem is not None:
        print(f"zot's own S3 key does not work: {problem}")
        return 1
    print(f"The bucket {registry.bucket} is ready, owned by {registry.zot_s3_access_key_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
