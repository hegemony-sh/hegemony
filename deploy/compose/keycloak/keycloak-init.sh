#!/bin/sh

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Keycloak init script for Hegemony
# Configures the hegemony-ui OIDC client redirect URIs from environment
# variables so the realm-export.json stays environment-agnostic, and gives the
# hegemony-automation client a generated secret when it has none or still
# carries the placeholder older realm exports shipped, gives a realm without
# a password policy the default one, and requires a one-time code from users
# with the admin role, of the realm or of the API's client. Creates the
# workers' and the scheduler's own clients and sets their secrets.
#
# This script is idempotent — safe to run multiple times.
#
# Required env vars:
#   KEYCLOAK_URL          - Internal Keycloak base URL (e.g., http://keycloak:8081)
#   KEYCLOAK_ADMIN        - Admin username
#   KEYCLOAK_ADMIN_PASSWORD - Admin password
#   KC_REALM_NAME         - Keycloak realm name (optional, default: hegemony)
#   HEGEMONY_UI_PUBLIC_URL - Public base URL of the UI (e.g., http://localhost:80)
#   HEGEMONY_ADMIN_MFA_REQUIRED - false stops requiring a one-time code from
#                           users with the admin role (optional, default: true)
#   HEGEMONY_KEYCLOAK_AUDIENCE - The API's client, whose admin role also gets
#                           the one-time code (optional, default: hegemony-api)
#   HEGEMONY_WORKER_CLIENT_SECRET, HEGEMONY_SCHEDULER_CLIENT_SECRET - The secrets
#                           the workers and the scheduler log in with; set on
#                           their clients every run (required)
#   HEGEMONY_WORKER_CLIENT_ID, HEGEMONY_SCHEDULER_CLIENT_ID - Those clients, which
#                           must differ
#                           (optional, default: hegemony-worker, hegemony-scheduler)

set -e

KEYCLOAK_URL="${KEYCLOAK_URL:-http://keycloak:8081}"
REALM="${KC_REALM_NAME:-hegemony}"
CLIENT_ID="hegemony-ui"
ACCOUNT_CONSOLE_CLIENT_ID="account-console"
LOGIN_THEME_NAME="hegemony"
DEFAULT_REALM_ROLE_NAME="default-roles-${REALM}"
IMPORTED_INTERACTIVE_USERS="${KEYCLOAK_IMPORTED_USERS:-}"
AUTOMATION_CLIENT_ID="hegemony-automation"
# The literal secret realm exports shipped for hegemony-automation before it was
# removed. Anyone can read it from the repository, so it is never kept.
LEGACY_AUTOMATION_SECRET="REPLACE_IN_PRODUCTION"
# The password policy realm-export.json sets. A realm import never touches an
# existing realm, so the realm a deployment created before the policy existed
# gets it from step 8 instead.
DEFAULT_PASSWORD_POLICY="length(12) and maxLength(128) and notUsername and notEmail and passwordHistory(5)"
# The browser flow step 9 builds: Keycloak's built-in one, plus a one-time code
# that users with MFA_ROLE must always give. A realm import only reaches a new
# realm, so new and existing realms both get the flow here, from one
# definition, rather than one from realm-export.json and one from this script.
BUILTIN_BROWSER_FLOW="browser"
MFA_FLOW_ALIAS="hegemony browser"
# The flow is built under this name and renamed to MFA_FLOW_ALIAS once whole,
# so a run killed part-way leaves no MFA_FLOW_ALIAS for the next run to bind.
MFA_FLOW_BUILDING="${MFA_FLOW_ALIAS} incomplete"
MFA_ROLE="admin"
# The API also takes the MFA_ROLE role of its own client, the audience it
# checks tokens for, for a platform administrator, so where the realm has that
# client role, it needs the one-time code too.
MFA_CLIENT_ID="${HEGEMONY_KEYCLOAK_AUDIENCE:-hegemony-api}"
# The parts of MFA_FLOW_ALIAS (see build_mfa_flow).
FORMS_FLOW="${MFA_FLOW_ALIAS} forms"
ROLE_FLOW="${MFA_FLOW_ALIAS} ${MFA_ROLE} one-time code"
CLIENT_ROLE_FLOW="${MFA_FLOW_ALIAS} ${MFA_CLIENT_ID} ${MFA_ROLE} one-time code"
CLIENT_ROLE_FLOW_DESCRIPTION="A one-time code, always, from users with the ${MFA_ROLE} role of ${MFA_CLIENT_ID}"
# A client part this script keeps off ends its description with this: one
# being added to a flow built without it, or one turned off while the audience
# has no MFA_ROLE role. The audience may change between runs, so a part is
# known for one by this end alone. A part an operator turned off lacks it and
# stays off.
CLIENT_ROLE_FLOW_OFF_MARK="not used yet"
CLIENT_ROLE_FLOW_STAGED="${CLIENT_ROLE_FLOW_DESCRIPTION}; being added, ${CLIENT_ROLE_FLOW_OFF_MARK}"
CLIENT_ROLE_FLOW_OFF="${CLIENT_ROLE_FLOW_DESCRIPTION}; off while ${MFA_CLIENT_ID} has no ${MFA_ROLE} role, ${CLIENT_ROLE_FLOW_OFF_MARK}"
OTHERS_FLOW="${MFA_FLOW_ALIAS} optional one-time code"
MFA_FLOW_DESCRIPTION="Browser login with a one-time code required for the ${MFA_ROLE} role"

# Validate required env vars
if [ -z "${KEYCLOAK_ADMIN:-}" ]; then
  echo "ERROR: KEYCLOAK_ADMIN is required"
  exit 1
fi
if [ -z "${KEYCLOAK_ADMIN_PASSWORD:-}" ]; then
  echo "ERROR: KEYCLOAK_ADMIN_PASSWORD is required"
  exit 1
fi
if [ -z "${HEGEMONY_UI_PUBLIC_URL:-}" ]; then
  echo "ERROR: HEGEMONY_UI_PUBLIC_URL is required"
  exit 1
fi

# Strip trailing slash if present
HEGEMONY_UI_PUBLIC_URL="${HEGEMONY_UI_PUBLIC_URL%/}"

# Anything but false keeps the one-time code required: a typo must not turn it off.
case "${HEGEMONY_ADMIN_MFA_REQUIRED:-true}" in
  true) ADMIN_MFA_REQUIRED=true ;;
  false) ADMIN_MFA_REQUIRED=false ;;
  *)
    echo "WARNING: HEGEMONY_ADMIN_MFA_REQUIRED is neither true nor false; a one-time code stays required for the ${MFA_ROLE} role"
    ADMIN_MFA_REQUIRED=true
    ;;
esac

# Response bodies go in a private directory, removed on exit. Fixed names in a
# shared /tmp can belong to another user, and one response holds a secret.
WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

kc_curl() {
  curl -sS --connect-timeout 5 --max-time 30 --retry 5 --retry-delay 2 --retry-connrefused "$@"
}

get_client_uuid() {
  CLIENTS_RESPONSE=$(kc_curl -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients?clientId=$1")

  echo "$CLIENTS_RESPONSE" | grep -o '"id":"[0-9a-f-]*"' | head -1 | cut -d'"' -f4
}

get_client_scope_uuid() {
  CLIENT_SCOPES_RESPONSE=$(kc_curl -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/client-scopes")

  echo "$CLIENT_SCOPES_RESPONSE" | grep -o "\"id\":\"[0-9a-f-]*\",\"name\":\"$1\"" | head -1 | cut -d'"' -f4
}

get_user_uuid() {
  USERS_RESPONSE=$(kc_curl -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/users?username=$1&exact=true")

  echo "$USERS_RESPONSE" | grep -o '"id":"[0-9a-f-]*"' | head -1 | cut -d'"' -f4
}

assign_default_client_scope() {
  TARGET_CLIENT_UUID="$1"
  SCOPE_NAME="$2"
  SCOPE_UUID=$(get_client_scope_uuid "$SCOPE_NAME")

  if [ -z "$SCOPE_UUID" ]; then
    echo "ERROR: Client scope '${SCOPE_NAME}' not found in realm '${REALM}'"
    exit 1
  fi

  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-scope-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${TARGET_CLIENT_UUID}/default-client-scopes/${SCOPE_UUID}")

  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    echo "  default scope '${SCOPE_NAME}' assigned (HTTP ${HTTP_CODE})"
  else
    echo "ERROR: Failed to assign default scope '${SCOPE_NAME}' (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-scope-response.txt"
    exit 1
  fi
}

assign_default_realm_role_to_user() {
  USERNAME="$1"
  USER_UUID=$(get_user_uuid "$USERNAME")

  if [ -z "$USER_UUID" ]; then
    echo "  user '${USERNAME}' not found; skipping"
    return
  fi

  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-user-role-response.txt" -w "%{http_code}" \
    -X POST \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/users/${USER_UUID}/role-mappings/realm" \
    -d "[${DEFAULT_REALM_ROLE_JSON}]")

  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    echo "  user '${USERNAME}' has realm role '${DEFAULT_REALM_ROLE_NAME}' (HTTP ${HTTP_CODE})"
  else
    echo "ERROR: Failed to assign realm role '${DEFAULT_REALM_ROLE_NAME}' to user '${USERNAME}' (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-user-role-response.txt"
    exit 1
  fi
}

configure_realm_branding() {
  THEME_JSON=$(json_escape "${LOGIN_THEME_NAME}")
  BRANDING_PAYLOAD=$(cat <<EOF
{
  "displayName": "Hegemony",
  "displayNameHtml": "<strong>Hegemony</strong>",
  "loginTheme": "${THEME_JSON}"
}
EOF
)

  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-realm-branding-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}" \
    -d "$BRANDING_PAYLOAD")

  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    echo "Realm branding updated successfully (HTTP ${HTTP_CODE})"
  else
    echo "ERROR: Failed to update realm branding (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-realm-branding-response.txt"
    exit 1
  fi
}

append_ui_origin() {
  if [ -z "$1" ]; then
    return
  fi
  case " ${UI_ORIGINS} " in
    *" $1 "*) ;;
    *) UI_ORIGINS="${UI_ORIGINS} $1" ;;
  esac
}

