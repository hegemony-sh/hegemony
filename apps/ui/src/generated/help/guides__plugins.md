<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/plugins.md (transformed for the in-app Help drawer).
-->

# Installed Plugins

Hegemony's capabilities are extended by plugin packages - Python wheels
installed alongside the platform. **Settings → Installed Plugins** shows
what this instance has: every installed plugin and every type it adds,
grouped by subsystem.

## The eight plugin subsystems

| Group | Adds |
|---|---|
| Step handlers | Step types available in the flow editor's handler catalog. |
| Inventory providers | External inventory sources (NetBox and similar) that sync sites, devices, and other object types. |
| Notification transports | Ways to deliver notifications (email, chat services, webhooks). |
| Secret backends | Places secrets can be stored and resolved from. |
| Approval providers | Outside systems, such as Jira or ServiceNow, that can decide an approval. |
| Audit sinks | Outside systems the audit log is streamed to. |
| Probes | Check types used by connectivity monitors. |
| Device transports | How CLI steps talk to devices (for example netmiko for network gear, asyncssh for Linux hosts). Only the transports shipped with Hegemony are supported. |

One package can add to several subsystems and then has a row in each: the
Jira steps package also adds an approval provider.

## Find problems

Each plugin has a status:

| Status | Meaning | What to do |
|---|---|---|
| **Loaded** | The API runs the version that is installed. | Nothing. |
| **Restart required** | The plugin was installed, upgraded or removed after the API started. | Restart the API and the workers. |
| **Failed to load** | The installed version raised an error when the API loaded it, so some or all of what it adds is missing. | Install a working version with everything it depends on, then restart the API and the workers. A restart alone fails the same way. |

Plugins that need attention are listed at the top of the page. **How to fix**
opens the plugin with the reason and the steps. Only platform admins see the
error text of a plugin that failed to load, because it can name internal paths
and hosts; the API log has the full traceback.

The statuses describe the API only. The page does not check the workers, so
make sure they have the same packages. Inventory providers and audit sinks run
in the API and are not needed on the workers.

## Find what a plugin adds

The search box finds a plugin by its name, its package, or anything it adds:
search for `slack` to see which plugin brings Slack notifications.

Select a plugin to see its package, its installed and running versions, and
every type it adds. Expand a type for its description and configuration
fields, which is useful when filling in provider or destination forms
elsewhere in Settings. Step types whose package has a documentation page link
to it.

## Plugins shipped with Hegemony

The API and worker images already carry the first-party plugins, at the
versions the platform release pins:

| Group | Shipped |
|---|---|
| Step handlers | Every `hegemony-steps-*` package from `hegemony-step-plugins` |
| Inventory providers | NetBox and Git (API image only, where providers run) |
| Notification transports | Email, Shoutrrr and outgoing webhook, with the Shoutrrr and webhook presets |
| Secret backends | Vault/OpenBao, CyberArk Conjur, Infisical and Doppler |
| Probes | The `hegemony-probe-net` checks |
| Device transports | netmiko, scrapli, asyncssh and napalm |
| Audit sinks | `hegemony-audit-sink-core` from `hegemony-audit-sink-plugins` (API image only, where the stream runs) |

Three secret backends are not shipped. Install them as described below,
with the steps in each plugin's README:

- `hegemony-secret-bitwarden` needs Bitwarden's `bw` command-line tool in
  the image, under that tool's licence
  ([README](https://github.com/hegemony-sh/hegemony-secret-plugins/blob/main/plugins/secret_bitwarden/README.md)).
- `hegemony-secret-bitwarden-sm` needs Bitwarden's `bws` command-line tool,
  likewise
  ([README](https://github.com/hegemony-sh/hegemony-secret-plugins/blob/main/plugins/secret_bitwarden_sm/README.md)).
- `hegemony-secret-1password` needs `onepassword-sdk`, which publishes no
  wheel for the images' Python 3.14 yet (see
  [Secrets](../features/secrets.md#option-3-1password-an-optional-plugin)).

### An offline install of the NAPALM wheels

The images ship `hegemony-steps-napalm` and `hegemony-transport-napalm`. If you
install them yourself into an image of your own without network access, one
dependency needs a step first: NAPALM imports `pyeapi`, which is published only
as source, and an offline install builds nothing. `pyeapi` is pure Python, so
build its wheel once on any machine with network access and add it to the
wheels you install:

```bash
pip wheel --no-deps -w wheels/ pyeapi==1.0.4
```

Use the `pyeapi` version in the platform's `uv.lock`. The result,
`pyeapi-1.0.4-py3-none-any.whl`, installs on any Python 3 and platform.

### Upgrading images with plugins of your own

If you add plugins to the images, check them at every platform upgrade:

- **Leave out what the images already carry.** The table above grows: 1.1, for
  example, added transports and inventory providers. Installing an older
  version on top replaces the shipped one.
- **Match the versions of the platform release.** The
  `hegemony-release.json` attached to each
  [release](https://github.com/hegemony-sh/hegemony/releases) lists the plugin
  releases it was built with. A plugin of another release can bring an older
  shared library (a software development kit, SDK), and then built-in steps
  that need the newer one do not load.
- **Build for the images' Python.** 1.1 moved from Python 3.12 to 3.14, so
  packages with compiled parts have to be installed again.

A plugin that does not load leaves only a line in the API's and the worker's
log. After an upgrade, compare the list on **Settings → Installed Plugins**
with the table above. See also
[Upgrading Hegemony](../operations/upgrading.md).

## This page is read-only

Plugins are not installed or removed here. They are installed as Python
wheels in the API and worker environments by whoever operates the
deployment - and both must have the same wheels. After installing or
upgrading, restart the API and the workers so each registry reloads;
until then the page shows **Restart required**.

The API refuses to save, import, or restore into the draft a flow with a
step whose handler is not installed on the API (400, naming the step and the
handler), because it cannot check such a step's container options. A flow saved earlier stays
readable; install the wheel on the API before editing it.

## Where plugin types show up

- Step handlers appear in the flow editor's handler picker and in the
  [step handler reference](../reference/step-handlers.md); a handler whose
  wheel ships a documentation page renders it in the Help drawer's
  **Installed Handlers** topic, clearly framed as the plugin's own content;
  the step editor's Handler card links straight to it.
- Inventory provider types appear when creating a provider under
  **Settings → Inventory Providers**.
- Notification transport types appear when creating a destination on the
  **Notifications** screen - see
  [notifications](../features/notifications.md).
- Secret backend types appear under **Settings → Secret Backends** - see
  [secrets](../features/secrets.md).
- Audit sink types (`hegemony.audit_sinks`, built on
  `hegemony-audit-sink-sdk`) appear when adding a sink under
  **Settings → Audit Streaming** - see
  [streaming the log](../features/audit-log.md#streaming-the-log).

Device transports are different from the other groups: they are not an
extension point for other parties. A transport is handed device passwords and
keys and enforces the SSH host-key rules, so only the netmiko, scrapli,
asyncssh and napalm transports from the `hegemony-step-plugins` repository are supported,
and the interface they use may change in any release - see
[Compatibility Rules](../development/compatibility.md#device-transports).

Viewing this page requires the `plugin:view` action (granted to the operator
role by default; reallocatable under **Settings → Permissions → Actions**).
