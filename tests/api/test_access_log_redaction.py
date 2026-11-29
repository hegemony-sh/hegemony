# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The API access log must not carry SSE tickets or webhook path tokens.

uvicorn logs each request with its path and query string. Two things in that
line authenticate a caller: the single-use ``ticket`` that the SSE streams take
as a query parameter, and the token in the public webhook URL
``/hooks/{path_token}``. These tests cover the filter on records built the way
uvicorn builds them, the routes it has to cover, and a real uvicorn server
serving the real app with the production log config.
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
import uvicorn
from uvicorn.protocols.utils import get_path_with_query_string

import apps.api.routers.bff_runs as bff_runs
from apps.api.main import app
from apps.api.run import (
    _SENSITIVE_QUERY_PARAMS,
    _get_uvicorn_log_config,
    _RedactCredentialsAccessFilter,
)

# The format string uvicorn logs every request with (h11_impl.py, httptools_impl.py).
UVICORN_ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'
MARKER = "[redacted]"

TICKET = "t1cket-VALUE_0123456789abcdefghijklmnopqrstuvwxyz"
WEBHOOK_TOKEN = "deploy-hook-3f9c1d2e7a4b"
FILE_LINK_TOKEN = "hgm_run_Zm9vYmFyYmF6cXV4LTAxMjM0NTY3ODlfYWJjZGVmZ2hpag"
STREAM_PATH = "/bff/runs/6f1b7c1e-52a4-4f0e-9d6a-0c1f2b3d4e5f/events/stream"


def _uvicorn_record(full_path: str, *, method: str = "GET", status: int = 200) -> logging.LogRecord:
    """A record shaped like the one uvicorn's access logger emits."""
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg=UVICORN_ACCESS_FORMAT,
        args=("127.0.0.1:54321", method, full_path, "1.1", status),
        exc_info=None,
    )


def _filtered(full_path: str, **kwargs) -> logging.LogRecord:
    record = _uvicorn_record(full_path, **kwargs)
    assert _RedactCredentialsAccessFilter().filter(record) is True
    return record


