<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Release Process

## Branching Model

```text
  feature/*   ─●─┐    ─●─┐
                 ▼       ▼
  main  ───●─────●───────●──────── (default branch)
           │
         v3.4.2
           └── 3.x ──●──●───────── (LTS line: security fixes only)
```

- **`main`** — the default branch. Feature and fix pull requests target
  `main`, and stable releases are cut from it; during a candidate round, the
  pull requests for that release target `next` instead.
- **`next`** — the release-candidate branch, used for a candidate round and
  idle in between. A release dispatched on it makes a pre-release,
  `X.Y.Z-rc.N`. See [The `next` lifecycle](#the-next-lifecycle).
- **`N.x`** — a long-term-support (LTS) line for major version `N`, cut from
  its last release tag. Receives cherry-picked security fixes only. See
  [Long-Term Support Lines](#long-term-support-lines).

## How to Release

### 1. Start the release

Releases are started by hand. Run the Release workflow on `main` (Actions →
Release → Run workflow), or from a checkout:

```bash
task release:run          # main
task release:run -- next  # a release candidate
task release:run -- 3.x   # an LTS line
```

The workflow releases the branch it is dispatched on, and stops with an error
on any branch other than `main`, `next` or an `N.x` line. On `main`, start it once the
CI push run on the latest commit is green: it covers more than the pull
request checks do (the UI dependency audit, for one).

semantic-release decides the version from the commits since the branch's last
release tag (see [Version Determination](#version-determination)). When none
of them calls for a release (only `docs`, `ci` or `chore` commits, say), the
run ends without one.

### 2. Automated release pipeline

On dispatch:

1. **semantic-release** analyzes commits, determines the next version. It and
   its plugins are installed with `npm ci` from
   `.github/release-tools/package.json` and the lockfile beside it, so every
   package, transitive ones included, is the one the lockfile pins with its
   integrity hash. To move a version, edit `package.json` there and run
   `npm install --package-lock-only` in that directory.
2. **The release gate runs first** inside the prepare step: every plugin pin
   must be a released tag whose commit is the pinned one (see
   [Release train](#release-train-plugins--host--demo)). A pin that is not
   fails the release here, before anything is committed or tagged.
   The gate writes `hegemony-release.json`, the manifest of what the release
   was built with.
3. Updates `CHANGELOG.md`, bumps Python/UI/runtime version metadata (in
   `apps/ui/package-lock.json` only the two root `version` fields, so a
   release commit moves no other lockfile entry),
   regenerates committed OpenAPI/UI contract artifacts, and generates the
   [software bills of materials](sbom.md) in `sbom/`, which are not committed:
   `@semantic-release/github` attaches them to the GitHub release. Each
   document's subject names `blob/vX.Y.Z/LICENSING.md`, the tag step 4
   creates, so the documents are generated from the same sources as that tag.
   `tests/deploy/test_sbom.py` checks the wiring: the default `tagFormat`, that
   the bump generates the documents with a timestamp, that every file the
   generator writes is attached, and that none is committed.
4. Creates a Git tag `vX.Y.Z` and a GitHub Release with auto-generated notes
   and `hegemony-release.json` attached as an asset.

   The notes come from `scripts/release/changelog-preset.mjs`: the standard
   `angular` preset with four corrections. A `!` before the colon marks a
   breaking change, and its subject becomes the note when there is no
   `BREAKING CHANGE:` footer. That footer counts only in capitals and with its
   colon, so a sentence in a commit body that happens to start a line with
   those words marks nothing. The commit analyzer loads the same preset, so
   the version and the notes agree. Only numeric `#123` references are
   linked (the generator's GitHub defaults also read a `gh-` prefix), and
   commit trailers such as `Co-Authored-By:` are cut from breaking-change
   notes, which otherwise run to the end of the commit message (a note's
   first line always stays). Merged pull requests get the release comment but not the `released` label
   (`releasedLabels` is off): the label is a `labeled` event, and `ci.yml`
   listens for those, so the label would re-run CI on every merged pull
   request.

   On the GitHub Release page only (not in `CHANGELOG.md`), the notes end
   with a short footer from `releaseBodyTemplate` in `.releaserc.json`. A
   prerelease (`-rc.N`) says it is for testing only and that the demo
   installer does not install it; a stable release points to the
   compatibility policy, `hegemony-release.json`, the compatibility page on
   hegemony.sh and the supported versions in `SECURITY.md`.
5. **docker-publish** workflow publishes each of the 5 Docker images (api, ui,
   worker, scheduler, egress-nflog) in three steps, so that what Trivy clears
   is by construction what gets a release tag. The release tag's push starts
   it once. Only when semantic-release pushed with the `GITHUB_TOKEN`
   fallback, whose pushes start no workflow, does `release.yml` dispatch it
   instead:

   1. **Build and push by digest.** The image is uploaded with *no tag*, so it
      is reachable only as `name@sha256:...`. Nothing resolvable by tag exists
      in GHCR yet.
   2. **Scan that digest.** The gate is `severity: CRITICAL,HIGH` with
      `ignore-unfixed: true`, so a finding blocks publication only once a fixed
      version exists upstream. A second, non-blocking scan with
      `ignore-unfixed: false` then prints the findings that have no fix
      available, which the gate excludes from its output entirely.
   3. **Promote the scanned digest to the release tags** with
      `docker buildx imagetools create`. This writes manifest references, so
      the bytes behind `latest` are the bytes Trivy read — no rebuild, and no
      window in which a tag points at an unscanned image.

   A green publish therefore means "nothing fixable outstanding", not "no
   CRITICAL/HIGH present" — the unfixable ones are in the non-blocking report.
   So are the findings `.trivyignore.yaml` accepts: the report steps here and in
   `ci-heavy.yml` set `TRIVY_SHOW_SUPPRESSED`, and `task security:trivy:images`
   loads the same file, so a local scan and CI judge an image alike.
   If the gate fails, the untagged manifest is simply never promoted and is
   collected as an unreferenced blob.

   Debian package upgrades must also run when the Dockerfile has not changed.
   The API, worker, scheduler and egress-nflog Dockerfiles declare
   `SECURITY_PATCH_REFRESH` immediately before their `apt-get` layer.
   `docker-publish.yml` passes `${{ github.run_id }}-${{ github.run_attempt }}`
   to refresh that layer on every release build and retry; `ci-heavy.yml`
   does the same for the API, worker and scheduler images it scans. This
   prevents a cached upgrade from retaining packages that now have security
   fixes. The layer and its descendants rebuild, while the worker's separate
   Go build stages retain their caches. Local builds use the dated default;
   pass a new `--build-arg SECURITY_PATCH_REFRESH=<value>` to refresh them.
   An existing release tag still runs its old workflow and Dockerfiles, so
   release a new version containing the fix instead of retrying the old tag.
6. **The demo is told** (releases from `main` only). A `notify-demo` job
   sends a `repository_dispatch` (type `platform-release`,
   `client_payload.version`) to
   `hegemony-sh/hegemony-demo`, whose Adopt platform release workflow pins
   the new release and opens its adoption pull request. See
   [Dispatch to the demo](#dispatch-to-the-demo).
7. **The website is told** (releases from `main` only). A `notify-website`
   job sends the same event to `hegemony-sh/hegemony-sh.github.io`, which
   rebuilds its documentation from the new stable tag. See
   [Dispatch to the website](#dispatch-to-the-website).

semantic-release pushes the release commit
(`chore(release): X.Y.Z`, carrying `CHANGELOG.md` and the version
bumps) and the tag straight to the branch it released, so nothing has to be
merged back afterwards. The release commit carries no `[skip ci]`: its push
runs CI and the Semgrep scan like any other, and so does a pull request that
ends on it, such as the promotion of `next` into `main`. GitHub skips the
`pull_request` workflows of a pull request whose newest commit says
`[skip ci]`, which would leave the required `CI` check pending for good.
It does not start another release, which only `workflow_dispatch` does.
(Release commits up to `1.0.0-rc.25` still carry the marker.)

The release commit carries no `Signed-off-by:` line. Its push is not a pull
request, so the DCO app does not check it. Should a pull request ever carry
it (a backport from an LTS line, say), it passes all the same:
the DCO app skips commits made by a GitHub bot account, and the
semantic-release step in `.github/workflows/release.yml` commits as
`github-actions[bot]`, using the numeric noreply address that ties the commit
to that bot account.

The PostgreSQL CI job explicitly runs the Git inventory schema-concurrency
regression alongside the shared inventory schema-cache tests. Keep new
PostgreSQL-only tests in that job's file list so the default SQLite suite does
not silently skip their coverage: `tests/deploy/test_postgres_ci_modules.py`
fails when a module that reads `HEGEMONY_TEST_DATABASE_URL` is missing from it,
or when the autogenerate drift check is not the last module. The Valkey CI job does the same for the
shared session-ticket store, on the oldest (7.2) and the newest (9.2) Valkey
release the docs support; it fails when its tests skip.

## Release train: plugins → host → demo

Three kinds of repository release in sequence, and dependencies point one way:

```text
  hegemony-*-plugins ──(tag vX.Y.Z, wheels + SHA256SUMS)──▶ this repository
                                                              │ pins the tags
                                                              │ gate + manifest
                                                              ▼
                                                        hegemony-demo
                                                        (adopts the release)
```

1. **A plugin repository releases** when a maintainer starts its release
   workflow. The workflow bumps only the packages with a releasable change
   since the last release (and every plugin when the SDK changes), builds the
   wheels, and publishes those with a `SHA256SUMS` under the tag `vX.Y.Z`.
   Each package keeps the version of the release that last published it, and
   its wheel stays in that release; the tag's version, the *release version*,
   is the highest version a package carries, since every release publishes at
   least one package at it. The SDK is the exception where it has its own version:
   `hegemony-step-sdk` changes its version only when its contract changes
   (see [Compatibility Rules](compatibility.md#step-sdk-versions)), so its
   version is not the tag.
2. **The host pins released tags** in `.github/plugin-pins.json` and is built
   and tested against exactly those commits. Its release requires the pins to
   be released tags — that is the gate — and publishes
   `hegemony-release.json`, the manifest of what it was built with.
3. **The demo adopts the host release.** The host dispatches an event; the
   demo repository downloads the manifest and re-derives its own pins from it.
   The host never reads anything from the demo repository — no pin, no
   contract test — so a demo change can never block a platform release.

### Plugin pins

`.github/plugin-pins.json` is the single source of truth for which revision of
each plugin repository the host is built against, one entry per repository:

```json
{
  "hegemony-step-plugins": {
    "ref": "v0.4.0",
    "commit": "5d174adef8c5c4e46f1cd4670b4746ba93910aac"
  }
}
```

- `"ref"` records *what* was pinned: a tag, a branch or a SHA. Between
  releases it may be a branch or a merge commit while a feature is being
  integrated across repositories; **a release requires it to be the tag `v<release version>`**,
  the highest version a package but the SDK carries.
- `"commit"` is the 40-hex commit that ref resolved to when it was pinned,
  and is what CI actually fetches (`.github/actions/checkout-siblings`), so a
  moving branch ref can never change what a pull request is tested against.

Every consumer reads this file rather than carrying its own SHA: the
`checkout-siblings` action, `scripts/dump-step-handler-types.py` (the step
handler catalog is generated from the pinned wheels), the two release-train
scripts below, and Renovate. `tests/deploy/test_ci_plugin_pins.py` fails a
workflow that hardcodes a sibling SHA.

The pinned siblings are hegemony-step-plugins, hegemony-inventory-plugins,
hegemony-secret-plugins, hegemony-notification-plugins and
hegemony-audit-sink-plugins; adding one means a pin, an entry in the
`checkout-siblings` action's default list and in the workflows that pass
their own, and `SIBLING_REPOS` in `tests/deploy/test_ci_plugin_pins.py`.

The platform installs the plugin packages from PyPI: `uv.lock` records each
version and its hashes, and the images install exactly those files. The sibling
checkouts are for the release-train checks and for working on a plugin
(`task plugins:link`, see `CONTRIBUTING.md`). Locally, keep them
(`../hegemony-*-plugins`) at the pinned commits (`task siblings:checkout`);
both scripts below refuse to reason about a checkout that is somewhere else,
since the versions it reports would not be the pinned ones.

### The release gate and `hegemony-release.json`

`scripts/release/build-release-manifest.py` has two modes and is stdlib-only,
so it runs from a bare clone with `python3`:

| Mode | Runs where | Checks |
| --- | --- | --- |
| `--check` | every pull request (CI *Python Checks*, `task release:manifest:check`) | the pins parse; the siblings are checked out at the pinned commits; the SDK and package versions are readable; the `pyproject.toml` version floors admit every pinned version. A ref that is not a release tag is a **warning**. No network. |
| `build` | the release, from `scripts/bump-version.sh` (the semantic-release `prepareCmd`), before anything is committed or tagged | everything above as **errors**, plus: the ref is the tag `v<release version>`; `git ls-remote` shows that tag pointing at the pinned commit; every package has a wheel in the release named after its own version (`v<package version>`), taken from that release's `SHA256SUMS`. Writes `hegemony-release.json`. |

`build` collects every problem before failing, and each message names the
repository, the pinned ref and commit, and the tag it expected, for example:

```text
error: hegemony-inventory-plugins: ref '10fc1fcc…' is not the release tag v0.4.0
       (the highest version its packages carry, 0.4.0; hegemony-inventory-sdk is 0.4.0);
       a release needs the pin at that tag
error: hegemony-inventory-plugins: tag v0.4.0 does not exist in
       https://github.com/hegemony-sh/hegemony-inventory-plugins (pinned ref '10fc1fcc…',
       commit 10fc1fccbef0); release the plugin repository first, then pin its tag
```

The fix is always in the same place: release the plugin repository, then move
the pin to its tag (or let Renovate propose it).

The manifest (`schema_version` 1) is a release asset — git-ignored, never
committed — listed under the `@semantic-release/github` plugin's `assets` in
`.releaserc.json`. Its shape is a contract with the demo repository:

```json
{
  "schema_version": 1,
  "platform": {
    "version": "3.2.0",
    "images": {
      "api": "ghcr.io/hegemony-sh/hegemony/api:3.2.0",
      "worker": "…", "scheduler": "…", "ui": "…", "egress-nflog": "…"
    }
  },
  "sdks": {
    "hegemony-inventory-sdk": "0.4.0", "hegemony-notification-sdk": "0.2.1",
    "hegemony-secret-sdk": "0.2.0", "hegemony-step-sdk": "0.4.0"
  },
  "plugins": [
    {
      "repo": "hegemony-inventory-plugins", "tag": "v0.4.0", "commit": "<40-hex>",
      "packages": [
        {
          "name": "hegemony-inventory-netbox", "version": "0.4.0",
          "wheel": "https://github.com/hegemony-sh/hegemony-inventory-plugins/releases/download/v0.4.0/hegemony_inventory_netbox-0.4.0-py3-none-any.whl",
          "sha256": "<64-hex>"
        }
      ]
    }
  ]
}
```

`sdks` lists the SDK package under each sibling's `packages/`; `plugins[].packages`
lists every other distributable package of that sibling (under `plugins/`, and
for the step plugins also `transports/` and `probes/`), with the name and
version its `pyproject.toml` declares and the wheel URL and checksum from the
release's `SHA256SUMS`. The manifest states facts about this repository and the
plugins it was built with, nothing else — in particular nothing about the demo.

The plugin repositories are public, so `build` lists their tags and reads
their release assets without a credential. It sends a token when
`SIBLING_REPOS_TOKEN` or `GITHUB_TOKEN` is set, as `GITHUB_TOKEN` is in the
semantic-release step of `release.yml`; the token travels as a git config
environment variable and an `Authorization` header — never on a command
line — and is scrubbed from every message the script prints.

### Plugin wheels for the images' Python

An operator installs a plugin the images do not bundle, such as the 1Password
secret backend, together with its dependencies, as wheels. An offline install
builds nothing, and the images carry no compiler. So
every dependency of a pinned plugin needs a wheel for the Python the api,
worker and scheduler images run.

`scripts/release/check-plugin-wheels.py` (`task release:plugins:wheels`) checks
that. For each pinned plugin repository it takes the locked runtime
dependencies of all its packages from its `uv.lock`, and resolves them with
wheels only for the images' Python (read from their `FROM python:X.Y-slim`
lines) on `x86_64-manylinux_2_40`. It runs in CI's *License Compliance* job,
which runs when a pin, the image Dockerfiles or the dependency set change and
on every push, and in the release gate, before anything is committed or
tagged.

Before moving the images to another Python, run it against the new version
first: `python3 scripts/release/check-plugin-wheels.py --python 3.15`.

A dependency without such a wheel fails the check. When it has a documented
way round, list it in `EXCEPTIONS` in `scripts/release/wheels.py`, with the
reason and a pointer to that workaround. An exception that is no longer needed
fails the check too, so it goes once the wheel exists. There are two today:

- `onepassword-sdk` publishes no wheel for Python 3.14 yet. The secret plugins'
  1Password README gives the workaround.
- `pyeapi`, which NAPALM imports, publishes no wheel at all, only an sdist. It is
  pure Python, so the images build it while they install, and
  [Plugins](../guides/plugins.md#an-offline-install-of-the-napalm-wheels) gives
  the workaround for an offline install.

### Dispatch to the demo

After semantic-release succeeds with a new version, the `notify-demo` job in
`release.yml` sends a `repository_dispatch` of type `platform-release` with
`client_payload.version` set to the released version to
`hegemony-sh/hegemony-demo`, using the `DEMO_DISPATCH_TOKEN` secret. The
demo's `platform-release.yml` workflow receives it.

Secrets cannot be tested in an `if:` expression, so the job maps the secret to
an environment variable and gates the step on that variable being non-empty:
a fork, or a repository that has not created the secret, skips the dispatch
with a notice rather than failing the release. The job has its own scope
(`permissions: {}`, one step) so the cross-repository token is never present
in the environment of `npm` or semantic-release.

### Dispatch to the website

The `notify-website` job does the same for the website,
`hegemony-sh/hegemony-sh.github.io`, with its own secret,
`WEBSITE_DISPATCH_TOKEN` (a token that may create dispatch events in that
repository only). The website's deploy workflow listens for
`platform-release` and rebuilds: its documentation, API reference and
compatibility pages always follow the newest stable release, resolved from
this repository's GitHub Releases and its `hegemony-release.json`, never the
dispatch payload and never a prerelease. Without the secret the job skips with
a notice and the website picks the release up on its daily run. Unlike
`notify-demo`, it always runs on a GitHub-hosted runner, so its token never
reaches a runner that earlier jobs have used.

### Renovate: pin bumps and version floors

Renovate proposes plugin pin bumps from the plugin repositories' tags. A
custom regex manager in `.github/renovate.json` reads `.github/plugin-pins.json`
with the `github-tags` datasource against `hegemony-sh/<repo>` and
`semver-coerced` versioning, so a pull request moves `"ref"` to the newest
release tag and `"commit"` to that tag's commit in the same edit — exactly the
pair the gate requires. That datasource lists tags and never branches, and the
*plugin pins* package rule's `allowedVersions` admits only exact `vX.Y.Z` tags,
so neither a branch whose name looks numeric (`dependabot/uv/anyio-4.14.2`) nor
a prerelease can be proposed. A pin whose ref is a branch (`main`) or a bare
SHA is not a version and is simply not updated. The four pins are grouped into one
pull request, *plugin pins*, so the whole train is reviewed together.

> The tag lookups read the plugin repositories' public tags, so the Renovate
> app does not need to be installed on them.

Third-party updates wait seven days after publication before Renovate proposes
them (`minimumReleaseAge`, set repository-wide in `.github/renovate.json`).
Docker Hub is the only registry that reports when a tag was pushed, so the
wait applies there and releases without a timestamp flow as before.
Vulnerability-alert fixes skip the wait, and so do the plugin pins: the
*plugin pins* rule sets the age to `null`, because those tags are this
organisation's own releases and the gate, not their age, vouches for them.

The `hegemony-*` requirements in `pyproject.toml` are one-minor windows,
`hegemony-<pkg>>=X.Y.Z,<X.(Y+1).0`. uv resolves them from PyPI, and
`uv.lock` records the version it chose; a separate check has to notice a pin
moving past the range, and that the lock took each package at exactly the
pinned version (a re-lock could otherwise pick a newer patch than the pinned
release names). A `hegemony-*`
package whose source is a path inside this repository (the registry extension,
`extensions/registry`) has no pin: its range is checked against the version in
its own `pyproject.toml` instead, and a name that neither a pinned sibling nor
this repository ships is an error.
`scripts/release/sync-plugin-floors.py` closes that gap:

- `--check` (part of `task release:manifest:check`, run by CI on every pull
  request) fails when a pinned version falls outside its declared range, or
  when a range is not a one-minor window. A patch release of a plugin lands
  green; a Renovate bump onto a new minor lands red, visibly, with the fix
  named in the failure and in the pull request body.
- `task release:floors:sync` moves every floor to the pinned version, sets the
  window above it, and runs `uv lock` holding each plugin package to its pinned
  version (the lockfile records the requirement strings too, and a plain
  `uv lock` would keep a newer patch release the window still admits). Commit `pyproject.toml` and `uv.lock` on the Renovate branch.

uv itself is pinned twice: the API, worker and scheduler Dockerfiles copy
`ghcr.io/astral-sh/uv:<version>`, and every `astral-sh/setup-uv` step in the
workflows, `release.yml` and `docker-publish.yml` included, installs uv by its
`version:` input. Both must name the same version, so `uv sync --frozen` in
CI runs the resolver that builds the released images.
`tests/deploy/test_uv_ci_parity.py` fails when they differ. Renovate's *uv*
rule groups both into one pull request. ghcr.io tags carry no release time, so
the Dockerfile side can arrive a week before the workflow side; the test keeps
that pull request red until both have moved.

### Bumping a plugin pin in one command

`task release:pins:bump` does a whole pin bump for one plugin repository. It
joins the scripts above, so a new plugin release no longer needs a list of hand
steps:

```bash
task release:pins:bump -- hegemony-step-plugins             # the latest release tag
task release:pins:bump -- hegemony-step-plugins v0.56.0     # a named release
task release:pins:bump -- hegemony-step-plugins --dry-run   # check and show the plan only
```

In order, it:

1. Resolves the tag to a commit with `git ls-remote` (the newest `vX.Y.Z` tag
   when none is given), and checks every sibling checkout.
2. Writes the pin in `.github/plugin-pins.json`.
3. Moves `../<repo>` to that commit, detached. A missing checkout is cloned
   from its public URL. Another sibling that is not at its own pin is moved to
   it too, because `uv lock` and the checks read every sibling (a Renovate
   branch moves several pins at once).
4. Moves the version floors in `pyproject.toml`
   (`scripts/release/sync-plugin-floors.py`).
5. Refreshes `uv.lock` to exactly the released versions on PyPI and installs
   from it (`uv lock --upgrade-package <name>==<version>` for every package of
   every pinned release, then `uv sync --frozen --all-extras`). Every pin, not
   only the bumped one, because the floor sync refreshes them all and a
   Renovate branch moves several at once; a wheel the release just added is
   held to its version too. A plain
   `uv lock` would keep, or pick, whatever patch release fits the floor, and
   `release:manifest:check` accepts only the pinned one. The plugin release
   must already be on PyPI; its release workflow publishes it there.
   Right after the lock it refreshes the licence map `THIRD-PARTY-LICENSES.json`
   (`scripts/generate-python-licenses.py`, which asks PyPI). The map is keyed by
   `name==version`, so every bump changes it.
6. Regenerates the step-handler fixture and the generated docs
   (`scripts/dump-step-handler-types.py`, `scripts/generate-docs.py`).
7. Runs the checks CI runs: `release:manifest:check`, `release:lock:check`,
   `docs:verify-fixtures`, `docs:verify-sync` and `licenses:python:verify`.

It stops at the first step that fails, says which step and why, and shows what
it had already changed. The licence map is the exception: a failed refresh or
`licenses:python:verify` is listed under *Needs a human* and the bump goes on. Fix the cause and run the same command again. The
command is safe to repeat: at the pinned tag it only re-runs the generators and
the checks.

Safety rules:

- It refuses to move a sibling checkout that has uncommitted or untracked
  files. A dirty checkout that does not need to move is left alone.
- It never commits or pushes. In a plugin repository it only clones, fetches
  a tag and checks out a commit.

At the end it prints a summary: the old and new pin, how many floors moved,
the handlers the release added or removed, and the changed files. Under
*Needs a human* it lists what it cannot decide:

- **A new wheel.** Whether the images install it is a decision. The summary
  says when its requirement lines in `pyproject.toml` are missing; declaring
  it is all the wiring there is, since the images install it from PyPI. Add
  them, run the command again, then `task licenses:python` to add the wheel to
  the licence map. A package the release removed is listed the same way.
  Wheels are counted against the pin as it was before the bump. On a Renovate
  branch, or on a re-run after a failed step, the pins file already holds the
  new commit, so the command looks further back: the pin at `HEAD`, the commit
  the sibling checkout was at, then the pin where the branch left `main`. The
  plan line *new or removed wheels: compared with ...* shows which one it used.
- **Handler-list tests.** `tests/worker/handlers/test_config_models.py`
  needs a hand-written example config for every handler id, and
  `tests/core/test_step_sdk_contract.py` imports each step wheel by name. The
  summary names the ids the first one is missing or still lists, and points at
  the second when handlers change. `tests/api/test_step_handler_types.py` reads
  its expected handlers from the regenerated fixture, so it needs no edit.
- **The licence map.** When PyPI could not be read for a package, the map
  records no licence for it; run `task licenses:python` again later. When
  `licenses:python:verify` fails, most often because a reviewed licence in
  `scripts/generate-python-licenses.py` is keyed to the old version, re-read
  the new version's licence files, update the entry and refresh the map.

Then run the tests the summary suggests, review the diff, and commit it as one
change, for example `build(deps): pin step plugins 0.56.0`. When the bump
brings a security fix, use `fix(deps)` instead (see
[Dependency updates that fix a vulnerability](#dependency-updates-that-fix-a-vulnerability)). A changed
`THIRD-PARTY-LICENSES.json` makes the docs freshness check ask for
`docs/development/sbom.md`; when the bump only moves versions, add a
`Docs-Not-Needed: <reason>` trailer instead, and the summary says so. On a Renovate
*plugin pins* branch, run the command once for each repository whose pin moved.

The tag lookup uses `SIBLING_REPOS_TOKEN` or `GITHUB_TOKEN` when one is set,
like `release:manifest:build`. The plugin repositories are public, so no token
is needed.

## Release Candidates

`.releaserc.json` lists `next` as a pre-release branch (`prerelease: "rc"`). A
release dispatched on it publishes `X.Y.Z-rc.N`: a GitHub pre-release, never
marked Latest, with images tagged `:X.Y.Z-rc.N` and `:<sha>` (never `:X.Y` or
`:latest`).
The demo is not notified; only a release from `main` notifies it.

The `repo-next` ruleset ([`next.json`](../../.github/rulesets/next.json))
protects `next` like `main`: pull requests only, merged as merge commits, with
`CI` and `DCO` required. CI and the Semgrep scan run on pull requests into
`next` and on every push to it, as on `main`.

### The `next` lifecycle

`next` is long-lived but used only for a candidate round: most of the time it
sits idle, and everyday work goes into `main`. Its ruleset forbids deleting
it, so it is not recreated for each round; it is brought up to date instead.
Every move between the two branches is a pull request merged as a **merge
commit** (the only method both rulesets allow), so each branch holds the
other's commits and tags.

1. **Start a round: bring `next` up to `main`.** Open a pull request from
   `main` into `next` and merge it. Do this before every round, even when you
   think nothing changed on `main`.
2. **Work in the round:** the pull requests meant for that release (features
   and the fixes the candidates turn up) target `next`. Changes that should not
   wait for the round, urgent fixes above all, still go to `main` and can be
   released from it at any time; step 1 of the next round brings them over.
3. **Cut candidates:** `task release:run -- next` publishes `X.Y.Z-rc.N`, and
   each fix merged into `next` plus another run gives the next `N`.
4. **Promote:** when a candidate is good, open a pull request from `next`
   into `main`, merge it, and run `task release:run` on `main`. It publishes
   `X.Y.Z` from the same commits.
5. **End the round: bring `next` up to `main` again.** Merge `main` into
   `next`, so `next` holds the `vX.Y.Z` tag and the release commit. Then leave
   it until the next round.

Why steps 1 and 5 matter: semantic-release takes the next version from the
release tags it can reach from the branch it releases. A `next` that has not
seen a release made on `main` (a `1.0.1` hotfix, say) either repeats a
number already used or makes semantic-release refuse to release, so always
bring `next` up to `main` before releasing from it.

Renovate and Dependabot open their pull requests against `main`, the default
branch; updates merged during a round reach `next` at its next sync.

The first public release, 1.0.0, follows this path: `1.0.0-rc.N` from `next`,
then `1.0.0` from `main`. Until then `main` holds only the first commit, so
every change for 1.0.0 targets `next`.

### Reserved tag names and the `v1.0.0-rc.23` marker

The organisation requires release immutability. GitHub then reserves the tag
of every immutable release for good, even after the release or its repository
is gone, and the reservation goes with the repository's name: the private
predecessor of this repository published `v1.0.0-rc.1` to `v1.0.0-rc.22` as
`hegemony-sh/hegemony`, so those tags cannot be created here. A push of one is
refused with "Cannot create ref due to creations being restricted", whatever
the rulesets say.

So the candidates of this repository start at `1.0.0-rc.24`. semantic-release
continues from the highest candidate it finds on `next`, and counts a
candidate tag only when a git note says which channel it was released on. The
tag `v1.0.0-rc.23` on the first commit, with the note
`refs/notes/semantic-release-v1.0.0-rc.23` reading `{"channels":["next"]}`,
is that starting point. It has no GitHub release and no images. Do not delete
the tag or the note: without them the next candidate would be `1.0.0-rc.1`
again, and its push would fail. The final `v1.0.0` was never used before this
repository released it.

`v2.0.0-rc.1` is reserved in the same way. It was released by mistake on
2026-12-25, from commits that break nothing, and withdrawn: its release and
tag are deleted, so that `next` continues with `1.1.0-rc.N`. The first real
candidate of 2.0.0 would be numbered `2.0.0-rc.1` again, and its push would
fail. Before that release, put a marker tag `v2.0.0-rc.2` on a commit `next`
already holds, with the note `refs/notes/semantic-release-v2.0.0-rc.2` reading
`{"channels":["next"]}`; the candidates then start at `2.0.0-rc.3`. Do not add
the marker earlier: `next` would leave 1.x at its next release.

## Urgent Fixes

An urgent fix takes the same path as any other change, followed by a release:

1. Branch from `main`: `git switch -c fix/description origin/main`
2. Commit in conventional format: `fix(api): description`
3. Open a pull request into `main` and merge it.
4. Start the release on `main` (`task release:run`).

## Long-Term Support Lines

[`SECURITY.md`](../../SECURITY.md#supported-versions) publishes the support
period: one major version a year becomes a long-term-support (LTS) line and
receives security fixes for five years from its first release. While that
major is the newest, its fixes release from `main` like any other. Once the
next major is out, they release from the line's maintenance branch, `N.x`
(`3.x` for major 3): `.releaserc.json` lists `+([0-9]).x` as semantic-release
maintenance branches, and `release.yml` can be dispatched on them.

### Create the maintenance branch

Cut `N.x` from the major's last release tag after the next major has been
released, and protect it (see [Recommended Branch
Protection](#recommended-branch-protection)):

```bash
git fetch origin --tags
git switch -c 3.x v3.4.2
git push -u origin 3.x
```

- **The tag must already support maintenance releases.** A workflow runs as
  it is in the branch or tag that triggers it, so a tag older than this
  support has a `.releaserc.json` that does not release from `N.x`, a
  `release.yml` that cannot be dispatched there, and a `docker-publish.yml`
  that would move `latest`.
- **Creating the branch releases nothing.** No push starts a release, and
  until a fix lands there is no commit since the tag to release.
- **The branches use the default channel** (`"channel": false` in
  `.releaserc.json`). Otherwise semantic-release gives each maintenance branch
  a channel of its own and, on the first run on a new branch, adds the tag's
  existing release to that channel, which runs that release's success step
  again. Here that step reports a new release, which can start a second
  publish of that version's images.

### Land a security fix

A fix that reaches one supported version before the others tells everyone
where to look, so all affected versions are prepared before any is released:

1. Open a draft security advisory and list every supported version the
   vulnerability affects: the newest major and each LTS line.
2. Prepare and review the fix for each affected branch in private, in the
   advisory's temporary private fork: a fix into `main` when the newest
   major is affected, and a backport into each affected `N.x`. Run each
   branch's checks before you merge it.
3. Merge them together, then start a release on each affected branch:
   `main` as for an [urgent fix](#urgent-fixes), each `N.x` as described
   below.
4. Publish the advisory once every affected version has its release, with the
   fixed version for each line.

When only older lines are affected, because the code is gone from the newest
major or was already fixed there, fix only those `N.x` lines; nothing lands on
`main`.

A backport is a pull request into `N.x`, where CI and the Semgrep scan run as
on `main`:

```bash
git fetch origin
git switch -c backport/3.x/fix-description origin/3.x
git cherry-pick -x -s <fix commit>
git push -u origin backport/3.x/fix-description
gh pr create --base 3.x --title "fix(api): description"
```

An LTS line takes three kinds of change, and nothing else:

- **The security fix**, and what it needs to work, such as a dependency
  update it requires.
- **A repair that keeps the line buildable and releasable**, such as a
  replacement for a retired base image, action or build tool.
- **A fix for a regression that a security fix caused.**

Use `fix(...)` commits for anything that changes what ships, so that the
release is a patch release, and `ci(...)` or `build(...)` for repairs that do
not, which release nothing on their own. Merge without squashing, or make the
pull request title a `fix(...)` subject. semantic-release refuses a breaking
change on `N.x` but would release a `feat` commit as a minor version, which
the policy rules out, so review does.

When the fix is in a plugin repository, that repository releases it first and
the pin on `N.x` moves to the new release tag, as on `main`: the release gate
runs on `N.x` too.

### What a maintenance release publishes

A release dispatched on `N.x` runs the same release job as on `main`: the release gate, the
version bump, `CHANGELOG.md`, the bills of materials, the tag, the GitHub
release with `hegemony-release.json`, and `docker-publish.yml`. What it leaves
alone is what belongs to the newest release:

| | Release from `main` | Release from `N.x` |
| --- | --- | --- |
| Tag `vX.Y.Z`, GitHub release, `hegemony-release.json` | Yes | Yes |
| Image tags `:X.Y.Z`, `:X.Y` and the commit SHA | Yes | Yes |
| Image tag `:latest` | Yes | No: a tag gets it only if no higher release tag exists when its image is promoted |
| GitHub's "Latest" release mark | Yes | No: `@semantic-release/github` publishes it with `make_latest` set to `false` |
| `platform-release` dispatch to the demo | Yes | No |

### Before naming the first LTS line

No LTS line is named yet. `1.x` is the intended first one: it is confirmed,
and its dates are added to [`SECURITY.md`](../../SECURITY.md#long-term-support-lines),
once the conditions tracked in [`TODO.md`](../../TODO.md#releases) hold, at the
latest before 2.0.0. Its `1.x` branch is cut from the last 1.y tag when 2.0.0
is released (see [Create the maintenance branch](#create-the-maintenance-branch)).

Whether the support period meets the Cyber Resilience Act is a separate
question from these mechanics.

## Version Determination

semantic-release uses [Conventional Commits](https://www.conventionalcommits.org/):

| Commit prefix | Version bump | Example |
|---|---|---|
| `fix(...)` | PATCH (1.0.1 → 1.0.2) | `fix(api): handle null device` |
| `feat(...)` | MINOR (1.0.1 → 1.1.0) | `feat(ui): add device filter` |
| `!` before the colon, on any type, or a `BREAKING CHANGE:` footer | MAJOR (1.0.1 → 2.0.0) | `feat(api)!: rename endpoint` |

A change that breaks an interface the [Compatibility and Deprecation
Policy](../operations/compatibility-policy.md) covers needs a major version,
and must have been deprecated first, as that page describes.

### Dependency updates that fix a vulnerability

`build(deps)` and `chore(deps)` release nothing on their own. That suits a
routine update, but a security fix committed that way waits until something
else causes a release. So an update that fixes a vulnerability in what ships
(a plugin pin, a package or a base image) is a `fix(deps)` commit:

```text
fix(deps): pin step plugins 0.73.1 for CVE-YYYY-NNNNN
```

Renovate and Dependabot write `chore(deps)` and `build(deps)` for these too,
so reword the commit on their branch before you merge it. An update that
ships nothing, such as a workflow action or a development dependency, keeps
its usual type.

## Docker Images (GHCR)

Images are published to GitHub Container Registry:

```text
ghcr.io/hegemony-sh/hegemony/api
ghcr.io/hegemony-sh/hegemony/worker
ghcr.io/hegemony-sh/hegemony/scheduler
ghcr.io/hegemony-sh/hegemony/ui
ghcr.io/hegemony-sh/hegemony/egress-nflog
```

### Tags

- `:latest` — the newest release, decided when the scanned image is
  promoted: a release tag gets it only if no higher `vX.Y.Z` tag exists then.
  So neither a release from an LTS line nor an older release that finishes
  after a newer one was tagged moves it. If the newer release's images fail
  to publish, `:latest` stays on the older one until they do.
- `:X.Y.Z` — specific release version (e.g., `:1.0.1`)
- `:X.Y.Z-rc.N` — a release candidate from `next` (e.g., `:1.0.0-rc.1`); it
  never gets `:X.Y` or `:latest`
- `:X.Y` — latest patch within minor (e.g., `:1.0`)
- `:<sha>` — specific commit SHA

### Pull a specific version

```bash
docker pull ghcr.io/hegemony-sh/hegemony/api:1.0.1
docker pull ghcr.io/hegemony-sh/hegemony/worker:1.0.1
docker pull ghcr.io/hegemony-sh/hegemony/scheduler:1.0.1
docker pull ghcr.io/hegemony-sh/hegemony/ui:1.0.1
docker pull ghcr.io/hegemony-sh/hegemony/egress-nflog:1.0.1
```

### Which version is running

The release number lives in `packages/core/version.py`, which
`scripts/bump-version.sh` rewrites on every release along with
`pyproject.toml` and `apps/ui/package.json`. The publish workflow also stamps
each image with the commit it was built from and the build time, as the build
arguments `HEGEMONY_BUILD_COMMIT` and `HEGEMONY_BUILD_DATE` (the same values as
the image's `org.opencontainers.image.revision` and `.created` labels). Images
built locally, and processes run outside an image, report both as `unknown`.
Each published image is also labelled with its own title, `hegemony-<image>`,
and the licence `AGPL-3.0-or-later`.

Where to read it:

- **Web UI** — the bottom of the user menu shows the release and build of the
  API. When the browser holds a UI bundle from another build (a tab left open
  across an upgrade), the menu says so and offers a reload.
- **API** — `GET /system/version` returns `version`, `commit` and
  `build_date`. Any signed-in caller may read it; anonymous callers get 401,
  because a version number tells an outsider which known vulnerabilities apply.
- **Logs** — the API, worker and scheduler log `hegemony_version`,
  `build_commit` and `build_date` in their start-up line.
- **Traces** — every span carries `service.version`.

### Provenance and signature verification

An image released with signing on carries two pieces of evidence, both bound
to its digest rather than to a tag: signed SLSA build provenance, kept with
the repository's attestations and in the registry beside the image, and a
keyless Sigstore signature made with cosign. `docker-publish.yml` adds them
after the Trivy scan passes and before the image is tagged. Signing is
switched by the `SIGN_IMAGES` repository variable: once it is `true`, every
image the workflow publishes is signed and attested. Images released before
it was set carry neither, and both checks below fail for them.

`docker-publish.yml` runs as it is in the tag it is started on. Started by
hand on a tag cut before signing existed, it runs that tag's older workflow,
which publishes unsigned images and moves `latest`. So once signing is on, do
not re-run the publish for such a tag: release a new patch version instead.

Check the provenance with the GitHub CLI, naming the release tag the image
was built from. Image tags drop the `v` of the release tag: image `:1.0.1` is
built from tag `v1.0.1`.

```bash
gh attestation verify oci://ghcr.io/hegemony-sh/hegemony/api:1.0.1 \
  --repo hegemony-sh/hegemony \
  --signer-workflow hegemony-sh/hegemony/.github/workflows/docker-publish.yml \
  --source-ref refs/tags/v1.0.1
```

Check the signature with cosign 3 or later; the workflow signs with cosign
3.0.6, the version its pinned `sigstore/cosign-installer` installs. The
signing certificate names the workflow and the tag it ran for, and GitHub
Actions as the token issuer:

```bash
cosign verify ghcr.io/hegemony-sh/hegemony/api:1.0.1 \
  --certificate-identity https://github.com/hegemony-sh/hegemony/.github/workflows/docker-publish.yml@refs/tags/v1.0.1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

The same two commands check the other four images under their own names.
Both are bound to the repository path at publish time: an image published
while this repository carried another path verifies against that path
instead. The plugin repositories' release attestations follow the same rule
under their own names.

#### Release assets

Every file attached to a GitHub release (`hegemony-release.json`, the bills
of materials in `sbom/` and `sbom-README.md`) is uploaded with a Sigstore
bundle of the same name plus `.sigstore.json`. `scripts/release/sign-assets.sh`
signs them keyless with cosign in semantic-release's prepare step, after
`bump-version.sh` has written them and before the release commit, tag or
release exist, so a signing failure stops the release with nothing published.
The certificate names `release.yml` and the branch it ran for; the check below
accepts only the release branches `main`, `next` and `N.x`. Releases up to
1.0.0 carry no bundles.

Check a downloaded asset against its bundle:

```bash
cosign verify-blob --bundle hegemony-release.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/hegemony-sh/hegemony/\.github/workflows/release\.yml@refs/heads/(main|next|[0-9]+\.x)$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  hegemony-release.json
```

## Recommended Branch Protection

Branch protection for this repository is the **combination** of two layers.
GitHub enforces every ruleset that targets a branch, so a repository ruleset
can add requirements to what the organisation requires but never relax them,
and a bypass granted on one ruleset does not carry over to another.

### Organisation rulesets (the shared policy)

Two rulesets are managed at organisation scope (`hegemony-sh` → Settings →
Rules → Rulesets) and apply to this repository without anything in this
tree. Their canonical configuration belongs with the organisation's
governance material in the `hegemony-sh/.github` repository, not here; the
table below is a reference, checked against the live rulesets on 2026-11-06.

| Ruleset | Targets | Enforces |
| --- | --- | --- |
| `protect-main` (ID 21484617) | `main` | Pull requests only; one approving review, given after the last push; code-owner review; every review thread resolved; stale approvals dismissed on push; merge commits only; no deletion; no force pushes |
| `protect-release-tags` (ID 21485846) | `refs/tags/v*` | No updates, deletion or force pushes to a release tag once it exists (creating one is not restricted; see [Reserved tag names](#reserved-tag-names-and-the-v100-rc23-marker) for the tags GitHub refuses) |

Both let organisation administrators bypass them ("always");
`protect-main` also lets the `hegemony-release` App through (see
[Release pushes and bypass](#release-pushes-and-bypass)).
None of them requires a status check, and none covers the `N.x` LTS
branches.

### Repository rulesets (this repository's additions)

Kept as code under `.github/rulesets/`, in the JSON that "Export ruleset"
writes and "Import a ruleset" reads, so a change is a reviewed change, and
a workflow compares the live settings with the files every day (see
[Drift check](#drift-check)). Their names start with `repo-` so that they
cannot be mistaken for the inherited ones.

| File | Ruleset | Adds |
| --- | --- | --- |
| [`main.json`](../../.github/rulesets/main.json) | `repo-main-checks` (ID 28357453) | Required checks `CI` and `DCO`, on a branch up to date with `main`; one approving review, given after the last push; bypass for organisation administrators and the `hegemony-release` App (the release push) |
| [`lts.json`](../../.github/rulesets/lts.json) | `repo-lts` (ID 28357468) | The full policy for the `N.x` lines, bypass included, mirroring the combined policy of `main` below, because no organisation ruleset covers them |
| [`next.json`](../../.github/rulesets/next.json) | `repo-next` (ID 28357812) | The same full policy for `next`, the release-candidate branch, which no organisation ruleset covers either: pull requests with one approving review and code-owner review, merge commits only, `CI` and `DCO` required, no deletion or force pushes, and bypass for organisation administrators and the `hegemony-release` App, which the release push to `next` needs |
| [`history.json`](../../.github/rulesets/history.json) | `repo-history-guard` (ID 28516404) | No deletion and no force pushes on `main`, `next` and `N.x`, with **no** bypass for the `hegemony-release` App, only for organisation administrators. Bypass covers every rule of a ruleset, so the App, which must bypass the review and check rules above to push a release commit, would otherwise also be able to force-push or delete these branches. A release never needs either |

The files record the live rulesets in full: the id GitHub assigned at
import and the settings it filled in where the import left them out
(`allowed_merge_methods`, `dismissal_restriction`, `required_reviewers`,
`require_extra_approval_for_unattributed_changes`, `do_not_enforce_on_create`).
Those defaults are part of the enforced policy, so the drift check compares
them too.

`main.json` deliberately says nothing about pull requests
being required, code-owner review, thread resolution, merge methods, force
pushes or deletion: the organisation rulesets enforce those, and a second
copy here would be one more thing to keep in step.

The required status checks are `CI`, the aggregate job at the end of
`ci.yml` that fails when any other job of that workflow failed or was
cancelled (a job the `changes` gate skipped counts as passed), and `DCO`,
the check the DCO GitHub App posts on every pull request.

To apply a file, go to Settings → Rules → Rulesets → New ruleset → Import a
ruleset, choose the file, and create the ruleset. An import creates a new
ruleset, so to change a live one, edit it in the settings and update its
file in the same pull request (`--export` below writes the file for you);
the drift check fails until the two agree. **After importing or changing
any ruleset, run the Scorecard workflow by hand** (Actions → Scorecard → Run
workflow): a ruleset change arrives on a webhook event of its own, not
`branch_protection_rule`, so the workflow does not run on it by itself.

### Drift check

[`ruleset-drift.yml`](../../.github/workflows/ruleset-drift.yml) compares
the files with the live repository rulesets every day at 06:17 UTC, on a
push to `main` that touches them, and on a manual run (Actions →
Repository ruleset drift → Run workflow). A pull request runs only the
offline part: the checker's tests and a validation of the files. Both jobs
run on `CI_RUNNER` like the rest of CI (see [CI Runners](#ci-runners)).

The checker, [`scripts/check_ruleset_drift.py`](../../scripts/check_ruleset_drift.py),
is the one the organisation runs against its own rulesets in
`hegemony-sh/.github` (`--org hegemony-sh` there, `--repo hegemony-sh/hegemony`
here). The two copies and their tests are kept identical, so a fix made in
one repository is copied to the other. The checker reads the repository's
own rulesets through the API (GET requests only; the inherited organisation
rulesets are the organisation check's business) and compares each with its
file by id: target, conditions, rules, enforcement and bypass actors
included, response metadata and the order of GitHub's unordered lists
excluded. A changed, missing or unrecorded live ruleset fails the run and
puts a readable diff in the job summary, `recorded` being the file and
`live` the settings. The checker never changes a ruleset, and a run that
could not read the live settings fails with an error instead of reporting a
match.

Record the live rulesets with `--export`, which writes their definitions
into the files and nothing to GitHub: after an import, once GitHub has
assigned the ids and filled in the defaults the files left out, and after a
reviewed change in the settings. GitHub returns a ruleset's bypass actors
only to a requester with write access to the ruleset, and the checker
refuses to compare without them, so the token is a fine-grained personal
access token for this repository with Administration: read and write; the
checker itself only reads. With it in `REPO_RULESETS_TOKEN`:

```sh
python3 scripts/check_ruleset_drift.py --repo hegemony-sh/hegemony --export
python3 scripts/check_ruleset_drift.py --repo hegemony-sh/hegemony
```

Review the diff and commit it together with the change it records. Until a
file carries its id, the check matches it by name and reports the id to
record as a difference, so the first live run after an import fails on
purpose. The exit codes are 0 for a match (or a completed validation or
export), 1 for drift and 2 when the check could not be completed.

The workflow needs the same kind of token as a repository secret named
`REPO_RULESETS_TOKEN`; the built-in `GITHUB_TOKEN` cannot see bypass
actors. Without the secret the live comparison fails with an error naming
it instead of passing. Replace the token there when it expires or is
rotated. No credential reaches a pull request job.

### Release pushes and bypass

semantic-release pushes the release commit and tag straight to `main`, to
`next` for a release candidate, and to an `N.x` branch for a maintenance
release. It pushes as the organisation's release GitHub App,
`hegemony-release` (App ID 6012869), with a short-lived installation token
that `release.yml` mints for each run. The App has two identifiers, used in
different places: the rulesets name it by its **App ID** (6012869, as
`actor_type: Integration`), and `release.yml` mints its token with its
**Client ID** (it starts with `Iv`; the App's settings page shows both),
stored in the `RELEASE_APP_CLIENT_ID` variable. That push must clear
**every** ruleset on the branch, and bypass is granted per ruleset:

- The organisation ruleset `protect-main` lets organisation administrators
  and the release App through. The App must be on that list as well: an App
  token is stopped by `protect-main` whatever the repository rulesets say.
  The organisation rulesets are recorded, and changed, in the organisation's
  `.github` repository.
- The repository rulesets (`repo-main-checks`, `repo-next`, `repo-lts`) let
  the same two actors through, "Organization admin" and the `hegemony-release`
  App, both "Always", recorded in their files. A ruleset cannot name an
  individual user as a bypass actor, only organisation administrators,
  repository roles, teams, GitHub Apps and deploy keys. A ruleset imported
  before a bypass was in its file lacks it until the ruleset is edited (its
  page → Bypass list → add the actor → Always allow); the drift check
  reports the difference until then.
- Bypass covers every rule in a ruleset, including "no force pushes" and
  "no deletion". `repo-history-guard` repeats those two rules for `main`,
  `next` and `N.x` without the App on its bypass list, so the App can add a
  release commit but cannot rewrite or delete a release branch. If the App is
  ever installed on another repository, give that repository the same guard.
- While the move to the App is under way, `release.yml` falls back to
  `RELEASE_TOKEN`, an organisation administrator's personal access token,
  when the `RELEASE_APP_CLIENT_ID` variable is unset. Retire it once a
  release has gone through with the App: delete the secret and revoke the
  token.
- `protect-release-tags` allows creating the release tag; it blocks only
  updates and deletion of a `v*` tag that already exists.

The subsections below are the human-readable summary of the combined policy
per branch. Change them together with the files.

### `main`

Combined policy: `protect-main` (organisation) plus `repo-main-checks` and
`repo-history-guard`.

- Pull requests only, merged as merge commits; no force pushes, no deletion
- Code-owner review (`CODEOWNERS`), one approving review, every review
  thread resolved, stale approvals dismissed on push
- Required status checks: `CI`, `DCO`
- **Bypass:** organisation administrators and the `hegemony-release` App on
  `protect-main` and `repo-main-checks`, so that semantic-release can push the
  release commit and tag with the App's token. `repo-history-guard` admits
  only organisation administrators: the App's pushes are ordinary
  fast-forwards, so it never needs to force-push or delete a branch

### Release credentials

The release job reads the `RELEASE_APP_CLIENT_ID` **variable** (the App's
Client ID, not its App ID) and the secrets below. `RELEASE_APP_CLIENT_ID` and
`RELEASE_APP_PRIVATE_KEY` are organisation-level, set once and shared with
the repositories that release as the App: this one and the plugin
repositories, whose shared release workflow reads the same two. With the
variable set, `RELEASE_APP_PRIVATE_KEY` is required and the job fails early
without it; with the variable unset, the job falls back to `RELEASE_TOKEN`
for as long as that secret exists.

| Secret | Purpose | Scope |
|---|---|---|
| `RELEASE_APP_PRIVATE_KEY` | Private key of the `hegemony-release` GitHub App; `release.yml` mints a short-lived token from it for semantic-release to push past the rulesets. Organisation-level secret; its client ID is the organisation **variable** `RELEASE_APP_CLIENT_ID` | App installed only on the repositories that release with it, with `contents`, `issues` and `pull-requests: read+write`. `release.yml` requests each installation token for the releasing repository only (`repositories:` set to it), not for every repository the App is installed on |
| `RELEASE_TOKEN` | Being retired: PAT of an organisation administrator, used only while `RELEASE_APP_CLIENT_ID` is unset | `contents: read+write` |
| `DEMO_DISPATCH_TOKEN` | Token that may send `repository_dispatch` to `hegemony-demo`; absent, the dispatch is skipped with a notice | `contents: write` on the demo repo |
| `REPO_RULESETS_TOKEN` | Fine-grained PAT the [drift check](#drift-check) reads the live repository rulesets with, bypass actors included (GitHub shows them only to a writer of the ruleset) | `administration: read+write` on this repo |

> **Why not `GITHUB_TOKEN`?** GitHub Actions' built-in `GITHUB_TOKEN` cannot bypass rulesets, even with `contents: write` permission. A token whose owner is on the bypass list of the rulesets that gate a push to the branch is required. On `main`, `next` and the `N.x` lines those let through organisation administrators and the `hegemony-release` App, and nobody else. `repo-history-guard`, which only blocks force pushes and branch deletion, lets through organisation administrators alone.

### `N.x` (LTS lines)

Ruleset `repo-lts`, matching `refs/heads/*.x`. Rulesets match branch names
with fnmatch patterns, not regular expressions, so the `[0-9]+.x` that the
workflows' `branches:` filters use would not match `3.x` here. `*.x` matches
`3.x`, and any other branch whose name ends in `.x`, so do not create one.

- The same policy as `main`, written out in full in the file because no
  organisation ruleset covers these branches: pull requests only, merge
  commits, code-owner review, one approving review, every review thread
  resolved, stale approvals dismissed on push, `CI` and `DCO`, no force
  pushes
- No deletion: the branch holds the line's release history
- **Bypass:** organisation administrators and the `hegemony-release` App,
  recorded in the file, so that semantic-release can push the maintenance
  release commit and tag with the App's token

## Third-party images

Hegemony's own images are scanned before each release (docker-publish) and
every week (ci-heavy). The images a deployment runs beside them, such as
Postgres, Temporal, Caddy, OpenBao and Keycloak, are scanned by
`stack-scan.yml`:

- **What it scans.** `scripts/stack_scan_targets.py` lists every compose
  `image:` that is not ours, read by the same parser as the licence gate and
  the bills of materials, so a new service is scanned without a workflow
  change. A `${VAR:-default}` or `${VAR-default}` tag is scanned at its
  default. The digest-pinned steps of the
  [Temporal upgrade](../operations/temporal-upgrade.md) are left out: they
  run once and never change.
- **Which bytes.** Each tag is resolved first, with a pinned `crane`, to the
  manifest digest for `linux/amd64`, the platform deployments run. Trivy then
  scans `<repository>@<digest>` for that platform, so a tag that moves during
  the run cannot change what was scanned. The step summary lists the image,
  platform, digest and the number of findings for each. An image whose tag cannot
  be resolved is reported as failed and uploads nothing.
- **When.** Daily at 04:41 UTC (05:41 Prague time in winter), on every push to
  `main` that touches `deploy/compose/`, and by hand (`workflow_dispatch`).
- **What it reports.** Fixable CRITICAL and HIGH findings, the levels the
  release gate blocks on, to code scanning (Security → Code scanning), one
  category per image
  (`stack-<image>`, the image name and tag variant without the version). An
  alert opens when a finding first appears and closes on the first scan whose
  results no longer contain it. That is usually a fix landing (a new tag
  merged here, or an upstream rebuild of the same tag), but a vulnerability
  database update can also drop a finding. The category does not include the
  digest, so a rebuilt image keeps its alert history. Fixable MEDIUM findings
  open no alert; the step summary counts them per image, beside the CRITICAL
  and HIGH count. Findings never fail the job; an image that cannot be
  resolved or scanned does.
- **When an image changes category.** A new version keeps the category
  (`caddy:2.11-alpine` to `caddy:2.12-alpine`), but a new variant or a
  removed service does not (`caddy:2.11-alpine` to `caddy:2.11`). No scan
  uploads to the old category again, so its alerts stay open. Delete the old
  category's analyses, newest first; once the last one is gone, its alerts
  go with it:

  ```bash
  gh api "repos/hegemony-sh/hegemony/code-scanning/analyses?tool_name=Trivy&per_page=100" \
    --jq '.[] | select(.category == "stack-caddy-alpine/") | .id'
  gh api -X DELETE "repos/hegemony-sh/hegemony/code-scanning/analyses/<id>?confirm_delete=true"
  ```

- **How a fix arrives.** Renovate checks container images daily (the first
  package rule in `.github/renovate.json`). A new tag is proposed once its
  one-week `minimumReleaseAge` is up, with two exceptions: a registry that
  reports no release time (ghcr.io) lets a tag through at once
  (`timestamp-optional`), and a vulnerability-alert update skips the wait.
  Compose images are tag-only, so Renovate cannot see an upstream rebuild of
  the same tag, and a deployment picks one up only on its next pull.
- **Before you treat a closed alert as a deployed fix,** compare the digest
  the scan that closed it lists in its step summary with the digest of the
  image you run, for example for Postgres:

  ```bash
  docker image inspect --format '{{index .RepoDigests 0}}' postgres:15-alpine
  ```

  For a single-platform image that prints the same manifest digest the scan
  lists. For a multi-platform image it prints the index digest; find the
  `linux/amd64` entry under it with `docker buildx imagetools inspect`. Use
  the digest from the job summary, not a fresh lookup of the tag: the tag may
  have moved again since, to bytes nobody scanned.

`task security:stack-scan` runs the same scan locally and prints the findings.

## CI Runners

Every workflow that can run on our own hardware selects its runner through
the `CI_RUNNER` organization/repository variable:
`runs-on: ${{ vars.CI_RUNNER || 'ubuntu-latest' }}`. Setting it to
`self-hosted` sends those jobs to the organization's own runners (an Ubuntu
24.04 host running eight runner services); unsetting it flips every job back
to GitHub-hosted `ubuntu-latest` without a workflow change, which is the
fallback when the host is down. GitHub-hosted runners are free for a public
repository, so leaving the variable unset costs nothing.

| Workflow | Runner |
| --- | --- |
| `ci.yml` (all jobs but `flow-e2e` and `winrm-roundtrip`) | `CI_RUNNER` |
| `ci-heavy.yml` (all jobs but `flow-e2e`, docs-screenshots included) | `CI_RUNNER` |
| `ci.yml` and `ci-heavy.yml`, `flow-e2e` job | GitHub-hosted, always |
| `ci.yml`, `winrm-roundtrip` job | GitHub-hosted `windows-2025`, always: the target is the runner's own WinRM listener |
| `semgrep.yml` | `CI_RUNNER` |
| `ruleset-drift.yml` | `CI_RUNNER` |
| `stack-scan.yml` | `CI_RUNNER` |
| `docker-publish.yml` | `CI_RUNNER` |
| `release.yml`, `notify-demo` job | `CI_RUNNER` |
| `release.yml`, `release` and `notify-website` jobs | GitHub-hosted, always |
| `scorecard.yml` | GitHub-hosted, always |
| `fuzz_nightly.yml` | GitHub-hosted, always |

> **Fork pull requests.** The repository is public, so anyone can open a pull
> request from a fork, and the workflows that start on a pull request —
> `ci.yml`, `semgrep.yml` and, when they touch the files they watch,
> `ruleset-drift.yml` and `stack-scan.yml` — run the version of the file the pull request carries.
> On a self-hosted runner that is our own host. Either leave `CI_RUNNER`
> unset, so every job runs on a GitHub-hosted runner, or keep the runners and
> require approval for fork pull request workflows from all outside
> collaborators (Settings → Actions → General).

The `release` job and `scorecard.yml` are held back on purpose. Scorecard
publishes its results only from a GitHub-hosted Ubuntu runner, so it never
selects `CI_RUNNER`. While the repository is private its job is skipped:
Scorecard cannot read a private repository with the workflow token. The `release` job holds the release
credential, and on a non-ephemeral runner anything a step leaves on disk
outlives the job and is readable by every later job sharing that runner
user. It runs a handful of times a month, so the minutes it would save do not
pay for that risk. The `notify-demo` job after
it checks nothing out and keeps its dispatch token in its environment, so it
runs on `CI_RUNNER`. `fuzz_nightly.yml` runs the fuzz harnesses on whatever
input they find, which has no business on our own host, and its twelve-minute
jobs cost nothing on GitHub-hosted runners
([Fuzzing](fuzzing.md)). The `flow-e2e` job starts a whole stack under a fixed
compose project, subnet and volume name, which would clash with another run on
the shared host daemon, and a fork's pull request can start it, so it never
selects `CI_RUNNER` ([Flow end-to-end tests](flow-e2e-tests.md)).

The host must provide what the jobs assume of `ubuntu-latest`: a Docker
daemon the runner users may reach, passwordless `sudo` (the kernel egress
tests, `playwright install --with-deps chromium`), `unshare`, `iproute2`,
`iptables`, Chromium's system libraries, and the `gh` CLI (the
docs-screenshots job opens its refresh PR with it). The "Free runner disk
space" steps in ci-heavy's docker-scan job and docker-publish's
build-and-push job are gated on `runner.environment == 'github-hosted'`, so they never prune our own host.

A job that runs inside a container (`semgrep.yml`) executes as the image's
user, root for `semgrep/semgrep`, and writes into the runner's shared
workspace. Whatever it creates there stays root-owned, and the next job on
that runner cannot update a ref or delete a file under a directory root made,
so such a job must hand the workspace back to the runner's user in a final
step that runs whether the job passed or not, as `semgrep.yml` does.

Every runner on the host shares one Docker daemon, so a job that names a
container or tags an image puts the run id and attempt in the name, and
removes what it made when it ends. Otherwise a concurrent run could reuse the
name: `ci.yml`'s object store gateway would clash with another, and its
`ui-image-headers` job could check an image another run built.
`scripts/check-pq-tls.py`, run by `ci.yml`'s `pq-tls-proxy` job and the
weekly image scan, names its containers and network at random for each run,
for the same reason. `scripts/check-openbao-tls-lifecycle.py`, run by the
`openbao-tls-lifecycle` job, names its compose project at random and gives the
OpenBao network a random subnet, since the overlay's default subnet would clash
with a stack already running on the host.

The runners share the host's CPU as well, and that is what sets the pace of
`ci.yml`'s Playwright job (`e2e-ui`). Its four browser workers finish the
whole suite in about 10 minutes on four idle cores; on a busy host the same
run takes 16-19 minutes, and the load-sensitive specs
(`e2e/container-handler.spec.ts` above all) start needing their retries. The
job is not sharded for that reason. Three `--shard` jobs did finish in about
10 minutes, but they tripled the browser load on the host, and one shard ran
out of retries. Give the host more cores or fewer runner services before
sharding again.

## Taskfile Commands

| Command | Description |
|---|---|
| `task release:run [-- N.x]` | Start the Release workflow on `main`, or on the named LTS line |
| `task release:verify-version-sync` | Verify package, runtime, OpenAPI, and UI version metadata are in sync |
| `task release:manifest:check` | Verify the plugin pins, sibling checkouts and `pyproject.toml` version floors are consistent, and that `uv.lock` takes every plugin package from PyPI at its pinned version (what CI runs on every PR) |
| `task release:lock:check` | Verify `uv.lock` matches `pyproject.toml` (what CI runs on every PR) |
| `task release:plugins:wheels` | Verify every pinned plugin dependency has a wheel for the images' Python (needs the sibling checkouts and the package index; what CI's License Compliance job and the release gate run) |
| `task release:manifest:build` | Build `hegemony-release.json` against the plugin release tags (strict; what the release runs) |
| `task release:floors:sync` | Move the `hegemony-*` version floors to the pinned plugin versions and refresh `uv.lock` |
| `task release:pins:bump -- <repo> [vX.Y.Z] [--dry-run]` | Move one plugin pin to a release tag and refresh everything derived from it: sibling checkout, floors, `uv.lock`, step-handler fixture, generated docs, then the CI checks (see [Bumping a plugin pin in one command](#bumping-a-plugin-pin-in-one-command)) |
