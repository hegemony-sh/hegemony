<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Hegemony

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![CI](https://github.com/hegemony-sh/hegemony/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/hegemony-sh/hegemony/actions/workflows/ci.yml)
[![REUSE status](https://api.reuse.software/badge/github.com/hegemony-sh/hegemony)](https://api.reuse.software/info/github.com/hegemony-sh/hegemony)
[![Latest release](https://img.shields.io/github/v/release/hegemony-sh/hegemony?label=Release)](https://github.com/hegemony-sh/hegemony/releases)
[![FOSSA license scan](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony.svg?type=shield&issueType=license)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony?ref=badge_shield&issueType=license)
[![FOSSA security scan](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony.svg?type=shield&issueType=security)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony?ref=badge_shield&issueType=security)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/hegemony-sh/hegemony/badge)](https://scorecard.dev/viewer/?uri=github.com/hegemony-sh/hegemony)

Hegemony is a self-hosted, [Temporal](https://temporal.io/)-based orchestration
platform for long-running network and infrastructure changes. You describe a
change as a graph of pluggable steps; Hegemony runs it on Temporal, so it
survives restarts, retries, and multi-day waits (maintenance windows,
approvals, device reloads), and it keeps the evidence of what actually ran on
each device.

It is for network and infrastructure teams who run risky changes under
approval and need a record they can audit afterwards. It is not the right tool
if you only need to run playbooks or scheduled jobs (use Ansible, AWX, or
Rundeck; Hegemony can run a playbook as one step of a longer flow), or if you
would rather write durable workflows in code (use Temporal directly).

![The Runs screen with run history](docs/assets/screenshots/runs.png)

## Status

- **Maturity.** Lab-proven, not yet proven in production. Pilot it in a lab first, and read the [Production Hardening Guide](docs/deployment/production-hardening.md), which covers every development default that must change, before you expose an instance.
- **Supported platforms.** No device software upgrade steps ship yet. Shell steps run over SSH, or over WinRM with NTLM login for Windows servers (no Kerberos yet). See [Device Access](TODO.md#device-access).
- **Single instance.** Running more than one API instance has caveats: the webhook rate limiter keeps its counters in memory per instance ([Webhooks](TODO.md#webhooks)), and the BFF session tickets that authenticate the UI's live event streams are in-process unless you switch to the Valkey store ([Multi-replica deployments](docs/deployment/production-hardening.md#multi-replica-deployments)).
- **Versions and support.** Releases and their notes are on the [Releases page](https://github.com/hegemony-sh/hegemony/releases); read them before you upgrade, and follow [Upgrading Hegemony](docs/operations/upgrading.md). [hegemony.sh/docs/releases](https://hegemony.sh/docs/releases) names the current stable release and its matching demo, and [hegemony.sh/docs/compatibility](https://hegemony.sh/docs/compatibility) the plugin releases it was tested with. Prereleases (`-rc.N`) are for testing only. The security-fix and long-term-support policy is in [SECURITY.md](SECURITY.md#supported-versions).
- **What is missing.** [TODO.md](TODO.md) is the backlog of unbuilt features and known limits.
- **How it is built.** Hegemony is developed with AI agents under deterministic gates (linting, strict typing, tests, RBAC and audit coverage, committed OpenAPI sync, secret scanning, human review) described in [AI-Assisted Development](docs/development/ai-assisted-development.md).

## Try it

The demo runs Hegemony on your machine next to a small lab of simulated
routers and servers, and walks through five short stories. It lives in its own
repository, [hegemony-demo](https://github.com/hegemony-sh/hegemony-demo),
which has the requirements, the users and the walkthrough:

```bash
curl -fsSL https://hegemony.sh/install.sh | sh
```

It needs an x86-64 host: Linux, an Intel Mac with Docker Desktop, or Windows
through WSL 2 with Docker Desktop's WSL integration. ARM64 hosts and Apple
Silicon Macs are not supported: the images are built for x86-64 only. It also
needs Docker Compose 2.24 or newer, 6 GiB of memory for Docker (8 GiB
recommended), 15 GiB of free disk (25 GiB recommended), and `git`, `curl` and
`bash`. To check a machine first, or to read the installer before running it,
see [the demo's install section](https://github.com/hegemony-sh/hegemony-demo#install):

```bash
curl -fsSL https://hegemony.sh/install.sh | sh -s -- --preflight
```

The demo is for one machine. For a self-hosted evaluation or production, start
from [Choose your path](https://hegemony.sh/docs/getting-started).

<!-- claims-ignore: up:local A task of the hegemony-demo repository, not of this one. -->
To run the demo on your own build of this repository, use `task up:local` in
the demo directory; [docs/demo.md](docs/demo.md#try-a-platform-change-in-the-demo)
says how. See [docs/instance-bootstrap.md](docs/instance-bootstrap.md) for the
reusable bootstrap contract behind the demo data.

## Architecture at a Glance

```mermaid
flowchart LR
    UI[React UI] -->|REST + SSE| API[FastAPI<br/>Control Plane]
    API -->|gRPC| Temporal[Temporal<br/>Workflow Engine]
    Temporal -->|Task Queue| Worker[Python Worker<br/>Handler Registry]
    Worker -->|SSH / Docker / HTTP| Targets[Devices, Containers,<br/>APIs, Repositories]
    API --> DB[(PostgreSQL)]
    Worker -->|Evidence & Artifacts| API
    Scheduler[Scheduler] -->|Due schedules| API
```

See [docs/architecture/overview.md](docs/architecture/overview.md) for the
full architecture, data flow, and component documentation.

## Why Hegemony

- **Durable, long-running flows.** Flows run as Temporal workflows: resumable
  after crashes, safe to retry, and able to wait hours or days (maintenance
  windows, approvals, device reloads) without losing state. Build and version
  them in the React flow editor, with a draft/commit lifecycle, per-step
  configuration schemas, and diffing between versions.
- **Proof of execution.** Every step records artifacts and evidence — CLI
  output, check results, binary files — into a persistent run history
  streamed live over SSE, and a persistent audit log records who changed what.
- **Pluggable handlers.** Steps are handlers registered in a worker-side
  registry: run containers, execute SSH/CLI commands, assert on previous
  output, wait for reachability, send notifications — or
  write your own. Around them sit schedules, webhooks, connectivity monitors,
  email/webhook/[Shoutrrr](https://containrrr.dev/shoutrrr/) notifications,
  device inventory with pluggable providers, and YAML-based configuration
  exchange for bootstrapping and migrating environments.
- **Access control and approvals.** Keycloak/OIDC authentication, role-based
  access control with per-route permissions, personal access tokens, and
  approval gates.
- **Secret references, not values.** Flows carry references; resolution
  happens at execution time against OpenBao (bundled or external),
  HashiCorp Vault KV v2, CyberArk Conjur, Infisical or Doppler, or against
  1Password or Bitwarden (optional plugins).

![The Devices screen with the device inventory](docs/assets/screenshots/devices.png)

Both screenshots are generated from mocked data, not from a live system.

## Documentation

**[docs/index.md](docs/index.md) is the full table of contents.** The fastest
ways in:

| If you want to | Read |
|---|---|
| Choose between the demo, an evaluation and production | [Choose your path](https://hegemony.sh/docs/getting-started) |
| Try it on one machine | [Demo Environment](docs/demo.md) |
| Check which plugin releases a release was tested with | [Compatibility](https://hegemony.sh/docs/compatibility) |
| Run flows and read results | [Using Hegemony](docs/index.md#using-hegemony) |
| Understand how it is built | [Architecture Overview](docs/architecture/overview.md) |
| Look up a setting, permission, or step handler | [Reference](docs/index.md#reference) |
| Evaluate it against your own lab devices | [Self-Hosted Evaluation](docs/deployment/evaluation.md) |
| Deploy it for real | [Production Hardening](docs/deployment/production-hardening.md) |
| Back it up, restore it or remove it | [Backup and Restore](docs/operations/backup-and-restore.md), [Removing Hegemony](docs/operations/removal.md) |
| Contribute code | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Look up a term | [Glossary](docs/glossary.md) |

Running instances also carry these guides in-app: the **Help** button at the
bottom of the sidebar (in the top bar on a small window) opens the page for
whatever screen you are on.

## Contributing

Contributions are welcome. Please read the project guidelines before opening an issue or pull request:

- [Contributing Guide](CONTRIBUTING.md) - local setup, workflow, quality gates, and Definition of Done.
- [AI-Assisted Development](docs/development/ai-assisted-development.md) - how AI-drafted changes are held to the same gates as any other, with the table of checks every pull request must pass.
- [Code of Conduct](CODE_OF_CONDUCT.md) - expected community behavior and enforcement process.
- [Security Policy](SECURITY.md) - private vulnerability reporting process.
- [Governance](GOVERNANCE.md) and [Maintainers](MAINTAINERS.md) - how decisions are made and how anyone, from any organisation, becomes a reviewer or maintainer.
- [Developer Certificate of Origin](CONTRIBUTING.md#licensing-and-dco) - sign off every commit (`git commit -s`).
- Plugin SDKs on PyPI - [`hegemony-step-sdk`](https://pypi.org/project/hegemony-step-sdk/), [`hegemony-inventory-sdk`](https://pypi.org/project/hegemony-inventory-sdk/), [`hegemony-notification-sdk`](https://pypi.org/project/hegemony-notification-sdk/) and [`hegemony-secret-sdk`](https://pypi.org/project/hegemony-secret-sdk/): write a step handler, inventory provider, notification channel or secret backend against these.

Pull requests should target `main` unless a maintainer asks otherwise.

## License

Hegemony is licensed under the [GNU Affero General Public License v3.0 or later](LICENSE) (`AGPL-3.0-or-later`). See [LICENSING.md](LICENSING.md) for what that means for running, modifying and redistributing it.

Copyright (C) 2025-2026 Rexonix s.r.o. Written by Jakub Trávník.

[![FOSSA license report](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony.svg?type=large&issueType=license)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony?ref=badge_large&issueType=license)
