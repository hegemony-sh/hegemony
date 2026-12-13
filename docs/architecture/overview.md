<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Architecture Overview

## Table of Contents

1. [Overview](#overview)
2. [System Architecture](#system-architecture)
3. [Component Details](#component-details)
4. [Data Flow](#data-flow)
5. [Database Schema](#database-schema)
6. [Flow Engine](#flow-engine)
7. [Schedule Automation](#schedule-automation)
8. [Git Repository Integration](#git-repository-integration)
9. [API Endpoints](#api-endpoints)
10. [Deployment Architecture](#deployment-architecture)
11. [Security Considerations](#security-considerations)

---

## Overview

Hegemony is a proof-of-execution platform for deterministic, long-running infrastructure workflows. Built on Temporal.io with a declarative Flow Engine, it provides:

- **Declarative Workflows**: YAML/JSON-defined flows with pluggable handlers
- **Deterministic Execution**: Reliable, resumable workflow execution
- **Real-time Updates**: Server-Sent Events (SSE) for live progress tracking
- **Audit Trail**: Persistent event logging for compliance and debugging
- **Clean Separation**: Workflow orchestration decoupled from execution logic

### Core Principles

```mermaid
mindmap
  root((Hegemony))
    Determinism
      Reproducible workflows
      Fault tolerant execution
    Observability
      Real-time event streaming
      Complete audit trail
      Step-by-step progress
    Extensibility
      Pluggable handlers
      Declarative flows
      Handler registry
    Security
      SSH credential management
      Secret-reference based resolution
      Evidence collection
```

---

## System Architecture

### High-Level Architecture

```mermaid
flowchart TB
    subgraph Client["Client Layer"]
        UI[React UI<br/>Vite + TypeScript]
    end

    subgraph API["API Layer"]
        FastAPI[FastAPI Server<br/>Control Plane]
        SSE[SSE Endpoint<br/>Real-time Events]
    end

    subgraph Orchestration["Orchestration Layer"]
        Scheduler[Scheduler<br/>Due schedules + maintenance ticks]
        Temporal[Temporal Server<br/>Workflow Engine]
        TemporalUI[Temporal UI<br/>Admin Console<br/>opt-in, loopback only]
    end

    subgraph Worker["Execution Layer"]
        TWorker[Temporal Worker<br/>Python Activities]
        Handlers[Handler Registry<br/>SSH/CLI Execution]
        ContainerExec[Container Execution<br/>Docker-in-Docker]
        DockerDaemon[Sandbox Docker Daemon<br/>dind service, tcp://dind:2375]
    end

    subgraph Data["Data Layer"]
        AppDB[(PostgreSQL<br/>App Database)]
        TemporalDB[(PostgreSQL<br/>Temporal State)]
    end

    subgraph Infrastructure["Target Infrastructure"]
        Devices[Network Devices<br/>SSH/NETCONF/gNMI]
    end

    UI -->|HTTP/REST| FastAPI
    UI -->|SSE| SSE
    FastAPI -->|gRPC| Temporal
    FastAPI -->|Async| AppDB
    Temporal --> TemporalDB
    Temporal -->|Task Queue| TWorker
    TWorker --> Handlers
    TWorker -->|HTTP /internal/*| FastAPI
    Scheduler -->|HTTP /internal/*| FastAPI
    Handlers -->|SSH| Devices
    Handlers --> ContainerExec
    ContainerExec -->|Docker API| DockerDaemon
    TemporalUI --> Temporal
```

### Component Interaction Sequence

```mermaid
sequenceDiagram
    participant U as User/UI
    participant A as API (FastAPI)
    participant T as Temporal Server
    participant W as Worker
    participant D as App Database
    participant N as Network Device

    U->>A: POST /runs (start flow)
    A->>D: Create Run (StepRuns created dynamically by worker via create_step_run activity)
    A->>T: Start FlowExecutionWorkflow
    A-->>U: Return run_id

    T->>W: Schedule execute_step Activity
    W->>A: PATCH /internal/step-runs/{step_run_id} (status: RUNNING)
    A->>D: Update step status
    W->>A: POST /internal/runs/{id}/events
    A->>D: Store event
    W->>N: Execute handler (SSH)
    N-->>W: Command output
    W->>A: POST /internal/runs/{id}/artifacts
    A->>D: Store artifact
    W->>A: PATCH /internal/step-runs/{step_run_id} (status: SUCCESS)
    A->>D: Update step status
    W-->>T: Activity complete

    loop For each step
        T->>W: Schedule next step
    end

    U->>A: GET /bff/runs/{id}/events/stream (SSE)
    A->>D: Stream events
    A-->>U: Real-time updates
```

---

## Component Details

### Frontend (UI)

| Aspect | Details |
|--------|---------|
| **Framework** | React 18 + TypeScript |
| **Build Tool** | Vite |
| **Routing** | React Router DOM |
| **State Management** | TanStack Query (React Query) + fetch API |

#### UI Pages

```mermaid
graph LR
    subgraph Pages
        Flows[Flows List]
        RunDetail[Run Detail]
        Runs[Runs List]
        Devices[Device Inventory]
        Sites[Site Hierarchy]
        Triggers["Triggers (Schedules / Webhooks)"]
        Approvals[Approvals]
        Credentials["Settings / Registry Credentials"]
        Secrets[Secrets]
        Variables[Variables]
        FileRepositories[File Repositories]
        Notifications[Notifications]
        Settings[Settings / Backends]
        AuditLog[Audit Log]
    end

    Flows --> RunDetail
    Runs --> RunDetail
    Sites --> Devices
    Devices -.-> Flows
    Notifications -.-> Flows
```

**Runtime env-key registry:** the worker self-registers the names (never values) of `HEGEMONY_*` environment variables it can see by POSTing to
`/internal/runtime/env-keys` on startup and on every `down -> up` reconnect, and clears them via DELETE on graceful shutdown. Operators can
view the merged API + worker view at `Settings -> Environment Variables` (admin-only, gated centrally by the RBAC registry in `apps/api/auth/actions.yaml` + `routes.yaml`). No operator
action is required to register keys — they are discovered automatically from process environment.

### Backend (API)

| Aspect | Details |
|--------|---------|
| **Framework** | FastAPI (async) |
| **ORM** | SQLAlchemy 2.0 (async) |
| **Database** | PostgreSQL 15 |
| **Migrations** | Alembic |

#### API Structure

```mermaid
classDiagram
    class FastAPI {
        +lifespan()
        +health_check()
    }

    class FlowEndpoints {
        +create_flow()
        +get_flow()
        +list_flows()
    }

    class RunEndpoints {
        +create_run()
        +get_run()
        +list_runs()
        +list_run_events()
    }

    class BffRunEndpoints {
        +stream_run_events()
    }

    class DeviceEndpoints {
        +create_device()
        +get_device()
        +list_devices()
        +update_device()
        +delete_device()
    }

    class SiteEndpoints {
        +create_site()
        +get_site()
        +list_sites()
        +get_site_tree()
    }

    FastAPI --> FlowEndpoints
    FastAPI --> RunEndpoints
    FastAPI --> BffRunEndpoints
    FastAPI --> DeviceEndpoints
    FastAPI --> SiteEndpoints
```

### Worker

| Aspect | Details |
|--------|---------|
| **Framework** | Temporal Python SDK |
| **Transport** | SSH (Netmiko/Paramiko for network CLI; asyncssh for `shell.*`) |
| **Pattern** | Handler-based execution |

#### Activity Types

```mermaid
graph TB
    subgraph Activities["Flow Activities"]
        ES[execute_step<br/>Run step handler]
        USS[update_step_status<br/>Persist step state]
        URS[update_run_status<br/>Persist run state]
        ERE[emit_run_event<br/>Record event]
        CSR[create_step_run<br/>Dynamically create StepRun]
        CAR[create_approval_request<br/>Create approval gate]
        DN[dispatch_notification<br/>Send notifications]
        SRM[stop_run_monitors<br/>Lifecycle: stop monitors]
        PSS[prepare_sleep_step / finish_sleep_step<br/>general.sleep around a workflow timer]
    end

    subgraph Handlers["Handler Registry"]
        CLI["netcli.*<br/>Network CLI over SSH"]
        SSH["shell.*<br/>Shell commands over SSH"]
        CONTAINER["container.run / container.build<br/>Sandbox Docker daemon"]
        CUSTOM["other plugin wheels<br/>Extensible"]
    end

    ES --> Handlers
```

#### Container Handler (Docker-in-Docker)

The `container.run` handler enables running arbitrary Docker containers as flow steps. This supports use cases like firmware image preparation, config generation scripts, and custom tooling that cannot run directly on the worker.

**Architecture:**

- Flow containers run on a dedicated privileged `docker:dind` sandbox service
  (`deploy/compose/docker-compose.dind.yml`), never on the host Docker daemon.
  `HEGEMONY_CONTAINER_DOCKER_HOST` names it (`tcp://dind:2375`, set by that
  file), and every docker invocation the handler and the startup janitor spawn
  carries it as a per-invocation `DOCKER_HOST`, so the whole flow-container
  estate (step containers, demo lab, Gitea, flow-built images) lives inside
  the sandbox. There is no host-socket mode: the worker refuses to start when
  the setting or the sandbox token is empty, or when the daemon that answers
  is not the attested sandbox, and each step refuses an empty setting on its
  own. A sandbox that is merely slow to come up gets a bounded wait
  (`HEGEMONY_CONTAINER_DOCKER_WAIT_SECONDS`), after which the worker starts
  degraded and keeps probing in the background: every container step is
  refused until the sandbox answers and is attested, so no step runs on a
  daemon the worker has not checked, and the startup janitor sweeps only a
  daemon that has passed (after a degraded start, once it passes and before
  container steps are enabled). Until then the worker's heartbeat does not
  advertise the `containers` capability (a starting worker withdraws the one
  its previous process advertised before it waits), so shared-worker
  assignment pins no new `shared` or `explicit` run to it. A run already
  pinned to it keeps that pin across a restart, and its container steps are
  refused there until the sandbox is attested. A late sandbox that fails
  attestation stops the worker with a non-zero exit, as it would have at
  startup; a token changed after `dind-init` stamped the marker fails this
  way, and [Production Hardening](../deployment/production-hardening.md#rotating-the-sandbox-token)
  gives the recovery. A wait of `0` only skips the blocking wait: the worker
  still probes once, and attests or refuses a daemon that answers before it
  connects to Temporal. See [Container Sandbox](container-sandbox.md#startup-and-restarts).
- The worker mounts no host Docker socket. It derives its stable worker id
  from its Compose container name, which it reads from a reverse DNS lookup
  of its own address. No flow container can reach the host daemon.
- Container images are pulled on-demand; a configurable allow-list restricts which images may be used
- Flow attachments are mounted into the container at a configurable path (default: `/workspace`)
- An optional `entrypoint` override maps to Docker `--entrypoint`; when omitted, the image entrypoint/CMD behavior is preserved, and `command` remains shell-script lines joined under `set -e`
- Container stdout/stderr is captured as run artifacts; exit code determines step success/failure
- Containers are cleaned up after execution (removed); orphan cleanup runs on worker startup

**Container marking:** every container a flow creates is attributable to its
run. Names are prefixed with the run id
(`hegemony-<run_id[:8]>-<step_run_id[:8]>-a<attempt>`), and labels carry
the full ids plus the deployment stack: `hegemony.run_id`,
`hegemony.step_run_id`, `hegemony.handler_id`, and `hegemony.stack` (the
compose project name — `hegemony-dev`/`hegemony-prod`/`hegemony-demo` —
from the worker's `HEGEMONY_STACK_NAME` env var). Anything that needs to
find flow containers filters on `hegemony.run_id`; cleanup also scopes by
`hegemony.stack`, so a janitor never touches another stack's containers
even on a daemon they share:

- The worker's startup janitor removes its own stack's orphaned non-running
  containers older than an hour (younger ones may belong to a step another
  worker replica is still provisioning or harvesting; other stacks'
  containers are never touched; unlabeled legacy ones are still cleaned).
- The [demo](../demo.md)'s `task reset` removes its containers and volumes,
  the sandbox's volume with them, so the flow containers inside it go too.

```bash
# Flow containers live inside the stack's sandbox daemon; <stack> is the
# compose project name (hegemony-dev, hegemony-prod, hegemony-demo).
docker exec <stack>-dind-1 docker ps -a --filter "label=hegemony.run_id"
docker exec <stack>-dind-1 docker ps -a --filter "label=hegemony.stack=hegemony-prod"

# The same from deploy/compose, without naming the container:
ENV=prod ./dc.sh exec dind docker ps -a --filter "label=hegemony.run_id"
```

`docker ps` on the host daemon shows no flow containers.

**Deployment:**

- The sandbox is part of every stack: `dc.sh` and the compose tasks apply
  `deploy/compose/docker-compose.dind.yml` whatever `SERVICES` names, `core`
  included. It adds the `dind`, `dind-init` and `egress-nflog` services, and
  `down -v` removes the entire flow estate with its `dind-data` volume
- The host must allow privileged containers and IPv6 bridge networks; see
  [production hardening](../deployment/production-hardening.md#host-requirements)
- The worker Dockerfile installs Docker CLI (pinned version) with its buildx
  plugin (for `container.build`), which reaches the sandbox over TCP

---

## Data Flow

### Flow Execution Flow

```mermaid
flowchart TD
    Start([User Starts Flow]) --> CreateRun[API: Create Run]
    CreateRun --> StartWorkflow[API: Start FlowExecutionWorkflow]
    StartWorkflow --> DynamicStepRuns[Worker: StepRuns created dynamically via create_step_run]

    DynamicStepRuns --> Loop{For Each Step}
    Loop --> ExecuteStep[Worker: execute_step]
    ExecuteStep --> UpdateStatus[Worker: update_step_status]
    UpdateStatus --> EmitEvent[Worker: emit_run_event]

    EmitEvent -->|Success| NextStep{More Steps?}
    NextStep -->|Yes| Loop
    NextStep -->|No| Success([Run Success])

    EmitEvent -->|Failure| Failed([Run Failed])
```

### Event Emission Flow

```mermaid
flowchart LR
    subgraph Worker["Worker Activities"]
        Act[Step Execution]
    end

    subgraph Events["Event Types"]
        SC[stage_change]
        LOG[log]
        ERR[error]
    end

    subgraph Storage["Persistence"]
        DB[(PostgreSQL)]
    end

    subgraph Delivery["Real-time Delivery"]
        SSE[SSE Stream]
        UI[React UI]
    end

    Act --> SC
    Act --> LOG
    Act --> ERR
    SC --> DB
    LOG --> DB
    ERR --> DB
    DB --> SSE
    SSE --> UI
```

---

## Database Schema

### Entity Relationship Diagram

```mermaid
erDiagram
    SITE ||--o{ SITE : "parent_of"
    SITE ||--o{ DEVICE : "contains"
    FLOW_DEFINITION ||--|{ RUN : "executed_as"
    RUN ||--|{ STEP_RUN : "contains"
    RUN ||--|{ RUN_EVENT : "logs"
    RUN ||--|{ RUN_ARTIFACT : "produces"
    RUN ||--o{ RUN_TARGET : "targets"
    DEVICE |o--o{ RUN_TARGET : "resolved_as"
    STEP_RUN ||--o{ RUN_EVENT : "emits"
    STEP_RUN ||--o{ RUN_ARTIFACT : "collects"

    SITE {
        uuid id PK
        string name
        text description
        text location
        jsonb tags
        uuid parent_id FK
        datetime created_at
    }

    DEVICE {
        uuid id PK
        string name
        string hostname
        string mgmt_host
        int mgmt_port
        jsonb mgmt_ips
        string platform
        jsonb attributes
        uuid site_id FK
        jsonb tags
        jsonb access_config
        datetime created_at
    }

    FLOW_DEFINITION {
        uuid id PK
        string name
        int version
        text description
        jsonb definition_json
        datetime created_at
    }

    RUN {
        uuid id PK
        uuid flow_id FK
        int flow_version
        string flow_name
        string workflow_id UK
        enum status
        jsonb related_targets_json
        jsonb resolved_inputs_json
        jsonb step_targets_resolved_json
        jsonb params_json
        datetime created_at
        datetime started_at
        datetime finished_at
        text error_message
        string failed_at_step_id
    }

    RUN_TARGET {
        uuid id PK
        uuid run_id FK
        string step_id
        string target_role
        uuid device_id FK
        string provider_id
        string external_id
        jsonb attrs
    }

    STEP_RUN {
        uuid id PK
        uuid run_id FK
        string step_id
        string name
        jsonb tags_json
        string handler
        int sequence
        enum status
        datetime started_at
        datetime finished_at
        int attempt
        int max_attempts
        text error
        jsonb result_json
    }

    RUN_EVENT {
        uuid id PK
        uuid run_id FK
        uuid step_run_id FK
        bigint seq
        enum kind
        text message
        jsonb attrs
        datetime ts
    }

    RUN_ARTIFACT {
        uuid id PK
        uuid run_id FK
        uuid step_run_id FK
        enum kind
        string name
        text content_text
        jsonb content_json
        datetime created_at
    }

    FLOW_DEFINITION ||--o{ FLOW_ATTACHMENT : "has_files"
    FLOW_DEFINITION_VERSION ||--o{ FLOW_ATTACHMENT_VERSION : "snapshots_files"

    FLOW_ATTACHMENT {
        uuid id PK
        uuid flow_id FK
        string filename
        int size_bytes
        string content_hash
        text content
        string created_by
        datetime created_at
    }

    FLOW_ATTACHMENT_VERSION {
        uuid id PK
        uuid flow_definition_version_id FK
        uuid flow_id FK
        int version
        uuid flow_attachment_id
        string filename
        text content
        string content_hash
        int size_bytes
        string created_by
        datetime created_at
    }

    NOTIFICATION_DESTINATION ||--o{ FLOW_NOTIFICATION_SUBSCRIPTION : "used_by"
    FLOW_DEFINITION ||--o{ FLOW_NOTIFICATION_SUBSCRIPTION : "subscribes_to"

    NOTIFICATION_DESTINATION {
        uuid id PK
        string name UK
        enum type
        bool enabled
        jsonb config_json
        datetime created_at
        datetime updated_at
    }

    FLOW_NOTIFICATION_SUBSCRIPTION {
        uuid id PK
        uuid flow_id FK
        uuid destination_id FK
        string event
        bool enabled
        jsonb filters_json
        datetime created_at
    }

    FLOW_DEFINITION ||--o{ SCHEDULE : "scheduled_by"

    SCHEDULE {
        uuid id PK
        string name
        uuid flow_id FK
        string flow_name
        int flow_definition_version
        enum schedule_type
        enum status
        datetime run_at
        string cron_expression
        int interval_seconds
        string timezone
        jsonb related_targets_json
        jsonb params_json
        datetime last_run_at
        datetime next_run_at
        datetime created_at
        datetime updated_at
    }
```

### Core Enumerations

```mermaid
classDiagram
    %% StepKind is the handler SDK's capability enum (BaseHandler.supported_kinds).
    %% A step's own phase/kind are free-text tags, not enums.
    class StepKind {
        <<enumeration>>
        CHECK
        ACTION
        WAIT
        TRANSFER
        EXECUTE
    }

    class StepStatus {
        <<enumeration>>
        PENDING
        RUNNING
        SUCCESS
        FAILED
        SKIPPED
        CANCELLED
    }

    class RunStatus {
        <<enumeration>>
        PENDING
        RUNNING
        PAUSED
        WAITING_APPROVAL
        WAITING_WINDOW
        SUCCESS
        FAILED
        CANCELLED
    }

    class EventKind {
        <<enumeration>>
        STAGE_CHANGE
        LOG
        ERROR
        NOTIFICATION
        PROGRESS
        GRAPH_FORK_SPLIT
        GRAPH_JOIN_ARRIVAL
        GRAPH_JOIN_COMPLETE
    }

    class ArtifactKind {
        <<enumeration>>
        CLI_OUTPUT
        FACTS_JSON
        TRANSPORT_META
        STEP_RESULT
        POLL_RESULT
        CONNECTIVITY_MONITOR
        COMPARISON_RESULT
        ASSERTION_RESULT
        CONTAINER_OUTPUT
        DOWNLOADABLE_FILE
        EGRESS_REPORT
    }

    class NotificationDestinationType {
        <<enumeration>>
        EMAIL
        SHOUTRRR
        OUTGOING_WEBHOOK
    }

    class NotificationEvent {
        <<enumeration>>
        RUN_STARTED
        RUN_PAUSED
        RUN_RESUMED
        RUN_CANCELLED
        RUN_FAILED
        RUN_COMPLETED
        APPROVAL_REQUESTED
        APPROVAL_APPROVED
        APPROVAL_REJECTED
        APPROVAL_EXPIRED
    }
```

---

## Flow Engine

The Flow Engine is the core execution system for Hegemony. It provides declarative workflow execution.

### Architecture Overview

```mermaid
flowchart TB
    subgraph FlowDefinition["Flow Definition (YAML/JSON)"]
        FD[Flow Definition]
        Steps[Steps Configuration]
        Handlers[Handler References]
    end

    subgraph Execution["Flow Execution"]
        FEW[FlowExecutionWorkflow]
        StepExec[Step Executor]
    end

    subgraph Registry["Handler Registry (hegemony.step_handlers entry points)"]
        Wheels["Plugin wheels: general.*, probe.*, netcli.*, shell.*, evidence.*, container.*, flow.*, …"]
        Monitor["Monitor wheel: monitor.*"]
    end

    FD --> Steps
    Steps --> Handlers
    Handlers --> FEW
    FEW --> StepExec
    StepExec --> Registry
```

### Step Execution Lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> RUNNING: Step starts
    RUNNING --> SUCCESS: Handler succeeds
    RUNNING --> FAILED: Handler fails
    RUNNING --> CANCELLED: Run ends while the step runs
    PENDING --> SKIPPED: Run ends before the step starts
    SUCCESS --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
    SKIPPED --> [*]
```

### Handler Registry Pattern

Handlers are provided by out-of-tree plugin wheels (repo
`hegemony-step-plugins`, one claimed namespace prefix per wheel) that register
handler classes under the `hegemony.step_handlers` entry-point group. The
handler contract lives in the `hegemony-step-sdk` package; the host injects a
`HandlerServices` implementation (`ctx.services`) that provides transports,
secrets, notifications, and artifact operations. Every step handler ships as a
plugin wheel, `monitor.*` included (`hegemony-steps-monitor`).

```mermaid
classDiagram
    class BaseHandler {
        <<abstract, hegemony_step_sdk>>
        +handler_id: str
        +display_name: str
        +config_model: type
        +execute(ctx: HandlerContext) HandlerResult
    }

    class ExecuteCLIActionHandler {
        +handler_id = "netcli.execute"
        +execute(ctx) HandlerResult
    }

    class HttpProbeHandler {
        +handler_id = "probe.http"
        +execute(ctx) HandlerResult
    }

    %% StepHandlerRegistry is the facade a plugin's register() receives; it
    %% stages classes in _pending and commits them to the shared registry.
    %% build_handler(handler_id) is a module function beside it
    %% (packages/core/step_handlers/registry.py).
    class StepHandlerRegistry {
        -_pending: dict
        +register_handler_type(handler_class: type)
    }

    %% tags is the step's key=value map; phase and kind are ordinary keys of
    %% it, read as ctx.tags.get("phase", "") and ctx.tags.get("kind", "").
    class HandlerContext {
        +run_id: str
        +step_run_id: str
        +step_id: str
        +tags: dict
        +target_devices_by_role: dict
        +config: dict
        +params: dict
        +services: HandlerServices
        +timeout_seconds: int
    }

    class HandlerResult {
        +success: bool
        +summary: str
        +error: str
        +metrics: dict
        +evidence: list
        +output: dict
    }

    BaseHandler <|-- ExecuteCLIActionHandler
    BaseHandler <|-- HttpProbeHandler
    StepHandlerRegistry --> BaseHandler
    BaseHandler --> HandlerContext
    BaseHandler --> HandlerResult
```

### Flow Definition Structure

```yaml
# Example flow definition (V2 graph format)
start_node_id: start
nodes:
  - id: start
    type: start
    name: "Start"
  - id: precheck
    type: step
    name: "Pre-upgrade validation"
    tags: {phase: PREPARE, kind: CHECK}
    handler: netcli.collect_evidence
    params:
      commands:
        - "show version"
        - "show inventory"
  - id: backup_config
    type: step
    name: "Backup running config"
    tags: {phase: PREPARE, kind: ACTION}
    handler: netcli.execute
    params:
      commands:
        - "copy running-config startup-config"
  - id: end
    type: terminal
    name: "Done"
edges:
  - source: start
    source_outcome: start
    target: precheck
  - source: precheck
    source_outcome: success
    target: backup_config
  - source: backup_config
    source_outcome: success
    target: end
```

Edges carry no `id` — an edge is identified by its
(`source`, `source_outcome`, `target`, type) combination. Compact exports
merge `source` and `source_outcome` into `source: "node:outcome"`.

A step's tags — `phase` and `kind` among them — are entries of its `tags`
map and nothing else: `FlowGraphNode` has no `phase`, `kind` or `labels`
field and rejects a node that carries one. Only the bundle/git importer
(`deserialize_flow_definition` in `apps/api/services/flow_serializer.py`)
still reads that retired shape, folding it into `tags` (explicit `tags` win,
then `labels`, then `phase`/`kind`) alongside its other upgrades of older
files, and git pull compares an incoming file in that upgraded shape
(`normalize_for_comparison`) so an old-shape file is not a phantom change.
Templates read them as `{{ tags.phase }}` / `{{ tags.kind }}`. Handlers
receive the map as `ctx.tags` and nothing else: `HandlerContext` has no
`phase` or `kind` field (hegemony-step-plugins#20), so a handler reads
`ctx.tags.get("phase", "")`. The worker stamps `run_events.phase` /
`run_artifacts.phase` from the same tag.

An edge may also carry an optional `waypoints` list (up to 20 `{x, y}`
points in absolute canvas coordinates) that pins where the editor draws it:

```yaml
edges:
  - source: "backup_config:success"
    target: end
    waypoints:
      - x: 840
        y: 420
      - x: 150
        y: 420
```

Waypoints are purely visual — routing behavior never depends on them. In the
editor, drag anywhere on a selected edge to drop a routing point (snapped to
the canvas grid), drag a handle to move it, double-click a handle to remove
it, or use the edge's reset button to return to automatic routing. Edges
without waypoints route automatically, and manual routes render identically
in the editor, the run view, and version previews. Absent and `null` both
mean automatic routing; unset waypoints are omitted from exports. Dragging
both ends of an edge together (a group or loop with its contents, or a
multi-node selection) shifts its waypoints by the same amount; dragging one
end alone leaves them where they are.

Any edge may also carry an optional `label` (line breaks kept; the editor
lets users type up to 500 characters) and a `label_offset`, an `{x, y}`
offset from the edge's path midpoint where the user moved the label:

```yaml
edges:
  - source: env
    source_outcome: else
    target: skipped
    label: |-
      No match:
      nothing to do
    label_offset: { x: -70, y: 10 }
```

Both are purely visual. In the editor, select an edge and use its label
button (or double-click a label) to add or edit it: Enter saves, Shift+Enter
starts a new line, Escape cancels. Drag a label to move it; the offset keeps
it beside the edge when nodes move, and the edge's reset button puts it back
in the middle. Branch and decision edges show their case or option name by
default (`Else` and `Expired` for those outcomes) when no label is stored.
The default is worked out when the edge is drawn and is never saved, so it
always shows the current name and saving a flow adds no labels nobody wrote.
Typing the default text back stores nothing; a label cleared on purpose is
stored as `""` so the default stays hidden. Renaming a case or option drops a
stored label equal to the old name (older flows stored it) and keeps one
typed by hand. Labels render the same way in the editor, the run
view, and version previews; unset labels and offsets are omitted from exports.

A node may also move its ports, its input and its outputs, to any of the 32
compass points on its outline (`N`, `NbE`, `NNE`, `NEbN`, `NE`, `NEbE`, …
`NbW`, the `PortAnchor` enum). `port_anchors` maps each moved port to its
point: `in` for the input, `termination` for a monitor's termination input,
and the outcome name for an output (`success`, `failure`, `case:<id>`, …):

```yaml
nodes:
  - id: deploy
    type: step
    handler: cli.run
    port_anchors:
      failure: S   # the failure port in the middle of the bottom side
      in: NW       # the input at the top-left corner
```

`NE`, `SE`, `SW` and `NW` are the node's corners, where edges leave the port
diagonally; the seven points between two corners are spread evenly along
that side, and edges leave them straight out of it. The points follow the
node's real outline: rounded corners and the round ends of start, end and
loop-end pills bend them onto the curve, and on the fork and join diamonds
`N`, `E`, `S` and `W` are the tips and the four corner points sit in the
middle of their edges. Every edge on a moved port attaches there, and a port
that is not listed stays in its usual place. A loop's `iterate` port stays
inside the loop frame: a point stored for it is ignored, as is a name the
node has no port for. In the editor, select a node and drag the grip next to
a port to snap the port to the nearest free point; drop it back on its usual
place, or double-click the grip, to put it back. Moved ports are purely
visual, absent and `null` mean every port in its usual place, and unset
`port_anchors` are omitted from exports.

The graph may also carry `annotations`: canvas notes with Markdown `text`, a
`color`, a position and size, and an optional `scope_id` naming the group or
loop they sit in.

```yaml
graph:
  annotations:
    - id: note
      kind: text
      text: Runs **only** in the maintenance window.
      color: yellow
      position_x: 400
      position_y: 100
      width: 240
      height: 120
```

Notes are purely visual too. They are versioned and exported with the graph,
but `create_run_from_request` sends the engine the graph without them, so
they never reach the workflow input or the Temporal history. A flow without
notes exports no `annotations` key.

---

## Schedule Automation

### Overview

Hegemony supports automated workflow execution through the Schedules feature. Schedules enable users to trigger flow runs at specific times or on recurring intervals, providing a powerful automation layer for routine infrastructure tasks.

### Schedule Types

#### One-Time Schedules

- Execute a flow once at a specified date and time
- Status automatically transitions to `COMPLETED` after execution
- Use cases: maintenance windows, one-off upgrades, planned changes

#### Recurring Schedules

- Execute a flow repeatedly based on a cadence
- Two cadence options:
  - **Interval**: Run every N seconds (e.g., every 3600 seconds = hourly)
  - **Cron**: Run based on cron expression (e.g., `0 2 * * *` = daily at 2 AM)
- Remain `ACTIVE` until explicitly disabled
- Use cases: daily health checks, weekly backups, continuous monitoring

### Schedule States

```mermaid
stateDiagram-v2
    [*] --> ACTIVE: Create (enabled=true)
    [*] --> DISABLED: Create (enabled=false)

    ACTIVE --> DISABLED: User pauses
    DISABLED --> ACTIVE: User resumes
    ACTIVE --> DISABLED: Trigger finds the flow deleted

    ACTIVE --> COMPLETED: One-time schedule executes
    COMPLETED --> [*]

    note right of ACTIVE
        Due schedules are picked up
        by dedicated scheduler service
    end note

    note right of COMPLETED
        One-time schedules only.
        Cannot be re-enabled.
    end note
```

### Scheduler Architecture

```mermaid
sequenceDiagram
    participant Scheduler as Scheduler<br/>(dedicated service)
    participant API as API<br/>(internal endpoints)
    participant DB as Database
    participant Temporal as Temporal

    loop Every poll_interval (default: 15s)
        Scheduler->>API: GET /internal/schedules/due
        API->>DB: Query active schedules<br/>where next_run_at <= now
        DB-->>API: List of due schedule objects
        API-->>Scheduler: schedules[{schedule_id, schedule_name, flow_name}]

        loop For each due schedule
            Scheduler->>API: POST /internal/schedules/{id}/trigger
            API->>DB: Get schedule details
            API->>DB: Create Run
            API->>Temporal: Start workflow
            API->>DB: Update schedule.last_run_at<br/>Update schedule.next_run_at<br/>(or set status=COMPLETED)
            API-->>Scheduler: 200 OK
        end
    end
```

### Key Components

1. **Scheduler Service** (`apps/scheduler/run.py` + `apps/scheduler/scheduler.py`)
    - Dedicated service running independently from the Temporal worker
    - Polls for due schedules every `HEGEMONY_SCHEDULE_POLL_INTERVAL_SECONDS` (default: 15)
    - Triggers schedules via internal API endpoints
    - Continues on errors to ensure fault tolerance
    - Deployed as separate container in docker-compose (dedicated scheduler image)

2. **Schedule Service** (`apps/api/services/schedules.py`)
   - `compute_next_run_at()`: Calculates next execution time based on type/cadence
   - `trigger_schedule_run()`: Creates a new run from schedule parameters
   - Handles timezone conversions for cron expressions

3. **Schedule API** (`apps/api/routers/schedules.py`)
   - Public CRUD endpoints: `/schedules`
   - Trigger endpoint: `/schedules/{id}/run` (manual trigger)
   - Validates schedule parameters (e.g., one-time must be in future)

4. **Internal API** (`apps/api/routers/internal.py`)
   - `/internal/schedules/due`: Lists schedules ready to execute
   - `/internal/schedules/{id}/trigger`: Triggers schedule (called by the scheduler service)
   - Prevents duplicate triggers with status checks

### Schedule Parameters

Schedules support full flow parameterization:

- **Flow + Version**: Pin to specific flow version or use latest committed
- **Inputs**: Flow input parameters (e.g., `target_version: "17.9.4"`)
- **Targets**: Device role mappings for multi-device flows
- **Timezone**: Affects cron expression evaluation (e.g., `America/New_York`)

### UI Integration

The Schedules tab of the Triggers page (`/triggers/schedules`; `/schedules`
redirects there) provides:

- **Tabs**: Upcoming schedules (active only), all schedules, and deleted ones
- **Create form** (`/schedules/new`): Flow selection, schedule type, cadence, timezone, params
- **Actions**: Run now, pause/resume, delete
- **Status badges**: Visual indicators for active/disabled/completed

---

## Git Repository Integration

Git Integration connects flows to external Git repositories, enabling version
control, code review, and CI-driven workflows for flow definitions and
attachments.

### Architecture

All Git operations run **inside the API process** — workers never interact with
Git directly. This keeps the trust boundary tight and avoids distributing
credentials to the execution layer.

```text
UI ──► API ──► local git CLI ──► Remote Git (HTTPS / SSH)
         │
         └──► PostgreSQL (git_repositories, git_sync_history,
              flow git linkage columns)
```

### Key Components

| Component | Location | Responsibility |
|-----------|----------|----------------|
| Git Repositories CRUD | `apps/api/routers/git_repositories.py` | Registry of remote repos, test connection |
| Git Operations | `apps/api/services/git_ops.py` | Clone, fetch, commit, push via subprocess; semaphore(4) concurrency limit |
| Exploded Format | `apps/api/services/sync/serialization/layouts/exploded.py` | Read/write flows as directory tree (`flow.yaml` + `attachments/`). Symlink & traversal guards |
| Pull Sync | `apps/api/services/sync/flow_git/pull.py` | Pull flow from Git into DB draft; dirty-draft conflict detection |
| Push Sync | `apps/api/services/sync/flow_git/push.py` | Push committed flow to Git; stale-remote detection with fast-forward |
| Async Dispatcher | `apps/api/services/sync/flow_git/queue.py` | Background loop that processes queued push jobs from `git_sync_history` |
| URL Validation | `apps/api/services/git_ops.py` | SSRF prevention — rejects private/loopback addresses |

### Sync Modes

Flows are linked to a Git path via `sync_mode`:

- **`synced`** — bidirectional: auto-push on commit, pull available.
- **`readonly`** — pull-only: flow is read from Git, local edits blocked.
- **`detached`** — linkage preserved but no sync occurs.

### Data Model

- `git_repositories` — registered remotes (name, URL, branch, credential ref).
- `flow_definitions` git columns — `git_repo_id`, `git_path`, `git_branch`,
  `sync_mode`, `last_synced_sha`, `last_synced_at`.
- `flow_attachments` git columns — `git_repo_id`, `git_file_path`,
  `last_synced_sha`, `last_synced_at`.
- `git_sync_history` — audit log of every sync operation (also serves as the
  async push queue).

#### Configuration Exchange migration notes

Configuration Exchange and flow Git sync are opt-in features of the existing
application database. Their tables and columns are part of the 1.0.0 baseline
migration (`001_baseline_1_0_0`), which operators apply with
`python -m apps.api.migrate` (the compose `migrate` service) before enabling
scheduled sync or API-driven push jobs; migrations are never run implicitly at
process startup.

The baseline holds this Git linkage and operation tracking state:

- `flow_definitions`: `git_repo_id`, `git_path`, `git_branch`, `sync_mode`,
    `auto_commit`, `last_synced_sha`, `last_synced_at`.
- `flow_attachments`: `git_repo_id`, `git_file_path`, `last_synced_sha`,
    `last_synced_at`.
- `git_repositories`: connection/health fields used by sync checks, including
    `sync_stale_seconds` and `last_connected_at`.
- `git_sync_history`: durable operation history and queued async push work.
- `config_exchange_locks` plus the platform-sync profile and run tables:
    layout ownership, leases, and export history. Platform sync only exports:
    there is no Git-to-platform apply, and the schema keeps no state for one.

Flows that have no Git linkage stay detached; there is no automatic remote
bootstrap. After migration, create or update Git repositories and platform-sync profiles
through the admin API/UI, then trigger a manual export before enabling
scheduled operation.

Relevant toggles are standard `HEGEMONY_*` environment variables. Keep
`HEGEMONY_MAINTENANCE_ENABLED` and the platform-sync maintenance interval settings
aligned with operational intent: scheduled platform exports are driven by the
maintenance subsystem, while manual Configuration Exchange API calls work as soon
as the database migration and Git repository configuration are present.

### Async Push Flow

```text
1. User commits flow (sync_mode=synced)
2. API enqueues git_sync_history row (status=queued, operation=push)
3. Dispatcher loop claims row → runs git push
4. Row updated to its outcome (succeeded, failed, conflict or skipped);
   a retryable failure goes back to queued with a later next_retry_at
```

---

## API Endpoints

### REST API Overview

```mermaid
graph LR
    subgraph Flows["/flows"]
        F1[POST / - Create Flow]
        F2[GET / - List Flows]
        F3[GET /:id - Get Flow]
    end

    subgraph Runs["/runs"]
        R0[POST / - Start Run]
        R1[GET / - List Runs]
        R2[GET /:id - Get Run]
        R3[GET /:id/events - Get Events]
    end

    subgraph Bff["/bff"]
        B1["GET /runs/:id/events/stream - SSE Stream (ticket from POST /auth/bff/ticket)"]
    end

    subgraph Devices["/devices"]
        D1[POST / - Create Device]
        D2[GET / - List Devices]
        D3[GET /:id - Get Device]
        D4[PUT /:id - Update Device]
        D5[DELETE /:id - Delete Device]
    end

    subgraph Sites["/sites"]
        S1[POST / - Create Site]
        S2[GET / - List Sites]
        S3[GET /:id - Get Site]
        S4[GET /tree - Get Site Tree]
    end

    subgraph Notifications["/notifications"]
        N1[POST /destinations - Create Destination]
        N2[GET /destinations - List Destinations]
        N3[GET /destinations/:id - Get Destination]
        N4[PATCH /destinations/:id - Update Destination]
        N5[DELETE /destinations/:id - Delete Destination]
        N6[POST /destinations/test-config - Test Destination ad-hoc]
        N7[POST /destinations/:id/test - Test Existing Destination]
    end

    subgraph NotificationSubs["/flows/:id/notifications"]
        NS1[POST /subscriptions - Create Subscription]
        NS2[GET /subscriptions - List Subscriptions]
        NS3[PATCH /subscriptions/:sub_id - Update Subscription]
        NS4[DELETE /subscriptions/:sub_id - Delete Subscription]
    end

    subgraph Schedules["/schedules"]
        SC1[POST / - Create Schedule]
        SC2[GET / - List Schedules]
        SC3[GET /:id - Get Schedule]
        SC4[PATCH /:id - Update Schedule]
        SC5[DELETE /:id - Delete Schedule]
        SC6[POST /:id/run - Trigger Schedule]
    end

    subgraph ConfigExchange["/config-exchange"]
        CX1[GET /schema - Get YAML Schema Template]
        CX2[POST /operations - Dispatch Export/Import/Plan/Apply]
        CX3[GET /projection - List Operation Projection]
        CX4[GET /operations/:correlation_id - Get Operation]
        CX5[POST /operations/:correlation_id/cancel - Cancel Operation]
    end

    subgraph FlowAttachments["/flows/:id/attachments"]
        FA1[GET / - List Attachments]
        FA2[POST / - Upload File]
        FA3[POST /bulk - Bulk Upload]
        FA4[GET /:att_id - Get Attachment Metadata]
        FA5[GET /:att_id/download - Download File]
        FA6[DELETE /:att_id - Delete File]
        FA7[DELETE /folder - Delete Folder]
        FA8[GET /archive - Download as ZIP]
    end

    subgraph RunAttachments["/internal/runs/:id/attachments"]
        RA1["GET / - Worker fetches the run's attachment set"]
    end
```

### SSE Event Format

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Database

    Client->>API: POST /auth/bff/ticket (Bearer token)
    API-->>Client: Short-lived ticket
    Client->>API: GET /bff/runs/{id}/events/stream?ticket=...
    API-->>Client: event: connected

    loop Every poll_interval (default 1s)
        API->>Database: Query events with seq > last seq
        Database-->>API: New events
        API-->>Client: event: run_event<br/>data: {"id": "...", "kind": "stage_change", "seq": 42, ...}
        API-->>Client: event: heartbeat
    end

    API-->>Client: event: complete (run reached a terminal status)
```

---

## Deployment Architecture

### Docker Compose Stack

```mermaid
flowchart TB
    subgraph External["External Access"]
        Browser[Web Browser]
    end

    subgraph Containers["Docker Compose Services"]
        subgraph Frontend
            UI[hegemony-ui<br/>:5173]
        end

        subgraph Backend
            API[hegemony-api<br/>:8000]
            Worker[hegemony-worker]
            Scheduler[hegemony-scheduler]
        end

        subgraph Temporal["Temporal Stack"]
            TS[temporal<br/>:7233]
            TUI[temporal-ui<br/>opt-in profile]
        end

        subgraph Databases
            PGA[(postgres-app<br/>:5432)]
            PGT[(postgres-temporal<br/>:5433)]
            Migrate[migrate<br/>one-shot, tools profile]
        end

        subgraph Sandbox["Flow-Container Sandbox"]
            DIND[dind<br/>privileged docker:dind]
            DINIT[dind-init<br/>one-shot]
            NFLOG[egress-nflog]
        end
    end

    Browser -->|:5173| UI
    UI -->|:8000| API
    API --> TS
    API --> PGA
    TS --> PGT
    Worker --> TS
    Worker -->|HTTP /internal/*| API
    Worker -->|Docker API :2375| DIND
    API -->|image prune :2375| DIND
    DINIT --> DIND
    NFLOG -.->|shares network namespace| DIND
    Scheduler --> API
    TUI --> TS
    Migrate -->|schema| PGA
```

### Service Dependencies

```mermaid
flowchart BT
    PGA[postgres-app]
    PGT[postgres-temporal]
    T[temporal]
    TUI[temporal-ui<br/>opt-in profile]
    API[api]
    W[worker]
    S[scheduler]
    UI[ui]
    D[dind]
    DI[dind-init]
    NF[egress-nflog]
    M[migrate<br/>tools profile]

    T --> PGT
    TUI --> T
    API --> PGA
    API --> T
    W --> PGA
    W --> T
    W --> API
    W --> D
    W --> DI
    DI --> D
    NF --> D
    S --> API
    UI --> API
    M --> PGA
```

### Container Configuration

| Service | Image | Ports | Health Check |
|---------|-------|-------|--------------|
| postgres-app | postgres:15-alpine | 5432 | pg_isready |
| postgres-temporal | postgres:15-alpine | 5433 | pg_isready |
| temporal-schema | temporalio/admin-tools:1.32.2 | - | one-shot: creates and updates the schema |
| temporal | temporalio/server:1.32.2 | 7233 | default namespace answers on the HTTP API |
| temporal-namespace | temporalio/admin-tools:1.32.2 | - | one-shot: creates the namespace |
| temporal-ui | temporalio/ui:2.59.0 | none (opt-in, 127.0.0.1 when opened) | - |
| api | Dockerfile.api | 8000 | /ready |
| worker | Dockerfile.worker | - | - |
| scheduler | Dockerfile.scheduler | - | pgrep apps.scheduler.run |
| ui | Dockerfile.ui (dev), Dockerfile.ui.prod (prod) | 5173 (dev), 80 (prod) | HTTP GET / |
| migrate | Dockerfile.api (`python -m apps.api.migrate`) | - (one-shot, `tools` profile) | - |
| dind | docker:29-dind (privileged) | none (2375 on the stack network only) | docker info |
| dind-init | docker:29-cli | - (one-shot) | - |
| egress-nflog | Dockerfile.egress-nflog | - (shares dind's network namespace) | - |

### Optional Overlays

`dc.sh` adds these files on top of the base file and the sandbox, as named in
`SERVICES` (default `auth,s3,otel,openbao-internal` in dev and `auth,s3,otel`
in prod; `SERVICES=core` adds none):

| Overlay | File | Services | Adds |
|---------|------|----------|------|
| `auth` | `docker-compose.auth.yml` | postgres-keycloak, keycloak, keycloak-init | Keycloak OIDC login |
| `s3` | `docker-compose.s3.yml` | objectstore, objectstore-ui (opt-in profile) | S3-compatible object storage (Versity S3 Gateway) |
| `otel` | `docker-compose.otel.yml` | otel-collector | OpenTelemetry Collector for api, worker and scheduler |
| `https` | `docker-compose.https.yml` | https-proxy | Caddy TLS proxy in front of the UI and Keycloak |
| `openbao-internal` | `docker-compose.openbao-internal.yml` | openbao-prep, openbao-certs, openbao, openbao-init, openbao-ui and openbao-token (opt-in profiles) | Bundled OpenBao secret backend |
| `registry` | `docker-compose.registry.yml` | registry | The platform's own container registry (zot), stored in S3 |
| `prod-local` | `docker-compose.prod-local.yml` | - | Builds the prod images locally instead of pulling them |

---

## Security Considerations

The [Threat Model and Risk Assessment](threat-model.md) covers the whole
platform: its assets and actors, the trust boundaries between its components,
the threats at each boundary, the controls that handle them and the risk that
is left. The sections below describe individual controls.

### Orchestration surface

Temporal is internal. Its gRPC frontend is reachable only inside the Docker
network in production (loopback in dev), and the Temporal Web UI is not started
by a normal deployment: it authenticates nobody and is scoped to no
organization, so a platform admin opens it deliberately from the host and closes
it again. Nothing in the browser reaches Temporal directly — the UI reads
workflow state through the API. See
[Temporal Admin Access](../operations/temporal-admin-access.md).

### Secret Reference Management

Hegemony stores **secret references** (not secret values) in the database. Workers resolve references at runtime using `{{ }}` Jinja template syntax: `secret()` reads a dynamic backend (for example OpenBao or Vault). The `env()` and `file()` helpers read the process's own environment and secrets directory, so only platform configuration (secret backend and inventory provider settings) may use them; organization templates are refused at save time and at run time.

```mermaid
flowchart LR
    subgraph Storage["Credential Storage"]
        ENV[Environment Variables]
        FILE[Docker Secret Files]
        REF[Secret References in DB]
    end

    subgraph Transport["In Transit"]
        TLS[TLS Encryption]
    end

    subgraph Usage["Runtime Usage"]
        Worker[Worker Process]
        SSH[SSH Connection]
    end

    REF -->|"{{ secret() }}"| Worker
    ENV -->|"Backend bootstrap only: {{ env() }}"| Worker
    FILE -->|"Backend bootstrap only: {{ file() }}"| Worker
    Worker -->|SSH auth| SSH
    TLS -.->|Protects| SSH
```

### Secret Reference Pattern

| Field | Description | Example |
|-------|-------------|---------|
| access_config.ssh.username_ref | Secret reference for SSH username | `{{ secret('vault://orgs/default/secrets/ssh/username') }}` |
| access_config.ssh.password_ref | Secret reference for SSH password | `{{ secret('vault://orgs/default/secrets/ssh/password') }}` |
| access_config.ssh.private_key_ref | Secret reference for SSH private key (shell steps only; network-CLI transports use the password) | `{{ secret('vault://orgs/default/secrets/ssh/private_key') }}` |
| access_config.enable.password_ref | Secret reference for enable password | `{{ secret('vault://orgs/default/secrets/ssh/enable_password') }}` |

### Authentication Flow

```mermaid
sequenceDiagram
    participant U as User
    participant UI as Frontend
    participant API as API
    participant Auth as Auth Provider

    U->>UI: Access application
    UI->>Auth: Redirect to login
    Auth->>U: Authentication challenge
    U->>Auth: Credentials
    Auth->>UI: JWT Token
    UI->>API: Request + Bearer Token
    API->>API: Validate token
    API-->>UI: Protected resource
```

---

## Technology Stack Summary

```mermaid
pie title Technology Distribution
    "Python (Backend)" : 45
    "TypeScript (Frontend)" : 25
    "PostgreSQL (Data)" : 15
    "Temporal (Orchestration)" : 10
    "Docker (Infrastructure)" : 5
```

| Layer | Technology | Purpose |
| ----- | ---------- | ------- |
| Frontend | React + TypeScript + Vite | User interface |
| API | FastAPI + SQLAlchemy | REST API & control plane |
| Workflows | Temporal.io | Workflow orchestration |
| Worker | Python + Netmiko | Handler execution |
| Database | PostgreSQL 15 | Persistent storage |
| Deployment | Docker Compose | Container orchestration |

---

## Appendix

### Quick Reference URLs

| Service | URL | Description |
| ------- | --- | ----------- |
| Hegemony UI | `http://localhost:5173` | Main application |
| Hegemony API | `http://localhost:8000` | REST API |
| API Docs | `http://localhost:8000/docs` | OpenAPI/Swagger |

### Environment Variables

| Variable | Default | Description |
| -------- | ------- | ----------- |
| HEGEMONY_DATABASE_URL | `postgresql+asyncpg://...` | App database connection |
| HEGEMONY_TEMPORAL_HOST | - (required; the compose env examples set `temporal:7233`) | Temporal server address |
| HEGEMONY_TEMPORAL_NAMESPACE | `default` | Temporal namespace |
| HEGEMONY_SCHEDULE_POLL_INTERVAL_SECONDS | `15` | Scheduler poll interval in seconds (Scheduler Service: `apps/scheduler/run.py`, `apps/scheduler/scheduler.py`) |
| HEGEMONY_DOCKER_BIN | `docker` | Path to Docker CLI binary |
| HEGEMONY_CONTAINER_DOCKER_HOST | `tcp://dind:2375` (set by `docker-compose.dind.yml`) | Sandbox daemon for flow containers; the worker refuses an empty value |
| HEGEMONY_SANDBOX_TOKEN | - | REQUIRED sandbox attestation token; `dind-init` stamps it, the worker and the image-prune job check it |
