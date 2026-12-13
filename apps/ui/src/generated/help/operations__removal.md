<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/operations/removal.md (transformed for the in-app Help drawer).
-->

# Removing Hegemony

This page removes a Compose deployment from a host. The demo has its own
command for this: `./demo uninstall` in the demo directory.

Removing the volumes deletes every flow, run, stored file, user and secret
the deployment holds. Take a last [backup](backup-and-restore.md) first if
anything in it may be needed again, for example the audit log.

## Stop the stack

Run this from the repository root, with the `SERVICES` the stack was started
with, and the same `PROJECT_NAME` and `ENV_FILE_OVERRIDE` if you set them:
without them the task addresses the default `hegemony-prod` project. It stops
and removes the containers and keeps the data:

```bash
task compose:prod:down
```

Start it again later with `task compose:prod:up`.

## Delete the data

Add `-v` to remove the named volumes as well:

```bash
task compose:prod:down -- -v
```

Only the volumes of the overlays in `SERVICES` are removed, so pass every
overlay the stack ever ran with, `openbao-internal` and `registry` included.
The shared workspace volume has a fixed name,
`hegemony-prod-shared-workspaces`. If another stack on the host uses it,
do not use `-v`, whatever your Docker Compose version: Compose removes that
volume when this stack created it. Run `down` without `-v`, then remove this
stack's other volumes by hand with `docker volume rm`.
List what is left afterwards (filter by your `PROJECT_NAME` if you set one):

```bash
docker volume ls --filter name=hegemony
```

Then remove by hand what Compose does not own:

- the object store directory, if `HEGEMONY_S3_DATA_HOST_DIR` pointed to one;
- backups you no longer need: `objectstore-backups/` and `hegemony-backup/`
  in the repository, and copies you moved off the host. Keep a protected
  copy of the last backup if the data may be needed again, outside the
  checkout: deleting the checkout deletes those two directories;
- `.env.prod` in `deploy/compose/` (or the file `ENV_FILE_OVERRIDE` named),
  and the secret files it names;
- the users, clients and secrets in an external Keycloak, Vault or S3
  service, if the deployment used one.

## Remove the images and the checkout

```bash
docker image ls 'ghcr.io/hegemony-sh/hegemony/*'
docker image rm $(docker image ls -q 'ghcr.io/hegemony-sh/hegemony/*')
```

Third-party images the stack pulled (PostgreSQL, Temporal, Keycloak and the
others) stay until you remove them, or until `docker image prune -a` removes
every image no container uses. Last, delete the repository checkout.
