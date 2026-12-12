<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/approvals.md (transformed for the in-app Help drawer).
-->

# Approvals

Flows can include approval steps that pause a run until a human signs off.
The **Approvals** screen is the inbox for those requests: the **Pending** tab
lists everything waiting for a decision, and **All Approvals** keeps the
history. The sidebar badge next to **Approvals** counts pending requests.

## Decide a request

1. Open **Approvals** and find the request on the **Pending** tab. The
   **Timeout** column shows how long is left before the request expires; it
   turns red below ten minutes.
2. Click **Review** (or the row) to open the request. You see the message
   the flow author wrote, the run it belongs to, and the time remaining.
3. Optionally add a comment - it is stored with the decision and shown to
   anyone who looks at the approval later.
4. Click **Approve** to let the run continue, or **Reject** to stop it.

Deciding requires an approver or admin role in the run's organization. If
the API refuses your decision, the dialog shows the reason it gives. If someone else decided first,
even at the same moment, you get a conflict telling you the approval is no
longer pending, with its current status. Only the first decision is saved and
sent to the run. You get the same conflict if the request expired just before
your decision.

Sometimes the decision is saved but the run cannot be told about it, for
example when the workflow service is down. The dialog then shows an error
that says so. The audit log keeps the decision and an
`approval.signal_failed` entry. The run never gets this decision, not even
after the workflow service is back, and deciding again gets the conflict
above. The run keeps waiting until the step's timeout passes. If the step
sets no timeout, that is 7 days, or no limit when the step is on a parallel
branch. The step then fails as timed out, but the request keeps the decision
you made: it still shows as *Approved* or *Rejected*, not *Expired*. The
run cannot be cancelled while it waits for an approval, so to end the wait
sooner an administrator has to act on the run's workflow in Temporal; see
[Temporal admin access](../operations/temporal-admin-access.md).

You can also decide directly from the run's detail page - runs waiting for
sign-off show an amber **Pending Approval** card with the same **Review**
button.

## Show what is being approved

An approval step's title and message may use templates, rendered when the
request is created, so the approver sees the facts instead of a generic
prompt. For example, before a `tf.apply` step:

```text
Apply {{ inputs.service_name }}? {{ steps.plan.output.summary }}
```

Templates see the same values branch conditions do: `steps.<id>.output`,
`inputs`, `vars`, `run.vars`, `targets`, and the run and flow names. They
cannot read secrets, and a secret a step used shows as `[redacted]` in its
output.

A template never blocks the approval:

- A template that does not render (a typo, a missing value) keeps its text.
  The worker logs the error with the run and step, and the request keeps it
  in its metadata as `render_error`.
- A title that renders empty keeps its template text; an empty title becomes
  "Approval required:" followed by the step name.
- If a template reads step outputs or variables that the API could not
  serve, creating the request is retried (three attempts in all). If the
  last attempt still cannot load them, the request is created anyway and
  the message ends with a note saying so, since the text may then show
  templates as written or miss values.

Titles are cut to 255 characters. A message written with templates is cut
to 4096 characters, ending in an ellipsis; a message without templates is
kept as written.

## What happens after a decision

- **Approve** - the run resumes from the approval step's **Approved**
  output.
- **Reject** - the run follows the step's **Rejected** output; when nothing
  is wired to it, the run stops and is marked failed.
- **No decision before the timeout** - the request expires and the run
  follows the **Expired** output, failing the same way when it is not
  wired; expired requests appear in **All Approvals** with status
  *Expired*.

The decision, the decider, the comment, and the timestamp are all recorded:
open **All Approvals** and click **Details** on any row to see them. The
decider is the signed-in user, or the owner of the API token used.

## Decision steps

A **Decision** step works like an approval, but instead of Approve and
Reject the person picks one of the step's options, for example *Upgrade
now*, *Postpone* or *Roll back*. Each option is an output of the step, and
the run continues from the output of the option that was picked.

- Give the step 2 to 20 options in the step panel. Each option has a label,
  shown to people, and an id, used by the flow. Changing a label later is
  safe; changing an id moves the option's edge with it.
- Every option must be connected to a next step before the flow can be
  committed. The **Expired** output is optional, as on an approval.
- The request appears in **Approvals** like any other. Its dialog shows one
  button per option; the comment is optional.
- Every option counts as a successful answer, so the step never fails
  because of the option picked. To stop the run on an option, connect that
  option to an **End** step with a failure status.
- Later steps can read the choice: `{{ steps['<step id>'].output.option }}`
  is the option id, and `.label`, `.actor` and `.comment` hold the rest.

## Decided in Jira or ServiceNow

An approval or decision step can be decided in an external system instead
of in Hegemony: today Jira, by the status of an issue, or ServiceNow, by a
change request's approval or state. Pick the system
under **Decided by** in the step panel (the default is *People in
Hegemony*) and fill in its settings: for Jira, the site address, the
sign-in, the issue key, and which statuses approve or reject (or, on a
decision step, which status picks which option); for ServiceNow, the change
request instead of the issue. **Check every** sets how
often Hegemony looks; it cannot go below the provider's minimum. A decision
step lists only systems that can answer with an option.

While it waits, the request shows up in **Approvals** and on the run with
the system and ticket, for example *Jira · OPS-42*. Its dialog has no
Approve or Reject buttons. It shows a link to the ticket, when Hegemony last
checked it, and the last check's error if the check failed (Hegemony keeps
checking). The run continues as soon as the ticket is decided there.

An admin can still decide it in Hegemony: the dialog then shows
**Override** buttons, and the override needs a reason. It is recorded as
an override in the audit log. See
[Approving Changes in Jira](jira-approvals.md) and
[Approving Changes in ServiceNow](servicenow-approvals.md) for walkthroughs, and
[external approvals](../features/external-approvals.md) for how the checks
work.

## Getting notified

Approval requests can send notifications (email, chat, and other channels)
when they are created. Destinations and templates are configured on the
**Notifications** screen - see the
[notifications guide](../features/notifications.md). Inside the app, the
sidebar badge is the live indicator.

## Statuses

| Status | Meaning |
|---|---|
| Pending | Waiting for a decision. |
| Approved | Someone approved. The run continues, unless the decision never reached it (see above): then the run keeps waiting, and the step fails when it times out. |
| Rejected | Someone rejected. The run takes the Rejected output, unless the decision never reached it (see above): then the run keeps waiting, and the step fails when it times out. |
| Decided | Someone picked an option of a decision step. The run takes that option's output. |
| Expired | Nobody decided before the timeout. |
| Cancelled | The run was cancelled while the request was open. |