UI_ORIGINS="${HEGEMONY_UI_PUBLIC_URL}"
case "${HEGEMONY_UI_PUBLIC_URL}" in
  http://localhost*) append_ui_origin "http://127.0.0.1${HEGEMONY_UI_PUBLIC_URL#http://localhost}" ;;
  https://localhost*) append_ui_origin "https://127.0.0.1${HEGEMONY_UI_PUBLIC_URL#https://localhost}" ;;
  http://127.0.0.1*) append_ui_origin "http://localhost${HEGEMONY_UI_PUBLIC_URL#http://127.0.0.1}" ;;
  https://127.0.0.1*) append_ui_origin "https://localhost${HEGEMONY_UI_PUBLIC_URL#https://127.0.0.1}" ;;
esac

REDIRECT_URIS_JSON=""
WEB_ORIGINS_JSON=""
for ORIGIN in ${UI_ORIGINS}; do
  ORIGIN_JSON=$(json_escape "${ORIGIN}")
  if [ -n "$REDIRECT_URIS_JSON" ]; then
    REDIRECT_URIS_JSON="${REDIRECT_URIS_JSON},"
    WEB_ORIGINS_JSON="${WEB_ORIGINS_JSON},"
  fi
  REDIRECT_URIS_JSON="${REDIRECT_URIS_JSON}\"${ORIGIN_JSON}/*\""
  WEB_ORIGINS_JSON="${WEB_ORIGINS_JSON}\"${ORIGIN_JSON}\""
done

echo "=== Keycloak Init ==="
echo "Keycloak URL:  ${KEYCLOAK_URL}"
echo "UI Public URL: ${HEGEMONY_UI_PUBLIC_URL}"
echo "UI Origins:    ${UI_ORIGINS}"
echo "Realm:         ${REALM}"
echo "Client:        ${CLIENT_ID}"

# One client for both would take whichever secret is set last, and the other
# service could no longer log in. Checked before step 1, so a configuration
# step 11 would refuse never leaves the realm half changed.
if [ "${HEGEMONY_WORKER_CLIENT_ID:-hegemony-worker}" = "${HEGEMONY_SCHEDULER_CLIENT_ID:-hegemony-scheduler}" ]; then
  echo "ERROR: HEGEMONY_WORKER_CLIENT_ID and HEGEMONY_SCHEDULER_CLIENT_ID are both '${HEGEMONY_WORKER_CLIENT_ID:-hegemony-worker}'; the workers and the scheduler need clients of their own"
  exit 1
fi

# ---------- 1. Get admin access token ----------
echo ""
echo "Acquiring admin token..."
TOKEN_RESPONSE=$(kc_curl -X POST \
  "${KEYCLOAK_URL}/realms/master/protocol/openid-connect/token" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "client_id=admin-cli" \
  -d "username=${KEYCLOAK_ADMIN}" \
  -d "password=${KEYCLOAK_ADMIN_PASSWORD}" \
  -d "grant_type=password")

ACCESS_TOKEN=$(echo "$TOKEN_RESPONSE" | grep -o '"access_token":"[^"]*"' | head -1 | cut -d'"' -f4)

if [ -z "$ACCESS_TOKEN" ]; then
  echo "ERROR: Failed to acquire admin token (check KEYCLOAK_ADMIN / KEYCLOAK_ADMIN_PASSWORD and Keycloak readiness)"
  exit 1
fi
echo "Admin token acquired"

# ---------- 2. Configure realm branding ----------
echo "Configuring realm branding..."
configure_realm_branding

# ---------- 3. Look up client internal UUID ----------
echo "Looking up client '${CLIENT_ID}'..."
CLIENT_UUID=$(get_client_uuid "${CLIENT_ID}")

if [ -z "$CLIENT_UUID" ]; then
  echo "ERROR: Client '${CLIENT_ID}' not found in realm '${REALM}'"
  echo "Hint: check that the realm import completed and the client exists."
  exit 1
fi
echo "Client UUID: ${CLIENT_UUID}"

echo "Looking up client '${ACCOUNT_CONSOLE_CLIENT_ID}'..."
ACCOUNT_CONSOLE_CLIENT_UUID=$(get_client_uuid "${ACCOUNT_CONSOLE_CLIENT_ID}")

if [ -z "$ACCOUNT_CONSOLE_CLIENT_UUID" ]; then
  echo "ERROR: Client '${ACCOUNT_CONSOLE_CLIENT_ID}' not found in realm '${REALM}'"
  echo "Hint: check that the realm import completed and Keycloak built-in clients exist."
  exit 1
fi
echo "Account Console Client UUID: ${ACCOUNT_CONSOLE_CLIENT_UUID}"

# ---------- 4. Update client redirect URIs and web origins ----------
echo "Updating redirect URIs and web origins..."

# Build the JSON payload
PAYLOAD=$(cat <<EOF
{
  "rootUrl": "${HEGEMONY_UI_PUBLIC_URL}",
  "redirectUris": [${REDIRECT_URIS_JSON}],
  "webOrigins": [${WEB_ORIGINS_JSON}],
  "attributes": {
    "pkce.code.challenge.method": "S256",
    "post.logout.redirect.uris": "+"
  }
}
EOF
)

HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-init-response.txt" -w "%{http_code}" \
  -X PUT \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${CLIENT_UUID}" \
  -d "$PAYLOAD")

if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
  echo "Client '${CLIENT_ID}' updated successfully (HTTP ${HTTP_CODE})"
else
  echo "ERROR: Failed to update client (HTTP ${HTTP_CODE})"
  cat "${WORK_DIR}/kc-init-response.txt"
  exit 1
fi

# ---------- 5. Repair built-in Account Console scopes ----------
# Keycloak creates the account-console client automatically, but importing a
# minimal realm representation can leave it without default scopes. Without the
# roles/profile scopes, the Account Console briefly renders as "Anonymous" and
# then its account REST calls fail with HTTP 401.
echo "Configuring Account Console default client scopes..."
for SCOPE_NAME in profile email roles web-origins; do
  assign_default_client_scope "$ACCOUNT_CONSOLE_CLIENT_UUID" "$SCOPE_NAME"
done

# ---------- 6. Repair imported users' default role mappings ----------
# Realm imports do not automatically add the default realm role to users that
# declare explicit role mappings. Without default-roles-${REALM}, imported users
# can log in to Hegemony but Account Console tokens lack account:manage-account
# and account:view-profile, causing the same Anonymous -> HTTP 401 failure.
echo "Configuring imported users' default realm role..."
DEFAULT_REALM_ROLE_JSON=$(kc_curl -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}/roles/${DEFAULT_REALM_ROLE_NAME}")

if ! echo "$DEFAULT_REALM_ROLE_JSON" | grep -q "\"name\":\"${DEFAULT_REALM_ROLE_NAME}\""; then
  echo "ERROR: Realm role '${DEFAULT_REALM_ROLE_NAME}' not found in realm '${REALM}'"
  exit 1
fi

for USERNAME in ${IMPORTED_INTERACTIVE_USERS}; do
  assign_default_realm_role_to_user "$USERNAME"
done

# ---------- 7. Never keep a known automation client secret ----------
# A realm import never touches an existing realm, so deployments that imported
# an older realm export still hold the published placeholder secret, and anyone
# who can reach Keycloak could use it to get tokens for the client's service
# account. Replace it, or a missing secret, with one Keycloak generates. A
# secret an operator set is left alone. No secret value is ever printed.
echo "Checking the '${AUTOMATION_CLIENT_ID}' client secret..."
# A failed lookup must not read as an absent client, or the placeholder stays.
HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-automation-client.json" -w "%{http_code}" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}/clients?clientId=${AUTOMATION_CLIENT_ID}")

