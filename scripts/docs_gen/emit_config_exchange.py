# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the Configuration Exchange import/export format reference.

Renders the same template the in-app **Load Template** button serves (built by
:mod:`apps.api.services.config_exchange_template` from the envelope contract),
framed with what an export carries and what it deliberately leaves behind, so
the page answers "can I recreate my instance from this?" precisely.
"""

from __future__ import annotations

from scripts.docs_gen.common import finalize, page_header

OUTPUT = "docs/reference/configuration-exchange.md"
SOURCES = [
    "apps/api/services/config_exchange_template.py",
    "apps/api/schemas_config_exchange.py",
    "apps/api/services/sync/serialization/layouts/single_yaml.py",
]

_INTRO = """\
# Configuration Exchange Format

Configuration Exchange moves a platform's configuration as one YAML bundle:
**Settings → Configuration Exchange** exports the active organization's
resources together with the platform organization directory, and imports a
bundle back with a dry-run plan first. Resources upsert by their natural name,
so re-importing the same bundle is idempotent. The
[configuration exchange guide](../guides/configuration-exchange.md) covers the
workflow; this page is the format itself.

## What an export carries - and what it cannot

An export contains every configurable resource of the platform: the
organization directory (organizations, manual memberships, IdP mappings),
secret backends, sites, devices, git repositories, inventory providers,
variables, notification destinations, flows with their attachments and
defaults, schedules, webhooks, flow subscriptions, file repositories, route
and action permission overrides, and platform sync profiles. A meta-test holds
this list
complete: every database model is either exportable or excluded for one of the
reasons below, so a new resource type cannot ship outside the format.

Deliberately not in a bundle:

- **Secret values** - the `secrets` section exports each secret's backend,
  folder and key names, never the values. An import can write `values` into
  the configured backend; with `keys` alone it creates the missing keys empty,
  for you to fill in. Other objects reference secrets through `*_ref`
  template strings.
- **Webhook secrets and path tokens** - regenerated on import; rotate and
  redistribute the trigger URLs afterwards.
- **Users and API tokens** - users are provisioned by the identity provider,
  and tokens store only a salted digest, so both must be re-created against
  the new instance.
- **Run history, audit logs, sync history** - records of what happened, not
  configuration.
- **File-store contents** - a file repository entry carries the connection
  (endpoint, bucket, prefix); the stored objects move at the storage level.
  Tick **Include file catalog** on export (`include_file_catalog` in the
  API) to also list each repository's files and folders - metadata only.
  An import then claims each listed object it finds: it must lie under the
  repository's prefix and be in the bucket at the listed size, and a caller
  who is not a platform admin can only claim objects in their organization's
  part of the platform bucket. An entry that fails a check is skipped and
  named in the import's warnings. An import adds and updates catalog entries
  but never removes the ones a bundle does not list. An import by a caller
  who is not a platform admin also places a repository the way **Settings →
  File Repositories** does: without its own credentials it must use the
  platform bucket, and its prefix is scoped into the organization's
  namespace when the import creates or moves it.
- **Environment-level settings** - deployment configuration lives in
  [environment variables](environment-variables.md), outside the database and
  outside the bundle. The values a platform admin changed under **Settings →
  Platform Configuration** are the exception: they travel in
  `platform_settings` (below).

