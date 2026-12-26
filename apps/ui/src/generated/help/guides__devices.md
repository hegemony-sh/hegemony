<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/devices.md (transformed for the in-app Help drawer).
-->

# Devices

Devices are the machines your flows act on - routers, switches, Linux and
Windows servers.
Each device records how to reach it (management host, port, transport) and
which credentials to use, always as *references* to secrets, never as
stored passwords.

## Add a device

1. Open **Devices** and click **Add Device**.
2. Fill in the identity: **Device Name**, **Platform** (for example
   `ios-xe`, `junos` - free text, used to pick the right behavior in CLI
   steps), and **Management Host** (IP or DNS name; port defaults to 22).
3. Optionally assign a **Site**, add **Tags** (`key=value`, for example
   `role=core`), and record `vendor`, `model`, and `current_version` in
   **Attributes**.

Names follow the platform's [object name rules](../glossary.md#object-name): trimmed, not blank, at most 128 characters, no word longer than 64, and no control characters.

### Access configuration

Credentials are configured as secret references, so the device stores
*where* the credential lives, not the credential itself:

- **SSH Username Ref** / **SSH Password Ref** / **Enable Password Ref** -
  template references such as
  `{{ secret('vault://devices/ssh/username') }}`.
- **SSH Private Key Ref** - for key-based login, for example
  `{{ secret('vault://devices/ssh/private_key') }}`. Used by shell steps
  (`shell.execute`) only: the network-CLI transports authenticate with the
  password, and the worker logs a warning when a device carries a key ref
  they cannot use.
