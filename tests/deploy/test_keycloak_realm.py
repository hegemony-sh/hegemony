# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
from pathlib import Path

REALM = Path(__file__).resolve().parents[2] / "deploy/compose/keycloak/realm-export.json"


def test_production_realm_has_no_sample_accounts_or_groups():
    realm = json.loads(REALM.read_text())
    assert realm.get("users", []) == []
    assert realm.get("groups", []) == []
    assert {"hegemony-ui", "hegemony-api"} <= {client["clientId"] for client in realm["clients"]}
    assert {"admin", "editor", "operator", "approver", "auditor", "viewer"} <= {
        role["name"] for role in realm["roles"]["realm"]
    }
    assert realm["loginTheme"] == "hegemony"


def test_production_realm_ships_no_client_secret():
    """A secret in this public file is a secret everyone knows; keycloak-init generates one."""
    realm = json.loads(REALM.read_text())
    assert [c["clientId"] for c in realm["clients"] if "secret" in c] == []
    assert "REPLACE_IN_PRODUCTION" not in REALM.read_text()
