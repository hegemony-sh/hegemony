# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
KEYCLOAK_INIT_PATH = REPO_ROOT / "deploy" / "compose" / "keycloak" / "keycloak-init.sh"
REALM_EXPORT_PATH = REPO_ROOT / "deploy" / "compose" / "keycloak" / "realm-export.json"


def test_keycloak_init_repairs_account_console_default_scopes() -> None:
    script = KEYCLOAK_INIT_PATH.read_text(encoding="utf-8")

    assert 'LOGIN_THEME_NAME="hegemony"' in script
    assert "Configuring realm branding" in script
    assert '"loginTheme": "${THEME_JSON}"' in script
    assert '"${KEYCLOAK_URL}/admin/realms/${REALM}"' in script
    assert 'ACCOUNT_CONSOLE_CLIENT_ID="account-console"' in script
    assert 'briefly renders as "Anonymous"' in script
    assert "for SCOPE_NAME in profile email roles web-origins; do" in script
    assert 'assign_default_client_scope "$ACCOUNT_CONSOLE_CLIENT_UUID" "$SCOPE_NAME"' in script
    assert 'IMPORTED_INTERACTIVE_USERS="${KEYCLOAK_IMPORTED_USERS:-}"' in script
    assert 'assign_default_realm_role_to_user "$USERNAME"' in script


def test_keycloak_init_scripts_use_timeout_retry_wrapper() -> None:
    script = KEYCLOAK_INIT_PATH.read_text(encoding="utf-8")

    assert "kc_curl()" in script
    assert "--connect-timeout 5" in script
    assert "--max-time 30" in script
    assert "--retry 5" in script
    assert "curl -sS" in script
    assert "$(curl -sS" not in script
    assert "| curl -sS" not in script


def test_keycloak_init_keeps_responses_out_of_the_shared_tmp() -> None:
    # A fixed name in a shared /tmp can belong to another user, and curl then
    # fails to write it (exit 23).
    script = KEYCLOAK_INIT_PATH.read_text(encoding="utf-8")

    assert "/tmp/" not in script
    assert "WORK_DIR=$(mktemp -d)" in script
    assert "trap 'rm -rf \"$WORK_DIR\"' EXIT" in script


# --- Behaviour against a stand-in Keycloak admin API -------------------------

LEGACY_SECRET = "REPLACE_IN_PRODUCTION"
OPERATOR_SECRET = "operator-chosen-secret-value"
GENERATED_SECRET = "generated-secret-value"
UI_UUID = "11111111-1111-1111-1111-111111111111"
ACCOUNT_UUID = "22222222-2222-2222-2222-222222222222"
AUTOMATION_UUID = "33333333-3333-3333-3333-333333333333"
API_UUID = "44444444-4444-4444-4444-444444444444"
WORKER_SECRET = "worker-secret-from-the-env-file"
SCHEDULER_SECRET = "scheduler-secret-from-the-env-file"


