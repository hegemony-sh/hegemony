# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The caller's IdP groups come from the claim HEGEMONY_ORG_IDP_GROUP_CLAIM names.

IdP-driven membership sync (``apps/api/services/org_provisioning.py``) matches
``Principal.groups`` against the org IdP mappings, so a group claim the
validator does not read would make every mapping silently miss.
"""

from __future__ import annotations

from typing import Any

import pytest

from apps.api.auth.jwt_validator import JWTValidator
from packages.core import get_settings


def _principal_groups(payload: dict[str, Any]) -> list[str]:
    validator = JWTValidator(issuer="http://idp.invalid/realms/x", audience="hegemony-api")
    return validator._extract_principal({"sub": "u-1", **payload}).groups  # noqa: SLF001


def test_the_default_claim_is_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "groups")
    assert _principal_groups({"groups": ["/netops", "/noc"]}) == ["/netops", "/noc"]


def test_a_configured_claim_is_read_instead_of_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "hegemony_orgs")
    payload = {"groups": ["/ignored"], "hegemony_orgs": ["acme", "globex"]}
    assert _principal_groups(payload) == ["acme", "globex"]


def test_a_change_applies_to_the_next_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim is read per token: a Platform Configuration change needs no restart."""
    payload = {"groups": ["/a"], "orgs": ["b"]}
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "groups")
    assert _principal_groups(payload) == ["/a"]
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "orgs")
    assert _principal_groups(payload) == ["b"]


@pytest.mark.parametrize(
    ("value", "groups"),
    [
        ("acme", ["acme"]),
        (["acme", 7, None, {"x": 1}, "globex"], ["acme", "globex"]),
        (None, []),
        (42, []),
        ({"acme": True}, []),
    ],
)
def test_the_claim_shape_is_checked(
    monkeypatch: pytest.MonkeyPatch, value: Any, groups: list[str]
) -> None:
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "orgs")
    assert _principal_groups({"orgs": value}) == groups


def test_a_missing_claim_is_no_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "org_idp_group_claim", "orgs")
    assert _principal_groups({"groups": ["/netops"]}) == []
