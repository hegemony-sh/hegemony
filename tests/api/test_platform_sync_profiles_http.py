# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The profile API over HTTP: what an old client sees when it still sends a mode."""

from uuid import uuid4

import pytest

GUIDANCE = "mode 'mirror' is no longer supported"


def _messages(body: dict) -> list[str]:
    return [str(item.get("msg", "")) for item in body.get("detail", [])]


@pytest.mark.asyncio
async def test_creating_a_mirror_profile_is_a_422_with_guidance(api_client):
    """The refusal reaches the client as a validation error that says what to do instead."""
    response = await api_client.post(
        "/platform-sync/profiles",
        json={
            "name": "legacy-mirror",
            "mode": "mirror",
            "git_repo_id": str(uuid4()),
            "branch": "main",
            "base_path": "platform/mirror",
        },
    )

    assert response.status_code == 422, response.text
    messages = _messages(response.json())
    assert any(GUIDANCE in message for message in messages), messages
    assert any("Leave out 'mode'" in message for message in messages), messages


@pytest.mark.asyncio
async def test_patching_a_mirror_mode_is_refused_before_the_profile_is_looked_up(api_client):
    """Validation runs first, so even an unknown profile answers 422, not 404."""
    response = await api_client.patch(
        f"/platform-sync/profiles/{uuid4()}",
        json={"mode": "mirror"},
    )

    assert response.status_code == 422, response.text
    assert any(GUIDANCE in message for message in _messages(response.json()))
