#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Start, inspect and remove the throwaway stack the load tests run against.
#
#   scripts/perf/stack.sh up      # write the env file if missing, build or pull, migrate, start
#   scripts/perf/stack.sh ps|logs|stats
#   scripts/perf/stack.sh down    # remove the stack and its volumes
#   scripts/perf/stack.sh compose ARG...  # any other docker compose command
#
# It is the prod base file with the perf overlay (API on loopback, worker
# replica count) and the mandatory sandbox, under its own Compose project, with
# its own env file. It never reads or writes deploy/compose/.env.prod.
#
# Environment:
#   HEGEMONY_PERF_DIR        where the env file lives (default: .perf in the repo)
#   HEGEMONY_PERF_IMAGE_TAG  run published GHCR images of this release (e.g. 1.0.3)
#                            instead of building this checkout
#   HEGEMONY_PERF_WORKERS    worker replicas (default 2)
#   HEGEMONY_PERF_API_WORKERS  API server processes (default 1)
#   HEGEMONY_PERF_API_PORT   loopback port for the API (default 18000)
#   HEGEMONY_PERF_EXTRA_FILES  more compose files to apply last, space-separated
#                            (e.g. deploy/compose/docker-compose.otel.yml)
#   HEGEMONY_PERF_PROJECT    Compose project name (default hegemony-perf); the flow
#                            end-to-end tests (scripts/e2e/run_flows.py) run their
#                            own stack under another name next to this one
#
# The stack runs with authentication off, so it is for a disposable machine
# (a CI runner, a laptop) only. See docs/development/performance-testing.md.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_DIR="$REPO_ROOT/deploy/compose"
PERF_DIR="${HEGEMONY_PERF_DIR:-$REPO_ROOT/.perf}"
# Compose reads the env file from deploy/compose, so a relative path must be
# made absolute here, where it was meant.
case "$PERF_DIR" in /*) ;; *) PERF_DIR="$PWD/$PERF_DIR" ;; esac
ENV_FILE="$PERF_DIR/.env.perf"
PROJECT="${HEGEMONY_PERF_PROJECT:-hegemony-perf}"
export HEGEMONY_PERF_WORKERS="${HEGEMONY_PERF_WORKERS:-2}"
export HEGEMONY_PERF_API_WORKERS="${HEGEMONY_PERF_API_WORKERS:-1}"
case "$HEGEMONY_PERF_API_WORKERS" in
  '' | *[!0-9]*)
    echo "HEGEMONY_PERF_API_WORKERS must be a whole number from 1 to 64" >&2
    exit 2
    ;;
esac
# Drop leading zeros as text before any arithmetic: Bash takes a leading zero
# as octal (08 fails, 010 is 8) and wraps a number too long for 64 bits.
api_workers="${HEGEMONY_PERF_API_WORKERS#"${HEGEMONY_PERF_API_WORKERS%%[!0]*}"}"
if [ -z "$api_workers" ] || [ "${#api_workers}" -gt 2 ] || [ "$api_workers" -gt 64 ]; then
  echo "HEGEMONY_PERF_API_WORKERS must be a whole number from 1 to 64" >&2
  exit 2
fi
export HEGEMONY_PERF_API_WORKERS="$api_workers"
# Each API process keeps up to 51 database connections (pool 20, overflow 30
# and the extension listener); leave room for migrations and psql on top.
export HEGEMONY_PERF_PG_MAX_CONNECTIONS=$((HEGEMONY_PERF_API_WORKERS * 51 + 50))
export HEGEMONY_PERF_API_PORT="${HEGEMONY_PERF_API_PORT:-18000}"
# The base file reads the services' env file from this variable.
export HEGEMONY_COMPOSE_ENV_FILE="$ENV_FILE"

FILES=(-f "$COMPOSE_DIR/docker-compose.prod.yml")
if [ -z "${HEGEMONY_PERF_IMAGE_TAG:-}" ]; then
  FILES+=(-f "$COMPOSE_DIR/docker-compose.prod-local.yml")
fi
FILES+=(-f "$COMPOSE_DIR/docker-compose.dind.yml" -f "$COMPOSE_DIR/docker-compose.perf.yml")
for extra in ${HEGEMONY_PERF_EXTRA_FILES:-}; do
  FILES+=(-f "$extra")
done

# The services a load test needs. The UI and the scheduler stay down: the
# driver calls the API directly and starts runs by hand.
SERVICES=(api worker)

compose() {
  bash "$COMPOSE_DIR/with-env-file.sh" "$ENV_FILE" \
    docker compose -p "$PROJECT" "${FILES[@]}" --env-file "$ENV_FILE" "$@"
}

# Fill the prod example with fresh random secrets. The environment is not
# named prod, so authentication may be off; everything else keeps its
# production default, which is what the numbers should describe.
write_env() {
  mkdir -p "$PERF_DIR"
  chmod 700 "$PERF_DIR"
  local tag="${HEGEMONY_PERF_IMAGE_TAG:-perf-local}"
  local pg
  pg="$(openssl rand -hex 16)"
  local tmp="$ENV_FILE.tmp"
  sed \
    -e "s|^HEGEMONY_IMAGE_TAG=.*|HEGEMONY_IMAGE_TAG=$tag|" \
    -e "s|^HEGEMONY_ENVIRONMENT=.*|HEGEMONY_ENVIRONMENT=perf|" \
    -e "s|^HEGEMONY_AUTH_DISABLED=.*|HEGEMONY_AUTH_DISABLED=true|" \
    -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$pg|" \
    -e "s|^HEGEMONY_DATABASE_URL=.*|HEGEMONY_DATABASE_URL=postgresql+asyncpg://hegemony:$pg@postgres-app:5432/hegemony|" \
    -e "s|^TEMPORAL_DB_PASSWORD=.*|TEMPORAL_DB_PASSWORD=$(openssl rand -hex 16)|" \
    -e "s|^HEGEMONY_SANDBOX_TOKEN=.*|HEGEMONY_SANDBOX_TOKEN=$(openssl rand -hex 32)|" \
    -e "s|^HEGEMONY_PAT_PEPPER=.*|HEGEMONY_PAT_PEPPER=$(openssl rand -hex 32)|" \
    -e "s|^HEGEMONY_TF_STATE_ENCRYPTION_KEY=.*|HEGEMONY_TF_STATE_ENCRYPTION_KEY=$(openssl rand -base64 32)|" \
    -e "s|^OTEL_EXPORTER_OTLP_ENDPOINT=.*|OTEL_EXPORTER_OTLP_ENDPOINT=|" \
    -e "s|^OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=.*|OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=|" \
    -e "s|^HEGEMONY_API_EXTERNAL_URL=.*|HEGEMONY_API_EXTERNAL_URL=http://127.0.0.1:$HEGEMONY_PERF_API_PORT|" \
    "$COMPOSE_DIR/.env.prod.example" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
  echo "wrote $ENV_FILE (image tag $tag)"
}

cmd="${1:-}"
[ "$#" -eq 0 ] || shift
case "$cmd" in
  up)
    [ -f "$ENV_FILE" ] || write_env
    # The tag may differ from the one the env file was written with; keep
    # its secrets (the database already uses them) and refresh only the tag.
    # (No sed -i: BSD and GNU sed take it differently.)
    sed "s|^HEGEMONY_IMAGE_TAG=.*|HEGEMONY_IMAGE_TAG=${HEGEMONY_PERF_IMAGE_TAG:-perf-local}|" \
      "$ENV_FILE" >"$ENV_FILE.tmp"
    chmod 600 "$ENV_FILE.tmp"
    mv "$ENV_FILE.tmp" "$ENV_FILE"
    if [ -z "${HEGEMONY_PERF_IMAGE_TAG:-}" ]; then
      compose build "${SERVICES[@]}" egress-nflog
    else
      compose pull --quiet "${SERVICES[@]}" egress-nflog
    fi
    compose run --rm migrate
    compose up -d --wait --wait-timeout 600 "${SERVICES[@]}"
    echo "API: http://127.0.0.1:$HEGEMONY_PERF_API_PORT ($HEGEMONY_PERF_API_WORKERS API processes, $HEGEMONY_PERF_WORKERS worker replicas)"
    ;;
  down)
    compose down -v --remove-orphans
    ;;
  ps)
    compose ps -a
    ;;
  logs)
    compose logs --no-color "$@"
    ;;
  stats)
    # One snapshot of CPU and memory per container of this stack.
    # A read loop, not mapfile, which the Bash 3.2 of macOS lacks.
    ids=()
    while IFS= read -r id; do
      [ -z "$id" ] || ids+=("$id")
    done < <(compose ps -q)
    [ "${#ids[@]}" -gt 0 ] || { echo "the perf stack is not running" >&2; exit 1; }
    docker stats --no-stream --format '{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' "${ids[@]}"
    ;;
  compose)
    compose "$@"
    ;;
  *)
    echo "usage: $0 up|down|ps|logs|stats|compose ARG..." >&2
    exit 2
    ;;
esac
