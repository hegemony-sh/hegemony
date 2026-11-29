#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# objectstore-backup.sh — Backup/restore the bundled object store plus related app DB metadata.
#
# The store (Versity S3 Gateway, docker-compose.s3.yml) keeps one file per
# object under /data/<bucket>/<key> with the object metadata (ETag,
# Content-Type) in user.* extended attributes, so the archive is taken with
# GNU tar and --xattrs; busybox tar would silently drop the metadata. The
# data directory is either the objectstore-data named volume or the host path
# in HEGEMONY_S3_DATA_HOST_DIR — whichever the compose config resolves to.
#
# Compose runs through deploy/compose/dc.sh, which reads ENV, SERVICES, BUILD
# and EXTRA_FILES from the environment and falls back to its own defaults when
# they are unset. Run this with the values the stack was started with: it
# stops and restarts api, worker and scheduler, and compose recreates them
# from the files this run applies. EXTRA_FILES paths are relative to the
# compose directory, as they are for ./dc.sh. The stack must include the s3
# overlay, since the bundled store is the only one this backs up.
set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
COMPOSE_DIR="${COMPOSE_DIR:-$REPO_ROOT/deploy/compose}"

TARGET_ENV="${ENV:-dev}"
ACTION="${ACTION:-backup}"
DB_SCOPE="${DB_SCOPE:-storage}"
BACKUP_PATH="${BACKUP:-}"
BACKUP_DIR="${BACKUP_DIR:-}"
CONFIRM="${CONFIRM:-}"
QUIESCE="${QUIESCE:-true}"
USE_PRE_RESTORE_SNAPSHOT="${USE_PRE_RESTORE_SNAPSHOT:-true}"

case "$TARGET_ENV" in
  dev|prod) ;;
  *)
    echo "ENV must be 'dev' or 'prod' (got: $TARGET_ENV)" >&2
    exit 1
    ;;
esac

case "$ACTION" in
  backup|restore) ;;
  *)
    echo "ACTION must be 'backup' or 'restore' (got: $ACTION)" >&2
    exit 1
    ;;
esac

case "$DB_SCOPE" in
  storage|full) ;;
  *)
    echo "DB_SCOPE must be 'storage' or 'full' (got: $DB_SCOPE)" >&2
    exit 1
    ;;
esac

case "$QUIESCE" in
  true|false) ;;
  *)
    echo "QUIESCE must be 'true' or 'false' (got: $QUIESCE)" >&2
    exit 1
    ;;
esac

case "$USE_PRE_RESTORE_SNAPSHOT" in
  true|false) ;;
  *)
    echo "USE_PRE_RESTORE_SNAPSHOT must be 'true' or 'false' (got: $USE_PRE_RESTORE_SNAPSHOT)" >&2
    exit 1
    ;;
esac

if [ -z "$BACKUP_DIR" ]; then
  BACKUP_DIR="$REPO_ROOT/objectstore-backups"
fi

PROJECT="hegemony-$TARGET_ENV"
DB_VOLUME="${PROJECT}_postgres-app-data"
WRITER_SERVICES=(api worker scheduler)
# dc.sh, not a file list of this script's own: start_writers and the restore
# run `up -d` for api, worker and scheduler, and compose recreates them from
# the files it is given. A list naming only the base, s3 and the sandbox left
# out every other overlay the stack runs with, so the writers could come back
# without openbao-internal's setting, network and CA mount, or without the
# start-order dependencies auth and otel add. A list of its own would also
# have to follow every file dc.sh adds along with an overlay, as it adds
# docker-compose.openbao-internal-dev.yml with openbao-internal in dev. dc.sh
# also applies the mandatory sandbox file, so a worker recreated here keeps
# its flow-container daemon.
#
# dc.sh names its files and env file relative to the directory it runs in, so
# the command changes into the compose directory first. It is a command
# rather than a shell function because `timeout` has to be able to run it.
# Both hops exec, so what timeout signals is still the docker CLI, as it was
# with a list of our own, and stdin and stdout pass straight through for the
# dump and restore redirections.
export ENV="$TARGET_ENV"
# shellcheck disable=SC2016  # $1 and $@ belong to the inner shell.
COMPOSE_CMD=(bash -c 'cd "$1" && shift && exec bash ./dc.sh "$@"' dc.sh "$COMPOSE_DIR")
WRITER_COMPOSE_TIMEOUT_SECONDS=60
# GNU tar with xattr support; the Alpine/busybox tar has none. The image is
# operator-pulled for this script only and never conveyed by Hegemony.
TAR_HELPER_IMAGE="debian:bookworm-slim"
TAR_XATTR_FLAGS=(--xattrs --xattrs-include='user.*' --numeric-owner)
BACKUP_FORMAT="hegemony-storage-backup-v2"