class _FakeKeycloak(ThreadingHTTPServer):
    """Just enough of the Keycloak admin API for keycloak-init.sh to run."""

    def __init__(
        self,
        secret_status: int,
        secret_body: dict,
        lookup_status: int,
        automation_client: bool,
        realm_status: int = 200,
        password_policy: str | None = None,
        browser_flow: str = "browser",
        flows_status: int = 200,
        fail_provider: str | None = None,
        api_lookup_status: int = 200,
        api_admin_role_status: int | None = 200,
        ui_mappers: list[dict] | None = None,
        ui_mappers_status: int = 200,
        ui_mapper_add_status: int = 201,
        service_clients: dict[str, list[dict]] | None = None,
    ) -> None:
        super().__init__(("127.0.0.1", 0), _FakeKeycloakHandler)
        self.secret_status = secret_status
        self.secret_body = secret_body
        self.lookup_status = lookup_status
        self.automation_client = automation_client
        self.realm_status = realm_status
        self.password_policy = password_policy
        self.browser_flow = browser_flow
        self.flows_status = flows_status
        # Adding this authenticator fails, as a half-built flow would.
        self.fail_provider = fail_provider
        self.api_lookup_status = api_lookup_status
        # Reading the admin role of hegemony-api: 200 when the realm has it,
        # 404 when the client has no such role, None for no client at all.
        self.api_admin_role_status = api_admin_role_status
        # The protocol mappers of the hegemony-ui client; step 10 adds one.
        self.ui_mappers: list[dict] = list(ui_mappers or [])
        self.ui_mappers_status = ui_mappers_status
        self.ui_mapper_add_status = ui_mapper_add_status
        # The workers' and the scheduler's clients that already exist, by
        # clientId, with their protocol mappers; step 11 creates the others.
        self.service_clients: dict[str, dict] = {
            client_id: {"uuid": f"5555555{i}-5555-5555-5555-555555555555", "mappers": list(m)}
            for i, (client_id, m) in enumerate((service_clients or {}).items())
        }
        self.client_writes: list[tuple[str, dict]] = []
        self.mapper_updates: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.realm_updates: list[dict] = []
        # Flows by alias: {"id", "top_level", "executions"}; each execution is
        # {"id", "requirement", and "providerId" or "flowId" plus "displayName"}.
        self.flows: dict[str, dict] = {
            alias: {"id": f"builtin-{alias}", "top_level": True, "executions": []}
            for alias in ("browser", "direct grant", "registration", "reset credentials")
        }
        self.configs: dict[str, dict] = {}
        self.deleted_flows: list[str] = []
        self._ids = 0

    def new_id(self) -> str:
        self._ids += 1
        return f"00000000-0000-0000-0000-{self._ids:012d}"

    def add_flow(self, alias: str, *, top_level: bool) -> str:
        flow_id = self.new_id()
        self.flows[alias] = {"id": flow_id, "top_level": top_level, "executions": []}
        return flow_id

    def mfa_flow(self) -> dict:
        """The flow keycloak-init built, as nested (step, requirement, detail) tuples."""
        by_id = {flow["id"]: alias for alias, flow in self.flows.items()}

        def describe(alias: str) -> list:
            steps = []
            for execution in self.flows[alias]["executions"]:
                if "flowId" in execution:
                    sub = by_id[execution["flowId"]]
                    steps.append((sub, execution["requirement"], describe(sub)))
                else:
                    config = self.configs.get(execution["id"], {}).get("config")
                    steps.append((execution["providerId"], execution["requirement"], config))
            return steps

        return {"hegemony browser": describe("hegemony browser")}


