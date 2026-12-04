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
        fail_config: str | None = None,
        fail_part_rename: bool = False,
        api_lookup_status: int = 200,
        api_admin_role_status: int | None = 200,
        ui_mappers: list[dict] | None = None,
        ui_mappers_status: int = 200,
        ui_mapper_add_status: int = 201,
        service_clients: dict[str, list[dict]] | None = None,
        other_clients: dict[str, bool] | None = None,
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
        # Adding settings whose alias holds this text fails, as a run stopped
        # between adding a condition and configuring it would leave it.
        self.fail_config = fail_config
        # Renaming a part (a flow that is not top level) fails.
        self.fail_part_rename = fail_part_rename
        self.api_lookup_status = api_lookup_status
        # Reading the admin role of hegemony-api: 200 when the realm has it,
        # 404 when the client has no such role, None for no client at all.
        self.api_admin_role_status = api_admin_role_status
        # More clients an audience can name, by clientId: whether each has an
        # admin role.
        self.other_clients: dict[str, dict] = {
            client_id: {"uuid": f"6666666{i}-6666-6666-6666-666666666666", "admin": admin}
            for i, (client_id, admin) in enumerate((other_clients or {}).items())
        }
        # The roles the realm has, as a role condition names them.
        self.roles = {"admin"}
        if api_admin_role_status == 200:
            self.roles.add("hegemony-api.admin")
        self.roles |= {f"{c}.admin" for c, o in self.other_clients.items() if o["admin"]}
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
        # {"id", "requirement", "priority", and "providerId" (and
        # "authenticationConfig") or "flowId" plus "displayName"}. Keycloak runs
        # and lists a flow's steps by priority (see steps()). Settings by their id.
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

    @staticmethod
    def steps(flow: dict) -> list:
        """A flow's steps in the order Keycloak 26.1 runs them: by priority,
        steps of equal priority in the order they were stored."""
        return sorted(flow["executions"], key=lambda e: e["priority"])

    def next_priority(self, flow: dict) -> int:
        """The priority Keycloak gives a step added to a flow: one above its last."""
        steps = self.steps(flow)
        return steps[-1]["priority"] + 1 if steps else 0

    def add_flow(self, alias: str, *, top_level: bool) -> str:
        flow_id = self.new_id()
        self.flows[alias] = {
            "id": flow_id,
            "top_level": top_level,
            "description": "",
            "executions": [],
        }
        return flow_id

    def mfa_flow(self) -> dict:
        """The flow keycloak-init built, as nested (step, requirement, detail) tuples."""
        by_id = {flow["id"]: alias for alias, flow in self.flows.items()}

        def describe(alias: str) -> list:
            steps = []
            for execution in self.steps(self.flows[alias]):
                if "flowId" in execution:
                    sub = by_id[execution["flowId"]]
                    steps.append((sub, execution["requirement"], describe(sub)))
                else:
                    config = self.configs.get(execution.get("authenticationConfig"), {})
                    steps.append(
                        (execution["providerId"], execution["requirement"], config.get("config"))
                    )
            return steps

        return {"hegemony browser": describe("hegemony browser")}

    def install(self, flow: dict) -> None:
        """Put a flow, described as mfa_flow() describes one, in the realm."""

        def build(alias: str, steps: list, *, top_level: bool) -> None:
            self.add_flow(alias, top_level=top_level)
            for step, requirement, detail in steps:
                if isinstance(detail, list):
                    build(step, detail, top_level=False)
                    execution = {
                        "displayName": step,
                        "authenticationFlow": True,
                        "flowId": self.flows[step]["id"],
                    }
                else:
                    execution = {"providerId": step}
                    if detail is not None:
                        config_id = self.new_id()
                        if "flow_to_check" in detail:
                            name = f"{alias} unless {detail['flow_to_check']} asked"
                        else:
                            has = "lacks" if detail["negate"] == "true" else "has"
                            name = (
                                f"hegemony browser {has} {detail['condUserRole'].replace('.', ' ')}"
                            )
                        self.configs[config_id] = {"id": config_id, "alias": name, "config": detail}
                        execution["authenticationConfig"] = config_id
                flow = self.flows[alias]
                flow["executions"].append(
                    {
                        "id": self.new_id(),
                        "requirement": requirement,
                        "priority": self.next_priority(flow),
                        **execution,
                    }
                )

        [(alias, steps)] = flow.items()
        build(alias, steps, top_level=True)

    def flattened(self, alias: str, level: int = 0) -> list[dict]:
        """The steps of a flow as Keycloak lists them: its parts' steps follow each part."""
        by_id = {flow["id"]: a for a, flow in self.flows.items()}
        steps = []
        for index, execution in enumerate(self.steps(self.flows[alias])):
            if "flowId" in execution:
                sub = by_id[execution["flowId"]]
                execution = {
                    **execution,
                    "displayName": sub,
                    "description": self.flows[sub]["description"],
                }
            steps.append({**execution, "level": level, "index": index})
            if "flowId" in execution:
                steps += self.flattened(by_id[execution["flowId"]], level + 1)
        return steps

    def otp_prompts(self, roles: set[str], *, enrolled: bool) -> int:
        """How many times Keycloak 26.1 asks a user with these roles for a code
        (or, not enrolled, to set one up) in the bound browser flow's forms."""
        by_id = {flow["id"]: a for a, flow in self.flows.items()}
        succeeded: set[str] = set()

        def holds(execution: dict) -> bool:
            if "authenticationConfig" not in execution:
                # Keycloak finds a condition without settings false.
                return False
            config = self.configs[execution["authenticationConfig"]]["config"]
            if execution["providerId"] == "conditional-user-role":
                # ConditionalRoleAuthenticator: an unknown role is false, negated or not.
                if config["condUserRole"] not in self.roles:
                    return False
                return (config["negate"] == "true") != (config["condUserRole"] in roles)
            if execution["providerId"] == "conditional-sub-flow-executed":
                ran = config["flow_to_check"] in succeeded
                return ran if config["check_result"] == "executed" else not ran
            raise AssertionError(execution["providerId"])

        def run(alias: str) -> int:
            prompts = 0
            for execution in self.steps(self.flows[alias]):
                if execution["requirement"] == "DISABLED":
                    continue
                if "flowId" in execution:
                    sub = by_id[execution["flowId"]]
                    if execution["requirement"] == "CONDITIONAL":
                        conditions = [
                            e
                            for e in self.flows[sub]["executions"]
                            if e.get("providerId", "").startswith("conditional-")
                            and e["requirement"] != "DISABLED"
                        ]
                        if not conditions or not all(
                            enrolled
                            if e["providerId"] == "conditional-user-configured"
                            else holds(e)
                            for e in conditions
                        ):
                            continue
                    prompts += run(sub)
                    succeeded.add(sub)
                elif execution["providerId"] == "auth-otp-form":
                    prompts += 1
            return prompts

        return run(f"{self.browser_flow} forms")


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
            if server.fail_part_rename and not server.flows[alias]["top_level"]:
                self._reply(500, {"error": "refused"})
                return
            server.flows[body["alias"]] = server.flows.pop(alias)
            server.flows[body["alias"]]["description"] = body.get("description", "")
            self._reply(204)
        elif method == "DELETE" and parts[0] == "flows" and len(parts) == 2:
            server.deleted_flows.append(parts[1])
            for alias, flow in list(server.flows.items()):
                if flow["id"] == parts[1]:
                    del server.flows[alias]
            self._reply(204)
        elif parts[0] == "flows" and len(parts) >= 3 and parts[2] == "executions":
            if parts[1] not in server.flows:
                self._reply(404, {"error": "Flow not found"})
                return
            flow = server.flows[parts[1]]
            if method == "GET" and len(parts) == 3:
                self._reply(200, server.flattened(parts[1]))
            elif method == "PUT" and len(parts) == 3:
                [execution] = [e for e in flow["executions"] if e["id"] == body["id"]]
                execution["requirement"] = body["requirement"]
                # Keycloak 26.1 reads the priority as an int, so an omitted one
                # is 0, and stores it (AuthenticationManagementResource
                # .updateExecutions).
                execution["priority"] = body.get("priority", 0)
                self._reply(204)
            elif method == "POST" and parts[3:] == ["execution"]:
                if body["provider"] == server.fail_provider:
                    self._reply(400, {"error": "refused"})
                    return
                execution_id = server.new_id()
                flow["executions"].append(
                    {
                        "id": execution_id,
                        "requirement": "DISABLED",
                        "priority": server.next_priority(flow),
                        "providerId": body["provider"],
                    }
                )
                self._reply(201, location=f"{base}/executions/{execution_id}")
            elif method == "POST" and parts[3:] == ["flow"]:
                flow_id = server.add_flow(body["alias"], top_level=False)
                server.flows[body["alias"]]["description"] = body.get("description", "")
                flow["executions"].append(
                    {
                        "id": server.new_id(),
                        "requirement": "DISABLED",
                        "priority": server.next_priority(flow),
                        "displayName": body["alias"],
                        "authenticationFlow": True,
                        "flowId": flow_id,
                    }
                )
                self._reply(201, location=f"{base}/flows/{flow_id}")
            else:
                self._reply(404, {"error": "unexpected"})
        elif method == "POST" and parts[0] == "executions" and parts[2:] == ["config"]:
            if server.fail_config and server.fail_config in body["alias"]:
                self._reply(500, {"error": "refused"})
                return
            config_id = server.new_id()
            server.configs[config_id] = {"id": config_id, **body}
            [execution] = [
                e for f in server.flows.values() for e in f["executions"] if e["id"] == parts[1]
            ]
            execution["authenticationConfig"] = config_id
            self._reply(201, location=f"{base}/executions/{parts[1]}/config/{config_id}")
        elif parts[0] == "config" and len(parts) == 2 and method == "GET":
            self._reply(200, server.configs[parts[1]])
        elif parts[0] == "config" and len(parts) == 2 and method == "PUT":
            server.configs[parts[1]] = body
            self._reply(204)
        elif parts[0] == "executions" and len(parts) == 2 and method == "DELETE":
            for flow in list(server.flows.values()):
                for execution in list(flow["executions"]):
                    if execution["id"] == parts[1]:
                        flow["executions"].remove(execution)
                        if "flowId" in execution:
                            [sub] = [
                                a for a, f in server.flows.items() if f["id"] == execution["flowId"]
                            ]
                            del server.flows[sub]
            self._reply(204)
        elif parts[0] == "executions" and parts[2:] == ["raise-priority"] and method == "POST":
            # Keycloak swaps the step's priority with the one before it, so
            # two steps of equal priority stay where they are.
            for flow in server.flows.values():
                steps = server.steps(flow)
                for i, execution in enumerate(steps):
                    if execution["id"] == parts[1] and i > 0:
                        previous = steps[i - 1]
                        previous["priority"], execution["priority"] = (
                            execution["priority"],
                            previous["priority"],
                        )
                        break
            self._reply(204)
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
        other_by_uuid = {c["uuid"]: c for c in self.server.other_clients.values()}
        for client_id, client in self.server.other_clients.items():
            clients[client_id] = client["uuid"]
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
        elif (
            method == "GET"
            and client_part[0] in other_by_uuid
            and client_part[1:] == ["roles", "admin"]
        ):
            if other_by_uuid[client_part[0]]["admin"]:
                self._reply(200, {"name": "admin"})
            else:
                self._reply(404, {"error": "not found"})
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
ROLE_PART = f"{MFA_FLOW} admin one-time code"
API_PART = f"{MFA_FLOW} hegemony-api admin one-time code"
OTHERS_PART = f"{MFA_FLOW} optional one-time code"