if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
  rm -f "${WORK_DIR}/kc-automation-client.json"
  echo "ERROR: Failed to look up client '${AUTOMATION_CLIENT_ID}' (HTTP ${HTTP_CODE})"
  exit 1
fi

AUTOMATION_CLIENT_UUID=$(grep -o '"id":"[0-9a-f-]*"' "${WORK_DIR}/kc-automation-client.json" | head -1 | cut -d'"' -f4)
AUTOMATION_CLIENT_LIST=$(tr -d ' \n\r\t' < "${WORK_DIR}/kc-automation-client.json")
rm -f "${WORK_DIR}/kc-automation-client.json"

if [ -z "$AUTOMATION_CLIENT_UUID" ] && [ "$AUTOMATION_CLIENT_LIST" != "[]" ]; then
  echo "ERROR: Unexpected response looking up client '${AUTOMATION_CLIENT_ID}' (HTTP ${HTTP_CODE})"
  exit 1
fi

if [ -z "$AUTOMATION_CLIENT_UUID" ]; then
  echo "  client '${AUTOMATION_CLIENT_ID}' not found; skipping"
else
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-automation-secret.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${AUTOMATION_CLIENT_UUID}/client-secret")

  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    rm -f "${WORK_DIR}/kc-automation-secret.json"
    echo "ERROR: Failed to read the '${AUTOMATION_CLIENT_ID}' client secret (HTTP ${HTTP_CODE})"
    exit 1
  fi

  CURRENT_SECRET=$(grep -o '"value":"[^"]*"' "${WORK_DIR}/kc-automation-secret.json" | head -1 | cut -d'"' -f4)
  rm -f "${WORK_DIR}/kc-automation-secret.json"

  if [ -z "$CURRENT_SECRET" ] || [ "$CURRENT_SECRET" = "$LEGACY_AUTOMATION_SECRET" ]; then
    HTTP_CODE=$(kc_curl -o /dev/null -w "%{http_code}" \
      -X POST \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${AUTOMATION_CLIENT_UUID}/client-secret")

    if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
      echo "  generated a new secret (HTTP ${HTTP_CODE}); read it in the admin console under Clients > ${AUTOMATION_CLIENT_ID} > Credentials"
    else
      echo "ERROR: Failed to generate a '${AUTOMATION_CLIENT_ID}' client secret (HTTP ${HTTP_CODE})"
      exit 1
    fi
  else
    echo "  secret already set; unchanged"
  fi
  CURRENT_SECRET=""
fi

# ---------- 8. Give a realm without a password policy the default one ----------
# A policy an operator set, stronger or weaker, is left alone. Passwords set
# before keep working: Keycloak checks the policy when a password is set.
echo "Checking the realm's password policy..."
# A failed read must not look like a realm with no policy, or the default would
# overwrite one an operator set.
HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-realm.json" -w "%{http_code}" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}")

if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
  echo "ERROR: Failed to read realm '${REALM}' (HTTP ${HTTP_CODE})"
  exit 1
fi
if ! grep -q "\"realm\":\"${REALM}\"" "${WORK_DIR}/kc-realm.json"; then
  echo "ERROR: Unexpected response reading realm '${REALM}' (HTTP ${HTTP_CODE})"
  exit 1
fi

CURRENT_PASSWORD_POLICY=$(grep -o '"passwordPolicy":"[^"]*"' "${WORK_DIR}/kc-realm.json" | head -1 | cut -d'"' -f4)

if [ -n "$CURRENT_PASSWORD_POLICY" ]; then
  PASSWORD_POLICY_STATE="kept: ${CURRENT_PASSWORD_POLICY}"
  echo "  policy already set; unchanged"
else
  POLICY_JSON=$(json_escape "${DEFAULT_PASSWORD_POLICY}")
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-password-policy-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}" \
    -d "{\"passwordPolicy\": \"${POLICY_JSON}\"}")

  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    PASSWORD_POLICY_STATE="applied: ${DEFAULT_PASSWORD_POLICY}"
    echo "  applied the default policy (HTTP ${HTTP_CODE})"
  else
    echo "ERROR: Failed to set the realm's password policy (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-password-policy-response.txt"
    exit 1
  fi
fi

# ---------- 9. Require a one-time code from users with the admin role ----------
# A realm still on Keycloak's built-in browser flow gets MFA_FLOW_ALIAS, built
# once; a flow an interrupted build left under MFA_FLOW_BUILDING is built
# again. Once built, every run, before binding it or calling the code
# required, brings the conditions of its parts in line with the current
# audience and leaves the rest as it is, so other changes an operator makes to
# it stay. A realm bound to any other flow is the operator's choice and is
# left alone. HEGEMONY_ADMIN_MFA_REQUIRED=false binds the built-in flow back.

url_path() {
  printf '%s' "$1" | sed 's/ /%20/g'
}

# POST $2 to $1 and set CREATED_ID to the id the Location header ends with.
kc_create() {
  CREATED_ID=""
  HTTP_CODE=$(kc_curl -D "${WORK_DIR}/kc-create-headers.txt" -o "${WORK_DIR}/kc-create-response.txt" \
    -w "%{http_code}" \
    -X POST \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "$1" \
    -d "$2")

  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    CREATED_ID=$(grep -i '^location:' "${WORK_DIR}/kc-create-headers.txt" | tr -d '\r' | sed 's#.*/##')
  fi
  if [ -z "$CREATED_ID" ]; then
    echo "ERROR: Failed to create ${3} (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-create-response.txt"
    return 1
  fi
}

# Give step $2 of flow $1 the requirement $3. Keycloak adds every step disabled.
# Keycloak stores the priority of the update too, an omitted one as 0, and
# orders the steps of a flow by it; the step's own is sent, so it keeps its place.
set_requirement() {
  if ! read_steps "$1" "${WORK_DIR}/kc-requirement-steps.txt"; then
    echo "ERROR: Failed to read the '${1}' flow (HTTP ${HTTP_CODE})"
    return 1
  fi
  STEP_PRIORITY=$(grep -F "\"id\":\"$2\"" "${WORK_DIR}/kc-requirement-steps.txt" | head -1 \
    | grep -o '"priority":-\{0,1\}[0-9]*' | cut -d: -f2 || true)
  if [ -z "$STEP_PRIORITY" ]; then
    echo "ERROR: Failed to find the place of a step of '${1}'"
    return 1
  fi
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-requirement-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$(url_path "$1")/executions" \
    -d "{\"id\":\"$2\",\"requirement\":\"$3\",\"priority\":${STEP_PRIORITY}}")

  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to make a step of '${1}' ${3} (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-requirement-response.txt"
    return 1
  fi
}

# Add authenticator $2 to flow $1 as $3, and set EXECUTION_ID to its step.
add_execution() {
  kc_create "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$(url_path "$1")/executions/execution" \
    "{\"provider\":\"$2\"}" "the ${2} step of '${1}'" || return 1
  EXECUTION_ID="$CREATED_ID"
  set_requirement "$1" "$EXECUTION_ID" "$3"
}

# Add sub-flow $2, described as $4, to flow $1 as $3.
add_subflow() {
  kc_create "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$(url_path "$1")/executions/flow" \
    "{\"alias\":\"$2\",\"type\":\"basic-flow\",\"provider\":\"registration-page-form\",\"description\":\"$4\"}" \
    "the '${2}' sub-flow" || return 1
  # The Location names the new flow, not its step in $1; find the step by it.
  SUBFLOW_ID="$CREATED_ID"
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-executions.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$(url_path "$1")/executions")
  EXECUTION_ID=""
  if [ "$HTTP_CODE" -ge 200 ] && [ "$HTTP_CODE" -lt 300 ]; then
    EXECUTION_ID=$(grep -o "{[^{}]*\"flowId\":\"${SUBFLOW_ID}\"[^{}]*}" "${WORK_DIR}/kc-executions.json" \
      | grep -o '"id":"[0-9a-f-]*"' | head -1 | cut -d'"' -f4)
  fi
  if [ -z "$EXECUTION_ID" ]; then
    echo "ERROR: Failed to find the '${2}' step in '${1}' (HTTP ${HTTP_CODE})"
    return 1
  fi
  set_requirement "$1" "$EXECUTION_ID" "$3"
}

# Add to flow $1 condition $2 with settings $3, named $4. Keycloak finds a
# condition without settings false, which turns its part off for everyone, so
# the condition is added disabled and made required only once its settings
# are in; a run stopped in between leaves a disabled condition, which the next
# run's reconcile_part deletes.
add_condition() {
  add_execution "$1" "$2" DISABLED || return 1
  CONDITION_ID="$EXECUTION_ID"
  kc_create "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/executions/${CONDITION_ID}/config" \
    "{\"alias\":\"$4\",\"config\":$3}" "the '${4}' condition" &&
    set_requirement "$1" "$CONDITION_ID" REQUIRED
}

# Add to flow $1 a condition that holds for users with role $3 (a realm role,
# or client.role). $2 names the setting.
add_role_condition() {
  add_condition "$1" conditional-user-role \
    "{\"condUserRole\":\"$3\",\"negate\":\"false\"}" "$2"
}

# Add to part $1 a condition that holds when part $2 did not ask for the code.
# A part skips the users an earlier part asked this way, never by a negated
# role condition: Keycloak finds a condition on a deleted role false for
# everyone, negated or not, so the part would then ask nobody.
add_not_asked_condition() {
  add_condition "$1" conditional-sub-flow-executed \
    "{\"flow_to_check\":\"$2\",\"check_result\":\"not-executed\"}" "${1} unless ${2} asked"
}

# The steps of part $1, the part that asks MFA_CLIENT_ROLE for the code.
add_client_role_steps() {
  add_role_condition "$1" "${MFA_FLOW_ALIAS} has ${MFA_CLIENT_ID} ${MFA_ROLE}" "$MFA_CLIENT_ROLE" &&
    add_not_asked_condition "$1" "$ROLE_FLOW" &&
    add_execution "$1" auth-otp-form REQUIRED
}

# Set MFA_CLIENT_ROLE to MFA_CLIENT_ID.MFA_ROLE when the realm has that client
# role, or to nothing when it has not. A failed read fails: building without
# the client role would let its holders sign in without a code.
find_mfa_client_role() {
  MFA_CLIENT_ROLE=""
  # It goes into a URL, JSON and flow names as it is.
  case "$MFA_CLIENT_ID" in
    "" | *[!A-Za-z0-9._-]*)
      echo "ERROR: HEGEMONY_KEYCLOAK_AUDIENCE '${MFA_CLIENT_ID}' has characters other than letters, digits, '.', '_' and '-'"
      return 1
      ;;
  esac
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-mfa-client.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients?clientId=${MFA_CLIENT_ID}")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to look up the ${MFA_CLIENT_ID} client (HTTP ${HTTP_CODE})"
    return 1
  fi
  MFA_CLIENT_UUID=$(grep -o '"id":"[0-9a-f-]*"' "${WORK_DIR}/kc-mfa-client.json" | head -1 | cut -d'"' -f4)
  if [ -z "$MFA_CLIENT_UUID" ]; then
    return 0
  fi
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-mfa-client-role.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${MFA_CLIENT_UUID}/roles/${MFA_ROLE}")
  case "$HTTP_CODE" in
    2??) MFA_CLIENT_ROLE="${MFA_CLIENT_ID}.${MFA_ROLE}" ;;
    404) ;;
    *)
      echo "ERROR: Failed to look up the ${MFA_ROLE} role of the ${MFA_CLIENT_ID} client (HTTP ${HTTP_CODE})"
      return 1
      ;;
  esac
}

