<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/audit-log.md (transformed for the in-app Help drawer).
-->

# Audit Log

The audit log under **Settings → Audit Log** is the filterable record of who
changed what: create, update, and delete actions on resources, plus
lifecycle events such as runs being cancelled, secrets rotated, tokens
revoked, and configuration imported - each with its actor, outcome, and
timestamp.

## Reading the log

Each row answers the questions an auditor asks. **Time** shows the moment to
the second, in UTC and local time, with how long ago it was. **Organization**
names the tenant, or *Platform* for events that concern the platform rather
than a single organization. **Action** is the verb, with the event type
underneath. **Object** is the kind of thing changed, its display name (a link
to the object where it still exists), and its id. The link opens the object's
own page: a stored file opens its page under File Repositories, and a file
repository, secret backend or inventory provider opens its page in Settings.
**Changes** counts the fields that differ and names the first few. **Actor**
shows who acted, how they authenticated, and the client address. **Outcome**
is `success`, `failure`, `denied`, `conflict`, or `attempt`.

Pagination, sorting, and filtering all happen server-side, so the views stay
fast on large histories. Filter by organization, action, object type,
outcome, or event type, search the actor and the object (by type, id, or
name), and limit the range with the 24-hour, 7-day, and 30-day presets or an
explicit from/to (entered in local time); sort by time, action, object type,
actor, or outcome.

## Inspecting an entry

Clicking a row opens the entry. Its **When** card lists the time in UTC,
local time, relative form, and the raw timestamp; **Who** the actor, their
subject, the authentication method, the client address, and the user agent;
**What** the object, its id, the organization, the event type, the request
(method and path) that caused it, and the entry id. **Details** lists every
event-specific key the entry recorded, and **Changes** shows a field-by-field
table of what changed (the old value beside the new one, digests for values
too large to store) with a text diff of the full snapshots one tab away. An
entry with only a before or only an after state shows that state; an entry
with no snapshot says so. **Copy JSON** copies the whole entry and **Copy
link** a URL that reopens it.

## An object's own history

The log is not the only way in. The secret, variable, Git repository, secret
backend, organization, file repository, registry credential and Terraform
state pages each carry a **History** card
listing the most recent entries about that object, with a link into the log
filtered to it. The card opens the same entry dialog described above. It is
shown only to callers who may read the audit log, and stays hidden while that
is still unknown, so a caller who may not read the log gets a page without a
card rather than a refused request.

## Filtering and sharing links

The query string is the view: filters, the date range, the sort, the page,
and the open entry are all in the URL, so a filtered investigation or a
single entry can be bookmarked or pasted into a ticket. Opening a link whose
entry no longer exists (retention removed it) shows a notice rather than an
empty dialog. Resource pages link into the log with their own object
pre-filtered. Each repeatable filter accepts at most 100 values; a request
with more than 100 values for one filter is rejected with 422.

## What is recorded

Every entry names an **action** (the verb: `create`, `update`, `soft_delete`,
`restore`, `start`, `approve`, and so on), an **outcome** (`success`,
`failure`, `denied`, `attempt`, or `conflict`), the **resource type** it
concerns, and an **event type** of the form `namespace.event` (for example
`entity.updated` or `run.started`). These vocabularies are fixed lists,
published in the [vocabulary reference](../reference/vocabulary.md) as
`AuditAction`, `AuditOutcome`, and `AuditResourceType`. A code change that
invents a new action, resource type, or event type fails the test suite, where
`HEGEMONY_AUDIT_STRICT_VOCABULARY` is on; in production the entry is stored as
written and the drift is logged. An unknown **outcome** is the exception: it is
rejected whatever that setting says, because the column carries a CHECK
constraint and storing one would fail inside the caller's own transaction.