def _not_asked_by(part: str) -> tuple:
    """A condition that holds when the earlier part did not ask for the code."""
    return (
        "conditional-sub-flow-executed",
        "REQUIRED",
        {"flow_to_check": part, "check_result": "not-executed"},
    )


def _expected_mfa_flow(*, api_admin_role: bool) -> dict:
    """Keycloak's built-in browser flow, with the one-time code always asked of
    the admin role, then of hegemony-api's admin role where the realm has it,
    and of everyone else only once they set one up. A part skips the users an
    earlier part asked by whether that part ran, not by a negated role
    condition, which Keycloak finds false for everyone once its role is gone."""
    api_admin = [
        (
            API_PART,
            "CONDITIONAL",
            [
                ("conditional-user-role", "REQUIRED", API_ADMIN_ROLE),
                _not_asked_by(ROLE_PART),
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
                        ROLE_PART,
                        "CONDITIONAL",
                        [
                            ("conditional-user-role", "REQUIRED", ADMIN_ROLE),
                            ("auth-otp-form", "REQUIRED", None),
                        ],
                    ),
                    *(api_admin if api_admin_role else []),
                    (
                        OTHERS_PART,
                        "CONDITIONAL",
                        [
                            ("conditional-user-configured", "REQUIRED", None),
                            _not_asked_by(ROLE_PART),
                            *([_not_asked_by(API_PART)] if api_admin_role else []),
                            ("auth-otp-form", "REQUIRED", None),
                        ],
                    ),
                ],
            ),
        ]
    }


