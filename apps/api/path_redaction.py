# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Masking of the credentials some request paths carry.

Two public routes are authorised by a token in their path, because their
callers can send nothing else: a webhook's trigger URL and a file download
link. Wherever the API writes a request path down (the access log, the
warning for a path no route matches, the audit entry of a refused request),
it writes it through :func:`mask_path_credentials`, so the token does not
outlive the request in a log or in the audit table.

The masks match the path prefix, not the registered route: a request that
misses the route (a wrong method, a missing or extra segment) still carries
the token, and is exactly the request that gets logged.
"""

from __future__ import annotations

import re

#: What replaces a credential. The worker's redactor writes the same marker
#: (``apps/worker/secret_registry.py``).
REDACTED = "[redacted]"

#: The token in a webhook's public trigger URL, ``POST /hooks/{path_token}``,
#: is what authorises the caller to find the endpoint at all.
_WEBHOOK_TOKEN_RE = re.compile(r"(/hooks/)[^/]+")

#: The token in a file download link, ``GET /dl/{token}/{filename}``, is the
#: only credential of the request (``apps/api/routers/file_links.py``).
_FILE_LINK_TOKEN_RE = re.compile(r"^(/dl/)[^/]+")


def mask_path_credentials(path: str) -> str:
    """``path`` (no query string) with the token segment of such a route masked."""
    path = _WEBHOOK_TOKEN_RE.sub(r"\g<1>" + REDACTED, path)
    return _FILE_LINK_TOKEN_RE.sub(r"\g<1>" + REDACTED, path)


#: Request paths the API never traces. The health, heartbeat and tick
#: endpoints are polled constantly and a span per poll says nothing. A file
#: download link is left out for another reason: a span records the request
#: path, and the token in it is the link's credential.
_UNTRACED_URLS = (
    "healthz",
    "readyz",
    "/health",
    "/ready",
    "internal/workers/heartbeat",
    "internal/maintenance/tick",
    "/dl/",
)


def trace_excluded_urls(configured: str) -> str:
    """The comma-separated patterns of request paths that get no trace span.

    The API's own list, then the operator's (``Settings.otel_excluded_urls``).
    The instrumentation reads the environment only when it is given no list,
    so a list passed to it replaces the operator's instead of adding to it;
    joining the two here keeps both.
    """
    patterns = [*_UNTRACED_URLS, *(part.strip() for part in configured.split(","))]
    return ",".join(dict.fromkeys(pattern for pattern in patterns if pattern))
