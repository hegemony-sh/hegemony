<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/operations/temporal-upgrade.md (transformed for the in-app Help drawer).
-->

# Upgrading Temporal

Hegemony runs Temporal as two images: `temporalio/server` for the server, and
`temporalio/admin-tools` for two one-shot jobs around it. This page explains
what runs at each start, and the one-time step that deployments started on
`temporalio/auto-setup:1.24.2` need before they run Temporal 1.32.

## What runs at each start

| Service | Image | What it does |
| --- | --- | --- |
| `temporal-schema` | `temporalio/admin-tools:1.32.2` | Creates the `temporal` and `temporal_visibility` databases on `postgres-temporal` if they are missing, and updates both schemas to the version the server needs. Then it exits. |
| `temporal` | `temporalio/server:1.32.2` | The server. It starts only after `temporal-schema` exits successfully. |
| `temporal-namespace` | `temporalio/admin-tools:1.32.2` | Waits for the server, and creates the namespace Hegemony runs in (`HEGEMONY_TEMPORAL_NAMESPACE`, default `default`) with 168 hours of retention if it does not exist. Then it exits. |

Every step can run again safely. A fresh volume gets a new schema, a current
database is left as it is, and a restored backup of the same or the previous
minor release is updated in place. The `temporal` service reports healthy only
once its namespace answers, so the API, worker and scheduler wait for it.

`temporalio/auto-setup` did all of this inside the server container. Temporal
deprecated that image for production use, and it can no longer be patched:
a scan of it lists a brotli library on CISA's Known Exploited Vulnerabilities
(KEV) list. auto-setup also added seven sample search attributes
(`CustomKeywordField` and others). Hegemony uses none of them, so new
deployments do not get them, and existing ones keep them.

## Why a one-time step is needed

Temporal supports upgrading its server **one minor release at a time**. A
release can run one-off data migrations when it starts, and a jump across
several releases would skip them. Deployments on auto-setup hold Temporal 1.24
data, so they must run 1.25, 1.26, 1.27, 1.28, 1.29, 1.30 and 1.31 once each,
in that order, before 1.32.

`temporal-schema` checks this. When the databases hold a schema older than the
one Temporal 1.31 leaves (history 1.19, visibility 1.14), it changes nothing
and stops with this message:

```text
temporal-schema: these databases were left by a Temporal release more than
  one minor version older than this one, and Temporal must be upgraded one
  minor version at a time. ...
```

Docker Compose then does not start `temporal`, and the services that need it
wait. The old auto-setup container has already been replaced by then, so
Temporal stays down until you run the step below.

## Running the step

Back up first. Then, in `deploy/compose/`:

```bash
task compose:temporal:upgrade:prod
```

(`task compose:temporal:upgrade:dev` for the dev stack.) Without the Taskfile,
give the script the Compose command your deployment uses, such as the
launcher in `deploy/compose/`:

```bash
ENV=prod ./temporal/upgrade.sh ./dc.sh
```

The script:

1. Reads the schema versions, and works out which release left them.
2. Stops the `temporal` server.
3. For each release from that one to 1.31: updates the schema with that
   release's admin-tools, starts that release's server, waits until it is
   healthy, lets it run for 60 seconds, and stops it.
4. Tells you to start the stack as usual. `temporal-schema` then updates the
   schema to 1.32, and the 1.32 server starts.

It takes a few minutes and pulls 14 images, about 2 GB. The images are pinned
by digest in `deploy/compose/docker-compose.temporal-upgrade.yml`, behind the
`temporal-upgrade` profile, so a normal `up` never pulls them. Remove them
afterwards if you like:

```bash
docker image ls 'temporalio/*' --format '{{.Repository}}:{{.Tag}}'
```

### Options

Pass options after `--` with the Taskfile, or before the Compose command with
the script:

- `--from 1.27` starts at that release. Use it to resume a run that stopped
  after a release's schema step but before its server ran. The script prints
  the release to use when it stops.
- `--settle 120` keeps each server running for 120 seconds instead of 60.

Running the script again is safe. It starts at the release its schema points
to and runs that release again, which does no harm. When the databases are
already at the 1.31 schema or later, it does nothing.

### Restoring an older backup

A backup taken before this change holds 1.24 data. Restore it as usual, then
run the step before you start the stack. A backup taken on 1.31 or 1.32 needs
nothing.

## Upgrading Temporal later

A later Hegemony release that moves the server to the next minor release
changes the server and admin-tools tags together in both compose files, sets
`TEMPORAL_SCHEMA_MIN_HISTORY` and `TEMPORAL_SCHEMA_MIN_VISIBILITY` to the schema
of the release before it, and adds the release it leaves behind to
`docker-compose.temporal-upgrade.yml` and to `STEPS` and `LEAVES` in
`temporal/upgrade.sh`. A deployment that skips Hegemony releases then still
reaches the new server by the same command.
