# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
AUTH_COMPOSE_PATH = REPO_ROOT / "deploy" / "compose" / "docker-compose.auth.yml"
KEYCLOAK_THEME_DIR = REPO_ROOT / "deploy" / "compose" / "keycloak" / "themes" / "hegemony"
UI_BRAND_DIR = REPO_ROOT / "apps" / "ui" / "public" / "brand"


def test_auth_compose_mounts_hegemony_keycloak_theme() -> None:
    compose = yaml.safe_load(AUTH_COMPOSE_PATH.read_text(encoding="utf-8"))
    volumes = compose["services"]["keycloak"]["volumes"]

    assert "./keycloak/themes/hegemony:/opt/keycloak/themes/hegemony:ro" in volumes
    assert all(
        "/opt/keycloak/themes/hegemony/login/resources/img/" not in volume for volume in volumes
    )


def test_hegemony_keycloak_theme_reuses_stacked_logo_assets() -> None:
    theme_properties = (KEYCLOAK_THEME_DIR / "login" / "theme.properties").read_text(
        encoding="utf-8"
    )
    theme_css = (
        KEYCLOAK_THEME_DIR / "login" / "resources" / "css" / "hegemony-login.css"
    ).read_text(encoding="utf-8")

    assert "parent=keycloak" in theme_properties
    assert "styles=css/login.css css/hegemony-login.css" in theme_properties
    assert "logo-stacked.png" in theme_css
    assert "logo-stacked@2x.png" in theme_css
    assert "logo-stacked@3x.png" in theme_css
    assert "--hegemony-login-background: #000" in theme_css
    assert "flex-direction: column" in theme_css
    # Field groups are styled on every page (sign-in, password update, ...),
    # not only inside the sign-in form.
    assert "#kc-content-wrapper .input-group" in theme_css
    assert "#kc-content-wrapper .pf-c-input-group" in theme_css
    for density_suffix in ["", "@2x", "@3x"]:
        assert (
            KEYCLOAK_THEME_DIR / "login" / "resources" / "img" / f"logo-stacked{density_suffix}.png"
        ).is_file()


def test_hegemony_keycloak_theme_reuses_ui_favicon_asset() -> None:
    ui_favicon = UI_BRAND_DIR / "favicon.ico"
    theme_favicon = KEYCLOAK_THEME_DIR / "login" / "resources" / "img" / "favicon.ico"

    assert ui_favicon.is_file()
    assert theme_favicon.is_file()

    ui_favicon_bytes = ui_favicon.read_bytes()
    theme_favicon_bytes = theme_favicon.read_bytes()

    assert len(theme_favicon_bytes) == len(ui_favicon_bytes)
    assert (
        hashlib.sha256(theme_favicon_bytes).hexdigest()
        == hashlib.sha256(ui_favicon_bytes).hexdigest()
    )
