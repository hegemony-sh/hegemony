<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/operations/backup-and-restore.md (transformed for the in-app Help drawer).
-->

# Backup and Restore

This page lists what a Compose deployment keeps, what to back up, and the
order to restore it in. It is an outline, not a full runbook: adapt it to
your stack's overlays and your own backup tooling, and restore a backup on
another host at least once before you rely on it.

## What holds state

| Where | What it holds | Back it up? |
| --- | --- | --- |
| `postgres-app-data` volume | The application database: flows, runs and their events, inventory, settings, the audit log | Yes |
| Object store data (`objectstore-data` volume, or `HEGEMONY_S3_DATA_HOST_DIR`) | Files in file repositories, run artifacts | Yes, with the application database |
| `.env.prod` in `deploy/compose/`, and any secret files it names | Configuration and keys: `HEGEMONY_TF_STATE_ENCRYPTION_KEY`, `HEGEMONY_PAT_PEPPER`, the database passwords | Yes, kept as a secret |
| `postgres-keycloak-data` volume (`auth` overlay) | Users, passwords, one-time code enrolments, client secrets | Yes |
| `openbao-data`, `openbao-seal`, `openbao-bootstrap-creds` and `openbao-recovery` volumes (`openbao-internal` overlay) | Secrets stored in the bundled OpenBao and the keys that wrap Terraform state; the seal key that decrypts them; the bootstrap login that `openbao-init` needs once the initial root token is revoked; the recovery keys | Yes, together, with OpenBao stopped |
| `postgres-temporal-data` volume | Workflow state of runs in progress, and Temporal's own history | Optional: only runs in progress need it |
| Everything else (`dind-data`, the workspace volumes, `objectstore-iam`, `registry-meta`, `caddy-data`, the other `openbao-*` volumes) | Caches, scratch space and data the stack makes again at start | No |

An external PostgreSQL, S3 service, Keycloak or Vault follows its own backup
procedure instead. Keep those backups as long as the database backups that
need them.

## Take a backup

Run the commands from the repository root, with the `SERVICES` the stack was
started with (the production default is `auth,s3,otel`). The dumps hold
secrets, so write them to a new directory only you can read:

```bash
umask 077
mkdir -m 700 hegemony-backup
```

`mkdir` stops if the directory already exists: move an older backup off the
host first, so that every dump is a new file only you can read.

1. **Stop the API, worker and scheduler**, so that runs do not move on
   between the parts of the backup. The bundled task in step 2 leaves them
   stopped when they were stopped before it ran:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh stop api worker scheduler)
   ```

2. **Application database and object store**, in one consistent bundle:

   ```bash
   ACTION=backup ENV=prod DB_SCOPE=full task compose:objectstore
   ```

   `DB_SCOPE=full` dumps the whole application database; without it the
   bundle holds only the tables that describe stored files. The bundle is
   written to `objectstore-backups/`. The rules for this task, and how to
   pass a non-default stack, are in
   [Object store data and backups](../deployment/production-hardening.md#object-store-data-and-backups).
   The task needs the `s3` overlay. A stack without it dumps the application
   database itself, and backs up its external object store with that
   service's own tools while the three services are still stopped:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-app \
     sh -c 'pg_dump --format=custom --no-owner --no-acl -U "$POSTGRES_USER" "$POSTGRES_DB"') > hegemony-backup/app.dump
   ```

