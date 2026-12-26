<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Software Bill of Materials

What is inside each published Hegemony image, generated from committed files and
reproducible byte for byte. The documents are not committed. Each GitHub release
carries them as assets, each published image carries its own as a signed
attestation (once image signing is on), and `task sbom:generate` writes the
same documents to `sbom/` from any checkout.

A software bill of materials (SBOM) is a machine-readable list of everything a
piece of software is made of: each dependency, its version, where it came from,
and, where known, its licence. Vulnerability scanners read one instead of
guessing, and auditors read one instead of asking.

## What you get

Six [CycloneDX](https://cyclonedx.org/) 1.6 JSON documents. Five describe the
published container images; one describes the platform as a whole.

| File | Describes |
| --- | --- |
| `sbom/hegemony-api.cdx.json` | The api image: base dependency set plus the `api` extra |
| `sbom/hegemony-worker.cdx.json` | The worker image: `worker` extra, plus three Go programs built from source |
| `sbom/hegemony-scheduler.cdx.json` | The scheduler image: `scheduler` extra |
| `sbom/hegemony-ui.cdx.json` | The ui image: nginx plus the npm trees the bundle was built from |
| `sbom/hegemony-egress-nflog.cdx.json` | The egress-nflog sidecar: two Debian packages on Debian |
| `sbom/hegemony-platform.cdx.json` | All of the above, the services a deployment runs beside them, and the development and test closure |

Beside them, `sbom/hegemony-cryptography.cbom.json` is a cryptography bill of
materials (CBOM): the algorithms, keys and protocols Hegemony uses rather than
its packages, as CycloneDX 1.6 `cryptographic-asset` components. Nothing reads
it from a lock file. It is written by hand in `scripts/sbom/cryptography.py`,
which also renders [Cryptography](../reference/cryptography.md), and
`tests/deploy/test_cbom.py` holds it to the repository.

Each document is self-contained, so a scanner can be pointed at one file without
following references. In the platform document, each of Hegemony's own images also
carries an `externalReferences` entry of type `bom` pointing at the document that
details it, so a reader holding only the platform document can find the rest.

## Where the facts come from

Committed files only, no network and no installed environment:

| Source | Contributes |
| --- | --- |
| `uv.lock` | Every Python distribution, per image, with hashes |
| `THIRD-PARTY-LICENSES.json` | The licence of each PyPI distribution, which `uv.lock` does not record |
| `apps/ui/package-lock.json` | Every npm package, with integrity hashes |
| `deploy/compose/Dockerfile.*` | Base images, OS packages, and programs compiled from upstream source |
| `deploy/.images-allowed.txt`, `deploy/.os-packages-allowed.txt` | The reviewed licence and tier for each image and OS package |
| `pyproject.toml` | Hegemony's own version and licence |

Every document records its own inputs under `metadata.properties`, so a reader who
disagrees with the inventory knows which file to change.

## Why not a container scanner

`trivy image --format cyclonedx` produces a good SBOM and answers a different
question. It needs the built image, so it needs a registry, a network and a Docker
daemon; it reports what one build happened to contain; and its output is neither
reviewable in a pull request nor reproducible from a checkout.

This generator answers what the committed sources *declare*, which makes it
reviewable and reproducible. The two are complementary and both are worth running:
a scanner finds what a build added that nobody declared, and this finds what was
declared. `task security:trivy:images` is the scanner half.

## Determinism

The output is a pure function of the inputs. Same repository, same bytes -- on any
machine, any Python 3.11 or later, any locale, with no virtual environment,
`node_modules`, sibling checkout or network access.

That is what lets a reader holding a release's documents check them: generating
from that release's tag gives the same bytes. The rules, all enforced by tests in
`tests/deploy/test_sbom.py`:

- **No clock.** `metadata.timestamp` is omitted unless `--timestamp` supplies one;
  the release passes the released commit's date. It is deliberately not read from the environment -- not even
  `SOURCE_DATE_EPOCH` -- because an ambient variable in one developer's shell would
  fail the gate for them alone.
- **No randomness.** `serialNumber` is a UUID version 5 over the document's own
  content, not a version 4. Identical inputs give an identical serial number; any
  change to the inventory gives a new one.
- **Total ordering.** Every list is sorted by an explicit key, ties included, so
  nothing depends on the order things were discovered or on `PYTHONHASHSEED`.
- **Canonical JSON.** Sorted keys, two-space indent, UTF-8, LF, one trailing
  newline.
- **A tool version that does not churn.** The recorded generator version is the
  output *format* version, bumped only when the shape of a document changes.
- **No locale, no platform.** Every file is read and written as UTF-8 explicitly:
  without that, `deploy/.images-allowed.txt` fails to decode under `LC_ALL=C` and
  mojibakes under cp1252, because its SPDX header carries a non-ASCII name. Paths
  are emitted POSIX-style so a Windows checkout writes the same bytes, and the
  output holds no floats, whose rendering is a CPython implementation detail. The
  test matrix runs the generator under `LC_ALL=C` and asserts the bytes match the
  committed files, and adds a Turkish locale — the case-folding trap — only where
  the host has generated one, since exporting `LC_ALL` to a locale that does not
  exist leaves the interpreter in `C` and proves nothing. GitHub's runners
  generate only `C` and `C.UTF-8`, so that leg does not run in CI.

## What the documents do not know

An SBOM that overclaims is worse than one with stated gaps. Each gap below is
recorded in the output rather than filled in with a guess, and CycloneDX has a
construct for saying so -- an omitted field for "unknown", and a `composition`
for "not enumerated".

**Licences of PyPI packages** were the largest gap and are now filled. `uv.lock`
has no licence field — the key is absent from its schema, not merely empty — so
every PyPI component once carried no `licenses` at all, while the npm half of the
same documents sat near complete because `package-lock.json` does record one. That
asymmetry was a property of the two lockfile formats, not a decision.

Reading the licences out of installed packages, as `pip-licenses` does, would have
cost the property that makes these documents checkable: `scripts/generate-sbom.py`
reads committed files only, so an auditor can reproduce them from a bare clone and
CI can generate them with no install. `THIRD-PARTY-LICENSES.json` keeps both. It
is generated by `task licenses:python` from the exact pinned version's PyPI
metadata — immutable for a released version, so asking for it is reproducible —
committed, and read as one more committed input.

Each entry records how the licence was decided, so a reader can tell an assertion
from an inference: `reviewed` (a person read the licence files the distribution
ships and recorded what they say), `expression` (PEP 639 `license_expression`,
already SPDX), `declared` (the legacy `license` field), `classifier` (derived from
a trove classifier, and only when exactly one maps), or `unknown`. An `unknown`
emits no licence rather than a guess.

`reviewed` wins over everything, including PyPI: it is a hand-written table keyed
`name==version` in `_REVIEWED` in `scripts/generate-python-licenses.py`, and it is
where a deprecated or ambiguous upstream value gets resolved -- `paramiko`
declaring `LGPL-2.1`, which does not say whether "or later" applies, is the case
it was written for. Keying on the exact version is what makes it safe: a version
bump stops the override matching and the gate fails until the new release is
re-read.

The other common case is a legacy `license` field that is free text rather than
an SPDX identifier: `Apache 2.0` (`junos-eznc`), `BSD-3` (`pyeapi`) or
`BSD License` (`netaddr`), all pulled in by NAPALM. `task licenses:python:verify`
fails on such a value until someone reads the licence file and records the SPDX
identifier it supports, because "BSD" alone does not say which BSD licence it is.

The same table settles the allowlist gate (`pip-licenses --allow-only`) for a
distribution that ships no licence metadata at all, which `pip-licenses`
reports as `UNKNOWN` (`pysnmp` is one). `scripts/first-party-packages.py
--with-reviewed` adds such a distribution to the gate's `--ignore-packages`
only when every version `uv.lock` pins for it has a `reviewed` entry whose
licence is on `.licenses-allowed.txt` (`reviewed_packages` in
`scripts/license_policy.py`). `pip-licenses` ignores by name, so the
every-version rule is what stops the exemption from covering a release no one
has read.

Two gates keep it from rotting back: `task licenses:python:verify` (offline, in
the static-checks job) fails when a dependency bump leaves the map behind, and
`test_every_python_licence_is_traceable_to_the_committed_map` fails if a licence
ever appears that the map does not state.

**Licences of the first-party plugin wheels.** The `hegemony-*` plugin
distributions come from PyPI at the pinned plugin releases, and
`hegemony-registry` (the registry extension the api image ships with) from
`extensions/registry` in this repository. They are flagged
`hegemony:first-party` -- derivable from `pyproject.toml` -- but no
licence is asserted, because each sibling's licence is a fact about another
repository (the registry extension is headed for a repository of its own, under
the platform's AGPL-3.0-or-later meanwhile). A plugin package from PyPI carries
its `pkg:pypi/...` package URL and the hashes `uv.lock` verifies; the local
registry extension carries none, since a `pkg:pypi/...` would name a registry
release that may not be these bytes. Those licences are checked where they are stated, by
`task licenses:plugins`, which also runs each plugin repository's own image
licence gate at its pin (all five pinned repositories, the audit sink one
included); the images a plugin repository publishes (today
`ghcr.io/hegemony-sh/ansible-runner`, `ghcr.io/hegemony-sh/opentofu-runner` and
`ghcr.io/hegemony-sh/git-runner`)
are outside these bills of materials and carry their own notices (see
LICENSING.md, "First-party plugin repositories").

**Versions of OS packages.** No `apt-get install` in this repository pins one, so
the version is whatever the base image's package index resolved at build time. The
package URL is emitted without a version and the component says
`hegemony:os:pinned: false`.

**Contents of container images.** Nothing here enumerates what is inside
`postgres:15-alpine`, or even `python:3.14-slim`. Every container component is
covered by a `composition` with `aggregate: incomplete`, and their internal
dependencies by one with `aggregate: unknown`.

What a base image *does* state is its licences. `deploy/.images-allowed.txt`
names the ones known to apply -- `python` is
`Python-2.0 AND GPL-2.0-or-later AND GPL-3.0-or-later AND LGPL-2.1-or-later` --
and the `incomplete` composition above says the enumeration is not exhaustive.
Read together they mean "at least these, and there is more in there", which is
the true statement and one a policy engine can act on.

No free-text marker stands in for a licence: CycloneDX would render it as
`license.name`, and a scanner would then record a licence that does not exist
and skip the rules for the real ones. `test_no_licence_is_emitted_as_free_text`
fails if anything reaches `license.name`, from either half of the inventory.

**Which artefact a hash describes.** A component carries at most one digest per
algorithm, and it is the wheel's -- but only where a release ships a single
`py3-none-any` wheel, the file every platform installs. Where a release ships
several, no single hash is true of the component and none is given; the source
release's digest is recorded as `hegemony:pypi:sdist-sha256` instead, where its
meaning is explicit. Emitting both as bare `SHA-256` entries would be two
contradictory claims with nothing to tell them apart.

**Which bytes an unpinned tag named.** Every base image the five published
Dockerfiles convey is now pinned by digest, so where a digest exists it is the
component's version and the tag is kept as a package-URL qualifier. Every base the five Dockerfiles use is pinned, conveyed or not — including the
`node:26-alpine` builder stage in `Dockerfile.ui.prod`, which ships nothing but
compiles the bundle that does, so a moving toolchain is a supply-chain path to a
conveyed artefact. The same base stays floating in the dev `Dockerfile.ui`,
where Node is the runtime rather than the compiler and wants security rebuilds.

What remains `hegemony:image:pinned: tag-only` is the external services in the
Compose overlays (PostgreSQL, Temporal, Keycloak, OpenBao, Caddy, zot and the
rest),
and that is deliberate. Hegemony conveys none of their bytes; the operator pulls
them. Pinning those digests here would freeze an operator's supply chain from
this repository, and with no automated digest-bumping they would rot silently.
The document records the tag and says the version is a tag, not a digest, which
is the honest claim.

The one exception is `docker-compose.temporal-upgrade.yml`: the Temporal
releases between 1.24 and the current server, which
[the stepped upgrade](../operations/temporal-upgrade.md) runs once each. They
are pinned by digest, because they are old releases that are never bumped,
and the upgrade must run exactly the images it was tested with.

**Which tag an operator will deploy.** The compose files name Hegemony's own
images as `ghcr.io/.../api:${HEGEMONY_IMAGE_TAG:?...}`, and the operator's Docker
resolves that. Those components carry no version at all and say
`hegemony:image:pinned: unresolved-tag`, with the deciding variable recorded as
`hegemony:image:tag-source`. Copying the shell text into a version field would put
braces, a default and an error message into a package URL -- worse than admitting
the version is unknown, because it looks like data and a tool would parse it.

**Whether a conditional requirement is installed.** Some dependency edges in
`uv.lock` carry a PEP 508 environment marker. Evaluating one would make the output
depend on the machine that generated it, so marked edges are followed
unconditionally and the marker is recorded as `hegemony:pypi:marker`. The
documents therefore over-report slightly -- Windows-only `colorama` is listed for
a Linux image -- which is the safe direction: a listed package that is absent is a
false positive a reader can dismiss, and an installed package that is unlisted is
the failure an SBOM exists to prevent.

A package required unconditionally by *any* requirement carries no marker, even
where another requirement for it is conditional. `greenlet` is the case: marked
under `sqlalchemy`, unmarked under `sqlalchemy[asyncio]`, and installed everywhere
because all three Python images take the extra. Where several markers are
recorded, the package is installed when **any** of them holds -- they are
alternatives, not a conjunction.

## Reading the documents

Beyond the standard CycloneDX fields:

| Property | Meaning |
| --- | --- |
| `hegemony:sbom:input` | A file this document was derived from |
| `hegemony:npm:integrity` | `absent` where the lockfile records no integrity hash |
| `hegemony:first-party` | Hegemony's own distribution: a pinned plugin package or a path source in this repository |
| `hegemony:pypi:marker` | The environment marker under which a requirement applies |
| `hegemony:pypi:wheels` | How many per-platform wheels exist, when no single hash is truthful |
| `hegemony:pypi:sdist-sha256` | The source release's digest, named rather than left unlabelled in `hashes` |
| `hegemony:pypi:tree` | `development` for the test and lint closure, `source-copied` for a first-party tree a Dockerfile copies in without installing (platform document only) |
| `hegemony:npm:tree` | `production` or `development` |
| `hegemony:npm:optional` | npm reached it only through an optional edge, so it may be absent from a given install |
| `hegemony:image:role` | `runtime-base`, `copied-in`, `build-stage`, or `service` |
| `hegemony:image:tier` | From the image allowlist: `first-party`, `base-image`, `external-service` |
| `hegemony:image:pinned` | `tag-only`, `no-tag`, or `unresolved-tag` when the operator supplies the tag |
| `hegemony:image:tag-source` | The shell variable that decides an unresolved tag |
| `hegemony:os:tier` | From the OS-package allowlist: `exec`, `linked`, or `build-only` |
| `hegemony:source-build:revision` | The commit a program compiled from a Git tag was verified against |
| `hegemony:source-build:package` | The command package built (by `go install`, or by `go get` and `go build`), where it is a command inside the module |
| `hegemony:npm:bundles` | Packages whose code is physically inside this tarball, and which are also listed separately |

`scope` carries real information. `required` means the component is part of the
artefact, or of what it was built out of. `optional` means it is in the artefact
but not needed by it -- build tooling left behind in the image, such as the
`build-only` `gcc`, or a service only a named overlay starts. `excluded` means it
was present in the build and is not in the deployed artefact -- a discarded Go
toolchain stage, the npm development tree -- and only those can be left out of a
vulnerability assessment of the deployed image. An `optional` component is in the
image and belongs in that assessment.

### Two cases worth knowing about

**The ui image contains no npm package.** `Dockerfile.ui.prod` runs `npm ci` and
`npm run build` in a `node:26-alpine` stage, then starts again from `nginx:alpine`
and copies in only the built `dist/`. So "drop the devDependencies" would be wrong
in both directions: it would drop packages whose code a bundler inlines into the
bundle, and it would imply that everything remaining is present in the runtime
image, which none of it is. Both trees are listed, distinguished by `scope`.
Build tooling the bundle does not import -- Vite and its plugins, such as
`@tailwindcss/vite` -- belongs in `devDependencies`, so it lands in the
development tree and is `excluded`. The UI dependency audit relies on the same
split: `apps/ui/scripts/audit-policy.mjs` lets an unfixed advisory through only
while every locked copy of the affected package is in the development tree.

**The worker image ships three Go programs.** It compiles `shoutrrr`, the Docker
CLI and the CLI's `buildx` plugin (which the `container.build` step runs) from
upstream source in discarded `golang:` stages, so that all three link a patched Go
stdlib. None is a PyPI or npm distribution, none is installed by apt or apk, and
none is part of the base image -- no other inventory in this repository can see
them. The Docker CLI drives the sandbox daemon, which runs privileged, so it is the
binary with the most reach in the deployment and the worst one to leave unlisted.
Each is listed at its upstream version. Where a stage raises one of a program's
Go module dependencies past an advisory, as it does for `shoutrrr` and `buildx`,
the Dockerfile says which; the bill of materials does not list the modules
linked into a program.

## Regulatory framing

The seven NTIA minimum elements, honestly:

| Element | Status |
| --- | --- |
| Author of SBOM data | Present — `metadata.tools` names the generator, `metadata.supplier` names who produced the documents: "Hegemony project" by default, or the distributor named in `HEGEMONY_SBOM_SUPPLIER_NAME` (see [Supplier](#supplier)) |
| Component name | Present for every component |
| Version of the component | **Partial** — absent for the OS packages, which are installed unpinned, and for the image references whose tag an operator supplies, for the reasons under "What the documents do not know" |
| Other unique identifiers | **Partial** — a `bom-ref` on every component; a package URL on every component except the first-party `hegemony-*` distributions, which have none to name (see "Licences of the first-party plugin wheels") |
| Dependency relationship | Present for the lockfile-derived components; declared unknown, via a `composition`, for images, OS packages and the Go builds |
| Supplier name | **Not present per component.** The only supplier in the documents is `metadata.supplier`, which is who produced the SBOM, not who supplies react or PostgreSQL. Deriving a per-component supplier would mean querying registries, which this generator does not do |
| Timestamp | Present in released documents: the released commit's date, passed with `--timestamp`; absent from a local `task sbom:generate` |

Licence data is present for PyPI packages, npm packages, images, OS packages and
the source-built Go programs. It is absent in two cases, and the summary says
which one applies to each such component: either a first-party `hegemony-*`
distribution, whose licence is asserted by its sibling repository rather than by
this one, or an upstream package that declares no licence at all. Only the second
is a gap worth chasing. The NTIA minimum
elements do not require licence data at all; it is here because the question this
repository is most often asked is a licensing one.

Only CycloneDX is emitted. A second format would double what every release
generates, in exchange for a translation of the same facts. If SPDX is ever required, convert rather than
regenerate: `cyclonedx-cli convert --input-file sbom/hegemony-platform.cdx.json
--output-format spdxjson`.

### Supplier

`metadata.supplier` names who produced the documents. Upstream does not name a
company: several organisations may build and distribute Hegemony, and the
project's own releases use the neutral default:

```json
"supplier": {"name": "Hegemony project", "url": ["https://hegemony.sh"]}
```

A distributor that places its own build on the market, and wants its SBOM to
name it, sets two variables when it generates the documents:

```sh
HEGEMONY_SBOM_SUPPLIER_NAME="Example Distributor Ltd" \
HEGEMONY_SBOM_SUPPLIER_URL="https://example.com" \
python3 scripts/generate-sbom.py --timestamp "$SBOM_TIMESTAMP"
```

Both the CycloneDX documents and the cryptography bill of materials use the
same value. The URL is optional: with a name and no URL the entry has no URL,
because the project's address is never paired with another supplier's name. A
URL without a name is ignored. Naming a supplier in an SBOM says who produced the document; it is
not, by itself, a statement about anyone's regulatory role.

## Reading the documents against the licensing model

Hegemony is licensed under `AGPL-3.0-or-later` (see
[LICENSING.md](../../LICENSING.md)), and an SBOM is read by exactly the people
who need to know what that means for a deployment. Three things in the documents
carry that weight.

**Everything linked is AGPL-compatible, and the documents show it.**
LICENSING.md's load-bearing rule is that a library *linked into* a Hegemony
process forms one work with Hegemony's own code, so its licence must be
compatible with `AGPL-3.0-or-later`. Every OS package carries its tier, so the
rule is checkable over the generated inventory — and it is checked, by
`test_no_agpl_incompatible_licence_on_a_linked_component`. The check fails
closed: a licence counts as compatible only when it is on the test's list of
licences known to be, so one nobody has reviewed fails. The only `linked`
package is `libpq-dev` (PostgreSQL licence), and every copyleft *OS package* is
`exec` (git, procps, ulogd2), `build-only` (gcc), an external service, or
Hegemony's own AGPL image.

The check covers the Python closure too, which is where the linkage actually
happens. An OS package states how it is used through its tier, and only `linked`
reaches Hegemony's code -- `git` is executed over a process boundary, which is
mere aggregation. A PyPI distribution carries no tier because there is nothing
to distinguish: a `required` wheel is imported into the process, so it is the
linked case by construction. `test_the_compatibility_check_actually_reaches_the_python_closure`
pins that population, because the earlier version of this check read the tier
alone and therefore silently skipped every wheel in every document.

Four copyleft PyPI distributions ship inside published images, and all four are
judged rather than skipped. `paramiko` and `scp` (LGPL-2.1-or-later, reached
through netmiko) pass because LGPL-2.1 is AGPL-compatible -- it lets a
recipient take the code under GPL-2.0 or any later version, section 6 preserves
the relinking right, and they install as ordinary, replaceable modules.
`certifi` (MPL-2.0) passes because MPL-2.0 is compatible with the GPL family
and is file-level copyleft over files Hegemony does not modify. `asyncssh`
(EPL-2.0 OR GPL-2.0-or-later, worker only) passes on its GPL arm: `OR` is a
choice the distributor makes, so a dual-licensed component is incompatible only
when *every* arm is.

Which arm is elected, and the wording of that election, remain a human judgement
recorded in [THIRD-PARTY-NOTICES.md](../../THIRD-PARTY-NOTICES.md). The gate
asserts the weaker, general fact -- that a compatible arm exists -- which is
what makes dual-licensed dependencies usable at all.

**The exec/linked tier travels in `type` and `description`, not only in a
property.** It is the load-bearing claim in the licensing position — a copyleft
program that is *executed* is mere aggregation, while the same licence on a
library that is *linked* forms one work with Hegemony's own code — and a claim only an
SBOM viewer's reader can check is worth nothing if the viewer cannot show it.
`git` (GPL-2.0-only, executed) and `libpq-dev` (linked) are licensing
opposites, so they must not look the same: `library` is reserved for the linked tier, everything executed or build-only is
an `application`, and the reason is spelled out in `description`. The
`hegemony:os:tier` property stays as the machine-readable form.

**`scope` distinguishes "contains" from "can contain".** A service declared only
in an opt-in Compose overlay is `optional` and names its overlay in
`hegemony:image:overlay`. This matters to anyone assessing a deployment: LICENSING.md's position is
that no default dev or prod deployment starts a third-party strong-copyleft or
source-available service, and a document listing every overlay's services as
`required` would contradict that in front of a procurement reviewer. `optional` is also what a
`build-only` OS package gets — present in the image, not needed by it, and not
to be read as linked.

**An overlay every launcher applies is not optional.** `docker-compose.dind.yml`
is an overlay in layout only: `dc.sh` and the compose tasks apply it to every
stack, `SERVICES=core` included, because the Docker-in-Docker sandbox is the only
daemon flow containers may run on. Its services — the `docker:29-dind` sandbox,
the `docker:29-cli` one-shot that prepares it, and Hegemony's own `egress-nflog`
image — are therefore `required` and name no overlay, exactly like a base
file's. `optional` there would be the mirror of the error above: it would tell a
reader the sandbox can be left out, and `egress-nflog` runs the GPL-2.0-only
ulogd2 in every deployment.

**Each subject cites the licensing model, not just an SPDX identifier.** An
identifier says which licence applies, not what it asks of a distributor or how
this repository applies it to linked and executed components, and CycloneDX has
no field for that. So the document's subject carries an `externalReferences`
entry of type `license` pointing at LICENSING.md. The link
is pinned to the release tag — `blob/v3.1.0/LICENSING.md`, built from the version
in `pyproject.toml` — because terms a reader is pointed at must not move: an old
document has to resolve to the terms its artefact shipped under, not to whatever
the default branch says today.

Hegemony's own distributions are marked `hegemony:first-party`, because
LICENSING.md's sentence that Hegemony's licence covers Hegemony's own code and
not third-party software is only actionable if a reader can tell which is which.

None of this is a licence review, and the documents do not replace
[THIRD-PARTY-NOTICES.md](../../THIRD-PARTY-NOTICES.md), which carries the notices
and the written source offer that the licences themselves require.

## The licence summary

`task sbom:generate` also writes `sbom/README.md`, attached to each release as
`sbom-README.md`: a reading guide to the six documents, for whoever reviews the licence position.
The documents are the machine-readable answer and are unusable by that reader —
the platform document alone is 970 components of JSON — so this states the same
facts as tables: every licence with a component count and a link to its text at
SPDX, the components that carry an obligation with how each one is used, the
components that assert no licence and why, and how far each claim can be
trusted.

Handing counsel the release page, with the summary beside the documents it
describes, is the point.

**It states no legal conclusion, and says so.** Grouping licences into families
(permissive, weak/strong/network copyleft, source-available) is an aid to
reading a long list, not a claim about what any obligation requires.
`test_the_summary_states_that_it_is_not_legal_advice` asserts the disclaimer is
present, because the grouping reads like a legal reading without it.

Three properties are worth knowing:

- **It is emitted by `generate-sbom.py`, not by its own script.** It lands in the
  same `rendered` map as the JSON, so `--check` compares it byte for byte with
  them. No way for it to drift from what it summarises.
- **Counts are of distinct components.** The platform document is a superset of
  the five image documents, so summing per-document counts triple-counts most
  packages — MIT read 1342 for a set holding 670. A reviewer reads that column as
  "how many notices do I owe".
- **An unrecognised licence fails a test rather than being filed as permissive.**
  `classify` returns `unclassified` for anything it does not name, and
  `test_every_licence_in_the_documents_is_classified` fails on it, so a licence
  arriving with a dependency bump is read by a person.

It also carries an **obligation checklist**: one row per licence, one column per
thing the licence text asks of a distributor — reproduce notices, offer source,
state changes, whether copyleft reaches the file or the combined work, whether it
extends to network users. Each column says what sets it off, because that is
what decides whether it applies: an obligation triggered by distribution does not
attach to a component marked `excluded`.

That table summarises what the licences **say**. It is not a view on what they
mean here, and asserts nothing about compliance. Two properties keep it honest:
`_OBLIGATIONS` is keyed per identifier rather than per family, because the
families disagree exactly where it matters (GPL-3.0 adds a patent clause GPL-2.0
has not; LGPL adds a relinking right; BSD-3-Clause adds a non-endorsement term
BSD-2-Clause has not), and a licence with no entry fails
`test_every_licence_has_an_obligation_entry` rather than rendering an empty row.
An empty set is a valid answer — 0BSD and CC0-1.0 have one — but it has to be
written down.

For a dual-licensed component the checklist shows the **union** of both arms.
Narrowing it to the elected arm would hide the choice; the union is what lets a
reader see what electing the other arm would cost. Which arm is elected is a
decision, recorded in
[THIRD-PARTY-NOTICES.md](../../THIRD-PARTY-NOTICES.md).

## Changing the generator

The code is under `scripts/sbom/`, with `scripts/generate-sbom.py` as a thin
command-line entry point. It is stdlib-only on purpose: an auditor should be able
to clone this repository and reproduce the inventory with nothing but Python, and
needing to install the dependency set first would make the artefact depend on what
it describes.

- `model.py` -- the format-neutral inventory, and package-URL construction
- `spdx_licenses.py` -- the vendored SPDX identifier list, refreshed with
  `task sbom:refresh-spdx`. `license.id` is a reference to the SPDX enumeration,
  so an npm licence field outside it makes the document invalid; membership is
  the test, not the shape of the string, because `BSD` looks exactly like `MIT`
  and is not an identifier.

  Refresh against the `cyclonedx-python-lib` version `uv.lock` resolves, which is
  what `task sbom:refresh-spdx` uses. The authority for `license.id` is the schema
  that validates the document, not the newest list SPDX has published — generating
  against a newer library put 33 identifiers in the list that the validating schema
  rejects, which is the defect the list exists to prevent. The test
  (`test_no_vendored_spdx_id_is_rejected_by_the_schema`) asserts a subset in that
  one direction: an identifier here but not in the schema is an invalid document,
  while one in the schema but not here only costs precision — the licence is
  written as `license.name`, which is always valid — so a library bump does not
  fail the build over identifiers nothing here uses.
- `python_lock.py` -- `uv.lock`: the closure walk, extras, markers, hashes
- `npm_lock.py` -- `package-lock.json`: names, trees, integrity, dependency edges
- `deployment.py` -- images, OS packages and source builds, via
  `scripts/image_inventory.py`
- `artifacts.py` -- the catalogue: which image carries which closure
- `cyclonedx.py` -- serialization and the determinism contract
- `summary.py` -- the licence summary, `sbom/README.md`
- `cryptography.py` -- the hand-written cryptography inventory behind the CBOM

The parsing of `deploy/` lives in `scripts/image_inventory.py`, shared with
`scripts/check-image-licenses.py`. That sharing is deliberate: two independently
written parsers would drift the first time a Dockerfile used a form only one of
them understood, and the drift would be silent in the direction that matters --
an image the licence gate reviewed but the SBOM omitted, or the reverse.

The artefact catalogue in `artifacts.py` is hand-written, and every field of it is
held against the file that independently knows the answer: `slug` and `dockerfile`
against the publish workflow's matrix, `image` against the `first-party` rows of
the image allowlist, and `python`, `python_extras` and `npm` against the
Dockerfile's own `uv sync` and `npm ci` lines. A sixth published image, or a
Dockerfile that starts installing another extra, fails the test suite until the
catalogue is updated -- rather than silently producing a document that describes
an image nobody built.

Nothing needs regenerating after a dependency change: the documents are not
committed. The `Static Checks` CI job generates them on every pull request that
touches an input, and `tests/deploy/test_sbom.py` validates the output, so a
change that breaks generation fails on the pull request that caused it. To see
what a change does to the inventory, run `task sbom:generate` before and after
and compare the two `sbom/` directories.

## At release time

`scripts/bump-version.sh` generates the documents during a release, after the
version bump, with the released commit's date (in UTC) as `metadata.timestamp`.
`@semantic-release/github` then attaches every file in `sbom/` to the GitHub
release: the six CycloneDX documents, the cryptography bill and the licence
summary as `sbom-README.md`. Each document's subject names
`blob/vX.Y.Z/LICENSING.md`, the tag the release creates, so the documents and
the tag they cite always come from the same sources.

The image publish workflow, `docker-publish.yml`, generates the documents again
from the tag and attaches each image's document to its digest with
`cosign attest --type cyclonedx`, next to the signature and the build
provenance. It does this only when the `SIGN_IMAGES` repository variable is
`true`. To read one back:

```bash
cosign verify-attestation --type cyclonedx ghcr.io/hegemony-sh/hegemony/api:1.0.1 \
  --certificate-identity https://github.com/hegemony-sh/hegemony/.github/workflows/docker-publish.yml@refs/tags/v1.0.1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Keep each release's documents for at least ten years after the release is
placed on the market, or for its support period if that is longer: the Cyber
Resilience Act counts the SBOM as part of the technical documentation. The release assets are that record; a copy belongs
in the maintainers' compliance records as well.