class _FakeKeycloakHandler(BaseHTTPRequestHandler):
    server: _FakeKeycloak

    def log_message(self, *_args) -> None:
        return

    def _reply(self, status: int, body: object | None = None, location: str | None = None) -> None:
        payload = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if location is not None:
            host, port = self.server.server_address[:2]
            self.send_header("Location", f"http://{host}:{port}{location}")
        self.end_headers()
        self.wfile.write(payload)

    def _handle_flows(self, method: str, rest: str, body: dict) -> None:
        """The authentication-flow part of the admin API, enough for step 9."""
        server = self.server
        base = "/admin/realms/hegemony/authentication"
        parts = rest.split("/")
        if method == "GET" and rest == "flows":
            flows = [
                {"id": flow["id"], "alias": alias, "topLevel": True}
                for alias, flow in server.flows.items()
                if flow["top_level"]
            ]
            self._reply(server.flows_status, flows)
        elif method == "POST" and rest == "flows":
            flow_id = server.add_flow(body["alias"], top_level=True)
            self._reply(201, location=f"{base}/flows/{flow_id}")
        elif method == "PUT" and parts[0] == "flows" and len(parts) == 2:
            [alias] = [alias for alias, flow in server.flows.items() if flow["id"] == parts[1]]
            server.flows[body["alias"]] = server.flows.pop(alias)
            self._reply(204)
        elif method == "DELETE" and parts[0] == "flows" and len(parts) == 2:
            server.deleted_flows.append(parts[1])
            for alias, flow in list(server.flows.items()):
                if flow["id"] == parts[1]:
                    del server.flows[alias]
            self._reply(204)
        elif parts[0] == "flows" and len(parts) >= 3 and parts[2] == "executions":
            flow = server.flows[parts[1]]
            if method == "GET" and len(parts) == 3:
                self._reply(200, flow["executions"])
            elif method == "PUT" and len(parts) == 3:
                [execution] = [e for e in flow["executions"] if e["id"] == body["id"]]
                execution["requirement"] = body["requirement"]
                self._reply(204)
            elif method == "POST" and parts[3:] == ["execution"]:
                if body["provider"] == server.fail_provider:
                    self._reply(400, {"error": "refused"})
                    return
                execution_id = server.new_id()
                flow["executions"].append(
                    {"id": execution_id, "requirement": "DISABLED", "providerId": body["provider"]}
                )
                self._reply(201, location=f"{base}/executions/{execution_id}")
            elif method == "POST" and parts[3:] == ["flow"]:
                flow_id = server.add_flow(body["alias"], top_level=False)
                flow["executions"].append(
                    {
                        "id": server.new_id(),
                        "requirement": "DISABLED",
                        "displayName": body["alias"],
                        "authenticationFlow": True,
                        "flowId": flow_id,
                    }
                )
                self._reply(201, location=f"{base}/flows/{flow_id}")
            else:
                self._reply(404, {"error": "unexpected"})
        elif method == "POST" and parts[0] == "executions" and parts[2:] == ["config"]:
            config_id = server.new_id()
            server.configs[parts[1]] = body
            self._reply(201, location=f"{base}/executions/{parts[1]}/config/{config_id}")
        else:
            self._reply(404, {"error": "unexpected"})

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = urlsplit(self.path)
        query = parse_qs(path.query)
        self.server.calls.append((method, unquote(path.path)))
        base = "/admin/realms/hegemony"
        clients = {"hegemony-ui": UI_UUID, "account-console": ACCOUNT_UUID}
        if self.server.automation_client:
            clients["hegemony-automation"] = AUTOMATION_UUID
        if self.server.api_admin_role_status is not None:
            clients["hegemony-api"] = API_UUID
        service_by_uuid = {c["uuid"]: c for c in self.server.service_clients.values()}
        for client_id, client in self.server.service_clients.items():
            clients[client_id] = client["uuid"]
        client_part = path.path.removeprefix(f"{base}/clients/").split("/")
        if path.path.startswith(f"{base}/authentication/"):
            rest = unquote(path.path.removeprefix(f"{base}/authentication/"))
            self._handle_flows(method, rest, json.loads(body) if body else {})
        elif path.path == "/realms/master/protocol/openid-connect/token":
            self._reply(200, {"access_token": "admin-token"})
        elif (
            method == "GET"
            and path.path == f"{base}/clients"
            and query["clientId"][0] == "hegemony-automation"
            and self.server.lookup_status != 200
        ):
            self._reply(self.server.lookup_status, {"error": "forbidden"})
        elif (
            method == "GET"
            and path.path == f"{base}/clients"
            and query["clientId"][0] == "hegemony-api"
            and self.server.api_lookup_status != 200
        ):
            self._reply(self.server.api_lookup_status, {"error": "forbidden"})
        elif method == "GET" and path.path == f"{base}/clients":
            client_id = query["clientId"][0]
            found = (
                [{"id": clients[client_id], "clientId": client_id}] if client_id in clients else []
            )
            self._reply(200, found)
        elif method == "GET" and path.path == f"{base}/client-scopes":
            names = ("profile", "email", "roles", "web-origins")
            self._reply(
                200,
                [
                    {"id": f"aaaaaaaa-0000-0000-0000-00000000000{i}", "name": n}
                    for i, n in enumerate(names)
                ],
            )
        elif method == "GET" and path.path == base:
            realm: dict[str, object] = {
                "id": "realm-id",
                "realm": "hegemony",
                "browserFlow": self.server.browser_flow,
            }
            if self.server.password_policy is not None:
                realm["passwordPolicy"] = self.server.password_policy
            self._reply(self.server.realm_status, realm)
        elif method == "PUT" and path.path == base:
            update = json.loads(body)
            self.server.realm_updates.append(update)
            self.server.browser_flow = update.get("browserFlow", self.server.browser_flow)
            self._reply(204)
        elif method == "GET" and path.path == f"{base}/roles/default-roles-hegemony":
            self._reply(
                200,
                {"id": "bbbbbbbb-0000-0000-0000-000000000000", "name": "default-roles-hegemony"},
            )
        elif method == "GET" and path.path == f"{base}/clients/{API_UUID}/roles/admin":
            status = self.server.api_admin_role_status or 404
            self._reply(status, {"name": "admin"} if status == 200 else {"error": "not found"})
        elif path.path == f"{base}/clients/{UI_UUID}/protocol-mappers/models":
            if method == "GET":
                self._reply(self.server.ui_mappers_status, self.server.ui_mappers)
            elif self.server.ui_mapper_add_status == 201:
                self.server.ui_mappers.append(json.loads(body))
                self._reply(201)
            else:
                self._reply(self.server.ui_mapper_add_status, {"error": "refused"})
        elif method == "POST" and path.path == f"{base}/clients":
            created = json.loads(body)
            self.server.client_writes.append(("POST", created))
            self.server.service_clients[created["clientId"]] = {
                "uuid": self.server.new_id(),
                "mappers": [],
            }
            self._reply(201)
        elif client_part[0] in service_by_uuid:
            client = service_by_uuid[client_part[0]]
            if method == "PUT" and len(client_part) == 1:
                self.server.client_writes.append(("PUT", json.loads(body)))
                self._reply(204)
            elif client_part[1:] == ["protocol-mappers", "models"] and method == "GET":
                self._reply(200, client["mappers"])
            elif client_part[1:] == ["protocol-mappers", "models"] and method == "POST":
                mapper = json.loads(body)
                if any(m["name"] == mapper["name"] for m in client["mappers"]):
                    # Keycloak refuses a second mapper of the same name.
                    self._reply(409, {"errorMessage": "Protocol mapper exists with same name"})
                    return
                client["mappers"].append({"id": self.server.new_id(), **mapper})
                self._reply(201)
            elif client_part[1:3] == ["protocol-mappers", "models"] and method == "PUT":
                [existing] = [m for m in client["mappers"] if m.get("id") == client_part[3]]
                existing.update(json.loads(body))
                self.server.mapper_updates.append(client_part[3])
                self._reply(204)
            else:
                self._reply(404, {"error": "unexpected"})
        elif path.path == f"{base}/clients/{AUTOMATION_UUID}/client-secret":
            if method == "GET":
                self._reply(self.server.secret_status, self.server.secret_body)
            else:
                self._reply(200, {"type": "secret", "value": GENERATED_SECRET})
        elif method == "PUT":
            self._reply(204)
        else:
            self._reply(404, {"error": "unexpected"})

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802 - http.server API
        self._handle("PUT")

    def do_DELETE(self) -> None:  # noqa: N802 - http.server API
        self._handle("DELETE")