class TestFilterOnUvicornRecords:
    """The filter rewrites the path element of ``record.args`` and nothing else."""

    @pytest.mark.parametrize(
        ("logged", "expected"),
        [
            pytest.param(
                f"{STREAM_PATH}?ticket={TICKET}",
                f"{STREAM_PATH}?ticket={MARKER}",
                id="ticket-only",
            ),
            pytest.param(
                f"{STREAM_PATH}?after_seq=40&ticket={TICKET}&poll_interval=2.5",
                f"{STREAM_PATH}?after_seq=40&ticket={MARKER}&poll_interval=2.5",
                id="ticket-among-other-parameters",
            ),
            pytest.param(
                f"/auth/bff/validate?ticket={TICKET}",
                f"/auth/bff/validate?ticket={MARKER}",
                id="ticket-validate",
            ),
            pytest.param(
                f"{STREAM_PATH}?ticket={TICKET}&ticket=second-{TICKET}",
                f"{STREAM_PATH}?ticket={MARKER}&ticket={MARKER}",
                id="ticket-repeated",
            ),
            pytest.param(
                f"{STREAM_PATH}?%74icket={TICKET}",
                f"{STREAM_PATH}?%74icket={MARKER}",
                id="ticket-name-percent-encoded",
            ),
            pytest.param(
                f"{STREAM_PATH}?Ticket={TICKET}",
                f"{STREAM_PATH}?Ticket={MARKER}",
                id="ticket-name-case",
            ),
            pytest.param(
                f"{STREAM_PATH}?ticket=a%3Db%26c&after_seq=1",
                f"{STREAM_PATH}?ticket={MARKER}&after_seq=1",
                id="ticket-value-percent-encoded",
            ),
            pytest.param(
                f"/hooks/{WEBHOOK_TOKEN}",
                f"/hooks/{MARKER}",
                id="webhook-token",
            ),
            pytest.param(
                f"/hooks/{WEBHOOK_TOKEN}/",
                f"/hooks/{MARKER}/",
                id="webhook-token-trailing-slash",
            ),
            pytest.param(
                f"/hooks/{WEBHOOK_TOKEN}?source=ci&ticket={TICKET}",
                f"/hooks/{MARKER}?source=ci&ticket={MARKER}",
                id="webhook-token-with-query",
            ),
            pytest.param(
                f"/dl/{FILE_LINK_TOKEN}/cat9k_iosxe.17.09.05.SPA.bin",
                f"/dl/{MARKER}/cat9k_iosxe.17.09.05.SPA.bin",
                id="file-link-token",
            ),
            pytest.param(
                f"/dl/{FILE_LINK_TOKEN}",
                f"/dl/{MARKER}",
                id="file-link-token-without-a-name",
            ),
            pytest.param(
                "/files/dl/kept/as-is.bin",
                "/files/dl/kept/as-is.bin",
                id="dl-inside-another-path",
            ),
        ],
    )
    def test_masks_credentials_and_keeps_the_rest(self, logged: str, expected: str):
        record = _filtered(logged)

        message = record.getMessage()
        assert message == f'127.0.0.1:54321 - "GET {expected} HTTP/1.1" 200'
        assert TICKET not in message
        assert WEBHOOK_TOKEN not in message

    @pytest.mark.parametrize(
        ("asgi_path", "query_string"),
        [
            pytest.param("/hooks/?secret-token", b"", id="question-mark"),
            pytest.param("/hooks/?secret-token", b"source=ci", id="question-mark-with-query"),
            pytest.param("/hooks/secret token#fragment", b"", id="space-and-hash"),
            pytest.param("/hooks/%3Fsecret", b"", id="literal-percent-sign"),
        ],
    )
    def test_reserved_characters_in_a_webhook_token_are_masked_as_uvicorn_logs_them(
        self, asgi_path: str, query_string: bytes
    ):
        """A token with ``?``, ``#``, a space or ``%`` in it is still masked whole.

        uvicorn builds the logged target from the decoded ASGI path with
        ``urllib.parse.quote`` (``get_path_with_query_string``), so such
        characters reach the log percent-encoded and the only ``?`` in the
        target is the one before the real query string. Imported webhook
        endpoints may carry any token, so the filter must not split on them.
        """
        scope = cast(Any, {"path": asgi_path, "query_string": query_string})
        logged = get_path_with_query_string(scope)
        record = _filtered(logged)

        message = record.getMessage()
        assert "secret" not in message
        expected = f"/hooks/{MARKER}"
        if query_string:
            expected += f"?{query_string.decode()}"
        assert message == f'127.0.0.1:54321 - "GET {expected} HTTP/1.1" 200'

    def test_only_the_path_element_changes(self):
        original = _uvicorn_record(f"/hooks/{WEBHOOK_TOKEN}", method="POST", status=404)
        record = _filtered(f"/hooks/{WEBHOOK_TOKEN}", method="POST", status=404)

        assert record.msg == original.msg == UVICORN_ACCESS_FORMAT
        assert isinstance(record.args, tuple)
        assert isinstance(original.args, tuple)
        assert record.args[:2] == original.args[:2]
        assert record.args[3:] == original.args[3:]
        assert record.args[2] == f"/hooks/{MARKER}"
        assert (record.name, record.levelno) == ("uvicorn.access", logging.INFO)

    @pytest.mark.parametrize(
        "logged",
        [
            "/",
            "/flows",
            "/flows?limit=25&offset=50&sort=-created_at",
            "/runs/6f1b7c1e-52a4-4f0e-9d6a-0c1f2b3d4e5f",
            "/runs/6f1b7c1e-52a4-4f0e-9d6a-0c1f2b3d4e5f/events?after_seq=40",
            "/webhooks/6f1b7c1e-52a4-4f0e-9d6a-0c1f2b3d4e5f/deliveries?limit=10",
            "/hooks",
            "/hooks/",
            "/api-tokens/6f1b7c1e-52a4-4f0e-9d6a-0c1f2b3d4e5f",
            "/devices?tag=ticket&ticket_count=3&q=a%3Db",
            "/flows?next=/hooks/not-a-credential",
            "/flows?name=a&&b=2&flag&=x",
        ],
    )
    def test_ordinary_requests_are_logged_unchanged(self, logged: str):
        original = _uvicorn_record(logged)
        record = _filtered(logged)

        assert record.args == original.args
        assert record.getMessage() == original.getMessage()

    @pytest.mark.parametrize("status", [200, 401, 404, 500])
    def test_never_drops_the_line(self, status: int):
        record = _uvicorn_record(f"/hooks/{WEBHOOK_TOKEN}", method="POST", status=status)

        assert _RedactCredentialsAccessFilter().filter(record) is True

    def test_passes_a_record_of_another_shape_unchanged(self):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 0, "started", args=(), exc_info=None
        )

        assert _RedactCredentialsAccessFilter().filter(record) is True
        assert record.args == ()
        assert record.getMessage() == "started"


