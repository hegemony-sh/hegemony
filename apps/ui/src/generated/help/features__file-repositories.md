<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/file-repositories.md (transformed for the in-app Help drawer).
-->

# File Repository Storage and Connections

File repositories are Hegemony's managed file store for firmware images,
scripts, golden configurations, and other artifacts, backed by S3-compatible
object storage. The database holds the catalog (repositories, logical folders,
file metadata); the bytes live in object storage under content-addressed keys.

This document explains repository semantics — the managed internal repository,
per-organization defaults, shared-org read-through, per-repository
credentials, connection testing, and how repositories travel through
Configuration Exchange.

For browsing files, uploading, and using repository files in flow steps, see
the [File Repositories guide](../guides/file-repositories.md).

A repository's name follows the platform's
[object name rules](../glossary.md#object-name), and is unique per
organization.

## Key Principles

1. **One catalog, org-scoped rows** — every repository belongs to exactly one
   organization. There are no platform-global repositories; platform-wide
   artifacts live in the designated shared organization instead.

2. **Credentials are never stored in the database** — a repository either
   uses the platform's deployment credentials (`HEGEMONY_S3_*`) or carries
   *secret refs* (`{{ secret('…') }}`) that are resolved just-in-time per
   operation. `env()` and `file()` are refused: they would read the API's own
   credentials.

3. **Flows name files by repository and path** — a file reference is
   `{"repository": "<name>", "path": "<folder>/<file name>"}`, looked up in
   the run's organization, and in the shared organization only when the run's
   has no repository of that name (see
   [Use repository files in flows](../guides/file-repositories.md#use-repository-files-in-flows)).
   Older step configs name files by id (`file_ids`), which still works.
   Deleting a file that a flow still names either way is refused, and so is
   moving a file (or renaming or moving its folder) that a flow names by path,
   and renaming a repository whose files a flow names by repository name, or
   that a flow's repository-file form field is limited to. Creating or
   renaming a repository to the name of a shared repository that the
   organization's flows (or the shared organization's flows it runs) name is
   refused too, and so is importing one through Configuration Exchange: the
   new one would hide the shared one from them. A file setting written as
   JSON or as a Python literal counts as naming the file.

## The managed internal repository

Every organization is auto-provisioned an **Internal object storage**
repository pointing at the deployment's object store (the bundled Versity S3
Gateway by default), isolated by an org-scoped key
prefix (`files/orgs/<slug>` for non-default orgs). These rows carry
`managed: true`:

- Their connection settings (kind, endpoint, bucket, prefix, config) are
  **owned by the environment** — re-applied from `HEGEMONY_S3_*` on every
  boot, locked against API edits (409) and Configuration Exchange overrides
  (ignored with a log).
- They stay in platform-credential mode forever; the boot reconcile wipes any
  injected per-repo config.
- They cannot be deleted (409 via API, `OPERATOR_ACTION_REQUIRED` via CX);
  org deletion removes an empty internal repository automatically.
- A user-created repository that merely reuses the name is never adopted or
  modified, even if it points at the same endpoint and bucket. If one already
  holds **Internal object storage** when the managed row is provisioned, the
  managed row is created as **Internal object storage (platform)** (a numbered
  variant if that is taken too) and takes the default name back once it is
  free.

The managed repository was called **Internal MinIO** in releases before
1.0.0. Configuration Exchange bundles address file repositories by name, so a
bundle that still says **Internal MinIO** must be edited before it is
imported; the API does not alias the old name.

Deployment settings:

| Variable | Meaning |
| --- | --- |
| `HEGEMONY_S3_INTERNAL_ENABLED` | `false` turns the whole mechanism off: no bucket creation or seeding at startup, and no managed repository provisioned at boot, on org creation, or by the backfill job |
| `HEGEMONY_S3_ENDPOINT_URL` | Platform S3 endpoint (in-cluster) |
| `HEGEMONY_S3_EXTERNAL_URL` | Client-reachable base substituted into presigned URLs |
| `HEGEMONY_API_EXTERNAL_URL` | Address at which targets reach the API, for [download links](#download-links-for-targets) |
| `HEGEMONY_S3_REGION` | Region for the platform connection (default `us-east-1`) |
| `HEGEMONY_S3_ACCESS_KEY_ID` / `HEGEMONY_S3_SECRET_ACCESS_KEY` | Platform credential set |
| `HEGEMONY_S3_BUCKET` | Platform bucket (default `hegemony`) |
| `HEGEMONY_S3_PREFIX` | Base object-key prefix (default `files`) |
| `HEGEMONY_S3_PRESIGN_EXPIRY_SECONDS` | Presigned URL lifetime |
| `HEGEMONY_S3_EXTRA_BUCKETS` | Extra buckets the API creates in the configured platform object store at startup (the bundled gateway or an external S3 endpoint) |
| `HEGEMONY_S3_SEED_DIR` | Directory whose `<bucket>/<key…>` tree the API uploads at startup (demo seeding) |

## One default per organization

Each org has at most one default repository, enforced by a partial unique
index. The default is switched only via the set-default
endpoint (or provisioning); creating an org's first repository makes it the
default automatically. Concurrent default changes surface as retryable 409s.

## Shared-organization read-through

When a shared organization is designated, its repositories are visible to
every org — strictly read-only:

- **Readable for tenants**: listing, browsing folders, file metadata,
  downloads, presigned URLs.
- **Strict-own-org (404 on shared rows)**: uploads, imports, folder
  create/rename/delete, file move/delete, repository edit/delete/set-default,
  and test-connection.

A shared repository may carry per-repo credential refs. Those refs are
resolved **in the owning (shared) org's secret namespace** — a tenant
triggering a download through the read-through uses the shared org's
credentials without ever being able to read them:

- Responses for shared rows **redact the sensitive config keys** (the
  credential refs); only `access_key_id_ref_set` / `secret_access_key_ref_set`
  remain, so UIs can still say "credentials configured".
- Resolution errors surfaced to tenants carry the repository name and an
  exception class name only — never refs, paths, or values.
- Test-connection 404s on shared rows so tenants cannot probe the owning
  org's credentials.

## Storage kinds and per-repository connections

Repositories have a `kind` (today only `s3`) registered in the storage-kind
registry (`apps/api/services/storage`). Each kind contributes its config
model (JSON schema served by `GET /file-repositories/kinds`), a connection
resolver, and a connection test. Additional kinds can register through the
`hegemony.storage_kinds` entry-point group.

The `s3` kind's `config`:

| Key | Meaning |
| --- | --- |
| `access_key_id_ref` / `secret_access_key_ref` | Secret template refs (both or neither; plaintext is rejected) |
| `region` | Region for per-repo connections (defaults to the platform region) |
| `external_url` | Client-reachable base substituted into this repository's presigned URLs |
| `allow_insecure_url` | Per-repository opt-out of the SSRF guard (http:// / private endpoints) |

**Credential modes:**

- **Platform mode** (empty config / no refs): operations use the
  `HEGEMONY_S3_*` connection, and the repository's endpoint URL must equal
  the platform endpoint (422 otherwise).
- **Per-repo mode** (both refs set): any endpoint is accepted after the SSRF
  check (DNS-resolved private/loopback targets rejected unless
  `allow_insecure_url`). Credentials are resolved per operation in the owning
  org's namespace and never logged, persisted, or returned.

Presigned download URLs (`/files/{id}/download-url`) rewrite the signing
endpoint to the connection's external URL. Only the platform connection
depends on `HEGEMONY_S3_EXTERNAL_URL` (503 when unset); a per-repo connection
without an `external_url` returns the URL signed against its endpoint as-is.
They are for browsers. A step that has a device or a server fetch a file uses
a download link instead.

## Download links for targets

A step can have a target (a network device, a server) download a repository
file by itself. The step asks the platform for a **download link** to the
file and hands it to the target:

```text
<HEGEMONY_API_EXTERNAL_URL>/dl/<token>/<filename>
```

- **The API streams the file.** The target reaches the API only, never the
  object store, whatever repository the file is in and whatever credentials
  that repository uses.
- **No query string, no redirect, the file name last.** The HTTP clients of
  network devices often handle neither, and some want a recognisable file
  name in the address. A presigned URL has a long query string, and on a
  Cisco command line its `?` opens the help.
- **The token is the only credential.** It opens that one file under its
  stored name, for ten minutes unless the step asks otherwise and for an hour
  at most; a download that started in time runs to its end. It is revoked
  when the step is done with it and stops working soon after the run ends.
- **Organization scope.** A step gets links only to files its run's
  organization may read: its own, and those the shared organization
  publishes.
- **Audited and redacted.** Each issued link is recorded in the
  [audit log](audit-log.md) with the run, the step and the file. The platform
  stores only a digest of the token, keeps it out of its own logs, traces and
  audit entries, and redacts it from the step's output, events and evidence.
  A reverse proxy of your own in front of the API is outside that: it logs
  request paths unless told otherwise, so keep the download path (`/api/dl/` through the UI proxy, `/dl/` on the API
  itself) out of its access
  and error logs
  ([Object store data and backups](../deployment/production-hardening.md#object-store-data-and-backups)).

`HEGEMONY_API_EXTERNAL_URL` is the address targets reach the API at; without
it, steps cannot hand out links. Two built-in steps use them:
`netcli.file_download` (**Download File to Device**) for network devices, and
`shell.file_download` (**Download File to Host**) for Linux, Unix and Windows
servers, which also verifies the file's checksum on the host. A step plugin gets a
link through `services.open_file_download` in the step SDK, naming the file by
id (`file_id`) or by repository and path (`repository=`, `path=`). Besides the
link, the step learns the file's repository, path, folder, size, checksums,
content type, `tags` and `attributes` (step SDK 1.1; the attributes are also
in `metadata`, their older name, for steps built before it). The built-in
download steps put all of these in their output.
[Download Links Issued by Steps](../architecture/auth.md#download-links-issued-by-steps)
has the security details.

### Direct download from the repository

A repository can name a **direct download URL** (`direct_download_url` in its
config). The download steps then send targets to that address instead of the
API:

```text
<direct_download_url>/<object key>
```

The object key is where the file sits in the bucket,
`<prefix>/<type>/<first two characters of the SHA-256>/<SHA-256>/<file name>`,
each part percent-encoded. Like the API's link, the address has no query
string and ends with the file name. Use it when the targets are far from the
API, for example a remote site with its own object store, so that large
software images go from that store straight to the devices.

- **No login.** The address must serve the files to anyone who asks: a
  bucket that allows anonymous reads, or a read-only web server (nginx, say)
  in front of the bucket's directory. Anyone who can reach that address and
  knows a file's object key can download it. Object keys contain the file's
  SHA-256, which makes them hard to guess, but they are not a secret: they
  appear in the step's output. Use it only for files that may be read by
  anyone on that network.
- **Point it at the bucket's root.** The object key is appended as is, so
  `http://s3-branch.example.net:9000/hegemony` suits a public bucket named
  `hegemony` on an S3 server, and `http://s3-branch.example.net:8080` suits
  a web server whose root is the bucket's directory.
- **What still applies.** The step still gets the file only if its run's
  organization may read it, and issuing the download is still audited (with
  `direct_download: true`). The API still issues its own short-lived link
  too, for steps that use it.
- **What does not apply.** Nothing expires or is revoked: the address works
  as long as the web server serves the file. The platform does not see the
  download itself, so it is not in the API's logs.
- **Checksums.** `shell.file_download` still compares the file's SHA-256 on
  the host. For `netcli.file_download`, add a step that verifies the file on
  the device.
- The address must be an absolute `http://` or `https://` URL, without a
  query string, a fragment, or a user name and password. It works with
  platform credentials and with per-repository credentials alike. The
  managed internal repository cannot set it, as its settings come from the
  environment.

The Versity S3 Gateway, which the platform bundles, stores each object as an
ordinary file (`<data directory>/<bucket>/<object key>`), so a read-only web
server can serve that directory without making the bucket public. Keep the
web server read-only and disable directory listing.

## Files in step containers (run sources)

A step that runs a container can take repository files as a **run source**,
the same `sources` list that takes [Git folders](git-integration.md#pinned-run-sources):

```yaml
sources:
  - kind: file
    repository: firmware        # the file repository's name
    path: ios-xe/17.9           # a folder (with its subfolders) or one file; root if left out
    delivery: copy              # copy (default) or link
```

When a run starts, the API pins every file the source holds: each by its id
and SHA-256, recorded on the run. A file uploaded, replaced or deleted later
does not change what the run reads.

- **`copy`** (default): the API reads the files from the repository's own
  store, checks each against its recorded SHA-256, and stores them as one tar
  archive in the platform's object store under `run-sources/<run id>/`. The
  worker downloads the archive and the step's container sees the files
  read-only, as it sees a Git folder. A file that is a source's whole `path`
  lands under its own name. The total is limited by
  `HEGEMONY_RUN_SOURCE_MAX_BYTES` (256 MiB by default), as for Git.
- **`link`**: no archive. While the step runs, the worker issues one
  [download link](#download-links-for-targets) per pinned file, on the
  address step containers reach the API at (`HEGEMONY_SANDBOX_API_BASE_URL`,
  default `HEGEMONY_API_BASE_URL`), and the container fetches what it needs
  itself. Use it for large files, such as software images, that should not
  pass through the worker. The worker opens that one API endpoint in the
  step's [egress policy](../architecture/container-sandbox.md#policy-model),
  as it does for managed Terraform state; a deny rule for it still wins.
  Each link opens one file for an hour at most, is audited and redacted like
  any download link, and is revoked when the step ends. If a file's SHA-256
  no longer matches the pinned one (it was deleted or replaced), the step
  fails rather than read another file; a link whose file is replaced after
  it was issued answers 404. `links.json` carries each file's `sha256`, so
  the container can check what it fetched as well. Size does not count against
  `HEGEMONY_RUN_SOURCE_MAX_BYTES`.

Limits and errors, all checked before the run is created:

- The repository is looked up by name in the run's organization, then in the
  shared organization. An unknown repository, a path that is neither a file
  nor a folder of it, `..` in the path, a template in any field, or an
  unknown `delivery` fails the request with 400; so do two files with the
  same name in one folder.
- A source of more than `HEGEMONY_RUN_SOURCE_MAX_FILES` files (10,000 by
  default), or one taken by link with more than `HEGEMONY_RUN_SOURCE_MAX_LINKS`
  files (100 by default), fails with 413. Copy a large folder instead of
  linking it, or name a smaller one.
- A file the repository's store cannot serve, or whose bytes do not match
  its recorded SHA-256, fails with 502. Copying needs the platform's object
  store (503 without it); linking does not.

In the flow editor, a step's **Sources** field takes a file source as a row
of type **File Repository**: the repository, a folder or one file (blank for
the whole repository), the mount, and **Copy** or **Download links**. Editing
a row keeps its type; switching a row to the other type picks the first
repository of that type and keeps its folder and mount.

Downgrading the database below this feature (migration `011_run_source_files`)
deletes every run's file sources, since the older schema describes Git sources
only. Runs keep their Git sources. The archives copied for file sources stay in
the object store under `<HEGEMONY_S3_PREFIX>/run-sources/<run id>/`, because
deleting a run finds its archives through those rows: remove them from the
bucket by hand if the downgrade is kept.

The run page lists a file source under **Sources** with its folder, its file
count and whether steps take it by link. `GET /runs/{run_id}/sources` returns
the same, without the file list. The worker's
`GET /internal/runs/{run_id}/sources` includes each source's pinned files.

## Connection testing

`POST /file-repositories/{id}/test-connection` probes the bucket
(`head_bucket` + a one-key list under the repository prefix) with the
repository's effective connection. It always returns HTTP 200; failures are
encoded as `ok: false` with an `error_kind` of `auth`, `network`,
`bucket_not_found`, `endpoint_invalid`, or `unknown`. Successful tests stamp
`last_connected_at`, as does the startup reachability probe for the platform
endpoint.

The `connection_checks` [maintenance job](maintenance.md) runs the same test
for every repository, about every 15 minutes. Either way the outcome is kept in
`last_tested_at`, `last_test_ok` and `last_test_error`, which is the health the
repository list and page show. Changing the endpoint, bucket, prefix or
credentials clears it until the next test. A shared repository shows other
organizations its health but not the error.

## File usage guard

Flow steps hold stored-file ids in their configs (`file_ids`). `DELETE
/files/{id}` scans live flow drafts plus each flow's committed version
(historical versions never block) and refuses with 409 while references
exist, naming the caller org's flows and counting foreign-org references
without disclosing their names. `GET /files/{id}/usage` returns the same
information read-only.

## Configuration Exchange

Repository bundles (`file_repositories/*.yaml`) carry name, kind, endpoint,
bucket, prefix, `config`, and the default flag. Imports enforce the same
rules as the API: kind-config validation (including plaintext-credential
rejection) and the endpoint-mode policy, so a bundle cannot smuggle in what
the API would refuse. Credential refs are template expressions and travel
verbatim; managed rows ignore bundle connection settings entirely, and
deleting a managed or non-empty repository via CX is refused.

With **Include file catalog**, each file entry also carries the file's
folder (`folder_path`), `tags` and `attributes`. An export writes both maps
even when they are empty, so an import clears what the source cleared; an
entry that leaves them out keeps what the file already has. Bundles written
before tags existed name the attributes `metadata`; an import reads that key
as the attributes, without its `folder_path` key. In `attributes`,
`folder_path` is an ordinary attribute.

## History card

The detail page carries a **History** card listing the most recent
[audit log](audit-log.md) entries about this object: how long ago, what the action
was, which fields changed, who did it, and a non-success outcome where there
was one. A row opens the same entry dialog the audit log uses, and the card
links into the log filtered to this object. It appears only for callers who
may read the audit log, so a viewer or approver sees the page without it.
The page itself is open to every signed-in user, like its tile on the
Settings hub; Edit, Test Connection, Set Default and Delete are enabled only
for callers the API allows and shown locked otherwise.

## Related docs

- [Secrets Management](secrets.md) — reference formats and backends used by
  credential refs
- [Internal OpenBao](openbao-internal.md) — where org-scoped secret namespaces
  live
- [Glossary — File Repository](../glossary.md#file-repository)
