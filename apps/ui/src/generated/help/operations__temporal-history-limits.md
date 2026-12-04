<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/operations/temporal-history-limits.md (transformed for the in-app Help drawer).
-->

# Temporal Retention & History Limits

Approval gates can park a run for days. The graph engine parks on an
unbounded `wait_condition`, so a parked run adds O(1) history events per
approval decision — far below Temporal's per-execution history limits. Two
deployment-side settings back this up:

- **Namespace retention: 168h (7 days).** How long closed workflow
  histories stay queryable (`temporal workflow describe`, `handle.describe()`,
  run status reconciliation for recently finished runs). The Temporal console
  is closed by default and opened on demand — see
  [Temporal Admin Access](temporal-admin-access.md).
- **Raised history limits.** Warn at 51,200 events / 25 MiB and error at
  262,144 events / 100 MiB, so a slow event leak degrades into server-log
  warnings instead of killing multi-day runs.

## New deployments

Nothing to do. In both compose files the `temporal-namespace` one-shot creates
the namespace with the retention:

```sh
temporal operator namespace create -n "$NAMESPACE" --retention 168h
```

and the `temporal` service loads the mounted dynamic config at boot:

```yaml
environment:
  - DYNAMIC_CONFIG_FILE_PATH=/etc/temporal/config/dynamicconfig/custom.yaml
volumes:
  - ./temporal/dynamicconfig.yaml:/etc/temporal/config/dynamicconfig/custom.yaml:ro
```

## Changing retention on a running deployment

The retention **only applies when the namespace is created**. The
`temporal-namespace` one-shot leaves an existing namespace alone, so
recreating it does not change retention. Deployments that started on
`temporalio/auto-setup` before it carried `DEFAULT_NAMESPACE_RETENTION=168h`
have its 24h default. Update it in place, through the `temporal-namespace`
service, which brings the Temporal CLI (the server image has none) and the
frontend address:

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  run --rm --no-deps --entrypoint temporal temporal-namespace \
  operator namespace update -n default --retention 168h
```

The dynamic-config half needs no manual step: recreate the service
(`docker compose up -d temporal`) so the volume mount and
`DYNAMIC_CONFIG_FILE_PATH` take effect. Temporal also hot-reloads the file
while running (~60s poll), so later edits to
`deploy/compose/temporal/dynamicconfig.yaml` apply without a restart.

## Verifying

Retention shows 168h0m0s:

```bash
docker compose -f docker-compose.prod.yml --env-file .env.prod \
  run --rm --no-deps --entrypoint temporal temporal-namespace \
  operator namespace describe -n default
```

Dynamic config loaded — the server logs each key it picks up:

```bash
docker logs <temporal-container> 2>&1 | grep -i "dynamic config"
```

The keys in `deploy/compose/temporal/dynamicconfig.yaml`
(`limit.historyCount.warn/error`, `limit.historySize.warn/error`) are
verified against Temporal server v1.32.2. A typo'd key is silently ignored,
so check the file when bumping the server image:

```bash
docker run --rm -v "$PWD/deploy/compose/temporal/dynamicconfig.yaml:/d.yaml:ro" \
  --entrypoint temporal-server temporalio/server:1.32.2 validate-dynamic-config /d.yaml
```
