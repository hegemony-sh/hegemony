<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Licensing

Hegemony is licensed under the GNU Affero General Public License, version 3 or
any later version (`AGPL-3.0-or-later`). It is not offered under any other
licence: there is no separate commercial or proprietary licence.

Rexonix s.r.o. holds the copyright in Hegemony's first-party work, the work
done for Rexonix s.r.o., and Jakub Trávník is its author. A contributor who
does not write on behalf of Rexonix s.r.o. keeps the copyright in their
contribution; see [Contributions](#contributions).

Each first-party file that carries an SPDX header says so in REUSE form:
`SPDX-FileCopyrightText` names Rexonix s.r.o. and `SPDX-FileContributor` names
Jakub Trávník. Files that cannot carry a header are annotated in `REUSE.toml`,
which names the holder only. These are JSON configuration such as
`.releaserc.json` and `.github/renovate.json`, the lockfiles `uv.lock` and
`apps/ui/package-lock.json`, generated artifacts such as
`apps/api/openapi.json` and the SBOM files, screenshots and brand images,
`.gitkeep` markers and the pull request template.

This file is an operational guide for contributors and adopters. The full legal text is in [LICENSE](LICENSE).

## Code of Conduct

[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) adapts Contributor Covenant 2.1 by
Coraline Ada Ehmke and its contributors. That document retains **CC-BY-4.0**,
with upstream attribution and local changes recorded in the file. Its license
text is in [LICENSES/CC-BY-4.0.txt](LICENSES/CC-BY-4.0.txt). This documentation
exception does not change the licenses of the project's code or plugin wheels.

## What the licence asks of you

| Use case | What applies |
| --- | --- |
| Running Hegemony, unmodified, for your own organization | AGPL-3.0-or-later. Keep its licence and copyright notices intact. |
| Modifying Hegemony and letting users interact with it over a network | Section 13 of the AGPL: offer those users the corresponding source of your modified version. |
| Redistributing Hegemony, modified or not, for example in an appliance, an image bundle or a customer deliverable | Pass the AGPL on with it and provide the corresponding source (section 6). The third-party components it ships with carry their own terms; see [Third-party components](#third-party-components). |
| Contributing a patch or an integration upstream | AGPL-3.0-or-later, with a DCO sign-off on every commit; see [Contributions](#contributions). |

For licensing questions, contact [contact@hegemony.sh](mailto:contact@hegemony.sh).

## Contributions

Contributions are accepted under the project licence, `AGPL-3.0-or-later`: what
you contribute is licensed to everyone on the same terms as the rest of
Hegemony, and contributing it transfers no copyright to the project. There is no
Contributor License Agreement.

Instead, every commit carries a `Signed-off-by:` line, which certifies the
[Developer Certificate of Origin](https://developercertificate.org/) (DCO): that
you wrote the change, or otherwise have the right to submit it under the
project licence. The DCO GitHub App checks every pull request.
[CONTRIBUTING.md](CONTRIBUTING.md#licensing-and-dco) explains how to sign off.

## Dependency licenses

New runtime and development dependencies must use licenses compatible with this repository's licensing posture and pass the repository license checks:

- Python: `task py:licenses:check` — against `.licenses-allowed.txt`
- UI: `task ui:licenses:check`
- Container images and OS packages: `task licenses:images` — against
  `deploy/.images-allowed.txt` and `deploy/.os-packages-allowed.txt`
- The first-party plugin repositories: `task licenses:plugins` — see
  [First-party plugin repositories](#first-party-plugin-repositories)
- All of them: `task licenses:all`

If a dependency's license is not already covered by the relevant allowlist, discuss it in the issue or pull request before adding it.

The image and OS-package allowlists exist because `pip-licenses` and
`license-checker` read PyPI and npm metadata and have no view of a container
image or a Debian package. That blind spot is not hypothetical: the two
heaviest license obligations the deployment has carried — HashiCorp Vault
(BUSL-1.1) and MinIO (AGPL-3.0) — both arrived through a Compose overlay
without tripping any check. Each entry in those files records a license, a
tier, and a written statement of why it is acceptable.

The tier is what decides whether a dependency's licence must be compatible with
Hegemony's own. A GPL program that a Hegemony process *executes* is mere
aggregation and carries only notice and source-offer duties, whatever its
licence. A library *linked into* a Hegemony process forms one work with
Hegemony's own code, so its licence must be compatible with
`AGPL-3.0-or-later`. GPL-3.0, LGPL, AGPL-3.0 and MPL-2.0 are; GPL-2.0-only,
AGPL-1.0-only, EPL, CDDL and the source-available licences (BUSL, SSPL, Elastic)
are not. The check accepts a linked licence only when it is on its list of
licences known to be compatible, so a licence it does not know is a hard failure
until a reviewer adds it.

## First-party plugin repositories

The step handlers, inventory providers, secret backends and notification
transports ship from four sibling repositories that the platform pins in
`.github/plugin-pins.json`: hegemony-step-plugins, hegemony-inventory-plugins,
hegemony-secret-plugins and hegemony-notification-plugins. They are Hegemony's
own code, under the same terms as this repository: `AGPL-3.0-or-later`, with
contributions signed off under the DCO. Each has its own `LICENSING.md`.

One kind of file is the exception. Code that runs *inside* a third-party GPL
program forms one program with it, and is copied there on its own, away from
the rest of Hegemony. Such a file is **MIT** instead, in a module of its own, so
the copy carries its whole licence in its header and needs nothing else to
travel with it: today, only the Ansible callback plugin that the
`ansible.playbook` step stages into `ansible-playbook` (GPL-3.0-or-later). No
first-party code is under any other licence.

The platform's licence process covers the plugin repositories in three places:

<!-- claims-ignore: scripts/check_image_licenses.py The path is in each plugin repository (hegemony-step-plugins today), not in this one. -->

| What | Checked by | How |
| --- | --- | --- |
| Their Python dependencies | `task py:licenses:check` | The platform installs every pinned plugin, so the gate scans their dependencies with its own, against `.licenses-allowed.txt`. |
| Their own code's licences | `task licenses:plugins` | Code license texts must be `AGPL-3.0-or-later` or `MIT`. `CC-BY-4.0` is permitted only for the attributed `CODE_OF_CONDUCT.md`; the gate rejects its use in code headers, package metadata or broader REUSE annotations. A third-party file under the repository's top-level `tests/` may keep its upstream `Apache-2.0` licence, because no wheel ships `tests/`; the gate fails if that licence's text is unused or covers any file, package metadata or REUSE annotation outside `tests/`, other than a vendored file (below). |
| The container images their steps use | `task licenses:plugins`, running each repository's own gate | A plugin repository that builds images under `images/` carries `scripts/check_image_licenses.py` and allowlists in this repository's format. It reviews every image its steps build on, publish or pull by default, and every OS package, Python package and Ansible collection those images install. `task licenses:plugins` runs it against the pinned checkout, so a pin can only move to a release whose images pass. |

<!-- claims-ignore: scripts/gen_gnmi_descriptors.py The path is in hegemony-step-plugins, not in this one. -->

`task licenses:plugins` runs in the licence job of CI, which checks the siblings
out at their pins, and whenever `.github/plugin-pins.json` changes. A pinned
release that builds images without the gate fails it. An exception can only be
recorded in `scripts/check-plugin-licenses.py` against a single pinned ref, and
it fails as soon as the pin moves. One is recorded: hegemony-step-plugins v0.72.0's
`scripts/gen_gnmi_descriptors.py` holds, as a string it writes out, the
Apache-2.0 header of the module it generates. Later releases keep that template
between `REUSE-IgnoreStart` and `REUSE-IgnoreEnd`, which the gate skips as the
REUSE tool does.

**Vendored third-party files.** A plugin wheel may ship a third-party file under
its upstream licence when the file is needed as published, its licence is
`Apache-2.0` (one-way compatible with AGPL-3.0-or-later), and
`VENDORED_FILES` in `scripts/check-plugin-licenses.py` names it by path. The
package that ships it declares both licences (for example
`AGPL-3.0-or-later AND Apache-2.0`) and carries both texts. The gate fails for
any other file, any broader REUSE annotation and any other package, and for a
listed path that no longer exists. Listed today, in hegemony-step-plugins:

- `plugins/steps_gnmi/src/hegemony_steps_gnmi/proto/gnmi.proto` and
  `gnmi_ext.proto`: openconfig's gNMI (gRPC Network Management Interface)
  protocol definitions, © Google, kept exactly as published.
- `plugins/steps_gnmi/src/hegemony_steps_gnmi/_descriptors.py`: those
  definitions compiled into descriptors, the gnmi steps' only copy of the
  gNMI schema, under the same licence.

**Images a plugin repository publishes.** hegemony-step-plugins publishes
`ghcr.io/hegemony-sh/ansible-runner`, the default image of `ansible.playbook`,
`ghcr.io/hegemony-sh/opentofu-runner`, the default image of `tf.plan` and
`tf.apply` with OpenTofu, and `ghcr.io/hegemony-sh/git-runner`, the default
image of `git.commit`. They contain no Hegemony code, but Hegemony conveys
everything in them, so each carries its own `THIRD-PARTY-NOTICES.md`
([ansible-runner](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/ansible-runner/THIRD-PARTY-NOTICES.md),
[opentofu-runner](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/opentofu-runner/THIRD-PARTY-NOTICES.md),
[git-runner](https://github.com/hegemony-sh/hegemony-step-plugins/blob/main/images/git-runner/THIRD-PARTY-NOTICES.md))
at `/usr/share/doc/hegemony/`, with the same written source offer as this
repository's images. Their GPL programs (`git`, `sshpass`, `ansible-core` and
the network collections in ansible-runner; `git` and BusyBox in the other two)
run as separate programs, which is
the *executed* case from [Dependency licenses](#dependency-licenses).
OpenTofu (MPL-2.0) is compiled there from its release source with vulnerable
Go modules raised to fixed versions, until an OpenTofu release carries them;
the image carries that change as a diff, and its notice says where the rest
of the source is.

**Images a step pulls by default** are pulled by the operator's container
runtime into the flow sandbox, like the services in
[Third-party components](#third-party-components): Hegemony conveys none of
their bytes. One carries a restriction: `hashicorp/terraform` is BUSL-1.1,
whose additional use grant excludes offering it as part of a product that
competes with HashiCorp's, such as a hosted service that runs Terraform for
customers. A `tf.plan` step pulls it only when set to the `terraform` engine;
the default engine is OpenTofu (MPL-2.0) for this reason.

## Third-party components

AGPL-3.0-or-later covers Hegemony's own code. Hegemony cannot grant rights over
third-party software distributed alongside it.
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) records what those components
are, the notices their licenses require, and a written offer for the source of
the GPL-licensed programs inside the published container images.

No third-party service the **dev** and **prod** default Compose deployments
start carries a strong-copyleft or source-available licence any more. Two used
to: the bundled object store was MinIO (AGPL-3.0-or-later) until Versity S3
Gateway (Apache-2.0) replaced it, and the bundled secrets backend was HashiCorp
Vault (BUSL-1.1) until OpenBao (MPL-2.0) replaced it. OpenBao is file-level
copyleft over its own files, which Hegemony neither modifies nor conveys; the
`openbao-internal` overlay that starts it is part of the **dev** default set and
opt-in for **prod**.

The demo stack is not in this repository. Its own services, and their licences,
are listed in the
[demo repository's licensing notes](https://github.com/hegemony-sh/hegemony-demo/blob/main/LICENSING.md#third-party-services).

Hegemony does not redistribute any of them: the Compose files name an image tag
and your container runtime pulls it. But if you redistribute a Hegemony
deployment yourself — as an appliance, an image bundle, or a customer
deliverable — you become a distributor of those components and take on their
terms directly; see `deploy/.images-allowed.txt` for the current assessment of
each.

One service every deployment starts does exist to run a strong-copyleft
program, and it is Hegemony's own image rather than one your runtime pulls.
Every **dev** and **prod** stack runs flow containers in a Docker-in-Docker
sandbox, and the sandbox's `egress-nflog` sidecar runs ulogd2 (GPL-2.0-only) to
log sampled egress denials. Hegemony builds and publishes that image, so it
conveys ulogd2 itself, and the notice and written source offer in
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) cover it. It is the *executed*
case from [Dependency licenses](#dependency-licenses): the image's entrypoint
script starts ulogd2 as a separate program, which hands its records to the
worker through a file, so its copyleft does not reach Hegemony's own code. The
other GPL programs in the published images — `git`, `gcc`, `procps` and the
base images' userland — are installed beside Hegemony's code rather than being
the point of an image.

## Not legal advice

This document is informational and is not legal advice. If your organization is unsure what AGPL-3.0-or-later requires for your use case, consult legal counsel.
