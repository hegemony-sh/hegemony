# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory access-config validation keeps a Windows device's winrm scope.

The worker reaches a device with ``access_config.winrm`` over WinRM. Before
this scope was known here, a provider could not hand over a Windows device,
and the local provider failed to list a WinRM device saved through the API.
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.inventory.validation import (
    merge_access_config,
    validate_access_config,
)

_USER = "{{ secret('vault://lab/win/username') }}"
_PASSWORD = "{{ secret('vault://lab/win/password') }}"


def _validate(access_config: dict[str, Any], *, allow_raw_literals: bool = False) -> dict:
    return validate_access_config(
        access_config,
        provider_id="p1",
        provider_type="netbox",
        operation="query_devices",
        allow_raw_literals=allow_raw_literals,
    )


def test_validate_keeps_the_winrm_block() -> None:
    block = {
        "username_ref": _USER,
        "password_ref": _PASSWORD,
        "ca_cert_ref": "{{ secret('vault://lab/win/ca') }}",
        "port": 5986,
        "https": True,
        "verify_tls": False,
        "auth": "ntlm",
    }

    assert _validate({"winrm": block}) == {"winrm": block}


def test_local_device_winrm_block_with_plain_values_is_kept() -> None:
    """The local provider lists devices saved through the API, raw values allowed."""
    out = _validate(
        {"winrm": {"username_ref": "Administrator", "password_ref": _PASSWORD}},
        allow_raw_literals=True,
    )

    assert out["winrm"]["username_ref"] == "Administrator"


def test_provider_winrm_ref_must_be_a_secret_reference() -> None:
    with pytest.raises(InventoryProviderError, match="winrm.username_ref"):
        _validate({"winrm": {"username_ref": "Administrator", "password_ref": _PASSWORD}})


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"username_ref": _USER}, "winrm.password_ref is required"),
        ({}, "winrm.username_ref is required"),
        ({"username_ref": " ", "password_ref": None}, "winrm.username_ref is required"),
        ({"username_ref": _USER, "password_ref": _PASSWORD, "auth": "basic"}, "auth"),
    ],
)
def test_unusable_winrm_block_is_refused(block: dict[str, Any], message: str) -> None:
    """A block the worker could not log in with fails here, not on every run."""
    with pytest.raises(InventoryProviderError, match=message):
        _validate({"winrm": block})


@pytest.mark.parametrize(
    "extra",
    [{"verify_tls": "false"}, {"https": 1}, {"port": "5986"}, {"username": "x"}],
)
def test_winrm_block_with_wrong_types_or_unknown_keys_is_refused(extra: dict[str, Any]) -> None:
    """Text ``"false"`` must not be dropped or read as true: TLS would be off."""
    with pytest.raises(InventoryProviderError):
        _validate({"winrm": {"username_ref": _USER, "password_ref": _PASSWORD, **extra}})


def test_merge_keeps_an_explicit_false_from_the_device() -> None:
    """A device's ``verify_tls: false`` is not lost to the provider default."""
    merged = merge_access_config(
        {"winrm": {"username_ref": _USER, "password_ref": _PASSWORD, "verify_tls": False}},
        None,
        {"winrm": {"username_ref": _USER, "password_ref": _PASSWORD, "verify_tls": True}},
        provider_id="p1",
        provider_type="netbox",
        operation="query_devices",
        identity_allows_raw=False,
    )

    assert merged["winrm"] == {
        "username_ref": _USER,
        "password_ref": _PASSWORD,
        "verify_tls": False,
    }
