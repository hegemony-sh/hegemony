#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# check-prod-auth.sh: start Keycloak as the production stack runs it, and check
# that it comes up and serves the stack.
#
#   task compose:prod:auth:check      # or run this script directly
#
# It takes .env.prod.example as it is, fills only the settings the example
# leaves empty (with fresh random values), and starts postgres-keycloak,
# keycloak and keycloak-init from the files `task compose:prod:up
# SERVICES=auth` uses: the prod base file, the auth overlay and the sandbox
# file. Then it checks that:
#
#   1. Keycloak becomes healthy (its /health/ready endpoint on port 9000);
#   2. keycloak-init configures the realm over the internal address;
#   3. Keycloak names HEGEMONY_KEYCLOAK_PUBLIC_ISSUER as its issuer;
#   4. a worker's service token, asked for at http://keycloak:8081, names an
#      issuer the API accepts (HEGEMONY_KEYCLOAK_ISSUER or the public one).
#
# Keycloak in production mode refuses to start without a hostname when
# KC_HOSTNAME_STRICT is true, as the example sets it; step 1 is what fails
# when the stack stops giving it one.
#
# The stack runs under its own Compose project with its own env file, subnet
# and a random loopback port, so it does not touch deploy/compose/.env.prod or
# a stack already running. On exit it removes its containers and network, and
# only the volumes labelled with its own project.
#
# Environment:
#   HEGEMONY_AUTH_CHECK_TIMEOUT      seconds to wait for Keycloak (default 300)
#   HEGEMONY_AUTH_CHECK_EXTRA_FILES  more compose files to apply last,
#                                    space-separated (for a host without IPv6,
#                                    an override of the default network)
set -euo pipefail

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="hegemony-authcheck"
TIMEOUT="${HEGEMONY_AUTH_CHECK_TIMEOUT:-300}"
WORK_DIR="$(mktemp -d)"
ENV_FILE="$WORK_DIR/.env.prod"
# The base file reads the services' env file from this variable.
export HEGEMONY_COMPOSE_ENV_FILE="$ENV_FILE"

FILES=(
  -f "$COMPOSE_DIR/docker-compose.prod.yml"
  -f "$COMPOSE_DIR/docker-compose.auth.yml"
  -f "$COMPOSE_DIR/docker-compose.dind.yml"
)
for extra in ${HEGEMONY_AUTH_CHECK_EXTRA_FILES:-}; do
  FILES+=(-f "$extra")
done

# The example only mentions KC_HOSTNAME in a comment, so with-env-file.sh
# would let a value exported in the caller's shell through, and the check
# would no longer test the example. A value the example sets still wins.
unset KC_HOSTNAME

compose() {
  bash "$COMPOSE_DIR/with-env-file.sh" "$ENV_FILE" \
    docker compose -p "$PROJECT" "${FILES[@]}" --env-file "$ENV_FILE" "$@"
}

# One check at a time per host: the project name and subnet are fixed, and
# self-hosted runners share a Docker daemon, so a second run would take down
# the first one's containers. flock is part of util-linux; where it is missing
# (macOS) the check runs without the lock.
if command -v flock >/dev/null 2>&1; then
  exec 9>"${TMPDIR:-/tmp}/hegemony-authcheck.lock"
  if ! flock -n 9; then
    echo "Another auth check is running on this host; waiting for it." >&2
    flock 9
  fi
fi

