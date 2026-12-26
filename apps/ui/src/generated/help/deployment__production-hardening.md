<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/deployment/production-hardening.md (transformed for the in-app Help drawer).
-->

# Production Hardening

This guide collects every consciously-accepted development convenience in the
Hegemony stack that must be revisited before a production deployment. Each
section explains the risk, where it lives, and what to do about it.

The API refuses to start in production (`HEGEMONY_ENVIRONMENT=prod` or
`production`) with the most dangerous misconfigurations: disabled
authentication, a placeholder worker or scheduler client secret, a missing PAT
pepper, or wildcard CORS. The items below cannot be enforced automatically
and require operator attention.

## Credentials

### Demo and example credentials are public knowledge

The [demo environment file](https://github.com/hegemony-sh/hegemony-demo/blob/main/deploy/compose/.env.demo)
is maintained in the separate demo repository. Every value in it
(`objectstoreadmin`, `demo-worker-client-secret-not-for-production`, ...) is public.
The same applies to any value that ships in `.env.dev.example`.

For production:

- Start from `deploy/compose/.env.prod.example`, which leaves all
  credentials empty, and fill in every value.
- Generate secrets with `openssl rand -base64 32`. This applies to
  `HEGEMONY_WORKER_CLIENT_SECRET`, `HEGEMONY_SCHEDULER_CLIENT_SECRET`,
  `HEGEMONY_PAT_PEPPER`, and all database,
  Keycloak, and object store credentials. The pepper can be replaced later
  without breaking every token: see
  [Rotating the pepper](../development/api-tokens.md#rotating-the-pepper).
- Set `HEGEMONY_TF_STATE_ENCRYPTION_KEY` (32 random bytes, base64) unless
  the internal OpenBao or another Transit-capable secret backend wraps the
  keys of [managed Terraform/OpenTofu state](../features/terraform-state.md).
  The production default runs no internal OpenBao, so without the key every
  `tf.plan` with managed state fails. Back the key up with the database and
  never change it: the versions it wrapped become unreadable.
- Never reuse `.env.demo` or `.env.dev.example` values: the API rejects the
  known placeholder client secrets in production, but it cannot detect
  reused database or object store credentials.

### Worker and scheduler client secrets

The worker and the scheduler call the API's internal routes with tokens from
their own Keycloak clients, `hegemony-worker` and `hegemony-scheduler`
([Internal API Protection](../architecture/auth.md#internal-api-protection)).
Each logs in with a secret:

- `HEGEMONY_WORKER_CLIENT_SECRET`, needed by the worker and by `keycloak-init`;
- `HEGEMONY_SCHEDULER_CLIENT_SECRET`, needed by the scheduler and by
  `keycloak-init`.

Generate each with `openssl rand -base64 32`. With Compose, put both in the
env file the stack loads (`HEGEMONY_COMPOSE_ENV_FILE`, `.env.prod` by
default): `keycloak-init` gets them from it by interpolation, and the worker
and the scheduler load the same file through `env_file:`, so all three see
the same values. `docker-compose.auth.yml` refuses to start `keycloak-init`
without both. Have the deploy job write them into that file from its secret
store, and keep the file readable only by the deploying user (`chmod 600`),
rather than committing it. Do not rely on exporting them in the shell: `dc.sh`
and the Compose tasks (`deploy/compose/with-env-file.sh`) drop an exported
variable that the env file also sets, so the file's value wins, and a plain
`docker compose` would give the exported value to `keycloak-init` only. A
mounted Compose secret does not satisfy the interpolation either. With an
orchestrator, provide each service its variable from that orchestrator's
secret store. The API refuses to start in production if either is a
published placeholder. It does not need them itself, so an orchestrator can
leave them out of its environment.

To rotate a secret, change the variable and run `up` again: `keycloak-init`
sets each client's secret from its variable on every run. The worker or
scheduler picks up the new value when it restarts. A token it got with the
old secret stays valid until it expires (5 minutes by default).

The API keeps each kind to the internal routes `apps/api/auth/internal_access.yaml`
lists for it; both may read the platform configuration. On one Compose host
every platform service loads the same env file, which holds both secrets, so
the Compose files blank the secrets a service does not need: the worker gets
only `HEGEMONY_WORKER_CLIENT_SECRET`, the scheduler only
`HEGEMONY_SCHEDULER_CLIENT_SECRET`, and the API, `migrate` and the UI
neither. Someone with access to the Docker host or the env file still has
both; on Kubernetes, give each service its own secret.

## Flow-container sandbox

Every container a flow starts — `container.run` steps, lab nodes, images a step
builds — runs on a dedicated privileged `docker:dind` daemon, the `dind` service
from `deploy/compose/docker-compose.dind.yml`, and never on the host's Docker
daemon. That file is not an overlay you choose: `dc.sh` and the compose tasks
apply it to every stack, `SERVICES=core` included. There is no host-socket mode
to fall back to, so a stack that cannot run the sandbox does not run container
steps at all.

The sandbox needs two values from the env file, and compose refuses to render
the stack without either:

- `HEGEMONY_SHARED_WORKSPACE_VOLUME`, the volume name your base file declares
  (`hegemony-dev-…` / `hegemony-prod-…`; both `.env` examples set it). It is
  required rather than defaulted because one sandbox file serves both base
  files and the two must agree.
- `HEGEMONY_SANDBOX_TOKEN`, which `.env.prod.example` leaves empty for you to
  generate (`openssl rand -hex 32`). `dind-init` stamps it on the sandbox
  daemon's `hegemony-sandbox-marker` volume, and the worker and the image-prune
  job refuse a daemon that does not carry it, so an endpoint pointed at the
  wrong daemon is caught rather than used. It is a marker, not a credential,
  but give each stack its own: a token two stacks share would let either one
  attest the other's sandbox. Never reuse the dev example's placeholder.

The worker checks the sandbox before it connects to Temporal, and the two ways
it can fail are handled differently because only one of them can fix itself:

- **Misconfigured: the worker exits.** An empty
  `HEGEMONY_CONTAINER_DOCKER_HOST` or sandbox token, or a daemon that answers
  but is not the attested sandbox (the marker volume is missing or carries a
  different token), makes it log `Worker refused to start` and exit non-zero;
  its restart policy keeps retrying until the configuration is fixed. Waiting
  cannot cure any of these, and a worker that started anyway would take
  container steps it could only run somewhere else. The shipped compose files
  fill in `tcp://dind:2375` for an empty endpoint and refuse an empty token, so
  in practice this means a worker started some other way, an endpoint pointed
  at the wrong daemon, or a token changed after the sandbox was stamped (see
  [Rotating the sandbox token](#rotating-the-sandbox-token)).
- **Late: the worker starts degraded.** A sandbox that does not answer gets a
  bounded wait (`HEGEMONY_CONTAINER_DOCKER_WAIT_SECONDS`, 120 seconds by
  default), after which the worker starts anyway and keeps probing the sandbox
  in the background. It logs why the sandbox is not attested yet
  (`sandbox_attestation_probe_failed`) when a reason first appears or changes,
  and every five minutes while it lasts. Until the sandbox answers and passes
  the same attestation, every container step is refused (it fails at once and
  is not retried, whatever its step policy's `retries`, and its error quotes
  the last failure), and every other activity keeps working. The worker's
  heartbeat meanwhile advertises no `containers` capability (a restarting
  worker withdraws the one its previous process advertised before it
  waits), so new runs with `shared` or `explicit` affinity are not pinned to
  it, and when no other worker advertises it either, such a run fails at
  worker assignment instead of waiting for the sandbox. A run pinned to the
  worker before it restarted keeps its pin, so its container steps are
  refused there. Once the sandbox passes, the worker sweeps it for orphaned
  flow containers and egress networks, then enables container
  steps and advertises `containers`, without a restart; it sweeps no daemon
  that has not passed. One that answers but fails attestation stops the
  worker: it logs `Worker stopped` and exits non-zero, and from then on its
  restarts are refused at startup like any other misconfiguration. A daemon that answers but then cannot report its
  marker counts as late, not misconfigured. At host boot the sandbox can
  simply be late, because the daemon starts containers without compose's
  ordering. Setting the wait to `0` only stops the worker from blocking at
  startup, not from probing: it asks the sandbox once, so a daemon that
  answers is attested, or refused, before the worker connects to Temporal,
  and one that does not is attested in the background before the worker runs
  any container step.

Ordinary Docker-API effects of a flow are confined to the sandbox:
`attach_docker_socket` hands out the dind daemon's own socket, and
`privileged`/`pid_mode: host`/`network_mode: host` grant power over the dind
container only. This is **containment, not a hard security boundary**: the dind
service itself runs `--privileged`, so kernel, container-runtime, or
mismounted-host-path vulnerabilities can still reach the outer host. Keep the
host kernel and Docker engine patched, minimize what else runs on the machine,
and treat a dedicated host (below) as defense in depth rather than an
alternative. The dind daemon's TCP endpoint is TLS-off by design and is served
on the stack network only: the `dind` service's entrypoint drops the API port on
every other interface, so flow containers reach the daemon only through an
`attach_docker_socket` bind. It is never published to the host and must stay
that way (a unix-socket-volume transport is the documented zero-listener
hardening alternative, see [Container Sandbox](../architecture/container-sandbox.md#daemon-api-transport)).

### Host requirements

Nothing falls back when the host cannot run the sandbox, so check these before
deploying or upgrading:

- **Privileged containers.** The `dind` service runs `privileged: true`. A
  daemon or policy layer that forbids privileged containers cannot run the
  stack.
- **`NET_ADMIN` for the NFLOG sidecar.** `egress-nflog` shares the sandbox's
  network namespace and needs `CAP_NET_ADMIN` to bind the NFLOG group that
  egress policies sample denials into. If the sidecar cannot run, only the
  egress report loses its per-destination detail; enforcement is unaffected.
- **IPv6 and netfilter in the host kernel.** The stack's default network is
  dual-stack, and the sandbox daemon runs with `--ipv6 --ip6tables` because
  egress policy networks are dual-stack. The host kernel must have IPv6 enabled
  (a host booted with IPv6 disabled cannot create the network, so the stack
  does not start at all) and must provide what the sandbox programs inside its
  own namespace: iptables and ip6tables, with NAT, and the NFLOG target. The
  `dind` service installs its API-port rules with both before the daemon starts,
  and does not start if either refuses them. Docker masquerades the stack's ULA
  addresses out through the host's IPv6 uplink, so outbound IPv6 also needs the
  host daemon to manage ip6tables. IPv6 is not switchable.
- **MTU.** The sandbox's inner networks use `HEGEMONY_DIND_MTU` (1500). On a VPN
  or overlay uplink with a smaller effective MTU, lower it to match, or flow
  containers' large transfers stall.
- **Images.** Every stack runs `docker:29-dind`, `docker:29-cli` and the
  `egress-nflog` image (`ghcr.io/hegemony-sh/hegemony/egress-nflog`, pulled for
  the release tag or built from `deploy/compose/Dockerfile.egress-nflog`), and
  `dind-init` pulls the egress helper image (`docker:29-dind` by default) into
  the sandbox. An air-gapped mirror or a registry allow-list must carry them.
- **Disk.** The sandbox keeps its own image store, containers, volumes and
  networks in the `dind-data` volume, and starts empty: the first run of a flow
  pulls its step images again. The `sandbox_image_pruning` maintenance job
  reclaims dangling images and build cache; tagged images and inner volumes
  stay until someone removes them (`docker exec` into the `dind` container and
  prune there), and nothing caps the volume's size. `down -v`,
  `task compose:dev:reset` and `task compose:prod:reset` delete it with
  everything flows ever created.

### Rotating the sandbox token

`dind-init` stamps `HEGEMONY_SANDBOX_TOKEN` on the sandbox's
`hegemony-sandbox-marker` volume with `docker volume create`, which never
relabels a volume that already exists, and the marker persists in `dind-data`.
So after you change the token in the env file and recreate the stack, the
worker finds the old token on the marker and stops with `sandbox marker token
mismatch`, at startup or as soon as a late sandbox answers. Its restarts keep
failing the same way, and the image-prune job fails with the same reason, until
the marker carries the new token. From `deploy/compose`, with the `ENV` (and
`SERVICES`) you deploy with:

```bash
# 1. Remove the stale marker inside the sandbox.
ENV=prod ./dc.sh exec dind docker volume rm hegemony-sandbox-marker
# 2. Re-run dind-init, which recreates the marker with the new token.
ENV=prod ./dc.sh up -d --no-deps --force-recreate dind-init
# 3. Restart the worker instead of waiting out its restart back-off.
ENV=prod ./dc.sh restart worker
```

If step 1 reports the volume is in use, a stopped egress helper container
still mounts it; list it with
`ENV=prod ./dc.sh exec dind docker ps -a --filter volume=hegemony-sandbox-marker`,
remove it with `docker rm` the same way, and repeat step 1.

## Docker daemon access

No platform service mounts the host's Docker socket (`/var/run/docker.sock`)
or joins the host's docker group. Access to that socket is equivalent to root
on the host, and nothing in the stack needs it:

- **Flow containers** run only on the sandbox daemon, which the worker reaches
  over TCP on the stack network. A step's `attach_docker_socket` mounts the
  sandbox daemon's socket, never the host's.
- **The worker's id** comes from DNS. The worker looks up its own address in
  reverse, and the container engine's built-in DNS answers with the worker's
  Compose container name (for example `hegemony-prod-worker-1`). That name
  survives the container being recreated, so the worker's per-host task queue
  (`hegemony-host-<id>`) stays valid and runs pinned to that worker are not
  stranded.

Set `HEGEMONY_WORKER_ID` yourself where that lookup cannot work: a worker that
does not run on a Compose network, or an engine that answers no reverse
lookups. Give each worker its own value and keep it the same across restarts.
Without either, a worker falls back to its hostname. In a container that is
the container ID, which changes whenever the container is recreated and
strands pinned runs on a queue nobody polls. The worker logs
`worker_id_derive_failed` when it falls back.

What remains is the sandbox. Its daemon runs privileged, and whoever controls
it can reach the host:

1. **Dedicated hosts.** Run the stack on machines that hold nothing else of
   value. The sandbox's own `--privileged` asks for this.
2. **Restrict flow-editing permissions.** Flow authors are sandbox
   administrators: `attach_docker_socket`, `privileged`, `pid_mode: host` and
   `network_mode: host` control the whole sandbox, including other runs'
   containers in it. Treat flow definitions that use container steps as code:
   limit who can author them via RBAC (the `flow:manage` action in
   `apps/api/auth/actions.yaml`, held by the `editor` role by default and
   reallocatable under
   **Settings → Permissions → Actions**) and review changes through the git
   sync integration rather than ad-hoc UI edits.

## Temporal console

The Temporal Web UI is an administrative console for the workflow engine. Two
properties make it unlike anything else in the stack:

- **It authenticates nobody.** The `temporalio/ui` image ships no login, so
  anything that can reach its port is an administrator.
- **It is scoped to no organization.** The platform runs a single Temporal
  namespace and the Temporal server runs with no authorizer plugin, so whoever
  reaches the console reads every organization's workflow inputs and outputs and
  can terminate, signal or reset their runs. There is no per-tenant view of it.

It is therefore closed by default, at layers that stop traffic rather than hide
a link: the `temporal-ui` service sits behind a Compose profile so a plain `up`
never creates it, its port (when opened) is pinned to the literal `127.0.0.1`
with no variable that can widen it, and it declares `restart: "no"` so the
daemon never resurrects one that was left open. `deploy/compose/https/Caddyfile`
and `deploy/compose/docker-compose.https.yml` carry no vhost for it. Do not
proxy it from your own reverse proxy either: it has no authentication.

A platform admin opens it on demand from the host and closes it again; most
questions are answered without it, by `tctl` inside the container. See
[Temporal Admin Access](../operations/temporal-admin-access.md).

Two things to watch on a production host:

- **`COMPOSE_PROFILES` must stay unset in `.env.prod`.** Compose reads
  `COMPOSE_*` from `--env-file`, so a single `COMPOSE_PROFILES=temporal-ui` line
  re-enables the console on every `up`, permanently and with no other signal.
- **The application does not link to it.** If a response or a page in your
  deployment still offers a Temporal URL, something local is re-adding it.

## Secret stores

One secret-store overlay ships with the compose stack:
`docker-compose.openbao-internal.yml`, the supported bundled store, running
[OpenBao](https://openbao.org). TLS, static-key auto-unseal, AppRole auth with
rotated and revoked secret IDs, an audit device, no published port, and a
revoked root token. Suitable for single-node production-like deployments. See
[Internal OpenBao Lifecycle](../features/openbao-internal.md).

The demo stack, which lives in the separate
[demo repository](https://github.com/hegemony-sh/hegemony-demo),
adds sample services of its own with well-known credentials. None of them
belongs in a deployment.

For real external integration, point a Secret Backend at your own OpenBao or
Vault cluster (TLS, properly initialized, least-privilege AppRole or token) via
Settings → Secret Backends.

### What the bundled store already does

These are the defaults:

- **It auto-unseals**, so it comes back serving from every restart without an
  operator and without any container holding an unseal key.
- **Traffic is encrypted.** The API and worker verify a certificate generated at
  first boot.
- **API and worker credentials expire and are revoked.** Their secret IDs carry a
  TTL, are re-minted on a timer, and superseded ones are destroyed after a grace
  period. All credentials are bound to the OpenBao network's CIDR.
- **The bootstrap credential deliberately does not expire.** `hegemony-bootstrap`
  is what re-mints the others, so an expiry it could sleep through would strand
  rotation with no way back. It is re-minted on every run and its superseded
  accessors are destroyed immediately, so exactly one is valid at a time, and it is
  CIDR-bound like the rest.
- **The root token is revoked** once that scoped bootstrap AppRole can take over.
  Its policy has no `sys/*` wildcard, so it cannot mount an engine or add an audit
  device, and it cannot rewrite its own policy or its own role.

> **Do not read the bootstrap AppRole as a barrier against reading secrets.**
> `openbao-init` *issues* the api and worker secret IDs and writes them to the
> shared credentials volume, so it necessarily holds credentials that read the whole
> `hegemony/` tree — before policy comes into it. Whoever can read the
> `openbao-bootstrap-creds` volume is effectively an administrator of the bundled
> store, and restricting that mount is the control that matters. What the AppRole
> buys over a stored root token is a credential that is short-lived, rotated,
> CIDR-bound and revocable without re-initialising the server.

- **The container is hardened**: every capability dropped, no new privileges, a
  read-only root filesystem, and no published port.

### What you still have to decide

- **The seal key lives on the same host as the data.** Static-key auto-unseal is
  what buys unattended restarts, and the trade is explicit: anyone with host
  access to both volumes has both halves. That is the right call for an
  evaluation or a single-node deployment that must survive reboots unattended,
  and the wrong one where seal hygiene actually matters. There, move to a
  `transit` or cloud KMS seal, where the key lives somewhere else entirely.
- **The certificate is self-signed.** It encrypts the hop and exercises the
  verification path; it is not identity. Replace it with one from your own CA.
- **Storage is a single Raft node.** Integrated storage rather than the `file`
  backend, which OpenBao removes in 2.7.0 — so snapshots are available
  (`bao operator raft snapshot save`) and should be scheduled. What is missing is
  quorum: one node means a lost volume is lost data. Production wants three nodes.
  A snapshot is encrypted with the seal key, so it does not replace backing up
  `openbao-seal`.
- **The audit device writes to stdout.** The right sink for a container, but not
  retention: ship those logs somewhere durable and access-controlled
  ([Log Shipping](log-shipping.md)).
- **Recovery keys need custody.** They are written to their own volume with a
  loud notice, as three shares any two of which make the quorum. Move them off
  the host and give each share to a different person; they are the only way
  back to admin access once the root token is revoked.
- **Losing the seal key loses the data.** Recovery keys do not decrypt storage.
  Back up the `openbao-seal` volume, or supply your own key.
- **Swap has to be handled on the host.** OpenBao has removed mlock support --
  `disable_mlock` is now a startup error rather than a setting -- so the root key
  can be paged to disk. Turn swap off (`swapoff -a`, and drop the `/etc/fstab`
  entry) or encrypt the swap device. This is the one place the bundled backend is
  weaker than the Vault it replaces; see
  [Internal OpenBao](../features/openbao-internal.md#memory-locking).

## Restart policy and reboot survival

Every long-running service declares `restart: unless-stopped`, so the Docker
daemon brings the stack back at boot; every one-shot declares `restart: "no"`
so it is never re-run in a loop; and on-demand services (today just the Temporal
console) declare `restart: "no"` alongside a profile, so a reboot re-closes them
rather than reopening what an admin left running. Three consequences worth
planning around:

- **`unless-stopped`, not `always`** — a stack an operator stopped stays
  stopped across a reboot. That is deliberate. If you want a stack to come back
  even after a deliberate stop, `always` is the policy you want, and you should
  know you are giving up the ability to park it.
- **No boot-time ordering.** `depends_on` is a `docker compose up` feature and
  is not honoured by the daemon's boot-time auto-start, which starts every
  container carrying a policy at once. Convergence is therefore a property of
  the services, not a guarantee of the restart policy: it works because each
  dependent *fails fast* when a dependency is missing, so the policy restarts
  it within Docker's exponential backoff until the dependency is up. A service
  that hung instead of exiting, or that did its setup only once at startup,
  would not recover this way. The bundled OpenBao does not depend on that
  ordering at all: it auto-unseals, so it is serving as soon as it starts. If your deployment needs
  deterministic ordered bring-up at boot — or full `compose up` semantics,
  which also re-runs the init one-shots — put a systemd unit in front of
  `docker compose up -d`. That is deliberately out of scope for the shipped
  compose files.
- **The daemon itself must start at boot.** Restart policies are worth nothing
  if Docker is not enabled: check `systemctl is-enabled docker`.

## Container logs

Every container keeps its log in a local file rotated at
`HEGEMONY_LOG_MAX_SIZE` (default `50m`) with at most `HEGEMONY_LOG_MAX_FILES`
files (default `3`), so no service can fill the disk with its log. The host
keeps only those files: for retention, search and alerting, ship the logs to a
SIEM with the `logs` overlay, which has Docker send every line to the
collector, and set `HEGEMONY_AUDIT_LOG_MIRROR=true` so the audit trail goes
with them. See [Log Shipping](log-shipping.md).

For the audit log itself, an audit sink is the stronger path: entries go to
the SIEM in order, at least once, with retries and an `audit_stream.gap` entry
if retention ever outruns delivery
([Streaming the log](../features/audit-log.md#streaming-the-log)). In
production, use TLS (syslog over TLS or HTTPS), keep the sink's credential in
a secret store rather than an environment variable, and leave
`HEGEMONY_AUDIT_STREAM_ALLOW_LOCAL_DESTINATIONS` off. Behind several API
replicas only one sends at a time; set `HEGEMONY_AUDIT_STREAM_INSTANCE_ID` so
the receiver can tell this deployment from others.

## Multi-replica deployments

BFF session tickets (used to authenticate SSE/EventSource connections) are
stored in a pluggable backend (`apps/api/services/ticket_store.py`):

- `HEGEMONY_BFF_TICKET_STORE=memory` (default) — per-process storage.
  Correct only with a **single API replica**; tickets created on one
  instance are invisible to others, causing intermittent SSE auth failures
  behind a load balancer. The API logs a startup warning when this backend
  runs in production.
- `HEGEMONY_BFF_TICKET_STORE=valkey` — shared storage for load-balanced
  deployments. Set `HEGEMONY_BFF_TICKET_VALKEY_URL` (e.g.,
  `valkey://valkey:6379/0`). It needs Valkey 7.2 or later; CI tests the store
  on 7.2 and 9.2. Run a release Valkey still supports. Valkey keeps each ticket
  only under a name derived from it, with what the ticket grants encrypted
  under a key derived from it, and names each user's index of tickets by a
  hash of the user's ID rather than the ID. Reading Valkey yields no usable
  ticket, but writing to it could still plant one, so protect the Valkey
  instance like a session store: network-isolate it and enable
  authentication.
  The API uses fail-fast Valkey timeouts by default
  (`HEGEMONY_BFF_TICKET_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS=2.0`,
  `HEGEMONY_BFF_TICKET_VALKEY_SOCKET_TIMEOUT_SECONDS=5.0`); tune them only if
  your network path legitimately needs longer before declaring Valkey unhealthy.

Several API processes in one container (`HEGEMONY_API_WORKERS`, default 1)
are the same case. One Python process uses at most one CPU, so more processes
let one API container use more of the machine. They share the port, and the
kernel hands each new connection to one of them, so a long-lived connection
stays with one process and the spread is uneven. Each process keeps its own
in-memory state, as a replica does:

- In production the API refuses to start with more than one process and the
  `memory` ticket store; use `valkey`.
- Each process keeps its own database pool, and one more connection that
  listens for extension switches: processes (times replicas) times
  `HEGEMONY_DB_POOL_SIZE` plus `HEGEMONY_DB_MAX_OVERFLOW` plus one (51 by
  default) must stay below PostgreSQL's `max_connections`, with room left for
  the worker, the scheduler and migrations. This holds only for a positive
  pool size and an overflow of 0 or more: an overflow of -1 sets no limit.
- Webhook rate limits count per process, as they do per replica.
- In dev the API reloads on code changes and runs one process.

[Extensions](../features/extensions.md) follow their switch in every
replica. A switch notifies every replica through PostgreSQL when it commits,
and each one also checks every `HEGEMONY_EXTENSION_RECONCILE_SECONDS`
(default 10). Each replica then runs the extension's own startup or shutdown,
so its background work starts and stops everywhere, with no restart.

## Public webhook endpoint

`POST /hooks/{path_token}` is unauthenticated by design — anyone who can
reach the API can send it traffic, and authentication happens inside the
handler. Two budgets bound what that traffic can cost before it is
authenticated:

- `HEGEMONY_WEBHOOK_GLOBAL_INGRESS_PER_MINUTE` (default `6000`) — an
  instance-wide ceiling charged **before** the endpoint lookup, so a flood
  aimed at the public path does not cost a database query per request.
  One bucket shared by every endpoint, so it is an *aggregate* ceiling, not
  a per-endpoint one: `6000`/minute is 100 requests/second for the whole
  instance. Size it above your expected aggregate rate and its bursts —
  set too close to normal traffic, one busy endpoint sheds another's.
- `HEGEMONY_WEBHOOK_INGRESS_LIMIT_MULTIPLIER` (default `10`) — a
  per-endpoint budget, a multiple of that endpoint's
  `rate_limit_per_minute`, charged before the request body is read and
  before its secret is resolved. Keep it above 1: at the floor of `1` the
  ingress budget is the same size as the delivery limit, which converts
  ordinary duplicate retries from `409` into `429`.

Both are process-local, like the per-endpoint delivery limiter. Behind a
load balancer each replica sheds independently, so a multi-replica
deployment wants an external rate limiter in front of the API as well —
see [Multi-replica deployments](#multi-replica-deployments) for the same
caveat applied to session tickets.

## Health probes

`GET /health` and `GET /ready` are unauthenticated by design, because
orchestrators call them without a credential. Through the bundled UI proxy
they are reachable as `/api/health` and `/api/ready` by anyone who can reach
the UI port.

- `/health` does no work: it answers as long as the process runs.
- `/ready` checks the database and Temporal on every call and answers only
  `ready` (200) or `not_ready` (503). Which dependency failed, and why, goes
  to the API log; the admin-only `GET /platform/health` reports each
  subsystem. Each dependency gets 2 seconds, so a hung one makes the probe
  answer `not_ready` within the 5-second budget of the compose healthchecks
  rather than hold the request open.

Neither probe is rate-limited, and the bundled nginx does not limit them
either. The compose healthchecks and the scheduler call the API directly on
the internal network, not through the proxy. If your orchestrator or
monitoring does not need the proxied paths, deny `/api/health` and
`/api/ready` at your own proxy or load balancer, or limit them to your
monitoring network. When you rate-limit them instead, remember that a
Kubernetes probe comes from the node's address, so a per-address limit can
mark healthy pods as not ready.

## Step handlers in the images

The api and worker images install every first-party step-handler wheel, so
every instance offers these steps.
Some of them reach outside the worker, and they are gated in different ways:

| Wheel | Steps | What it can do | What limits it |
|---|---|---|---|
| `hegemony-steps-shell` | `shell.execute` | Run commands on Linux/Unix hosts over SSH | Only devices whose access config holds SSH credentials; the organization's [trusted host keys](../features/ssh-host-keys.md); unquoted template values in a command are refused |
| `hegemony-steps-container` | `container.run`, `container.build` | Run any image in the sandbox | The [flow-container sandbox](#flow-container-sandbox) and the flow's Egress Policy |
| `hegemony-steps-ansible`, `hegemony-steps-tf` | `ansible.playbook`, `tf.plan`, `tf.apply` | Run Ansible or OpenTofu/Terraform in a container | As `container.run` (they use its runner) |
| `hegemony-steps-git` | `git.commit` | Commit an earlier step's text evidence (such as running configurations) to a Git repository over HTTPS and push it, from a container | As `container.run` (it uses its runner); the flow's Egress Policy must allow the Git server on port 443. The login is a secret reference, never a value written in clear |
| `hegemony-steps-http` | `http.request` | Send HTTP requests from the worker | The flow's Egress Policy. A flow without one can reach any address the worker can, except loopback, link-local (cloud metadata included), unspecified and multicast addresses |
| `hegemony-steps-netbox` | `netbox.*` | Read and write NetBox objects | As `http.request` (it uses its client) |
| `hegemony-steps-jira`, `hegemony-steps-servicenow`, `hegemony-steps-glpi` | `jira.issue.*`, `servicenow.change.*`, `glpi.change.*` | Read and write tickets, and decide approvals from a ticket's state | As `http.request` (they use its client) |
| `hegemony-steps-gnmi` | `gnmi.*` | Read and change device configuration over gNMI, dialled by the worker | Only devices whose access config holds credentials; the organization's trusted CAs; the flow's Egress Policy |
| `hegemony-steps-napalm` | `napalm.*` | Read and change device configuration over SSH | Only devices whose access config holds SSH credentials; the organization's [trusted host keys](../features/ssh-host-keys.md) |
| `hegemony-steps-secret` | `secret.write` | Write, swap or delete secrets of the run's organization | Nothing until an organization admin turns on secret writes by steps, and then only under the path prefixes they name ([Secrets](../features/secrets.md)) |
| `hegemony-steps-inventory` | `inventory.sync` | Start an inventory provider sync | Nothing until an administrator ticks "Flows may sync this provider" on a provider |

Whoever can edit flows decides which of these steps run, so gate flow
editing with RBAC (see [Trusted input boundaries](#trusted-input-boundaries)).
Give flows that call `http.request`, `netbox.*` or a ticket step an Egress
Policy that names only the hosts they need. A `git.commit` step copies what an earlier step read
from devices into its repository, so whoever can read that repository can read
the evidence. Keep the devices the earlier steps reach in the flow's Egress
Policy, narrow the `git.commit` step's own policy to the Git server, and
protect the repository as you would the evidence.

There is no runtime switch that hides an installed step. To withhold one,
build the api and worker images without its wheel. Remove it from both images,
or the editor offers a step that the worker cannot run. The platform health
card on the home screen names an online worker that lacks a handler the API
offers, as it names an online worker running another build
([Home](../guides/home.md)):

```dockerfile
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
RUN uv pip uninstall --python /opt/venv/bin/python hegemony-steps-shell
USER appuser
```

Remove packages that need another one together with it:

- `hegemony-steps-netbox`, `hegemony-steps-jira`, `hegemony-steps-servicenow`
  and `hegemony-steps-glpi` need `hegemony-steps-http`;
- `hegemony-steps-ansible`, `hegemony-steps-tf` and `hegemony-steps-git` need
  `hegemony-steps-container`.

A flow that uses a removed step can no longer run.

## Trusted input boundaries

These inputs are trusted by design; treat write access to them as equivalent
to editor access:

- **Git inventory repositories.** Inventory YAML loaded from git providers
  (the `hegemony-inventory-plugins` wheel `inventory_git`; only the local
  provider is in-tree) is parsed with a
  SafeLoader-derived parser and size-limited, but the *content* (device
  addresses, credentials references, platform data) is trusted. Only point
  inventory providers at repositories with controlled write access.
- **Flow templates.** Template expressions in flow definitions are rendered
  with Jinja2 `autoescape=False` (`packages/core/templates/resolver.py`).
  This is intentional — the output is device/CLI configuration, not HTML —
  and the UI re-escapes everything it renders. The consequence: whoever can
  edit flows can fully control rendered step payloads. Gate flow editing
  with RBAC accordingly.

## Platform environment and secret files

The API and worker processes hold platform credentials in their environment
(for example `HEGEMONY_WORKER_CLIENT_SECRET`) and in the secrets directory
`HEGEMONY_SECRETS_DIR` (the bundled store's AppRole files are mounted at
`/run/secrets`). The `{{ env() }}` and `{{ file() }}` template helpers read
exactly those, so they work only in platform configuration that platform
admins manage: secret backend and inventory provider settings. Every
organization template, including flows, variables, devices, notifications and
git and file repositories, is refused at save time and again at run time. See
[Platform-only references](../features/secrets.md#platform-only-references-env-and-file).

Keep it that way when you add configuration: a value an organization needs
belongs in a secret backend, not in the worker's environment.

For the same reason the worker no longer reads the `HEGEMONY_SMTP_*` email
defaults. Set the sender, port and encryption on each email destination, and
delete those lines from an existing `.env.prod`: they have no effect.

In the compose stack, only the services that run Hegemony's Python code
(`api`, `worker`, `scheduler` and the `migrate` job) load the whole env file.
Every other service names the settings it reads in its `environment:` block,
and compose fills them in from the same `--env-file` the launchers pass: the
databases get their `POSTGRES_*` login, Temporal its database login, and the
production `ui` the settings listed under
[Security response headers](#security-response-headers). A value you add to
the env file for one of those services reaches it only once its compose
`environment:` block names it.

A setting the env file holds comes from the env file, even when the shell or
CI job that starts the stack exports a variable of the same name. Compose
itself prefers the shell when it fills in `${VAR}`, so an exported
`POSTGRES_PASSWORD` would give `postgres-app` one password while the API, which
loads the file, used another. `dc.sh` and the compose tasks therefore run
compose through `deploy/compose/with-env-file.sh`, which first removes every
variable the env file sets from compose's environment. To change a setting,
edit the env file. A variable the file does not set still comes from the
shell, and so does one the file names without a value (a line holding only
`NAME`). Run `docker compose` yourself and the shell wins again.

## Shared organization secrets

When a shared organization is designated, workers admit its secret
namespace (`orgs/<shared-slug>/…`) on the strength of a slug the API stamps
into each run's Temporal payload. The default
`HEGEMONY_SHARED_ORG_SECRET_SCOPE=shared_resources` stamps it only for runs
that execute a shared-org flow, execute against a shared-org device, or are
subscribed to notify a shared-org destination, and for notifications of such
runs or sent to a shared-org destination. The admission is run-wide: one
shared-org device among the targets lets every step of that run resolve
`{{ secret('orgs/<shared-slug>/…') }}`. Per-repository credential refs of a
tenant's file repositories never reach the shared namespace under this
setting. `HEGEMONY_SHARED_ORG_SECRET_SCOPE=always` restores the behaviour
from before the setting existed: **every** run in **every** organization is
stamped, so any flow author on the platform can resolve any shared-org
secret value whether or not their flow uses shared content. Either way,
treat every secret stored in the shared organization as readable by each
tenant that can use it.

## Registry credentials

Logins for external container registries
([Container Registries](../features/container-registries.md)) are stored as
secret references and resolved by the worker in the run organization's
namespace, so the same secret-store hygiene applies as for every other
`{{ secret('…') }}` reference: the password lives in the secret store, the
database holds its path. The worker writes the resolved logins into a
per-step directory readable only by the worker process and deletes it when
the step ends; the values are redacted from run output. The **Test login**
button makes the API itself call the registry, so it is refused for hosts
that resolve to private or loopback addresses — a registry on an internal
network is still used by steps, only the test is unavailable for it.

## Platform registry

The `registry` overlay ([Container Registries](../features/container-registries.md#the-platform-registry))
runs zot with bearer authentication: every request carries a token the API
signed, and zot checks it against the repository and action asked for. The
boundaries are these:

- **The signing key is the API's alone.** `HEGEMONY_REGISTRY_TOKEN_KEY`
  (`openssl rand -hex 32`, or a PEM-encoded Ed25519 private key) goes in the
  env file with the other secrets. The services built from this repository
  load that file, so the overlay overrides the key with an empty value for
  each one except `api`: the worker (which runs step-handler plugin code), the
  scheduler, the migration job and the dev UI server never hold it. The
  databases and the production UI do not load the file at all (see
  [Platform environment and secret files](#platform-environment-and-secret-files)).
  **Settings → Platform Configuration** lists it as a secret: the API reports
  only whether it is set, never its value.
  zot holds only the public key, which the API writes into the shared
  `registry-token-key` volume at every start while the registry extension is
  on. A deployment that does not use these compose files must give the key to
  the API process alone. Keep it out of git. To rotate it,
  change it in `.env`, restart `api`, then
  `registry` (zot reads the key once, when it starts; tokens signed with the
  old key stop working at that restart). The registry extension cannot be
  turned on without it.
- **zot takes tokens and nothing else.** There is no proxy, no password file
  and no web page; a request without a valid token for its repository gets a
  401 with the challenge. zot publishes no host port and serves on the
  compose network under the registry's host alias. Keep it that way: never
  add `ports:` to the `registry` service, and never add another
  authentication method to its configuration.
- **Steps hold short-lived run tokens**, minted per step and revoked when the
  step ends; the run's end bounds them too (`HEGEMONY_RUN_TOKEN_END_GRACE_SECONDS`
  applies to every run token). The bearer tokens the API signs for them last
  five minutes and carry only what the step is entitled to: pulls from its
  organization's paths, the shared organization's and `global`, pushes into
  its own cache paths, never a delete, never the catalog. Scopes left out of
  a token are logged with the run and step. The token endpoint
  (`GET /registry/token`) takes only run tokens, and the web image's nginx
  answers 404 for its public path.
- **A build step may push only its organization's own image names.** A
  `container.build` step's token (scope `registry:build:<slug>`) adds push on
  `orgs/<slug>/<image>` whose first segment does not look like a host, and
  nothing else: not another organization, not `global`, never a delete or the
  catalog. Within that, it pushes whatever its flow says, so whoever may edit
  and run the organization's flows can replace any tag of its images
  (`latest` included). Reference images that matter by digest, and keep an
  eye on who holds `flow:manage` and `run:trigger`.
- **Builds run on the shared sandbox, isolated by what they are given.** The
  build's `RUN` instructions get no network unless the step's egress policy is
  open; base images and `ADD` URLs are fetched by the sandbox daemon outside
  the policy, as every step's image is. Each build pulls its base images with
  its own logins and never reads the sandbox's build cache, which every
  organization shares, and only the official Dockerfile frontend runs. Built
  images and the build cache grow the sandbox's `dind-data` volume like pulled
  images do; the daemon's builder garbage collection and an occasional
  `docker builder prune` inside `dind` keep it in check.
- **Plain HTTP on the compose network.** The overlay lists the registry's host
  in the sandbox daemon's `insecure-registries`; the traffic never leaves the
  Docker host. A multi-host deployment (remote workers) must put TLS in front
  instead: a reverse proxy of yours terminating TLS for the registry and for
  the token endpoint, the CA distributed to each sandbox daemon under
  `/etc/docker/certs.d/<host>/ca.crt`, the insecure-registry entry dropped,
  `HEGEMONY_REGISTRY_URL` set to `https://…` and `HEGEMONY_REGISTRY_TOKEN_REALM`
  to the URL the remote daemons fetch tokens from.
- **The operator's token is an admin's.** `python -m hegemony_registry.services.registry_tokens`
  in the `api` container signs a token for whatever scopes it is given, the
  catalog and deletes in any namespace included; it lasts five minutes by
  default. Use it from a terminal on the Docker host and never store it.
- **Image import and export run in the API.** They reach zot with tokens the
  API signs for itself, for the one repository an import writes or a download
  reads; the routes decide who may (organization admins in their namespace,
  platform admins in `global`), and an import never writes a cache-shaped
  path. Imported images are what an admin chose to load: the import checks
  that each blob matches its digest, not what the image does. Uploaded
  archives sit in `HEGEMONY_REGISTRY_TRANSFER_DIR` on the API's disk until their
  image is pushed, and are removed afterwards and at startup; give that
  directory room for the uploads in flight (each up to
  `HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES`), on a volume when the
  container's own disk is small. The web image takes uploads up to 2 GiB on
  the upload route only and streams them to the API. Downloads are streamed
  from zot and never stored.
- **A daily cleanup deletes images; platform admins set what.** The registry
  extension's maintenance job (`registry:image_retention`) deletes cached
  copies nobody used for a while and old build tags, by the rules on
  Artifacts → Container Images → Retention, which only platform admins
  change, preview and run. It deletes tags with tokens the API signs for
  itself, keeps any image a run that has not finished names by digest or that
  was pulled within a day, and records one audit entry per repository it
  deleted from. zot itself deletes no tag; its garbage collection removes the
  images left without one. After
  an upgrade the first daily run applies the defaults until the page is saved:
  build tags older than 30 days go, except each image's newest 10; open
  Preview first if that matters to you. `HEGEMONY_REGISTRY_CACHE_RETENTION`
  only seeds the page's cached-copy window.
- **Give zot its own S3 key.** Set `HEGEMONY_REGISTRY_ZOT_S3_ACCESS_KEY_ID` and
  `HEGEMONY_REGISTRY_ZOT_S3_SECRET_ACCESS_KEY` (generate the secret with
  `openssl rand -hex 32`). Unset, zot stores under the platform's S3 key,
  which reaches every bucket: file repositories and run artifacts included.
  On the bundled gateway the API makes the key an account that reaches only
  the registry's bucket, at every start. With an S3 service of your own,
  create a key limited to that bucket yourself. The API checks the key at
  every start and warns when it also reaches the platform's bucket. After
  changing the secret, restart api, then registry. Back the bucket up with the
  object store; zot's local volume is only a rebuildable index.
- **Its tables are its own.** The registry keeps image imports in
  `registry_image_transfers` and the cleanup's rules in
  `registry_retention_policies`, which its own migrations create. The `migrate`
  job applies them with the platform's (`task db:migrate:prod`). Until the
  job has run, the API refuses the registry
  extension and says why on Settings → Extensions. The job needs no registry
  secret.

## File repositories and the platform bucket

A file repository without per-repository credential refs runs on the
deployment's `HEGEMONY_S3_*` identity. Organization admins may only point
such repositories at the platform bucket, and their key prefix is confined to
the organization's namespace (`<s3_prefix>/orgs/<slug>/…` - a prefix outside
it is scoped into it). Only platform admins can address other buckets or
prefixes with platform credentials, which is how a shared golden-image bucket
is provisioned for the shared organization. To reach a bucket the platform
identity should not hold keys for, set per-repository credential refs instead.
The location rules apply when a repository is created, when its bucket or
prefix is edited, and when per-repository credential refs are removed (the
repository then returns to platform credentials); other edits leave a stored
location alone, so a repository a platform admin pointed outside the platform
bucket stays there until a platform admin moves it. Default-organization
admins keep the bare platform prefix but cannot address the `orgs/` subtree
under it, where every other organization's namespace lives.

## Object store data and backups

This section covers the bundled object store. What else a deployment keeps,
and the order to restore it in, is in [Backup and Restore](../operations/backup-and-restore.md).

The bundled object store (Versity S3 Gateway, started by the `s3` overlay)
keeps one file per object under `<data dir>/<bucket>/<key>` and stores each
object's metadata (ETag, Content-Type) in `user.*` extended attributes next to
the file. Three consequences:

- **Put the data on a dedicated local disk.** Set `HEGEMONY_S3_DATA_HOST_DIR`
  in `.env.prod` to an absolute path (for example `/srv/hegemony/objectstore`)
  and create the directory before the first `up`; unset, the store uses the
  `objectstore-data` Docker volume. The filesystem must support user extended
  attributes — ext4, xfs, btrfs and zfs do; NFS, CIFS and tmpfs generally do
  not, and objects written there lose their metadata silently.
- **Back it up with the bundled task**, which stops the writers, dumps the
  matching catalog tables and archives the data directory with GNU tar and
  `--xattrs`: `ACTION=backup ENV=prod task compose:objectstore` for the
  default production stack, `SERVICES=auth,s3,otel`; for any other, add the
  `SERVICES`, `BUILD=local` and `EXTRA_FILES` it was started with (see
  **Give the task the stack you run** below). A plain `cp`/`rsync` without
  `-X`, or a busybox `tar`, drops the attributes. The task works for both the
  named volume and a host directory.
- **Restore with the same task**, and the same stack variables as the backup:
  `ACTION=restore ENV=prod BACKUP=/path/to/hegemony-storage-prod-<stamp>.tar.gz CONFIRM=restore task compose:objectstore`
  (without `BACKUP` the newest bundle in `objectstore-backups/` is used). It
  refuses a bundle taken from another environment or in another format,
  stops the writers and the store, makes sure the data location exists
  before touching anything, snapshots the database tables it is about to
  replace, restores the tables and the data directory, rolls both back if
  either step fails (a `tar` that cannot set extended attributes counts as
  a failure, so a target filesystem without user xattrs is caught rather
  than silently losing metadata), and returns once the store and the
  writers report healthy again; if they do not within three minutes the
  data is in place but the task exits non-zero, so an automated restore
  never reads an unhealthy stack as success. Backup bundles taken before
  the object store changed (`minio-data.tar.gz`) hold a different on-disk
  format and cannot be restored.
- **Give the task the stack you run.** Both actions stop and restart the
  API, worker and scheduler through `dc.sh`, and compose recreates them from
  the files that run applies, so pass the `SERVICES`, `BUILD=local` and
  `EXTRA_FILES` the stack was started with. Unset, `SERVICES` is the default
  for `ENV`, as for `task compose:prod:up`: `auth,s3,otel` in production.
  A production stack that also runs the bundled OpenBao, for example, is
  backed up with
  `ACTION=backup ENV=prod SERVICES=auth,s3,otel,openbao-internal task compose:objectstore`.
  `EXTRA_FILES` paths are relative to `deploy/compose`. A stack without `s3`
  in `SERVICES` has no bundled store, and the task refuses it before stopping
  anything.
- **Credentials are the store's root account.** `HEGEMONY_S3_ACCESS_KEY_ID`
  and `HEGEMONY_S3_SECRET_ACCESS_KEY` are both the API's identity and the
  gateway's root credentials; rotate them together and restart both services.
- **Other accounts are made again at every start.** The gateway keeps its
  accounts besides root (zot's own key, when it is set) in the
  `objectstore-iam` volume, outside the data directory. The backup task leaves
  that volume out: the API makes the accounts again at every start.
- **Serve downloads over HTTPS.** Presigned browser download URLs
  are signed for `HEGEMONY_S3_EXTERNAL_URL` and carry the object bytes, so
  point it at an `https://` base served by a TLS-terminating proxy that
  forwards to the gateway on port 9000 with the `Host` header unchanged.
  Plain `http://` belongs to loopback and lab use; the gateway's own port and
  web UI stay bound to `127.0.0.1` unless you put TLS in front of them.
- **Devices and servers download through the API, not the store.** A step
  that stages a file on a target hands it a
  [download link](../features/file-repositories.md#download-links-for-targets)
  under `HEGEMONY_API_EXTERNAL_URL`, and the API streams the file. Targets
  therefore need to reach that address only, and the store's port can stay
  on `127.0.0.1`. The token in a link's path is its only credential: it opens
  one file, for minutes, but anyone who reads it in that time can download
  the file. Prefer an `https://` address; where devices cannot validate the
  certificate, keep the `http://` address on the management network. The API
  masks the token in its own access log and records no trace span for these
  requests (paths you exclude from traces yourself, with
  `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS`, are added to that list, they do not
  replace it), and the bundled UI proxy writes them to neither its access log
  nor its error log. A reverse proxy of your own in front logs the request
  line unless told otherwise: in its access log for every request, and in
  its error log when the upstream fails or times out. Keep paths under
  the download path out of both, or redact the token segment. The path is
  whatever follows the address in `HEGEMONY_API_EXTERNAL_URL`: `/api/dl/`
  through the UI proxy, `/dl/` when the address is the API itself.

The gateway's per-request access log is off (`VGW_QUIET`), because every
presigned download would otherwise land in `docker compose logs` with its
signed query string. Startup, health and error output still appear there.

To use an S3 service you already run instead of the bundled store, leave `s3`
out of `SERVICES` and point the `HEGEMONY_S3_*` variables at it. Leave
`HEGEMONY_S3_INTERNAL_ENABLED` at its default of `true` there too: the flag
controls the whole managed-repository mechanism, not only bucket creation.
With it on, the API creates its buckets where the identity may (a store that
refuses `CreateBucket` is logged and skipped, so create the bucket yourself
in that case) and provisions every organization's **Internal object storage**
repository. Set it to `false` only when no organization should get a
repository until an administrator creates one by hand.

## UI port exposure

`UI_PORT` sets the host port the UI's nginx container is published on;
`UI_BIND_ADDRESS` sets the address it binds, and defaults to `0.0.0.0`. The UI
is meant to be reachable -- it authenticates its own users through Keycloak --
so all-interfaces is the right default, unlike the loopback-only consoles
above.

State the address rather than leaving it out. A ports entry written as
`"8080:80"`, with no host IP, is published on **both** address families:
`0.0.0.0` and `[::]`. The IPv6 half only carries traffic if the daemon and the
network agree about IPv6, and where they do not, the v6 listener accepts the
connection and immediately resets it. That is worse than a refusal: a client
resolving a name to an IPv6 address first has already established the
connection, so it never falls back to IPv4, and the UI looks hung rather than
absent.

To publish on IPv6 as well, once the host is known to route it, add a second
`ports` entry bound to `::` beside this one; setting `UI_BIND_ADDRESS=::` on its
own moves the port to IPv6 only. If you terminate TLS at a reverse proxy on the
same host, bind the UI to `127.0.0.1` so the only way in is through the proxy.

## Security response headers

The production UI image's nginx sends these headers on every response, error
pages included:

| Header | Value | What it stops |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | The browser guessing a file's type, for example running a download as a script |
| `X-Frame-Options` | `SAMEORIGIN` | Another site showing the UI in a frame to trick clicks (clickjacking) |
| `Referrer-Policy` | `same-origin` | UI addresses, which name runs and devices, reaching other sites in the `Referer` header |
| `Permissions-Policy` | camera, microphone, geolocation, payment, USB, serial, HID and MIDI all off | Browser features the UI never uses |
| `Content-Security-Policy` | `frame-ancestors 'self'; base-uri 'self'; object-src 'none'` | Framing, an injected `<base>` tag, and plugins |
| `Content-Security-Policy-Report-Only` | The full policy, below | Nothing yet: the browser only reports what the policy would block |

The container writes them when it starts (`apps/ui/security-headers.sh`), from
its environment. The compose file passes the `ui` service these settings from
the env file by name, and nothing else from it:

- The full Content Security Policy (CSP) lets the browser load scripts, styles,
  images and fonts from the UI itself only, and talk to the UI and to the
  Keycloak realm: the one in `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER`, else in
  `HEGEMONY_KEYCLOAK_ISSUER`, the same issuer the API gives the UI. An issuer
  that is not a plain `http(s)://` address is left out, with a warning in the
  container log.
- `HEGEMONY_UI_CSP_ENFORCE=true` enforces the full policy in place of the
  limited one.
- `HEGEMONY_UI_HSTS_MAX_AGE` turns on `Strict-Transport-Security` (HTTP Strict
  Transport Security, HSTS) for that many seconds; `31536000` is one year. It
  is off by default.

A container that cannot write the file, because its file system is read-only
or it runs as another user, logs a warning and keeps the defaults. Give it a
writable `/etc/nginx/snippets` to use the settings above.

**Turn HSTS on only when the UI is served over HTTPS with a certificate that
browsers trust.** A browser that has seen the header uses HTTPS for this host
until the time runs out, and no longer lets anyone click through a certificate
warning. The bundled HTTPS overlay's self-signed certificate always raises that
warning, so the overlay never sends HSTS. If your own reverse proxy terminates
TLS and already sends the header, leave this setting empty, so the header is
not sent twice.

The HTTPS overlay's Caddy adds the five enforced headers to a UI response that
carries none of them. That covers the Vite dev server; the production nginx
sends its own, and Caddy leaves them as they are.

### Enforcing the full Content Security Policy

The full policy starts in report-only mode, so a page it would break still
works. To move it to enforcing:

1. Open the UI with the browser's developer console showing. Sign in, stay
   signed in past a token renewal, and use the pages your users use, editors
   and diagrams included. Each violation shows as a console message naming the
   blocked address and the directive.
2. If a message names something the UI needs, report it as an issue: the
   policy, not your deployment, needs the fix.
3. When the console stays clean, set `HEGEMONY_UI_CSP_ENFORCE=true` in
   `.env.prod` and recreate the `ui` container (`task compose:prod:up` does).
   Check the console once more: a violation now blocks the address instead of
   only reporting it.

## CORS

`HEGEMONY_CORS_ORIGINS` must be an explicit, comma-separated origin list in
production; the wildcard `*` is rejected at startup because the API sends
credentialed CORS responses. List only the origins that serve the Hegemony
UI.

## Time synchronization

Every host that runs part of the stack must keep accurate time from NTP
(Network Time Protocol): `chrony`, `systemd-timesyncd` or `ntpd`, pointed at
time servers you trust. Containers read the host's clock, so syncing the hosts
covers every container, and nothing in the stack sets the time itself.

The stack depends on the clock in several places:

- **Audit log and run evidence.** Every audit entry, run event and step result
  carries a timestamp. When hosts drift, the order of events across the API,
  the worker and Keycloak no longer matches what happened, and the record is
  harder to defend.
- **Login tokens.** Keycloak stamps a token's issue and expiry times, and the
  API checks them with 30 seconds of tolerance. When the two hosts' clocks
  differ by more than that, the API rejects tokens that are still valid or
  keeps accepting expired ones.
- **One-time login codes,** if you enable them in Keycloak, are time-based and
  fail when the Keycloak host's clock is off.
- **Certificates** are checked against the clock: a host that is far off
  rejects valid TLS certificates or accepts expired ones.
- **Scheduled work** (maintenance jobs, image cleanup, schedules) runs by the
  clock.

Check each host with `timedatectl` (`System clock synchronized: yes`) or
`chronyc tracking`, and alert when synchronization is lost.

## Checklist

Before going to production, confirm:

- [ ] `HEGEMONY_ENVIRONMENT=prod` or
  `HEGEMONY_ENVIRONMENT=production` (enables all startup safety rails)
- [ ] All credentials generated fresh; nothing copied from `.env.demo` or
      `.env.dev.example`
- [ ] `HEGEMONY_WORKER_CLIENT_SECRET`, `HEGEMONY_SCHEDULER_CLIENT_SECRET` and
      `HEGEMONY_PAT_PEPPER` generated fresh and injected as secrets
- [ ] Managed state has a key source: `HEGEMONY_TF_STATE_ENCRYPTION_KEY`
      injected as a secret and backed up with the database, or a Transit
      backend (internal OpenBao, or one named in
      `HEGEMONY_TF_STATE_KEY_BACKEND`) whose storage and seal key are backed
      up with the database
- [ ] Host meets the [sandbox requirements](#host-requirements): privileged
      containers, IPv6, ip6tables and NFLOG
- [ ] `HEGEMONY_SANDBOX_TOKEN` generated for this stack, and the stack's
      subnet distinct from every other stack and route on the host
- [ ] Container logs and the audit mirror (`HEGEMONY_AUDIT_LOG_MIRROR`) are
      shipped to a durable, access-controlled store ([Log Shipping](log-shipping.md))
- [ ] No service mounts the host Docker socket; each worker's id is its
      Compose container name, or a `HEGEMONY_WORKER_ID` you set
- [ ] Nothing from the demo repository (its overlays, `.env.demo` or
      sample identities) is part of the deployment
- [ ] Single API replica, or `HEGEMONY_BFF_TICKET_STORE=valkey` with a
      secured Valkey instance
- [ ] Git inventory repositories have controlled write access
- [ ] [Step handlers in the images](#step-handlers-in-the-images) reviewed:
      flows that call `http.request` or `netbox.*` have an Egress Policy, and
      any step your deployment must not offer is left out of both images
- [ ] `HEGEMONY_CORS_ORIGINS` lists only your UI origins
- [ ] `HEGEMONY_UI_PUBLIC_URL` is the address users open the UI at. Links in
      notifications use it too, unless `HEGEMONY_UI_BASE_URL` names another
      address; with neither set they point at `http://localhost:5173`
- [ ] `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER` is the address browsers reach Keycloak
      at, port included, and `KC_HOSTNAME_STRICT=true`: Keycloak takes its
      fixed hostname from that issuer (or from `KC_HOSTNAME`, when set) and
      will not start in production mode without one. See
      [Dual issuer configuration](../architecture/auth.md#dual-issuer-configuration-docker-environments)
- [ ] [Security response headers](#security-response-headers) reviewed:
      HSTS set once browsers trust the certificate, and the Content Security
      Policy enforced once the browser console shows no reports
- [ ] The `hegemony` realm's [password policy](../architecture/auth.md#password-policy)
      kept, or replaced by one your organization requires
- [ ] Users with the `admin` role, of the realm or of the `hegemony-api`
      client, sign in with a one-time code
      ([Multi-factor authentication](../architecture/auth.md#multi-factor-authentication)):
      `HEGEMONY_ADMIN_MFA_REQUIRED` not `false`, or your identity provider
      requires multi-factor authentication
- [ ] [Step-up authentication](../architecture/auth.md#step-up-authentication)
      left on (`HEGEMONY_STEP_UP_MAX_AGE_SECONDS` not `0`), and
      `HEGEMONY_STEP_UP_ALLOW_TOKENS` set only if a pipeline must manage
      secret backends, permissions, members or tokens
- [ ] `UI_BIND_ADDRESS` reviewed: `127.0.0.1` when a reverse proxy on the same
      host is the only intended way in, and IPv6 published only if the host
      routes it
- [ ] Public webhook ingress budgets reviewed, and an external rate limiter
      in front of the API if running more than one replica
- [ ] TLS terminated in front of the UI/API (reverse proxy), and nothing in
      front of the Temporal console
- [ ] Every host keeps its time from NTP, and loss of synchronization is
      alerted on ([Time synchronization](#time-synchronization))
- [ ] Temporal console closed: `docker compose ps -a` lists no `temporal-ui`,
      and nothing is listening on 8080/8088/5445
- [ ] `COMPOSE_PROFILES` unset in `.env.prod`
- [ ] Reboot tested end to end (`systemctl restart docker`, then confirm the
      stack converges and `bao status` reports `Sealed: false`)
- [ ] `systemctl is-enabled docker` returns `enabled`
- [ ] Seal-key-on-host trade-off accepted, or a transit/KMS seal configured
- [ ] Recovery key shares moved off the host and given to different people,
      and the `openbao-seal` volume backed up
- [ ] An administrative recovery path decided — the recovery keys alone no longer
      mint a root token (OpenBao 2.6 made `generate-root` an authenticated
      endpoint); see [Internal OpenBao](../features/openbao-internal.md)
- [ ] Self-signed certificate replaced, or accepted for this deployment
- [ ] Audit log shipped off the host
- [ ] The [personal data](personal-data.md) the platform keeps entered in your
      records of processing, and retention chosen where a setting exists
      (`HEGEMONY_AUDIT_RETENTION_DAYS` and run event pruning are off by default)

## Initial identity provisioning

The bundled production realm contains application clients and roles, and imports
no sample users or organization groups. Use the Keycloak administration account
configured by `KEYCLOAK_ADMIN` and `KEYCLOAK_ADMIN_PASSWORD` to create or federate
your users in the `hegemony` realm. Assign the `admin` realm role to the intended
initial Hegemony administrator, then sign in through the Hegemony UI. The Keycloak
administration account belongs to the management realm; it is not a Hegemony user.
Passwords in the realm follow its [password policy](../architecture/auth.md#password-policy):
at least 12 characters.
At their first sign-in, users with the `admin` role also set up a
[one-time code](../architecture/auth.md#multi-factor-authentication) from an
authenticator app, and give one at every sign-in after that.

The realm also contains the `hegemony-automation` client, a service account for
CI/CD and other automation that signs in with the client credentials flow. The
realm file ships it without a secret. When the updated `keycloak-init` step
runs, it gives the client a secret Keycloak generates if it has none or still
has the default from an older realm file, and leaves a secret you set alone. Read or rotate the secret
in the Keycloak administration console under **Clients → hegemony-automation →
Credentials**, and keep it in your secret store.

Demo accounts and groups live only in the
[hegemony-demo](https://github.com/hegemony-sh/hegemony-demo) repository and
are mounted by its demo overlay. `KEYCLOAK_IMPORTED_USERS` (space-separated usernames)
names accounts a realm import created that `keycloak-init.sh` grants the realm's
default role; the shipped env files leave it empty, and only the demo overlay
sets it. Existing Keycloak databases retain their current users: importing the
revised realm file does not delete accounts or reset realms.
