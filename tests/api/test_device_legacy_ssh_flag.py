# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A device's legacy SSH opt-in is a real boolean wherever a device is saved.

The worker counts only ``true``, so text such as ``"true"`` would be stored
and then ignored without a word. Saving and importing refuse it instead.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.models import Device
from apps.api.schemas_config_exchange import DeviceBundle

SECRET_REF = "{{ secret('vault://devices/ssh') }}"


def _access(scope: str, flag: object) -> dict:
    config: dict = {
        "ssh": {"username_ref": SECRET_REF, "password_ref": SECRET_REF},
        "jump_host": {"host": "bastion", "username_ref": SECRET_REF, "password_ref": SECRET_REF},
    }
    config[scope]["allow_legacy_ssh"] = flag
    return config


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["ssh", "jump_host"])
@pytest.mark.parametrize("flag", ["true", "false", 1])
async def test_create_refuses_a_flag_that_is_not_a_boolean(
    api_client, db_session, default_org, scope, flag
):
    response = await api_client.post(
        "/devices",
        json={"name": "old-1", "mgmt_host": "192.0.2.10", "access_config": _access(scope, flag)},
    )

    assert response.status_code == 422, response.text
    assert f"access_config.{scope}.allow_legacy_ssh must be true or false" in response.text
    assert await db_session.scalar(select(Device).where(Device.name == "old-1")) is None


@pytest.mark.asyncio
async def test_update_refuses_a_flag_that_is_not_a_boolean(api_client, sample_device):
    response = await api_client.put(
        f"/devices/{sample_device.id}", json={"access_config": _access("ssh", "true")}
    )

    assert response.status_code == 422, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False])
async def test_create_keeps_a_boolean_flag(api_client, db_session, default_org, flag):
    response = await api_client.post(
        "/devices",
        json={"name": "old-2", "mgmt_host": "192.0.2.11", "access_config": _access("ssh", flag)},
    )

    assert response.status_code == 200, response.text
    device = await db_session.scalar(select(Device).where(Device.name == "old-2"))
    assert device.access_config["ssh"]["allow_legacy_ssh"] is flag


@pytest.mark.parametrize("scope", ["ssh", "jump_host"])
def test_an_imported_device_refuses_a_flag_that_is_not_a_boolean(scope):
    with pytest.raises(ValidationError, match="allow_legacy_ssh must be true or false"):
        DeviceBundle(name="old-3", mgmt_host="192.0.2.12", access_config=_access(scope, "true"))
    bundle = DeviceBundle(name="old-3", mgmt_host="192.0.2.12", access_config=_access(scope, True))
    assert bundle.access_config is not None
    assert bundle.access_config[scope]["allow_legacy_ssh"] is True