mkdir -p "$BACKUP_DIR"
BACKUP_DIR=$(cd "$BACKUP_DIR" && pwd)
WORK_DIR=""
RESUME_WRITERS_ON_EXIT="false"
RUNNING_WRITERS_BEFORE_QUIESCE=()
PRE_RESTORE_DB_SNAPSHOT_PATH=""
# Resolved by resolve_objectstore_source: "volume" + docker volume name, or
# "bind" + absolute host path. Both are valid `docker run -v` sources.
OBJECTSTORE_SOURCE_TYPE=""
OBJECTSTORE_SOURCE=""

resolve_objectstore_source() {
  local config_json
  # Only stdout is the config. Warnings from dc.sh and compose go to stderr,
  # and captured with it they would land in front of the JSON and fail the
  # parse below, so they go to the terminal instead, as does the reason when
  # this fails.
  if ! config_json=$("${COMPOSE_CMD[@]}" config --format json); then
    echo "Failed to resolve the compose config for the $TARGET_ENV stack (see above)." >&2
    exit 1
  fi

  local resolved
  # 2>&1: the resolver reports its reason on stderr via sys.exit(message);
  # capturing only stdout would echo a blank line in its place below.
  # The embedded Python program must remain literal.
  # shellcheck disable=SC2016
  if ! resolved=$(printf '%s' "$config_json" | python3 -c '
import json
import os
import sys

cfg = json.load(sys.stdin)
service = cfg.get("services", {}).get("objectstore")
# The files are the ones the stack runs with, so a stack without the s3
# overlay has no bundled store to back up or restore. This is the first
# compose call either action makes, so it refuses before anything is stopped.
if service is None:
    sys.exit(
        "The stack has no \"objectstore\" service: SERVICES={} does not include s3. "
        "This script backs up and restores the bundled object store only, so run it "
        "with the SERVICES the stack was started with, which must include s3 (the dev "
        "and prod defaults do). Back up an external S3 service with its own tools.".format(
            os.environ.get("SERVICES") or "(unset)"
        )
    )
for mount in service.get("volumes", []):
    if not isinstance(mount, dict) or mount.get("target") != "/data":
        continue
    kind = mount.get("type")
    source = mount.get("source", "")
    if kind == "volume":
        declared = cfg.get("volumes", {}).get(source, {}) or {}
        # `docker compose config` records the project-prefixed name on the
        # volume; fall back to composing it the way compose does.
        name = declared.get("name") or "{}_{}".format(cfg.get("name"), source)
        print("volume\t" + name)
        sys.exit(0)
    if kind == "bind":
        print("bind\t" + source)
        sys.exit(0)
sys.exit("Compose service \"objectstore\" has no /data mount.")
' 2>&1); then
    echo "Could not resolve the object store data location from the compose config:" >&2
    echo "$resolved" >&2
    exit 1
  fi

  OBJECTSTORE_SOURCE_TYPE="${resolved%%$'\t'*}"
  OBJECTSTORE_SOURCE="${resolved#*$'\t'}"
  if [ -z "$OBJECTSTORE_SOURCE_TYPE" ] || [ -z "$OBJECTSTORE_SOURCE" ]; then
    echo "Could not resolve the object store data location from the compose config." >&2
    exit 1
  fi
}

ensure_tar_helper() {
  local version_output
  if ! version_output=$(docker run --rm "$TAR_HELPER_IMAGE" tar --version 2>&1); then
    echo "Could not run the tar helper image $TAR_HELPER_IMAGE (pull blocked? daemon down?):" >&2
    echo "$version_output" >&2
    exit 1
  fi
  # Not "head -n1": when the image is not cached yet, the docker CLI prints
  # "Unable to find image ... locally" and the pull progress to stderr first,
  # and that is captured above on purpose (for the failure diagnostics).
  if ! printf '%s\n' "$version_output" | grep -q '^tar (GNU tar)'; then
    echo "Helper image $TAR_HELPER_IMAGE does not provide GNU tar; extended attributes cannot be preserved." >&2
    printf '%s\n' "$version_output" | tail -n 5 >&2
    exit 1
  fi
}

run_writer_compose_command() {
  local description="$1"
  shift
  local output status

  set +e
  output=$(timeout "$WRITER_COMPOSE_TIMEOUT_SECONDS" "${COMPOSE_CMD[@]}" "$@" 2>&1)
  status=$?
  set -e

  if [ "$status" -eq 0 ]; then
    return 0
  fi

  if [ "$status" -eq 124 ]; then
    echo "Timed out while trying to ${description} after ${WRITER_COMPOSE_TIMEOUT_SECONDS}s." >&2
  else
    echo "Failed to ${description} (exit ${status})." >&2
  fi

  if [ -n "$output" ]; then
    echo "$output" >&2
  fi

  return "$status"
}

record_running_writers() {
  local services_output service

  if ! services_output=$("${COMPOSE_CMD[@]}" ps --services --status running 2>&1); then
    echo "Failed to inspect running writer services." >&2
    echo "$services_output" >&2
    exit 1
  fi

  RUNNING_WRITERS_BEFORE_QUIESCE=()
  while IFS= read -r service; do
    case "$service" in
      api|worker|scheduler)
        RUNNING_WRITERS_BEFORE_QUIESCE+=("$service")
        ;;
    esac
  done <<< "$services_output"
}

