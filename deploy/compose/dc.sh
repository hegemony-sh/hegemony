#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# Unified docker-compose wrapper for Hegemony.
#
# Environment variables:
#   ENV       dev|prod            (default: dev)
#   SERVICES  Comma-separated:    auth,s3,otel,logs,https,openbao-internal,prod-local
#             `logs` ships every container's log to a SIEM through the collector,
#             so it needs `otel` before it (docs/deployment/log-shipping.md).
#             Defaults by ENV: dev=auth,s3,otel,openbao-internal; prod=auth,s3,otel
#             Set to "core" for a minimal stack with no optional services; it
#             still carries the Docker-in-Docker sandbox, like every stack.
#   BUILD     Set to "local" to build from source instead of GHCR images (prod only).
#
# The Docker-in-Docker sandbox (docker-compose.dind.yml) is not an overlay you
# choose: it is the only daemon flow containers run on, so every invocation
# applies it (see docs/architecture/container-sandbox.md).
#
# Profiles:
#   `migrate` (profile "tools") and `temporal-ui` (profile "temporal-ui") are
#   never created by a plain `up`. Naming either explicitly on the command line
#   auto-enables its profile, so no --profile flag is needed to open one; a
#   teardown that must also remove them needs `--profile temporal-ui` BEFORE the
#   subcommand. The Temporal console authenticates nobody and is scoped to no
#   organization - see docs/operations/temporal-admin-access.md.
#
# Examples:
#   ENV=dev  ./dc.sh up -d                        # full dev stack
#   ENV=prod ./dc.sh up -d                        # full prod (GHCR images)
#   SERVICES=core ENV=dev ./dc.sh up -d           # minimal dev (base + sandbox)
#   SERVICES=auth,s3 ENV=prod ./dc.sh up -d       # prod + auth + s3 (no otel)
#   SERVICES=auth,https ENV=dev ./dc.sh up -d     # dev + Keycloak + HTTPS proxy
#   SERVICES=auth,s3,otel,logs ENV=prod ./dc.sh up -d  # prod + log shipping
#   SERVICES=auth,s3,otel,openbao-internal ENV=prod ./dc.sh up -d  # prod + bundled OpenBao
#   BUILD=local ENV=prod ./dc.sh up -d            # prod built from source
#   ENV=prod ./dc.sh run --rm --service-ports temporal-ui  # open the Temporal console
#   ENV=prod ./dc.sh --profile temporal-ui down   # tear down, console included
set -euo pipefail

ENV="${ENV:-dev}"
if [ -z "${SERVICES:-}" ]; then
  if [ "$ENV" = "dev" ]; then
    SERVICES="auth,s3,otel,openbao-internal"
  else
    SERVICES="auth,s3,otel"
  fi
fi
BUILD="${BUILD:-}"

# Validate ENV
case "$ENV" in
  dev|prod) ;;
  *) echo "ERROR: ENV must be 'dev' or 'prod' (got: '$ENV')" >&2; exit 1 ;;
esac

FILES="-f ./docker-compose.${ENV}.yml"
PROD_LOCAL_ADDED=0
OTEL_ADDED=0
# Which file in ./logging/ every service takes its logging from: fluentd
# sends each line to the logs overlay's collector, json-file keeps it local.
LOG_DRIVER=json-file

# The bundled OpenBao's dev-only settings (its web UI) ride with the overlay in a
# companion file rather than in docker-compose.dev.yml: the base file is also
# rendered without the overlay, and an `openbao` entry there declares a service
# that nothing gives an image. The compose Taskfile's OVERLAY_FLAGS does the same.
OPENBAO_FILES="-f ./docker-compose.openbao-internal.yml"
if [ "$ENV" = "dev" ]; then
  OPENBAO_FILES="$OPENBAO_FILES -f ./docker-compose.openbao-internal-dev.yml"
fi

if [ "$SERVICES" != "core" ]; then
  for svc in $(echo "$SERVICES" | tr ',' ' '); do
    case "$svc" in
      auth) FILES="$FILES -f ./docker-compose.auth.yml" ;;
      s3)   FILES="$FILES -f ./docker-compose.s3.yml" ;;
      otel) FILES="$FILES -f ./docker-compose.otel.yml"; OTEL_ADDED=1 ;;
      # Log shipping adds to the collector the otel overlay defines, so it
      # has to come after it.
      logs)
        if [ "$OTEL_ADDED" -ne 1 ]; then
          echo "The logs overlay needs otel before it in SERVICES (e.g. SERVICES=otel,logs)" >&2; exit 1
        fi
        FILES="$FILES -f ./docker-compose.logs.yml"; LOG_DRIVER=fluentd ;;
      https) FILES="$FILES -f ./docker-compose.https.yml" ;;
      registry) FILES="$FILES -f ./docker-compose.registry.yml" ;;
      openbao-internal) FILES="$FILES $OPENBAO_FILES" ;;
      prod-local) FILES="$FILES -f ./docker-compose.prod-local.yml"; PROD_LOCAL_ADDED=1 ;;
      *)    echo "Unknown service overlay: $svc (valid: auth, s3, otel, logs, https, registry, openbao-internal, prod-local)" >&2; exit 1 ;;
    esac
  done
