<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/variables.md (transformed for the in-app Help drawer).
-->

# Variables

Variables are named values you define once and reference from flows, device
fields, and other supported inputs. Use them for things many flows share -
an NTP server address, a region code, a default port.

> **Variables are stored in cleartext by design. Never put passwords, keys,
> or tokens in a variable** - use [secrets](../features/secrets.md) instead,
> and reference them with the `secret()` template function.

## Create a variable

1. Open **Variables** and click **Add Variable**.
2. Pick a **Name** - letters, digits, and underscores, not starting with a
   digit (for example `NTP_SERVER`). The name cannot be changed later.
3. Enter the **Value**. If the text parses as JSON it is stored typed -
   `42` becomes a number, `true` a boolean, `["a","b"]` a list,
   `{"region":"eu"}` an object - otherwise it is stored as a plain string.
   The **Preview (stored value)** box shows exactly what will be stored.
4. Optionally add a **Description**, then click **Create Variable**.

## Reference a variable

Anywhere templating is supported, write:

```text
{{ vars.NTP_SERVER }}
```

Every variable's detail page shows its ready-to-copy reference. In forms
with the braces icon button you can open the **Variable Picker** instead:
search, click to insert, and check **Syntax Help** at the bottom for the
full templating cheat sheet (variables, `secret()`, defaults, and filters,
including `| quote` for a value used in a shell command).
A variable's value may not use `env()` or `file()`: those read the platform's
own environment and are refused in organization content.

## Shared-organization variables

Variables from the deployment's shared organization appear in your list
with a **Shared** badge. They are read-only here: you can reference them or
**Duplicate** them into your own organization, but not edit or delete them,
from the list or from the variable's page. If your
organization defines a variable with the same name as a shared one, yours
wins - the picker only ever offers the value that will actually resolve.

## Edit, duplicate, delete

- **Edit** changes the description or value; the name is fixed.
- **Duplicate** pre-fills a copy (named `<name>_copy`) - also the way to
  make an editable local copy of a shared variable.
- **Delete** is reversible: the variable moves to the **Deleted** tab, from
  which you can restore it or delete it permanently. Restoring fails if an
  active variable meanwhile took the same name - rename first.

These actions follow your role in the organization: in the list a role that
may not use one does not see it, and on the variable's page it shows disabled,
with the reason. The [permissions reference](../reference/rbac.md) lists who
may change variables.

## History card

The detail page carries a **History** card listing the most recent
[audit log](../features/audit-log.md) entries about this object: how long ago, what the action
was, which fields changed, who did it, and a non-success outcome where there
was one. A row opens the same entry dialog the audit log uses, and the card
links into the log filtered to this object. It appears only for callers who
may read the audit log, so a viewer or approver sees the page without it.

## Variables vs. other value stores

| Store | For | Referenced as |
|---|---|---|
| Variables | Non-sensitive shared values | `{{ vars.NAME }}` |
| [Secrets](../features/secrets.md) | Passwords, tokens, keys | `{{ secret('backend://path/key') }}` |
| [Environment variables](flow-environment-variables.md) | Platform configuration only (secret backends, inventory providers); flows cannot read them | `{{ env('VAR_NAME') }}` |
| Flow inputs | Per-run answers from the person starting the run | `{{ inputs.NAME }}` |