def _in_any_order(flow: dict) -> dict:
    """The flow with the steps of each conditional part sorted: Keycloak checks
    a part's conditions all together, wherever they stand."""

    def steps(items: list, conditional: bool) -> list:
        out = [
            (step, req, steps(detail, req == "CONDITIONAL") if isinstance(detail, list) else detail)
            for step, req, detail in items
        ]
        return sorted(out, key=str) if conditional else out

    return {alias: steps(items, False) for alias, items in flow.items()}


def _legacy_mfa_flow(*, api_admin_role: bool) -> dict:
    """The flow earlier versions built: later parts skipped the users an earlier
    part asked by negated role conditions."""
    api_admin = [
        (
            API_PART,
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
                        ROLE_PART,
                        "CONDITIONAL",
                        [
                            ("conditional-user-role", "REQUIRED", ADMIN_ROLE),
                            ("auth-otp-form", "REQUIRED", None),
                        ],
                    ),
                    *(api_admin if api_admin_role else []),
                    (
                        OTHERS_PART,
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
    server.install(_expected_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == []
    assert "already required; unchanged" in result.stdout


@needs_curl
def test_keycloak_init_binds_the_flow_again_without_building_a_second() -> None:
    """After HEGEMONY_ADMIN_MFA_REQUIRED=false, then true again."""
    server = _keycloak()
    server.install(_expected_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert _browser_flow_updates(server) == [MFA_FLOW]


# Who gives a code how many times: (roles, set one up, prompts). Every user
# with an admin role gives it, and nobody gives it twice.
_USERS = [
    ({"admin"}, True, 1),
    ({"admin"}, False, 1),
    ({"hegemony-api.admin"}, True, 1),
    ({"hegemony-api.admin"}, False, 1),
    ({"admin", "hegemony-api.admin"}, True, 1),
    (set(), True, 1),
    (set(), False, 0),
]


@needs_curl
def test_keycloak_init_asks_each_user_for_the_code_once() -> None:
    result, server = _run_init_against(_keycloak())

    assert result.returncode == 0, result.stdout + result.stderr
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)


@needs_curl
def test_the_code_stays_asked_of_users_who_set_one_up_once_the_client_role_is_deleted() -> None:
    """Keycloak finds a condition on a deleted role false, even negated."""
    result, server = _run_init_against(_keycloak())
    assert result.returncode == 0, result.stdout + result.stderr

    server.roles.discard("hegemony-api.admin")

    assert server.otp_prompts(set(), enrolled=True) == 1
    assert server.otp_prompts({"admin"}, enrolled=True) == 1
    assert server.otp_prompts(set(), enrolled=False) == 0


@needs_curl
@pytest.mark.parametrize("browser_flow", [MFA_FLOW, "browser"], ids=["bound", "turned-on-again"])
def test_keycloak_init_moves_the_client_role_condition_to_a_new_audience(
    browser_flow: str,
) -> None:
    """HEGEMONY_KEYCLOAK_AUDIENCE changed after an earlier version built the flow."""
    server = _keycloak(browser_flow=browser_flow, other_clients={"other-api": True})
    server.install(_legacy_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server, HEGEMONY_KEYCLOAK_AUDIENCE="other-api")

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.browser_flow == MFA_FLOW
    flow = server.mfa_flow()[MFA_FLOW][2][2]
    assert [step[0] for step in flow] == [
        "auth-username-password-form",
        ROLE_PART,
        API_PART,  # named for the audience it was built for
        OTHERS_PART,
    ]
    assert sorted(flow[2][2], key=str) == sorted(
        [
            (
                "conditional-user-role",
                "REQUIRED",
                {"condUserRole": "other-api.admin", "negate": "false"},
            ),
            _not_asked_by(ROLE_PART),
            ("auth-otp-form", "REQUIRED", None),
        ],
        key=str,
    )
    assert sorted(flow[3][2], key=str) == sorted(
        [
            ("conditional-user-configured", "REQUIRED", None),
            _not_asked_by(ROLE_PART),
            _not_asked_by(API_PART),
            ("auth-otp-form", "REQUIRED", None),
        ],
        key=str,
    )
    if browser_flow != MFA_FLOW:
        # Brought in line before it is bound, the last change to the realm.
        calls = server.calls
        writes = [i for i, (m, p) in enumerate(calls) if "/authentication/" in p and m != "GET"]
        binds = [i for i, (m, p) in enumerate(calls) if m == "PUT" and p.endswith("/hegemony")]
        assert writes and max(writes) < binds[-1]
        assert _browser_flow_updates(server) == [MFA_FLOW]
    server.roles.discard("hegemony-api.admin")
    for roles, enrolled, prompts in _USERS:
        roles = {"other-api.admin" if r == "hegemony-api.admin" else r for r in roles}
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)
    expected = "required for the 'admin' role and the 'other-api.admin' client role"
    assert expected in result.stdout


@needs_curl
def test_keycloak_init_adds_the_client_role_part_a_flow_was_built_without() -> None:
    """The flow was built when the audience had no admin role; now it has one."""
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(_legacy_mfa_flow(api_admin_role=False))

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _in_any_order(server.mfa_flow()) == _in_any_order(
        _expected_mfa_flow(api_admin_role=True)
    )
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)
    assert "client role (updated)" in result.stdout


@needs_curl
def test_keycloak_init_leaves_a_flow_without_its_parts_unchecked() -> None:
    server = _keycloak(browser_flow=MFA_FLOW)
    server.add_flow(MFA_FLOW, top_level=True)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert "its conditions were not checked" in result.stdout


def _restart(server: _FakeKeycloak) -> _FakeKeycloak:
    """A fresh stand-in Keycloak with the realm state of one a run used, and no
    failures: the next run of keycloak-init."""
    again = _keycloak(browser_flow=server.browser_flow)
    again.flows, again.configs, again.roles = server.flows, server.configs, server.roles
    again._ids = server._ids
    return again


def _unconfigured_conditions(server: _FakeKeycloak) -> list[str]:
    """Enabled conditions without settings, which Keycloak finds false."""
    return [
        alias
        for alias, flow in server.flows.items()
        for e in flow["executions"]
        if e.get("providerId") in ("conditional-user-role", "conditional-sub-flow-executed")
        and "authenticationConfig" not in e
        and e["requirement"] != "DISABLED"
    ]


def _assert_nobody_asked_twice(server: _FakeKeycloak) -> None:
    """Nobody gives the code twice, and everyone who set one up gives it."""
    for roles, enrolled, _ in _USERS:
        prompts = server.otp_prompts(roles, enrolled=enrolled)
        assert prompts <= 1, (roles, enrolled)
        if enrolled:
            assert prompts == 1, (roles, enrolled)


@needs_curl
def test_a_condition_that_cannot_be_configured_never_turns_its_part_off() -> None:
    """Keycloak finds a condition without settings false, so a required one
    would skip the optional part for everyone who set up a code."""
    server = _keycloak(browser_flow=MFA_FLOW, fail_config=f"{OTHERS_PART} unless")
    server.install(_legacy_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server)

    assert result.returncode != 0
    assert _unconfigured_conditions(server) == []
    _assert_nobody_asked_twice(server)

    result, server = _run_init_against(_restart(server))

    assert result.returncode == 0, result.stdout + result.stderr
    assert _in_any_order(server.mfa_flow()) == _in_any_order(
        _expected_mfa_flow(api_admin_role=True)
    )
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)


