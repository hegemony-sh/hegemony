<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/external-approvals.md (transformed for the in-app Help drawer).
-->

# External Approvals

An approval node is normally decided by a person in Hegemony. It can instead
be decided by an external system, such as a Jira ticket that reaches the
"Approved" status. People keep approving changes where they already do, and
the run continues or stops on their decision.

Hegemony never has to be reachable from that system. The worker asks it, on
a schedule, with outbound requests only.

## How it works

1. A run reaches an approval node whose `params.external` names an approval
   provider (for example `jira`), with that provider's settings: which site,
   which credentials, which ticket, which statuses mean approve and reject.
   See [Settings on the approval node](#settings-on-the-approval-node).
2. Hegemony creates the approval as usual, recording the provider and, after
   the first check, the ticket key and its link. The approval's API record
   (`GET /approvals/{approval_id}`) carries them as `source`,
   `external_provider`, `external_ref`, `external_url`, `external_checked_at`
   and `external_error`.
3. Next to the approval's wait, the workflow starts a hidden step,
   `flow.approval_watch`, under the approval's step run. Every poll interval
   (the provider's default, usually 60 seconds, or the node's own) it asks
   the provider for the external system's decision and reports the answer to
   the API.
4. When the system has decided, the API decides the approval exactly as a
   person's decision would: one race-safe write, an audit entry naming the
   external approver (`jira:Jane Doe`), the usual notifications, and the
   signal that lets the run continue or stop.
5. The watch ends as soon as the approval is no longer pending, whoever
   decided it. Its checks run inside one step, so a wait of days adds
   nothing to the run's workflow history.

A watch takes one of the 100 places a worker has for steps for as long as it
waits. If many approvals wait at the same time, run more workers.

A check runs like any step: under the flow's egress policy, with the run
organization's secret references and its trusted CAs. Secret values are
redacted from its logs, output and reports, except values shorter than 4
characters, which are never redacted (see [Secrets](secrets.md)). Templates in the provider's settings render on the worker, so a
ticket key can come from an earlier step, for example
`{{ steps.open_ticket.output.key }}` after `jira.issue.create`.

## Errors never decide

A check that fails does not approve or reject anything. The latest error is
kept on the approval (`external_error`), and the run log records the first
failure, a change between transient and permanent, and the recovery, but not
each further error of the same kind. The watch keeps checking:

- after a transient error (a timeout, a 5xx answer, a rate limit) at the
  usual interval;
- after a permanent one (the ticket does not exist, the credentials have no
  access to it) five times slower, at most every 15 minutes, so a fix made
  in the external system is picked up without restarting the run.

A decision the approval cannot take is not applied either: a rejection of a
decision node (a decision takes only one of its options), or an option the
node does not offer. The API keeps it on the approval as a permanent error
that names the answer and why it does not fit, so the approval shows why it
still waits.

The approval's own timeout ends the wait as for any approval, and its
expiry is recorded and notified as usual.

If the API saves a decision but cannot reach Temporal to resume the run, the
decision stays marked as not delivered. The watch's next check, whatever the
external system answers then, makes the API send the saved decision to the
run (until it gets through), without deciding or auditing it a second time.
This covers an admin's override as well: its route cannot be retried (the
approval is no longer pending), so the watch delivers it. If the approval's
timeout comes first, the run asks the API to expire it; the API keeps the
saved decision and answers with it, and the run acts on that decision
instead of timing out. This holds for any approval, not only external ones.

If the watch itself ends without a decision (its settings could not be
rendered while the API was away, or a worker lacks the
`flow.approval_watch` step), the worker logs a warning naming the approval
and starts the watch again after a minute, then after twice as long each
time, up to half an hour, until the approval ends. When the approval ends
(decided, timed out, or its run ended), the worker cancels the watch, without
a warning or another start.

Only the watch running under the approval's own step run may report on it:
the API refuses a report from any other step run with 403, so a watch step
placed elsewhere in a flow cannot decide someone else's approval.

## Overriding in Hegemony

An approval decided by an external system can still be decided in Hegemony,
but only by someone with the `approval:override` permission (admins by
default), and only through `POST /approvals/{approval_id}/override`. It
takes the same body as a decision and refuses an internal approval. The
usual approve and reject routes answer 403 for an external approval, for
admins too, and point at the external record: the override route is where
the permission and its step-up setting (a recent sign-in, if configured)
are checked. The decision's comment starts with
"Overridden in Hegemony", and the audit entry is marked as an override with
the provider and ticket it overrode.

In the UI, the approvals list and the run's approval card mark an external
approval with its provider and ticket ("Jira · OPS-42"). Its dialog shows the
ticket link, the last check and the last check's error instead of Approve and
Reject. Someone allowed to override gets override buttons there, which need a
reason; everyone else sees that only an admin can override it.

## Settings on the approval node

The node's `params.external`. In the flow editor, open the approval or
decision node and pick the provider under **Decided by** (the default is
"People in Hegemony"). The provider's settings appear below it, as its schema
describes them, with **Check every** for the poll interval; a decision node
lists only providers that support options. The same setting can also be
written in the flow's definition, through the flows API or a synced Git
repository.

| Key | Meaning |
|---|---|
| `provider` | The approval provider's id, e.g. `jira`. Validation reports it, and the flow cannot be committed, if no installed provider has it. |
| `config` | The provider's own settings, as the provider's schema describes them (`GET /approvals/providers`). |
| `poll_interval_seconds` | Optional. Seconds between checks; never below the provider's minimum. |

A decision node (pick one of several options) can be decided externally only
by a provider that supports options; its settings then map the external
system's answers to the node's option ids. The provider checks that map when
the flow is committed: a map that names an option the node does not have, or
picks no option at all, is a validation error.

## Writing a provider

A provider is a plugin wheel registered under the
`hegemony.approval_providers` entry-point group. It implements
`hegemony_step_sdk.BaseApprovalProvider`: a `provider_id`, a `config_model`
(the settings form), `validate_config(config)`, which runs when a flow is
committed, and `check(config, ctx)`, which reads the external
system and returns an `ApprovalVerdict` (pending, approved, rejected, or an
option), or raises `ApprovalCheckError` (transient or permanent). A provider
only reads. Everything a decision does stays the platform's. Both methods
get the node's kind and options under the reserved `_approval` key of
`config`; keys that start with `_` belong to the platform. See the SDK
module `hegemony_step_sdk.approvals` for the contract.

The Jira provider and the `jira.*` steps (create, comment, transition, get
and wait on issues) ship in `hegemony-steps-jira`. The ServiceNow provider and
the `servicenow.change.*` steps (create, comment, update, get and wait on
change requests) ship in `hegemony-steps-servicenow`. The GLPI provider and
the `glpi.change.*` steps (create, comment, update, get and wait on changes)
ship in `hegemony-steps-glpi`.