A run start is always the `start` action; how it was triggered (manually,
from a schedule's Run Now, by the scheduler, or by a webhook) is the entry's
`trigger_source` detail; a scheduler-started run is filed under the
schedule's organization, and a due occurrence that produced no run (its flow
was deleted, or the flow was at capacity) is recorded as `schedule.skipped`.
A manual run an admin forced past a flow that
[refuses them](manual-run-control.md) carries `manual_run_override` beside its
`trigger_source`; the key is present only when the override was used, so
searching for it finds exactly those runs.
A run started in [step mode](step-mode.md) carries `step_mode` there the same
way, and turning step mode off is recorded as `run.step_mode_off` (an
`update`, with `step_mode` in the states before and after).
A run waiting for its [maintenance window](maintenance-windows.md) records
`run.window_moved` (an `update`, with the new window in its details) when
someone moves the window, and `run.window_started_early` (a `start`) when
someone starts it before the window opens.
An approval is recorded at every step from every path: requested, approved
or rejected (by a person, or by the worker), expired (by the worker or the
timeout job), or cancelled, each with the request's state before and after.
An [external approval](external-approvals.md) decided in Jira or another
system is attributed to `<provider>:<actor>`, with the provider, ticket,
external actor and decision time in the entry's details; an admin's
override of one carries `override: true`. A check that only updates the
approval's bookkeeping (no verdict) is not audited.
Asking an inventory provider what its own instance serves is recorded as
`discover`, with the object types the answer named; it is a separate verb from
`sync` because it reads the shape of the source, not its rows, and stores no
inventory.
A platform sync export is recorded whether a person or the scheduler
started it: the entry's `trigger_source` says which, and scheduled exports
are attributed to `system:scheduler`. Flow authoring
is recorded at every step: saving a draft, restoring a version or reverting
to the committed one (each with the graph's digest before and after),
duplicating a flow, pulling it from or pushing it to Git (with the commit
identifiers and the sync outcome, even when nothing changed or the sync was
rejected), and adding, changing, or removing its notification
subscriptions. Bulk attachment uploads and renames record one entry per
item plus a summary, tied together by a `batch_id` detail. Storage changes
are recorded the same way: purging a binary artifact's content (with the
object reference and hash that were removed, and a failed purge as a
`failure`), creating, renaming, or deleting a file repository folder, moving
a file between folders, editing a file's tags and attributes (`update`, with
both maps before and after; an edit that changes nothing leaves no entry),
and provisioning an organization's default file repository. Adding, changing, or removing a registry credential is recorded
with the registry host and the password's secret reference, never a value.
The login test leaves no entry: it changes nothing but the time of the last
successful test, which the credential's own page shows. Adding, renaming or
removing a [trusted CA](trusted-cas.md) is recorded as `trusted_ca` with the
entry's name, subject, SHA-256 fingerprint and validity dates; the
certificate is public, and the fingerprint names it. Turning [secret writes by
steps](secrets.md#secrets-written-by-steps) on or off, or changing their
prefixes, is recorded as `org.updated` with the old and new setting, and so is
changing how steps check [SSH host keys](ssh-host-keys.md). Downloading the
[access review export](../guides/organizations.md#access-review) is recorded
as `entity.exported` on the platform, with the format and how many users and
tokens it listed; the export itself is not stored. A notification destination's configuration is part of its
snapshot, with credential values redacted; a secret update is recorded even
when it changed nothing; and the one-time instance bootstrap import is
recorded as `system:bootstrap`. Restoring a soft-deleted object records the
object as it stands after the restore; platform sync profiles record their
creation, every change, and their removal with before and after snapshots;
and a repository-wide Git sync records one summary entry on the repository
next to the per-flow entries. Every mutating route is now either audited or
exempt for a stated reason; the [audit events reference](../reference/audit-events.md)
lists both.

## Who is recorded

Every entry names the actor (username and subject), how they authenticated
(`jwt` for an identity-provider token, `pat` for a personal access token,
`run_token` for a run step's short-lived token, `internal` for the worker and
scheduler with their [service tokens](../architecture/auth.md#service-identities), `system` for background jobs, `dev_bypass` in development mode,
`public` for inbound webhooks), the client address, and the user agent.
Background jobs are recorded as `system:<kind>`, for example the scheduler or a
maintenance job, so their entries stay attributable without pretending a person
acted. A run step's token is recorded as `run:<run id>/<step id>`: for example a
`tf.apply` step writing [managed state](terraform-state.md), whose entry also
names the run and step in its details. A step that reads, writes or deletes a
secret through the [secret-store services](secrets.md#secrets-written-by-steps)
(`secret.write`) is recorded the same way, through the worker's `internal`
call: `entity.read`, `entity.created`, `entity.updated` or `entity.deleted` on
the secret, with the path, the key names and the run, step and handler in its
details, never a value. A shell step that stores a host's SSH key on first
contact records `entity.created` on the `ssh_host_key` the same way, and a host
that presents a key its organization does not trust records
`run.host_key_rejected` (outcome `denied`) with the trusted and the presented
fingerprints. A step that stores the new key of an exempt host records
`run.host_key_replaced`, with the keys it replaced. A step that gets a
[download link](file-repositories.md#download-links-for-targets) to a
file-repository file for a target records `entity.read` on the stored file,
with the run, step and handler, the link's id and expiry and the file's
checksum in its details, never the link's token. An `inventory.sync` step that syncs an inventory provider
records `entity.synced` on the provider the same way, with the sync's status,
counts (maintenance changes included) and trigger source `flow`, the same
snapshot a manual sync records; an answer that a recent sync is fresh enough
or that another sync is running changes nothing and leaves no entry. A
container step's pulls from the
[platform registry](container-registries.md) leave no entry: the worker's
request for that step's access, which brings its registry token (and what an
[extension](extensions.md) grants the step), is exempt, the registry route only
answers reads, and the step's run events record which image was served and
from where.
An image a `container.build` step pushes leaves no entry either: its run
events and evidence record every pushed reference and the digest.
Deleting a tag or a repository on the **Container Images** pages is recorded
as `container_image` (a resource type the registry extension declares): a tag delete with the repository, the tag, its digest
and size, a repository delete with the repository, the tags removed and the
size. An image import (`entity.imported`) is recorded when it starts, with
the outcome `attempt`, and again when its background job ends, with `success`
or `failure` and the import's digest, sizes and error; an import an API
restart interrupted is closed as a failure by `system:image_transfer`. A
download is one `entity.exported` entry, recorded as it starts. Browsing is
not recorded. These pages and their audit decisions belong to the registry
[extension](extensions.md): while it is off, its routes answer 404 and
record nothing.

The client address is the connection's peer. Behind a proxy that is the
proxy's address; set `HEGEMONY_TRUST_PROXY_HEADERS` to record the caller's
address from `X-Forwarded-For` instead. The bundled UI's nginx adds the
address it received the request from to the end of that header and keeps
whatever the caller sent in front of it, so the API counts trusted proxies
from the right and never reads the left-most entry blindly:

- `HEGEMONY_TRUSTED_PROXY_HOPS` is how many proxies append to the header: `1`
  (the default) for the bundled nginx alone. A header with fewer entries is
  ignored. A count is only right when every request passes every proxy: with
  the HTTPS overlay's Caddy in front of nginx, nginx's own port stays
  published, and a request sent straight to it carries one entry fewer, so a
  count of `2` would take the caller's own entry. Use the next setting instead,
  or bind the UI to `127.0.0.1` (`UI_BIND_ADDRESS`) before setting `2`.
- `HEGEMONY_TRUSTED_PROXY_PEERS` lists the proxies' addresses or CIDR ranges,
  for example nginx's and Caddy's Docker network. The header is then read only
  from a peer inside them, and the client is the right-most entry outside them,
  whichever proxies a request passed; the hop count is not used. Set it
  whenever there is more than one proxy, or when the API can be reached other
  than through the proxy.

These settings are the only place the API reads forwarding headers. The API
server runs with uvicorn's own proxy-header handling off, so uvicorn's
`FORWARDED_ALLOW_IPS` has no effect, and every other use of the connection's
address, such as a webhook's source address, sees the real peer.

Unauthenticated webhook calls record a masked address.

## What the details hold

An entry's details carry the object's `before` and `after` states, a
`changes` map listing exactly the fields that differ, the `request` (method
and path) the change came from, and any event-specific keys.

The `changes` map names the leaf that changed, not the object holding it. One
edited key inside a configuration reads as `config_json.smtp_host`, with the
old and new value beside each other, rather than as both configurations side
by side for you to compare yourself. Four things are reported whole instead:
a list (a reordered list is one change, not one per element), a value that
changed type, a value stored as a digest, and an object nested more than four
levels deep or rewritten so completely that naming every leaf would be longer
than showing the object.

Credential values never appear: keys that hold a password, secret, token, or
key are replaced with a redaction marker, while references to them (a
`password_ref`) stay visible, because a changed reference is exactly what an
auditor needs to see. A rotated credential still shows *as changed*, with the
marker on both sides — the diff is taken before redaction, so a rotation
cannot hide by making both sides look identical.

Values too large to store, such as a flow's graph, are recorded as a digest
and size, so an edit still shows as a change. An entry whose details exceed
`HEGEMONY_AUDIT_DETAILS_MAX_BYTES` keeps its `changes` and replaces the
snapshots with digests, marked `truncated`.

### What changed in a flow

A digest says a flow's definition changed but not what changed in it, so an
entry that edited one also carries `definition_diff`: a unified diff, the same
patch format git shows, over the flow's canonical YAML — the form the flow
exports as and the form stored in a Git-synced repository. Reading a change in
the audit log and reading it in a pull request therefore show the same thing.

Because the canonical form strips fields sitting at their defaults and orders
keys the same way every time, the patch holds only real changes: a renamed step
is one replaced line, an added step is a few added lines, and reordering
nothing produces no diff at all. A patch longer than 400 lines is cut there and
marked `truncated` with the full line count, so rebuilding a flow from scratch
cannot push an entry over its size budget. An edit that changed only the name
or the description adds no `definition_diff` key at all.

## Reliability guarantees

An entry is written in the same database transaction as the change it
describes, so the two are committed together or not at all: a change never
lands without its entry, and an entry never claims a change that was rolled
back. When a request rolls back with entries pending, or a session closes
before committing them, each entry's full payload is written to the
structured log under the `hegemony.audit` logger instead, so an attempt is
never silently lost. Facts that must survive whatever the request does, such
as a decision whose workflow signal failed after it was saved, or a conflict
resolution rejected because the plan changed underneath it, are written
through an independent session at once.

Application code cannot modify or delete an entry: the ORM refuses at flush
time. Set `HEGEMONY_AUDIT_LOG_MIRROR` to also write every committed entry to
the structured log for shipping to an external system. The `logs` compose
overlay sends that log to a SIEM over syslog, Splunk HEC or OTLP, and marks
these entries so the SIEM can file them apart. A large entry is shortened in
that log line only, and marked `details_truncated` if its details were cut; the
audit log keeps it whole. See [Log Shipping](../deployment/log-shipping.md).

## Exporting the log

`GET /audit-logs/export` hands the log out in bulk, for a SIEM (Security
Information and Event Management system) or an archive that pulls on a
schedule. It returns entries in journal order, after a cursor the client
keeps, as NDJSON (one JSON object per line, the default) or as CSV
(`format=csv`). A call returns at most `limit` entries (500 by default,
1,000 at most); the client calls again until it has caught up.

Each entry carries a journal position, `seq`: 1, 2, 3, ... with no gaps.
The time of an entry (`ts`) is not a safe cursor: it is set when the entry
is written, and a slow transaction can commit an entry older than one
already read. `seq` is given only once an entry has committed, so a client
that resumes after the last `seq` it read never misses one.

Numbers are given on demand: each export call first numbers the entries
committed since the last call, up to 10,000 of them, oldest `ts` first. So
`seq` follows the entries' time, not the order their transactions
committed: an entry whose transaction commits late can get a lower number
than one that committed before it, if both wait for the same call. An entry
stays unnumbered until some export call reaches it, and a call that leaves
entries waiting answers `X-Hegemony-Export-Complete: false`; keep calling
until it says `true`.

The response headers carry the cursor:

| Header | Meaning |
| --- | --- |
| `X-Hegemony-Next-After-Seq` | The `after_seq` to ask with next time. Keep it. |
| `X-Hegemony-Export-Complete` | `true` when the call reached the newest entry, `false` when more are waiting, either past a full page or still to be numbered. |
| `X-Hegemony-Oldest-Seq` | The lowest `seq` still kept. Above `after_seq + 1`, retention removed entries this client never read. |

The filters `start_date`, `end_date`, `actions`, `outcomes`,
`resource_types`, `event_types` and `org_ids` narrow the export as they
narrow the list. With a filter, the cursor still moves past the entries
that did not match, so the next call does not read them again.

Which entries a [personal access token](../guides/api-tokens.md) exports
depends on how it was made. A token bound to an organization with the
`auditor` scope exports that organization's entries. For every
organization's entries and the platform's own, a platform admin makes a
**platform auditor token**: **Platform (all organizations)** with `auditor`
as its only scope. It reads and exports the whole audit log: every other
organization-scoped route refuses it with 403, and it cannot change
anything. Platform routes keep their own policy, so one open to any
signed-in caller, such as `GET /system/version`, also answers it. Adding a
second scope such as `viewer` makes it an ordinary platform token, which
reads no organization; adding `admin` makes it a platform admin's token.
Send it without `X-Org-Id`. A platform admin's token with the `admin` scope
also exports everything, but it can change anything too, so prefer the
platform auditor token for a SIEM.

A loop that pulls everything into a file:

```bash
cursor=0
while :; do
  # --fail stops on an HTTP error, so an error page never lands in the file.
  curl -sS --fail -D headers.txt -o page.ndjson -H "Authorization: Bearer $HEGEMONY_TOKEN" \
    "https://hegemony.example.com/api/audit-logs/export?after_seq=$cursor&limit=1000" \
    || { echo "export failed; resume with after_seq=$cursor" >&2; exit 1; }
  next=$(awk -F': ' 'tolower($1)=="x-hegemony-next-after-seq" {print $2}' headers.txt | tr -d '\r')
  complete=$(awk -F': ' 'tolower($1)=="x-hegemony-export-complete" {print $2}' headers.txt | tr -d '\r')
  # Keep the page only with a numeric cursor and a true/false completion flag.
  case $next in ''|*[!0-9]*) echo "bad cursor; resume with after_seq=$cursor" >&2; exit 1 ;; esac
  case $complete in true|false) ;; *) echo "bad header; resume with after_seq=$cursor" >&2; exit 1 ;; esac
  cat page.ndjson >> audit.ndjson
  cursor=$next
  [ "$complete" = true ] && break
done
echo "resume next time with after_seq=$cursor"
```

Each NDJSON line is a `hegemony.v1` object, the form an entry takes outside
the platform:

```json
{"schema":"hegemony.v1","id":"3f6c...","seq":1042,"time":"2026-12-18T09:14:03.120511Z",
 "org_id":"00000000-0000-0000-0000-000000000001","event_type":"entity.updated",
 "action":"update","outcome":"success",
 "actor":{"sub":"kc-alice","username":"alice","auth_method":"jwt"},
 "client":{"ip":"192.0.2.7","user_agent":"Mozilla/5.0 ..."},
 "resource":{"type":"device","id":"9b1e...","name":"edge-1"},
 "details":{"before":{...},"after":{...},"changes":{...}}}
```

(Shown on several lines here; the export writes each object on one line.)
`id` stays the same in every export, so a receiver drops duplicates by it.
Fields are only ever added to `hegemony.v1`; removing or renaming one would
be a new schema name. The CSV export has one row per entry with the same
fields flattened, and `details` as one JSON cell. A cell that a spreadsheet
would run as a formula starts with `'`.

Exporting is the `audit_log:export` action, which the **auditor** role holds
by default. It reads exactly the entries the caller may read in the list: an
organization member gets the active organization's entries, a platform
admin or a platform auditor token all of them. For an organization member
the numbers skip the entries of other organizations, so only a platform-wide
export shows every `seq`.
Export calls are not themselves audit entries, since a SIEM polling every
minute would fill the log with its own reads. Each call is written to the
structured log instead.

## Streaming the log

Instead of pulling the export, the platform can push every entry to one or
more **audit sinks**: a SIEM, a log collector or a syslog server. A platform
admin adds them under **Settings → Audit Streaming**. Sinks are platform-wide:
each receives every organization's entries, so only a platform admin sees or
changes them, and adding, changing or deleting one needs a fresh sign-in.

Each sink has a type, an event format and the type's own settings. Types come
from audit sink plugins (the `hegemony.audit_sinks` entry-point group, see
[plugins](../guides/plugins.md)); the page lists what the installed plugins
provide, including presets such as a Splunk or Elastic endpoint built on a
general transport. The formats this version writes are:

| Format | What the receiver gets |
| --- | --- |
| `hegemony.v1` | the export's own JSON object, one per event |
| `cloudevents.v1` | that object as `data` in a CloudEvents 1.0 envelope (`source` `urn:hegemony:<instance>`, `type` `sh.hegemony.audit.<event_type>`) |
| `cef` | one ArcSight CEF line, for syslog receivers |

A credential field takes a secret reference, never the value:
`{{ secret('openbao://siem/token') }}` (any path, since sinks belong to no
organization), `{{ env('SIEM_TOKEN') }}` or `{{ file('siem-token') }}`. The
audit entry for a change masks those fields too. TLS trusts the public CAs
(certificate authorities) that ship with the API. For a receiver with a
private CA, set `SSL_CERT_FILE` (one bundle file) or `SSL_CERT_DIR` (a
directory prepared with `openssl rehash`) on the API. The directory is ignored
while `SSL_CERT_FILE` is set. Either one **replaces** the public CAs, so
include them as well if another sink needs them. An organization's Trusted CAs
do not apply, because a sink belongs to no organization. A sink may not point at
loopback, link-local (cloud metadata) or multicast addresses unless
`HEGEMONY_AUDIT_STREAM_ALLOW_LOCAL_DESTINATIONS` is on; private ranges are
fine. The platform looks the host name up, checks every address it answers,
and the sink connects to those checked addresses, so a DNS answer that changes
a moment later cannot point it elsewhere. **Test** runs the type's connection
check against the saved settings and sends no entries.

**Delivery.** One API instance at a time sends (it holds a lease in the
database, renewed every third of `HEGEMONY_AUDIT_STREAM_LEASE_SECONDS` while
it sends; another instance takes over within that time when it stops). Every
`HEGEMONY_AUDIT_STREAM_POLL_SECONDS` it numbers new entries and sends each due
sink the entries after its checkpoint, in `seq` order, in batches the type
limits. Each sink sends on its own, so a slow receiver holds up only its own
sink; a sink with a backlog gets its next batch as soon as the last one is
confirmed. The checkpoint moves only by what the receiver confirmed, so
delivery is **at least once**: after a crash a batch may arrive again, and the
receiver drops repeats by `id`. A new sink starts from **new entries only** or
from **every entry still held**.

**Failures.** A receiver that is down, slow or busy puts the sink in
**Retrying**: it waits 2 seconds, then twice as long after each further
failure, up to `HEGEMONY_AUDIT_STREAM_MAX_BACKOFF_SECONDS`, and at least as
long as the receiver asked. A refusal that resending will not fix (credentials
refused, endpoint not found, certificate not trusted) puts it in **Failing**:
nothing more is sent until an admin saves a change to it, and an
`audit_stream.sink_failing` entry records the error. The page shows each
sink's state, its last error and how many entries it has not received yet.

**Retention.** While a sink is enabled, retention keeps the entries it has not
received, even past `HEGEMONY_AUDIT_RETENTION_DAYS`, for at most
`HEGEMONY_AUDIT_STREAM_MAX_HOLD_DAYS` more (30 by default). After that they
are deleted as usual, and the sink's next delivery records an
`audit_stream.gap` entry (action `prune`, outcome `failure`) naming the
missing `seq` range, so the receiver can tell a gap from silence. A disabled
sink holds nothing. A sink whose plugin is no longer installed can still be
turned off or deleted, but not changed otherwise.
`HEGEMONY_AUDIT_STREAM_ENABLED=false` stops the sending loop on an instance,
for example on a read-only replica.

### Monitoring the stream

With `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` set (the compose examples point it
at the bundled collector), the API sends these metrics over OTLP
(OpenTelemetry Protocol) once a minute. The bundled collector serves them for
Prometheus at `otel-collector:8889/metrics`, under these names:

| Metric | What it counts |
| --- | --- |
| `hegemony_audit_stream_lag` | entries an enabled sink has not received yet, per `sink_name` |
| `hegemony_audit_stream_sinks` | sinks per `sink_state`: `healthy`, `retrying`, `failing` or `disabled` |
| `hegemony_audit_stream_leader` | 1 on the API instance holding the delivery lease, 0 on the others |
| `hegemony_audit_stream_delivered_total` | entries receivers confirmed, per sink |
| `hegemony_audit_stream_failures_total` | failed sends, per sink; `failure_permanent="true"` when the failure stopped the sink |
| `hegemony_audit_stream_missed_total` | entries retention deleted before the sink received them |

Only the instance holding the lease reports the lag and sink counts, at most
15 seconds old, so each sink has one series however many API instances run.
An instance whose passes fail (database unreachable, say) stops reporting
itself as the lease holder at once, and one whose pass hangs stops when the
lease it last renewed runs out, so `HegemonyAuditStreamNoLeader` fires
instead of old figures standing in for a stalled stream. The bundled
collector drops a series two minutes after its last update
(`metric_expiration`), so an instance that stopped without a clean shutdown
still counts as the lease holder for up to that long.
The sink alerts read only the series of the instances reporting themselves
as lease holder. A former holder that is still running reports 0 with its next
export (once a minute by default), and from the first evaluation after
Prometheus scrapes that export its last figures raise no alert. One that died keeps
reporting 1 until the collector drops it, so for up to two minutes its last
figures (read from the same database, at most that old) count as well. `promtool test rules
deploy/prometheus/audit-stream.rules.test.yml` checks the rules.

The rules tell instances apart by the `job` and `instance` labels the
collector sets from each process. Prometheus renames those to `exported_job`
and `exported_instance` unless the scrape job for the collector sets
`honor_labels: true`, and without them every instance looks like the lease
holder:

```yaml
scrape_configs:
  - job_name: otel-collector
    honor_labels: true
    static_configs:
      - targets: ["otel-collector:8889"]
```

Lag counts every committed entry an enabled sink has not received, numbered
or not.

[`deploy/prometheus/audit-stream.rules.yml`](../../deploy/prometheus/audit-stream.rules.yml)
holds ready alert rules; load it through Prometheus `rule_files` and tune the
thresholds:

| Alert | Fires when |
| --- | --- |
| `HegemonyAuditStreamNoLeader` | no instance has held the lease for 5 minutes, so nothing is sent |
| `HegemonyAuditSinkFailing` | a sink stopped after a permanent error |
| `HegemonyAuditSinkRetrying` | a sink has been retrying for 15 minutes |
| `HegemonyAuditSinkDisabled` | a sink has been turned off for an hour, so its receiver misses entries |
| `HegemonyAuditSinkLagging` | a sink is over 10,000 entries behind and not catching up |
| `HegemonyAuditSinkMissedEntries` | retention deleted entries a sink never received |

## Access decisions

A refused request is recorded too. When a signed-in caller lacks the role,
the organization membership, or the platform standing a route requires, the
`403` is written as an `authz.denied` entry (action `access`, outcome
`denied`) whose object is the route itself, for example
`POST /orgs/{org_ref}/members`, with the roles required, the roles the
caller had, the reason, and the organization concerned. A personal access
token that is revoked or expired still names its owner, so its `401` is an
`auth.failed` entry attributed to that token. Requests with no credential,
a malformed header, an unknown token, or an invalid identity-provider token
name nobody; they go to the structured log under `hegemony.audit` only.

The same holds for the platform's own services on the internal routes. A
missing or invalid service token names nobody and is logged only. A worker
or the scheduler that presents a valid token on a route not listed for its
kind (`apps/api/auth/internal_access.yaml`) is refused with `403` and written as an `authz.denied` entry with the actor
`service:worker` or `service:scheduler` and the reason
`service_route_forbidden`.

A route an administrator switched off through a
[permission override](../architecture/auth.md#the-disabled-policy) is recorded
the same way. That check runs before authentication, so the entry names the
address the request came from rather than a person, but a kill switch firing is
exactly the refusal an auditor asks about.

Repeated denials by the same caller on the same route within
`HEGEMONY_AUDIT_DENIAL_THROTTLE_SECONDS` (ten seconds by default) are
counted rather than written one by one: the first entry after the window
carries a `suppressed_count`, so a retry loop is one entry with a number,
never a flood and never a gap.

Sign-in itself leaves a trace. The first request from a new identity
records `user.provisioned` for the local user row it created; joining the
default organization on first login records `org.member_added` with
`source: auto_join`; and memberships granted, re-ranked, or removed through
an identity-provider group mapping record `org.member_added`,
`org.member_role_changed`, or `org.member_removed` with `source: idp`, each
with the membership's state before and after.

## Retention and immutability

Entries are kept forever unless `HEGEMONY_AUDIT_RETENTION_DAYS` sets a
window. With a window set, the `audit_log_retention` maintenance job deletes
older entries in bounded batches on its own interval, and a platform admin can
run the same pass on demand from the **Stats & Cleanup** panel; either way the
deletion is recorded as an `audit_log.pruned` entry naming how many rows went
and up to which date. The
[maintenance jobs reference](../reference/maintenance-jobs.md) lists the job's
interval setting. Everyone else who may read the log sees a **Stats** panel
counting the active organization's entries, without the cleanup.

On PostgreSQL the table is append-only at the database level: a trigger
refuses every update and delete except from the retention pass, and the one
update that gives an entry its `seq`: the column may be set once, on an entry
that has none, with nothing else changed. That guards
against accidental changes from application code, not against someone
holding the database credential itself.

## Who can see it

Reading the audit log is the `audit_log:view` action, granted to the
**auditor** role - and so to **operator**, **editor** and **admin**, which include it.
Viewers and approvers cannot open it. Access is read-only and follows the
organization:

- A member of an organization reads that organization's entries while it is
  the active one: the list with its filters, a single entry, the statistics,
  and the **History** card on an object's page. Entries of other
  organizations and platform-level entries are not shown; asking for one
  answers *not found*, and the **Organization** filter offers only the active
  organization. A member of several organizations switches the active one to
  read each.
- A **platform admin** reads every organization's entries and the platform's
  own, and filters by organization. So does a **platform auditor token**
  (see [Exporting the log](#exporting-the-log)), read-only.
- Retention cleanup (the **Run Cleanup** button and
  `POST /audit-logs/cleanup`) deletes across every organization, so it
  stays with the platform admin; an organization admin does not see the
  button.

An entry carries the organization whose objects the operation changed: an
inventory provider, a personal access token bound to an organization, a
member added to one. Operations on the platform as a whole carry no
organization, even when performed while an organization is open in the web
app: permission overrides, the choice of which actions ask for a
[fresh sign-in](../architecture/auth.md#choosing-the-actions) (recorded as
`permission_step_up_override`, with the routes that asked before and after),
secret backends, extensions, platform settings changed under
[Platform Configuration](platform-configuration.md) (recorded as
`platform_setting`, with the value before and after), audit retention
cleanup, and global container images. Only a platform admin, or a platform
auditor token, sees those. A
configuration import records each resource it changes under the organization
it imported into, and the import itself, which also covers the platform's
sections, at platform level.

Bulk export is a separate action, `audit_log:export`, so an administrator can
allocate it apart from reading the log (see [Exporting the log](#exporting-the-log)). The
[permissions reference](../reference/rbac.md) lists the full role matrix, and
an administrator can reallocate `audit_log:view` and `audit_log:export` under
**Settings → Permissions** like any other action.

## Related

- [Organizations](../guides/organizations.md) - how events are scoped to an
  organization and what platform-level means.
- [Permissions reference](../reference/rbac.md) - the role matrix.