- **SSH Transport** - which device-transport plugin CLI steps use;
  **Platform default (netmiko)** suits network gear, other transports
  (for example asyncssh) suit Linux hosts.
  A step can override it for its own connections (see
  [Device transport per step](flows.md#device-transport-per-step)).
- **Allow legacy SSH algorithms for this device** - lets every step reach
  this device with weak SSH algorithms and small keys. Off by default. Turn
  it on only for an older device on a trusted network, while it is being
  upgraded. It does not affect the jump host. The device's page then shows a
  **Legacy SSH allowed** badge, and a run warns when the device did not need
  the setting, so you know when to turn it off. See
  [Legacy SSH Algorithms](../reference/legacy-ssh-algorithms.md) for exactly
  what it allows.

Use the braces button next to each field to pick secrets from the
**Variable Picker** instead of typing references by hand. See the
[secrets guide](../features/secrets.md) for creating the secrets these
references point to.

### Jump host (bastion)

If the device is only reachable through an SSH hop, fill in the **Jump
host** section: host, port, and credential references for the bastion. The
bastion authenticates separately and never sees the device credentials.
Leave **Jump Host** empty for a direct connection.

An older jump host has its own **Allow legacy SSH algorithms for the jump
host** setting. The device's setting never weakens the jump host.

### WinRM (Windows servers)

Turn on **Reach this host over WinRM** for a Windows server that you want to
reach over WinRM (Windows Remote Management) instead of SSH. Shell steps
(`shell.execute`, `shell.wait_for`) then run each command in a remote
`cmd.exe` session, log in with NTLM (NT LAN Manager), and ignore the SSH
settings above.

- **WinRM Username Ref** / **WinRM Password Ref** - references, as for SSH. A
  domain account can be written as `user@corp.example`.
- **WinRM Port** - defaults to 5986 with HTTPS and 5985 without.
- **Use HTTPS** and **Check the host's TLS certificate** - both on by default.
  Keep them on. Over plain HTTP the messages are still encrypted with the NTLM
  session key, but nothing proves the host is the one you meant. The
  listener's certificate is checked against the worker's trust store plus the
  organization's [Trusted CAs](../features/trusted-cas.md): add a private CA
  there, once, for every Windows server it signed.

The account must be allowed to open a remote shell. A member of
**Administrators** is; for a local account, the server also needs
`LocalAccountTokenFilterPolicy` set to 1, or its remote logons get a filtered
token. Hegemony is tested with a local administrator. An account that is not
an administrator needs more rights on the server: with **Remote Management
Users** alone, opening a shell is refused with "Access is denied", and with
Execute granted in WinRM's root security descriptor (`winrm configSDDL
default`), a stock Windows Server image still answered "could not launch a
host process". Output arrives as UTF-8.

The worker talks only to the address and port you set. If the host answers
with an HTTP redirect, the login fails instead of following it, as the target
was never checked against the flow's egress policy.

The first connection of an account to a server is slow: Windows creates the
account's profile then, which took about 20 seconds on a fresh Windows Server
2025 machine. `shell.execute` allows 10 seconds to connect and has no setting
for it, so log in once as the account before its first run (for example with
`winrs` or Remote Desktop). `shell.wait_for` can wait longer: raise its
**Connect Timeout (sec)**.

Shell steps know the host runs Windows. In `shell.execute` and
`shell.wait_for`:

- The `default` shell runs each line as-is in `cmd.exe`, so write `cmd.exe`
  lines. It takes no environment variables there, as `cmd.exe` would read
  `%`, `&`, `|`, `^`, `<` and `>` in a value as syntax.
- The `powershell` shell runs Windows PowerShell, and `pwsh` PowerShell 7 if
  the host has it. The line and its environment variables are sent encoded
  (`-EncodedCommand`), so nothing in them reaches `cmd.exe` as syntax. Use
  one of these to pass values to a Windows host. An encoded line must fit a
  Windows command line: about 3000 characters of script.
- `sh` and `bash` are refused.
- A `default` line that has a `{{ }}` value is refused before any line
  runs: `| quote` is POSIX quoting, which `cmd.exe` does not read, so a
  value like `x & del *` would run a second command. Pass values with
  `powershell` instead: set them under **Environment Variables**, and read
  them as `$env:NAME` in the command.

`shell.file_download` (**Download File to Host**) works on a Windows host
too: the host fetches the file with Windows PowerShell and checks its
SHA-256 with `Get-FileHash` (PowerShell 4 or later). Set **Destination
Directory** to a Windows path such as `C:\Windows\Temp`; the default
`/var/tmp` is refused there.

Not yet supported:

- Kerberos login.
- WinRM through a jump host. A device with both is refused, never dialled directly.
- Per-device WinRM references from a provider's `field_map`. A provider
  carries the `winrm` section in `default_access_config` (and Git in a device
  file); see [Windows devices](inventory-providers.md#windows-devices).

In the API (Application Programming Interface) and in configuration exchange
files, the section is `access_config.winrm` with the keys `username_ref`,
`password_ref`, `port`, `https`, `verify_tls` and `auth`
(`ntlm`). Unknown keys and wrong types are refused when the device is saved.

### gNMI port

The gnmi steps (`gnmi.get`, `gnmi.set`, `gnmi.commit`, `gnmi.cancel_commit`)
dial the port each step names, 9339 by default. Set **gNMI Port** on a device
that serves gNMI (gRPC Network Management Interface) on another port, for
example 57400 on Nokia SR Linux, so one step can reach devices of several
vendors. The steps log in with the device's SSH username and password refs
and verify its TLS certificate against the worker's trust store and the
organization's Trusted CAs.

In the API and in configuration exchange files the section is
`access_config.gnmi` with the one key `port`, a whole number from 1 to 65535.
Unknown keys and a text port are refused when the device is saved.

### Host keys

Shell and network-CLI steps check the SSH host key of the device and of its
jump host before they log in. By default the first connection stores the key, and a later
change fails the step. See [SSH Host Keys](../features/ssh-host-keys.md) for
the modes and what to do when a key changes.

The device's page shows the stored keys for the device and its jump host in
its **SSH Host Keys** card. An admin can pin a key checked on the host, or
forget a key after a planned key change, right there.

## Inventory attributes and relationships

The device page separates **Connection**, **Attributes**, **Relationships**, and
**Local controls and tags**. Source, site, lifecycle state and freshness appear
in the overview; UUIDs and timestamps are under **Identity and synchronization details**.

Local devices support custom attributes without a database or plugin schema change.
In the device editor, choose **Add attribute**, enter a unique name, select a type
(string, number, boolean, object, array or null), and enter its value. Objects and
arrays use JSON. Attribute names cannot be blank. Local attributes are limited to
256 KiB of JSON and 12 nested levels. Credentials belong in access configuration,
using references, rather than in inventory attributes.

The attributes view supports search, hiding empty values, and an expandable raw
JSON view. Vendor, model and the inventory-reported software version use the same
attribute editor as other facts. Imports put them under `attributes`; there are
no top-level aliases. The reported version is an inventory fact; a step that
needs the running version reads it from the device itself.

Provider devices show attributes and relationships from their explicitly linked
stored inventory object. These facts are read-only; use **Open in provider** to
change the source or **Source inventory object** to inspect its full inventory
record. Under them, **Referenced by** lists the inventory objects that point at
the device (its interfaces, cables or IP addresses, for example), grouped by type
and relationship with a count. Users who may not browse inventory objects do not
see that card. Synchronization updates the linked facts without overwriting local tags
or maintenance overrides. Devices from providers without an object projection
continue to expose their existing connection and standard inventory fields.

Duplicating a provider device creates an independent local copy of its attributes,
without retaining the source-object link. Local device attributes and additional
management addresses round-trip through single-YAML and exploded-platform
configuration exchange. Omit `attributes` in an API update to keep them, or supply
`attributes: {}` to clear them.

Run targets snapshot inventory facts under `attributes`, relationships under
`relationships`, and effective tags under `tags`, alongside hostname and management
addresses. Steps can read, for example, `device.attributes.asset_tag`; the custom
namespace never overrides `mgmt_host`, `platform` or `access_config`. These facts
are captured at run creation, so later inventory edits do not change that run's
inputs. Credential references stay in `access_config` and are resolved by the
worker when used.

## Targeting devices in runs

When you start a run, device-target fields filter the inventory by site
(optionally with child sites), source, platform, vendor, and tags - the
standard fields and tags are available as picker filters; custom attributes remain available in the device detail and run snapshot. See
[running flows](runs.md).

## Provider-sourced and shared devices

Devices imported by an inventory provider carry a source badge and are
read-only - update them in the provider or **Duplicate** them into an
editable local copy. A **Stale** badge means the provider has not seen the
device in its latest sync. When the provider supplies a link to its own page
for the device, an **Open in provider** link appears beside the source badge.

A **Maintenance** or **Disabled** badge means the source of truth reports the
device as not in service. Which of the provider's own statuses produce which
badge is decided by the provider plugin, not here - the NetBox plugin, for
instance, ships a default mapping you can change in its configuration - so
check your provider's documentation for the exact list. A provider that says
nothing about a device's lifecycle leaves the state as it is.

The state has one owner at a time. Normally that is the provider: every sync
writes its opinion into the device's state. A **local override** takes
precedence while it is set - the sync then leaves the state alone and only
records the provider's opinion beside it (as
`descriptive.provider_maintenance_state`), so clearing the override puts the
provider's state back at once rather than after the next sync. The badge reads
**(local override)** while one is in effect.

The badge is informational: the device is still selectable, and nothing stops a
run against it. Filter on it with `?maintenance_state=` on device search, or
with a `maintenance_state` filter on a run form's device picker. Stale devices
filter the same way, with `?sync_status=stale` (or `active`) on device search
and a `sync_status` filter on the picker, and the picker's options carry both
states so a form can show why a device deserves a second look.

Devices from the shared organization (badge **Shared**) are read-only in the
same way.

### Tags on a provider-sourced device

Such a device carries two sets of tags. The **provider's own tags** are
refreshed on every sync, so anything you change upstream shows up here within
one sync interval. Beside them sits a **local overlay**, which the sync never
writes - it is where a fact you know locally can sit without a sync erasing it
half an hour later. Where both name the same key, the local one wins; an empty
overlay simply means there is nothing local to say, and you see the provider's
tags unchanged.

The overlay is set from the device's page (the **Local overlay** card in the
source banner, for anyone who may annotate devices) or with
`PATCH /devices/{device_id}/overlay`, which also carries the maintenance-state
override described above. It is the one write a provider-sourced device
accepts; everything the provider reports stays read-only. Overlays are local
facts about a local row and do not travel in Configuration Exchange bundles.

Search, the run form's device picker and the local inventory provider all
read the same **effective tags**: the provider's map with the overlay applied
key by key. With provider tag `role=core` and overlay `role=edge`, a
`tags[role]=edge` filter finds the device and `tags[role]=core` does not; a key
only the overlay names (`rack=r1`) matches like any other. Duplicating the
device copies the effective tags.

## Bulk actions, delete, and restore

Select devices with the checkboxes for bulk deletes. Deleted devices move
to the **Deleted** tab where they can be restored or permanently removed.

## Related

- [Sites](sites.md) - the hierarchy devices are assigned to.
- [Connectivity monitoring](../features/connectivity-monitor.md) - watch
  device reachability during runs.
