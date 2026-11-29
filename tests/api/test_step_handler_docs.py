# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the step-handler plugin-docs endpoint (Pillar 8 consumer).

The endpoint serves the sanitized page a handler's installed wheel ships
(read by ``packages.core.plugin_docs``); the catalog's ``has_docs`` flag
tells the editor which handlers are worth asking about. The reader itself is
covered in ``tests/core/test_plugin_docs.py``.
"""

import httpx
import pytest
from fastapi import HTTPException

from apps.api.main import app
from apps.api.routers.flows.handler_types import get_step_handler_doc, get_step_handler_types
from packages.core.plugin_docs import HandlerDocPage


@pytest.mark.asyncio
async def test_catalog_carries_the_has_docs_flag() -> None:
    response = await get_step_handler_types()
    assert response.items
    for item in response.items:
        assert isinstance(item.has_docs, bool), item.handler_id


@pytest.mark.asyncio
async def test_unknown_handler_is_a_404() -> None:
    with pytest.raises(HTTPException) as excinfo:
        await get_step_handler_doc("no.such.handler")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_documented_handler_serves_its_sanitized_page(monkeypatch) -> None:
    page = HandlerDocPage(
        handler_id="general.sleep",
        markdown="# Sleep\n\nWaits.\n",
        source_package="hegemony_steps_general",
        distribution="hegemony-steps-general",
        version="1.2.3",
    )
    monkeypatch.setattr(
        "packages.core.plugin_docs.get_handler_doc",
        lambda handler_id: page if handler_id == "general.sleep" else None,
    )

    response = await get_step_handler_doc("general.sleep")
    assert response.handler_id == "general.sleep"
    assert response.markdown == "# Sleep\n\nWaits.\n"
    assert response.distribution == "hegemony-steps-general"
    assert response.version == "1.2.3"


@pytest.mark.asyncio
async def test_docs_path_is_not_swallowed_by_the_flow_id_catch_all() -> None:
    """Served over the real app: a 404 from the docs endpoint, not a 422 from
    ``GET /flows/{flow_id}`` failing to parse the path as a UUID."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/flows/step-handler-types/general.sleep/docs")

    # The pinned demo wheels may or may not ship pages; either way the docs
    # endpoint answered - never the UUID catch-all's validation error.
    assert response.status_code in (200, 404), response.text
    if response.status_code == 404:
        assert response.json()["detail"] == "No documentation for this handler"