@needs_curl
def test_keycloak_init_repairs_the_conditions_a_stopped_run_left() -> None:
    """A condition added but never configured, and one configured but never
    made required."""
    legacy = _legacy_mfa_flow(api_admin_role=True)
    forms = legacy[MFA_FLOW][2][2]
    forms[3] = (
        OTHERS_PART,
        "CONDITIONAL",
        [
            *forms[3][2][:-1],
            ("conditional-sub-flow-executed", "DISABLED", _not_asked_by(ROLE_PART)[2]),
            ("conditional-sub-flow-executed", "REQUIRED", None),
            ("auth-otp-form", "REQUIRED", None),
        ],
    )
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(legacy)
    assert server.otp_prompts(set(), enrolled=True) == 0

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _in_any_order(server.mfa_flow()) == _in_any_order(
        _expected_mfa_flow(api_admin_role=True)
    )
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)


@needs_curl
@pytest.mark.parametrize(
    "failure",
    [{"fail_part_rename": True}, {"fail_config": f"{OTHERS_PART} unless {API_PART}"}],
    ids=["rename", "optional-part-condition"],
)
def test_a_client_role_part_stays_off_until_the_optional_part_skips_its_users(
    failure: dict,
) -> None:
    """Turned on first, it would ask its users, and the optional part again."""
    server = _keycloak(browser_flow=MFA_FLOW, **failure)
    server.install(_legacy_mfa_flow(api_admin_role=False))

    result, server = _run_init_against(server)

    assert result.returncode != 0
    _assert_nobody_asked_twice(server)

    # The next run finishes what this one began.
    result, server = _run_init_against(_restart(server))

    assert result.returncode == 0, result.stdout + result.stderr
    assert _in_any_order(server.mfa_flow()) == _in_any_order(
        _expected_mfa_flow(api_admin_role=True)
    )
    assert server.flows[API_PART]["description"] == (
        "A one-time code, always, from users with the admin role of hegemony-api"
    )
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)
    assert "client role (updated)" in result.stdout