# Keycloak's built-in browser flow less Kerberos (off by default) and
# Organizations (the realm does not enable them), with the one-time code
# always asked of MFA_ROLE, then of MFA_CLIENT_ROLE where the realm has it,
# and of everyone else only once they set one up. Each part skips the users
# an earlier part asked, so nobody gives the code twice. Built as
# MFA_FLOW_BUILDING, and renamed to MFA_FLOW_ALIAS as the last step.
build_mfa_flow() {
  kc_create "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows" \
    "{\"alias\":\"${MFA_FLOW_BUILDING}\",\"description\":\"${MFA_FLOW_DESCRIPTION}\",\"providerId\":\"basic-flow\",\"topLevel\":true,\"builtIn\":false}" \
    "the '${MFA_FLOW_BUILDING}' flow" || return 1
  MFA_FLOW_ID="$CREATED_ID"

  add_execution "$MFA_FLOW_BUILDING" auth-cookie ALTERNATIVE &&
    add_execution "$MFA_FLOW_BUILDING" identity-provider-redirector ALTERNATIVE &&
    add_subflow "$MFA_FLOW_BUILDING" "$FORMS_FLOW" ALTERNATIVE \
      "Username and password, then a one-time code where one is needed" &&
    add_execution "$FORMS_FLOW" auth-username-password-form REQUIRED &&
    add_subflow "$FORMS_FLOW" "$ROLE_FLOW" CONDITIONAL \
      "A one-time code, always, from users with the ${MFA_ROLE} role" &&
    add_role_condition "$ROLE_FLOW" "${MFA_FLOW_ALIAS} has ${MFA_ROLE}" "$MFA_ROLE" &&
    add_execution "$ROLE_FLOW" auth-otp-form REQUIRED || return 1

  if [ -n "$MFA_CLIENT_ROLE" ]; then
    add_subflow "$FORMS_FLOW" "$CLIENT_ROLE_FLOW" CONDITIONAL "$CLIENT_ROLE_FLOW_DESCRIPTION" &&
      add_client_role_steps "$CLIENT_ROLE_FLOW" || return 1
  fi

  add_subflow "$FORMS_FLOW" "$OTHERS_FLOW" CONDITIONAL \
    "A one-time code from other users who set one up" &&
    add_execution "$OTHERS_FLOW" conditional-user-configured REQUIRED &&
    add_not_asked_condition "$OTHERS_FLOW" "$ROLE_FLOW" || return 1
  if [ -n "$MFA_CLIENT_ROLE" ]; then
    add_not_asked_condition "$OTHERS_FLOW" "$CLIENT_ROLE_FLOW" || return 1
  fi
  add_execution "$OTHERS_FLOW" auth-otp-form REQUIRED || return 1

  # Whole: give it its name.
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-rename-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/${MFA_FLOW_ID}" \
    -d "{\"id\":\"${MFA_FLOW_ID}\",\"alias\":\"${MFA_FLOW_ALIAS}\",\"description\":\"${MFA_FLOW_DESCRIPTION}\",\"providerId\":\"basic-flow\",\"topLevel\":true,\"builtIn\":false}")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to name the finished flow '${MFA_FLOW_ALIAS}' (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-rename-response.txt"
    return 1
  fi
}

# Print field $1 of the JSON object $2, a string field of a flat object.
json_field() {
  printf '%s\n' "$2" | grep -o "\"$1\":\"[^\"]*\"" | head -1 | cut -d'"' -f4
}

# Write the steps of flow $1 to file $2, one per line. Keycloak lists the steps
# of its parts too. Fails, with HTTP_CODE set, when the flow cannot be read.
read_steps() {
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-steps.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$(url_path "$1")/executions")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    return 1
  fi
  tr -d '\n\r' < "${WORK_DIR}/kc-steps.json" | grep -o '{[^{}]*}' > "$2" || true
}

# Set CONFIG_ALIAS, CONFIG_ROLE, CONFIG_NEGATE, CONFIG_FLOW and CONFIG_CHECK
# from the settings $1 of a condition.
read_config() {
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-config.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/config/$1")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to read the settings of a condition in '${MFA_FLOW_ALIAS}' (HTTP ${HTTP_CODE})"
    return 1
  fi
  CONFIG=$(tr -d '\n\r' < "${WORK_DIR}/kc-config.json")
  CONFIG_ALIAS=$(json_field alias "$CONFIG")
  CONFIG_ROLE=$(json_field condUserRole "$CONFIG")
  CONFIG_NEGATE=$(json_field negate "$CONFIG")
  CONFIG_FLOW=$(json_field flow_to_check "$CONFIG")
  CONFIG_CHECK=$(json_field check_result "$CONFIG")
}

# Bring the conditions of part $1 in line: the negated role conditions earlier
# versions built go, as do conditions without settings (Keycloak finds those
# false, which turns the part off, and a run stopped while adding one leaves
# it); a condition skipping the users part $3 (and $4, ...) asked is added
# where missing, or made required again where a stopped run left it disabled.
# When $2 is true, a condition on the MFA_ROLE role of a client moves to
# MFA_CLIENT_ROLE, the audience's. New conditions are in place before old
# ones are deleted, so the part never asks fewer users.
reconcile_part() {
  PART="$1"
  MOVE_CLIENT_ROLE="$2"
  shift 2
  if ! read_steps "$PART" "${WORK_DIR}/kc-part-steps.txt"; then
    echo "ERROR: Failed to read the '${PART}' flow (HTTP ${HTTP_CODE})"
    return 1
  fi
  PART_STEPS=$(while IFS= read -r STEP; do
    # Keycloak lists the steps of nested flows too: those are an operator's,
    # and a disabled condition there without settings is one being set up.
    STEP_LEVEL=$(printf '%s\n' "$STEP" | grep -o '"level":[0-9]*' | head -1 | cut -d: -f2)
    if [ -n "$STEP_LEVEL" ] && [ "$STEP_LEVEL" != 0 ]; then
      continue
    fi
    STEP_PROVIDER=$(json_field providerId "$STEP")
    case "$STEP_PROVIDER" in
      conditional-user-role | conditional-sub-flow-executed)
        CONFIG_ID=$(json_field authenticationConfig "$STEP")
        printf '%s,%s,%s,%s\n' "$STEP_PROVIDER" "$(json_field id "$STEP")" \
          "$(json_field requirement "$STEP")" "${CONFIG_ID:--}"
        ;;
    esac
  done < "${WORK_DIR}/kc-part-steps.txt")
  STALE_STEPS=""
  NOT_ASKED="|"
  for STEP in $PART_STEPS; do
    STEP_PROVIDER="${STEP%%,*}"
    STEP_REST="${STEP#*,}"
    STEP_ID="${STEP_REST%%,*}"
    STEP_REST="${STEP_REST#*,}"
    STEP_REQUIREMENT="${STEP_REST%%,*}"
    CONFIG_ID="${STEP_REST#*,}"
    if [ "$CONFIG_ID" = "-" ]; then
      STALE_STEPS="${STALE_STEPS} ${STEP_ID}"
      continue
    fi
    read_config "$CONFIG_ID" || return 1
    case "$CONFIG_ALIAS" in
      "${MFA_FLOW_ALIAS} "*) ;;
      *) continue ;;
    esac
    STEP_WANTED=false
    case "$STEP_PROVIDER" in
      conditional-user-role)
        if [ "$CONFIG_NEGATE" = true ]; then
          STALE_STEPS="${STALE_STEPS} ${STEP_ID}"
          continue
        fi
        case "$CONFIG_ROLE" in
          *".${MFA_ROLE}") ;;
          *) continue ;;
        esac
        if [ "$MOVE_CLIENT_ROLE" != true ]; then
          continue
        fi
        STEP_WANTED=true
        if [ -n "$MFA_CLIENT_ROLE" ] && [ "$CONFIG_ROLE" != "$MFA_CLIENT_ROLE" ]; then
          HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-config-response.txt" -w "%{http_code}" \
            -X PUT \
            -H "Authorization: Bearer ${ACCESS_TOKEN}" \
            -H "Content-Type: application/json" \
            "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/config/${CONFIG_ID}" \
            -d "{\"id\":\"${CONFIG_ID}\",\"alias\":\"${MFA_FLOW_ALIAS} has ${MFA_CLIENT_ID} ${MFA_ROLE}\",\"config\":{\"condUserRole\":\"${MFA_CLIENT_ROLE}\",\"negate\":\"false\"}}")
          if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
            echo "ERROR: Failed to move the condition of '${PART}' to '${MFA_CLIENT_ROLE}' (HTTP ${HTTP_CODE})"
            cat "${WORK_DIR}/kc-config-response.txt"
            return 1
          fi
          echo "  '${PART}' now asks '${MFA_CLIENT_ROLE}', not '${CONFIG_ROLE}'"
          MFA_FLOW_CHANGED=true
        fi
        ;;
      conditional-sub-flow-executed)
        if [ "$CONFIG_CHECK" != not-executed ]; then
          continue
        fi
        for ASKED_BY in "$@"; do
          if [ "$CONFIG_FLOW" = "$ASKED_BY" ]; then
            STEP_WANTED=true
            NOT_ASKED="${NOT_ASKED}${CONFIG_FLOW}|"
          fi
        done
        ;;
    esac
    if [ "$STEP_WANTED" = true ] && [ "$STEP_REQUIREMENT" = DISABLED ]; then
      set_requirement "$PART" "$STEP_ID" REQUIRED || return 1
      echo "  made a disabled condition of '${PART}' required again"
      MFA_FLOW_CHANGED=true
    fi
  done
  for ASKED_BY in "$@"; do
    case "$NOT_ASKED" in
      *"|${ASKED_BY}|"*) ;;
      *)
        add_not_asked_condition "$PART" "$ASKED_BY" || return 1
        echo "  '${PART}' now skips the users '${ASKED_BY}' asked"
        MFA_FLOW_CHANGED=true
        ;;
    esac
  done
  for STEP_ID in $STALE_STEPS; do
    HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-delete-response.txt" -w "%{http_code}" \
      -X DELETE \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/executions/${STEP_ID}")
    if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
      echo "ERROR: Failed to delete a stale condition of '${PART}' (HTTP ${HTTP_CODE})"
      return 1
    fi
    echo "  deleted a negated role condition, or one without settings, of '${PART}'"
    MFA_FLOW_CHANGED=true
  done
}