start_writers() {
  local services=("$@")

  if [ "${#services[@]}" -eq 0 ]; then
    services=("${WRITER_SERVICES[@]}")
  fi

  run_writer_compose_command "start writers: ${services[*]}" up -d "${services[@]}"
}

stop_writers() {
  run_writer_compose_command "stop writers" stop scheduler worker api
}

resume_recorded_writers() {
  if [ "${#RUNNING_WRITERS_BEFORE_QUIESCE[@]}" -eq 0 ]; then
    return 0
  fi

  start_writers "${RUNNING_WRITERS_BEFORE_QUIESCE[@]}"
}

wait_for_postgres() {
  local retries=0
  # shellcheck disable=SC2016
  until "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; do
    retries=$((retries + 1))
    if [ "$retries" -ge 30 ]; then
      echo "postgres-app did not become ready in time" >&2
      exit 1
    fi
    sleep 2
  done
}

create_pre_restore_db_snapshot() {
  local snapshot_scope="$1"

  if [ "$USE_PRE_RESTORE_SNAPSHOT" != "true" ]; then
    echo "WARNING: USE_PRE_RESTORE_SNAPSHOT=false; Postgres restore cannot be rolled back automatically" >&2
    PRE_RESTORE_DB_SNAPSHOT_PATH=""
    return 0
  fi

  PRE_RESTORE_DB_SNAPSHOT_PATH="$WORK_DIR/postgres-app-pre-restore.dump"
  rm -f "$PRE_RESTORE_DB_SNAPSHOT_PATH"

  if [ "$snapshot_scope" = "storage" ]; then
    echo "Creating pre-restore Postgres metadata snapshot: $PRE_RESTORE_DB_SNAPSHOT_PATH"
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_dump --format=custom --data-only --no-owner --no-acl --table=public.file_repositories --table=public.file_repository_folders --table=public.stored_files -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$PRE_RESTORE_DB_SNAPSHOT_PATH"
  else
    echo "Creating pre-restore full Postgres snapshot: $PRE_RESTORE_DB_SNAPSHOT_PATH"
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_dump --format=custom --no-owner --no-acl -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$PRE_RESTORE_DB_SNAPSHOT_PATH"
  fi
}