def _rerun(server: _FakeKeycloak, **kwargs) -> _FakeKeycloak:
    """Like _restart, with a stand-in built from kwargs (another audience's client)."""
    again = _keycloak(browser_flow=server.browser_flow, **kwargs)
    again.flows, again.configs, again._ids = server.flows, server.configs, server._ids
    again.roles |= server.roles
    return again


def _api_part_step(server: _FakeKeycloak) -> dict:
    [step] = [
        e
        for e in server.flows[f"{MFA_FLOW} forms"]["executions"]
        if e.get("flowId") == server.flows[API_PART]["id"]
    ]
    return step


@needs_curl
def test_every_step_keeps_its_own_priority() -> None:
    """Keycloak 26.1 stores the priority of a requirement update, an omitted one
    as 0; steps of one priority then run in whatever order the database
    returns them."""
    result, server = _run_init_against(_keycloak())

    assert result.returncode == 0, result.stdout + result.stderr
    for alias, flow in server.flows.items():
        priorities = [e["priority"] for e in flow["executions"]]
        assert len(set(priorities)) == len(priorities), (alias, priorities)


@needs_curl
def test_a_part_staged_for_one_audience_is_turned_on_for_the_next() -> None:
    """A run stopped after staging the part for hegemony-api; the next runs for
    another audience. The part is known as staged by its description's end, not
    by the audience it names."""
    server = _keycloak(browser_flow=MFA_FLOW, fail_config=f"{OTHERS_PART} unless {API_PART}")
    server.install(_legacy_mfa_flow(api_admin_role=False))
    result, server = _run_init_against(server)
    assert result.returncode != 0
    assert _api_part_step(server)["requirement"] == "DISABLED"

    result, server = _run_init_against(
        _rerun(server, other_clients={"other-api": True}), HEGEMONY_KEYCLOAK_AUDIENCE="other-api"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert _api_part_step(server)["requirement"] == "CONDITIONAL"
    server.roles.discard("hegemony-api.admin")
    for roles, enrolled, prompts in _USERS:
        roles = {"other-api.admin" if r == "hegemony-api.admin" else r for r in roles}
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)
    assert "the 'other-api.admin' client role (updated)" in result.stdout


