<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Threat Model and Risk Assessment

This page assesses the cybersecurity risks of the Hegemony platform as it
ships: what it must protect, who acts on it, where trust changes hands, what
can go wrong at each of those boundaries, which controls handle it today, and
what risk is left. It is kept as the risk assessment that Article 13(2) and
(3) of the EU Cyber Resilience Act describe, and it is revisited by the rule
in [Keeping This Assessment Current](#keeping-this-assessment-current).

It records risk at the level of the design. Unresolved vulnerabilities are
never described here: report them privately, as
[SECURITY.md](../../SECURITY.md) explains.

## Scope and Method

### Scope

| In scope | Not in scope |
|---|---|
| This repository and its five published images: `api`, `worker`, `scheduler`, `ui`, `egress-nflog` | The demo stack and the `hegemony-demo` repository |
| The first-party plugin wheels the images install, from the four plugin repositories, and the `registry` extension the API ships | Development mode (`HEGEMONY_AUTH_DISABLED`, `HEGEMONY_ENVIRONMENT=dev`) |
| The bundled third-party services as the compose files run them: Keycloak, Temporal, PostgreSQL, OpenBao, the object store (Versity S3 Gateway), zot and Docker-in-Docker | Plugins and extensions from other parties |
| The build and release pipeline that publishes the images | The OpenTelemetry collector overlay (`otel`), until the product boundary says whether it is part of the product |
| What the platform requires of the host, the network and the systems it connects to | A hosted service run by a supplier |

### Method

1. List the assets, actors, components and data flows, from the
   architecture pages and the compose files, checked against the code.
2. Mark the trust boundaries: every place where data or control passes
   between parties that trust each other differently.
3. Walk each boundary with STRIDE: **S**poofing, **T**ampering,
   **R**epudiation, **I**nformation disclosure, **D**enial of service and
   **E**levation of privilege. For each threat that applies, record the
   controls that exist today, linked to the page that describes them, and the
   risk they leave.
4. Give each residual risk a treatment:
   - **Tracked:** open work the maintainers track; the residual risk is
     stated, without a date.
   - **Accepted:** a documented design decision; the link says why.
   - **Operator:** the deployment operator closes it
     ([Operator Responsibilities](#operator-responsibilities)).

Risks are not scored. On a self-hosted product the same design risk weighs
differently in each deployment, so the page records how each one is treated;
a reported vulnerability gets its severity in the security process.

### Assumptions

- The platform runs on one Docker host with the shipped compose files and
  `ENV=prod`, as [Production Hardening](../deployment/production-hardening.md)
  describes. A deployment that runs the images another way must give each
  component the same isolation.
- `HEGEMONY_ENVIRONMENT` is `prod` or `production`, so the API's startup
  checks apply ([Production Mode Enforcements](auth.md#production-mode-enforcements)).
- The deployment operator controls the host, terminates TLS in front of the
  UI and Keycloak, keeps the host patched and keeps its clock synchronized.
- Every organization on an instance trusts its platform admins and its
  deployment operator: organizations share one Keycloak realm, Temporal
  namespace, secret store and database ([Multi-Tenancy](multi-tenancy.md)).
- Managed devices are reachable from the Docker host over a management
  network the operator runs.

## Assets

| Asset | Where it lives | What must hold | Main protection |
|---|---|---|---|
| Device and integration credentials (organization secrets) | The secret backend; the database holds references only | Confidentiality | [Secrets](../features/secrets.md#key-principles): resolved when a step runs, namespaced per organization, masked in output |
| Platform credentials: worker and scheduler client secrets, token pepper, database, object store and Keycloak credentials, registry signing key, state encryption key, OpenBao credentials, seal and recovery keys | The env file and Docker volumes on the host | Confidentiality, integrity | [Credentials](../deployment/production-hardening.md#credentials), [Secret stores](../deployment/production-hardening.md#secret-stores) |
| Device access: running commands and changing configuration on managed devices | Flows, executed by the worker | Integrity, availability | Role checks on flow editing and runs, [approvals](../guides/approvals.md), [SSH host keys](../features/ssh-host-keys.md), egress policies |
| Flow definitions, templates and attachments, and the git repositories they sync with | Database, object store, git remotes | Integrity | `flow:manage`, flow versions, [Git Integration](../features/git-integration.md) |
| Run evidence: events, step results, artifacts and logs | Database, object store | Integrity, then confidentiality | Written through the API's internal routes; [secrets masked](../features/secrets.md#redaction-of-step-output) |
| Audit log | Database | Integrity, availability | [Reliability guarantees](../features/audit-log.md#reliability-guarantees), [append-only table](../features/audit-log.md#retention-and-immutability) |
| Sign-in and access tokens: access tokens, personal access tokens, run tokens, event-stream tickets, webhook secrets and addresses | Browser session storage, clients; the database keeps digests only | Confidentiality | [Sign-in and access](../reference/cryptography.md#sign-in-and-access) |
| Terraform and OpenTofu state | Database, encrypted per version | Confidentiality, integrity | [Encryption and Keys](../features/terraform-state.md#encryption-and-keys) |
| Container images: the five published images, the platform registry's images and the sandbox's image store | GHCR, zot, the `dind-data` volume | Integrity | [Release pipeline](../development/release-process.md#2-automated-release-pipeline), [platform registry](../features/container-registries.md#the-platform-registry) |
| Workflow state: Temporal's workflow inputs and history | Temporal's PostgreSQL | Confidentiality, integrity | Internal network only; [no secret values in the history](../features/secrets.md#security-notes) |
| Tenant data and access configuration: inventory, variables, memberships, permission overrides | Database | Confidentiality between organizations, integrity | [Multi-Tenancy](multi-tenancy.md), [Role-Based Access Control](auth.md#role-based-access-control) |

## Actors

| Actor | Trust | What it can do |
|---|---|---|
| Deployment operator | Full; outside the platform's control | Runs the host, Docker and the env file, and holds every platform credential |
| Platform admin (realm role `admin`) | Trusted by every organization on the instance | Manages organizations, memberships, permissions, secret backends and extensions, and acts in any organization ([Per-org RBAC](multi-tenancy.md#per-org-rbac)) |
| Organization admin (membership role `admin`) | Trusted within its organization | Manages its organization's inventory, secrets, members and settings, including the SSH host-key mode and secret writes by steps |
| Membership role `editor` | Trusted with its organization's device access and with the secrets its flows resolve | Edits and commits flows, links them to git, and sets up schedules and webhooks, so decides what runs on devices and in the sandbox ([Trusted input boundaries](../deployment/production-hardening.md#trusted-input-boundaries)); also everything an `operator` can do |
| Membership role `operator` | Trusted with its organization's device access | Starts and controls runs of the flows editors built, with the inputs their launch forms accept; cannot change a flow |
| Membership role `approver` | Trusted to decide approvals | Approves or rejects paused runs ([Separation of Duties](auth.md#separation-of-duties)) |
| Membership roles `auditor` and `viewer` | Read-only | Read their organization's data |
| API clients and automation | As their token's scopes | Personal access tokens ([API Tokens](../guides/api-tokens.md)) and the `hegemony-automation` service account |
| Platform auditor token (unbound PAT whose one scope is `auditor`) | Read-only, across every organization's audit log | Reads and exports the audit log of every organization, for a SIEM; refused on every other organization-scoped route ([Exporting the log](../features/audit-log.md#exporting-the-log)) |
| Worker and scheduler | Platform services, each with its own Keycloak client | Call the API's internal routes with a short-lived service token; the scheduler only its own routes, a worker all the others |
| Step code | Plugin handlers and device transports are platform code in the worker (a transport is handed resolved device credentials); flow containers are untrusted workloads, contained by the sandbox | Run what a flow asks for |
| Managed devices | Partly trusted: identity checked by host key, output treated as data | Answer the worker's sessions; download files they are sent |
| External identity provider | Trusted to authenticate its users, through Keycloak | Signs users in; its groups can grant organization roles ([IdP mapping](multi-tenancy.md#federated-identity--idp--org-mapping)) |
| Webhook senders | Untrusted until the endpoint's secret checks out | Start the one flow an endpoint targets |
| Integrated systems: git remotes, inventory sources, external secret backends, registries | Trusted for what they supply: whoever can write to them changes the flows, inventory, credentials or images the platform uses ([Trusted input boundaries](../deployment/production-hardening.md#trusted-input-boundaries)) | Supply flows, inventory, secrets and images |
| Notification targets | Recipients only | Receive the run and approval events they are subscribed to |
| Plugin and extension authors | Their code runs in-process with the rights of the API or worker | Anything those processes can do |
| Anyone else on the network | Untrusted | Reach only what the operator publishes |

## Components, Data Flows and Trust Boundaries

The diagram marks each trust boundary (TB) on the flows that cross it. TB7
(between organizations, and between an organization and the platform) and
TB8 (code supply) are not network hops; they cut across the whole picture.

```mermaid
flowchart LR
    subgraph Outside["Outside the deployment"]
        Browser[Browser]
        Client[API client or automation]
        Sender[Webhook sender]
        ExtIdP[External identity provider]
    end

    subgraph Host["Docker host, run by the deployment operator"]
        subgraph Edge["Edge"]
            UI["ui: nginx"]
        end
        subgraph Identity["Identity"]
            KC[Keycloak]
        end
        subgraph Platform["Platform services"]
            API[api]
            Worker[worker]
            Sched[scheduler]
        end
        subgraph Stores["Stores and orchestration"]
            Temporal[Temporal]
            PG[(PostgreSQL)]
            Bao[OpenBao]
            S3[(Object store)]
            Zot[zot registry]
        end
        subgraph Sandbox["Flow-container sandbox"]
            DinD[dind daemon]
            Steps[Flow containers]
            NFLOG[egress-nflog]
        end
    end

    subgraph Targets["Managed and integrated systems"]
        Devices[Managed devices]
        Ext["Git, inventory sources, registries,<br/>secret backends, notification targets"]
    end

    Browser -->|TB1| UI
    Client -->|TB1| UI
    Sender -->|TB3| UI
    Browser -->|TB2| KC
    ExtIdP <-->|TB2| KC
    UI --> API
    API -->|TB2 signing keys| KC
    Worker -->|TB4 service token| API
    Sched -->|TB4 service token| API
    API -->|TB4| Temporal
    Worker -->|TB4| Temporal
    API -->|TB4| PG
    API -->|TB4| Bao
    Worker -->|TB4| Bao
    API -->|TB4| S3
    API -->|TB4| Zot
    Worker -->|TB5| DinD
    DinD --> Steps
    NFLOG -.- DinD
    Steps -->|TB5 run token| API
    DinD -->|TB5 run token| Zot
    Worker -->|TB6| Devices
    Worker -->|TB6| Ext
    API -->|TB6| Ext
    Steps -->|TB6| Devices
    Steps -->|TB6| Ext
    Devices -->|TB3 download links| UI
```

| ID | Boundary | Between |
|---|---|---|
| TB1 | Client edge | Browsers and API clients, and the UI's nginx with the API behind it |
| TB2 | Identity | Keycloak, and the browsers, the API and external identity providers |
| TB3 | Public webhook ingress | External systems, and `POST /hooks/{path_token}` |
| TB4 | Internal service network | The API, worker and scheduler, with each other and with the bundled stores |
| TB5 | Flow-container sandbox | The worker, and the containers flows run |
| TB6 | Outbound | The worker, the sandbox and the API, and managed devices and integrated systems |
| TB7 | Tenant and privilege | One organization and another; an organization and the platform |
| TB8 | Code supply | Plugins, extensions, dependencies and the release pipeline, and the running processes |
| TB9 | Host | The containers, and the Docker host and its operator |

### Components

| Component | Image | Zone | Reachable from outside the compose network |
|---|---|---|---|
| `ui`: the web app, and nginx proxying `/api/` to the API | `hegemony/ui` | Edge | Yes: the published UI port (`UI_BIND_ADDRESS`, `UI_PORT`) |
| `api` | `hegemony/api` | Platform services | Only through `ui` |
| `worker`, two replicas | `hegemony/worker` | Platform services | No |
| `scheduler` | `hegemony/scheduler` | Platform services | No |
| Keycloak, with its own PostgreSQL (`auth` overlay) | `keycloak/keycloak` | Identity | Its port, bound to `127.0.0.1` unless `KEYCLOAK_BIND_ADDRESS` widens it |
| Temporal, with its own PostgreSQL | `temporalio/server`, `temporalio/admin-tools` for its one-shots | Stores and orchestration | No; its console is opt-in and loopback-only ([Temporal console](../deployment/production-hardening.md#temporal-console)) |
| PostgreSQL for the application | `postgres` | Stores and orchestration | No |
| OpenBao (`openbao-internal` overlay), with `openbao-prep` and `openbao-certs` issuing its TLS certificate | `openbao/openbao`, `alpine/openssl` | Stores and orchestration | No |
| Object store (`s3` overlay) | `versity/versitygw` | Stores and orchestration | Its S3 port, bound to `127.0.0.1` unless `HEGEMONY_S3_BIND_ADDRESS` widens it |
| zot (`registry` overlay) | `project-zot/zot` | Stores and orchestration | No |
| `dind`, `dind-init` | `docker:29-dind` (privileged), `docker:29-cli` | Sandbox | No |
| `egress-nflog` | `hegemony/egress-nflog` | Sandbox, in `dind`'s network namespace | No |

### Data Flows

| Flow | Carries | Authenticated by |
|---|---|---|
| Browser to `ui` and `api` | The web app, API calls, live event streams | Keycloak access token; a single-use [event-stream ticket](auth.md#bff-auth-gateway) |
| API client to `ui` and `api` | API calls | Personal access token or service-account token |
| Browser to Keycloak; Keycloak to an external identity provider | Sign-in | Password and one-time code, or the external provider |
| `api` to Keycloak | The realm's signing keys | None needed: public keys |
| Webhook sender to `api` | Webhook deliveries | The endpoint's HMAC or bearer secret; optionally its source addresses |
| `worker` and `scheduler` to `api` | Step status, events, artifacts, step access, schedule triggers | [Service tokens](auth.md#internal-api-protection) |
| `api` and `worker` to Temporal | Workflows and activities | The compose network only |
| `api` to PostgreSQL, object store and zot | Application data, files, images | Database password; S3 keys; registry tokens the API signs |
| zot to the object store | Image layers and manifests | zot's own S3 key, which on the bundled gateway reaches only the registry's bucket ([Give zot its own S3 key](../deployment/production-hardening.md#platform-registry)); the platform's key, which reaches every bucket, while `HEGEMONY_REGISTRY_ZOT_S3_*` is unset |
| `api` and `worker` to OpenBao | Secret reads (worker), writes and Transit (API) | AppRole credentials, rotated and bound to OpenBao's network |
| `worker` to the sandbox daemon | Container steps | The compose network only: `dind` drops its API port on every other interface, so flow containers cannot reach it; the worker checks the daemon's marker before using it |
| Flow containers to `api` and zot | Managed state; image pulls and pushes | Per-step run tokens |
| `worker`, sandbox and `api` to devices and integrated systems | SSH sessions (shell, network CLI, NAPALM and NETCONF over SSH), HTTP requests, git (flow sync, and `git.commit` pushes from the sandbox), notifications, image pulls | Credentials from the secret store; device host keys |
| Devices to `ui` and `api` | File downloads (`GET /dl/{token}/{filename}`); the API streams the file from the object store | The link's run token, which opens one file |

## Threats by Boundary

Each table walks STRIDE for one boundary. A residual risk names its
treatment: "Accepted" or "Operator" when it has one; a risk with neither
is tracked open work.

### TB1: Client Edge

Everything a user or script sends enters through the UI's nginx, which serves
the web app and proxies the API.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| S | A request carries a stolen or forged identity | Only RS256 tokens from the realm, with issuer, audience and expiry checked ([JWT Validation Security](auth.md#jwt-validation-security)); personal access tokens stored as digests, expiring, revocable ([API Tokens](../guides/api-tokens.md)); a recent sign-in required, and tokens refused, for changing secret backends, permission overrides, organization members and platform settings and for issuing a token, and for any other action an administrator switches it on for ([Step-up Authentication](auth.md#step-up-authentication)) | Tokens are readable by page scripts; the fresh sign-in covers only the actions it is on for, an administrator can switch it off for all but the permission editor (in the editor, or through a configuration import, which does not ask), and it does not prove a second factor was given; session lifetimes to review |
| T | Traffic or the page is altered between browser and API | [Security response headers](../deployment/production-hardening.md#security-response-headers); a wildcard CORS origin refused in production ([CORS](../deployment/production-hardening.md#cors)) | Operator: TLS in front of the UI, and the full Content Security Policy enforced once it reports nothing |
| R | A user denies an action they took | Every mutating route makes an audit decision, checked in CI ([The gates](../development/audit-logging.md#the-gates)); refusals are recorded ([Access decisions](../features/audit-log.md#access-decisions)) | Keycloak's sign-in events are not collected with the audit log |
| I | A caller reads data their role does not allow | Every route maps to an action with a policy, and an unmapped route falls back to requiring authentication ([Role-Based Access Control](auth.md#role-based-access-control)); CI fails a route without a rule | The API access log records each request's query string as sent, except event-stream tickets, webhook path tokens and download-link tokens ([Logs and traces](../deployment/personal-data.md#logs-and-traces)): a client must not put another credential in a query string. The UI's nginx access log names no query string and masks webhook path tokens; its error log names the full request line when an upstream fails |
| I | An outsider learns the release to pick known exploits | `GET /system/version`, which names the release, commit and build date, needs a signed-in caller; the health probes name none ([Policies](auth.md#role-based-access-control)) | The public contract (`/openapi.json`) carries the release number |
| D | Request floods exhaust the API | A user holds at most 10 event-stream tickets ([Rate Limit Behavior](auth.md#rate-limit-behavior)); webhook budgets (TB3) | No API-wide rate limit |
| D | Large request bodies fill the API's memory or disk | The UI's nginx accepts at most 1 MiB under `/api/`; only the upload routes take more, each up to a fixed size above the API's own limit, which answers first: managed states (128 MiB), image archives (2 GiB) and file repository files (8 GiB; `HEGEMONY_IMAGE_REPO_MAX_IMAGE_SIZE_BYTES`, 4 GiB by default). File uploads need `file:manage` (`admin`) and stream to the API, which spools them to a temporary file. Resumable upload chunks (tus) are capped at 128 MiB by nginx and at the upload's declared length by the API; unfinished uploads expire (`HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS`) and the `file_upload_expiry` job discards their parts | No quota on how much an admin uploads, or on the temporary disk several large uploads at once take |
| E | A lower role reaches an admin function | One middleware enforces every route; `permission:manage` cannot be overridden ([Actions and Overrides](auth.md#actions-and-overrides)); the most dangerous flow options need `admin` ([Handler-level narrowing](auth.md#handler-level-narrowing)); production refuses to start with authentication off | The startup checks apply only when `HEGEMONY_ENVIRONMENT` says production; each route is not yet tested against each role over HTTP |

### TB2: Identity

Keycloak is the single trust anchor: every user, local or brokered from an
outside provider, reaches the API with a token the realm signed.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| S | Someone guesses or reuses a password | Brute-force lockout, password policy, no self-registration, a one-time code for admins ([Keycloak Security Features](auth.md#keycloak-security-features), [Multi-factor authentication](auth.md#multi-factor-authentication)); PKCE with S256 ([Sign-in code exchange](../reference/cryptography.md#sign-in-code-exchange)) | Operator: users who sign in through an outside provider get their second factor there |
| T | A token is forged or its signing keys are swapped | The API validates one issuer and fetches its keys from the realm ([Federated identity](multi-tenancy.md#federated-identity--idp--org-mapping)) | The API reaches Keycloak in plain text on the compose network |
| S | A forged `Host` or `X-Forwarded-Host` header makes Keycloak name another address in tokens, sign-in pages and email links | In production (`KC_HOSTNAME_STRICT=true`) Keycloak has one fixed hostname, taken from `HEGEMONY_KEYCLOAK_PUBLIC_ISSUER`, and ignores request headers for its URLs ([Dual issuer configuration](auth.md#dual-issuer-configuration-docker-environments)) | Operator: with `KC_HOSTNAME_STRICT=false` (the dev stack, or a deployment that turns it off) Keycloak trusts those headers, so only the proxy in front of it may set them |
| E | An identity-provider group grants an organization role it should not | Group mappings are managed by organization or platform admins; manual memberships are never changed by them; every change is audited with `source: idp` ([Access decisions](../features/audit-log.md#access-decisions)) | Operator: who controls the provider's groups controls these roles |
| E | A person who left keeps access | With group sync on, memberships the claims no longer give are removed; tokens can be revoked per user | Leaving the provider does not disable tokens or the user |
| R | Sign-in attempts cannot be traced | First sign-in and membership changes are audited | Keycloak's own events stay in Keycloak |

### TB3: Public Webhook Ingress

`POST /hooks/{path_token}` takes requests from anyone who can reach the API;
it authenticates inside the handler. The one other such route is
`GET /dl/{token}/{filename}`, a file download link a running step issued for
a target: its token is a run token that opens one file for minutes
([Download Links Issued by Steps](auth.md#download-links-issued-by-steps)).
Who reads a link in that time can download the file, so links belong on
HTTPS or on the management network
([Object store data and backups](../deployment/production-hardening.md#object-store-data-and-backups)).

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| S | A forged delivery starts a flow | An address with 256 random bits; HMAC-SHA256 over a timestamp and the body, HMAC-SHA512 for NetBox, or a bearer secret; signatures compared in constant time; an optional source address list ([Security](../features/webhooks.md#5-security)) | Accepted: NetBox's signature carries no timestamp; its mitigations are documented ([Signature Algorithm](../features/webhooks.md#signature-algorithm)) |
| T | A captured delivery is replayed | A replay window on signed timestamps; an idempotency key answered with `409`, unless its first delivery was refused with `429` and ran nothing ([Idempotency](../features/webhooks.md#6-idempotency--concurrency)) | None beyond the row above |
| R | A sender's deliveries cannot be traced | A delivery log per endpoint, and audit entries ([Observability](../features/webhooks.md#7-observability)) | None |
| D | A flood costs database queries and secret lookups | An instance-wide ceiling before the endpoint lookup, a per-endpoint budget before the body is read, a delivery limit ([Public webhook endpoint](../deployment/production-hardening.md#public-webhook-endpoint)) | The budgets are per process; Operator: an external limiter in front of several replicas |
| E | A delivery runs something other than its target | An endpoint targets one flow of its own organization, and its runs pass the same admission as manual runs | None |
| E | A payload makes the worker render a template | Payload values are data: never rendered, checked in full against the flow's fields, and dropped when the flow declares no such field ([Templates in run inputs](../features/flow-interface-builder.md#templates-in-run-inputs)) | None |

### TB4: Internal Service Network

The platform services and the bundled stores talk over the compose network.
Temporal, PostgreSQL, OpenBao and zot publish no port.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| S | Something on the network calls the internal routes as the worker or the scheduler | A Keycloak token from the worker's or the scheduler's own client (client credentials), checked for signature, audience, expiry and issuer; any other client is refused, a person's token and `hegemony-automation` included; each kind may call only the routes an allow-list per route gives it (a new internal route is refused until listed), and a refused call is audited; a service token is refused on user routes; each Compose service gets only its own client secret; tokens live 5 minutes by default instead of a static secret on every request; published placeholder secrets refused in production ([Internal API Protection](auth.md#internal-api-protection)); internal routes take the organization from the run, never from the caller ([Temporal / worker propagation](multi-tenancy.md#temporal--worker-propagation)) | Someone with access to the Docker host or the env file can read both client secrets. Two workers share one client, so the API cannot tell them apart; there is no identity per worker yet |
| I, T | Traffic between services is read or changed | No published ports; OpenBao reached over verified TLS ([Internal OpenBao](../features/openbao-internal.md#what-is-already-hardened-and-what-is-left)) | Temporal, PostgreSQL, worker to API and API to Keycloak are plain text |
| I | A copy of a store's data is read | Secret values only in the secret backend; state encrypted per version; no secret values in Temporal's history ([Security Notes](../features/secrets.md#security-notes)) | PostgreSQL, the object store and Temporal's payloads rely on the host's disk encryption |
| T, R | Audit entries are changed or removed | Entries are written in the same transaction as the change; the table refuses updates and deletes except retention ([Retention and immutability](../features/audit-log.md#retention-and-immutability)) | Someone holding the database credential can still change it; the copy a SIEM keeps is a log mirror, not a delivery-guaranteed export, and only when the operator turns it on ([Log Shipping](../deployment/log-shipping.md)) |
| I, E | An admin console exposes every organization | The Temporal, OpenBao and object store consoles are opt-in, and bound to loopback by default ([Temporal console](../deployment/production-hardening.md#temporal-console)) | Operator: open them only on demand |
| E | A service's credentials reach more than it needs | Only the API, worker, scheduler and migration job load the platform env file; every other service, the `ui` included, gets only the settings it names ([Platform environment and secret files](../deployment/production-hardening.md#platform-environment-and-secret-files)); the worker reads secrets but writes them through the API ([Secrets Written by Steps](auth.md#secrets-written-by-steps)); only the API holds the registry signing key ([Platform registry](../deployment/production-hardening.md#platform-registry)); OpenBao credentials expire and are bound to its network ([What the bundled store already does](../deployment/production-hardening.md#what-the-bundled-store-already-does)) | The API, worker, scheduler and migration job share one env file, so each holds credentials only some of them use |
| D | A store is lost | Object store backup and restore task; OpenBao unseals itself after a restart | No procedure for every store |

### TB5: Flow-Container Sandbox

Container steps run whatever image and commands a flow names, on a dedicated
Docker-in-Docker daemon.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| E | A flow container reaches the host | Every flow container runs on the sandbox daemon, never the host's; the worker refuses a daemon that is not the attested sandbox ([Flow-container sandbox](../deployment/production-hardening.md#flow-container-sandbox)); host-access options need `admin` ([Handler-level narrowing](auth.md#handler-level-narrowing)) | Accepted: the sandbox is containment, not a hard boundary, because `dind` runs privileged; Operator: a dedicated, patched host |
| E, T | A step with host access controls other runs' containers | Only `admin` may give a step host access ([Handler-level narrowing](auth.md#handler-level-narrowing)); other flow containers cannot reach the sandbox daemon's API, which `dind` serves on the compose network only ([Flow-container sandbox](../deployment/production-hardening.md#flow-container-sandbox)) | Accepted: a step with host access administers the whole sandbox; Operator: restrict who edits flows and review changes through git ([Docker daemon access](../deployment/production-hardening.md#docker-daemon-access)) |
| I | A container sends data where it should not | Egress policies per flow and step, enforced inside the sandbox; widening one needs `admin` ([Flow settings](../guides/flows.md#flow-settings-worth-knowing), [Container Sandbox](container-sandbox.md#egress-policies)); each step's evidence records the policy it ran under and how it was enforced ([Egress policy in the evidence](../guides/flows.md#egress-policy-in-the-evidence)) | Operator: give flows an egress policy; a `git.commit` step pushes what earlier steps read from devices (such as running configurations) to its repository, so that repository's readers see it: name only that Git server in the step's egress policy and protect the repository like the evidence |
| S, E | A step token is reused beyond its step | Run tokens are minted per step, stored as digests, revoked when the step ends, and scoped to one state or to the organization's registry paths ([Terraform/OpenTofu State Backend](auth.md#terraformopentofu-state-backend), [Platform Registry](auth.md#platform-registry)) | Accepted: a build step may replace any tag of its organization's images; reference images by digest ([Platform registry](../deployment/production-hardening.md#platform-registry)) |
| R | A container cannot be traced to its run | Containers carry the run, step and stack in their names and labels ([Container Handler](overview.md#container-handler-docker-in-docker)) | None |
| D | Images and volumes fill the sandbox's disk | A maintenance job prunes dangling images and build cache | Operator: watch the `dind-data` volume ([Host requirements](../deployment/production-hardening.md#host-requirements)) |

### TB6: Outbound to Devices and Integrated Systems

The worker logs in to devices, and steps and the API reach external systems.
Devices fetch files through download links the API serves (TB3), never from
the object store.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| S | A device impostor receives credentials | Shell, network-CLI, NAPALM and NETCONF steps check the device's and the jump host's SSH key (NETCONF's for the NETCONF port, 830 by default), and store a first key before any credential is sent ([SSH Host Keys](../features/ssh-host-keys.md#trust-on-first-use)) | Accepted: first contact trusts whatever answers unless a key is pinned and the mode is `strict`; the [documented limits](../features/ssh-host-keys.md#limits) apply |
| S | A server impostor passes a step's TLS check | Steps trust the system store plus only the run organization's own [trusted CAs](../features/trusted-cas.md), which admins manage; another organization's or the shared organization's list never applies, and a step's CA bundle pins its CAs | Operator: add only CAs you control or have checked; a trusted CA can vouch for any name its certificates cover |
| I | Credentials appear in output, evidence or logs | The values a step resolved are masked in its live output, evidence, result and the worker's log ([Redaction of step output](../features/secrets.md#redaction-of-step-output)) | Values resolved outside a step are not covered; Accepted: the documented limits of redaction |
| I | Recorded device sessions are decrypted later | Post-quantum key exchange where the transport and device offer it ([Network](../reference/cryptography.md#network)) | Not on most devices yet |
| T | An integrated system feeds the platform hostile content | Inventory files parsed safely and size-limited; the UI escapes what it renders ([Trusted input boundaries](../deployment/production-hardening.md#trusted-input-boundaries)) | Operator: write access to git and inventory sources is editor access |
| I, E | The platform is used to reach internal addresses | `http.request` refuses loopback, link-local, unspecified and multicast addresses; egress policies apply to worker-side steps too ([Step handlers in the images](../deployment/production-hardening.md#step-handlers-in-the-images)); the API tests no registry login on private addresses | Operator: an egress policy on flows that call `http.request` or `netbox.*` |
| E | A step writes secrets or starts syncs beyond what was meant | Off until an admin allows it, limited to named path prefixes or providers, and only for a running step whose handler declares it ([Secrets Written by Steps](auth.md#secrets-written-by-steps), [Inventory Syncs Started by Steps](auth.md#inventory-syncs-started-by-steps)) | None |
| R | Evidence claims a result that did not happen | Steps record their evidence; container steps record the image digest they ran, and an install step whose SSH login fails is recorded as failed. An artifact's step comes from its step run, which must belong to the run; the API refuses an artifact that names a different step, or a step without its step run, so one step cannot label its evidence as another's | Every worker may still name any step run of a run it writes to: workers share one identity until per-step leases tell them apart |

### TB7: Tenant and Privilege

Organizations share the instance; business data belongs to exactly one of
them, and platform functions belong to platform admins.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| I | One organization reads another's data | An organization on every row, explicit filters with a session-level safety net, cross-organization reads answered as missing, and tests that block an unclassified model ([Query scoping](multi-tenancy.md#query-scoping--two-layers), [Cross-org integrity](multi-tenancy.md#cross-org-integrity)) | Every secret backend is available to every organization, so a backend cannot be reserved for one of them; paths decide access instead, and those outside `orgs/<slug>/` belong to the default organization ([Multi-tenancy](../../TODO.md#multi-tenancy)) |
| I | A flow resolves another organization's secrets | Paths namespaced per organization and checked by the worker before the backend is asked; `env()` and `file()` refused in organization content ([Runtime template enforcement](multi-tenancy.md#runtime-template-enforcement-worker)) | Accepted: shared-organization secrets are readable by every tenant that can use them ([Shared organization secrets](../deployment/production-hardening.md#shared-organization-secrets)) |
| T | A tenant changes shared content | Shared-organization rows are read-only to other organizations, refused at flush ([Shared organization](multi-tenancy.md#shared-organization-cross-org-read-only-content)) | None |
| I | A platform auditor token reads more than the audit log | Only an unbound token with exactly the `auditor` scope qualifies, and only a platform admin can mint unbound tokens; the middleware refuses it on every organization-scoped route outside `audit_log:view` and `audit_log:export`, and platform routes keep their role check ([Route Scope](auth.md#route-scope-org-vs-platform)) | Accepted: the audit log's details (before and after values, actor names, client addresses) of every organization reach whoever holds the token, so it belongs only to the system that pulls |
| E | An organization admin acts across the platform | Routes are classified organization or platform; platform routes need the realm `admin` role ([Route Scope](auth.md#route-scope-org-vs-platform)) | Accepted: a revoked membership is honored within 30 seconds ([Caching](multi-tenancy.md#caching)) |
| E | A run input reads secrets the caller may not | A templated run input needs the permission to edit the flow and may not use `secret()`, `env()` or `file()`; a parent flow's values reach its child as data ([Templates in run inputs](../features/flow-interface-builder.md#templates-in-run-inputs)) | Accepted: a run-input template can read organization variables, and a variable's value may call `secret()`, which the flow's own steps can read too |
| E | One person runs and approves the same change | `approver` is separate from `editor` and `operator` ([Separation of Duties](auth.md#separation-of-duties)) | Admins and tokens with both scopes can approve their own runs; no multi-approver option |

### TB8: Code Supply

What runs in the processes: the platform's code, its dependencies, the
first-party plugins, and the images that carry them.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| T | A tampered or unexpected plugin or extension runs | Plugins are installed into the API and worker environments by the deployment operator, never through the application ([Installed Plugins](../guides/plugins.md#this-page-is-read-only)); extensions stay off until a platform admin enables them, and conflicting ones are refused ([Extensions](../features/extensions.md#refused-extensions)) | Plugins load with no allowlist or hash check, and installed extensions' code runs at discovery |
| T | A plugin package in the images is not the pinned, reviewed release | The images install the first-party plugin packages from PyPI at the versions `uv.lock` records and verify every file against its hash; the release-train check fails when `uv.lock` and the pinned plugin releases disagree ([Plugin pins](../development/release-process.md#plugin-pins)); the plugin repositories publish to PyPI by trusted publishing, with provenance, after an approval | Trust in a new version rests on the `hegemony-sh` PyPI organisation and its maintainer accounts until it is locked; a version tampered with before it was locked would be locked with its hash |
| T | A published image is not what was built | Each image is pushed by digest, scanned at that digest, and only then tagged; base images are pinned by digest ([Release pipeline](../development/release-process.md#2-automated-release-pipeline)) | Images are signed and attested once the `SIGN_IMAGES` repository variable is set, and images released before then stay unsigned; the release workflow installs its own toolchain at exact versions but without a lockfile, so without integrity hashes |
| I | A plugin's load error reveals internal paths or hosts to an operator | The installed-plugins API returns the error text to platform admins only; other callers see just that the plugin failed ([Find problems](../guides/plugins.md#find-problems)) | The API log holds the full traceback for whoever can read the logs |
| I, E | A dependency carries a known vulnerability | Bandit, pip-audit, Semgrep and gitleaks on every pull request ([enforced gates](../development/ai-assisted-development.md#the-enforced-gates-and-assurance-checks)); a bill of materials per image ([SBOM](../development/sbom.md)) | New vulnerable dependencies not blocked at review; automatic update pull requests cover only container images and plugin pins, with no written patch policy; the bills of materials have known gaps ([SBOM](../development/sbom.md)); weekly checks miss one image |
| I, E | A cached package layer retains a known vulnerability after a fix is released | Release builds refresh the Debian package upgrade layers for API, worker, scheduler and egress-nflog on every run and retry; scheduled image scans refresh the three Python images they build. Trivy blocks publication on fixable HIGH/CRITICAL findings ([Release pipeline](../development/release-process.md#2-automated-release-pipeline)) | Findings without an available fix remain in the non-blocking report; local builds need a new `SECURITY_PATCH_REFRESH` build argument to refresh cached upgrades; operators must deploy the patched release |
| T | An unreviewed change reaches a release | Human review and DCO sign-off on every pull request | Release tags are not signed |
| All | A fixed vulnerability stays in deployments | A private reporting and disclosure process ([SECURITY.md](../../SECURITY.md)) | No long-term-support line is named yet ([Supported versions](../../SECURITY.md#supported-versions)); the platform does not tell admins that a security update is available |

### TB9: Host

The containers run on a host the deployment operator controls; some of them
hold rights on that host.

| STRIDE | Threat | Controls in place | Residual risk |
|---|---|---|---|
| E | A compromised worker takes over the host | The worker mounts no host Docker socket, joins no host group and runs as an unprivileged user; the only daemon it controls is the sandbox's ([Docker daemon access](../deployment/production-hardening.md#docker-daemon-access)) | The sandbox daemon is privileged, so controlling it can still reach the host; Operator: a dedicated host |
| E | A compromised platform container has more rights than it needs | The API, worker and scheduler images run as an unprivileged user; the bundled OpenBao drops every capability and runs read-only | The same settings for the platform's own containers, and a non-root UI |
| I | Platform credentials are read from the host | The OpenBao seal key is readable only by OpenBao; its CA key sits in a volume only `openbao-prep` and `openbao-certs` (no network, serving nothing) mount; the registry signing key is given to the API alone | Operator: protect the env file, the volumes and the recovery keys ([What you still have to decide](../deployment/production-hardening.md#what-you-still-have-to-decide)) |
| D | A container fills the disk with its log | Every container's log is rotated at a set size and file count ([Container logs](../deployment/production-hardening.md#container-logs)) | With log shipping, a collector down long enough that a container logs more than Docker holds in memory loses those lines from the shipped copy; the local copy keeps them until it rotates |
| I, T | The log-shipping collector reads data it should not, or ships forged lines | Only with the opt-in `logs` overlay; Docker sends `log-shipper` each line of this stack's containers, and it mounts nothing from the host and runs as its image's usual user; its Fluent Forward port has no authentication, so it sits alone on its own network, where no stack or flow container can reach it, and is published on the host's loopback only; lines without this stack's labels and project are dropped; the logs of `log-shipper`, `otel-collector` and `openbao-token` never reach it ([Log Shipping](../deployment/log-shipping.md#security)) | A process on the host can connect to the loopback port and add lines that claim to be the stack's, audit-mirror lines included; the audit log in the database is unaffected; Operator: treat `hegemony.audit` lines in the SIEM as a copy, TLS to the SIEM, and shell access to the host kept to administrators |
| D | The stack does not come back after a reboot | Restart policies and fail-fast dependencies ([Restart policy](../deployment/production-hardening.md#restart-policy-and-reboot-survival)) | One host |
| R | Events cannot be ordered across services | Timestamps on every audit entry and run event | Operator: NTP on every host ([Time synchronization](../deployment/production-hardening.md#time-synchronization)) |

## Operator Responsibilities

A self-hosted deployment is secure only with these in place. The
[production checklist](../deployment/production-hardening.md#checklist) is
the full list.

- Set `HEGEMONY_ENVIRONMENT=prod`, and generate every credential fresh
  ([Credentials](../deployment/production-hardening.md#credentials)).
- Terminate TLS in front of the UI and Keycloak, with a certificate browsers
  trust; then turn on HSTS and enforce the full Content Security Policy
  ([Security response headers](../deployment/production-hardening.md#security-response-headers)).
- Publish the UI and Keycloak to users' networks only through your TLS
  proxy, and the object store's S3 port only where browsers must download
  from it; never publish the sandbox daemon, zot, Temporal, OpenBao or
  PostgreSQL ([UI port exposure](../deployment/production-hardening.md#ui-port-exposure),
  [Flow-container sandbox](../deployment/production-hardening.md#flow-container-sandbox),
  [Platform registry](../deployment/production-hardening.md#platform-registry),
  [Object store data and backups](../deployment/production-hardening.md#object-store-data-and-backups)).
- Run the stack on a dedicated, patched host that allows the sandbox
  ([Host requirements](../deployment/production-hardening.md#host-requirements),
  [Docker daemon access](../deployment/production-hardening.md#docker-daemon-access)).
- Keep the env file, the Docker volumes and the OpenBao recovery keys away
  from anyone who should not administer the instance
  ([What you still have to decide](../deployment/production-hardening.md#what-you-still-have-to-decide)).
- Give `flow:manage` and `run:trigger` only to people trusted with device
  access, give flows egress policies, and leave out of the images any step
  the deployment must not offer
  ([Step handlers in the images](../deployment/production-hardening.md#step-handlers-in-the-images)).
- Control write access to git and inventory repositories
  ([Trusted input boundaries](../deployment/production-hardening.md#trusted-input-boundaries)).
- Require multi-factor authentication at any outside identity provider, and
  manage its groups as role grants
  ([Multi-factor authentication](auth.md#multi-factor-authentication)).
- Pin the SSH host keys of devices that matter and use `strict` mode
  ([SSH Host Keys](../features/ssh-host-keys.md#modes)).
- Keep the admin consoles closed
  ([Temporal console](../deployment/production-hardening.md#temporal-console)).
- With several API replicas, run a secured Valkey for tickets and a rate
  limiter in front of the API
  ([Multi-replica deployments](../deployment/production-hardening.md#multi-replica-deployments)).
- Keep time from NTP, ship the audit log and logs off the host
  ([Log Shipping](../deployment/log-shipping.md)), and back up
  every store ([Time synchronization](../deployment/production-hardening.md#time-synchronization),
  [Object store data and backups](../deployment/production-hardening.md#object-store-data-and-backups)).
- Install security updates as releases publish them.

## Keeping This Assessment Current

Revisit this page, in the same pull request, when a change:

- adds an entry point: a route with the `public`, `custom` or `service`
  policy, a published port, or a new inbound protocol;
- adds or moves a trust boundary: a new service or network, a change in
  privileges (privileged mode, capabilities, mounted sockets), or a change in
  which component holds a credential;
- adds, replaces or removes a bundled third-party component;
- adds a plugin subsystem or a way for extensions to run code;
- removes a residual risk this page names, or adds one.

Also revisit it before each release, and after a vulnerability that touched
a boundary has been disclosed. Record each review below.

Its entry in `docs/docs-map.yaml` makes the freshness gate flag this page when
a pull request changes the production compose files and overlays, the
published images' Dockerfiles, the UI's nginx or the HTTPS proxy
configuration, the files that authenticate requests and classify routes, the
public webhook router, or the plugin and extension loaders. Such a pull
request updates the page or states why it does not need to
(`Docs-Not-Needed`).

| Date | Review | Where |
|---|---|---|
| 2026-10-15 | First assessment, against the code of that date | Before the 1.0.0 release, in the change that added this page |
