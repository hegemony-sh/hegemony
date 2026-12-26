# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The API's token endpoint behind a fixed token table, for the CI round trip.

The registry round-trip job (``registry-compat`` in ``.github/workflows``)
starts zot with bearer authentication and names this process as the token
endpoint instead of the API: the same
:func:`~hegemony_registry.routers.registry.evaluate_token_request` the route uses,
and the same signing code, with the database replaced by environment
variables::

    HEGEMONY_TEST_REGISTRY_TOKEN_KEY        the signing secret (as HEGEMONY_REGISTRY_TOKEN_KEY)
    HEGEMONY_TEST_REGISTRY_TOKENS           "token=scope,token=scope" (Basic passwords)
    HEGEMONY_TEST_REGISTRY_SHARED_SLUG      the shared organization's slug (optional)
    HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH  where to write the public key zot reads (optional)

Run it with ``python -m tests.integration.registry_token_stub``; it writes
the public key first, then listens on ``HOST`` (default ``127.0.0.1``: zot
never calls the token endpoint, only clients do, and the CI job's client is
on the runner) and ``PORT`` (default 8765).
"""

from __future__ import annotations

import os

# The API package reads its settings at import; give the stub the same
# stand-ins scripts/export-openapi.py uses, without touching a real service.
os.environ.setdefault("HEGEMONY_DATABASE_URL", "postgresql+asyncpg://x:x@localhost/x")
os.environ.setdefault("HEGEMONY_TEMPORAL_HOST", "localhost:7233")
os.environ.setdefault("HEGEMONY_AUTH_DISABLED", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

from fastapi import FastAPI, Query, Request, Response  # noqa: E402

from hegemony_registry.routers.registry import (  # noqa: E402
    TokenHolder,
    evaluate_token_request,
    oauth2_token_not_offered,
)
from hegemony_registry.services.registry_tokens import signer_for, write_public_key  # noqa: E402


def token_table(spec: str) -> dict[str, str]:
    """Parse ``token=scope,token=scope`` into a password → scope map."""
    table: dict[str, str] = {}
    for entry in spec.split(","):
        token, separator, scope = entry.strip().partition("=")
        if separator and token and scope:
            table[token] = scope
    return table


def write_public_key_if_configured() -> str | None:
    """Write the public key where ``HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH`` says, if set."""
    path = os.environ.get("HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH", "")
    if not path:
        return None
    signer = signer_for(os.environ["HEGEMONY_TEST_REGISTRY_TOKEN_KEY"])
    return str(write_public_key(signer.key, path))


def build_app() -> FastAPI:
    app = FastAPI(title="registry token stub", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/registry/token")
    async def token(
        request: Request,
        service: str | None = Query(default=None),
        scope: list[str] = Query(default=[]),
    ) -> Response:
        tokens = token_table(os.environ.get("HEGEMONY_TEST_REGISTRY_TOKENS", ""))
        shared = os.environ.get("HEGEMONY_TEST_REGISTRY_SHARED_SLUG", "") or None

        async def holder_of(credential: str) -> TokenHolder | None:
            holder_scope = tokens.get(credential)
            if holder_scope is None:
                return None
            return TokenHolder(subject=f"test:{holder_scope}", scope=holder_scope)

        async def shared_slug() -> str | None:
            return shared

        return await evaluate_token_request(
            authorization=request.headers.get("Authorization", ""),
            service=service,
            scopes=scope,
            signer=signer_for(os.environ["HEGEMONY_TEST_REGISTRY_TOKEN_KEY"]),
            holder_of=holder_of,
            shared_slug=shared_slug,
        )

    app.post("/registry/token")(oauth2_token_not_offered)

    return app


app = build_app()


if __name__ == "__main__":
    import uvicorn

    written = write_public_key_if_configured()
    if written:
        print(f"public key written to {written}", flush=True)
    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8765")),
        log_level="warning",
    )
