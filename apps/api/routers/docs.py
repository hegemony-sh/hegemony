# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Swagger UI and ReDoc routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)

from packages.core import get_settings

from ..openapi_docs import public_openapi

settings = get_settings()

router = APIRouter()

# Path the browser uses to reach the schema through the UI reverse proxy.
# UI nginx (apps/ui/nginx.conf) and vite dev proxy both strip the leading
# /api before forwarding, so /api/openapi.json lands at FastAPI as
# /openapi.json (FastAPI's default openapi_url).
_DOCS_OPENAPI_URL = "/api/openapi.json"

# The same contract without the operations marked x-internal (worker callbacks
# and the UI's own plumbing). ReDoc is the reference for people who call the
# API, so it reads this one; Swagger UI keeps the complete contract.
_DOCS_PUBLIC_OPENAPI_URL = "/api/openapi.public.json"

# Swagger UI loads this page in a popup after Keycloak redirects back with the
# authorization code. Because docs_url is disabled on the app, we register it
# explicitly so the OAuth2 round-trip completes.
_SWAGGER_OAUTH2_REDIRECT_URL = "/api/docs/oauth2-redirect"


@router.get("/docs/oauth2-redirect", include_in_schema=False)
async def swagger_ui_oauth2_redirect() -> Any:
    """Serve the popup page that completes Swagger UI's OAuth2 round-trip."""
    return get_swagger_ui_oauth2_redirect_html()


@router.get("/docs", include_in_schema=False)
async def swagger_ui_html(request: Request) -> Any:
    """Serve Swagger UI preconfigured for Keycloak PKCE login.

    Reads the schema through the UI reverse proxy and pre-fills the OAuth2
    dialog with the Keycloak UI client id so "Authorize" works out of the box.
    """
    return get_swagger_ui_html(
        openapi_url=_DOCS_OPENAPI_URL,
        title=f"{request.app.title} - Swagger UI",
        oauth2_redirect_url=_SWAGGER_OAUTH2_REDIRECT_URL,
        init_oauth={
            "clientId": settings.keycloak_ui_client_id,
            "scopes": "openid profile email",
            "usePkceWithAuthorizationCodeGrant": True,
        },
    )


@router.get("/openapi.public.json", include_in_schema=False)
async def public_openapi_json(request: Request) -> dict[str, Any]:
    """Serve the contract without its internal operations.

    Built once from the app's schema and kept beside it; a schema rebuilt
    later (tests reset it) gets a fresh public copy.
    """
    schema = request.app.openapi()
    cached = getattr(request.app.state, "public_openapi", None)
    if cached is None or cached[0] is not schema:
        cached = (schema, public_openapi(schema))
        request.app.state.public_openapi = cached
    return cached[1]


@router.get("/redoc", include_in_schema=False)
async def redoc_html(request: Request) -> Any:
    """Serve ReDoc reading the public schema through the UI reverse proxy."""
    return get_redoc_html(
        openapi_url=_DOCS_PUBLIC_OPENAPI_URL,
        title=f"{request.app.title} - ReDoc",
    )
