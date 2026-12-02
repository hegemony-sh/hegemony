<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Security Policy

Security reports are handled privately. Please do not open a public GitHub issue for vulnerabilities, suspected vulnerabilities, leaked secrets, or exploit details.

## Supported versions

Hegemony uses semantic versioning; the current version is on the [Releases page](https://github.com/hegemony-sh/hegemony/releases).

- **Every major version** receives security fixes until the next major version is released.
- **One major version a year becomes a long-term-support (LTS) line.** An LTS line receives security fixes for five years from the first release of that major version, also after newer major versions are released.

| Version | Security fixes |
| --- | --- |
| Newest major version | Yes |
| LTS line | For five years from the first release of its major version |
| Any other major version | No; upgrade to the newest major version or an LTS line |

What an upgrade within a major version keeps compatible, and how much notice a deprecation gets, is in the [Compatibility and Deprecation Policy](docs/operations/compatibility-policy.md).

### Long-term-support lines

`1.x` is the intended first LTS line. It is not named yet: it is confirmed,
and its dates are added to this table, once the conditions in
[Before naming the first LTS line](docs/development/release-process.md#before-naming-the-first-lts-line)
hold, at the latest before 2.0.0. Until 2.0.0, version 1 is the newest major
version, so it receives security fixes as normal 1.y releases.

| LTS line | First release | Security fixes until |
| --- | --- | --- |
| `1.x` (intended, not yet named) | 1.0.0 | Set when the line is named |

Once a newer major version exists, an LTS line receives only security fixes and what it takes to deliver them: the fix for a vulnerability and the minimal changes the fix needs to work, such as a dependency update it requires; repairs that keep the line buildable and releasable, such as replacing a retired base image or build tool; and fixes for regressions that a security fix caused. It receives no new features and no other changes. Each fix is published as a patch release of the line, for example `3.4.1` after `3.4.0`.

When a vulnerability affects more than one supported version, the fixes for all of them are prepared before any is released, and the advisory is published once each affected version has its release.

## Reporting a vulnerability

Use [GitHub private vulnerability reporting](https://github.com/hegemony-sh/hegemony/security/advisories/new)
to report a vulnerability. The form keeps the report private to you and the
maintainers until the advisory is published. You can also open **Security →
Advisories → Report a vulnerability** in this repository. A GitHub account is
required.

If you cannot use GitHub, email [security@hegemony.sh](mailto:security@hegemony.sh)
for initial contact and to arrange a confidential way to share sensitive details.
Do not send sensitive exploit details in unencrypted email or public issues.

Please include as much detail as you can safely share:

- Affected component (`api`, `worker`, `scheduler`, `ui`, deployment, documentation, or dependency).
- Impact and attack scenario.
- Reproduction steps or proof-of-concept details.
- Affected versions, commits, configuration, and deployment mode.
- Whether the issue is already public or under active exploitation.
- A safe way to contact you for follow-up.

Do not include production secrets, customer data, private keys, or exploit traffic from systems you do not own or have permission to test.

## Response targets

Maintainers aim to follow this timeline:

| Stage | Target |
| --- | --- |
| Acknowledge receipt | 48 hours |
| Initial triage and severity assessment | 7 days |
| Coordinated fix and disclosure target | 90 days |

These targets may vary based on severity, complexity, affected dependencies, maintainer availability, and responsible-disclosure coordination.

## Disclosure process

1. Maintainers acknowledge the report and establish a private coordination channel.
2. Maintainers validate the report, assess severity, and identify affected versions.
3. A fix, mitigation, or advisory is prepared privately.
4. Disclosure timing is coordinated with the reporter when possible.
5. Public details are published after a fix or mitigation is available, or after the coordinated disclosure window expires, and announced as described below.

Severity is rated with CVSS (Common Vulnerability Scoring System) and stated in the advisory. Each published vulnerability gets a GitHub Security Advisory and, where it qualifies, a CVE identifier requested through GitHub. Reporters are credited in the advisory unless they ask not to be.

If a report is being actively exploited, say so in the report: it is handled first, and users are warned through the announcement channel below before a fix is ready if they need to act.

## Vulnerabilities in components Hegemony uses

If the vulnerability is in a third-party component that Hegemony ships or depends on, maintainers report it to that component's maintainers as well, and coordinate the disclosure with them. You may report it to them directly too; please tell us if you do.

## If you got Hegemony from a supplier

This policy covers the open-source project. If you obtained Hegemony as part of a product or service from a company, that company may have its own security contact and its own obligations to you and to authorities. Report to them as well; the project coordinates with them when a fix is needed upstream.

## Security announcements

Security fixes and warnings are announced on GitHub:

- **Security advisories:** each vulnerability is published as an advisory on this repository's [Security tab](https://github.com/hegemony-sh/hegemony/security/advisories), with the affected and fixed versions.
- **Releases:** each fix ships as a patch release, and its release notes link the advisory.
- **Announcements:** each advisory is announced in the repository's [Announcements](https://github.com/hegemony-sh/hegemony/discussions/categories/announcements) discussions, where only maintainers can post. When you have to act before a fix is released, for example because a vulnerability is being exploited or a severe incident affects users, the announcement says what to do.

To be notified, watch this repository: choose **Watch → Custom**, then select **Releases** and **Discussions**. The releases are also published as a feed: <https://github.com/hegemony-sh/hegemony/releases.atom>.

## Safe harbor

Security research conducted in good faith is welcome. Please avoid privacy violations, service disruption, data destruction, persistence, social engineering, spam, and testing against systems you do not own or do not have permission to test.

## Secrets

If you believe a secret was committed or exposed, report it privately. Do not rotate, use, or test credentials unless they belong to you and you are authorized to do so.