@needs_curl
def test_an_operator_disabled_client_part_stays_off() -> None:
    """And the run does not report the code required for the client role,
    which the disabled part no longer asks."""
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(_legacy_mfa_flow(api_admin_role=True))
    _api_part_step(server)["requirement"] = "DISABLED"

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _api_part_step(server)["requirement"] == "DISABLED"
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=False) == 0
    assert (
        "admin one-time code: required for the 'admin' role; not for the "
        f"'hegemony-api.admin' client role, as '{API_PART}' is disabled"
    ) in result.stdout


@needs_curl
def test_the_optional_part_skips_by_execution_before_the_client_role_moves() -> None:
    """A run stopped between the two updates on a bound legacy flow still asks
    the old role's holders, who the optional part skips by their role."""
    server = _keycloak(
        browser_flow=MFA_FLOW,
        other_clients={"other-api": True},
        fail_config=f"{OTHERS_PART} unless {API_PART}",
    )
    server.install(_legacy_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server, HEGEMONY_KEYCLOAK_AUDIENCE="other-api")

    assert result.returncode != 0
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=True) == 1
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=False) == 1


@needs_curl
def test_the_client_part_is_off_while_the_audience_has_no_admin_role() -> None:
    """The old audience's admins would otherwise still be asked, while the run
    reports the code required for the realm role alone; once the audience has
    the role, the part is on again."""
    server = _keycloak(browser_flow=MFA_FLOW, other_clients={"plain-api": False})
    server.install(_expected_mfa_flow(api_admin_role=True))

    result, server = _run_init_against(server, HEGEMONY_KEYCLOAK_AUDIENCE="plain-api")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _api_part_step(server)["requirement"] == "DISABLED"
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=False) == 0
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=True) == 1
    assert server.otp_prompts({"admin"}, enrolled=False) == 1
    assert "admin one-time code: required for the 'admin' role (updated)" in result.stdout

    result, server = _run_init_against(_restart(server))

    assert result.returncode == 0, result.stdout + result.stderr
    assert server.mfa_flow() == _expected_mfa_flow(api_admin_role=True)
    for roles, enrolled, prompts in _USERS:
        assert server.otp_prompts(roles, enrolled=enrolled) == prompts, (roles, enrolled)