def _run_init(
    secret_status: int = 200,
    secret_body: dict | None = None,
    *,
    lookup_status: int = 200,
    automation_client: bool = True,
) -> tuple[subprocess.CompletedProcess, list]:
    result, server = _run_init_against(
        _FakeKeycloak(
            secret_status,
            secret_body
            if secret_body is not None
            else {"type": "secret", "value": OPERATOR_SECRET},
            lookup_status,
            automation_client,
        )
    )
    secret_calls = [method for method, path in server.calls if path.endswith("/client-secret")]
    return result, secret_calls


def _run_init_against(
    server: _FakeKeycloak, **extra_env: str
) -> tuple[subprocess.CompletedProcess, _FakeKeycloak]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    tmp_dir = tempfile.TemporaryDirectory()
    try:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "TMPDIR": tmp_dir.name,
            "KEYCLOAK_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "KEYCLOAK_ADMIN": "admin",
            "KEYCLOAK_ADMIN_PASSWORD": "admin-password",
            "KC_REALM_NAME": "hegemony",
            "HEGEMONY_UI_PUBLIC_URL": "http://localhost:8080",
            "HEGEMONY_WORKER_CLIENT_SECRET": WORKER_SECRET,
            "HEGEMONY_SCHEDULER_CLIENT_SECRET": SCHEDULER_SECRET,
            **extra_env,
        }
        result = subprocess.run(
            ["sh", str(KEYCLOAK_INIT_PATH)],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        # The script keeps response bodies, one of them a secret, in a private
        # directory it removes on exit.
        assert os.listdir(tmp_dir.name) == []
    finally:
        server.shutdown()
        server.server_close()
        tmp_dir.cleanup()
    return result, server


needs_curl = pytest.mark.skipif(shutil.which("curl") is None, reason="keycloak-init.sh needs curl")


@needs_curl
@pytest.mark.parametrize(
    "secret_body",
    [{"type": "secret", "value": LEGACY_SECRET}, {"type": "secret"}],
    ids=["legacy-placeholder", "no-secret"],
)
def test_keycloak_init_replaces_a_known_or_missing_automation_secret(secret_body) -> None:
    result, secret_calls = _run_init(200, secret_body)

    assert result.returncode == 0, result.stdout + result.stderr
    assert secret_calls == ["GET", "POST"]
    output = result.stdout + result.stderr
    assert LEGACY_SECRET not in output
    assert GENERATED_SECRET not in output


@needs_curl
def test_keycloak_init_keeps_an_operator_set_automation_secret() -> None:
    result, secret_calls = _run_init(200, {"type": "secret", "value": OPERATOR_SECRET})

    assert result.returncode == 0, result.stdout + result.stderr
    assert secret_calls == ["GET"]
    assert OPERATOR_SECRET not in result.stdout + result.stderr


@needs_curl
def test_keycloak_init_fails_closed_when_the_secret_cannot_be_read() -> None:
    result, secret_calls = _run_init(403, {"error": "forbidden"})

    assert result.returncode != 0
    assert secret_calls == ["GET"]


@needs_curl
def test_keycloak_init_fails_closed_when_the_automation_client_lookup_fails() -> None:
    result, secret_calls = _run_init(lookup_status=403)

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert secret_calls == []


@needs_curl
def test_keycloak_init_skips_a_realm_without_the_automation_client() -> None:
    result, secret_calls = _run_init(automation_client=False)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "not found; skipping" in result.stdout
    assert secret_calls == []


# --- Password policy ---------------------------------------------------


def _default_password_policy() -> str:
    return json.loads(REALM_EXPORT_PATH.read_text(encoding="utf-8"))["passwordPolicy"]


def test_the_realm_file_and_keycloak_init_carry_the_same_password_policy() -> None:
    policy = _default_password_policy()
    script = KEYCLOAK_INIT_PATH.read_text(encoding="utf-8")

    assert f'DEFAULT_PASSWORD_POLICY="{policy}"' in script
    # Long enough, long passphrases allowed, no composition rules or expiry.
    assert "length(12)" in policy
    assert "maxLength(128)" in policy
    for rule in ("digits", "upperCase", "lowerCase", "specialChars", "forceExpiredPasswordChange"):
        assert rule not in policy


def _policy_updates(server: _FakeKeycloak) -> list[str]:
    return [
        update["passwordPolicy"] for update in server.realm_updates if "passwordPolicy" in update
    ]


@needs_curl
@pytest.mark.parametrize("password_policy", [None, ""], ids=["absent", "empty"])
def test_keycloak_init_gives_a_realm_without_a_password_policy_the_default(
    password_policy: str | None,
) -> None:
    """The realm an existing deployment imported before the policy existed has none."""
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            password_policy=password_policy,
        )
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _policy_updates(server) == [_default_password_policy()]