Permission overrides travel in two sections mirroring the two tabs of
**Settings → Permissions**: `permission_action_overrides` reallocates a whole
`resource:verb` action to a policy (keyed by the action), and
`permission_overrides` pins a single method and path (keyed by both). An import
rejects an action or route the registry does not know and a policy the
[permissions reference](rbac.md) marks as not overridable for it, so a bundle
cannot grant what the editor would refuse. A third section,
`permission_step_up_overrides`, carries the **Fresh sign-in** column of the
Actions tab: per action, whether it asks for a recent sign-in
([step-up authentication](../architecture/auth.md#choosing-the-actions)). An
import rejects an action that may not be switched, and applies each entry only
if the caller could make the same change in the editor.

An import or apply that changes organizations, members, IdP mappings,
permission overrides or platform settings, or that adds or changes a secret
backend, also needs the fresh sign-in the matching page asks for, platform admins included: a sign-in older than
`HEGEMONY_STEP_UP_MAX_AGE_SECONDS` is answered 401 with the
[step-up](../architecture/auth.md#choosing-the-actions) challenge, and the web
app asks the user to sign in again and repeats the import. A personal access
token or a service account cannot sign in again, so it is refused (403) unless
`HEGEMONY_STEP_UP_ALLOW_TOKENS` is set. A preview does not ask.

`platform_settings` carries the platform settings a platform admin changed
under **Settings → Platform Configuration**, keyed by setting name (the
environment variable without `HEGEMONY_`, in lower case). Each value wins over
the environment variable in every process, as it does when set on the page. An
import is held to the page's rules: a setting that can only come from the
environment, a secret among them, is rejected, a value is checked together
with every other setting, and only a platform admin may change one. The
importing API replica applies the values at once, the other processes within
seconds; a setting marked *Restart needed* applies only after the processes
restart ([Platform Configuration](../features/platform-configuration.md)).

A flow's device-target fields carry their default devices by inventory and
name, not by id, so the defaults survive a move to another instance. A device
name is unique only within one inventory, so each default is a mapping:

```yaml
default_value:
  - inventory: netbox-prod    # The inventory provider's name
    name: core-r1
  - name: lab-r1              # No inventory: a local device
```

Inventory provider names are unique within an organization whatever the
provider type, and `local` is reserved for the built-in inventory, so the
provider's name alone tells inventories apart. A schedule's targets are
written the same way. Only the objects of
the organization being exported are named; a file the shared organization
publishes stays an id.

A bundle from an earlier version names a device alone (`- core-r1`), and the
import still reads it, as long as only one device has that name. An import
turns each into the id of a device in the target organization. One that
matches no device, or more than one, is left out of the default, and the
preview and the import result list it as a warning naming the flow, the
field, and the device. Import the devices first (or sync the inventory
provider that brings them in), or import the flow again once they exist.
[Instance bootstrap](../instance-bootstrap.md) does this second pass for you
after its last provider sync.

A step that takes files from a file repository (its `file_ids` setting, as
the file download steps have) carries each file by repository and path, with
the file's checksum:

```yaml
file_ids:
  - repository: firmware
    path: ios/c9300-17.9.bin  # Folder and file name
    sha256: 3f5a...           # Optional: warns when the file found differs
```

An import turns each into the id of that file in the target organization. A
file it does not find is left out of the step, and one whose checksum
differs is used but reported; both are warnings in the preview and the import
result. The import finds a file only when the target's repository lists it:
upload the file there first, or list objects you copied into the bucket
yourself under the repository's `files` in the same bundle (copying objects
into the bucket alone does not list them). If an import already left a file
out, import the flow again once the file is listed, or pick it on the step.
A bundle that names a file by id imports it as it is.

The flow editor's YAML tab shows devices and files the same way, and turns
them back into ids when you save.

A step's handler settings go under `params`. Older flows may keep some under
`config`, which is deprecated: the import moves those settings into
`params` (a key set under both keeps its `params` value, as it did at run
time), leaves `config` empty, and lists each such step as a warning in the
preview and the import result. Move the settings to `params` in the source
file to clear the warning. Container steps take their settings from `params`
only, so their `config` is not moved: the import drops it with a warning in
the log, as before.

## Form compatibility

Exports use `schema_version: 3` and store a flow's run-input form under
`definition.form`. The execution graph remains `definition.graph`. Imports
accept schema versions 2 and 3, normalizing the legacy `interface_graph` key
to `form`. Conflicting values under both keys are rejected. New exports require
an upgraded receiver; the version marker prevents older servers from silently
ignoring the renamed form. See the [form upgrade procedure](../features/flow-interface-builder.md#form-key-and-upgrades).

## Size limits

An import bundle may be up to 256 MiB of YAML. Anchors and aliases are
accepted, but a bundle whose aliases (including `<<` merge keys) would add
more than 100,000 values when expanded, or that refers to itself, is refused
with a parse error. Exports never use aliases, so this only affects
hand-written bundles.

## The template

This is the schema template the **Load Template** button loads, generated from
the import contract - section order is the importer's apply order, and every
accepted field appears (fields the examples do not show are listed as
commented stubs):
"""


def render() -> str:
    """Render the reference page around the generated template."""
    from apps.api.services.config_exchange_template import build_yaml_schema_template

    template = build_yaml_schema_template().rstrip("\n")
    return finalize(f"{page_header(SOURCES)}{_INTRO}\n```yaml\n{template}\n```\n")
