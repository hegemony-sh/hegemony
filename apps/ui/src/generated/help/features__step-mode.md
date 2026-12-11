<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/features/step-mode.md (transformed for the in-app Help drawer).
-->

# Step Mode

Step mode is a way to debug a flow. A run started in step mode pauses
before each step. You look at what the last step did, then let the next one
run.

## Starting a run in step mode

On the new-run form, open the **Advanced** card at the end of the form and
tick **Pause before each step**. The card is collapsed by default, and it is
shown only to people who hold the `run:debug` permission.

Over the API, add `step_mode=true` to the request that starts the run:

```http
POST /runs?step_mode=true
{"flow_id": "...", "params": {...}}
```

Without `run:debug` this returns 403. Only runs started by hand can use step
mode: schedules, webhooks and a parent flow's Run Flow step always start a
normal run.

## Stepping through the run

Before each step, the run pauses and its page shows a banner:
**Run paused (step mode)**, with the name of the step that runs next.

- **Next step** runs that one step. The run pauses again before the step
  after it. This is the normal resume (`POST /runs/{run_id}/resume`), so it
  needs `run:control`.
- **Continue to end** turns step mode off and resumes. The rest of the run
  goes on without pausing.
- **Cancel** in the run header stops the run, as for any run.

Each pause is written to the **Events** tab as "Step mode: paused before step
'…'", and each resume names the person who pressed it.

## What step mode pauses before

Step mode pauses before every **step** node, including steps that run a
pause or approval handler. It does not pause before approval, decision or
wait-for-window nodes (they wait on their own), nor before fork, join,
branch, loop, set-variables or terminal nodes, which do no work on devices.

In a flow with parallel branches, each **Next step** starts one step. Steps
that are already running in other branches go on running while the run is
paused.

## Notifications

Step mode's own pauses send no *run paused* notification, and resuming one
sends no *run resumed*, even with **Continue to end**: a message for every
step would be noise. A pause a person makes still sends both, as on any run,
and so does a Pause step in the flow.
The run's other notifications (started, failed, completed and so on) go out
as usual.

## Turning step mode off

**Continue to end** does this from the run page. Over the API:

```http
DELETE /runs/{run_id}/step-mode
```

It needs `run:debug`, and it is recorded in the [audit log](audit-log.md) as
`run.step_mode_off`. It returns 409 when the run is not in step mode or has
already finished. It only turns step mode off: if the run is paused, resume
it to carry on. There is no way to turn step mode back on during a run.

## Permissions

| Action | What it allows | Default policy |
| --- | --- | --- |
| `run:debug` | Start a run in step mode, and turn it off | operator |
| `run:control` | Resume the run, which runs the next step | operator |

An administrator can move `run:debug` to another policy under
**Settings → Permissions**, for example to keep step mode to admins on a
production instance.

Starting a run in step mode checks `run:debug` as the permission layer
would, even though `POST /runs` itself is `run:trigger`: the action's policy,
its overrides, and its step-up setting. When `run:debug` needs a fresh
sign-in, an old session is asked to sign in again, and an access token is
refused unless tokens are allowed for step-up.
