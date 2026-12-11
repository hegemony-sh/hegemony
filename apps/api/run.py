# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""API server entrypoint for Hegemony."""

import logging
from urllib.parse import unquote_plus

import uvicorn

from packages.core import get_settings
from packages.core.logging_setup import ContextInjectingJsonFormatter

from .path_redaction import REDACTED, mask_path_credentials

settings = get_settings()

#: Query parameters whose value authenticates the request. ``ticket`` is the
#: single-use session ticket that the SSE streams take, because ``EventSource``
#: cannot send an ``Authorization`` header (``get_principal_from_ticket``).
_SENSITIVE_QUERY_PARAMS = frozenset({"ticket"})


def _mask_request_target(target: str) -> str:
    """Return a request target (path and query string) with its credentials masked.

    The value of each sensitive query parameter and the token segment of a
    webhook path become ``[redacted]``. Everything else, including the order and
    spelling of the other parameters, is kept as it was. Parameter names are
    compared the way Starlette reads them (percent-decoded), so ``%74icket=...``
    is masked too, and without regard to case.

    Args:
        target: The path with its query string, as uvicorn logs it.

    Returns:
        The same request target with credentials replaced by the marker.
    """
    path, has_query, query = target.partition("?")
    path = mask_path_credentials(path)
    if not has_query:
        return path
    pairs = []
    for pair in query.split("&"):
        name, has_value, _ = pair.partition("=")
        if has_value and unquote_plus(name).casefold() in _SENSITIVE_QUERY_PARAMS:
            pair = f"{name}={REDACTED}"
        pairs.append(pair)
    return f"{path}?{'&'.join(pairs)}"


class _RedactCredentialsAccessFilter(logging.Filter):
    """Mask SSE tickets and webhook path tokens in uvicorn access-log lines.

    uvicorn logs every request as ``'%s - "%s %s HTTP/%s" %d'`` with the args
    ``(client_addr, method, full_path, http_version, status)``, where
    ``full_path`` carries the query string. The path element is rewritten in
    place, so the format string and the other args are untouched. The filter
    sits on the ``uvicorn.access`` logger rather than on one handler, so every
    handler of that logger (and of its parents, if it propagates) gets the
    masked record. If the args ever stop having that shape, the record passes
    unchanged: ``tests/api/test_access_log_redaction.py`` runs a real uvicorn
    server and fails first.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], _mask_request_target(args[2]), *args[3:])
        return True


class _QuietPathAccessFilter(logging.Filter):
    """Drop uvicorn access logs for high-frequency health/heartbeat/tick polls.

    These endpoints are hit every few seconds by orchestration and carry no
    per-request value, so their access lines only add noise. uvicorn's access
    record args are ``(client_addr, method, path, http_version, status)``; if
    that shape ever changes the filter fails open (keeps the log).
    """

    _QUIET = (
        "/ready",
        "/readyz",
        "/health",
        "/healthz",
        "/internal/workers/heartbeat",
        "/internal/maintenance/tick",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            path = str(args[2]).split("?", 1)[0]
            if any(path == p or path.startswith(p + "/") for p in self._QUIET):
                return False
        return True


def _get_uvicorn_log_config() -> dict:
    """Build uvicorn log config that uses our JSON formatter for access logs.

    The ``uvicorn.access`` logger masks credentials in the request target
    (:class:`_RedactCredentialsAccessFilter`) before any handler sees the record.
    """
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {
                "()": ContextInjectingJsonFormatter,
            },
        },
        "filters": {
            "quiet_paths": {
                "()": _QuietPathAccessFilter,
            },
            "redact_credentials": {
                "()": _RedactCredentialsAccessFilter,
            },
        },
        "handlers": {
            "default": {
                "formatter": "json",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
            "access": {
                "formatter": "json",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "filters": ["quiet_paths"],
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {
                "handlers": ["access"],
                "level": "INFO",
                "propagate": False,
                "filters": ["redact_credentials"],
            },
        },
    }


def _uvicorn_server_options() -> dict:
    """Options every API server process runs with, apart from where it listens.

    ``proxy_headers`` is off. Left on, uvicorn replaces the connection's peer
    with an address from ``X-Forwarded-For`` whenever the peer is in
    ``FORWARDED_ALLOW_IPS``, and with that set to ``*`` it takes the left-most
    entry, which the caller writes. Everything that reads ``request.client``
    (audit entries, webhook source addresses and their allowlists) would then
    see an address the caller chose. With it off, ``request.client`` is always
    the real peer, and forwarding headers are read in one place only:
    ``client_ip_from_request``, under ``HEGEMONY_TRUST_PROXY_HEADERS``.
    """
    return {
        "proxy_headers": False,
        "log_level": settings.log_level.lower(),
        "log_config": _get_uvicorn_log_config(),
    }


def _process_options(environment: str, api_workers: int) -> dict:
    """How many API processes run, and whether they reload on code changes.

    In dev the API reloads on code changes, which uvicorn does with one
    process only, so ``HEGEMONY_API_WORKERS`` is ignored there. Elsewhere
    uvicorn starts that many processes on one shared socket; each runs the
    app's lifespan (its own database pool and background loops).
    """
    reload = environment == "dev"
    return {"reload": reload, "workers": 1 if reload else api_workers}


def main() -> None:
    """Run the API server."""
    options = _process_options(settings.environment, settings.api_workers)
    if options["reload"] and settings.api_workers > 1:
        logging.getLogger(__name__).warning(
            "HEGEMONY_API_WORKERS=%d ignored in dev: the reloading server runs one process",
            settings.api_workers,
        )

    uvicorn.run(
        "apps.api.main:app",
        host="0.0.0.0",  # nosec B104 - binding to all interfaces required for container deployments
        port=settings.port,
        **options,
        **_uvicorn_server_options(),
    )


if __name__ == "__main__":
    main()