@needs_curl
def test_keycloak_init_keeps_a_password_policy_an_operator_set() -> None:
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            password_policy="length(16) and passwordHistory(10)",
        )
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _policy_updates(server) == []
    assert "policy already set; unchanged" in result.stdout


@needs_curl
def test_keycloak_init_fails_closed_when_the_realm_cannot_be_read() -> None:
    """A failed read must not pass for a realm without a policy."""
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            realm_status=403,
            password_policy="length(16)",
        )
    )

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert _policy_updates(server) == []


# --- One-time code for the admin role ----------------------------------

MFA_FLOW = "hegemony browser"
MFA_FLOW_BUILDING = "hegemony browser incomplete"
ADMIN_ROLE = {"condUserRole": "admin", "negate": "false"}
NOT_ADMIN_ROLE = {"condUserRole": "admin", "negate": "true"}
API_ADMIN_ROLE = {"condUserRole": "hegemony-api.admin", "negate": "false"}
NOT_API_ADMIN_ROLE = {"condUserRole": "hegemony-api.admin", "negate": "true"}


def _expected_mfa_flow(*, api_admin_role: bool) -> dict:
    """Keycloak's built-in browser flow, with the one-time code always asked of
    the admin role, then of hegemony-api's admin role where the realm has it,
    and of everyone else only once they set one up."""
    api_admin = [
        (
            f"{MFA_FLOW} hegemony-api admin one-time code",
            "CONDITIONAL",
            [
                ("conditional-user-role", "REQUIRED", API_ADMIN_ROLE),
                ("conditional-user-role", "REQUIRED", NOT_ADMIN_ROLE),
                ("auth-otp-form", "REQUIRED", None),
            ],
        )
    ]
    return {
        MFA_FLOW: [
            ("auth-cookie", "ALTERNATIVE", None),
            ("identity-provider-redirector", "ALTERNATIVE", None),
            (
                f"{MFA_FLOW} forms",
                "ALTERNATIVE",
                [
                    ("auth-username-password-form", "REQUIRED", None),
                    (
                        f"{MFA_FLOW} admin one-time code",
                        "CONDITIONAL",
                        [
                            ("conditional-user-role", "REQUIRED", ADMIN_ROLE),
                            ("auth-otp-form", "REQUIRED", None),
                        ],
                    ),
                    *(api_admin if api_admin_role else []),
                    (
                        f"{MFA_FLOW} optional one-time code",
                        "CONDITIONAL",
                        [
                            ("conditional-user-configured", "REQUIRED", None),
                            ("conditional-user-role", "REQUIRED", NOT_ADMIN_ROLE),
                            *(
                                [("conditional-user-role", "REQUIRED", NOT_API_ADMIN_ROLE)]
                                if api_admin_role
                                else []
                            ),
                            ("auth-otp-form", "REQUIRED", None),
                        ],
                    ),
                ],
            ),
        ]
    }


def _keycloak(**kwargs) -> _FakeKeycloak:
    return _FakeKeycloak(200, {"type": "secret", "value": OPERATOR_SECRET}, 200, True, **kwargs)


def _flow_writes(server: _FakeKeycloak) -> list[tuple[str, str]]:
    return [
        (method, path)
        for method, path in server.calls
        if "/authentication/" in path and method != "GET"
    ]


def _browser_flow_updates(server: _FakeKeycloak) -> list[str]:
    return [update["browserFlow"] for update in server.realm_updates if "browserFlow" in update]


