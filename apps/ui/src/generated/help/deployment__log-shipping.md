<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/deployment/log-shipping.md (transformed for the in-app Help drawer).
-->

# Log Shipping

Hegemony's services write their logs to standard output as one JSON object per
line. Docker keeps those lines in a file per container and rotates it. With the
optional `logs` overlay, Docker also sends every line to `log-shipper`, an
OpenTelemetry Collector of its own, which passes them on to a SIEM
(security information and event management system) or any log store: over
syslog, to Splunk's HTTP Event Collector (HEC), or over OTLP (the OpenTelemetry
protocol).

The services do not talk to the SIEM themselves. The logs they write have
already been through the secret redactor in `packages/core/logging_setup.py`,
and the collector ships those same lines unchanged, so a SIEM receives exactly
what `docker compose logs` shows.

## What is shipped

| Shipped | Not shipped |
| --- | --- |
| The log of every container in this stack: API, worker, scheduler, UI, Keycloak, OpenBao, Temporal, PostgreSQL and the rest | Containers on the same host that are not part of the stack, another Hegemony stack included (dev beside prod): each stack's collector ships only its own compose project |
| Audit entries, when `HEGEMONY_AUDIT_LOG_MIRROR=true` (logger `hegemony.audit`) | The logs of `log-shipper` itself, of the `otel` overlay's collector (a dump of the traces it receives), and of `openbao-token`, which prints a live OpenBao token |
| Failed sign-ins that name nobody (no credential, unknown token), which are always logged under `hegemony.audit` | Run events, step output and evidence: they stay in the database and object store |
| Entries the audit trail could not commit, which are always logged | Lines written before the overlay first started |

The [audit log](../features/audit-log.md) in the database stays the record of
truth. The mirror is a copy for a SIEM to search, correlate and keep.

## How it works

1. Every container takes its logging from `deploy/compose/logging/` through
   Compose's `extends`. `HEGEMONY_LOG_DRIVER` picks the file: `json-file.yml`
   by default, a rotated local file, or `fluentd.yml`, which sends each line
   to `log-shipper` and keeps a rotated local copy for `docker logs`. Either
   way each line carries the compose service and project names as labels.
2. With `logs` in `SERVICES`, `dc.sh` and the compose Taskfile set
   `HEGEMONY_LOG_DRIVER=fluentd`. The overlay
   (`deploy/compose/docker-compose.logs.yml`) adds the `log-shipper` service.
   Its Fluent Forward port is published on the host's loopback
   (`127.0.0.1:24224`), where the Docker daemon delivers the lines, and it
   sits alone on a network of its own. It reads two configuration files:
   `otel-collector/logs.yaml` and the export file named by
   `HEGEMONY_LOG_EXPORT_CONFIG`.
3. `logs.yaml` keeps only lines that carry the labels with this stack's
   compose project name (Compose passes it to `log-shipper`), sets
   `service.name` and `service.namespace` from the labels, reads the level from
   JSON lines to set each record's severity, and marks audit entries with
   `hegemony.audit=true`.
4. The export file adds the exporter for your destination.

`log-shipper`, the `otel` overlay's `otel-collector` and `openbao-token`
always log to a local json-file: `log-shipper` would otherwise ship its own
output back to itself, `otel-collector` dumps every trace it receives, and
`openbao-token` prints a live OpenBao token. The `logs` overlay does not need
the `otel` overlay.

Docker sends lines in the background, so a container starts and runs while
the collector is down. It holds up to `HEGEMONY_LOG_FORWARD_BUFFER` lines per
container in memory, retries until the collector is back, and resends any line
the collector did not acknowledge.

The collector acknowledges a line once it holds it in memory, not once the
destination has it. Shipping is therefore best effort, and a line is lost from
the shipped copy (the local copy still has it, until it rotates) when:

- Docker holds more than `HEGEMONY_LOG_FORWARD_BUFFER` lines for a container
  while the collector is unreachable;
- the collector stops or crashes while lines wait in its batch or export queue;
- the destination is down long enough that an exporter's in-memory queue
  fills, after which the exporter drops batches.