restore_database_dump() {
  local restore_db_scope="$1"
  local dump_path="$2"
  local source_label="$3"

  if [ "$restore_db_scope" = "storage" ]; then
    # migrate must run first to create the schema; pg_restore --data-only then loads data into it.
    echo "Ensuring app DB schema exists before restoring object store metadata from $source_label..."
    "${COMPOSE_CMD[@]}" run --rm migrate
    wait_for_postgres

    echo "Restoring object-store-related DB metadata tables from $source_label..."
    # TRUNCATE uses CASCADE so FK-dependent child rows are removed automatically;
    # the child-first order (stored_files, file_repository_folders, file_repositories) is acceptable.
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "TRUNCATE TABLE public.stored_files, public.file_repository_folders, public.file_repositories CASCADE;"'
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_restore --exit-on-error --single-transaction --data-only --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$dump_path"
    return 0
  fi

  echo "Recreating postgres-app database before restoring full backup from $source_label..."
  # shellcheck disable=SC2016
  "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '\''$POSTGRES_DB'\'' AND pid <> pg_backend_pid();" && psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\";" && psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE \"$POSTGRES_DB\" OWNER \"$POSTGRES_USER\";"'

  echo "Restoring full postgres-app database from $source_label..."
  # shellcheck disable=SC2016
  "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_restore --exit-on-error --single-transaction --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < "$dump_path"
}

rollback_database_snapshot() {
  local restore_db_scope="$1"
  local failure_reason="$2"

  if [ -z "$PRE_RESTORE_DB_SNAPSHOT_PATH" ] || [ ! -f "$PRE_RESTORE_DB_SNAPSHOT_PATH" ]; then
    echo "WARNING: $failure_reason, but no pre-restore Postgres snapshot is available for rollback." >&2
    return 1
  fi

  echo "Rolling back postgres-app from pre-restore snapshot after: $failure_reason" >&2
  if restore_database_dump "$restore_db_scope" "$PRE_RESTORE_DB_SNAPSHOT_PATH" "pre-restore snapshot"; then
    echo "Postgres rollback completed from: $PRE_RESTORE_DB_SNAPSHOT_PATH" >&2
    return 0
  fi

  echo "WARNING: failed to roll back postgres-app from $PRE_RESTORE_DB_SNAPSHOT_PATH" >&2
  return 1
}

cleanup() {
  local status=$?
  if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
    rm -rf "$WORK_DIR"
  fi
  if [ "$RESUME_WRITERS_ON_EXIT" = "true" ]; then
    if ! resume_recorded_writers; then
      echo "WARNING: failed to resume writer services during cleanup." >&2
    fi
  fi
  exit "$status"
}
trap cleanup EXIT

prepare_objectstore_source() {
  if [ "$OBJECTSTORE_SOURCE_TYPE" = "volume" ]; then
    if ! docker volume inspect "$OBJECTSTORE_SOURCE" >/dev/null 2>&1; then
      local create_output
      if ! create_output=$("${COMPOSE_CMD[@]}" create objectstore 2>&1); then
        echo "Failed to create compose service 'objectstore' for volume initialization." >&2
        echo "$create_output" >&2
        exit 1
      fi
    fi
    return 0
  fi
  if [ ! -d "$OBJECTSTORE_SOURCE" ]; then
    echo "Creating object store data directory: $OBJECTSTORE_SOURCE"
    if ! mkdir -p "$OBJECTSTORE_SOURCE"; then
      echo "Could not create $OBJECTSTORE_SOURCE (HEGEMONY_S3_DATA_HOST_DIR). Mount the disk and create the directory, then re-run." >&2
      exit 1
    fi
  fi
  # The restore writes as root inside the helper container (the gateway runs
  # as root too, so the directory is usually root-owned), so probe writability
  # the same way rather than as the operator's own user.
  if ! docker run --rm -v "$OBJECTSTORE_SOURCE:/data" "$TAR_HELPER_IMAGE" \
      sh -c 'touch /data/.hegemony-restore-probe && rm -f /data/.hegemony-restore-probe' >/dev/null 2>&1; then
    echo "Object store data directory is not writable from a container (read-only mount?): $OBJECTSTORE_SOURCE" >&2
    exit 1
  fi
}

ensure_objectstore_source_exists() {
  if [ "$OBJECTSTORE_SOURCE_TYPE" = "volume" ]; then
    if ! docker volume inspect "$OBJECTSTORE_SOURCE" >/dev/null 2>&1; then
      echo "Docker volume not found: $OBJECTSTORE_SOURCE" >&2
      echo "Start the $TARGET_ENV stack with the s3 overlay before backing up the object store." >&2
      exit 1
    fi
  elif [ ! -d "$OBJECTSTORE_SOURCE" ]; then
    echo "Object store data directory not found: $OBJECTSTORE_SOURCE (HEGEMONY_S3_DATA_HOST_DIR)" >&2
    exit 1
  fi
}

