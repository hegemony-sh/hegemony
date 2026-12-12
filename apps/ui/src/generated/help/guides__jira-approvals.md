<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/jira-approvals.md (transformed for the in-app Help drawer).
-->

# Approving Changes in Jira

Many teams approve network changes in Jira. A flow can open a Jira issue for
its change, wait until someone moves that issue to an approved status, and
continue or stop on that decision. Nobody has to open Hegemony to approve.

Hegemony never has to be reachable from Jira: the worker asks Jira on a
schedule, with outbound requests only. This guide walks through one such
flow. [External approvals](../features/external-approvals.md) explains how
the checks work underneath.

## What you need

- A Jira site, such as `https://acme.atlassian.net`, and a project for the
  change tickets.
- An account the flow acts as. On Jira Cloud that is the account's email and
  an API token (Atlassian account settings, **Security**, **API tokens**).
  The account needs to create, read and comment on issues in the project.
- The Jira plugin, `hegemony-steps-jira`. Check that **Plugins** lists it;
  it gives the flow editor the `jira.*` steps and the **Jira** choice under
  **Decided by**.
- If the flow has an egress policy, it must allow the Jira site's address:
  every call to Jira runs under it.

## 1. Store the API token as a secret

Open **Secrets** and create a secret for the token, for example
`jira/token`. Steps then name it, as `{{ secret('vault://orgs/acme/secrets/jira/token') }}`,
and never see it in plain text: the token is kept out of step output, errors
and evidence. See [Secrets](../features/secrets.md) for the reference
formats.

## 2. Open a ticket for the change

Add a **jira.issue.create** step at the start of the flow. Fill in
**Jira URL** (the site address), **Username** (the account email),
**API Token** (the secret reference), **Project Key** and **Summary**, for
example `Upgrade {{ inputs.device }}`.

The step returns the issue's key and link:
`{{ steps.ticket.output.key }}` (such as `OPS-42`) and
`{{ steps.ticket.output.url }}`, where `ticket` is the step's id. If the step
runs again after a retry, it finds the issue it created before instead of
opening a second one.

## 3. Let Jira decide the approval

Add an **Approval** step after the ticket step and set **Decided by** to
**Jira**. The form then shows the Jira settings:

| Setting | What to enter |
|---|---|
| **Jira URL**, **Username**, **API Token** | The same as on the ticket step. |
| **Issue Key** | `{{ steps.ticket.output.key }}`: the issue whose status decides. |
| **Approve Statuses** | The statuses that approve, one per line. Default `Approved`. |
| **Reject Statuses** | The statuses that reject, one per line. Default `Rejected`. |
| **Check every** | Seconds between checks. Empty uses the provider's default (60). |

Statuses are compared with case ignored. Any other status leaves the
approval waiting. Wire the step's **approved** outcome to the change and its
**rejected** outcome to a stop or a cleanup.

The flow cannot be committed while the settings are invalid, for example
with no issue key, or a check interval below the provider's minimum.

## 4. Or let Jira pick an option

A **Decision** step offers several options instead of approve and reject,
such as *Upgrade now* and *Postpone*. Set **Decided by** to **Jira** and use
**Option Statuses** to say which status picks which option:

```text
Approved = now
Deferred = later
```

Each line is a status, `=`, and an option id. A decision has no rejection, so
**Approve Statuses** and **Reject Statuses** do not apply. When the flow is
committed, Jira's settings are checked against the step's options: a line
that names an option the step does not have, or no lines at all, is an error
that names the options the step has.

## 5. Run it

Start the flow. The ticket step opens the issue, and the run then waits on
the approval. On **Approvals** and in the run, the approval shows
*Jira · OPS-42* instead of Approve and Reject buttons. Its dialog shows the
ticket's link, when Hegemony last checked it and, if the last check failed,
why.

In Jira, move the issue to an approving status. At the next check, Hegemony
records the decision with the Jira user who made the change and when, and
the run continues. A rejecting status stops it the same way.

You can add more Jira steps around the approval: **jira.issue.comment** to
post the run's result on the ticket, **jira.issue.transition** to close it,
**jira.issue.get** to read it (and fail if it is not in a given status), and
**jira.issue.wait** to wait for any status without an approval.

## Using an issue created by hand

The issue does not have to come from the flow. Someone can raise it in Jira
first and give its key when they start the run:

1. In the flow's run form, add a text field, for example `issue_key`. See
   [Flow interface builder](../features/flow-interface-builder.md).
2. Set the approval's **Issue Key** to `{{ inputs.issue_key }}`, and leave
   out the **jira.issue.create** step.
3. Optionally, add a **jira.issue.get** step first with the same issue key.
   It fails at once on a key that does not exist or that the account cannot
   see, and with **Required Status** it also checks that the issue is in the
   expected status, before the flow touches the network.

The key is checked when the run reaches the step, not when the flow is
committed. A wrong key never decides the approval: it keeps waiting, its
dialog shows the error, and Hegemony checks again more slowly, at most every
15 minutes, until the key is fixed or the step times out. To stop the run
at once instead, use the **jira.issue.get** step above.

## When something goes wrong

- **The last check failed.** The dialog shows the error and Hegemony keeps
  checking; an error never decides the approval. Refused credentials, a
  missing issue or no access to it need a fix in the flow or in Jira. A rate
  limit, a Jira outage or a network failure clears by itself.
- **The issue is approved but the run still waits.** The run continues at
  the next check, up to **Check every** seconds later. Check that the
  status's name is in **Approve Statuses** (or **Option Statuses**).
- **The run must go on now.** An admin can override the decision in
  Hegemony, from the approval's dialog, with a reason. The override is
  recorded in the audit log. Other approvers cannot decide an approval that
  Jira decides.
- **The approval expires.** The step's timeout still applies. A ticket left
  untouched until then expires the approval like any other.
