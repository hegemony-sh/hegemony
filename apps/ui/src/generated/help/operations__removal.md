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
with. It stops and removes the containers and keeps the data:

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
List what is left afterwards:

```bash
docker volume ls --filter name=hegemony
```

Then remove by hand what Compose does not own:

- the object store directory, if `HEGEMONY_S3_DATA_HOST_DIR` pointed to one;
- `objectstore-backups/` in the repository, and any backups you moved off
  the host;
- `.env.prod` in `deploy/compose/`, and the secret files it names;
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