# Print the place of step $1 among the steps of FORMS_FLOW in file $2.
step_index() {
  grep -F "$1" "$2" | head -1 | grep -o '"index":[0-9]*' | cut -d: -f2
}

# Give sub-flow $1 (a flow id) the name $2 and the description $3.
rename_part() {
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-rename-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/$1" \
    -d "{\"id\":\"$1\",\"alias\":\"$2\",\"description\":\"$3\",\"providerId\":\"basic-flow\",\"topLevel\":false,\"builtIn\":false}")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to name the part '${2}' (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-rename-response.txt"
    return 1
  fi
}

# Whether the client part, step CLIENT_PART_STEP of FORMS_FLOW, runs after
# ROLE_FLOW and before OTHERS_FLOW, as build_mfa_flow places it: before
# ROLE_FLOW, it would ask users with both roles a second time. Reads FORMS_FLOW
# into kc-forms-steps.txt and sets PART_INDEX, ROLE_INDEX and OTHERS_INDEX.
# Returns 2 when the flow cannot be read or a part is missing.
client_part_in_order() {
  if ! read_steps "$FORMS_FLOW" "${WORK_DIR}/kc-forms-steps.txt"; then
    echo "ERROR: Failed to read the '${FORMS_FLOW}' flow (HTTP ${HTTP_CODE})"
    return 2
  fi
  PART_INDEX=$(step_index "\"id\":\"${CLIENT_PART_STEP}\"" "${WORK_DIR}/kc-forms-steps.txt")
  ROLE_INDEX=$(step_index "\"displayName\":\"${ROLE_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt")
  OTHERS_INDEX=$(step_index "\"displayName\":\"${OTHERS_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt")
  if [ -z "$PART_INDEX" ] || [ -z "$ROLE_INDEX" ] || [ -z "$OTHERS_INDEX" ]; then
    echo "ERROR: Failed to find the parts of '${FORMS_FLOW}'"
    return 2
  fi
  [ "$ROLE_INDEX" -lt "$PART_INDEX" ] && [ "$PART_INDEX" -lt "$OTHERS_INDEX" ]
}

# Move the client part, step CLIENT_PART_STEP of FORMS_FLOW, up to just before
# OTHERS_FLOW, and fail unless it then runs after ROLE_FLOW too.
place_client_part() {
  MOVES=0
  while :; do
    ORDER=0
    client_part_in_order || ORDER=$?
    case "$ORDER" in
      0) return 0 ;;
      2) return 1 ;;
    esac
    if [ "$PART_INDEX" -lt "$OTHERS_INDEX" ] || [ "$MOVES" -ge 50 ]; then
      echo "ERROR: Failed to place '${CLIENT_PART}' after '${ROLE_FLOW}' and before '${OTHERS_FLOW}'"
      return 1
    fi
    HTTP_CODE=$(kc_curl -o /dev/null -w "%{http_code}" -X POST \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/executions/${CLIENT_PART_STEP}/raise-priority")
    if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
      echo "ERROR: Failed to move '${CLIENT_PART}' up (HTTP ${HTTP_CODE})"
      return 1
    fi
    MOVES=$((MOVES + 1))
  done
}

# Stage CLIENT_ROLE_FLOW in a flow built without it, placed as build_mfa_flow
# places it: after ROLE_FLOW and before OTHERS_FLOW, which skips the users it
# asks. It stays disabled, with CLIENT_ROLE_FLOW_STAGED as its description,
# until reconcile_mfa_flow has given OTHERS_FLOW the condition skipping those
# users; a run stopped before then leaves a disabled part that asks nobody,
# which the next run finishes (or, still under its building name, builds
# again). Sets CLIENT_PART_STEP and CLIENT_PART_ID.
stage_client_role_flow() {
  BUILDING_PART="${CLIENT_ROLE_FLOW} incomplete"
  add_subflow "$FORMS_FLOW" "$BUILDING_PART" DISABLED "$CLIENT_ROLE_FLOW_STAGED" || return 1
  CLIENT_PART_STEP="$EXECUTION_ID"
  CLIENT_PART_ID="$SUBFLOW_ID"
  add_client_role_steps "$BUILDING_PART" || return 1
  CLIENT_PART="$BUILDING_PART"
  place_client_part || return 1
  rename_part "$CLIENT_PART_ID" "$CLIENT_ROLE_FLOW" "$CLIENT_ROLE_FLOW_STAGED"
}