fi

if [ "$ENV" = "prod" ] && [ "$BUILD" = "local" ] && [ "$PROD_LOCAL_ADDED" -eq 0 ]; then
  FILES="$FILES -f ./docker-compose.prod-local.yml"
fi

# The sandbox is mandatory, so it sits outside the `core` gate, after every
# SERVICES overlay and before EXTRA_FILES so those can still layer on top of
# it. It is what gives the worker HEGEMONY_CONTAINER_DOCKER_HOST: a stack
# rendered without it has no flow-container daemon, and the worker refuses to
# start rather than run flow containers anywhere else.
FILES="$FILES -f ./docker-compose.dind.yml"

# Append any extra compose files (e.g. EXTRA_FILES="-f ./docker-compose.otel.yml").
# Their relative paths are relative to the directory dc.sh runs in, like the
# files above, which is why it has to run from deploy/compose.
#
# A caller that applied the sandbox through EXTRA_FILES, as the design doc
# suggested before it had a name, would now apply it twice. Compose merges the
# two ipam blocks into one that lost its IPv4 pool while dind still asks for a
# fixed IPv4 address, and `config` accepts that, so it only breaks at `up`.
# So a file operand that is the sandbox file is dropped with a warning, which
# keeps it applied exactly once, above. Whether it
# is that file is asked of the filesystem (`-ef`), not read off its name: that
# catches every spelling compose accepts (`-f FILE`, `--file FILE`,
# `--file=FILE`, `-fFILE`, `-f=FILE`) and every path to the file (relative,
# absolute or through `..`), and it keeps a different file that happens to
# share the name, such as an overlay of the same name in another directory.
# A path that does not exist is passed on for compose to report.
#
# In dev, an operand that is the openbao-internal overlay gets
# docker-compose.openbao-internal-dev.yml right after it, as the overlay does
# through SERVICES, unless the stack already has that file. The OpenBao UI is
# switched on there, so without it OpenBao named here would come up without
# the UI a dev stack has always had.
extra_file() {
  # $1 is the operand as the caller spelled it, $2 the path it names.
  if [ "$2" -ef ./docker-compose.dind.yml ]; then
    echo "WARNING: EXTRA_FILES naming docker-compose.dind.yml is ignored; the Docker-in-Docker sandbox is always applied." >&2
    return
  fi
  EXTRA="$EXTRA $1"
  if [ "$ENV" = "dev" ] && [ "$2" -ef ./docker-compose.openbao-internal.yml ]; then
    case " $FILES$EXTRA " in
      *" -f ./docker-compose.openbao-internal-dev.yml "*) ;;
      *) EXTRA="$EXTRA -f ./docker-compose.openbao-internal-dev.yml" ;;
    esac
  fi
}

if [ -n "${EXTRA_FILES:-}" ]; then
  EXTRA=""
  FLAG=""
  # Word splitting is the point: EXTRA_FILES is a flag list, split the same way
  # the exec below splits $FILES.
  # shellcheck disable=SC2086
  for word in $EXTRA_FILES; do
    if [ -n "$FLAG" ]; then
      extra_file "$FLAG $word" "$word"
      FLAG=""
      continue
    fi
    case "$word" in
      -f|--file) FLAG="$word" ;;
      --file=*) extra_file "$word" "${word#--file=}" ;;
      -f=*) extra_file "$word" "${word#-f=}" ;;
      -f?*) extra_file "$word" "${word#-f}" ;;
      *) EXTRA="$EXTRA $word" ;;
    esac
  done
  # A trailing flag with no file after it is passed on for compose to reject.
  FILES="$FILES$EXTRA${FLAG:+ $FLAG}"
fi

# The logging follows SERVICES, never the env file: an env file that picked
# json-file under the logs overlay would ship nothing and say nothing.
# with-env-file.sh itself says whether the file sets it: the name is gone from
# the environment it hands on exactly when the file wins, in every form the
# file can spell it.
export HEGEMONY_LOG_DRIVER="$LOG_DRIVER"
if ! bash ./with-env-file.sh "./.env.${ENV}" bash -c '[ -n "${HEGEMONY_LOG_DRIVER+set}" ]'; then
  echo "Remove HEGEMONY_LOG_DRIVER from .env.${ENV}: SERVICES sets it (logs ships, otherwise json-file)" >&2; exit 1
fi

# Through with-env-file.sh, so a setting the env file holds comes from the file
# even when the calling shell exports a variable of the same name.
# shellcheck disable=SC2086
exec bash ./with-env-file.sh "./.env.${ENV}" docker compose $FILES --env-file "./.env.${ENV}" "$@"
