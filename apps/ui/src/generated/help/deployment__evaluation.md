<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/deployment/evaluation.md (transformed for the in-app Help drawer).
-->

# Self-Hosted Evaluation

A self-hosted evaluation runs the platform's production Compose stack on one
host of yours, against your own lab devices, without the demo's simulated lab
and demo data. It is a lab or a pilot, not production: it skips the hardening
work that only matters once other people rely on it.

To only look at Hegemony, use the [demo](../demo.md) instead. To run it for a
team, start here and then work through
[Production Hardening](production-hardening.md).

## What you need

- **An x86-64 Linux host** with Docker Engine and Docker Compose 2.24 or
  newer. The images are built for x86-64 only. Size it at least as the demo
  asks: 6 GiB of memory for Docker (8 GiB recommended) and 15 GiB of free
  disk (25 GiB recommended).
- **The flow-container sandbox's host requirements**: see
  [Host requirements](production-hardening.md#host-requirements).
- **`git` and [Task](https://taskfile.dev)** on the host.
- **Network reach** from the host to the lab devices you want to automate.

## Install a release

Check out a stable release. The [releases page](https://hegemony.sh/docs/releases)
names the newest one; use its tag in place of `vX.Y.Z`:

```bash
git clone --branch vX.Y.Z https://github.com/hegemony-sh/hegemony.git
cd hegemony/deploy/compose
cp .env.prod.example .env.prod
```

Fill in the settings the example leaves empty. The comment above each one
says what it holds and how to generate it:

| Setting | What to put there |
| --- | --- |
| `HEGEMONY_IMAGE_TAG` | The release version without the `v`, for example `1.0.3` |
| `POSTGRES_PASSWORD`, `HEGEMONY_DATABASE_URL` | A new password, and the same password in the URL |
| `TEMPORAL_DB_PASSWORD`, `KEYCLOAK_DB_PASSWORD` | New passwords |
| `KEYCLOAK_ADMIN`, `KEYCLOAK_ADMIN_PASSWORD` | The Keycloak administration account |
| `HEGEMONY_SANDBOX_TOKEN`, `HEGEMONY_WORKER_CLIENT_SECRET`, `HEGEMONY_SCHEDULER_CLIENT_SECRET`, `HEGEMONY_PAT_PEPPER` | Random values, for example from `openssl rand -base64 32` |
| `HEGEMONY_TF_STATE_ENCRYPTION_KEY` | A random value too, if flows will keep Terraform or OpenTofu state ([Managed state](../features/terraform-state.md)) |
| `HEGEMONY_API_EXTERNAL_URL` | The address devices use to download staged files |

`KEYCLOAK_IMPORTED_USERS` stays empty. Set `HEGEMONY_UI_PUBLIC_URL` to the
address you open the UI at, with its port unless it is the default for the
scheme: Keycloak accepts sign-ins only from that address, and without it the
address is `http://localhost:5173`. Set `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` to
the address your browser reaches Keycloak at, port included. Keycloak takes
its own hostname from it (the part before `/realms/`), because the example
keeps `KC_HOSTNAME_STRICT=true`, and Keycloak in production mode does not
start without one. Sign-in needs HTTPS, or a browser on the host itself at
`localhost`: the UI refuses to start a sign-in from any other plain HTTP
address. To use a browser on another machine, either:

- use the `https` overlay (`HEGEMONY_HTTPS_HOST`), which serves the UI and
  Keycloak under one host name, and set the issuer to
  `https://<HEGEMONY_HTTPS_KEYCLOAK_HOST>:5444/realms/hegemony` (the proxy's
  Keycloak port, `HTTPS_KEYCLOAK_PORT`); or
- forward the UI's port and Keycloak's port `8081` to that machine's
  `localhost` with an SSH tunnel, and set the issuer to
  `http://localhost:8081/realms/hegemony`.

The issuer names one address, so pick one of the two; changing it later
means restarting Keycloak (`task compose:prod:up` again). Read the [credentials](production-hardening.md#credentials)
section before the first start, even for a lab: values that leave the host
are hard to take back.

Keep `.env.prod` and the keys in it. A backup is no use without them; see
[Backup and Restore](../operations/backup-and-restore.md).

Go back to the repository root and start the stack. The task runs the
database migrations first:

```bash
cd ../..
task compose:prod:up
```

Add `SERVICES=auth,s3,otel,https` to it if you use the `https` overlay, and
pass the same `SERVICES` to every later stack command.

## First sign-in

The production realm imports no users. Sign in to Keycloak's administration
console with `KEYCLOAK_ADMIN`, create your user in the `hegemony` realm, give
it the `admin` realm role, and sign in through the Hegemony UI. An admin sets
up a one-time code from an authenticator app at the first sign-in. See
[Initial identity provisioning](production-hardening.md#initial-identity-provisioning).

## First steps

1. **Check the versions** you run against the
   [compatibility overview](https://hegemony.sh/docs/compatibility): the
   images and plugin packages of one platform release are tested together.
2. **Connect an inventory source**: add devices by hand
   ([Devices](../guides/devices.md)) or connect NetBox or a Git repository
   ([Inventory Providers](../guides/inventory-providers.md)).
3. **Configure a secret backend** for device credentials
   ([Secrets Management](../features/secrets.md)).
4. **Run a first read-only flow** that only collects output from a device,
   such as `show version` ([Building Flows](../guides/flows.md),
   [Running Flows](../guides/runs.md)). Keep changes to devices for later,
   behind an [approval](../guides/approvals.md).

## Before it becomes production

An evaluation instance can grow into a production one; nothing has to be
reinstalled. Before other people rely on it:

- work through the [Production Hardening](production-hardening.md) checklist;
- take a first backup and restore it once on another host
  ([Backup and Restore](../operations/backup-and-restore.md));
- read [Intended Use and Limitations](../operations/intended-use.md).

To throw the evaluation away instead, see [Removing Hegemony](../operations/removal.md).