# Whether FORMS_FLOW, as read into kc-forms-steps.txt, holds a condition on
# the MFA_ROLE role of a client that this script made: with no part named for
# it, an operator renamed that part.
has_client_role_condition() {
  ROLE_CONFIGS=$(grep '"providerId":"conditional-user-role"' "${WORK_DIR}/kc-forms-steps.txt" \
    | grep -o '"authenticationConfig":"[^"]*"' | cut -d'"' -f4 || true)
  for CONFIG_ID in $ROLE_CONFIGS; do
    read_config "$CONFIG_ID" || return 2
    case "$CONFIG_ALIAS" in
      "${MFA_FLOW_ALIAS} has "*) ;;
      *) continue ;;
    esac
    case "$CONFIG_ROLE" in
      *".${MFA_ROLE}") return 0 ;;
    esac
  done
  return 1
}

# Bring the conditions of an MFA_FLOW_ALIAS an earlier run built in line with
# the current audience, whether or not it is bound: the part for the client
# role asks MFA_CLIENT_ROLE (added where the flow has no such part and the
# realm has the role), and each part skips the users an earlier part asked
# without a negated role condition. Sets CLIENT_PART to that part's name, or
# to nothing. A flow whose parts an operator renamed or removed is left as it
# is, with MFA_FLOW_UNKNOWN set.
reconcile_mfa_flow() {
  CLIENT_PART=""
  CLIENT_PART_ON=false
  if ! read_steps "$FORMS_FLOW" "${WORK_DIR}/kc-forms-steps.txt"; then
    if [ "$HTTP_CODE" = 404 ]; then
      MFA_FLOW_UNKNOWN=true
      return 0
    fi
    echo "ERROR: Failed to read the '${FORMS_FLOW}' flow (HTTP ${HTTP_CODE})"
    return 1
  fi
  if ! grep -qF "\"displayName\":\"${ROLE_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt" \
    || ! grep -qF "\"displayName\":\"${OTHERS_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt"; then
    MFA_FLOW_UNKNOWN=true
    return 0
  fi
  # A part a stopped run left under its building name asks nobody; it is
  # built again below.
  LEFTOVER_PARTS=$(grep "\"displayName\":\"${MFA_FLOW_ALIAS} [^\"]* ${MFA_ROLE} one-time code incomplete\"" \
    "${WORK_DIR}/kc-forms-steps.txt" | grep -o '"id":"[0-9a-f-]*"' | cut -d'"' -f4 || true)
  if [ -n "$LEFTOVER_PARTS" ]; then
    for STEP_ID in $LEFTOVER_PARTS; do
      HTTP_CODE=$(kc_curl -o /dev/null -w "%{http_code}" -X DELETE \
        -H "Authorization: Bearer ${ACCESS_TOKEN}" \
        "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/executions/${STEP_ID}")
      if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
        echo "ERROR: Failed to delete the part an earlier run left incomplete (HTTP ${HTTP_CODE})"
        return 1
      fi
    done
    if ! read_steps "$FORMS_FLOW" "${WORK_DIR}/kc-forms-steps.txt"; then
      echo "ERROR: Failed to read the '${FORMS_FLOW}' flow (HTTP ${HTTP_CODE})"
      return 1
    fi
  fi
  # Named after the audience it was built for, which may not be the current one.
  CLIENT_PART_LINE=$(grep "\"displayName\":\"${MFA_FLOW_ALIAS} [^\"]* ${MFA_ROLE} one-time code\"" \
    "${WORK_DIR}/kc-forms-steps.txt" | head -1 || true)
  CLIENT_PART=$(json_field displayName "$CLIENT_PART_LINE")
  CLIENT_PART_STAGED=false
  CLIENT_PART_ACTIVE=false
  if [ -n "$CLIENT_PART" ]; then
    CLIENT_PART_STEP=$(json_field id "$CLIENT_PART_LINE")
    CLIENT_PART_ID=$(json_field flowId "$CLIENT_PART_LINE")
    case "$(json_field description "$CLIENT_PART_LINE")" in
      *"${CLIENT_ROLE_FLOW_OFF_MARK}") CLIENT_PART_STAGED=true ;;
    esac
    if [ "$(json_field requirement "$CLIENT_PART_LINE")" != DISABLED ]; then
      CLIENT_PART_ACTIVE=true
    fi
  else
    # A part an operator renamed still asks its users, whatever the current
    # audience: adding a second beside it would ask them twice, and taking
    # its users out of OTHERS_FLOW's exclusions would too.
    CLIENT_CHECK=0
    has_client_role_condition || CLIENT_CHECK=$?
    case "$CLIENT_CHECK" in
      0)
        MFA_FLOW_UNKNOWN=true
        return 0
        ;;
      2) return 1 ;;
    esac
  fi
  if [ -z "$CLIENT_PART" ] && [ -n "$MFA_CLIENT_ROLE" ]; then
    # The part goes after ROLE_FLOW and before OTHERS_FLOW. With an
    # operator's OTHERS_FLOW ahead of ROLE_FLOW no place fits: staging would
    # change the flow and then fail on every run, keeping the stack down.
    ROLE_INDEX=$(step_index "\"displayName\":\"${ROLE_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt")
    OTHERS_INDEX=$(step_index "\"displayName\":\"${OTHERS_FLOW}\"" "${WORK_DIR}/kc-forms-steps.txt")
    if [ -z "$ROLE_INDEX" ] || [ -z "$OTHERS_INDEX" ]; then
      echo "ERROR: Failed to find the parts of '${FORMS_FLOW}'"
      return 1
    fi
    if [ "$OTHERS_INDEX" -lt "$ROLE_INDEX" ]; then
      MFA_CLIENT_PART_BLOCKED=true
      return 0
    fi
    stage_client_role_flow || return 1
    CLIENT_PART="$CLIENT_ROLE_FLOW"
    CLIENT_PART_STAGED=true
  fi
  if [ -n "$CLIENT_PART" ]; then
    # OTHERS_FLOW skips the users the client part asks before that part
    # changes the role it asks, so a run stopped in between leaves nobody
    # skipped whom no part asks.
    reconcile_part "$OTHERS_FLOW" false "$ROLE_FLOW" "$CLIENT_PART" &&
      reconcile_part "$CLIENT_PART" true "$ROLE_FLOW" || return 1
  else
    reconcile_part "$OTHERS_FLOW" false "$ROLE_FLOW" || return 1
  fi
  if [ -n "$CLIENT_PART" ] && [ -z "$MFA_CLIENT_ROLE" ]; then
    # The audience has no MFA_ROLE role, so the part would go on asking an
    # earlier audience's. Marked before it is turned off, so a run once the
    # audience has the role turns it on again.
    if [ "$CLIENT_PART_ACTIVE" = true ]; then
      rename_part "$CLIENT_PART_ID" "$CLIENT_PART" "$CLIENT_ROLE_FLOW_OFF" &&
        set_requirement "$FORMS_FLOW" "$CLIENT_PART_STEP" DISABLED || return 1
      echo "  turned '${CLIENT_PART}' off: '${MFA_CLIENT_ID}' has no '${MFA_ROLE}' role"
      MFA_FLOW_CHANGED=true
    fi
  elif [ "$CLIENT_PART_STAGED" = true ]; then
    # OTHERS_FLOW now skips the users it asks: turn it on, in its place.
    place_client_part &&
      set_requirement "$FORMS_FLOW" "$CLIENT_PART_STEP" CONDITIONAL &&
      rename_part "$CLIENT_PART_ID" "$CLIENT_PART" "$CLIENT_ROLE_FLOW_DESCRIPTION" || return 1
    if ! client_part_in_order; then
      echo "ERROR: '${CLIENT_PART}' left its place after '${ROLE_FLOW}' when it was turned on"
      return 1
    fi
    echo "  added '${CLIENT_PART}'"
    MFA_FLOW_CHANGED=true
    CLIENT_PART_ON=true
  elif [ "$CLIENT_PART_ACTIVE" = true ]; then
    CLIENT_PART_ON=true
    ORDER=0
    client_part_in_order || ORDER=$?
    case "$ORDER" in
      1) MFA_FLOW_OUT_OF_ORDER=true ;;
      2) return 1 ;;
    esac
  fi
}

bind_browser_flow() {
  FLOW_JSON=$(json_escape "$1")
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-browser-flow-response.txt" -w "%{http_code}" \
    -X PUT \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}" \
    -d "{\"browserFlow\": \"${FLOW_JSON}\"}")

  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to make '${1}' the realm's browser flow (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-browser-flow-response.txt"
    exit 1
  fi
  echo "  '${1}' is now the realm's browser flow (HTTP ${HTTP_CODE})"
}

echo "Checking the one-time code for the '${MFA_ROLE}' role..."
CURRENT_BROWSER_FLOW=$(grep -o '"browserFlow":"[^"]*"' "${WORK_DIR}/kc-realm.json" | head -1 | cut -d'"' -f4)
if [ -z "$CURRENT_BROWSER_FLOW" ]; then
  echo "ERROR: Realm '${REALM}' names no browser flow"
  exit 1
fi

