<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Third-party notices

Hegemony is licensed under `AGPL-3.0-or-later` (see
[LICENSING.md](LICENSING.md)). That licence covers **Hegemony's own code
only**. This file records the third-party software distributed alongside
it, and the notices that software's licenses require be passed on.

Two distribution shapes carry different obligations:

| What is distributed | Third-party content |
| --- | --- |
| This source repository | The shadcn/ui components listed below. Everything else is fetched by a package manager at build time and is not in this tree. |
| The container images published to `ghcr.io/hegemony-sh/hegemony/*` | Python wheels, the bundled JavaScript artifact, compiled Go binaries, and the base operating-system userland — all conveyed as bytes inside the image. |
| Images the first-party plugin repositories publish (`ghcr.io/hegemony-sh/ansible-runner`, `ghcr.io/hegemony-sh/opentofu-runner`, `ghcr.io/hegemony-sh/git-runner`) | Each carries its own notices and source offer; see [Plugin repositories](#plugin-repositories). |

The **exhaustive per-package list** is generated per image, because it depends
on that image's exact contents. Run:

```bash
task licenses:notices     # writes THIRD-PARTY-NOTICES-DEPENDENCIES.md
```

That appendix is deliberately not committed, because producing it needs an
installed environment: it is written on demand by the command above, by the
weekly heavy CI run, and by the publish workflow, which builds one per image from
exactly what that image installs.

*This* file travels inside the images, and that is what matters legally --
GPL-2.0 section 3(b) requires the written offer to accompany the object code, and
the offers are below. Every published image carries it at
`/usr/share/doc/hegemony/THIRD-PARTY-NOTICES.md`, beside the text of Hegemony's
own licence at `/usr/share/doc/hegemony/LICENSE` and every other licence text the
source files' SPDX headers name, in `/usr/share/doc/hegemony/LICENSES/`.

The appendix travels with it, at
`/usr/share/doc/hegemony/THIRD-PARTY-NOTICES-DEPENDENCIES.md`, in the four images
that install a dependency closure to attribute. It is an inventory, not an offer:
it names each package with its licence and reproduces the licence text the
package ships, and an npm package's NOTICE file too. That is the attribution
MIT, ISC and the BSD licences require, which is a different obligation from the
GPL's. The `egress-nflog` image carries no
appendix, because it installs neither a Python environment nor an npm closure and
would otherwise be shipped a list of packages it does not contain.

For a machine-readable inventory that does describe each published image,
see the CycloneDX bills of materials attached to each GitHub release
(`task sbom:generate` writes the same documents locally).

The sections below are the parts that are not derivable from a package manager,
and the offers that must accompany the binaries.

## Corresponding Source

Some components distributed inside the published images are licensed under the
GNU General Public License (GPL) or the GNU Lesser General Public License
(LGPL). Two things are provided for them, because the images are conveyed two
different ways.

### Where to get the source (network distribution)

The images are offered from `ghcr.io`, so GPL-3.0 section 6(d) applies: access
to the Corresponding Source must be offered through the same place, or with
clear directions next to the object code saying where to find it. Those
directions are here. Hegemony applies **no source patches** to any component
below. The worker image's `shoutrrr` and `docker/buildx` builds do raise some Go module
versions past what upstream ships; those are listed under "Compiled Go
binaries" below and in `deploy/compose/Dockerfile.worker`:

| Component | Corresponding Source |
| --- | --- |
| Debian packages (`gcc`, `git`, `procps`, `bash`, `coreutils`, and the rest of the `python:3.14-slim` and `debian:bookworm-slim` userland) | <https://sources.debian.org>, or `apt-get source <package>` on a matching Debian release |
| Alpine packages (`busybox`, `apk-tools`, `gettext-envsubst`, and the rest of the `nginx:alpine` userland) | <https://gitlab.alpinelinux.org/alpine/aports> |
| `ulogd2`, `ulogd2-json` | <https://sources.debian.org/src/ulogd2/>, upstream at <https://git.netfilter.org/ulogd2/> |
| `shoutrrr` | <https://github.com/nicholas-fedor/shoutrrr> |
| `docker/cli` | <https://github.com/docker/cli> |
| `docker/buildx` | <https://github.com/docker/buildx> |

The exact versions in any given image are read straight from the image with
`dpkg -l` or `apk list --installed`. Nothing else can answer it: these packages
are installed unpinned, so no committed file knows which versions a given build
resolved -- the bills of materials name them without versions for that reason, and
`THIRD-PARTY-NOTICES-DEPENDENCIES.md` is an inventory of the Python and
JavaScript closures produced by `task licenses:notices`, which ships inside the
images but has no section for OS packages. The build instructions are
the Dockerfiles in `deploy/compose/`, in this repository.

### Written offer

Additionally, and to cover GPL-2.0 section 3(b) — which the GPL-2.0 components
above are conveyed under, and which also applies if you receive an image
embedded in a physical product or an appliance — the complete corresponding
source code is available on request, for a period of three years from the date
you received the image, by writing to **<contact@hegemony.sh>** with the image
name and digest. The source will be supplied on a durable physical medium or by
download, at no charge beyond the cost of performing the distribution. This
offer is valid to any third party, which is the beneficiary GPL-2.0 section
3(b) requires; GPL-3.0 section 6 asks only for anyone who possesses the object
code, so the wider form satisfies both.

## Source code in this repository

### shadcn/ui

Copyright (c) 2023 shadcn — MIT License (see [`LICENSES/MIT.txt`](LICENSES/MIT.txt))

The interactive primitives in `apps/ui/src/components/ui/` and the `cn()` helper
in `apps/ui/src/lib/utils.ts` were scaffolded from
[shadcn/ui](https://ui.shadcn.com) and modified in place. shadcn/ui is not an
npm dependency: its components are copied into the consuming project by design,
so no package-manager license check can see them. Those files are marked
<!-- REUSE-IgnoreStart -->
`SPDX-License-Identifier: MIT AND AGPL-3.0-or-later`
<!-- REUSE-IgnoreEnd -->
— MIT for the upstream work, AGPL for the modifications.

Components written here from scratch (`error-banner`, `multi-select`,
`permission-denied`, `searchable-select`, `chip-input`,
`boolean-segmented-control`) are `AGPL-3.0-or-later` only.

## Content of the published images

### Operating-system userland

Every published image is built on an unmodified upstream base — `python:3.14-slim`
and `debian:bookworm-slim` (Debian), `nginx:alpine` (Alpine). Those bases carry
a large aggregate of licenses, including GPL-2.0-only (busybox, apk-tools),
GPL-2.0-or-later and GPL-3.0-or-later (coreutils, bash, gettext), and
LGPL-2.1-or-later, alongside MIT, BSD and Apache-2.0 packages.

These are separate programs collected on one filesystem — mere aggregation under
GPL-2.0 section 2 and GPL-3.0 section 5 — and no copyleft propagates to
Hegemony's own code. The notice and source-offer duties above still apply,
because Hegemony redistributes the bytes.

### Programs installed by Hegemony's own Dockerfiles

These are not inherited from a base image; Hegemony chose to add them. Each runs
as a separate process, invoked over a command line or a socket. None is linked
into or imported by Hegemony code.

| Program | License | Image | Used for |
| --- | --- | --- | --- |
| `git` | GPL-2.0-only | api | Cloned repositories, via subprocess |
| `gcc` | GPL-3.0-or-later | api, worker | Building Python wheels at image build time |
| `procps` (`pgrep`) | GPL-2.0-or-later | scheduler | Container healthcheck |
| `ulogd2`, `ulogd2-json` | GPL-2.0-only | egress-nflog | Reading NFLOG netlink records; the payload of that image |
| `openssh-client` | BSD-style (SSH-OpenSSH) | api | Git over SSH |
| `curl`, `libpq`, `iputils-ping` | curl / PostgreSQL / BSD-3-Clause | api, worker | Health probes, PostgreSQL client library, reachability probes |

### Compiled Go binaries

Built from source during the image build and shipped in the `worker` image:

- **shoutrrr** — MIT, Copyright (c) 2026 Nicholas Fedor —
  <https://github.com/nicholas-fedor/shoutrrr>. Notification dispatch.
  Built from the v0.17.0 module with `golang.org/x/net` raised to v0.60.0
  past a security advisory, which brings `golang.org/x/text` v0.42.0.
  shoutrrr's own code is unmodified.
- **docker/cli** — Apache-2.0 — <https://github.com/docker/cli>. Sandbox
  container control. Upstream ships a `NOTICE` file; it is reproduced at
  `/usr/share/doc/hegemony/third-party/docker-cli/NOTICE`.
- **docker/buildx** — Apache-2.0 —
  <https://github.com/docker/buildx>. The Docker CLI's build plugin, which
  the `container.build` step runs against the sandbox daemon's BuildKit.
  Installed as `/usr/libexec/docker/cli-plugins/docker-buildx`; built from
  the release tag with its vendored dependencies. Two of them are raised past
  security advisories before the build: `github.com/moby/go-archive` to
  v0.3.0 and `golang.org/x/net` to v0.60.0, with the module versions those
  require. buildx's own code is unmodified. Upstream ships no `NOTICE` file.

Each program's licence file, and the `NOTICE` file where upstream ships one, is
copied from the exact source the binary is built from into the `worker` image,
one directory per program under `/usr/share/doc/hegemony/third-party/`:
`shoutrrr/LICENSE.md`, `docker-cli/LICENSE`, `docker-cli/NOTICE` and
`docker-buildx/LICENSE`.

**uv** (Apache-2.0 OR MIT, <https://github.com/astral-sh/uv>) is copied in as a
static binary and used to install dependencies.

### Python dependencies

Installed into `/opt/venv` from `uv.lock`. Predominantly MIT, BSD and
Apache-2.0. The ones whose licenses carry obligations beyond attribution:

| Package | License | Notes |
| --- | --- | --- |
| `paramiko`, `scp` | LGPL-2.1-or-later | Reached through netmiko. Installed as ordinary, replaceable Python modules in a virtual environment, so the LGPL section 6 relinking right is preserved. |
| `asyncssh` | EPL-2.0 OR GPL-2.0-or-later | Dual-licensed; Hegemony elects the **GPL-2.0-or-later** arm. asyncssh is imported into the worker process rather than executed as a separate program, so its licence must be compatible with AGPL-3.0-or-later: GPL-2.0-or-later permits GPL-3.0, and AGPL-3.0 section 13 expressly allows combination with GPL-3.0 work. The EPL-2.0 arm alone would not be compatible. |
| `certifi` | MPL-2.0 | File-level copyleft; source available from the upstream project. |

### JavaScript dependencies

The `ui` image serves a bundled artifact built from the `apps/ui` dependency
tree — several hundred packages under MIT, ISC, BSD-2-Clause, BSD-3-Clause,
Apache-2.0, 0BSD and MPL-2.0. Bundling strips the original comment headers, so
attribution travels in the generated dependency list rather than in the bundle.
Those licences require the copyright notice and the licence text to accompany
every copy, which is why that list is built during the publish workflow and
copied into the image at
`/usr/share/doc/hegemony/THIRD-PARTY-NOTICES-DEPENDENCIES.md`: a list the bundle
is shipped without would discharge nothing. It reproduces each package's own
licence file, and its `NOTICE` file where it ships one. The few packages that
publish no licence file to npm are named in a section of their own, with the
licence they declare.

`dompurify` is MPL-2.0 (file-level copyleft); its source is available upstream.

## Services the deployment references but does not distribute

The `deploy/compose/` overlays name images that the operator's container runtime
pulls directly from their own registries. Hegemony does not redistribute these
bytes, and their licenses bind whoever runs them:

| Service | License |
| --- | --- |
| PostgreSQL | PostgreSQL License |
| Temporal (server, UI) | MIT |
| Keycloak | Apache-2.0 |
| Caddy, OpenTelemetry Collector, Docker | Apache-2.0 |
| OpenBao (the bundled secrets backend) | MPL-2.0 |
| OpenSSL, on Alpine (`alpine/openssl`, one-shot TLS setup) | Apache-2.0, on an OS aggregate |
| Versity S3 Gateway (the bundled object store) | Apache-2.0 |

OpenBao is MPL-2.0: file-level copyleft over its own files, which Hegemony
neither modifies nor conveys. It replaced HashiCorp Vault (BUSL-1.1) as the
bundled secrets backend (the `openbao-internal` overlay is a **dev** default
and opt-in for **prod**), and Versity S3 Gateway replaced MinIO (AGPL-3.0) as
the bundled object store, so the **dev** and **prod** defaults start no
third-party strong-copyleft or source-available service any more. The one
default service that runs a strong-copyleft program is Hegemony's own: every
stack starts the Docker-in-Docker sandbox's `egress-nflog` sidecar, whose
payload is ulogd2 (GPL-2.0-only). Hegemony builds and publishes that image, so
it is listed under
[Programs installed by Hegemony's own Dockerfiles](#programs-installed-by-hegemonys-own-dockerfiles)
and covered by the written offer above.

The demo stack's own services are the demo repository's; see
[its licensing notes](https://github.com/hegemony-sh/hegemony-demo/blob/main/LICENSING.md#third-party-services).

These licenses bind whoever runs the services, and no license Hegemony grants
can relieve them. If you redistribute a Hegemony deployment — as an appliance,
a customer deliverable, or an image bundle — you become a distributor of those
components and take on their terms directly. See
[`deploy/.images-allowed.txt`](deploy/.images-allowed.txt) for the full
assessment of each.

## Plugin repositories

The first-party plugin repositories (hegemony-step-plugins,
hegemony-inventory-plugins, hegemony-secret-plugins,
hegemony-notification-plugins, hegemony-audit-sink-plugins) are Hegemony's own code, not third-party
software; see [LICENSING.md](LICENSING.md#first-party-plugin-repositories). Their
wheels are installed into the images above, so their Python dependencies are
part of the dependency list those images carry.

One plugin file is **MIT** rather than AGPL: the Ansible callback plugin that
the `ansible.playbook` step stages into its container, where it runs inside
`ansible-playbook`. The staged file carries the MIT notice in full.

### Images the steps use

| Image | License | Relationship |
| --- | --- | --- |
| `ghcr.io/hegemony-sh/ansible-runner` | Third-party contents only; GPL-3.0-or-later (ansible-core, the network collections), GPL-2.0 (`git`, `sshpass`), LGPL-2.1-or-later (libssh, paramiko), permissive libraries, on a Debian userland | **Published** by hegemony-step-plugins and the default image of `ansible.playbook`. Hegemony conveys it, so it carries its own notices, inventories and written source offer at `/usr/share/doc/hegemony/`; the source of that file is [`images/ansible-runner/THIRD-PARTY-NOTICES.md`](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/ansible-runner/THIRD-PARTY-NOTICES.md) in that repository. |
| `ghcr.io/hegemony-sh/opentofu-runner` | Third-party contents only; MPL-2.0 (`tofu`, built from the OpenTofu release's source with vulnerable Go modules raised to fixed versions), GPL-2.0 (`git`, BusyBox), permissive libraries, on an Alpine userland | **Published** by hegemony-step-plugins and the default image of `tf.plan` and `tf.apply` (engine `opentofu`). Hegemony conveys it, so it carries its own notices, inventories and written source offer at `/usr/share/doc/hegemony/`; the source of that file is [`images/opentofu-runner/THIRD-PARTY-NOTICES.md`](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/opentofu-runner/THIRD-PARTY-NOTICES.md) in that repository. |
| `ghcr.io/hegemony-sh/git-runner` | Third-party contents only; GPL-2.0 (`git`, BusyBox), MPL-2.0 AND MIT (`ca-certificates`), permissive libraries, on an Alpine userland | **Published** by hegemony-step-plugins and the default image of `git.commit`. Hegemony conveys it, so it carries its own notices, inventories and written source offer at `/usr/share/doc/hegemony/`; the source of that file is [`images/git-runner/THIRD-PARTY-NOTICES.md`](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/git-runner/THIRD-PARTY-NOTICES.md) in that repository. |
| `ghcr.io/opentofu/opentofu` | MPL-2.0 | The default of `tf.plan` and `tf.apply` in plugin releases up to 0.6.0, pulled by the operator's runtime. Not conveyed by Hegemony. |
| `hashicorp/terraform` | BUSL-1.1 | Pulled only when a `tf.plan` step selects the `terraform` engine. Not conveyed by Hegemony; its licence binds the operator, and its additional use grant excludes offering it as part of a product that competes with HashiCorp's. |

Each plugin repository that builds images reviews them, and every image its
steps pull by default, with its own licence gate; `task licenses:plugins` runs
those gates at the pinned releases.

## Reporting an omission

If you believe a component is missing from this file, or that a notice is
incorrect, please open an issue or write to <contact@hegemony.sh>. Attribution
errors are treated as bugs.
