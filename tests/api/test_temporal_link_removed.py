# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The API must never hand a caller a route into the Temporal console.

Run detail used to carry ``debug_links.temporal.workflow_url``, built from
``HEGEMONY_TEMPORAL_UI_PUBLIC_URL`` with no permission check at all — so every
reader of a run got a deep link into an admin console that authenticates nobody
and is scoped to no organization. The feature had no backend test of any kind,
which is a large part of why it sat in the tree unnoticed.

It is gone now: the builder, the two schemas, the response field and both
settings. These tests pin the removal from several directions, because
re-adding any one piece is what a well-meaning later change would do. The
console is reached deliberately from the host instead — see
docs/operations/temporal-admin-access.md.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import schemas
from apps.api.models import FlowDefinition, Run
from apps.api.routers import runs as runs_router
from packages.core.enums import RunStatus
from packages.core.settings import Settings
from tests.tenancy_helpers import DEFAULT_ORG_CTX

REPO_ROOT = Path(__file__).resolve().parents[2]
OPENAPI_PATH = REPO_ROOT / "apps" / "api" / "openapi.json"


def test_run_detail_carries_no_debug_links() -> None:
    """The field the console URL travelled in, checked at its source.

    The OpenAPI assertion below covers the committed spec, but the spec is
    generated: this one fails even when someone forgets to regenerate it.
    """
    assert "debug_links" not in schemas.RunDetail.model_fields


def test_no_schema_reintroduces_a_console_link() -> None:
    """Catches a re-add under any name, not just the one that was removed."""
    offenders: list[str] = []
    for name, obj in vars(schemas).items():
        if not (isinstance(obj, type) and issubclass(obj, BaseModel)):
            continue
        if name in {"TemporalDebugLink", "DebugLinks"}:
            offenders.append(f"schema class {name}")
        offenders.extend(
            f"{name}.{field}"
            for field in obj.model_fields
            if field == "debug_links" or field.startswith("temporal_ui")
        )
    assert not offenders, f"the Temporal console link is back in the API schemas: {offenders}"


def test_runs_router_builds_no_console_url() -> None:
    """The builder is gone, and so is any other way the module names the console.

    The source scan is the part that matters: a helper reintroduced under a
    different name would pass the attribute check but still hand a caller a URL.
    """
    assert not hasattr(runs_router, "build_temporal_debug_link")
    assert "temporal_ui" not in inspect.getsource(runs_router)


def test_settings_offer_no_console_url() -> None:
    """The knob that could point the app at a naked console is gone.

    Removing the field rather than emptying its default is the point: an empty
    default is one edit away from being filled in.
    """
    assert "temporal_ui_public_url" not in Settings.model_fields
    assert "temporal_ui_path_prefix" not in Settings.model_fields


def test_committed_openapi_spec_is_clean() -> None:
    """Cheap raw-text catch for a spec regenerated before the code change."""
    spec = OPENAPI_PATH.read_text(encoding="utf-8")
    assert "TemporalDebugLink" not in spec
    assert "DebugLinks" not in spec
    assert '"debug_links"' not in spec
    # The spec must still parse; a stray edit that broke it would pass the above.
    json.loads(spec)


@pytest.mark.asyncio
async def test_get_run_returns_no_debug_links_for_a_run_with_a_temporal_id(
    db_session: AsyncSession,
) -> None:
    """The end-to-end shape, for the run that used to produce a link.

    ``temporal_run_id`` set was the precondition for the old builder, so a run
    without one would pass this test for the wrong reason. The run is terminal
    so the handler's status reconciliation short-circuits instead of reaching
    for a Temporal client.
    """
    flow = FlowDefinition(
        id=uuid4(),
        name="test-flow",
        definition_json={"version": "1.0", "nodes": [], "edges": []},
        version=1,
    )
    db_session.add(flow)
    run = Run(
        id=uuid4(),
        name="finished-run",
        flow_id=flow.id,
        flow_version=flow.version,
        flow_name=flow.name,
        workflow_id=f"wf-{uuid4().hex[:8]}",
        temporal_run_id=f"tr-{uuid4().hex[:8]}",
        status=RunStatus.SUCCESS,
    )
    db_session.add(run)
    await db_session.commit()

    detail = await runs_router.get_run(run.id, org=DEFAULT_ORG_CTX, db=db_session)

    payload = detail.model_dump(mode="json")
    assert "debug_links" not in payload
    # The ids stay - they are correlation values an admin pastes into tctl - but
    # nothing in the payload may be a console address.
    assert payload["run"]["temporal_run_id"] == run.temporal_run_id
    assert "/namespaces/" not in json.dumps(payload)