# A failed read must not look like a realm without the flow, or a second one
# would be built beside an operator's edited copy.
HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-flows.json" -w "%{http_code}" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows")
if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ] \
  || ! grep -q "\"alias\":\"${BUILTIN_BROWSER_FLOW}\"" "${WORK_DIR}/kc-flows.json"; then
  echo "ERROR: Failed to list the authentication flows of realm '${REALM}' (HTTP ${HTTP_CODE})"
  exit 1
fi
if grep -q "\"alias\":\"${MFA_FLOW_ALIAS}\"" "${WORK_DIR}/kc-flows.json"; then
  MFA_FLOW_EXISTS=true
else
  MFA_FLOW_EXISTS=false
fi
# What a run killed while building left behind; never bound, so safe to delete.
LEFTOVER_FLOW_ID=$(grep -o "\"id\":\"[0-9a-f-]*\",\"alias\":\"${MFA_FLOW_BUILDING}\"" \
  "${WORK_DIR}/kc-flows.json" | head -1 | cut -d'"' -f4)

if [ "$ADMIN_MFA_REQUIRED" = false ]; then
  if [ "$CURRENT_BROWSER_FLOW" = "$MFA_FLOW_ALIAS" ]; then
    bind_browser_flow "$BUILTIN_BROWSER_FLOW"
    ADMIN_MFA_STATE="turned off (HEGEMONY_ADMIN_MFA_REQUIRED=false)"
  else
    ADMIN_MFA_STATE="not required (HEGEMONY_ADMIN_MFA_REQUIRED=false)"
    echo "  not required; unchanged"
  fi
elif [ "$CURRENT_BROWSER_FLOW" = "$MFA_FLOW_ALIAS" ] \
  || [ "$CURRENT_BROWSER_FLOW" = "$BUILTIN_BROWSER_FLOW" ]; then
  if ! find_mfa_client_role; then
    exit 1
  fi
  MFA_FLOW_CHANGED=false
  MFA_FLOW_UNKNOWN=false
  MFA_FLOW_OUT_OF_ORDER=false
  MFA_CLIENT_PART_BLOCKED=false
  CLIENT_PART=""
  # Whether the client part ends the run on, asking MFA_CLIENT_ROLE: an
  # operator may keep it disabled.
  CLIENT_PART_ON=false
  if [ "$MFA_FLOW_EXISTS" = true ]; then
    # Built by an earlier run, perhaps for another audience, or before parts
    # skipped users without negated role conditions: brought in line before
    # it is bound or called required. A failure leaves the stack down, as the
    # API waits for this script to succeed.
    if ! reconcile_mfa_flow; then
      echo "ERROR: Failed to bring the conditions of '${MFA_FLOW_ALIAS}' in line with the '${MFA_CLIENT_ID}' audience"
      exit 1
    fi
    if [ "$MFA_FLOW_UNKNOWN" = true ]; then
      echo "WARNING: '${MFA_FLOW_ALIAS}' lacks the parts it was built with; its conditions were not checked"
    fi
    if [ "$MFA_CLIENT_PART_BLOCKED" = true ]; then
      echo "WARNING: '${OTHERS_FLOW}' runs before '${ROLE_FLOW}', so no part asking '${MFA_CLIENT_ROLE}' can be added between them; '${MFA_FLOW_ALIAS}' was left as it is and needs an operator"
    fi
    if [ "$MFA_FLOW_OUT_OF_ORDER" = true ]; then
      echo "WARNING: '${CLIENT_PART}' does not run between '${ROLE_FLOW}' and '${OTHERS_FLOW}'; users with both roles may be asked for the code twice"
    fi
  else
    if [ -n "$LEFTOVER_FLOW_ID" ]; then
      HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-leftover-response.txt" -w "%{http_code}" \
        -X DELETE \
        -H "Authorization: Bearer ${ACCESS_TOKEN}" \
        "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/${LEFTOVER_FLOW_ID}")
      if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
        echo "ERROR: Failed to delete the '${MFA_FLOW_BUILDING}' flow an earlier run left (HTTP ${HTTP_CODE})"
        exit 1
      fi
      echo "  deleted the '${MFA_FLOW_BUILDING}' flow an earlier run left"
    fi
    MFA_FLOW_ID=""
    if ! build_mfa_flow; then
      # Not bound yet, so nothing uses the half-built flow; the next run
      # builds it again.
      if [ -n "$MFA_FLOW_ID" ]; then
        kc_curl -o /dev/null -X DELETE \
          -H "Authorization: Bearer ${ACCESS_TOKEN}" \
          "${KEYCLOAK_URL}/admin/realms/${REALM}/authentication/flows/${MFA_FLOW_ID}" || true
      fi
      echo "ERROR: Failed to build the '${MFA_FLOW_ALIAS}' flow; the realm keeps '${BUILTIN_BROWSER_FLOW}'"
      exit 1
    fi
    echo "  built the '${MFA_FLOW_ALIAS}' flow"
    MFA_FLOW_CHANGED=true
    if [ -n "$MFA_CLIENT_ROLE" ]; then
      CLIENT_PART="$CLIENT_ROLE_FLOW"
      CLIENT_PART_ON=true
    fi
  fi

  if [ "$MFA_FLOW_UNKNOWN" = true ]; then
    ADMIN_MFA_STATE="required by '${MFA_FLOW_ALIAS}' as changed in the realm; its conditions were not checked"
  elif [ "$MFA_CLIENT_PART_BLOCKED" = true ]; then
    ADMIN_MFA_STATE="required for the '${MFA_ROLE}' role; not for the '${MFA_CLIENT_ROLE}' client role, as '${OTHERS_FLOW}' runs before '${ROLE_FLOW}'"
  elif [ "$CLIENT_PART_ON" = true ]; then
    ADMIN_MFA_STATE="required for the '${MFA_ROLE}' role and the '${MFA_CLIENT_ROLE}' client role"
    if [ "$MFA_FLOW_OUT_OF_ORDER" = true ]; then
      ADMIN_MFA_STATE="${ADMIN_MFA_STATE}; its parts are out of order, so users with both roles may be asked twice"
    fi
  elif [ -n "$CLIENT_PART" ] && [ -n "$MFA_CLIENT_ROLE" ]; then
    ADMIN_MFA_STATE="required for the '${MFA_ROLE}' role; not for the '${MFA_CLIENT_ROLE}' client role, as '${CLIENT_PART}' is disabled"
  else
    ADMIN_MFA_STATE="required for the '${MFA_ROLE}' role"
  fi
  if [ "$CURRENT_BROWSER_FLOW" != "$MFA_FLOW_ALIAS" ]; then
    bind_browser_flow "$MFA_FLOW_ALIAS"
    ADMIN_MFA_STATE="${ADMIN_MFA_STATE} (applied)"
  elif [ "$MFA_FLOW_CHANGED" = true ]; then
    ADMIN_MFA_STATE="${ADMIN_MFA_STATE} (updated)"
  else
    echo "  already required; unchanged"
  fi
else
  ADMIN_MFA_STATE="left to the realm's own browser flow '${CURRENT_BROWSER_FLOW}'"
  echo "  the realm uses its own browser flow '${CURRENT_BROWSER_FLOW}'; unchanged"
fi

# ---------- 10. Put the sign-in time in the UI client's access tokens ----------
# Step-up authentication (docs/architecture/auth.md#step-up-authentication)
# compares the access token's auth_time claim, when the user last signed in,
# with the clock. Keycloak's own 'basic' client scope carries that claim, but
# the bundled realm defines its client scopes itself and has no such scope,
# and a realm import never changes a realm that already exists. So give the
# UI client a mapper for the claim unless it has one. Without it every action
# that needs a fresh sign-in is refused, however recently the user signed in.
echo "Checking the sign-in time (auth_time) in '${CLIENT_ID}' access tokens..."
HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-ui-mappers.json" -w "%{http_code}" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${CLIENT_UUID}/protocol-mappers/models")
if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
  echo "ERROR: Failed to read the protocol mappers of client '${CLIENT_ID}' (HTTP ${HTTP_CODE})"
  exit 1
fi

if grep -q '"claim.name" *: *"auth_time"' "${WORK_DIR}/kc-ui-mappers.json"; then
  AUTH_TIME_STATE="kept"
  echo "  already mapped; unchanged"
else
  AUTH_TIME_MAPPER=$(cat <<EOF
{
  "name": "auth_time",
  "protocol": "openid-connect",
  "protocolMapper": "oidc-usersessionmodel-note-mapper",
  "consentRequired": false,
  "config": {
    "user.session.note": "AUTH_TIME",
    "claim.name": "auth_time",
    "jsonType.label": "long",
    "id.token.claim": "true",
    "access.token.claim": "true",
    "introspection.token.claim": "true",
    "userinfo.token.claim": "false"
  }
}
EOF
)
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-ui-mapper-response.txt" -w "%{http_code}" \
    -X POST \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${CLIENT_UUID}/protocol-mappers/models" \
    -d "$AUTH_TIME_MAPPER")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to add the auth_time mapper to client '${CLIENT_ID}' (HTTP ${HTTP_CODE})"
    cat "${WORK_DIR}/kc-ui-mapper-response.txt"
    exit 1
  fi
  AUTH_TIME_STATE="added"
  echo "  added the auth_time mapper (HTTP ${HTTP_CODE})"
