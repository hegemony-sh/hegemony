# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the vocabulary contract of ``emit_audit_log``.

Enum members and their string values must persist identically; an unknown
outcome always raises (a CHECK constraint would reject it at flush anyway);
unknown actions, resource types, and event types raise only under
``HEGEMONY_AUDIT_STRICT_VOCABULARY`` and are otherwise logged and stored.
"""

import json
import logging
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

import packages.core.settings as settings_module
from apps.api.audit import emit_audit_log
from apps.api.models import AuditLog
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType


@pytest.fixture
def strict_vocabulary(monkeypatch):
    """Toggle the strict-vocabulary setting; the test env defaults it to on."""

    def _set(enabled: bool) -> None:
        monkeypatch.setenv("HEGEMONY_AUDIT_STRICT_VOCABULARY", "true" if enabled else "false")
        monkeypatch.setattr(settings_module, "_settings", None)

    return _set


async def _emit(db_session, **overrides):
    resource_id = str(uuid4())
    kwargs: dict[str, Any] = {
        "event_type": "entity.created",
        "action": AuditAction.CREATE,
        "outcome": AuditOutcome.SUCCESS,
        "resource_type": AuditResourceType.DEVICE,
        "resource_id": resource_id,
    }
    kwargs.update(overrides)
    await emit_audit_log(db_session, **kwargs)
    await db_session.flush()
    result = await db_session.execute(select(AuditLog).where(AuditLog.resource_id == resource_id))
    return result.scalar_one()


@pytest.mark.asyncio
async def test_enum_and_str_inputs_persist_identically(db_session):
    from_enum = await _emit(db_session)
    from_str = await _emit(db_session, action="create", outcome="success", resource_type="device")
    for row in (from_enum, from_str):
        assert row.action == "create"
        assert row.outcome == "success"
        assert row.resource_type == "device"
        assert row.event_type == "entity.created"


@pytest.mark.asyncio
async def test_unknown_outcome_always_raises(db_session, strict_vocabulary):
    strict_vocabulary(False)
    with pytest.raises(ValueError, match="Unknown audit outcome 'error'"):
        await emit_audit_log(
            db_session, event_type="entity.created", action="create", outcome="error"
        )


@pytest.mark.asyncio
async def test_unknown_action_raises_under_strict_vocabulary(db_session, strict_vocabulary):
    strict_vocabulary(True)
    with pytest.raises(ValueError, match="action 'frobnicate' is not an AuditAction"):
        await _emit(db_session, action="frobnicate")


@pytest.mark.asyncio
async def test_unknown_resource_type_and_event_type_raise_under_strict(
    db_session, strict_vocabulary
):
    strict_vocabulary(True)
    with pytest.raises(ValueError, match="resource_type 'widget' is not an AuditResourceType"):
        await _emit(db_session, resource_type="widget")
    with pytest.raises(ValueError, match="event_type 'widget.created' does not match"):
        await _emit(db_session, event_type="widget.created")


@pytest.mark.asyncio
async def test_drift_is_logged_and_stored_when_strict_is_off(db_session, strict_vocabulary, caplog):
    strict_vocabulary(False)
    with caplog.at_level(logging.WARNING, logger="apps.api.audit"):
        row = await _emit(db_session, action="frobnicate", event_type="widget.created")
    assert row.action == "frobnicate"
    assert row.event_type == "widget.created"
    messages = [
        r.getMessage() for r in caplog.records if "Audit vocabulary drift" in r.getMessage()
    ]
    assert len(messages) == 1
    assert "action 'frobnicate'" in messages[0]
    assert "event_type 'widget.created'" in messages[0]


# --- who / object / details / diff -----------------------------------------


@pytest.mark.asyncio
async def test_context_fills_actor_client_and_request_and_explicit_wins(db_session):
    from apps.api.audit_context import AuditContext, bind_audit_context
    from packages.core.enums import AuditAuthMethod

    ctx = AuditContext(
        actor_sub="sub-ctx",
        actor_username="ctx-user",
        auth_method=AuditAuthMethod.PAT,
        client_ip="10.0.0.9",
        user_agent="ctx-agent/1.0",
        request_method="PATCH",
        request_path="/devices/1",
    )
    async with bind_audit_context(ctx):
        defaulted = await _emit(db_session)
        explicit = await _emit(
            db_session, actor_sub="sub-explicit", actor_username="explicit", client_ip="192.0.2.1"
        )

    assert defaulted.actor_sub == "sub-ctx"
    assert defaulted.actor_username == "ctx-user"
    assert defaulted.actor_auth_method == "pat"
    assert defaulted.client_ip == "10.0.0.9"
    assert defaulted.user_agent == "ctx-agent/1.0"
    assert defaulted.details_json["request"] == {"method": "PATCH", "path": "/devices/1"}

    assert explicit.actor_sub == "sub-explicit"
    assert explicit.actor_username == "explicit"
    assert explicit.client_ip == "192.0.2.1"
    assert explicit.user_agent == "ctx-agent/1.0"

    # Outside any context nothing is invented.
    bare = await _emit(db_session)
    assert bare.actor_sub is None
    assert bare.actor_auth_method is None
    assert "request" not in bare.details_json


@pytest.mark.asyncio
async def test_entity_supplies_id_name_and_fallback_org(db_session, second_org, sample_site):
    from apps.api.models import Site

    expected_org = second_org.id
    other = Site(name="edge-site", org_id=expected_org)
    db_session.add(other)
    await db_session.flush()

    row = await emit_audit_log(
        db_session,
        event_type="entity.created",
        action=AuditAction.CREATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SITE,
        entity=other,
    )
    await db_session.flush()
    assert row.resource_id == str(other.id)
    assert row.resource_name == "edge-site"
    # The request is unscoped, so the entity's org stamps the entry.
    assert row.org_id == expected_org

    # An explicit name wins over the entity's.
    row = await emit_audit_log(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=AuditResourceType.SITE,
        entity=sample_site,
        resource_name="renamed",
    )
    assert row.resource_name == "renamed"
    assert row.resource_id == str(sample_site.id)


@pytest.mark.asyncio
async def test_snapshots_are_redacted_and_diffed(db_session):
    before: dict[str, Any] = {
        "name": "edge-1",
        "hostname": "h1",
        "access_config": {"ssh": {"password": "old-secret", "password_ref": "env(A)"}},
    }
    after: dict[str, Any] = {
        "name": "edge-1",
        "hostname": "h2",
        "access_config": {"ssh": {"password": "new-secret", "password_ref": "env(B)"}},
    }
    row = await _emit(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before_state=before,
        after_state=after,
        extra_details={"token": "raw", "note": "kept"},
    )
    details = row.details_json
    assert details["before"]["access_config"]["ssh"]["password"] == "***REDACTED***"
    assert details["after"]["access_config"]["ssh"]["password_ref"] == "env(B)"
    assert details["token"] == "***REDACTED***"
    assert details["note"] == "kept"
    # The diff names the leaf that changed, not the object holding it, and
    # unchanged fields are absent.
    assert set(details["changes"]) == {
        "hostname",
        "access_config.ssh.password",
        "access_config.ssh.password_ref",
    }
    assert details["changes"]["hostname"] == {"from": "h1", "to": "h2"}
    assert details["changes"]["access_config.ssh.password_ref"] == {
        "from": "env(A)",
        "to": "env(B)",
    }
    # The rotated secret shows as changed; neither value is stored. Diffing the
    # redacted states instead would compare two identical markers and report
    # nothing, which is how a credential rotation used to go unrecorded.
    assert details["changes"]["access_config.ssh.password"] == {
        "from": "***REDACTED***",
        "to": "***REDACTED***",
    }
    assert row.resource_name == "edge-1"
    # The caller's own inputs are left untouched.
    assert before["access_config"]["ssh"]["password"] == "old-secret"


@pytest.mark.asyncio
async def test_explicit_changes_and_redact_off(db_session):
    row = await _emit(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before_state={"password": "a"},
        after_state={"password": "b"},
        changes={"password": {"from": "a", "to": "b"}},
        redact=False,
    )
    assert row.details_json["before"] == {"password": "a"}
    assert row.details_json["changes"] == {"password": {"from": "a", "to": "b"}}


@pytest.mark.asyncio
async def test_oversized_details_keep_the_diff_and_digest_the_states(db_session, monkeypatch):
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_details_max_bytes", 4096)
    big_before = {"blob": "x" * 5000, "name": "n"}
    big_after = {"blob": "y" * 5000, "name": "n"}
    row = await _emit(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before_state=big_before,
        after_state=big_after,
    )
    details = row.details_json
    assert details["truncated"] is True
    assert set(details["before"]) == {"truncated", "sha256", "bytes"}
    assert details["before"]["sha256"] != details["after"]["sha256"]
    # The states are gone but the field list survives: the values inside
    # changes are digested before the field names are given up.
    assert "blob" in details["changes"]
    assert set(details["changes"]["blob"]) == {"truncated", "sha256", "bytes"}


@pytest.mark.asyncio
async def test_an_oversized_extra_detail_is_bounded_too(db_session, monkeypatch):
    """The limit is a bound on the row, not only on the snapshots."""
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_details_max_bytes", 4096)
    row = await _emit(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before_state={"name": "n"},
        after_state={"name": "m"},
        extra_details={"payload": "x" * 20_000, "reason": "kept"},
    )
    details = row.details_json
    assert details["truncated"] is True
    assert set(details["payload"]) == {"truncated", "sha256", "bytes"}
    assert details["reason"] == "kept", "a small readable key survives"
    assert details["changes"]["name"] == {"from": "n", "to": "m"}
    assert len(json.dumps(details).encode("utf-8")) <= 4096


@pytest.mark.asyncio
async def test_a_diff_too_large_to_store_is_given_up_last(db_session, monkeypatch):
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "audit_details_max_bytes", 2048)
    before = {f"f{i}": "x" * 200 for i in range(40)}
    after = {f"f{i}": "y" * 200 for i in range(40)}
    row = await _emit(
        db_session,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        before_state=before,
        after_state=after,
    )
    details = row.details_json
    assert details["truncated"] is True
    # Forty digested changes still do not fit, so the field names go too.
    assert set(details["changes"]) == {"truncated", "sha256", "bytes"}
    assert len(json.dumps(details).encode("utf-8")) <= 2048


def test_entity_to_dict_digests_large_fields(sample_site):
    from apps.api.audit import entity_to_dict

    snapshot = entity_to_dict(sample_site, ["id", "name", "tags"], digest_fields=("tags",))
    assert snapshot["name"] == sample_site.name
    assert set(snapshot["tags"]) == {"sha256", "bytes"}
    assert snapshot["id"] == str(sample_site.id)


@pytest.mark.asyncio
async def test_an_over_length_resource_id_is_clamped_like_the_name(db_session):
    """``resource_id`` is usually a UUID, but a denial records a request path.

    ``access_audit.route_key`` falls back to ``request.url.path`` when the
    router matched no route, so the value is whatever the caller sent. The
    column is 255 characters; SQLite does not enforce that, PostgreSQL does,
    and the entry would be lost there.
    """
    from apps.api.audit import _RESOURCE_ID_MAX

    row = await emit_audit_log(
        db_session,
        event_type="authz.denied",
        action="access",
        outcome="denied",
        resource_type="api_route",
        resource_id="GET /" + "a" * 400,
        resource_name="R" * 400,
    )
    resource_id = row.resource_id
    resource_name = row.resource_name
    assert resource_id is not None and resource_name is not None
    assert len(resource_id) == _RESOURCE_ID_MAX
    assert resource_id.startswith("GET /aaa")
    assert len(resource_name) == 255


@pytest.mark.asyncio
async def test_a_short_resource_id_is_untouched(db_session):
    row = await emit_audit_log(
        db_session,
        event_type="entity.created",
        action="create",
        outcome="success",
        resource_type="site",
        resource_id="11111111-2222-3333-4444-555555555555",
    )
    assert row.resource_id == "11111111-2222-3333-4444-555555555555"


# --- an extension's own vocabulary -------------------------------------------


@pytest.fixture
def demo_shop_installed(monkeypatch):
    """Install, for discovery, an extension declaring audit vocabulary of its own."""
    from packages.core.extensions import (
        Extension,
        registry as registry_module,
        reset_extensions_for_tests,
    )

    extension = Extension(
        id="demo-shop",
        name="Demo Shop",
        description="",
        audit_resource_types=("demo_shop_item",),
        audit_namespaces=("demo_shop",),
    )

    class _EntryPoint:
        name = "demo-shop"
        dist = None

        def load(self):
            return lambda registry: registry.register_extension(extension)

    monkeypatch.setattr(registry_module, "_entry_points", lambda: [_EntryPoint()])
    reset_extensions_for_tests()
    yield
    reset_extensions_for_tests()


@pytest.mark.asyncio
@pytest.mark.usefixtures("demo_shop_installed")
async def test_a_running_extensions_own_vocabulary_is_accepted(db_session, strict_vocabulary):
    strict_vocabulary(True)
    row = await _emit(
        db_session, resource_type="demo_shop_item", event_type="demo_shop.item_published"
    )
    assert (row.resource_type, row.event_type) == ("demo_shop_item", "demo_shop.item_published")
    # Only what it declares.
    with pytest.raises(ValueError, match="resource_type 'demo_shop_order' is not"):
        await _emit(db_session, resource_type="demo_shop_order")
    with pytest.raises(ValueError, match="event_type 'demo_shopper.created' does not match"):
        await _emit(db_session, event_type="demo_shopper.created")