cleanup() {
  status=$?
  if [ "$status" -ne 0 ] && [ -f "$ENV_FILE" ]; then
    echo "--- keycloak log ---" >&2
    compose logs --no-color --tail=200 keycloak keycloak-init >&2 || true
  fi
  if [ -f "$ENV_FILE" ]; then
    # Not `down -v`: docker-compose.prod.yml gives shared-workspaces a fixed
    # name (hegemony-prod-shared-workspaces), so a project name does not
    # isolate it, and some Compose versions remove a declared volume by name
    # whatever project made it. On a host that runs the production stack that
    # would delete its workspaces. Remove only the volumes this project made.
    compose down --remove-orphans >/dev/null 2>&1 || true
    docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT" |
      while read -r volume; do
        docker volume rm "$volume" >/dev/null 2>&1 || true
      done
  fi
  rm -rf "$WORK_DIR"
  exit "$status"
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# The value a setting has in the env file.
setting() {
  sed -n "s|^$1=||p" "$ENV_FILE" | tail -n 1
}

# Fill what the example leaves empty. Every other setting, the Keycloak ones
# above all, stays as the example ships it. The image tag only has to render:
# no Hegemony image is pulled or started.
secret() { openssl rand -hex 24; }
pg="$(secret)"
sed \
  -e "s|^HEGEMONY_IMAGE_TAG=$|HEGEMONY_IMAGE_TAG=auth-check|" \
  -e "s|^POSTGRES_PASSWORD=$|POSTGRES_PASSWORD=$pg|" \
  -e "s|^HEGEMONY_DATABASE_URL=$|HEGEMONY_DATABASE_URL=postgresql+asyncpg://hegemony:$pg@postgres-app:5432/hegemony|" \
  -e "s|^TEMPORAL_DB_PASSWORD=$|TEMPORAL_DB_PASSWORD=$(secret)|" \
  -e "s|^HEGEMONY_SANDBOX_TOKEN=$|HEGEMONY_SANDBOX_TOKEN=$(secret)|" \
  -e "s|^KEYCLOAK_ADMIN=$|KEYCLOAK_ADMIN=auth-check-admin|" \
  -e "s|^KEYCLOAK_ADMIN_PASSWORD=$|KEYCLOAK_ADMIN_PASSWORD=$(secret)|" \
  -e "s|^KEYCLOAK_DB_PASSWORD=$|KEYCLOAK_DB_PASSWORD=$(secret)|" \
  -e "s|^HEGEMONY_WORKER_CLIENT_SECRET=$|HEGEMONY_WORKER_CLIENT_SECRET=$(secret)|" \
  -e "s|^HEGEMONY_SCHEDULER_CLIENT_SECRET=$|HEGEMONY_SCHEDULER_CLIENT_SECRET=$(secret)|" \
  -e "s|^HEGEMONY_PAT_PEPPER=$|HEGEMONY_PAT_PEPPER=$(secret)|" \
  -e "s|^HEGEMONY_TF_STATE_ENCRYPTION_KEY=$|HEGEMONY_TF_STATE_ENCRYPTION_KEY=$(openssl rand -base64 32)|" \
  -e "s|^HEGEMONY_API_EXTERNAL_URL=$|HEGEMONY_API_EXTERNAL_URL=https://hegemony.example.com/api|" \
  "$COMPOSE_DIR/.env.prod.example" >"$ENV_FILE"
# Its own subnets and a random host port, so a stack already running on this
# host is left alone.
cat >>"$ENV_FILE" <<'EOF'
HEGEMONY_COMPOSE_SUBNET=172.28.109.0/24
HEGEMONY_COMPOSE_IP_RANGE=172.28.109.128/25
HEGEMONY_COMPOSE_GATEWAY=172.28.109.1
HEGEMONY_COMPOSE_SUBNET_V6=fd00:28:109::/64
HEGEMONY_COMPOSE_IP_RANGE_V6=fd00:28:109::1:0/112
HEGEMONY_COMPOSE_GATEWAY_V6=fd00:28:109::1
KEYCLOAK_PORT=0
EOF
chmod 600 "$ENV_FILE"

echo "Keycloak settings from .env.prod.example:"
for name in KEYCLOAK_START_MODE KC_HOSTNAME_STRICT KC_HOSTNAME \
  HEGEMONY_KEYCLOAK_ISSUER HEGEMONY_KEYCLOAK_PUBLIC_ISSUER; do
  echo "  $name=$(setting "$name")"
done

echo "1. Starting Keycloak (waiting up to ${TIMEOUT}s for /health/ready)"
compose up -d --wait --wait-timeout "$TIMEOUT" keycloak ||
  fail "Keycloak did not become healthy with the production example settings"
# The compose health check reads the same endpoint; ask it once more from the
# stack's network so the log shows the answer.
compose run --rm --no-deps -T --entrypoint curl keycloak-init \
  -fsS http://keycloak:9000/health/ready ||
  fail "Keycloak's /health/ready did not answer 200"
echo

echo "2. Running keycloak-init over http://keycloak:8081"
compose run --rm --no-deps -T keycloak-init || fail "keycloak-init failed"

# Runs curl on the stack's network and prints the response body.
stack_curl() {
  compose run --rm --no-deps -T --entrypoint curl keycloak-init -fsS "$@"
}

public_issuer="$(setting HEGEMONY_KEYCLOAK_PUBLIC_ISSUER)"
internal_issuer="$(setting HEGEMONY_KEYCLOAK_ISSUER)"

echo "3. Checking the issuer Keycloak names"
discovery="$(stack_curl "$internal_issuer/.well-known/openid-configuration")" ||
  fail "no discovery document at $internal_issuer"
issuer="$(printf '%s' "$discovery" | python3 -c 'import json,sys; print(json.load(sys.stdin)["issuer"])')"
echo "   issuer: $issuer"
[ "$issuer" = "$public_issuer" ] ||
  fail "Keycloak names $issuer, not HEGEMONY_KEYCLOAK_PUBLIC_ISSUER ($public_issuer)"

echo "4. Checking a worker's service token"
worker_id="$(setting HEGEMONY_WORKER_CLIENT_ID)"
token_response="$(stack_curl \
  -d grant_type=client_credentials \
  --data-urlencode "client_id=${worker_id:-hegemony-worker}" \
  --data-urlencode "client_secret=$(setting HEGEMONY_WORKER_CLIENT_SECRET)" \
  "$internal_issuer/protocol/openid-connect/token")" ||
  fail "the worker could not get a service token at $internal_issuer"
token_issuer="$(printf '%s' "$token_response" | python3 -c '
import base64, json, sys
payload = json.load(sys.stdin)["access_token"].split(".")[1]
payload += "=" * (-len(payload) % 4)
print(json.loads(base64.urlsafe_b64decode(payload))["iss"])
')"
echo "   token issuer: $token_issuer"
case "$token_issuer" in
  "$internal_issuer" | "$public_issuer") ;;
  *) fail "the API accepts $internal_issuer or $public_issuer, not $token_issuer" ;;
esac

echo "OK: Keycloak starts with the production example settings."
