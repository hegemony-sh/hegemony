# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A token in a request path stays out of the logs and the audit table.

A file download link and a webhook trigger carry their credential in the
path. A request that misses the route (a wrong method, a missing or extra
segment) still carries it, matches no permission rule and is refused: the
warning for the unmatched path and the entry for the refusal must not write
the token down. The real middleware runs here, with authentication on.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth import access_audit
from apps.api.models import AuditLog, PersonalAccessToken
from apps.api.path_redaction import REDACTED, mask_path_credentials, trace_excluded_urls
from apps.api.services import api_tokens as pat_svc
from packages.core import get_settings

LINK_TOKEN = "hgm_run_Zm9vYmFyYmF6cXV4LTAxMjM0NTY3ODlfYWJjZGVmZ2hpag"
FILENAME = "cat9k_iosxe.17.09.05.SPA.bin"


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    access_audit.reset_denial_windows_for_tests()
    yield
    access_audit.reset_denial_windows_for_tests()


@pytest.mark.parametrize(
    ("path", "masked"),
    [
        (f"/dl/{LINK_TOKEN}/{FILENAME}", f"/dl/{REDACTED}/{FILENAME}"),
        (f"/dl/{LINK_TOKEN}", f"/dl/{REDACTED}"),
        (f"/dl/{LINK_TOKEN}/a/b", f"/dl/{REDACTED}/a/b"),
        ("/hooks/deploy-hook-3f9c", f"/hooks/{REDACTED}"),
        ("/dl/", "/dl/"),
        ("/files/dl/kept/as-is.bin", "/files/dl/kept/as-is.bin"),
        ("/variables", "/variables"),
    ],
)
def test_the_token_segment_is_masked_and_other_paths_are_kept(path: str, masked: str):
    assert mask_path_credentials(path) == masked


async def _revoked_pat(db_session, org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=["viewer"],
            issued_by_username="admin",
            revoked_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db_session.commit()
    return plaintext


def _everything_logged(caplog) -> str:
    return "\n".join(
        f"{record.getMessage()} {getattr(record, 'audit', '')}" for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/dl/{LINK_TOKEN}"),
        ("POST", f"/dl/{LINK_TOKEN}/{FILENAME}"),
        ("GET", f"/dl/{LINK_TOKEN}/{FILENAME}/extra"),
    ],
)
async def test_a_link_asked_for_the_wrong_way_is_refused_without_logging_its_token(
    api_client, db_session, caplog, method: str, path: str
):
    caplog.set_level(logging.INFO)

    response = await api_client.request(method, path)

    assert response.status_code == 401, response.text
    logged = _everything_logged(caplog)
    assert LINK_TOKEN not in logged
    assert f"/dl/{REDACTED}" in logged
    assert "No permission rule" in logged


@pytest.mark.asyncio
async def test_the_audit_entry_of_such_a_refusal_holds_the_masked_path(
    api_client, db_session, default_org, caplog
):
    caplog.set_level(logging.INFO)
    pat = await _revoked_pat(db_session, default_org.id)

    response = await api_client.post(
        f"/dl/{LINK_TOKEN}/{FILENAME}", headers={"Authorization": f"Bearer {pat}"}
    )

    assert response.status_code == 401, response.text
    rows = list(
        (
            await db_session.execute(select(AuditLog).where(AuditLog.resource_type == "api_route"))
        ).scalars()
    )
    [row] = rows
    assert row.resource_id == f"POST /dl/{REDACTED}/{FILENAME}"
    assert row.details_json["request"]["path"] == f"/dl/{REDACTED}/{FILENAME}"
    assert LINK_TOKEN not in str(row.details_json)
    assert LINK_TOKEN not in _everything_logged(caplog)


# ── Paths that get no trace span ─────────────────────────────────────────────


def test_download_links_are_left_out_of_traces_without_any_setting():
    patterns = trace_excluded_urls("").split(",")

    assert "/dl/" in patterns
    assert "/health" in patterns


def test_an_operators_exclusions_are_added_to_the_apis_not_replaced_by_them():
    patterns = trace_excluded_urls("internal/billing/.*, /partners/secret ,").split(",")

    assert patterns[-2:] == ["internal/billing/.*", "/partners/secret"]
    # The link's token is a credential: no operator setting drops this one.
    assert "/dl/" in patterns


def test_the_variable_for_every_instrumentation_is_used_when_the_fastapi_one_is_unset(
    monkeypatch: pytest.MonkeyPatch,
):
    from packages.core.settings import Settings

    monkeypatch.delenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", raising=False)
    monkeypatch.setenv("OTEL_PYTHON_EXCLUDED_URLS", "metrics")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.otel_excluded_urls == "metrics"

    monkeypatch.setenv("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "probe")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.otel_excluded_urls == "probe"


def test_a_pattern_named_twice_is_listed_once():
    patterns = trace_excluded_urls("/dl/,/health").split(",")

    assert patterns.count("/dl/") == 1
    assert patterns.count("/health") == 1


def test_the_api_hands_the_combined_list_to_the_instrumentation():
    """The explicit list replaces the environment's, so the two must be joined first."""
    from opentelemetry.util.http import parse_excluded_urls

    excluded = parse_excluded_urls(trace_excluded_urls("internal/billing"))

    assert excluded.url_disabled("http://api:8000/dl/hgm_run_abc/image.bin")
    assert excluded.url_disabled("http://api:8000/internal/billing/export")
    assert not excluded.url_disabled("http://api:8000/runs")