The audit log in the database is the record that must not lose an entry; the
shipped mirror is a copy for searching and alerting. For a complete copy, pull
the log through the [export API](../features/audit-log.md#exporting-the-log):
it resumes from a cursor and misses no entry.

Docker splits a line longer than 16 KiB into parts, and the collector cannot
join them again. Each part is shipped as its own record with the attributes
`partial_message`, `partial_id`, `partial_ordinal` and `partial_last`, and a
split JSON line gets neither a severity nor the audit mark. Splunk and OTLP
keep those attributes, so the parts can be joined by `partial_id` there;
syslog carries only the text.

Mirrored audit entries (`audit_entry_committed`) are kept under that limit: the
API shortens an entry whose log line would exceed 14 KiB. It first cuts a user
agent over 256 characters, which then ends in `…`. If the line is still too
long, it shortens `details_json`: the largest values are replaced by their
`sha256` digest and size, the `before` and `after` states first and the field
names in `changes` last; if that is not enough, `details_json` is empty. Only a
line with shortened details carries `details_truncated: true` and
`details_original_bytes`, the size of the full `details_json`. The entry's id,
event type, actor, resource and outcome are always complete.

The database keeps the entry as it was recorded. To fetch it, take `audit.id`
from the line and call `GET /audit-logs/{id}` with an account that may read the
[audit log](../features/audit-log.md).

Entries that never reached the database (`audit_entry_rolled_back`,
`audit_entry_orphaned`, `audit_write_failed`) are not shortened, because the log
line is their only record. A long one is still split.

## Which lines are JSON

Only a line that starts with `{` and carries `level` gets a severity; any
other line is shipped as plain text with none.

| Service | Its lines |
| --- | --- |
| API, worker, scheduler | JSON (`packages/core/logging_setup.py`), the API's access log included |
| UI (production image) | The nginx access log is JSON with logger `hegemony.ui.access`: `ts`, `level` (`INFO`, `WARNING` for a 4xx answer, `ERROR` for a 5xx), `logger`, `msg` written as the API writes its access line, `method`, `path`, `status_code`, `bytes`, `duration_s`, `client_ip`, `user_agent`, `x_forwarded_for` and `request_id`. The security-header warnings at start are JSON too (`hegemony.ui.security_headers`). |
| UI, plain text | The nginx error log, which nginx cannot write as JSON, and the start-up lines of the nginx image's own `/docker-entrypoint.d` scripts |
| egress-nflog | JSON: the entrypoint's own lines (`hegemony.egress_nflog`) and ulogd's daemon log, with ulogd's level (`hegemony.egress_nflog.ulogd`) |
| Keycloak, Temporal, PostgreSQL | Plain text |

The UI's access log names the path without its query string. The SSE streams
take a single-use session ticket as `?ticket=`, and nginx cannot mask one
parameter the way the API does; the API logs every `/api` request again with
the query string and the ticket masked. The token in a webhook's trigger URL
is masked in the path, along with the rest of the path after `/hooks/`, and
file download links are not logged at all. The nginx error log is off for
download links; elsewhere an upstream failure is logged with the full request
line, query string included.

egress-nflog's packet records do not go to its container log: ulogd writes
them to the stream file on the shared volume, which the worker reads. The
entrypoint's shell stays PID 1 and supervises ulogd: it passes `docker stop`'s
signal and `SIGHUP` on to ulogd, and once ulogd has exited it waits up to five
seconds for ulogd's last lines, a fatal error at start included, to be logged,
then exits with ulogd's status.

The development UI (the Vite dev server) writes plain text.

## Log rotation

Rotation applies to every stack, with or without the overlay. With it, the
same limits apply to the local copy Docker keeps for `docker logs`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HEGEMONY_LOG_MAX_SIZE` | `50m` | Size at which Docker starts a new log file for a container |
| `HEGEMONY_LOG_MAX_FILES` | `3` | Files kept per container, the current one included |

A container therefore keeps at most `HEGEMONY_LOG_MAX_SIZE` ×
`HEGEMONY_LOG_MAX_FILES` of log on the host. Shipping does not read these
files, so rotation never costs a shipped line.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HEGEMONY_LOG_FORWARD_PORT` | `24224` | Host loopback port where the collector takes lines from Docker |
| `HEGEMONY_LOG_FORWARD_BUFFER` | `100000` | Lines Docker holds in memory per container while the collector is unreachable |

A change to these variables reaches a container only when it is recreated
(`docker compose up -d --force-recreate`).

## Turn it on

1. Add `logs` to `SERVICES`:

   ```bash
   task compose:prod:up SERVICES=auth,s3,otel,logs
   ```

2. With no other setting the overlay uses `logs-export/debug.yaml`, which
   sends nothing anywhere and prints a count of shipped records to the
   `log-shipper`'s own log. Check that the count grows:

   ```bash
   task compose:prod:logs SERVICES=auth,s3,otel,logs -- log-shipper
   ```

3. Pick a destination below, set its variables in `.env.prod`, and restart
   `log-shipper`.

Turning the overlay on or off changes every container's logging, so `up -d`
recreates them all. Do not set `HEGEMONY_LOG_DRIVER` in the env file: the
launchers set it from `SERVICES` and refuse an env file that sets it, because
`json-file` under the overlay would ship nothing. If you run `docker compose`
yourself, export `HEGEMONY_LOG_DRIVER=fluentd` together with the overlay, and
run it from `deploy/compose` (or pass that as `--project-directory`), where
`./logging/` is found.

The overlay needs Docker Engine 20.10 or later, which keeps a local copy of
logs sent through the `fluentd` driver. It is tested with rootful Docker on
Linux, where the daemon reaches the collector on the host's loopback.
4. To ship audit entries too, set `HEGEMONY_AUDIT_LOG_MIRROR=true` and restart
   the API.

## Destinations

Each destination is one file in `deploy/compose/otel-collector/logs-export/`.
Set `HEGEMONY_LOG_EXPORT_CONFIG` to its path, relative to `deploy/compose`.

| File | Sends | Variables |
| --- | --- | --- |
| `debug.yaml` | Nothing; counts records in the collector's log | none |
| `syslog.yaml` | RFC 5424 syslog over TLS (RFC 5425), length-prefixed | `HEGEMONY_LOG_EXPORT_HOST`, `HEGEMONY_LOG_EXPORT_PORT` |
| `syslog-tcp.yaml` | RFC 5424 syslog over plain TCP, one message per line | `HEGEMONY_LOG_EXPORT_HOST`, `HEGEMONY_LOG_EXPORT_PORT` |
| `splunk-hec.yaml` | Splunk HTTP Event Collector | `HEGEMONY_LOG_EXPORT_ENDPOINT`, `HEGEMONY_LOG_EXPORT_TOKEN`, `HEGEMONY_LOG_EXPORT_INDEX` |
| `otlp.yaml` | OTLP over HTTP, for another collector or a backend that takes OTLP | `HEGEMONY_LOG_EXPORT_ENDPOINT` |

### Syslog

Each message is the original log line with a syslog header:

```text
<110>1 2026-12-11T21:41:42.640957Z hegemony api - - - {"level":"INFO","logger":"hegemony.audit",...}
```

- The app name is the compose service (`api`, `worker`, `keycloak`, ...).
- The host name is the compose project, so several stacks on one host stay
  apart.
- The priority is facility `local0` (16) with the record's severity: debug
  135, info 134, warning 132, error 131, critical 130. Audit entries use
  facility `log audit` (13) at info, priority 110, so a receiver can file them
  apart.

`syslog.yaml` checks the receiver's certificate against the collector image's
CA bundle. For a certificate from a private CA, copy the file next to it, add
`ca_file: /etc/otelcol/syslog-ca.crt` under `tls`, and mount the CA with a
compose file of your own, which `dc.sh` takes through `EXTRA_FILES`
(`EXTRA_FILES="-f ./docker-compose.siem-ca.yml"`):

```yaml
services:
  log-shipper:
    volumes:
      - /etc/hegemony/siem-ca.crt:/etc/otelcol/syslog-ca.crt:ro
```

### Wazuh

Wazuh's manager takes syslog over plain TCP or UDP and has no TLS on that
listener, so use `syslog-tcp.yaml` on a network you trust. Where the logs
cross one you do not, put a TLS-terminating relay such as rsyslog in front of
the manager and use `syslog.yaml` instead.

1. In the manager's `ossec.conf`, accept syslog from the Hegemony host:

   ```xml
   <remote>
     <connection>syslog</connection>
     <port>514</port>
     <protocol>tcp</protocol>
     <allowed-ips>192.0.2.10/32</allowed-ips>
   </remote>
   ```

2. Restart the manager, then set:

   ```bash
   HEGEMONY_LOG_EXPORT_CONFIG=./otel-collector/logs-export/syslog-tcp.yaml
   HEGEMONY_LOG_EXPORT_HOST=wazuh-manager.example.com
   HEGEMONY_LOG_EXPORT_PORT=514
   ```

3. Wazuh stores what arrives in its archives only when `logall` or
   `logall_json` is on. To raise alerts, add decoders and rules for the
   fields you care about, such as `logger`, `level` and `action`, and check
   them with `wazuh-logtest` against a line from the collector.

### Splunk

1. In Splunk, create an HEC token (Settings, Data inputs, HTTP Event
   Collector) and an index for it, for example `hegemony`, and allow the token
   to write to that index.
2. Set:

   ```bash
   HEGEMONY_LOG_EXPORT_CONFIG=./otel-collector/logs-export/splunk-hec.yaml
   HEGEMONY_LOG_EXPORT_ENDPOINT=https://splunk.example.com:8088/services/collector
   HEGEMONY_LOG_EXPORT_TOKEN=<the HEC token>
   HEGEMONY_LOG_EXPORT_INDEX=hegemony
   ```

Each event arrives with:

- `source` set to the compose service;
- `sourcetype` `_json` for JSON lines, which Splunk parses into fields, and
  `hegemony:text` for plain text (Keycloak, Temporal, PostgreSQL, and the
  UI's nginx error log and start-up lines; see [Which lines are JSON](#which-lines-are-json));
- the fields `service.name`, `service.namespace`, `hegemony.audit` (on audit
  entries), `otel.log.severity.text` and `otel.log.severity.number`.

Search the audit trail with `index=hegemony hegemony.audit=true`.

The token is a secret: keep it out of version control, as for every other
secret in the env file. The exporter checks Splunk's certificate; a private CA
needs `ca_file` under `tls`, mounted as shown for syslog.

### OTLP

`otlp.yaml` sends the records to another OpenTelemetry Collector, or to a
backend that takes OTLP over HTTP, at `HEGEMONY_LOG_EXPORT_ENDPOINT`. The service names travel as
resource attributes and the severity as the record's own.

## Security

- **`log-shipper` gets only what Docker sends it.** It runs as its image's
  usual user and mounts nothing from the host: no Docker folder and no Docker
  socket. It never sees another container's environment or another
  workload's log.
- **Fluent Forward trusts the sender.** It has no authentication, and the
  service and project names on a line are whatever the sender says, so a
  sender that knows the project name can write lines that look like the API's
  audit mirror. That is why the port is reachable only by the Docker daemon:
  `log-shipper` sits alone on a network of its own, which Docker keeps apart
  from the stack's, so no container of the stack and no flow container behind
  the sandbox daemon can open it, and the port is published on `127.0.0.1`
  only, so nothing off the host reaches it.
- **The host's own processes can still reach the port.** Treat shell access
  to the host as able to add lines to the shipped log, `hegemony.audit` lines
  included. A SIEM should treat those lines as a copy to search and alert on;
  the audit log in the database is the record.
- **Use TLS** (`syslog.yaml`, an `https` HEC or OTLP endpoint) wherever the
  logs leave a trusted network. Logs name users, devices and client addresses
  (see [Personal data](personal-data.md)).
- **What a SIEM keeps is out of Hegemony's hands.** Its retention, access
  control and deletion follow the SIEM's own settings.

## Make your own destination

Copy an export file, change its exporter, and point
`HEGEMONY_LOG_EXPORT_CONFIG` at the copy. Keep the pipeline's processors from
`logs.yaml`: they hold the filter that keeps the collector from reading its
own output back, which would otherwise grow without end.
`tests/deploy/test_container_logging.py` checks the shipped files against
those rules.