3. **Keycloak's database** (`auth` overlay). `dc.sh` runs from
   `deploy/compose`, so each command enters it in a subshell and writes the
   dump under the repository root:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-keycloak \
     sh -c 'pg_dump --clean --if-exists -U "$POSTGRES_USER" "$POSTGRES_DB"') > hegemony-backup/keycloak.sql
   ```

4. **The bundled OpenBao** (`openbao-internal` overlay): copy the
   `openbao-data`, `openbao-seal`, `openbao-bootstrap-creds` and
   `openbao-recovery` volumes in the same window, with OpenBao stopped. A
   restored store is already initialized and its root token is revoked, so
   `openbao-init` can only log in with the bootstrap credentials: without
   them the API and worker do not start. The command is in
   [Managed Terraform/OpenTofu state](../features/terraform-state.md).
   Treat the copy as an administrator credential, as
   [Bundled OpenBao](../features/openbao-internal.md) explains.

5. **Optionally, Temporal's two databases**, `temporal` and
   `temporal_visibility`. Dump each with `--create`, so a restore can make
   the database on a new host:

   ```bash
   for db in temporal temporal_visibility; do
     (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-temporal \
       sh -c 'pg_dump --clean --if-exists --create -U "$POSTGRES_USER" "$1"' sh "$db") > "hegemony-backup/$db.sql"
   done
   ```

6. **The configuration**: copy `.env.prod` from `deploy/compose/` and the secret
   files it names.

7. **Start the three services again**:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh up -d api worker scheduler)
   ```

Move the results off the host, and treat them as secrets: the database dump
holds secret references and audit data, and `.env.prod` holds keys.

## Restore

Restore onto the **same platform release** the backup was taken with; then
upgrade as usual if you need a newer one.

1. Check out the same release, and put `.env.prod` and its secret files back
   in `deploy/compose/`.
2. Put back the OpenBao volumes, if you use the bundled OpenBao, before
   anything starts.
3. Start only the databases, one at a time, and wait until each accepts
   connections before loading it. On a new volume a database first runs a
   short setup, so a started container is not yet a ready one. This helper
   waits for one:

   ```bash
   wait_db() {
     until (cd deploy/compose && ENV=prod ./dc.sh exec -T "$1" pg_isready -q -h 127.0.0.1); do sleep 2; done
   }
   ```

   With the `auth` overlay, start Keycloak's database and load its dump; an
   external Keycloak skips this:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh up -d postgres-keycloak) && wait_db postgres-keycloak
   (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-keycloak \
     sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" "$POSTGRES_DB"') < hegemony-backup/keycloak.sql
   ```

   If you took the Temporal dumps, start Temporal's database and load each
   dump into the `postgres` database; each dump drops and creates its own
   database:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh up -d postgres-temporal) && wait_db postgres-temporal
   for db in temporal temporal_visibility; do
     (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-temporal \
       sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres') < "hegemony-backup/$db.sql"
   done
   ```

4. Restore the application database and the object store from the bundle,
   before the API, worker and scheduler start. The task starts the
   application database itself and leaves those three stopped, so a worker
   cannot pick up a restored Temporal workflow against an empty database:

   ```bash
   ACTION=restore ENV=prod BACKUP=/path/to/hegemony-storage-prod-<stamp>.tar.gz CONFIRM=restore task compose:objectstore
   ```

   The task reads from the bundle whether it holds the full database, takes
   a snapshot first, and rolls back if a step fails.

   A stack without the `s3` overlay restores its external object store with
   that service's own tools, and loads the database dump into the new,
   empty application database instead:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh up -d postgres-app) && wait_db postgres-app
   (cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-app \
     sh -c 'pg_restore --exit-on-error --single-transaction --no-owner --no-acl -U "$POSTGRES_USER" -d "$POSTGRES_DB"') < hegemony-backup/app.dump
   ```

5. Start the stack with `task compose:prod:up` and the same `SERVICES`.
6. Sign in, and check a flow, a recent run and a file in a file repository.

Without Temporal's databases, the restored stack starts with an empty
Temporal: finished runs keep their history in the application database, and
runs that were in progress when the backup was taken do not continue.

## Configuration as code

[Configuration Exchange](../guides/configuration-exchange.md) can export the
platform configuration to Git on a schedule. That is a useful second copy of
flows and settings, but not a backup: it holds no runs, audit log, stored
files or users.
