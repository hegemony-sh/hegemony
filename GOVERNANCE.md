<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Governance

How the Hegemony project is run: who decides, how people join and leave, and
how a change gets into the code. It covers every repository in the
[`hegemony-sh`](https://github.com/hegemony-sh) organisation.

Hegemony is an open project. Rexonix s.r.o. started it and hosts its
infrastructure, but a role here is earned by contribution, not by employer:
anyone, from any organisation or none, can become a reviewer or a maintainer.
The project aims to have maintainers from more than one organisation.

## Roles

| Role | Who | Can |
| --- | --- | --- |
| **Contributor** | Anyone who opens an issue, a discussion or a pull request | Propose changes; review and comment on any pull request |
| **Reviewer** | Contributors trusted to review an area, listed in [MAINTAINERS.md](MAINTAINERS.md) | Everything a contributor can; their approval counts for the areas `CODEOWNERS` gives them; triage issues |
| **Maintainer** | Listed in [MAINTAINERS.md](MAINTAINERS.md), members of `@hegemony-sh/maintainers` | Everything a reviewer can, in every area; merge pull requests; start releases; handle security reports; change settings and this document as described below |

Maintainers and reviewers must have two-factor authentication on their GitHub
account. Access follows least privilege: a reviewer gets the repository role
their area needs, not more.

## How a change gets in

- Every change reaches a release branch (`main`, `next`, `N.x`) through a pull
  request that passes the required checks: CI, the DCO sign-off and the
  others the [rulesets](docs/development/release-process.md#recommended-branch-protection)
  require. The one exception is the release commit the release workflow
  generates (version numbers and changelog), which the `hegemony-release`
  App pushes directly as [Release Process](docs/development/release-process.md)
  describes; a maintainer starts that workflow, and nothing else may use the
  App's bypass.
- A pull request needs an approving review from a maintainer, or from a
  reviewer for their area, who is not its author.
- While the project has only one maintainer, that maintainer may merge their
  own pull request once the checks pass, using the administrator bypass. That
  exception ends when a second maintainer joins; after that the bypass is for
  emergencies only (a security fix under embargo, a broken release), and the
  maintainer who uses it says why in the pull request.
- Disagreements on a pull request are settled in the pull request. If they are
  not, any maintainer can ask for a decision (below).

## Decisions

Most decisions are made by **lazy consensus**: a maintainer proposes something
in an issue, discussion or pull request, and it goes ahead if no maintainer
objects within seven days (two for a time-critical fix). Anyone may comment;
maintainers' objections carry a reason and, where possible, an alternative.

If consensus fails, the maintainers **vote**. Each maintainer who may vote has
one vote, and a simple majority of those votes decides. Maintainers employed by
the same organisation hold together at most half of the votes; when they would
hold more, their votes are scaled down so they hold exactly half. A maintainer
who works for no organisation counts on their own. The cap applies only while
the maintainers who may vote on a question come from at least two
organisations; when they all come from one, each holds one vote. Every
threshold in this document is counted on these weighted votes, among the
maintainers who may vote on the question: a maintainer a decision is about
(their own removal, a report about them) does not vote and is not counted.

While the project has **fewer than three maintainers**, the organisation cap
does not apply and every decision that would need a vote is taken unanimously
by the maintainers. This lets the first maintainers from other organisations
join; once there are three, the rules above apply in full.

These need a vote, with two thirds of the weighted votes of all maintainers
who may vote in favour (not only of those who cast one):

- adding or removing a maintainer;
- changing this document;
- changing the project's licence terms (see below);
- moving the project to another organisation or foundation.

## Becoming a reviewer or a maintainer

- **Reviewer:** a maintainer nominates someone who has made sustained, good
  contributions to an area (code, reviews, documentation). The nomination is
  a pull request adding them to [MAINTAINERS.md](MAINTAINERS.md) and to the
  `.github/CODEOWNERS` entries for their area; it is accepted by lazy
  consensus. Once it is merged, a maintainer gives them the repository role
  that area needs.
- **Maintainer:** usually a reviewer with a track record across the project.
  Any maintainer can nominate them in a pull request to
  [MAINTAINERS.md](MAINTAINERS.md); it needs the two-thirds vote above.

Nobody is nominated without agreeing to it first.

## Stepping down and inactivity

A maintainer or reviewer can step down at any time by opening a pull request
that moves them to the emeritus list. Someone with no project activity
(reviews, commits, issue or discussion replies) for twelve months is asked
whether they want to stay; without an answer within a month they become
emeritus. Emeritus members can return through the normal nomination.

If no maintainer remains, the reviewers choose a new one from among themselves
or the emeritus maintainers, by a simple majority in a public pull request to
[MAINTAINERS.md](MAINTAINERS.md). If there are no reviewers either, the owners
of the `hegemony-sh` GitHub organisation appoint one the same way. That pull
request needs no approving review, and an owner of the `hegemony-sh`
organisation merges it. The new maintainer then follows this document as
written.

A maintainer or reviewer can be removed by the two-thirds vote, for example for
a [Code of Conduct](CODE_OF_CONDUCT.md) violation; the person concerned does
not vote.

## Licence and contributions

Hegemony is licensed under `AGPL-3.0-or-later`. Contributors keep the
copyright in what they contribute and license it to everyone under that
licence; there is no Contributor License Agreement, and every commit carries a
DCO sign-off ([LICENSING.md](LICENSING.md#contributions)). The project
therefore cannot be relicensed without the consent of every copyright holder
whose work would be affected, and does not intend to be.

## Security

Vulnerability reports follow [SECURITY.md](SECURITY.md). Maintainers handle
them; a maintainer may invite a reviewer into a private advisory when their
area is affected.

## Code of Conduct

Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md). Its
enforcement is a maintainer responsibility; a report about a maintainer is
handled by the other maintainers, without them. While there is no other
maintainer, a report about the sole maintainer can go to GitHub through its
[abuse reporting](https://docs.github.com/en/communities/maintaining-your-safety-on-github/reporting-abuse-or-spam),
which is independent of the project; the project names an independent contact
here once it has a second maintainer.