class TestFilterCoversTheAppsCredentialShapes:
    """What the filter masks is what the app accepts credentials in.

    If one of these fails, a route has gained a credential in its path or query
    string: extend ``_SENSITIVE_QUERY_PARAMS`` or ``_WEBHOOK_TOKEN_RE`` in
    ``apps/api/run.py`` and the cases above before changing the expectation.
    """

    CREDENTIAL_NAME = re.compile(
        r"ticket|token|secret|passw|signature|credential|api[_-]?key", re.I
    )

    @pytest.fixture(scope="class")
    def operations(self) -> list[tuple[str, str, dict]]:
        schema = app.openapi()
        return [
            (path, method, operation)
            for path, item in schema["paths"].items()
            for method, operation in item.items()
            if isinstance(operation, dict)
        ]

    def test_every_credential_named_query_parameter_is_masked(self, operations):
        names = {
            parameter["name"]
            for _, _, operation in operations
            for parameter in operation.get("parameters", [])
            if parameter["in"] == "query" and self.CREDENTIAL_NAME.search(parameter["name"])
        }

        assert names
        assert names <= _SENSITIVE_QUERY_PARAMS

    def test_the_sse_streams_take_the_ticket_as_a_query_parameter(self, operations):
        streams = {
            path
            for path, method, operation in operations
            if method == "get"
            and any(
                parameter["in"] == "query" and parameter["name"] == "ticket"
                for parameter in operation.get("parameters", [])
            )
        }

        assert {
            "/bff/runs/{run_id}/events/stream",
            "/runs/{run_id}/monitors/stream",
        } <= streams

    def test_the_webhook_trigger_and_the_file_link_are_the_only_credentials_in_a_path(
        self, operations
    ):
        placeholders = {
            (path, name)
            for path, _, _ in operations
            for name in re.findall(r"{([^}]+)}", path)
            if self.CREDENTIAL_NAME.search(name) and not name.endswith("_id")
        }

        assert placeholders == {
            ("/hooks/{path_token}", "path_token"),
            ("/dl/{token}/{filename}", "token"),
        }
        assert any(
            path == "/hooks/{path_token}" and method == "post" for path, method, _ in operations
        )


@pytest.fixture
def isolated_uvicorn_loggers() -> Iterator[None]:
    """Undo ``dictConfig`` of the uvicorn log config, which replaces handlers process-wide."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = [logging.getLogger(name) for name in names]
    saved = [
        (logger.handlers[:], logger.filters[:], logger.level, logger.propagate, logger.disabled)
        for logger in loggers
    ]
    yield
    for logger, (handlers, filters, level, propagate, disabled) in zip(loggers, saved, strict=True):
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled


@asynccontextmanager
async def _serve(asgi_app, caplog: pytest.LogCaptureFixture) -> AsyncIterator[str]:
    """Serve ``asgi_app`` with real uvicorn and the production log config.

    The server runs in the test's event loop (so the app shares the test
    database), without lifespan events. ``caplog`` joins the ``uvicorn.access``
    logger after the config replaced its handlers, so it sees what any handler
    on that logger sees.
    """
    config = uvicorn.Config(
        asgi_app,
        host="127.0.0.1",
        port=0,
        log_config=_get_uvicorn_log_config(),
        lifespan="off",
    )
    logging.getLogger("uvicorn.access").addHandler(caplog.handler)
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                task.result()
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@pytest.mark.timeout(60)
@pytest.mark.usefixtures("isolated_uvicorn_loggers")
async def test_real_uvicorn_serving_the_app_logs_no_credentials(
    api_client, db_session, monkeypatch, caplog
):
    """Requests to the real app over real HTTP leave masked access-log lines.

    ``api_client`` is used for what it sets up (the app's database wiring on
    the test session), not for its transport.
    """

    @asynccontextmanager
    async def fake_factory():
        yield db_session

    monkeypatch.setattr(bff_runs, "async_session_factory", fake_factory)
    run_id = uuid4()

    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        async with _serve(app, caplog) as base_url:
            async with httpx.AsyncClient(base_url=base_url, trust_env=False, timeout=30) as client:
                await client.get(
                    f"/bff/runs/{run_id}/events/stream", params={"ticket": TICKET, "after_seq": 3}
                )
                await client.post(f"/hooks/{WEBHOOK_TOKEN}", params={"ticket": TICKET}, json={})
                await client.get("/flows", params={"limit": 5})

    lines = [record.getMessage() for record in caplog.records if record.name == "uvicorn.access"]
    assert len(lines) == 3, lines
    stream, webhook, ordinary = lines

    assert f'"GET /bff/runs/{run_id}/events/stream?ticket={MARKER}&after_seq=3 HTTP/1.1"' in stream
    assert f'"POST /hooks/{MARKER}?ticket={MARKER} HTTP/1.1"' in webhook
    assert '"GET /flows?limit=5 HTTP/1.1"' in ordinary
    assert all(TICKET not in line and WEBHOOK_TOKEN not in line for line in lines)