def test_the_one_time_code_roles_are_roles_of_the_bundled_realm() -> None:
    """The realm role, and the client role the API also takes for an admin."""
    realm = json.loads(REALM_EXPORT_PATH.read_text(encoding="utf-8"))
    script = KEYCLOAK_INIT_PATH.read_text(encoding="utf-8")

    assert 'MFA_ROLE="admin"' in script
    assert 'MFA_CLIENT_ID="${HEGEMONY_KEYCLOAK_AUDIENCE:-hegemony-api}"' in script
    assert "admin" in {role["name"] for role in realm["roles"]["realm"]}
    assert "admin" in {role["name"] for role in realm["roles"]["client"]["hegemony-api"]}


@needs_curl
def test_keycloak_init_requires_a_one_time_code_from_admins() -> None:
    """A realm on the built-in browser flow, as a new or existing realm is."""
    result, server = _run_init_against(_keycloak())

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.mfa_flow() == _expected_mfa_flow(api_admin_role=True)
    assert MFA_FLOW_BUILDING not in server.flows
    assert _browser_flow_updates(server) == [MFA_FLOW]
    assert (
        "admin one-time code: required for the 'admin' role and the "
        "'hegemony-api.admin' client role (applied)"
    ) in result.stdout


@needs_curl
def test_keycloak_init_names_the_flow_only_once_it_is_whole() -> None:
    """A run killed part-way leaves no flow by the name the next run binds."""
    result, server = _run_init_against(_keycloak())

    assert result.returncode == 0, result.stdout + result.stderr
    writes = _flow_writes(server)
    flow_id = server.flows[MFA_FLOW]["id"]
    assert writes[0] == ("POST", "/admin/realms/hegemony/authentication/flows")
    assert writes[-1] == ("PUT", f"/admin/realms/hegemony/authentication/flows/{flow_id}")
    assert all(MFA_FLOW + "/" not in path for _, path in writes)


@needs_curl
@pytest.mark.parametrize("api_admin_role_status", [404, None], ids=["no-role", "no-client"])
def test_keycloak_init_asks_only_the_realm_role_without_the_api_client_role(
    api_admin_role_status: int | None,
) -> None:
    """A condition on a role the realm lacks never holds, even negated."""
    result, server = _run_init_against(_keycloak(api_admin_role_status=api_admin_role_status))

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.mfa_flow() == _expected_mfa_flow(api_admin_role=False)
    assert _browser_flow_updates(server) == [MFA_FLOW]
    assert "admin one-time code: required for the 'admin' role (applied)" in result.stdout


@needs_curl
@pytest.mark.parametrize(
    "failure",
    [{"api_lookup_status": 403}, {"api_admin_role_status": 500}],
    ids=["client-lookup", "role-lookup"],
)
def test_keycloak_init_fails_closed_when_the_api_client_role_cannot_be_read(
    failure: dict,
) -> None:
    """Building without the client role would let its holders in without a code."""
    result, server = _run_init_against(_keycloak(**failure))

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []


@needs_curl
def test_keycloak_init_refuses_an_audience_it_cannot_put_in_a_condition() -> None:
    result, server = _run_init_against(_keycloak(), HEGEMONY_KEYCLOAK_AUDIENCE='api"x')

    assert result.returncode != 0
    assert "HEGEMONY_KEYCLOAK_AUDIENCE" in result.stdout
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []


@needs_curl
def test_keycloak_init_builds_again_over_a_flow_an_interrupted_run_left() -> None:
    server = _keycloak()
    leftover_id = server.add_flow(MFA_FLOW_BUILDING, top_level=True)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.deleted_flows == [leftover_id]
    assert MFA_FLOW_BUILDING not in server.flows
    assert server.mfa_flow() == _expected_mfa_flow(api_admin_role=True)
    assert _browser_flow_updates(server) == [MFA_FLOW]


@needs_curl
def test_keycloak_init_leaves_the_flow_alone_once_it_is_in_use() -> None:
    """An operator's changes to the flow, after it was built, stay."""
    server = _keycloak(browser_flow=MFA_FLOW)
    server.add_flow(MFA_FLOW, top_level=True)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []
    assert "already required; unchanged" in result.stdout


@needs_curl
def test_keycloak_init_binds_the_flow_again_without_building_a_second() -> None:
    """After HEGEMONY_ADMIN_MFA_REQUIRED=false, then true again."""
    server = _keycloak()
    server.add_flow(MFA_FLOW, top_level=True)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == [MFA_FLOW]