def _with_client_part_first(flow: dict) -> dict:
    """The flow with the client-role part moved ahead of the realm-role part."""
    forms = flow[MFA_FLOW][2][2]
    names = [step[0] for step in forms]
    api = forms.pop(names.index(API_PART))
    forms.insert(names.index(ROLE_PART), api)
    return flow


@needs_curl
def test_a_client_part_ahead_of_the_realm_role_part_is_reported() -> None:
    """Users with both roles would give the code twice."""
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(_with_client_part_first(_expected_mfa_flow(api_admin_role=True)))
    assert server.otp_prompts({"admin", "hegemony-api.admin"}, enrolled=True) == 2

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "users with both roles may be asked for the code twice" in result.stdout
    assert "its parts are out of order" in result.stdout


@needs_curl
def test_a_client_part_is_never_staged_ahead_of_the_realm_role_part() -> None:
    """With the optional part ahead of the realm-role part, no place fits: the
    flow is left as the operator ordered it and reported, run after run,
    rather than changed and then failed, which would keep the stack down."""
    legacy = _legacy_mfa_flow(api_admin_role=False)
    forms = legacy[MFA_FLOW][2][2]
    forms[1], forms[2] = forms[2], forms[1]
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(legacy)
    before = server.mfa_flow()

    for _ in range(2):
        result, server = _run_init_against(server)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _flow_writes(server) == []
        assert server.mfa_flow() == before
        assert "needs an operator" in result.stdout
        assert (
            "admin one-time code: required for the 'admin' role; not for the "
            "'hegemony-api.admin' client role"
        ) in result.stdout
        server = _restart(server)


