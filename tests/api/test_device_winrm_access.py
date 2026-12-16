# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A device's ``access_config.winrm`` section is checked wherever a device is saved.

The worker reaches any device with this section over WinRM instead of SSH, so
a typo or a wrong type would only fail at run time. Saving and importing
refuse it instead, naming the field.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.models import Device
from apps.api.schemas_config_exchange import DeviceBundle

SECRET_REF = "{{ secret('vault://win/password') }}"


def _winrm(**extra: object) -> dict:
    return {"winrm": {"username_ref": "svc-hegemony", "password_ref": SECRET_REF, **extra}}


@pytest.mark.asyncio
async def test_create_keeps_a_valid_winrm_section(api_client, db_session, default_org):
    access = _winrm(port=5986, https=True, verify_tls=False, auth="ntlm")
    response = await api_client.post(
        "/devices", json={"name": "win-1", "mgmt_host": "192.0.2.40", "access_config": access}
    )

    assert response.status_code == 200, response.text
    device = await db_session.scalar(select(Device).where(Device.name == "win-1"))
    assert device.access_config == access


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("access", "message"),
    [
        ({"winrm": "on"}, "access_config.winrm must be an object"),
        (_winrm(passwrod_ref="x"), "access_config.winrm has unknown keys: passwrod_ref"),
        ({"winrm": {"username_ref": "svc"}}, "access_config.winrm.password_ref is required"),
        (_winrm(https="yes"), "access_config.winrm.https must be true or false"),
        (_winrm(verify_tls=0), "access_config.winrm.verify_tls must be true or false"),
        (_winrm(port=70000), "access_config.winrm.port must be a port number"),
        (_winrm(auth="kerberos"), "access_config.winrm.auth must be one of: ntlm"),
        # The organization's trusted CAs apply instead (Settings, Trusted CAs).
        (_winrm(ca_cert_ref="ca"), "access_config.winrm has unknown keys: ca_cert_ref"),
        # The worker's defaults apply to absent keys only: a null is refused.
        (_winrm(https=None), "access_config.winrm.https must be true or false"),
        (_winrm(verify_tls=None), "access_config.winrm.verify_tls must be true or false"),
        (_winrm(port=None), "access_config.winrm.port must be a port number"),
        (_winrm(auth=None), "access_config.winrm.auth must be one of: ntlm"),
    ],
)
async def test_create_refuses_a_malformed_winrm_section(
    api_client, db_session, default_org, access, message
):
    response = await api_client.post(
        "/devices", json={"name": "win-2", "mgmt_host": "192.0.2.41", "access_config": access}
    )

    assert response.status_code == 422, response.text
    assert message in response.text
    assert await db_session.scalar(select(Device).where(Device.name == "win-2")) is None


@pytest.mark.asyncio
async def test_update_refuses_a_malformed_winrm_section(api_client, sample_device):
    response = await api_client.put(
        f"/devices/{sample_device.id}", json={"access_config": _winrm(port="5986")}
    )

    assert response.status_code == 422, response.text


def test_an_imported_device_gets_the_same_checks():
    with pytest.raises(ValidationError, match="access_config.winrm.auth must be one of"):
        DeviceBundle(name="win-3", mgmt_host="192.0.2.42", access_config=_winrm(auth="basic"))
    bundle = DeviceBundle(name="win-3", mgmt_host="192.0.2.42", access_config=_winrm())
    assert bundle.access_config is not None
    assert bundle.access_config["winrm"]["username_ref"] == "svc-hegemony"


def test_an_imported_non_string_key_is_a_field_error():
    # YAML reads an unquoted ``1:`` as an int, which cannot be sorted with strings.
    access = {"winrm": {**_winrm()["winrm"], 1: "x", "zz": "y"}}
    with pytest.raises(ValidationError, match="access_config.winrm has unknown keys: 1, zz"):
        DeviceBundle(name="win-4", mgmt_host="192.0.2.43", access_config=access)
