# [1.1.0-rc.1](https://github.com/hegemony-sh/hegemony/compare/v1.0.4-rc.2...v1.1.0-rc.1) (2026-12-10)


### Bug Fixes

* **ci:** cover more compose forms in the stack scan and correct its docs ([b01e849](https://github.com/hegemony-sh/hegemony/commit/b01e84905140465e137a36c509a532a1e74bc67d))
* **ci:** strip YAML quotes and comments from stack scan targets ([72ebba9](https://github.com/hegemony-sh/hegemony/commit/72ebba984967feb954fc52bb8a131549ebb2b12f))
* **flows:** address review findings on role_member narrowing ([770d5a6](https://github.com/hegemony-sh/hegemony/commit/770d5a6373448313f196e052389f4196d6e8b40a))
* **flows:** gate role_member at commit and render it without helpers ([d8aa621](https://github.com/hegemony-sh/hegemony/commit/d8aa6219cd5b717cbb1166b840c1811d3d9d2a35))
* **flows:** harden role_member target narrowing after review ([2db6769](https://github.com/hegemony-sh/hegemony/commit/2db67697cf5ccab7f369ad0dcb0804e8244e3fc9))
* **perf:** avoid keep-alive races and a missing trace collector ([8edd2a3](https://github.com/hegemony-sh/hegemony/commit/8edd2a3641db833df233c97e550c3214be74a9ab))
* **perf:** count refused starts per phase and catch late-finishing runs ([55f2734](https://github.com/hegemony-sh/hegemony/commit/55f27346985329b96c8e38256a4d824f93de7e99))
* **perf:** keep chart numbers out of exponent form ([8c07575](https://github.com/hegemony-sh/hegemony/commit/8c07575f0725411d7e6ca6a147b97f5542430a81))
* **perf:** portable stack script, zero bursts when skipped, clearer docs ([f07b09a](https://github.com/hegemony-sh/hegemony/commit/f07b09a57430e5aa991b7ec05fea3a3d634cd4d9))
* **perf:** report cleared runs and use the configured API port ([99395d0](https://github.com/hegemony-sh/hegemony/commit/99395d04f0769a50e2e902504b178f9e68d6da1a))
* **perf:** retry reading runs back when the API drops a connection ([8c829d6](https://github.com/hegemony-sh/hegemony/commit/8c829d616b416727ea616e1e214d107cba73468a))
* **release:** check every conditional pin, and keep exceptions only on a missing wheel ([02335f9](https://github.com/hegemony-sh/hegemony/commit/02335f95fadbcf565052a7aaf4aa0f76cada90c1))
* **ui:** list every role_member value of a role in the flow editor ([89e4a4e](https://github.com/hegemony-sh/hegemony/commit/89e4a4e7436351639e0e456ae1e80832ff0a05b9))
* **worker:** retry role_member narrowing when run data is missing ([282fb06](https://github.com/hegemony-sh/hegemony/commit/282fb0641e4670f4a0503cb8c63007c9ba9bfa62))
* **worker:** reword the ambiguous device name message ([a14cb65](https://github.com/hegemony-sh/hegemony/commit/a14cb65fddd11b3346434aec83f80e3b3eab8956))


### Features

* **ci:** scan each stack image at its resolved linux/amd64 digest ([522b60c](https://github.com/hegemony-sh/hegemony/commit/522b60cb961ae9667df78ca090f65aa2c7fb2e46))
* **flows:** target devices of a role chosen at run time ([78cdd7a](https://github.com/hegemony-sh/hegemony/commit/78cdd7a95010e6ec5890ddf05d866a3f223b61db))
* **flows:** warn when a role_member device reads loop outside a loop ([41345c3](https://github.com/hegemony-sh/hegemony/commit/41345c3dc364c8cec79206f35fb7f4b9796ceba4))
* **perf:** run 30 s flows, wait out a ramp backlog, catch lost runs ([6637300](https://github.com/hegemony-sh/hegemony/commit/6637300d367ae4c8591986f8389aebdaf6d26657))

## [1.0.4-rc.2](https://github.com/hegemony-sh/hegemony/compare/v1.0.4-rc.1...v1.0.4-rc.2) (2026-12-07)


### Bug Fixes

* **deploy:** remove the base image's pip from the python images ([2411702](https://github.com/hegemony-sh/hegemony/commit/241170275a351ddf2ea4ab135154c1c24808b900))

## [1.0.4-rc.1](https://github.com/hegemony-sh/hegemony/compare/v1.0.3...v1.0.4-rc.1) (2026-12-07)


### Bug Fixes

* **auth:** darken password field groups on every keycloak page ([1a66067](https://github.com/hegemony-sh/hegemony/commit/1a6606777067a91c40424f803dde94c7f53d49e4))
* **auth:** style keycloak pages beyond sign-in in the dark theme ([02ec95c](https://github.com/hegemony-sh/hegemony/commit/02ec95cecb4fb79a9f46491af809361accdc6ea2))
* **registry:** name each repository in the search token and bump zot to 2.1.23 ([fec60a7](https://github.com/hegemony-sh/hegemony/commit/fec60a7eb94f5c3e9d4ad2309cb01f51f474cd94))
* **registry:** read the catalog in one request and page searches without a signer ([aed7ebf](https://github.com/hegemony-sh/hegemony/commit/aed7ebfbe3560fec7ecc7e828dcf0ef8fbe2876e))

## [1.0.3](https://github.com/hegemony-sh/hegemony/compare/v1.0.2...v1.0.3) (2026-12-05)


### Bug Fixes

* **deploy:** bind Temporal to the IPv4 address its healthcheck probes ([fe3be3b](https://github.com/hegemony-sh/hegemony/commit/fe3be3ba871031ea3b0d319bffbcb725ea9f2e29))
* **deploy:** rerun the earlier Temporal release over its exact schema ([b66100f](https://github.com/hegemony-sh/hegemony/commit/b66100f54fb004535a0e362b3e8c4bd3e07e2aef))
* **deploy:** resume a Temporal step whose schema update stopped part way ([37583d1](https://github.com/hegemony-sh/hegemony/commit/37583d15548e64b7b6713a5af2da7dd2be5658ea))

## [1.0.2](https://github.com/hegemony-sh/hegemony/compare/v1.0.1...v1.0.2) (2026-12-05)


### Bug Fixes

* **auth:** keep keycloak-init from changing operator-edited MFA flows ([5c813a2](https://github.com/hegemony-sh/hegemony/commit/5c813a29c46a582645b292588b25df521e4ccb3f))
* **auth:** keep the password box in view in the sign-in-again window ([f0678a1](https://github.com/hegemony-sh/hegemony/commit/f0678a1043ef3c32aa6df3d13567fe60fe2a7683))
* **compose:** include the dind overlay in the Temporal upgrade task ([edaffff](https://github.com/hegemony-sh/hegemony/commit/edaffff1ac9086d597535751b23087e252f43c7f))
* **compose:** let an interrupted first Temporal schema run finish ([397fe14](https://github.com/hegemony-sh/hegemony/commit/397fe14e1e8da0e568af4e9273a00a42758f3955))
* **compose:** read Temporal schema versions safely and record step progress ([3d960ad](https://github.com/hegemony-sh/hegemony/commit/3d960ad41c4b0c76a7f5ad295dc4969e4dc420de))
* **compose:** remove a failed Temporal step's server, and show schema job errors ([2ce5062](https://github.com/hegemony-sh/hegemony/commit/2ce50622ff027cdab5b71a13261a1c7fd0f096eb))
* **compose:** start temporal-namespace for targeted ups and honour PROJECT_NAME ([33dd4f8](https://github.com/hegemony-sh/hegemony/commit/33dd4f8617d9833bd94c96c6818edce5dadec427))
* **core:** accept IPv4-mapped IPv6 addresses in egress rules ([5bcd4b4](https://github.com/hegemony-sh/hegemony/commit/5bcd4b4023d5bcb33b987d589108a24997ffb5e3))
* **core:** render non-finite float constants in templates ([c3d2f47](https://github.com/hegemony-sh/hegemony/commit/c3d2f4783c0e849eaa4c1b9cb3fefe25f4f050ca))
* **core:** render non-finite floats inside folded containers ([7c5049c](https://github.com/hegemony-sh/hegemony/commit/7c5049c58a31a7084416150f4867e537e47a2c7b))
* **deploy:** move keycloak-init to curlimages/curl 8.23.0 ([f35410a](https://github.com/hegemony-sh/hegemony/commit/f35410a1cfc3a78f11a422a2bcbaad9a44281e88))
* **deploy:** run temporalio/server 1.32.2 behind an explicit schema job ([c3d0cfd](https://github.com/hegemony-sh/hegemony/commit/c3d0cfd4195fc3952c17c42150727a2380460054))
* **deps:** update dompurify to 3.5.1 for two sanitizer advisories ([fd577ef](https://github.com/hegemony-sh/hegemony/commit/fd577ef009ff97ce5cfefeb071140191e23125d6))
* **notifications:** fall back to the UI's public URL for links ([b8eff1b](https://github.com/hegemony-sh/hegemony/commit/b8eff1bd0e676703b6e8f00f845227bc2202a5c9))
* **notifications:** resolve vars and secrets in test notifications ([debf91f](https://github.com/hegemony-sh/hegemony/commit/debf91f8626452932f4dbed872d92a636d1e9de6))
* **notifications:** show the flow version in step notifications ([cded7ab](https://github.com/hegemony-sh/hegemony/commit/cded7ab67ef1328bec3b38ea033c3ff99bfa457c))

## [1.0.1](https://github.com/hegemony-sh/hegemony/compare/v1.0.0...v1.0.1) (2026-12-03)


### Bug Fixes

* **api:** place a refused YAML character on its line after any line break ([2156f79](https://github.com/hegemony-sh/hegemony/commit/2156f7980b48f236d648daf5d3ce6c57d0ce6fc4))
* **api:** report bad characters and unreadable numbers in flow YAML ([54770d5](https://github.com/hegemony-sh/hegemony/commit/54770d59d5cf54562a0efedcd60d342347018602))
* **core:** report templates Jinja cannot compile as syntax errors ([e010428](https://github.com/hegemony-sh/hegemony/commit/e010428d9cf326758619c159baa3f2ed0b7c90a0))
* **registry:** refuse a deeply nested oci-layout and keep its size message ([48a7b78](https://github.com/hegemony-sh/hegemony/commit/48a7b78090bb9e4f17dcef104876572601809783))
* **registry:** refuse image archives whose layout files are not JSON text ([3e7a7ce](https://github.com/hegemony-sh/hegemony/commit/3e7a7ced87332624219167447e7cdb934a56dc96))
* **sync:** report a tagged date that matches no date pattern as a YAML error ([55667d2](https://github.com/hegemony-sh/hegemony/commit/55667d29a05217f7cc264fbe27def3474bdae052))
* **sync:** report YAML scalars Python cannot convert as YAML errors ([a732eb5](https://github.com/hegemony-sh/hegemony/commit/a732eb5d748d1ee92f39fe6c51a0b52cdc4cff1a))
* **ui,api:** read a ? after an escaped parenthesis as a quantifier ([1efbf3b](https://github.com/hegemony-sh/hegemony/commit/1efbf3b72833414b37a37844e31aae7572ee6401))
* **ui:** count alternations and walked width, and leave undecided conditions open ([71d0a11](https://github.com/hegemony-sh/hegemony/commit/71d0a11465ee6e08e438596849c10b91d6e1e840))
* **ui:** let a field with an undecided condition block nothing ([1a809db](https://github.com/hegemony-sh/hegemony/commit/1a809dbbe77379fa847d60412de6f16fc7a0e9d5))
* **ui:** match a regex rule in the browser only when it is cheap ([3c00cda](https://github.com/hegemony-sh/hegemony/commit/3c00cda89c90745113199ad54706be67c22e09e7))

# 1.0.0 (2026-12-02)


### Bug Fixes

* **agents:** block --force-with-lease with an explicit lease again ([1b4f540](https://github.com/hegemony-sh/hegemony/commit/1b4f540d470ba803a8e669d45ed82dfb9b7f6ce0))
* **agents:** close three gaps the hook review found ([1090d5b](https://github.com/hegemony-sh/hegemony/commit/1090d5b80edc3399dc6feb98193e43f513c32f98))
* **agents:** run the agent hooks in Claude Code and fix their false blocks ([d702b3a](https://github.com/hegemony-sh/hegemony/commit/d702b3ad2e4ea9eabee1dcaacef3394c8f302eba))
* **api:** refuse an empty git path where one is required ([af87953](https://github.com/hegemony-sh/hegemony/commit/af879539f3d57ef96d796b5708d52d7455ff248e))
* **ci:** report collection errors and broken reports cleanly ([d47e196](https://github.com/hegemony-sh/hegemony/commit/d47e1966225c345ae71036f022c1c9f719fabfd9))
* **deploy:** keep keycloak-init's admin one-time code in line with the realm ([3a00b2c](https://github.com/hegemony-sh/hegemony/commit/3a00b2c26d42bae284075d85582677f64021e606))
* **deploy:** keep the admin one-time code flow in order and in step with the audience ([ec16bfc](https://github.com/hegemony-sh/hegemony/commit/ec16bfc3adafeaa48622b4e834619632e9a5bb83))
* **deploy:** stage keycloak-init's changes to a bound MFA flow ([52e43d0](https://github.com/hegemony-sh/hegemony/commit/52e43d0331346b04f7223f3acc3fbcf511c1a14c))
* **docs:** stand the fixture check down when handler wheels are missing ([bc38e6d](https://github.com/hegemony-sh/hegemony/commit/bc38e6d679be1d00ca453417a4805523a7f29f8e))
* **release:** accept a release candidate as the platform version ([2d5ab9f](https://github.com/hegemony-sh/hegemony/commit/2d5ab9f4824bb46a60f2f3d71efa9e71f85ee819))
* **release:** accept only PyPI in the lock check; keep plugin links ([0db40b1](https://github.com/hegemony-sh/hegemony/commit/0db40b187037481fa77ca7eb973a947ec4fcd07b))
* **release:** hold every pinned release in the bump's lock ([c061b17](https://github.com/hegemony-sh/hegemony/commit/c061b17799696c46ecdf4f0b6f597aee92f66f91))
* **release:** lock the pinned plugin release exactly and drop stale checkouts ([b2b93ef](https://github.com/hegemony-sh/hegemony/commit/b2b93ef11941441d571a899ed90f6734c4af8e35))
* **release:** make release:floors:sync lock the exact pinned versions ([f3419f4](https://github.com/hegemony-sh/hegemony/commit/f3419f432d9c71936cd630a8745738279a44a321))
* **sbom:** never pair the project URL with a distributor's name ([f50ecac](https://github.com/hegemony-sh/hegemony/commit/f50ecac29d63f53520a3e01f5640101c522ef629))
* **security:** close gaps in the agent guard hooks ([22a8f9c](https://github.com/hegemony-sh/hegemony/commit/22a8f9c7c7834267fdc68d058018594c30749505))
* **security:** close three gaps in the agent guard hooks ([7831b88](https://github.com/hegemony-sh/hegemony/commit/7831b88cbd8ad713f6c61030993f75f82027ce1c))
* **security:** read target paths whole in the sensitive-file guard without jq ([1e8ecab](https://github.com/hegemony-sh/hegemony/commit/1e8ecab1adbe6e1c4a2ac0e8bdb89f9cad4261da))
* **ui:** raise the minimatch override past GHSA-cf2h-pxjq-68xw ([8779ced](https://github.com/hegemony-sh/hegemony/commit/8779ced8c77cb205a5187460b51cbff16166cd8e))
* **ui:** update minimatch to 11.0.9 for three advisories ([c3362da](https://github.com/hegemony-sh/hegemony/commit/c3362da5ed8fc593cfbc7f5e4442f3160d010f5c))
* **ui:** update react-router and cross-spawn past published advisories ([bcb6529](https://github.com/hegemony-sh/hegemony/commit/bcb6529e724812c6a84cdd9b7232288b47f2be94))


### Features

* **policy:** name 1.x the intended first LTS line and adopt a compatibility policy ([fc604ca](https://github.com/hegemony-sh/hegemony/commit/fc604ca34ff400db2db18a423b8496d1e3709fa2))
* **rulesets:** keep force-push and deletion blocked for the release App ([db7b64f](https://github.com/hegemony-sh/hegemony/commit/db7b64f5274c24fa424167a0e662338293bcb500))
* **sbom:** let distributors name the SBOM supplier ([be05c73](https://github.com/hegemony-sh/hegemony/commit/be05c738ba3a91a1fc0f96d9d50dbc0ed7a7e9e6))


### Reverts

* undo the two 1.0.0-rc.1 release commits that never released ([74cb6ee](https://github.com/hegemony-sh/hegemony/commit/74cb6ee645514bd1082678a73589692427be4aa5))

# [1.0.0-rc.26](https://github.com/hegemony-sh/hegemony/compare/v1.0.0-rc.25...v1.0.0-rc.26) (2026-12-01)


### Bug Fixes

* **deploy:** keep the admin one-time code flow in order and in step with the audience ([ec16bfc](https://github.com/hegemony-sh/hegemony/commit/ec16bfc3adafeaa48622b4e834619632e9a5bb83))
* **release:** make release:floors:sync lock the exact pinned versions ([f3419f4](https://github.com/hegemony-sh/hegemony/commit/f3419f432d9c71936cd630a8745738279a44a321))
* **security:** close gaps in the agent guard hooks ([22a8f9c](https://github.com/hegemony-sh/hegemony/commit/22a8f9c7c7834267fdc68d058018594c30749505))
* **security:** read target paths whole in the sensitive-file guard without jq ([1e8ecab](https://github.com/hegemony-sh/hegemony/commit/1e8ecab1adbe6e1c4a2ac0e8bdb89f9cad4261da))
* **ui:** raise the minimatch override past GHSA-cf2h-pxjq-68xw ([8779ced](https://github.com/hegemony-sh/hegemony/commit/8779ced8c77cb205a5187460b51cbff16166cd8e))
* **ui:** update minimatch to 11.0.9 for three advisories ([c3362da](https://github.com/hegemony-sh/hegemony/commit/c3362da5ed8fc593cfbc7f5e4442f3160d010f5c))


### Features

* **rulesets:** keep force-push and deletion blocked for the release App ([db7b64f](https://github.com/hegemony-sh/hegemony/commit/db7b64f5274c24fa424167a0e662338293bcb500))

# [1.0.0-rc.25](https://github.com/hegemony-sh/hegemony/compare/v1.0.0-rc.24...v1.0.0-rc.25) (2026-12-01)


### Bug Fixes

* **agents:** block --force-with-lease with an explicit lease again ([1b4f540](https://github.com/hegemony-sh/hegemony/commit/1b4f540d470ba803a8e669d45ed82dfb9b7f6ce0))
* **agents:** close three gaps the hook review found ([1090d5b](https://github.com/hegemony-sh/hegemony/commit/1090d5b80edc3399dc6feb98193e43f513c32f98))
* **agents:** run the agent hooks in Claude Code and fix their false blocks ([d702b3a](https://github.com/hegemony-sh/hegemony/commit/d702b3ad2e4ea9eabee1dcaacef3394c8f302eba))
* **api:** refuse an empty git path where one is required ([af87953](https://github.com/hegemony-sh/hegemony/commit/af879539f3d57ef96d796b5708d52d7455ff248e))
* **ci:** report collection errors and broken reports cleanly ([d47e196](https://github.com/hegemony-sh/hegemony/commit/d47e1966225c345ae71036f022c1c9f719fabfd9))
* **deploy:** keep keycloak-init's admin one-time code in line with the realm ([3a00b2c](https://github.com/hegemony-sh/hegemony/commit/3a00b2c26d42bae284075d85582677f64021e606))
* **deploy:** stage keycloak-init's changes to a bound MFA flow ([52e43d0](https://github.com/hegemony-sh/hegemony/commit/52e43d0331346b04f7223f3acc3fbcf511c1a14c))
* **docs:** stand the fixture check down when handler wheels are missing ([bc38e6d](https://github.com/hegemony-sh/hegemony/commit/bc38e6d679be1d00ca453417a4805523a7f29f8e))
* **release:** accept a release candidate as the platform version ([2d5ab9f](https://github.com/hegemony-sh/hegemony/commit/2d5ab9f4824bb46a60f2f3d71efa9e71f85ee819))
* **release:** hold every pinned release in the bump's lock ([c061b17](https://github.com/hegemony-sh/hegemony/commit/c061b17799696c46ecdf4f0b6f597aee92f66f91))
* **release:** lock the pinned plugin release exactly and drop stale checkouts ([b2b93ef](https://github.com/hegemony-sh/hegemony/commit/b2b93ef11941441d571a899ed90f6734c4af8e35))
* **sbom:** never pair the project URL with a distributor's name ([f50ecac](https://github.com/hegemony-sh/hegemony/commit/f50ecac29d63f53520a3e01f5640101c522ef629))
* **ui:** update react-router and cross-spawn past published advisories ([bcb6529](https://github.com/hegemony-sh/hegemony/commit/bcb6529e724812c6a84cdd9b7232288b47f2be94))


### Features

* **sbom:** let distributors name the SBOM supplier ([be05c73](https://github.com/hegemony-sh/hegemony/commit/be05c738ba3a91a1fc0f96d9d50dbc0ed7a7e9e6))

# [1.0.0-rc.24](https://github.com/hegemony-sh/hegemony/compare/v1.0.0-rc.23...v1.0.0-rc.24) (2026-11-30)


### Bug Fixes

* **release:** accept only PyPI in the lock check; keep plugin links ([0db40b1](https://github.com/hegemony-sh/hegemony/commit/0db40b187037481fa77ca7eb973a947ec4fcd07b))


### Features

* **policy:** name 1.x the intended first LTS line and adopt a compatibility policy ([fc604ca](https://github.com/hegemony-sh/hegemony/commit/fc604ca34ff400db2db18a423b8496d1e3709fa2))


### Reverts

* undo the two 1.0.0-rc.1 release commits that never released ([74cb6ee](https://github.com/hegemony-sh/hegemony/commit/74cb6ee645514bd1082678a73589692427be4aa5))

<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Changelog

Releases start at 1.0.0. The notes of each release are added above this text and are also published on the [Releases page](https://github.com/hegemony-sh/hegemony/releases).
