<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/servicenow-approvals.md (transformed for the in-app Help drawer).
-->

# Approving Changes in ServiceNow

Many teams approve network changes as ServiceNow change requests. A flow can
open a change request, wait until it is approved in ServiceNow, and continue
or stop on that decision. Nobody has to open Hegemony to approve.

Hegemony never has to be reachable from ServiceNow: the worker asks
ServiceNow on a schedule, with outbound requests only. This guide walks
through one such flow. [External approvals](../features/external-approvals.md)
explains how the checks work underneath.

## What you need

- A ServiceNow instance, such as `https://acme.service-now.com`.
- A ServiceNow user the flow acts as. It needs to read and write change
  requests (the `itil` role gives this) and, so that Hegemony can say who
  decided, to read approval records (`sysapproval_approver`). Use a password,
  or an OAuth access token with **Authentication** set to Bearer.
- The ServiceNow plugin, `hegemony-steps-servicenow`. Check that **Plugins**
  lists it; it gives the flow editor the `servicenow.*` steps and the
  **ServiceNow** choice under **Decided by**.
- If the flow has an egress policy, it must allow the instance's address:
  every call to ServiceNow runs under it.

## 1. Store the password as a secret

Open **Secrets** and create a secret for the password or token, for example
`servicenow/password`. Steps then name it, as
`vault://orgs/acme/secrets/servicenow/password`, and never see it in plain
text: it is kept out of step output, errors and evidence. See
[Secrets](../features/secrets.md) for the reference formats.

## 2. Open a change request

Add a **servicenow.change.create** step at the start of the flow. Fill in
**Instance URL**, **Username**, **Password or Token** (the secret reference)
and **Short Description**, for example `Upgrade {{ inputs.device }}`.
**Type**, **Assignment Group**, **Configuration Item**, **Planned Start**,
**Planned End** and **Other Fields** are optional. A group or item given by
name that ServiceNow cannot match is stored as text, without a link, so
prefer its sys_id (ServiceNow's record ID).

The step returns the change's sys_id, number and link:
`{{ steps.change.output.sys_id }}`, `{{ steps.change.output.number }}` (such
as `CHG0030001`) and `{{ steps.change.output.url }}`, where `change` is the
step's id. Use the sys_id to name the change in later steps: ServiceNow does
not keep numbers unique, and records imported or loaded as demo data can
share a number with a new change. If the step
runs again after a retry, it finds the change it created before, by a marker
in the change's Correlation ID, instead of opening a second one.

## 3. Let ServiceNow decide the approval

Add an **Approval** step after the change step and set **Decided by** to
**ServiceNow**. The form then shows the ServiceNow settings:

| Setting | What to enter |
|---|---|
| **Instance URL**, **Username**, **Password or Token** | The same as on the change step. |
| **Change** | `{{ steps.change.output.sys_id }}`: the change request that decides. A number such as `CHG0030001` works too, while no other change has it. |
| **Use the Approval field** | On by default: the change's Approval field decides. `approved` approves, `rejected` rejects, any other value waits. |
| **Approve States** | Optional. States that approve too, one per line, such as `-2` (Scheduled). |
| **Reject States** | Optional. States that reject, one per line, such as `4` (Canceled). |
| **Check every** | Seconds between checks. Empty uses the provider's default (60); the minimum is 15. |

A rejection, by the field or by a state, is read first. Give states by
their value, such as `-2`, rather than their name: names follow the
ServiceNow user's language, so `Scheduled` does not match a user set to
German. Wire the step's **approved** outcome to the change and its
**rejected** outcome to a stop or a cleanup.

The flow cannot be committed while the settings are invalid, for example
with no change, or a check interval below the provider's minimum.

## 4. Or let ServiceNow pick an option

A **Decision** step offers several options instead of approve and reject,
such as *Upgrade now* and *Postpone*. Set **Decided by** to **ServiceNow**
and use **Option States** to say which state picks which option:

```text
-2 = now
4 = later
```

Each line is a state, `=`, and an option id. Here Scheduled (`-2`) picks
*now* and Canceled (`4`) picks *later*. A decision has no rejection, so the
Approval field, **Approve States** and **Reject States** do not apply. When
the flow is committed, the settings are checked against the step's options:
a line that names an option the step does not have, or no lines at all, is
an error that names the options the step has.

## 5. Run it

Start the flow. The change step opens the change request, and the run then
waits on the approval. On **Approvals** and in the run, the approval shows
*ServiceNow · CHG0030001* instead of Approve and Reject buttons. Its dialog
shows the change's link, when Hegemony last checked it and, if the last
check failed, why.

In ServiceNow, approve the change. At the next check, Hegemony records the
decision with the approver and the time from the change's approval record,
and the run continues. A rejection stops it the same way. When a state
decided and the Approval field does not agree, the decision is recorded
without a name, because the approval records belong to another round.

You can add more ServiceNow steps around the approval:
**servicenow.change.comment** to post the run's result as a work note,
**servicenow.change.update** to move the change to Implement or Closed,
**servicenow.change.get** to read it (and fail unless it is in a given state
or approval), and **servicenow.change.wait** to wait for a state or approval
without an approval step.

## Using a change created by hand

The change request does not have to come from the flow. Someone can raise it
in ServiceNow first and give its number or sys_id when they start the run:

1. In the flow's run form, add a text field, for example `change_ref`. See
   [Flow interface builder](../features/flow-interface-builder.md).
2. Set the approval's **Change** to `{{ inputs.change_ref }}`, and leave out
   the **servicenow.change.create** step.
3. Optionally, add a **servicenow.change.get** step first with the same
   **Change**. It fails at once on a number that does not exist or that the
   user cannot read, and with **Required State** or **Required Approval** it
   also checks that the change is in the expected state, before the flow
   touches the network.

The number is checked when the run reaches the step, not when the flow is
committed. A wrong number never decides the approval: it keeps waiting, its
dialog shows the error, and Hegemony checks again more slowly, at most every
15 minutes, until the number is fixed or the step times out. To stop the run
at once instead, use the **servicenow.change.get** step above.

## When something goes wrong

- **The last check failed.** The dialog shows the error and Hegemony keeps
  checking; an error never decides the approval. Refused credentials, a
  missing change or no access to it need a fix in the flow or in
  ServiceNow. A rate limit, a ServiceNow outage or a network failure clears
  by itself.
- **More than one change request has the number.** Hegemony does not pick
  one: the approval keeps waiting and its dialog asks for the sys_id. Name
  the change by its sys_id, such as `{{ steps.change.output.sys_id }}`.
- **The change is approved but the run still waits.** The run continues at
  the next check, up to **Check every** seconds later. With **Use the
  Approval field** off, check that the change's state is in **Approve
  States** (or **Option States**), by value.
- **The change step failed after creating a change.** If a ServiceNow rule
  clears the change's Correlation ID, the step cannot find the change again,
  so it fails and names the change it created. Use or cancel that change
  before you run the step again.
- **The run must go on now.** An admin can override the decision in
  Hegemony, from the approval's dialog, with a reason. The override is
  recorded in the audit log. Other approvers cannot decide an approval that
  ServiceNow decides.
- **The approval expires.** The step's timeout still applies. A change left
  undecided until then expires the approval like any other.
