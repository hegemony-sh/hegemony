<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Upgrading Hegemony

How to move a Compose deployment to a newer release, and what to check before
a particular one. You can skip releases within a major version. For what an
upgrade keeps working, see the
[Compatibility and Deprecation Policy](compatibility-policy.md).

## Upgrade a Compose deployment

Try the upgrade on a copy of your data first if you can. Run the commands from
the repository root of the checkout the stack runs from, with the `SERVICES`
it was started with (the production default is `auth,s3,otel`).

1. **Read** the [release notes](https://github.com/hegemony-sh/hegemony/releases)
   and the section for your release [below](#from-10-to-11).
2. **Stop the API, worker and scheduler.** Runs in progress wait and go on
   after the upgrade; a step that is running at that moment is tried again or
   fails, as its retry settings say. Upgrade when no run is changing devices:

   ```bash
   (cd deploy/compose && ENV=prod ./dc.sh stop api worker scheduler)
   ```

3. **Back up** the database, the object store and `.env.prod`, as in
   [Take a backup](backup-and-restore.md#take-a-backup). Leave out its last
   step, which starts the three services again: they stay stopped until step 7.
   The backup is the only way back: an older release does not run on an
   upgraded database.
4. **Check out the release**, with its tag in place of `vX.Y.Z`:

   ```bash
   git fetch --tags && git checkout vX.Y.Z
   ```

5. **Set the version** in `.env.prod`: `HEGEMONY_IMAGE_TAG`,
   without the `v`. Compare the file with `.env.prod.example`, which shows
   what is new. If you build images of your own on top of Hegemony's, build
   them on the new ones now.
6. **Only if the stack still runs 1.0.0 or 1.0.1**, take Temporal's databases
   through the releases in between. Those two shipped Temporal 1.24, and the
   new one does not start on its databases. Back up `temporal` and
   `temporal_visibility` in step 3 too. This takes a few minutes and pulls
   about 2 GB of images ([Upgrading Temporal](temporal-upgrade.md)):

   ```bash
   task compose:temporal:upgrade:prod
   ```

7. **Start the stack.** This runs the database migrations first and starts
   the services only when they succeed:

   ```bash
   task compose:prod:up
   ```

8. **Check it.** The menu under your name shows the new version, Platform
   Health on the home page reports no problem, and **Settings → Installed
   Plugins** lists your plugins as **Loaded**. Then run one flow that only
   reads.
9. **Reload** the pages of Hegemony that were open in a browser.

To go back, stop the stack, check out the earlier tag, set its version again
and [restore the backup](backup-and-restore.md).

## From 1.0 to 1.1

Flows, settings, schedules, API tokens and stored files from 1.0 go on working,
and runs that wait for an approval finish on the new version. These points
need your attention.

### Before you upgrade

**Plan time for the audit log.** A migration adds a number to every audit
entry. For 500,000 entries it took between 44 seconds and 2.5 minutes, and
more entries take proportionally longer. The table takes up to twice its disk
space until PostgreSQL reuses it. This shows how many entries you have:

```bash
(cd deploy/compose && ENV=prod ./dc.sh exec -T postgres-app \
  sh -c 'psql -U "$POSTGRES_USER" "$POSTGRES_DB" -c "SELECT count(*) FROM audit_logs"')
```

**Check the plugins you added yourself.** This matters only if you build your
own API and worker images:

- The images now carry more plugins: the asyncssh and scrapli transports, the
  NetBox and Git inventory providers, the Conjur, Infisical and Doppler secret
  backends, and the Shoutrrr and webhook presets. Remove these from your
  build. An older version replaces the shipped one and its shared libraries,
  and then some built-in steps no longer load. A flow that uses such a step
  fails. **Settings → Installed Plugins** then shows the plugin as **Failed to
  load**; for the workers, look in their log.
- Install every other plugin at the release that 1.1 was built with. The
  `hegemony-release.json` attached to the release on GitHub lists them.
- The images moved from Python 3.12 to 3.14. Packages with compiled parts have
  to be installed again for it.

**Copy the new runner images** if your workers cannot reach the internet. The
Ansible, OpenTofu/Terraform and Git steps now use
`ghcr.io/hegemony-sh/ansible-runner:0.73`, `opentofu-runner:0.73` and
`git-runner:0.73`.

**Look for very short device passwords.** A device, enable or jump host
password of fewer than 4 characters is refused, because it cannot be hidden in
the output.

### What works differently

**A second file with the same name is refused.** This is a deliberate break
with 1.0. Uploading or importing a file with new content under a name its
folder already has now answers `409 Conflict`
(`POST /file-repositories/{id}/files/upload` and `.../files/import`). In 1.0
both files were stored, and a flow that named the file could get either one.
Uploading the same content again still returns the stored file. A script that
replaces a file has two ways on:

- give each version a name of its own, for example with a date in it; or
- delete or rename the old file first (`DELETE /files/{file_id}` or
  `PATCH /files/{file_id}`), then upload the new one.

Files that share a name from before stay as they are.

**Errors from SR Linux fail the step.** A command the device answered with
`Error:` counted as a success before.

**Two kinds of IPv6 address are checked by the IPv4 address inside them.**
HTTP steps refuse a NAT64 (`64:ff9b::/96`) or 6to4 (`2002::/16`) address that
leads to a loopback, link-local or other refused IPv4 address.

**Container logs stay on the host.** Every service now names Docker's
`json-file` log driver, with a size limit. If you ship logs by a log driver set
in Docker's own configuration, it no longer applies to Hegemony. Use the
`logs` overlay instead ([Log Shipping](../deployment/log-shipping.md)).

**The bundled Keycloak and OpenBao are newer**, for security fixes. Keycloak
changes its database at the first start, so to go back you need the backup of
that database too.

**Connections are tested in the background.** Each enabled secret backend and
each file repository is tested about every 15 minutes, and Settings shows the
result as its health. Every test calls the service. If one limits or charges
for calls, raise `HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS`, or
set it to `0` to turn the tests off.

**Metrics are off until you set their address**,
`OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`.

### Deprecated in 1.1

<!-- claims-ignore: HEGEMONY_BFF_TICKET_REDIS_URL A deprecated name that the API still accepts. -->
<!-- claims-ignore: HEGEMONY_BFF_TICKET_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS A deprecated name that the API still accepts. -->
<!-- claims-ignore: HEGEMONY_BFF_TICKET_REDIS_SOCKET_TIMEOUT_SECONDS A deprecated name that the API still accepts. -->

These work as before. Move to the new names when you next change them:

| Old | New |
| --- | --- |
| `HEGEMONY_BFF_TICKET_STORE=redis` | `HEGEMONY_BFF_TICKET_STORE=valkey` |
| `HEGEMONY_BFF_TICKET_REDIS_URL` | `HEGEMONY_BFF_TICKET_VALKEY_URL` |
| `HEGEMONY_BFF_TICKET_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS` | `HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS` |
| `HEGEMONY_BFF_TICKET_REDIS_SOCKET_TIMEOUT_SECONDS` | `HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS` |
| `config` of a step, in flow files and in the API | `params` |