backup_storage() {
  if ! docker volume inspect "$DB_VOLUME" >/dev/null 2>&1; then
    echo "Docker volume not found: $DB_VOLUME" >&2
    echo "Start the $TARGET_ENV stack before backing up the app database." >&2
    exit 1
  fi

  resolve_objectstore_source
  ensure_objectstore_source_exists
  ensure_tar_helper

  "${COMPOSE_CMD[@]}" up -d postgres-app objectstore >/dev/null
  wait_for_postgres

  if [ "$QUIESCE" = "true" ]; then
    record_running_writers
    echo "Stopping app writers during backup for DB/Object consistency..."
    if [ "${#RUNNING_WRITERS_BEFORE_QUIESCE[@]}" -gt 0 ]; then
      RESUME_WRITERS_ON_EXIT="true"
    fi
    stop_writers
  fi

  local timestamp backup_name
  timestamp=$(date -u +%Y%m%dT%H%M%SZ)
  backup_name="hegemony-storage-${TARGET_ENV}-${timestamp}.tar.gz"
  BACKUP_PATH="${BACKUP_DIR}/${backup_name}"
  WORK_DIR=$(mktemp -d "${BACKUP_DIR}/.storage-${TARGET_ENV}-${timestamp}.XXXXXX")

  {
    printf 'format=%s\n' "$BACKUP_FORMAT"
    printf 'env=%s\n' "$TARGET_ENV"
    printf 'created_utc=%s\n' "$timestamp"
    printf '%s\n' 'components=postgres-app,objectstore-data'
    printf 'db_scope=%s\n' "$DB_SCOPE"
    if [ "$DB_SCOPE" = "storage" ]; then
      printf '%s\n' 'db_tables=file_repositories,file_repository_folders,stored_files'
    else
      printf '%s\n' 'db_tables=*'
    fi
    printf '%s\n' 'db_service=postgres-app'
    printf 'objectstore_source_type=%s\n' "$OBJECTSTORE_SOURCE_TYPE"
    printf 'objectstore_source=%s\n' "$OBJECTSTORE_SOURCE"
  } > "$WORK_DIR/manifest.env"

  if [ "$DB_SCOPE" = "storage" ]; then
    echo "Dumping object-store-related DB metadata tables to backup bundle..."
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_dump --format=custom --data-only --no-owner --no-acl --table=public.file_repositories --table=public.file_repository_folders --table=public.stored_files -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$WORK_DIR/postgres-app.dump"
  else
    echo "Dumping full postgres-app database to backup bundle..."
    # shellcheck disable=SC2016
    "${COMPOSE_CMD[@]}" exec -T postgres-app sh -c 'pg_dump --format=custom --no-owner --no-acl -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$WORK_DIR/postgres-app.dump"
  fi

  echo "Archiving object store data ($OBJECTSTORE_SOURCE_TYPE $OBJECTSTORE_SOURCE) into backup bundle..."
  docker run --rm \
    -v "$OBJECTSTORE_SOURCE:/data:ro" \
    -v "$WORK_DIR:/work" \
    "$TAR_HELPER_IMAGE" \
    tar "${TAR_XATTR_FLAGS[@]}" -C /data -czf /work/objectstore-data.tar.gz .

  tar -C "$WORK_DIR" -czf "$BACKUP_PATH" manifest.env postgres-app.dump objectstore-data.tar.gz

  if [ "$RESUME_WRITERS_ON_EXIT" = "true" ]; then
    resume_recorded_writers
    RESUME_WRITERS_ON_EXIT="false"
    RUNNING_WRITERS_BEFORE_QUIESCE=()
  fi

  echo "Object store + $DB_SCOPE DB backup written to: $BACKUP_PATH"
}

