# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A device's ``access_config.gnmi`` section is checked wherever a device is saved.

The gnmi steps dial ``access_config.gnmi.port`` instead of the step's Port, so
a text or out-of-range port would fail every run that reaches the device.
Saving and importing refuse it instead, naming the field.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.models import Device
from apps.api.schemas_config_exchange import DeviceBundle


@pytest.mark.asyncio
async def test_create_keeps_a_gnmi_port(api_client, db_session, default_org):
    access = {"gnmi": {"port": 57400}}
    response = await api_client.post(
        "/devices", json={"name": "srl-1", "mgmt_host": "192.0.2.50", "access_config": access}
    )

    assert response.status_code == 200, response.text
    device = await db_session.scalar(select(Device).where(Device.name == "srl-1"))
    assert device.access_config == access


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("access", "message"),
    [
        ({"gnmi": 57400}, "access_config.gnmi must be an object"),
        ({"gnmi": {"prot": 57400}}, "access_config.gnmi has unknown keys: prot"),
        ({"gnmi": {"port": "57400"}}, "access_config.gnmi.port must be a port number"),
        ({"gnmi": {"port": 0}}, "access_config.gnmi.port must be a port number"),
        ({"gnmi": {"port": 65536}}, "access_config.gnmi.port must be a port number"),
        ({"gnmi": {"port": True}}, "access_config.gnmi.port must be a port number"),
        ({"gnmi": {"port": None}}, "access_config.gnmi.port must be a port number"),
    ],
)
async def test_create_refuses_a_malformed_gnmi_section(
    api_client, db_session, default_org, access, message
):
    response = await api_client.post(
        "/devices", json={"name": "srl-2", "mgmt_host": "192.0.2.51", "access_config": access}
    )

    assert response.status_code == 422, response.text
    assert message in response.text
    assert await db_session.scalar(select(Device).where(Device.name == "srl-2")) is None


@pytest.mark.asyncio
async def test_update_refuses_a_text_gnmi_port(api_client, sample_device):
    response = await api_client.put(
        f"/devices/{sample_device.id}", json={"access_config": {"gnmi": {"port": "57400"}}}
    )

    assert response.status_code == 422, response.text
    assert "access_config.gnmi.port must be a port number" in response.text


def test_import_refuses_a_text_gnmi_port():
    with pytest.raises(ValidationError, match="access_config.gnmi.port must be a port number"):
        DeviceBundle.model_validate(
            {"name": "srl-3", "mgmt_host": "192.0.2.52", "access_config": {"gnmi": {"port": "x"}}}
        )
