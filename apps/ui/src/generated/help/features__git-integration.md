<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/git-integration.md (transformed for the in-app Help drawer).
-->

# Git Integration

## Overview

Git Integration lets you connect Hegemony flows to a Git repository so that
flow definitions and their attachments are version-controlled externally. You
can push local changes to Git, pull remote changes into Hegemony, and have
commits pushed to Git automatically in synced mode.

The name you give a registered repository follows the platform's
[object name rules](../glossary.md#object-name); it is a label for the
Hegemony record, independent of the remote's own name.

## Quick Start

### 1. Register a Git Repository

1. Open **Git Repositories** in the sidebar.
2. Click **Add Repository**.
3. Provide:
   - **Name** — a human-readable label.
   - **Repository URL** — HTTPS (`https://…`) or SSH (`git@…`).
   - **Branch** — e.g. `main`.
   - **Authentication** — *HTTPS token* or *SSH key*, given as a Secret
     Reference such as
     `{{ secret('vault://orgs/acme/secrets/git/token') }}`. Only a
     `{{ secret('…') }}` reference is accepted: a plaintext token or key is
     refused with `422`, on save and on import. `env()` and `file()` are
     refused too: the API resolves these refs and sends the result to the
     remote, so they may not read the platform's own credentials. See
     [Plaintext values saved earlier](secrets.md#plaintext-values-saved-earlier).
4. Click **Create Repository**.
5. On the repository's page, click **Test** to verify access.

### 2. Link a Flow to Git

1. Open the flow in the editor and switch to its **Git** tab.
2. Set the **Mode** (see [Sync Modes](#sync-modes)), the **Git repository**,
   the **Flow path** (a default is suggested from the flow's name) and,
   optionally, the **Branch** (the repository's branch when empty).
3. Click **Save Git integration**. The flow is now linked: **Pull** is
   available, and in synced mode **Push**, which writes the committed version
   in the "exploded" YAML format.

Linking does not export the flow's content by itself; the first **Push** (or
commit, see [Automatic push on commit](#automatic-push-on-commit-synced-mode))
writes it.

## Sync Modes

Each linked flow has a **sync mode** that controls how changes flow between
Hegemony and Git.

| Mode | Direction | Description |
|------|-----------|-------------|
| `synced` | Bidirectional | Changes are pushed to Git on commit and can be pulled back. The default for newly linked flows. |
| `readonly` | Git → Hegemony only | The flow is read from Git. Local edits are blocked by the UI (pull-only). |
| `detached` | None | The linkage metadata is preserved but no automatic sync occurs. Useful for temporarily pausing sync. |

### Changing Sync Mode

In the flow editor, open the **Git** tab, select a different **Mode** from the
dropdown and click **Save Git integration**. The change takes effect immediately.

## Pull Sync (Git → Hegemony)

A **pull** reads the flow definition and attachments from the linked Git path and
updates the Hegemony draft.

### Per-flow pull

- The flow's **Git** tab → **Pull**.
- If the local draft has unsaved changes that conflict with the remote, the
  pull is refused with a **dirty-draft conflict** (`409`) and changes nothing.
  Through the API, `force: true` (or `conflict_policy: force`) overwrites the
  draft instead.

### Repository-wide pull

- **Git Repositories** → select a repo → **Sync**.
- Pulls all linked flows in that repository. A summary shows how many flows were
  updated, skipped, or had conflicts.
- Sync only reads flow definitions for flows linked to the repository; detached
  flows are skipped. With no such flows it has nothing to do. It is not the way
  to update what **Browse** shows; use **Refresh** there (see
  [Browsing a repository](#browsing-a-repository)).

### Container host-access options

Container steps' host-access options (`privileged`, `attach_docker_socket`,
`network_mode`, `pid_mode` and `extra_mounts`) may only be saved by an admin,
and a pull holds to the same rule. A pull run by an admin applies them as the
repository has them. Any other pull, including the one a run starts for a
stale flow, may bring back the options a step already holds in Hegemony, but
fails if the repository adds one or changes its value, or changes what a step
holding one runs: its handler, settings or files, or, when it mounts other
steps' artifacts or outputs, the steps before it. The failed pull's history
entry names the step and what changed; an admin can then save them in
Hegemony or run the pull. Configuration Exchange imports hold to the same
rule; see [Configuration Exchange](../guides/configuration-exchange.md).

The flow attachments such a step mounts (all of them unless its
**Attachments** selection names some) are part of what it runs, so the same
rule covers them. So are the attachments the steps before it mount when it
mounts their artifacts or outputs, which `container.run` does unless it names
its own. Only an admin may add, change, rename or delete them, on
the attachment endpoints, in a pull or an import, or publish them with
**Commit** when they differ from the committed version. Anyone else gets
`403`, or a failed pull or import item, naming the step and the files.
An automatic commit holds to the same rule: when a pull or import by anyone
else would publish a draft whose mounted attachments differ from the
committed version, the flow is left uncommitted for an admin to commit. The
pull's history entry lists the steps under `auto_commit_needs_admin`, and an
import reports a warning.

## Push Sync (Hegemony → Git)

A **push** writes the current committed flow version to Git in exploded format.

### Manual push

- The flow's **Git** tab → **Push** (synced mode only).
- If the remote branch has advanced since the last known commit (`stale-remote`),
  Hegemony reports a conflict (`409`). Through the API, the request can be
  retried with `force: true` to overwrite the remote; otherwise pull first to
  reconcile.

### Automatic push on commit (synced mode)

When a flow with `sync_mode = synced` and **Automatically push committed flow
changes** (`auto_commit`, on by default) is committed through the UI or API, an
**async push** is enqueued automatically. The push runs in the background via the
API's sync dispatcher.

## Sync History

Every pull or push operation creates a **sync history** record. View it:

- **Per flow**: the flow's **Git** tab → **Sync History**.
- **Per repository**: Git Repositories → select a repo → **Sync History**.

Each entry shows: direction (pull/push), status
(queued/running/succeeded/skipped/conflict/failed),
trigger source, timestamps, commit SHA, and error detail if failed.

Every finished pull or push is also written to the
[audit log](audit-log.md) as `entity.git_pulled` or `entity.git_pushed` on the
flow, whatever the outcome: one that changed the draft, one skipped as already
up to date, one refused because the draft had unsaved changes, and one that
failed are all recorded. The entry carries the commit identifiers, the sync
status, and the trigger, so where a flow's definition came from can be answered
after the fact. It is written independently of the request, so an operation that
raised is recorded too.

The repository's own page also carries a **History** card listing the most
recent audit entries about the repository row itself, separate from the sync
history above: who registered it, who changed its branch or credentials, and
who removed it. It appears only for callers who may read the audit log.

## Browsing a repository

**Git Repositories** → select a repo → **Browse** shows the files on
the repository's branch, whoever wrote them: Hegemony's own pushes, a flow step
that runs `git push`, or a person.

Browse reads from a copy of the branch that the API keeps on disk, and fetches
from the remote again when that copy is more than five minutes old. A commit
pushed in the meantime is not shown until then. **Refresh** fetches the branch
now. The short commit ID next to the branch name is the commit being shown.

## Pinned run sources

A step can name folders from a registered Git repository in a `sources` list,
in its config or its params:

```yaml
sources:
  - kind: git
    repository: network-playbooks   # the repository's name in Hegemony
    ref: main                       # branch, tag or commit; default branch if left out
    path: ansible/site              # folder in the repository; whole tree if left out
```

A source can also be a file-repository folder or file (`kind: file`),
copied into the container or taken by download link; see
[Files in step containers](file-repositories.md#files-in-step-containers-run-sources).

When a run starts, the API resolves every such source once, before the run is
created. Each branch or tag resolves to one commit, and every step in the run
gets that same commit, even if the branch moves while the run is going. The
API fetches only that commit (Git protocol v2, depth 1), packs the folder as a
tar archive and stores it in object storage under `run-sources/<run id>/`. The
run's event log records each source with its commit ID.

- The repository is looked up by name in the run's organization, then in the
  flow's organization for a shared flow.
- The run is not created if a source is wrong: an unknown repository, ref or
  path, a path with `..`, a path over 1024 characters, or a template in any
  field fails the request with 400. A folder larger than
  `HEGEMONY_RUN_SOURCE_MAX_BYTES` (256 MiB by default) fails with 413, checked
  from the commit's file sizes before anything is written. Credentials that
  cannot be resolved or a Git remote that fails answer 502, and a run with
  sources fails with 503 when object storage is not configured.
- Sources are pinned before the flow's run limits are checked, so a slow Git
  remote never holds the lock those limits take. A run that is then refused,
  or fails before it is saved, has its stored archives removed.
- Only regular files and folders go into the archive. Symlinks and special
  files are left out, and file owners are reset.
- Workers never talk to the Git remote. They list a run's sources from
  `/internal/runs/{run_id}/sources` and download each archive from
  `/internal/runs/{run_id}/sources/{source_id}/archive`, which also sends the
  archive's SHA-256; the worker checks it and discards a download that does
  not match or comes without it. While object storage is unreachable the
  download answers 503, which the worker retries.
- Deleting a run permanently also deletes its stored archives.

### Sources in the editor and on the run page

`container.run`, `container.build`, `ansible.playbook`, `tf.plan`,
`tf.apply` and `git.commit` take a **Sources** field under the step's advanced options. Each
row is a **Git** or a **File Repository** source
([file sources](file-repositories.md#files-in-step-containers-run-sources)). A Git
row picks a registered repository and takes an optional ref, folder and mount;
the step finds the folder read-only at the mount, or at
`/sources/<repository>` when the mount is left blank. A repository the step
names that the list no longer has (deleted, or not shared with your
organization) stays in its row, marked "not found", so it is not dropped
silently. A run that uses it is refused when it starts.

A step type of your own plugin takes sources when its `config_schema` gives the
`sources` setting `"x_widget": "git-sources"`; the step SDK's `stage_sources`
then gets the pinned files. Without that marker the setting is the step's own:
the platform neither reads nor checks it, so a step type that used the name
before 1.1 works as it did.

The run page lists a run's pinned sources under **Sources** in its header:
repository, folder, the ref the step named and the short commit ID it was
pinned to, with the file count. The same list is
`GET /runs/{run_id}/sources`, readable by anyone who can read the run
(`run:view`).

## Exploded Format

Hegemony stores flows in Git as a directory tree ("exploded format"):

```text
<path_prefix>/<flow_slug>/
  flow.yaml            # Flow metadata + graph definition
  attachments/
    config-template.j2 # Flow attachments (by filename)
    validation.py
```

`flow.yaml` carries the flow's name, description, tags, whether it is pinned,
whether it accepts [manual runs](manual-run-control.md), and its graph
definition. Those three travel outward only: a push writes them into the file,
and a pull leaves the local ones as they are - the same treatment the name and
description get, because how a flow list is grouped and ordered, and who may
start the flow by hand, are local decisions rather than something the
repository dictates. The manual-run switch is written only when it is off, so a
flow nobody restricted exports the file it exported before the switch existed.
A bundle importing a flow that does not exist here yet does honour what the
bundle says, which is how a deployment can arrive with its library flows
already closed.

Step tags are part of the graph definition and travel both ways: each step
carries its `tags` map, and the conventional `phase` and `kind` are entries
of that map, not fields of the step. `flow.yaml` files written by earlier
Hegemony versions put `phase:` and `kind:` (or a `labels:` map) on their
steps; a pull upgrades them into `tags` - an explicit `tags` entry wins, then
`labels`, then `phase`/`kind`, and the old keys are dropped - the same way it
promotes the old `ui` sub-dict and sheds edge ids, and the next push writes
the current shape. The upgraded map is held to the same rules the editor
applies (at most 12 tags, identifier keys, printable values): a file whose step
breaks them is refused at pull time, naming the step, rather than imported and
failed at its first run. Only the pull and bundle importers do this upgrade; a
step sent to the API with `phase`, `kind` or `labels` as a field is refused.
The comparison that decides whether a pull changed anything is made in the
upgraded shape, so a file still written the old way reads as unchanged against
the live flow it describes - it does not show up as a definition change, or an
auto-committed version, on every pull.

This layout is human-readable, diff-friendly, and lets you edit flows directly
in your IDE or through Git workflows (PRs, code review, CI).

## Async Push Dispatcher

The API runs a background **dispatcher loop** that processes queued push
operations. This ensures pushes don't block the user's commit action. If a push
fails it is marked `failed` in sync history and can be retried from the UI.

## Security Notes

- **Who can sync**: linking a flow, pulling, pushing and detaching need the
  `editor` role (or `admin`), as do managing and syncing repositories. An
  operator sees a flow's Git link and history but no **Pull** or **Push**
  buttons. See the [permissions reference](../reference/rbac.md).
- **Credentials** are stored as Secret References and resolved just-in-time,
  confined to the repository's own organization. They are never logged or
  exposed in API responses, and `env()`/`file()` refs are refused (see
  [Platform-only references](secrets.md#platform-only-references-env-and-file)).
- **URL validation**: only `https://` and `git@` URLs are accepted.
  Private/loopback addresses are rejected to prevent SSRF, unless the
  repository's **Insecure remotes** setting (`allow_insecure_url`) allows
  them, which also permits `http://` for that repository only.
- **Path traversal**: the exploded format reader and writer reject paths that
  escape the repository root, a flow directory reached through a symlink, and
  an `attachments` folder that is a symlink or not a directory. Symlinks inside
  `attachments/` are skipped on pull. Git checks repository symlinks out as
  plain files holding the link text, so they never point anywhere on the
  server.
- **Size limits on pull**: `flow.yaml` may be up to 4 MiB, each attachment up to
  10 MiB, and a flow's attachments up to 50 MiB in total; a larger flow fails
  the pull with a message naming the limit. `flow.yaml` and platform-sync
  manifests may use YAML anchors, but a file whose aliases (or `<<` merge keys)
  would add more than 100,000 values when expanded is refused.
- **Clone cache**: each cached clone is tied to the repository URL it was cloned
  from. After a repository's URL changes, the next read clones the new URL
  afresh, and the old remote is never fetched from or sent credentials again.
- **Branch names** must satisfy `git check-ref-format --branch` *and* the
  server-side validator, which is slightly stricter. `--branch` already forbids
  a leading `-`, `*`, `?`, `[`, `~`, `^`, `:`, `\`, ASCII control characters
  and any path component ending in `.lock`; note the generic
  `git check-ref-format` (without `--branch`) is more permissive and accepts a
  leading `-`, so it is not the rule that applies here. On top of that the
  server rejects **all** whitespace, including Unicode spaces such as U+00A0
  that git itself allows in a ref.

  The branch names a directory in the server-side clone cache, which is why a
  name outside these rules is rejected rather than normalized: trimming one
  silently would let two different refs -- `main` and `main<U+00A0>` -- share a
  single cache entry. Validation runs against the normalized name, so a rule
  cannot be evaded by a spelling that normalization rewrites.

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| **Test** fails | Bad credentials or unreachable remote | Verify the secret reference and network access. |
| Pull reports "dirty draft" conflict | Local uncommitted changes differ from remote | Commit or discard local changes, then retry. |
| Push reports "stale remote" | Remote branch advanced since last sync | Pull first, then push. |
| Async push stuck in `queued` | Dispatcher not running or API restarted | Check API logs; the dispatcher resumes on startup. |
| **Browse** does not show a file that was just pushed | Browse reads a copy of the branch that can be up to five minutes old | Click **Refresh** on the Browse page. |
| "URL not allowed" on repository create | Private IP or unsupported scheme | Use a public HTTPS or SSH URL. |