restore_storage() {
  if [ "$CONFIRM" != "restore" ]; then
    echo "Restore overwrites the object store data and either storage metadata tables or the full app DB, depending on the bundle scope." >&2
    echo "Re-run with CONFIRM=restore to continue." >&2
    exit 1
  fi

  if [ -z "$BACKUP_PATH" ]; then
    local latest_backup=""
    while IFS= read -r -d '' candidate; do
      if [ -z "$latest_backup" ] || [ "$candidate" -nt "$latest_backup" ]; then
        latest_backup="$candidate"
      fi
    done < <(find "$BACKUP_DIR" -maxdepth 1 -type f -name "hegemony-storage-${TARGET_ENV}-*.tar.gz" -print0)
    BACKUP_PATH="$latest_backup"
  fi

  if [ -z "$BACKUP_PATH" ]; then
    echo "No bundled backup found in $BACKUP_DIR. Pass BACKUP=/path/to/hegemony-storage-${TARGET_ENV}-*.tar.gz." >&2
    exit 1
  fi

  if [ ! -f "$BACKUP_PATH" ]; then
    echo "Backup file not found: $BACKUP_PATH" >&2
    exit 1
  fi

  BACKUP_PATH=$(cd "$(dirname "$BACKUP_PATH")" && pwd)/$(basename "$BACKUP_PATH")
  local timestamp restore_db_scope backup_env
  timestamp=$(date -u +%Y%m%dT%H%M%SZ)
  WORK_DIR=$(mktemp -d "${BACKUP_DIR}/.restore-${TARGET_ENV}-${timestamp}.XXXXXX")

  if ! tar -tzf "$BACKUP_PATH" manifest.env postgres-app.dump objectstore-data.tar.gz >/dev/null 2>&1; then
    echo "Backup is not a bundled app DB + object store backup: $BACKUP_PATH" >&2
    echo "Bundles from the MinIO era (minio-data.tar.gz) hold a different on-disk format and cannot be restored here." >&2
    exit 1
  fi

  tar -C "$WORK_DIR" -xzf "$BACKUP_PATH" manifest.env postgres-app.dump objectstore-data.tar.gz
  if ! grep -q "^format=${BACKUP_FORMAT}\$" "$WORK_DIR/manifest.env"; then
    echo "Unsupported backup format in: $BACKUP_PATH (expected $BACKUP_FORMAT)" >&2
    exit 1
  fi

  resolve_objectstore_source
  ensure_tar_helper

  backup_env=$(grep '^env=' "$WORK_DIR/manifest.env" | tail -n 1 | cut -d= -f2- || true)
  if [ -n "$backup_env" ] && [ "$backup_env" != "$TARGET_ENV" ]; then
    echo "Backup environment '$backup_env' does not match requested ENV '$TARGET_ENV': $BACKUP_PATH" >&2
    exit 1
  fi

  restore_db_scope=$(grep '^db_scope=' "$WORK_DIR/manifest.env" | tail -n 1 | cut -d= -f2- || true)
  if [ -z "$restore_db_scope" ]; then
    restore_db_scope="full"
  fi
  case "$restore_db_scope" in
    storage|full) ;;
    *)
      echo "Unsupported DB scope in backup manifest: $restore_db_scope" >&2
      exit 1
      ;;
  esac

  record_running_writers
  if [ "${#RUNNING_WRITERS_BEFORE_QUIESCE[@]}" -gt 0 ]; then
    RESUME_WRITERS_ON_EXIT="true"
  fi

  echo "Stopping app writers and the object store before restore..."
  run_writer_compose_command "stop writers and the object store before restore" stop scheduler worker api objectstore

  # Make sure the data location exists BEFORE the database is touched: a
  # host directory that cannot be created (missing disk, read-only mount)
  # must fail here, while nothing has changed yet, not after the DB restore.
  prepare_objectstore_source

  "${COMPOSE_CMD[@]}" up -d postgres-app >/dev/null
  wait_for_postgres

  create_pre_restore_db_snapshot "$restore_db_scope"

  if ! restore_database_dump "$restore_db_scope" "$WORK_DIR/postgres-app.dump" "backup bundle at $BACKUP_PATH"; then
    rollback_database_snapshot "$restore_db_scope" "database restore failure for $BACKUP_PATH" || true
    exit 1
  fi

  echo "Restoring object store data ($OBJECTSTORE_SOURCE_TYPE $OBJECTSTORE_SOURCE) from backup bundle..."
  # This restore is destructive after a pre-restore snapshot is created in WORK_DIR.
  # If deletion or extraction fails, the previous contents are restored before exiting.
  if ! docker run --rm \
    -v "$OBJECTSTORE_SOURCE:/data" \
    -v "$WORK_DIR:/work" \
    -e RESTORE_TIMESTAMP="$timestamp" \
    -e USE_PRE_RESTORE_SNAPSHOT="$USE_PRE_RESTORE_SNAPSHOT" \
    "$TAR_HELPER_IMAGE" \
    bash -c '
      set -eu
      xattr_flags=(--xattrs --xattrs-include="user.*" --numeric-owner)
      pre_restore="/work/objectstore-pre-restore-${RESTORE_TIMESTAMP}.tar.gz"

      if [ "$USE_PRE_RESTORE_SNAPSHOT" = "true" ]; then
        echo "Creating pre-restore object store snapshot: $pre_restore"
        tar "${xattr_flags[@]}" -C /data -czf "$pre_restore" .
      else
        echo "WARNING: USE_PRE_RESTORE_SNAPSHOT=false; object store restore cannot be rolled back automatically" >&2
      fi

      # GNU tar exits 0 when it could not set an extended attribute (it only
      # warns), so a target filesystem without user xattrs would "succeed"
      # and silently lose every ETag and Content-Type. Treat those warnings
      # as a failed restore, which rolls the previous contents back below.
      tar_stderr="/work/objectstore-restore-${RESTORE_TIMESTAMP}.stderr"
      restore_ok=true
      if ! (find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} \; && tar "${xattr_flags[@]}" -C /data -xzf /work/objectstore-data.tar.gz 2>"$tar_stderr"); then
        restore_ok=false
      elif grep -qiE "cannot set|extended attribute|xattr" "$tar_stderr"; then
        echo "tar could not restore extended attributes; does the target filesystem support user xattrs?" >&2
        restore_ok=false
      fi
      if [ -s "$tar_stderr" ]; then
        cat "$tar_stderr" >&2
      fi
      rm -f "$tar_stderr"
      if [ "$restore_ok" != "true" ]; then
        if [ "$USE_PRE_RESTORE_SNAPSHOT" = "true" ] && [ -f "$pre_restore" ]; then
          echo "Object store restore failed; restoring previous contents from $pre_restore" >&2
          find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} \; || true
          tar "${xattr_flags[@]}" -C /data -xzf "$pre_restore"
        else
          echo "Object store restore failed and no pre-restore snapshot is available" >&2
        fi
        exit 1
      fi

      if [ "$USE_PRE_RESTORE_SNAPSHOT" = "true" ]; then
        rm -f "$pre_restore"
      fi
    '; then
    rollback_database_snapshot "$restore_db_scope" "object store restore failure for $BACKUP_PATH" || true
    exit 1
  fi

  local restore_services=(objectstore)
  if [ "${#RUNNING_WRITERS_BEFORE_QUIESCE[@]}" -gt 0 ]; then
    restore_services+=("${RUNNING_WRITERS_BEFORE_QUIESCE[@]}")
  fi

  "${COMPOSE_CMD[@]}" up -d "${restore_services[@]}"
  RESUME_WRITERS_ON_EXIT="false"
  RUNNING_WRITERS_BEFORE_QUIESCE=()

  # Then wait for health where the compose plugin can (--wait-timeout needs
  # Compose >= 2.17), so "restored" means the restored data is being served,
  # not merely that containers were asked to start. The services are already
  # started above, so an unavailable wait is only noted; a wait that FAILS is
  # an exit code of 1, because an automated restore must not read a store
  # that is not serving (or writers that did not come back) as success.
  local services_healthy="true"
  if "${COMPOSE_CMD[@]}" up --help 2>/dev/null | grep -q -- '--wait-timeout'; then
    if ! "${COMPOSE_CMD[@]}" up -d --wait --wait-timeout 180 "${restore_services[@]}"; then
      services_healthy="false"
    fi
  else
    echo "Note: this Docker Compose plugin predates 'up --wait-timeout'; not waiting for the services to report healthy." >&2
  fi

  echo "Object store + $restore_db_scope DB restored from: $BACKUP_PATH"
  if [ "$services_healthy" != "true" ]; then
    echo "ERROR: the data was restored, but the services did not report healthy within 180s; check 'docker compose ps' and the objectstore logs." >&2
    exit 1
  fi
}

case "$ACTION" in
  backup) backup_storage ;;
  restore) restore_storage ;;
esac