fi

# ---------- 11. The workers' and the scheduler's own clients ----------
# Workers and the scheduler call the API's internal routes with access tokens
# of their own confidential clients (client credentials grant); the API tells
# them apart by the client (docs/architecture/auth.md#internal-api-protection).
# The secret each one logs in with comes from the deployment's environment, so
# set it on the client every run: a rotated secret then takes effect with the
# next `up`. A realm import never changes an existing realm, so create a
# missing client here, and give it any of its three token mappers it lacks.
# No secret value is ever printed.

# The mappers a service client's access tokens need. The bundled realm defines
# its client scopes itself, so nothing else puts these claims in.
service_mapper_json() {
  case "$1" in
    sub)
      printf '%s' '{"name": "sub", "protocol": "openid-connect", "protocolMapper": "oidc-usermodel-property-mapper", "consentRequired": false, "config": {"user.attribute": "id", "claim.name": "sub", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "false", "userinfo.token.claim": "false"}}'
      ;;
    client_id)
      printf '%s' '{"name": "client_id", "protocol": "openid-connect", "protocolMapper": "oidc-usersessionmodel-note-mapper", "consentRequired": false, "config": {"user.session.note": "client_id", "claim.name": "client_id", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "false", "introspection.token.claim": "true"}}'
      ;;
    audience)
      printf '{"name": "audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper", "consentRequired": false, "config": {"included.client.audience": "%s", "id.token.claim": "false", "access.token.claim": "true"}}' "$(json_escape "$MFA_CLIENT_ID")"
      ;;
  esac
}

ensure_service_client() {
  SVC_CLIENT_ID="$1"
  SVC_SECRET="$2"
  SVC_SECRET_ENV="$3"
  echo "Configuring the '${SVC_CLIENT_ID}' client..."
  if [ -z "$SVC_SECRET" ]; then
    echo "ERROR: ${SVC_SECRET_ENV} is required: the '${SVC_CLIENT_ID}' client logs in with it"
    exit 1
  fi

  # Everything but the mappers. Keycloak's client update changes only the
  # fields it is given, so the same body serves creation and update.
  cat > "${WORK_DIR}/kc-svc-client.json" <<EOF
{
  "clientId": "$(json_escape "$SVC_CLIENT_ID")",
  "name": "Hegemony $(json_escape "${SVC_CLIENT_ID#hegemony-}")",
  "description": "Platform service: calls the API's internal routes with the client credentials grant. keycloak-init sets its secret from ${SVC_SECRET_ENV} on every run.",
  "enabled": true,
  "publicClient": false,
  "clientAuthenticatorType": "client-secret",
  "secret": "$(json_escape "$SVC_SECRET")",
  "serviceAccountsEnabled": true,
  "standardFlowEnabled": false,
  "implicitFlowEnabled": false,
  "directAccessGrantsEnabled": false,
  "frontchannelLogout": false,
  "protocol": "openid-connect",
  "attributes": {"oauth2.device.authorization.grant.enabled": "false"}
}
EOF

  SVC_CLIENT_UUID=$(get_client_uuid "$SVC_CLIENT_ID")
  if [ -z "$SVC_CLIENT_UUID" ]; then
    HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-svc-response.txt" -w "%{http_code}" \
      -X POST \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      -H "Content-Type: application/json" \
      "${KEYCLOAK_URL}/admin/realms/${REALM}/clients" \
      -d "@${WORK_DIR}/kc-svc-client.json")
    SVC_ACTION="created"
  else
    HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-svc-response.txt" -w "%{http_code}" \
      -X PUT \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      -H "Content-Type: application/json" \
      "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${SVC_CLIENT_UUID}" \
      -d "@${WORK_DIR}/kc-svc-client.json")
    SVC_ACTION="updated"
  fi
  rm -f "${WORK_DIR}/kc-svc-client.json"
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to configure client '${SVC_CLIENT_ID}' (HTTP ${HTTP_CODE})"
    exit 1
  fi
  echo "  ${SVC_ACTION}, secret set from ${SVC_SECRET_ENV} (HTTP ${HTTP_CODE})"

  SVC_CLIENT_UUID=$(get_client_uuid "$SVC_CLIENT_ID")
  if [ -z "$SVC_CLIENT_UUID" ]; then
    echo "ERROR: Client '${SVC_CLIENT_ID}' not found after it was configured"
    exit 1
  fi
  HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-svc-mappers.json" -w "%{http_code}" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${SVC_CLIENT_UUID}/protocol-mappers/models")
  if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
    echo "ERROR: Failed to read the protocol mappers of client '${SVC_CLIENT_ID}' (HTTP ${HTTP_CODE})"
    exit 1
  fi
  # The audience is a grep pattern below: its dots must match only dots.
  AUDIENCE_PATTERN=$(printf '%s' "$MFA_CLIENT_ID" | sed 's/\./\\./g')
  for MAPPER in sub client_id audience; do
    if [ "$MAPPER" = "audience" ]; then
      PATTERN="\"included.client.audience\" *: *\"${AUDIENCE_PATTERN}\""
    else
      PATTERN="\"claim.name\" *: *\"${MAPPER}\""
    fi
    if grep -q "$PATTERN" "${WORK_DIR}/kc-svc-mappers.json"; then
      continue
    fi
    # A mapper of this name for another value (the audience changed since it
    # was made) is updated in place: Keycloak refuses a second mapper of the
    # same name on a client.
    MAPPER_ID=$(tr -d '\n\r' < "${WORK_DIR}/kc-svc-mappers.json" | sed 's/},{/}\n{/g' \
      | grep "\"name\" *: *\"${MAPPER}\"" | grep -o '"id" *: *"[0-9a-f-]*"' | head -1 | cut -d'"' -f4)
    if [ -n "$MAPPER_ID" ]; then
      HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-svc-response.txt" -w "%{http_code}" \
        -X PUT \
        -H "Authorization: Bearer ${ACCESS_TOKEN}" \
        -H "Content-Type: application/json" \
        "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${SVC_CLIENT_UUID}/protocol-mappers/models/${MAPPER_ID}" \
        -d "$(service_mapper_json "$MAPPER" | sed "s/^{/{\"id\": \"${MAPPER_ID}\", /")")
      MAPPER_ACTION="updated"
    else
      HTTP_CODE=$(kc_curl -o "${WORK_DIR}/kc-svc-response.txt" -w "%{http_code}" \
        -X POST \
        -H "Authorization: Bearer ${ACCESS_TOKEN}" \
        -H "Content-Type: application/json" \
        "${KEYCLOAK_URL}/admin/realms/${REALM}/clients/${SVC_CLIENT_UUID}/protocol-mappers/models" \
        -d "$(service_mapper_json "$MAPPER")")
      MAPPER_ACTION="added"
    fi
    if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
      echo "ERROR: Failed to set the ${MAPPER} mapper of client '${SVC_CLIENT_ID}' (HTTP ${HTTP_CODE})"
      cat "${WORK_DIR}/kc-svc-response.txt"
      exit 1
    fi
    echo "  ${MAPPER_ACTION} the ${MAPPER} mapper"
  done
  rm -f "${WORK_DIR}/kc-svc-mappers.json" "${WORK_DIR}/kc-svc-response.txt"
  SVC_SECRET=""
}

ensure_service_client "${HEGEMONY_WORKER_CLIENT_ID:-hegemony-worker}" \
  "${HEGEMONY_WORKER_CLIENT_SECRET:-}" "HEGEMONY_WORKER_CLIENT_SECRET"
ensure_service_client "${HEGEMONY_SCHEDULER_CLIENT_ID:-hegemony-scheduler}" \
  "${HEGEMONY_SCHEDULER_CLIENT_SECRET:-}" "HEGEMONY_SCHEDULER_CLIENT_SECRET"

echo ""
echo "=== Keycloak Init Complete ==="
echo "  rootUrl:     ${HEGEMONY_UI_PUBLIC_URL}"
echo "  redirectUris: ${UI_ORIGINS}"
echo "  webOrigins:   ${UI_ORIGINS}"
echo "  loginTheme:   ${LOGIN_THEME_NAME}"
echo "  account-console scopes: profile email roles web-origins"
echo "  imported users default role: ${IMPORTED_INTERACTIVE_USERS}"
echo "  password policy: ${PASSWORD_POLICY_STATE}"
echo "  admin one-time code: ${ADMIN_MFA_STATE}"
echo "  sign-in time in tokens (auth_time): ${AUTH_TIME_STATE}"
echo "  service clients: ${HEGEMONY_WORKER_CLIENT_ID:-hegemony-worker} ${HEGEMONY_SCHEDULER_CLIENT_ID:-hegemony-scheduler}"
