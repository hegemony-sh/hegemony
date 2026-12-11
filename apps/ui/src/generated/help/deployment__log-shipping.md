<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/deployment/log-shipping.md (transformed for the in-app Help drawer).
-->

# Log Shipping

Hegemony's services write their logs to standard output as one JSON object per
line. Docker keeps those lines in a file per container and rotates it. The
optional `logs` overlay reads the files with the OpenTelemetry Collector the
`otel` overlay already runs, and sends them to a SIEM (security information and
event management system) or any log store: over syslog, to Splunk's HTTP Event
Collector (HEC), or over OTLP (the OpenTelemetry protocol).

The services do not talk to the SIEM themselves. The logs they write have
already been through the secret redactor in `packages/core/logging_setup.py`,
and the collector ships those same lines unchanged, so a SIEM receives exactly
what `docker compose logs` shows.

## What is shipped

| Shipped | Not shipped |
| --- | --- |
| The log of every container in this stack: API, worker, scheduler, UI, Keycloak, OpenBao, Temporal, PostgreSQL and the rest | Containers on the same host that are not part of the stack, another Hegemony stack included (dev beside prod): each stack's collector ships only its own compose project |
| Audit entries, when `HEGEMONY_AUDIT_LOG_MIRROR=true` (logger `hegemony.audit`) | The collector's own log, and `openbao-token`'s, which prints a live OpenBao token |
| Failed sign-ins that name nobody (no credential, unknown token), which are always logged under `hegemony.audit` | Run events, step output and evidence: they stay in the database and object store |
| Entries the audit trail could not commit, which are always logged | Lines written before the overlay first started |

The [audit log](../features/audit-log.md) in the database stays the record of
truth. The mirror is a copy for a SIEM to search, correlate and keep.

## How it works

1. Every compose file gives each container Docker's `json-file` log driver
   with rotation (`x-logging` at the top of the file). Each line also carries
   the compose service and project names as labels.
2. The `logs` overlay (`deploy/compose/docker-compose.logs.yml`) mounts
   `/var/lib/docker/containers` read-only into the collector and adds two
   configuration files to it: `otel-collector/logs.yaml` and the export file
   named by `HEGEMONY_LOG_EXPORT_CONFIG`.
3. `logs.yaml` keeps only lines that carry the labels with this stack's
   compose project name (Compose passes it to the collector), drops the
   collector's own, sets `service.name` and `service.namespace` from the labels, reads the
   level from JSON lines to set each record's severity, and marks audit
   entries with `hegemony.audit=true`.
4. The export file adds the exporter for your destination.

The collector remembers how far it has read each file (volume
`otel-log-state`), so a restart neither repeats nor skips lines. It also reads
the rotated files Docker keeps, so lines that rotated out of the current file
while it was stopped are still shipped. When the destination is down, each
exporter queues in memory and retries; once that queue is full, the collector
pauses reading and resends rather than dropping lines, which wait in Docker's
files meanwhile.

## Log rotation

Rotation applies to every stack, with or without the overlay:

| Variable | Default | Meaning |
| --- | --- | --- |
| `HEGEMONY_LOG_MAX_SIZE` | `50m` | Size at which Docker starts a new log file for a container |
| `HEGEMONY_LOG_MAX_FILES` | `3` | Files kept per container, the current one included |

A container therefore keeps at most `HEGEMONY_LOG_MAX_SIZE` ×
`HEGEMONY_LOG_MAX_FILES` of log on the host. The collector reads a file as it
is written, and reads rotated files too, so rotation loses nothing while the
collector keeps up. If the collector is down, or the destination is, for long
enough that a container writes more than that, the oldest lines are gone
before they are shipped.

A change to these variables reaches a container only when it is recreated
(`docker compose up -d --force-recreate`).

## Turn it on

1. Add `otel,logs` to `SERVICES`, in that order: `logs` adds to the collector
   the `otel` overlay defines, and both launchers refuse it otherwise.

   ```bash
   task compose:prod:up SERVICES=auth,s3,otel,logs
   ```

2. With no other setting the overlay uses `logs-export/debug.yaml`, which
   sends nothing anywhere and prints a count of shipped records to the
   collector's own log. Check that the count grows:

   ```bash
   task compose:prod:logs SERVICES=auth,s3,otel,logs -- otel-collector
   ```

3. Pick a destination below, set its variables in `.env.prod`, and restart the
   collector.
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
  otel-collector:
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
  `hegemony:text` for plain text (Keycloak, Temporal, PostgreSQL);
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

- **The collector runs as root** with the overlay, because Docker's log files
  are readable by root only. It gets `/var/lib/docker/containers` read-only
  and no Docker socket, so it cannot control containers.
- **That folder holds every container's environment, not only its log.** Each
  container's `config.v2.json` there lists its environment variables, so the
  collector can read every secret passed that way: this stack's env file
  (database passwords, client secrets and the rest) and those of every other
  container on the host. The `include` pattern limits what the collector ships,
  not what it can read. Treat the collector as holding the platform's secrets:
  keep its image pinned, keep its OTLP ports (4317, 4318) off public networks,
  and run the stack on a host of its own. Passing secrets as files
  (`/run/secrets/`) instead of environment variables keeps them out of that
  folder.
- **It can read other workloads' logs.** The collector drops lines without
  this stack's labels and project name, but it can read them.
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