@needs_curl
def test_keycloak_init_adds_no_second_client_role_part_beside_a_renamed_one() -> None:
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(_legacy_mfa_flow(api_admin_role=True))
    server.flows["corporate admin code"] = server.flows.pop(API_PART)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert "its conditions were not checked" in result.stdout


@needs_curl
def test_a_renamed_client_part_keeps_its_users_skipped_without_the_audience_role() -> None:
    """The renamed part still asks the old role's holders; taking them out of
    the optional part's exclusions would ask them twice."""
    server = _keycloak(browser_flow=MFA_FLOW, other_clients={"plain-api": False})
    server.install(_legacy_mfa_flow(api_admin_role=True))
    server.flows["corporate admin code"] = server.flows.pop(API_PART)
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=True) == 1

    result, server = _run_init_against(server, HEGEMONY_KEYCLOAK_AUDIENCE="plain-api")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert server.otp_prompts({"hegemony-api.admin"}, enrolled=True) == 1
    assert "its conditions were not checked" in result.stdout


@needs_curl
def test_keycloak_init_leaves_the_steps_of_an_operators_nested_flow_alone() -> None:
    """Keycloak lists a part's nested flows' steps with its own; a condition an
    operator is still setting up there is theirs, not one a stopped run left."""
    flow = _expected_mfa_flow(api_admin_role=True)
    forms = flow[MFA_FLOW][2][2]
    name, requirement, steps = forms[3]
    assert name == OTHERS_PART
    nested = ("operator checks", "DISABLED", [("conditional-user-role", "DISABLED", None)])
    forms[3] = (name, requirement, [*steps[:-1], nested, steps[-1]])
    server = _keycloak(browser_flow=MFA_FLOW)
    server.install(flow)

    result, server = _run_init_against(server)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _flow_writes(server) == []
    assert server.mfa_flow() == flow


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


@needs_curl
def test_keycloak_init_refuses_one_client_for_the_workers_and_the_scheduler() -> None:
    """Before step 1: refused later, the realm would be left half changed, its
    browser flow among the changes."""
    result, server = _run_init_against(
        _keycloak(),
        HEGEMONY_WORKER_CLIENT_ID="hegemony-service",
        HEGEMONY_SCHEDULER_CLIENT_ID="hegemony-service",
    )

    assert result.returncode != 0
    assert "HEGEMONY_WORKER_CLIENT_ID and HEGEMONY_SCHEDULER_CLIENT_ID" in result.stdout
    assert "Init Complete" not in result.stdout
    assert server.calls == []
    assert server.browser_flow == "browser"
