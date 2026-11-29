# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The CI round trip's token stub signs what the route would, no more."""

from __future__ import annotations

import base64

import httpx
import pytest

from hegemony_registry.services.registry_tokens import decode_token
from tests.integration.registry_token_stub import (
    build_app,
    token_table,
    write_public_key_if_configured,
)

KEY = "ci-registry-token-signing-0123456789abcdef0123456789abcdef"


def test_token_table_parses_pairs_and_ignores_noise() -> None:
    assert token_table("a=registry:step:acme, b=registry:step:other,,=x,y=") == {
        "a": "registry:step:acme",
        "b": "registry:step:other",
    }


@pytest.mark.asyncio
async def test_the_stub_signs_like_the_route(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HEGEMONY_TEST_REGISTRY_TOKEN_KEY", KEY)
    monkeypatch.setenv("HEGEMONY_TEST_REGISTRY_TOKENS", "acme-token=registry:step:acme")
    monkeypatch.setenv("HEGEMONY_TEST_REGISTRY_SHARED_SLUG", "shared")
    monkeypatch.setenv("HEGEMONY_TEST_REGISTRY_PUBLIC_KEY_PATH", str(tmp_path / "public.pem"))
    assert write_public_key_if_configured() == str(tmp_path / "public.pem")
    public_pem = (tmp_path / "public.pem").read_bytes()
    assert public_pem.startswith(b"-----BEGIN PUBLIC KEY-----")

    transport = httpx.ASGITransport(app=build_app())
    basic = "Basic " + base64.b64encode(b"hegemony-run:acme-token").decode()

    def access(answer: httpx.Response) -> dict[str, list[str]]:
        assert answer.status_code == 200, answer.text
        claims = decode_token(answer.json()["token"], public_pem)
        return {entry["name"]: entry["actions"] for entry in claims["access"]}

    async with httpx.AsyncClient(transport=transport, base_url="http://stub") as client:
        health = await client.get("/healthz")
        assert health.status_code == 200

        anonymous = await client.get("/registry/token", params={"service": "hegemony-registry"})
        assert anonymous.status_code == 401
        assert anonymous.headers["www-authenticate"] == 'Basic realm="hegemony-registry"'

        unknown = await client.get(
            "/registry/token",
            params={"service": "hegemony-registry"},
            headers={"Authorization": "Basic " + base64.b64encode(b"x:nope").decode()},
        )
        assert unknown.status_code == 401

        decided = await client.get(
            "/registry/token",
            params=[
                ("service", "hegemony-registry"),
                ("scope", "repository:orgs/acme/x:pull,push"),
                ("scope", "repository:orgs/acme/ghcr.io/x:pull,push"),
                ("scope", "repository:orgs/shared/x:pull"),
                ("scope", "repository:orgs/other/x:pull"),
                ("scope", "repository::pull"),
            ],
            headers={"Authorization": basic},
        )
        assert access(decided) == {
            "orgs/acme/x": ["pull"],
            "orgs/acme/ghcr.io/x": ["pull", "push"],
            "orgs/shared/x": ["pull"],
        }
        assert decode_token(decided.json()["token"], public_pem)["sub"] == (
            "test:registry:step:acme"
        )