@needs_curl
@pytest.mark.parametrize("required", ["true", "false"])
def test_keycloak_init_leaves_an_operators_own_browser_flow_alone(required: str) -> None:
    result, server = _run_init_against(
        _keycloak(browser_flow="corporate browser"), HEGEMONY_ADMIN_MFA_REQUIRED=required
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []


@needs_curl
def test_keycloak_init_binds_the_built_in_flow_back_when_turned_off() -> None:
    server = _keycloak(browser_flow=MFA_FLOW)
    server.add_flow(MFA_FLOW, top_level=True)

    result, server = _run_init_against(server, HEGEMONY_ADMIN_MFA_REQUIRED="false")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _browser_flow_updates(server) == ["browser"]
    # The flow stays, so turning the code back on reuses it.
    assert MFA_FLOW in server.flows
    assert "turned off (HEGEMONY_ADMIN_MFA_REQUIRED=false)" in result.stdout


@needs_curl
def test_keycloak_init_builds_nothing_when_turned_off() -> None:
    result, server = _run_init_against(_keycloak(), HEGEMONY_ADMIN_MFA_REQUIRED="false")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []


@needs_curl
def test_anything_but_false_keeps_the_one_time_code_required() -> None:
    result, server = _run_init_against(_keycloak(), HEGEMONY_ADMIN_MFA_REQUIRED="no")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "neither true nor false" in result.stdout
    assert _browser_flow_updates(server) == [MFA_FLOW]


@needs_curl
def test_keycloak_init_removes_a_half_built_flow_and_fails() -> None:
    """Nothing uses the flow until it is bound, so the next run builds it whole."""
    result, server = _run_init_against(_keycloak(fail_provider="auth-otp-form"))

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert MFA_FLOW not in server.flows
    assert MFA_FLOW_BUILDING not in server.flows
    assert len(server.deleted_flows) == 1
    assert _browser_flow_updates(server) == []


@needs_curl
def test_keycloak_init_fails_closed_when_the_flows_cannot_be_listed() -> None:
    """A failed read must not pass for a realm without the flow."""
    result, server = _run_init_against(_keycloak(flows_status=403))

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []


# --- Step 10: the sign-in time in the UI client's access tokens ---------------


def _auth_time_mapper() -> dict:
    """The mapper the bundled realm gives the UI client."""
    realm = json.loads(REALM_EXPORT_PATH.read_text(encoding="utf-8"))
    [ui] = [client for client in realm["clients"] if client["clientId"] == "hegemony-ui"]
    [mapper] = [m for m in ui["protocolMappers"] if m["config"].get("claim.name") == "auth_time"]
    return mapper


def _mapper_writes(server: _FakeKeycloak) -> list[tuple[str, str]]:
    """Mapper writes on the UI client (step 11 writes the service clients' own)."""
    return [
        (method, path)
        for method, path in server.calls
        if path.endswith(f"/clients/{UI_UUID}/protocol-mappers/models") and method != "GET"
    ]


def test_the_bundled_realm_puts_the_sign_in_time_in_access_tokens() -> None:
    """Step-up authentication reads auth_time; without it every such action is refused."""
    mapper = _auth_time_mapper()

    assert mapper["protocolMapper"] == "oidc-usersessionmodel-note-mapper"
    assert mapper["config"]["user.session.note"] == "AUTH_TIME"
    assert mapper["config"]["access.token.claim"] == "true"
    # A number, as the API compares it with the clock.
    assert mapper["config"]["jsonType.label"] == "long"


@needs_curl
def test_keycloak_init_gives_an_existing_realm_the_sign_in_time() -> None:
    """A realm imported before the mapper existed: an import never changes it."""
    result, server = _run_init_against(_keycloak())

    assert result.returncode == 0, result.stdout + result.stderr
    # The same mapper a new realm gets from the realm file.
    assert server.ui_mappers == [_auth_time_mapper()]
    assert "sign-in time in tokens (auth_time): added" in result.stdout


@needs_curl
def test_keycloak_init_keeps_a_sign_in_time_mapper_that_is_there() -> None:
    """A new realm has it from the realm file; an operator may have their own."""
    own = {"name": "my auth time", "config": {"claim.name": "auth_time"}}
    result, server = _run_init_against(_keycloak(ui_mappers=[own]))

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.ui_mappers == [own]
    assert _mapper_writes(server) == []
    assert "sign-in time in tokens (auth_time): kept" in result.stdout


@needs_curl
def test_keycloak_init_fails_closed_when_the_mappers_cannot_be_read() -> None:
    """A failed read must not pass for a client without the mapper."""
    result, server = _run_init_against(_keycloak(ui_mappers_status=403))

    assert result.returncode != 0
    assert "Init Complete" not in result.stdout
    assert _mapper_writes(server) == []


@needs_curl
def test_keycloak_init_fails_when_the_mapper_cannot_be_added() -> None:
    result, _server = _run_init_against(_keycloak(ui_mapper_add_status=400))

    assert result.returncode != 0
    assert "Failed to add the auth_time mapper" in result.stdout
    assert "Init Complete" not in result.stdout


# --- The workers' and the scheduler's clients (step 11) ---------------------


def _mapper_kinds(mappers: list[dict]) -> set[str]:
    kinds = {m["config"]["claim.name"] for m in mappers if "claim.name" in m["config"]}
    if any(m["config"].get("included.client.audience") == "hegemony-api" for m in mappers):
        kinds.add("audience")
    return kinds


def test_the_bundled_realm_ships_the_service_clients_without_secrets() -> None:
    realm = json.loads(REALM_EXPORT_PATH.read_text())
    clients = {c["clientId"]: c for c in realm["clients"]}
    for client_id in ("hegemony-worker", "hegemony-scheduler"):
        client = clients[client_id]
        assert "secret" not in client
        assert client["publicClient"] is False
        assert client["serviceAccountsEnabled"] is True
        assert client["standardFlowEnabled"] is False
        assert client["implicitFlowEnabled"] is False
        assert client["directAccessGrantsEnabled"] is False
        assert _mapper_kinds(client["protocolMappers"]) == {"sub", "client_id", "audience"}


@needs_curl
def test_keycloak_init_creates_the_service_clients_with_their_secrets() -> None:
    result, server = _run_init_against(
        _FakeKeycloak(200, {"type": "secret", "value": OPERATOR_SECRET}, 200, True)
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    writes = {body["clientId"]: (method, body) for method, body in server.client_writes}
    assert writes["hegemony-worker"][0] == "POST"
    assert writes["hegemony-worker"][1]["secret"] == WORKER_SECRET
    assert writes["hegemony-scheduler"][1]["secret"] == SCHEDULER_SECRET
    for _, body in writes.values():
        assert body["serviceAccountsEnabled"] is True
        assert body["standardFlowEnabled"] is False
        assert body["directAccessGrantsEnabled"] is False
        assert body["publicClient"] is False
    for client in server.service_clients.values():
        assert _mapper_kinds(client["mappers"]) == {"sub", "client_id", "audience"}
    assert WORKER_SECRET not in output
    assert SCHEDULER_SECRET not in output


@needs_curl
def test_keycloak_init_sets_the_secret_again_and_adds_only_missing_mappers() -> None:
    audience = {
        "name": "audience",
        "protocolMapper": "oidc-audience-mapper",
        "config": {"included.client.audience": "hegemony-api"},
    }
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            service_clients={"hegemony-worker": [audience], "hegemony-scheduler": []},
        )
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [m for m, b in server.client_writes if b["clientId"] == "hegemony-worker"] == ["PUT"]
    worker = server.service_clients["hegemony-worker"]
    assert [m["name"] for m in worker["mappers"]] == ["audience", "sub", "client_id"]


@needs_curl
def test_keycloak_init_fails_without_a_service_secret() -> None:
    result, server = _run_init_against(
        _FakeKeycloak(200, {"type": "secret", "value": OPERATOR_SECRET}, 200, True),
        HEGEMONY_SCHEDULER_CLIENT_SECRET="",
    )
    assert result.returncode != 0
    assert "HEGEMONY_SCHEDULER_CLIENT_SECRET is required" in result.stdout + result.stderr


def _audience_mapper(audience: str) -> dict:
    return {
        "id": "66666666-6666-6666-6666-666666666666",
        "name": "audience",
        "protocolMapper": "oidc-audience-mapper",
        "config": {"included.client.audience": audience},
    }


@needs_curl
def test_keycloak_init_updates_an_audience_mapper_when_the_audience_changes() -> None:
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            service_clients={"hegemony-worker": [_audience_mapper("hegemony-api")]},
        ),
        HEGEMONY_KEYCLOAK_AUDIENCE="hegemony.api",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    worker = server.service_clients["hegemony-worker"]
    audiences = [m for m in worker["mappers"] if m["name"] == "audience"]
    assert len(audiences) == 1
    assert audiences[0]["config"]["included.client.audience"] == "hegemony.api"
    assert server.mapper_updates == ["66666666-6666-6666-6666-666666666666"]


@needs_curl
def test_keycloak_init_matches_a_dotted_audience_literally() -> None:
    """hegemony.api must not count as the mapper hegemony-api already has."""
    result, server = _run_init_against(
        _FakeKeycloak(
            200,
            {"type": "secret", "value": OPERATOR_SECRET},
            200,
            True,
            service_clients={"hegemony-worker": [_audience_mapper("hegemony-api")]},
        ),
        HEGEMONY_KEYCLOAK_AUDIENCE="hegemony.api",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated the audience mapper" in result.stdout
