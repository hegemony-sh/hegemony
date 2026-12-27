# [1.1.0](https://github.com/hegemony-sh/hegemony/compare/v1.0.3...v1.1.0) (2026-12-27)


### Bug Fixes

* **api,perf:** act on the second review of the API processes change ([1fe66c6](https://github.com/hegemony-sh/hegemony/commit/1fe66c6b3bd4c15fb1bf45ce0fd55d6958d9cd01))
* **api,perf:** act on the third review of the API processes change ([798e98c](https://github.com/hegemony-sh/hegemony/commit/798e98c23c34af6bd8cb0e952c2af46fabe57367))
* **api,perf:** lock the Git cache index across API processes ([68250ed](https://github.com/hegemony-sh/hegemony/commit/68250edf0d5e5febc61614e155381150dd43c0d9))
* **api,ui:** close review gaps in resumable uploads ([1c5be5d](https://github.com/hegemony-sh/hegemony/commit/1c5be5d3cddf4f7de318a2b4f263de895019fb2f))
* **api,ui:** export step config under params, keep container options ([79e0d48](https://github.com/hegemony-sh/hegemony/commit/79e0d48cf75485d91f47e127ae7ea7596990063f))
* **api,ui:** keep step settings under params, deprecate config ([b15e71f](https://github.com/hegemony-sh/hegemony/commit/b15e71f7ca0a80bb1df9fe8ab3eb100786f4f506))
* **api,ui:** leave malformed params to the schema, keep __proto__ keys ([f4bcc3e](https://github.com/hegemony-sh/hegemony/commit/f4bcc3e39974ff773aeb9cea0d0c786844ebad72))
* **api,ui:** make resumable uploads work on PostgreSQL and recover ([5f922c5](https://github.com/hegemony-sh/hegemony/commit/5f922c585b036614338cf140730a2fdc365450fe))
* **api,ui:** restore under the checked name and keep batch tags right ([71885b9](https://github.com/hegemony-sh/hegemony/commit/71885b97fd7f73e708d88ce2189bb1587f7f8e3f))
* **api,worker:** bind approval checks to their step run; override only by its route ([ed66528](https://github.com/hegemony-sh/hegemony/commit/ed66528406d3aa988f663a99935baf0ac0b43e0a))
* **api,worker:** recover external decisions and check the settings the worker runs ([c9caa41](https://github.com/hegemony-sh/hegemony/commit/c9caa4105a116a791b41a50420090859598f57c4))
* **api:** accept the 1.0 names of the renamed ticket store settings ([4973d6a](https://github.com/hegemony-sh/hegemony/commit/4973d6a6a948af06a019fd10abd4c6b1c5f62e9f))
* **api:** announce a run cancelled twice at once only once ([9b8ec08](https://github.com/hegemony-sh/hegemony/commit/9b8ec080e4f2bdca6f9672b8df96b8d406494d01))
* **api:** clean up run sources on any failure and keep store outages retryable ([906ad82](https://github.com/hegemony-sh/hegemony/commit/906ad828f9d38cb9fc145c440e90b010daaea38d))
* **api:** close the retention, preset and lease gaps in the audit stream ([ad90dfe](https://github.com/hegemony-sh/hegemony/commit/ad90dfeebf4fb0d9445558d60d715b04d0dd8bad))
* **api:** correct audit stream lag, counters and collector config ([54b90d9](https://github.com/hegemony-sh/hegemony/commit/54b90d9880a7b124f48520e9621403f5bc8dac00))
* **api:** deliver an external approval's override when its signal failed ([81eaf63](https://github.com/hegemony-sh/hegemony/commit/81eaf6328dc3a3758385af9904b7c74d1bd4b200))
* **api:** do not refuse a flow over the host's own _approval key ([11d7fb9](https://github.com/hegemony-sh/hegemony/commit/11d7fb97bac4088d1ebc46da2c4d1d836cfa5727))
* **api:** give a provider one shape of options at commit and at run time ([6ae0b06](https://github.com/hegemony-sh/hegemony/commit/6ae0b06f6cd98adc28408dcab224dfa407ab02d6))
* **api:** issue session tickets on a Redis server again ([2491a16](https://github.com/hegemony-sh/hegemony/commit/2491a16de44f25a1ae896c76557fd41a991fc8e7))
* **api:** keep an unclaimed upload object instead of deleting it ([dfe9420](https://github.com/hegemony-sh/hegemony/commit/dfe9420be50be9c4e209bd134ada1b1fb3d2ff5f))
* **api:** keep audit seq numbers unique across retention and report backlog ([92e2fd4](https://github.com/hegemony-sh/hegemony/commit/92e2fd4ca1fe9bbf88fa481bb6bc73860eeb15c0))
* **api:** keep connection checks off the event loop and in time ([4820d2f](https://github.com/hegemony-sh/hegemony/commit/4820d2faea402f35474132f670dc9fd5589665c7))
* **api:** keep resumable upload records until store cleanup succeeds ([040b6b8](https://github.com/hegemony-sh/hegemony/commit/040b6b851e7195b9ad7e64eb28471cf55d433786))
* **api:** keep shortening audit details past an earlier digest ([7c4bb8e](https://github.com/hegemony-sh/hegemony/commit/7c4bb8ed9ea099e0f3003c65a82b3c5331fc7290))
* **api:** keep the stream lease during sends and resolve sinks off the loop ([eaf7e2c](https://github.com/hegemony-sh/hegemony/commit/eaf7e2c9c3fc310b97bd62efcd2f987287acacff))
* **api:** leave a plugin's own sources setting to its step ([a8a6345](https://github.com/hegemony-sh/hegemony/commit/a8a63450e2d2e4484a89368f09cd3325caebc0b0))
* **api:** let go of a secret backend client when its check ends ([a79e676](https://github.com/hegemony-sh/hegemony/commit/a79e67656dd50f6fe369e896fbbc4711656d7e52))
* **api:** lock before the rename check and sign the download name ([f26368d](https://github.com/hegemony-sh/hegemony/commit/f26368de9e3e3fe95cf86cbd3d3ed84dc500f0e1))
* **api:** make two Retry-After values exact ([1c4189f](https://github.com/hegemony-sh/hegemony/commit/1c4189f578171744d7192ce88905b4a1a01f0645))
* **api:** mark a harmless log line for the security scan ([4e64cf5](https://github.com/hegemony-sh/hegemony/commit/4e64cf5c69c3bdc5aa3e4e6ad60624a01af59464))
* **api:** pin run sources outside the run-limit lock and harden their handling ([223924d](https://github.com/hegemony-sh/hegemony/commit/223924df0ddcd00cf48f1ece779dd2e7823c2177))
* **api:** read each staging prefix to its end when sweeping uploads ([eaf04e6](https://github.com/hegemony-sh/hegemony/commit/eaf04e6106489fed182c82587f326150835d0bba))
* **api:** read export headers and page from one snapshot ([79d7b4d](https://github.com/hegemony-sh/hegemony/commit/79d7b4d3bfac06262afc800376b0d9292f4ba2cf))
* **api:** read merged step settings in the loop check, keep aliases ([d974e1c](https://github.com/hegemony-sh/hegemony/commit/d974e1c76b5b58a8c219c15d6e5c78753748a792))
* **api:** read repository credentials off the event loop ([f90aac2](https://github.com/hegemony-sh/hegemony/commit/f90aac2943957ff9bd1d98c64fc16355e43d7f32))
* **api:** refuse file sources that clash or outgrow their recorded size ([5bbb559](https://github.com/hegemony-sh/hegemony/commit/5bbb55938a23b894415fafcdd96b0e0a19d8996a))
* **api:** refuse renaming a file a running step is downloading ([b69c7a6](https://github.com/hegemony-sh/hegemony/commit/b69c7a6656c1a437a1606369d084a81b2d6929e9))
* **api:** regenerate the API contract for the disable-only sink update ([431b30d](https://github.com/hegemony-sh/hegemony/commit/431b30d6e8ddb371277f44819d831fa1bad77c81))
* **api:** remove an upload's object when the late check saves no row for it ([f3b5c79](https://github.com/hegemony-sh/hegemony/commit/f3b5c7996e383737a7c814b447705586284d1388))
* **api:** report a sink host that does not resolve as a failure that may pass ([0a64808](https://github.com/hegemony-sh/hegemony/commit/0a64808db41dbb0f6199bb77d8c80392add878df))
* **api:** report why an inventory sync started by a flow failed ([d1468ca](https://github.com/hegemony-sh/hegemony/commit/d1468ca52edbc0a1ef899da564f7a34d46a06d06))
* **api:** send run.resumed for a Pause step after a step-mode pause ([1143799](https://github.com/hegemony-sh/hegemony/commit/114379903158fc192c3ca486feda594fc535df6a))
* **api:** send to each audit sink on its own and fence outcomes by revision ([2fd4c07](https://github.com/hegemony-sh/hegemony/commit/2fd4c075a73ab6f1f88824ce90f6e073edac13c0))
* **api:** show a verdict an approval cannot take, and keep an override's mark ([a9c605d](https://github.com/hegemony-sh/hegemony/commit/a9c605daef31a5fadb0e921e171a2c7a0c350d4c))
* **api:** sign in again before a secret backend counts as failing ([0b4051c](https://github.com/hegemony-sh/hegemony/commit/0b4051c392d7ff64f3e6ad10ee5f7c39147b4c01))
* **api:** sign in again when a cached secret backend login ended early ([31b304e](https://github.com/hegemony-sh/hegemony/commit/31b304eb97dea4037639b625c49eb3d353e52707))
* **api:** start audit sends before the metrics read ([10ee4b8](https://github.com/hegemony-sh/hegemony/commit/10ee4b84fc1976961f559a4df5b97c47397b295f))
* **api:** stop a download link once its file is replaced in place ([1ed3bd7](https://github.com/hegemony-sh/hegemony/commit/1ed3bd7aecca8524efef8fa2a175f2e97350681f))
* **api:** stop claiming the audit stream lease when passes fail ([f190762](https://github.com/hegemony-sh/hegemony/commit/f1907623256c6970de0d5a504c822f3f0a0f0d52))
* **api:** stop loading a file source's folder past the file limit ([15a5697](https://github.com/hegemony-sh/hegemony/commit/15a56973a3e69880baa8a51aa4096b09b4445f34))
* **api:** stop platform health failing secret backends that work ([2e0c7d6](https://github.com/hegemony-sh/hegemony/commit/2e0c7d6c9b32bc6b85ca9db7257057a910796a06))
* **api:** sweep every page and spare uploads of repositories sharing a prefix ([65aac0c](https://github.com/hegemony-sh/hegemony/commit/65aac0cdb59140a9b6a09f09ee808ee6ce96c41a))
* **api:** sweep staged multipart uploads that no upload record names ([a85f6a2](https://github.com/hegemony-sh/hegemony/commit/a85f6a2d7a5f927e239e1bfaa4481cf18a198a74))
* **api:** write a CEF field label only with its value ([5768267](https://github.com/hegemony-sh/hegemony/commit/5768267f1df3b6b47ae8940c282186889000bd05))
* **auth:** darken password field groups on every keycloak page ([1a66067](https://github.com/hegemony-sh/hegemony/commit/1a6606777067a91c40424f803dde94c7f53d49e4))
* **auth:** keep the platform auditor token working when the default org is off ([52cd274](https://github.com/hegemony-sh/hegemony/commit/52cd27486df2d4ab94ac68e608bd8f4f096c8aea))
* **auth:** name the missing default org for a platform auditor token ([4f9d90f](https://github.com/hegemony-sh/hegemony/commit/4f9d90fe84623c2e2ee290fbcf9314fae3ee546a))
* **auth:** record no failed login for another registry's service name ([9074020](https://github.com/hegemony-sh/hegemony/commit/9074020d8223c514f1fbf4d3d8822dda22aa2153))
* **auth:** stop counting the registry's POST login as a failed one ([b5b9b30](https://github.com/hegemony-sh/hegemony/commit/b5b9b30ce024c45289d5d80d9fd81acdb2ef0e9b))
* **auth:** style keycloak pages beyond sign-in in the dark theme ([02ec95c](https://github.com/hegemony-sh/hegemony/commit/02ec95cecb4fb79a9f46491af809361accdc6ea2))
* **ci:** count digests as image digests only on image lines ([69fcbfb](https://github.com/hegemony-sh/hegemony/commit/69fcbfbf08d7b9e1879c31faef96dbe66b5c442b))
* **ci:** cover more compose forms in the stack scan and correct its docs ([b01e849](https://github.com/hegemony-sh/hegemony/commit/b01e84905140465e137a36c509a532a1e74bc67d))
* **ci:** exempt only image digests from the docs freshness gate ([18565e3](https://github.com/hegemony-sh/hegemony/commit/18565e36083078d887d9c464b5c1e7d0269f360e))
* **ci:** let a third-party test file keep its Apache-2.0 licence ([8d75b97](https://github.com/hegemony-sh/hegemony/commit/8d75b97f6e11e6a14eb908c5158707826ab4afd2))
* **ci:** match RUN image mounts in RUN's options only ([26c85a8](https://github.com/hegemony-sh/hegemony/commit/26c85a8df0e7ea459195d55183af070aacebe092))
* **ci:** read ARG and digest uses from the image reference alone ([0c137ac](https://github.com/hegemony-sh/hegemony/commit/0c137ac1b4eb3ed8a7433313cac843203b4cb457))
* **ci:** read HTML licence headers and test-local REUSE annotations ([d571fc6](https://github.com/hegemony-sh/hegemony/commit/d571fc6617c9973bf7051af38b5a3a1685f5370a))
* **ci:** strip YAML quotes and comments from stack scan targets ([72ebba9](https://github.com/hegemony-sh/hegemony/commit/72ebba984967feb954fc52bb8a131549ebb2b12f))
* **ci:** treat only a compose service's image key as an image ([1955517](https://github.com/hegemony-sh/hegemony/commit/1955517bd8febc9e945b45b4df2065c92c5518ab))
* **core:** bound the wait a Retry-After can ask for ([1b204c8](https://github.com/hegemony-sh/hegemony/commit/1b204c8ae50c571ab6ae53b5e8238272953aec98))
* **core:** check the value's own delimiters before lexing ([3c15ee0](https://github.com/hegemony-sh/hegemony/commit/3c15ee0e98677bd4f5f29408e19ba83ab50d755f))
* **core:** detect whole Jinja expressions with the lexer ([8b59dbd](https://github.com/hegemony-sh/hegemony/commit/8b59dbde104a081b251a10dcf03d87aa9cd7924c))
* **core:** lex with the sandboxed template environment ([ce7d0f6](https://github.com/hegemony-sh/hegemony/commit/ce7d0f62912e99b6b6a4ac64449d71af341d1cc5))
* **core:** satisfy Bandit on the lexing environment ([fd0cb2f](https://github.com/hegemony-sh/hegemony/commit/fd0cb2fa68968db180b57cb0d2f675a83f344806))
* **core:** survive an unreadable Retry-After date ([87f429c](https://github.com/hegemony-sh/hegemony/commit/87f429cbbefd665a364673a49e67e2ca429c8da1))
* **db:** give audit_sinks.status a plain string server default ([6d35ae0](https://github.com/hegemony-sh/hegemony/commit/6d35ae07577dac9144f6a232ff9cc0555a14a686))
* **db:** renumber the external approvals migration to 008 ([a46514b](https://github.com/hegemony-sh/hegemony/commit/a46514bfee39c99408e47e4264ee4310057d43ff))
* **deploy:** build worker Go binaries with Go 1.26.12 and x/net 0.64.0 ([719e724](https://github.com/hegemony-sh/hegemony/commit/719e7244877c2f40c63ac3e307aa19236fea26e4))
* **deploy:** drop the path after a webhook token in the UI access log ([96009b0](https://github.com/hegemony-sh/hegemony/commit/96009b0fcbc863d17380fceb9b7e32261589b684))
* **deploy:** harden the production auth check and hostname script ([974f232](https://github.com/hegemony-sh/hegemony/commit/974f2321c42a61eea799bab18970476198342f43))
* **deploy:** keep the auth check from removing production volumes ([c05dc50](https://github.com/hegemony-sh/hegemony/commit/c05dc50e18ae35313ba5a200a3ecc04a2c47c24b))
* **deploy:** keep the bundled OpenBao CA key in a volume of its own ([c761fdf](https://github.com/hegemony-sh/hegemony/commit/c761fdfa0845df6a5796189232d3e3d253a35ebd))
* **deploy:** make OpenBao certificate renewal safe for supplied material ([267b973](https://github.com/hegemony-sh/hegemony/commit/267b97302555257ba124018707e605da65252257))
* **deploy:** move log shipping to a log-shipper alone on its own network ([01fdf26](https://github.com/hegemony-sh/hegemony/commit/01fdf264c4d8d7c9e05d8c37b06f93b7b9dc57e3))
* **deploy:** never ship the openbao-token helper's output ([7331178](https://github.com/hegemony-sh/hegemony/commit/7331178cec4e9a5eddfc20260f5a736286105526))
* **deploy:** pass a Keycloak hostname in the production stack ([6f7b743](https://github.com/hegemony-sh/hegemony/commit/6f7b74340ef108b5ea2ee5e57e164852ae46fe3f))
* **deploy:** pick the log driver from every SERVICES and env file spelling ([2323018](https://github.com/hegemony-sh/hegemony/commit/2323018b6eff61950f18b08b63bf144136106643))
* **deploy:** publish the OpenBao server key and certificate as a pair ([d82612b](https://github.com/hegemony-sh/hegemony/commit/d82612b60cc7d4a82ce19877309efb162723ef71))
* **deploy:** raise go-openapi yamlutils in the worker's buildx build ([03b6e1e](https://github.com/hegemony-sh/hegemony/commit/03b6e1ebf33a2f323dd2e7d55a8cd0aa58f3d6a7))
* **deploy:** read audit sink alerts from the lease holder only ([9dc2c06](https://github.com/hegemony-sh/hegemony/commit/9dc2c06f39e514fba64a78322a6fc573e42e6520))
* **deploy:** remove the base image's pip from the python images ([2411702](https://github.com/hegemony-sh/hegemony/commit/241170275a351ddf2ea4ab135154c1c24808b900))
* **deploy:** renew the bundled OpenBao certificate without an operator ([9a1fffc](https://github.com/hegemony-sh/hegemony/commit/9a1fffce35a24011d37bad22c6cd2759611314a8)), closes [#11](https://github.com/hegemony-sh/hegemony/issues/11)
* **deploy:** require busybox 1.37.0-r35 in the ui image ([e1f53e1](https://github.com/hegemony-sh/hegemony/commit/e1f53e10775b09f7b9a11d8541e019ba55c91129))
* **deploy:** ship only this stack, keep rotated lines, resend on backpressure ([678c017](https://github.com/hegemony-sh/hegemony/commit/678c0170308bfe9b3743a6c41762120f5902bb9f))
* **deploy:** supervise ulogd so its last lines reach the log ([4cf0d86](https://github.com/hegemony-sh/hegemony/commit/4cf0d863572b486329ff69a4853df494f959d3cc))
* **deploy:** write UI access log and egress-nflog log as JSON ([c06ea33](https://github.com/hegemony-sh/hegemony/commit/c06ea33703d0e75e5ae461686d198197dcca8ac4))
* **deps:** bump es-toolkit to 1.54.0 ([ce932a7](https://github.com/hegemony-sh/hegemony/commit/ce932a739c8aefa8cccd8b293d6be7a09a8cf179)), closes [#199](https://github.com/hegemony-sh/hegemony/issues/199)
* **deps:** update Keycloak to 26.8.4 and OpenBao to 2.7.4 ([568e913](https://github.com/hegemony-sh/hegemony/commit/568e9135112b8ca2a77f1bce5d7384ff1c3689da))
* **docs,tests:** regenerate docs for external approvals and name shared fixtures ([3181614](https://github.com/hegemony-sh/hegemony/commit/3181614658bd0bd8828e308c22ba17df77106812))
* **docs:** drop duplicate RBAC links from the docs index ([5194876](https://github.com/hegemony-sh/hegemony/commit/5194876e24047bcb749f801c09c45d349e5612cf))
* **docs:** keep screenshots with a malformed PNG header ([e971c58](https://github.com/hegemony-sh/hegemony/commit/e971c584b87523ab486ee6d185b1b3b929c6c889))
* **files:** check names again under the lock and on restore; report bad drops ([dc7b7f8](https://github.com/hegemony-sh/hegemony/commit/dc7b7f8ffffd0ba44e1b94fcc57c19872df37286))
* **files:** keep batch tags in step and refresh the upload's repository ([ec5adf5](https://github.com/hegemony-sh/hegemony/commit/ec5adf5dd517f3c8a72e80b7202c331bf78e9ec0))
* **flows:** address review findings on role_member narrowing ([770d5a6](https://github.com/hegemony-sh/hegemony/commit/770d5a6373448313f196e052389f4196d6e8b40a))
* **flows:** check step transport on every node and at commit ([4d446e7](https://github.com/hegemony-sh/hegemony/commit/4d446e70e54e33721e3b40483a558d203d4ed0fe))
* **flows:** gate role_member at commit and render it without helpers ([d8aa621](https://github.com/hegemony-sh/hegemony/commit/d8aa6219cd5b717cbb1166b840c1811d3d9d2a35))
* **flows:** harden role_member target narrowing after review ([2db6769](https://github.com/hegemony-sh/hegemony/commit/2db67697cf5ccab7f369ad0dcb0804e8244e3fc9))
* **inventory:** count only sites a sync changed as updated ([3bc02fa](https://github.com/hegemony-sh/hegemony/commit/3bc02fa8f1789e66da0d86c91dd6405f74a72abb))
* **inventory:** refuse an empty or blank winrm block from a provider ([6e6647f](https://github.com/hegemony-sh/hegemony/commit/6e6647f40c3516d0ab4f28c8dee8298fc2420b2f))
* **legal:** hold vendored files' packages and licence texts to the rule ([a1609ed](https://github.com/hegemony-sh/hegemony/commit/a1609edf68a29202101ce361f0f5b5f81b50f9e0))
* **openbao:** give the internal CA a key usage, and repair old ones ([93e5f01](https://github.com/hegemony-sh/hegemony/commit/93e5f01807611077e709a5956647b89d853f2dfa))
* **openbao:** keep the server key and certificate together across a stopped run ([bc1eba2](https://github.com/hegemony-sh/hegemony/commit/bc1eba2dbfb29aa27d88fbdda72e76015a049267))
* **openbao:** restore the old TLS pair when a write fails halfway ([8538185](https://github.com/hegemony-sh/hegemony/commit/85381856bf2318b2dba2792a7184b458f27f796a))
* **perf:** avoid keep-alive races and a missing trace collector ([8edd2a3](https://github.com/hegemony-sh/hegemony/commit/8edd2a3641db833df233c97e550c3214be74a9ab))
* **perf:** count refused starts per phase and catch late-finishing runs ([55f2734](https://github.com/hegemony-sh/hegemony/commit/55f27346985329b96c8e38256a4d824f93de7e99))
* **perf:** keep chart numbers out of exponent form ([8c07575](https://github.com/hegemony-sh/hegemony/commit/8c07575f0725411d7e6ca6a147b97f5542430a81))
* **perf:** portable stack script, zero bursts when skipped, clearer docs ([f07b09a](https://github.com/hegemony-sh/hegemony/commit/f07b09a57430e5aa991b7ec05fea3a3d634cd4d9))
* **perf:** report cleared runs and use the configured API port ([99395d0](https://github.com/hegemony-sh/hegemony/commit/99395d04f0769a50e2e902504b178f9e68d6da1a))
* **perf:** retry reading runs back when the API drops a connection ([8c829d6](https://github.com/hegemony-sh/hegemony/commit/8c829d616b416727ea616e1e214d107cba73468a))
* **registry:** name each repository in the search token and bump zot to 2.1.23 ([fec60a7](https://github.com/hegemony-sh/hegemony/commit/fec60a7eb94f5c3e9d4ad2309cb01f51f474cd94))
* **registry:** read the catalog in one request and page searches without a signer ([aed7ebf](https://github.com/hegemony-sh/hegemony/commit/aed7ebfbe3560fec7ecc7e828dcf0ef8fbe2876e))
* **release:** check every conditional pin, and keep exceptions only on a missing wheel ([02335f9](https://github.com/hegemony-sh/hegemony/commit/02335f95fadbcf565052a7aaf4aa0f76cada90c1))
* **release:** count feat! as a breaking change ([4d9a0e4](https://github.com/hegemony-sh/hegemony/commit/4d9a0e44a8c72561e8f57ab23fa9f58b7d27e0ff))
* **release:** count only a real footer as a breaking change ([99e6506](https://github.com/hegemony-sh/hegemony/commit/99e6506f99efd81575f851cfa5b87ffcc65e1d93))
* **release:** keep a breaking note that looks like a trailer ([3c01e18](https://github.com/hegemony-sh/hegemony/commit/3c01e18590135da9217c3657dd2165dac7ab5bfa))
* **release:** read the breaking marker only from the header ([2bb491a](https://github.com/hegemony-sh/hegemony/commit/2bb491a596bb9bd7e4877ee4ad02fe8ce02148a4))
* **release:** refresh the licence map in the plugin pin bump ([870c163](https://github.com/hegemony-sh/hegemony/commit/870c16375a2f61fc8894c54c785f16dd47b54a8e))
* **runs:** act on the first review of step mode ([84cd8e9](https://github.com/hegemony-sh/hegemony/commit/84cd8e96fc67f096823fe61ee7503837f97574a4))
* **runs:** act on the second review of step mode ([d71f735](https://github.com/hegemony-sh/hegemony/commit/d71f735c892ba9afad88888794b6dc9bfe56d022))
* **runs:** record step-mode pauses strictly and lock the turn-off ([588c14a](https://github.com/hegemony-sh/hegemony/commit/588c14a946be1f6735b819513d7793323fc42a78))
* **runs:** send run.resumed only when the pause sent run.paused ([375e930](https://github.com/hegemony-sh/hegemony/commit/375e9302581eaf7d7bba8be16eb44ef953a60c2c))
* **security:** accept the private CAs that 1.0 accepted ([6e5580b](https://github.com/hegemony-sh/hegemony/commit/6e5580badfc4b26aee932cb3ba65fbd2f8bece46))
* **sync:** accept a cache path that another request removes ([fd8ddfc](https://github.com/hegemony-sh/hegemony/commit/fd8ddfca7a77df4fb9a3a1ca1d992b495d138a87))
* **sync:** show a flow from 1.0 as unchanged when it is ([2ef4b05](https://github.com/hegemony-sh/hegemony/commit/2ef4b057f361a7ad58b40f993b2ac8e05be6c9e5))
* **ui,api:** keep paged lists recoverable and site sources consistent ([587bb8b](https://github.com/hegemony-sh/hegemony/commit/587bb8b1e6b47cd25e9d61f616f5702e6b173573))
* **ui:** add a Git source only once the repository list has loaded ([d24b372](https://github.com/hegemony-sh/hegemony/commit/d24b37284b230b54bcc4e13c511ce62a1386e1a7))
* **ui:** address review of the external approvals UI ([c47148b](https://github.com/hegemony-sh/hegemony/commit/c47148b37029d87527d784383ef353afaa359ae5))
* **ui:** close gaps in the file browser found in review ([e393355](https://github.com/hegemony-sh/hegemony/commit/e393355f27a46ba58d17dcdab904db6062293017))
* **ui:** copy file refs as JSON, keep tag dialog on screen ([7662a39](https://github.com/hegemony-sh/hegemony/commit/7662a3985d9e16ca0bf47090774716ae63e79ed1))
* **ui:** count restored sites and refresh totals after a provider sync ([35cac25](https://github.com/hegemony-sh/hegemony/commit/35cac25d1176300e97545de6835dfbb4be7f95a0))
* **ui:** drop string controls whole, default unsupported colors ([9a04b6d](https://github.com/hegemony-sh/hegemony/commit/9a04b6deb7f3b67a3a1562a054d08b2059ec9adf))
* **ui:** give the API tokens page its Back to Settings link ([8552a88](https://github.com/hegemony-sh/hegemony/commit/8552a88e3f77f9bf8a6629b5b5eb1e0963fec7d2))
* **ui:** give up on a Retry-After too long for a number ([164e5cd](https://github.com/hegemony-sh/hegemony/commit/164e5cd86878d1aec30002c4667907187ec17b80))
* **ui:** keep a file upload when the session ends ([6bc9e5e](https://github.com/hegemony-sh/hegemony/commit/6bc9e5edf8cca1eae9f92f6406a45a50078b1c3e))
* **ui:** keep a refused tag name with its own query filter ([c3aaa31](https://github.com/hegemony-sh/hegemony/commit/c3aaa311038ddc47b0c5d56dd08568e38dc37aa5))
* **ui:** keep a whole number too large for JavaScript as typed ([2f75a81](https://github.com/hegemony-sh/hegemony/commit/2f75a816e82f09a236f4ea287158124c0507f06d))
* **ui:** keep objects and lists in step settings intact ([d5147b5](https://github.com/hegemony-sh/hegemony/commit/d5147b5f8cd056c6817d6caec523e89990411502))
* **ui:** keep other ticked files after a row action ([10e16ab](https://github.com/hegemony-sh/hegemony/commit/10e16aba40cb763d32acb02c0dc5c8548ba87d7b))
* **ui:** keep run graph nodes clickable during live updates ([1410505](https://github.com/hegemony-sh/hegemony/commit/1410505f6682c5983a57fd9a39271c22541b7df4))
* **ui:** keep the next step named when an approval is decided ([1c061ef](https://github.com/hegemony-sh/hegemony/commit/1c061ef0cef650a014b38de3b5ee734fc5e323fd))
* **ui:** keep the run graph while the same run loads again ([aca55ea](https://github.com/hegemony-sh/hegemony/commit/aca55ea26c1ac7210f94496e3d83ed17409f0873))
* **ui:** key remembered uploads by the whole attributes, not a digest ([f1aed10](https://github.com/hegemony-sh/hegemony/commit/f1aed1093e4cfc8978e4fdca8b9127568d277b25))
* **ui:** let an audit sink whose plugin is gone be turned off ([4f677e5](https://github.com/hegemony-sh/hegemony/commit/4f677e5ed26dcc039843d85e8063ff797b26a3c7))
* **ui:** list every role_member value of a role in the flow editor ([89e4a4e](https://github.com/hegemony-sh/hegemony/commit/89e4a4e7436351639e0e456ae1e80832ff0a05b9))
* **ui:** live approval dialog, flow context for provider fields ([5b537fb](https://github.com/hegemony-sh/hegemony/commit/5b537fb167cd5b8adeedd39debbf7bc5f657d9eb))
* **ui:** name the default device query in the run form field ([2de98eb](https://github.com/hegemony-sh/hegemony/commit/2de98eb7fb77361068331fe3ccb005347be1f3ac))
* **ui:** order tag saves per stored file, across upload batches ([b79c4b2](https://github.com/hegemony-sh/hegemony/commit/b79c4b2e67c06d11922608e114e41402892c4c16))
* **ui:** read and undo step fields that store more than one value ([9464e8e](https://github.com/hegemony-sh/hegemony/commit/9464e8e0a867c2a188ef2b700b4038f26fa4dcea))
* **ui:** read query filter names the way the server does ([1bcd022](https://github.com/hegemony-sh/hegemony/commit/1bcd0223581c91cc51e7e9473dbd1b6846ea4b4e))
* **ui:** refresh the file browser after a file is edited or deleted ([8f9d573](https://github.com/hegemony-sh/hegemony/commit/8f9d5736c7e3a31d5ebf5d61902656330089912f))
* **ui:** say "decision" when an external system decides a decision node ([df067a2](https://github.com/hegemony-sh/hegemony/commit/df067a23f2ebc7c0f8cba9703a84f17c6f1681e0))
* **ui:** show one filter for tag names that differ only in spaces ([b773a90](https://github.com/hegemony-sh/hegemony/commit/b773a90e0db4b89640ebdfbc6addcddeb91ecbd3))
* **ui:** show Referenced by only to users who may read it ([a04cab7](https://github.com/hegemony-sh/hegemony/commit/a04cab72a348f542dc70f476724f60bd180adca5))
* **ui:** show the insert-variable button when a field frame is hovered ([3029ebf](https://github.com/hegemony-sh/hegemony/commit/3029ebf64534f41ecbc5dd8553329d8b29c60b39))
* **ui:** show why the API refused a flow commit ([d9de3bd](https://github.com/hegemony-sh/hegemony/commit/d9de3bd40858697791c1403cd1f0280b32033f10))
* **ui:** start a site's device list and referenced-by groups afresh on another page ([c1a4897](https://github.com/hegemony-sh/hegemony/commit/c1a48975783d6be9db5227f2e1e0711d9ce906a4))
* **ui:** theme tokens for ANSI colors, keep colon subparameters together ([56cde5c](https://github.com/hegemony-sh/hegemony/commit/56cde5cfc62643ece1caab7e691309335b01c0d7))
* **ui:** wait out a rate-limited upload status check ([d97c570](https://github.com/hegemony-sh/hegemony/commit/d97c570a6584c0c2b6596bbfceaf46c7009bbff1))
* **worker,ui:** obey Retry-After in the run-source and upload retries ([b813f33](https://github.com/hegemony-sh/hegemony/commit/b813f337d32ec72b5411f5a50db603ba293adbf0))
* **worker:** act on a saved decision when its approval times out ([596d346](https://github.com/hegemony-sh/hegemony/commit/596d346a243ff70704a2963f02a5d5b27bac82c9))
* **worker:** check WinRM hosts against the system store without trusted CAs ([d288513](https://github.com/hegemony-sh/hegemony/commit/d288513264e42e440eccf833638920403797a8a4))
* **worker:** end the approval watch when the workflow cancels it ([43bd044](https://github.com/hegemony-sh/hegemony/commit/43bd0443d1e70515126c6434253b3367fdfe36b1))
* **worker:** explain a WinRM login that may not open a shell ([912c739](https://github.com/hegemony-sh/hegemony/commit/912c73980483cc4eb345c3d63bfb98bea65302d3))
* **worker:** give opening a WinRM shell the connect budget ([2d6faa3](https://github.com/hegemony-sh/hegemony/commit/2d6faa3ebf4d4e32582f765d0226d17c0e44fb01))
* **worker:** hand shell steps their command lines as written ([83440ad](https://github.com/hegemony-sh/hegemony/commit/83440ad90190e010753d868b054138cbb31c45df))
* **worker:** keep a run cancelled when a step was running ([eb17d29](https://github.com/hegemony-sh/hegemony/commit/eb17d295b1cf29390b42be2d9e0ed8a9e53621ed))
* **worker:** keep a run going when its Pause times out ([4e0afe7](https://github.com/hegemony-sh/hegemony/commit/4e0afe76d9b535db5a045c78053b83fcc87080c4))
* **worker:** keep the run going when a rejection follows its wired output ([dac3626](https://github.com/hegemony-sh/hegemony/commit/dac3626a215dc76e8fc76b9c707fac9f4632881f))
* **worker:** keep the run going when a timeout follows its wired output ([7139571](https://github.com/hegemony-sh/hegemony/commit/7139571c092a789f9e4e462f4024afd26949990b))
* **worker:** keep watching when the approval check answer names no status ([5a2725f](https://github.com/hegemony-sh/hegemony/commit/5a2725fc4ceb148d974aa77deb8cb7efe48b5a6c))
* **worker:** let later steps read a decision's choice ([58f910a](https://github.com/hegemony-sh/hegemony/commit/58f910a01ee248c62da4bac16404ab7999a40698))
* **worker:** name approval outcomes and note unrouted window failures ([0e42c9e](https://github.com/hegemony-sh/hegemony/commit/0e42c9e3d0d3697203ff1406844e6dc86999ed1d))
* **worker:** name the failed step when a run ends on an unrouted failure ([da4216e](https://github.com/hegemony-sh/hegemony/commit/da4216ec2fa64770d9ca2e3e3730ed5e175e1d79))
* **worker:** never drop a queued WinRM stop, and refuse null WinRM options ([0c1ae28](https://github.com/hegemony-sh/hegemony/commit/0c1ae28982ab6973a7b63b92dcff209fd4ac8c9b))
* **worker:** outlast the pause after a rate-limited login ([7cd473d](https://github.com/hegemony-sh/hegemony/commit/7cd473dd6b79bd3941d24849171fcedab93027e5))
* **worker:** record a Pause step's event before the run shows paused ([b6af4ed](https://github.com/hegemony-sh/hegemony/commit/b6af4edab356a21f83b72acd04dbbf4cd85e6711))
* **worker:** redact the step's secrets from external approval checks ([60afef3](https://github.com/hegemony-sh/hegemony/commit/60afef3915e3e480eec4c092390732524310f12e))
* **worker:** refuse device and jump-host credentials below the redaction floor ([cdd1e9d](https://github.com/hegemony-sh/hegemony/commit/cdd1e9d77b51bfbbc67bcb4fe3202483540949a6)), closes [#12](https://github.com/hegemony-sh/hegemony/issues/12)
* **worker:** refuse WinRM redirects and free late or closed shells ([91975e9](https://github.com/hegemony-sh/hegemony/commit/91975e9393a4cd6bf153d3150cca8fd97976eb38))
* **worker:** report an unwired failed wait and apply its loop's policy ([a1c68ce](https://github.com/hegemony-sh/hegemony/commit/a1c68cec0459e03d8a295a4358db880b415ca719))
* **worker:** retry role_member narrowing when run data is missing ([282fb06](https://github.com/hegemony-sh/hegemony/commit/282fb0641e4670f4a0503cb8c63007c9ba9bfa62))
* **worker:** reword the ambiguous device name message ([a14cb65](https://github.com/hegemony-sh/hegemony/commit/a14cb65fddd11b3346434aec83f80e3b3eab8956))
* **worker:** splice destination title and body in one pass ([0442cff](https://github.com/hegemony-sh/hegemony/commit/0442cff4f6b3ab1baa9f1b84d51dba629f6b27f6))
* **worker:** start an external approval's watch again when it ends on its own ([a673be3](https://github.com/hegemony-sh/hegemony/commit/a673be3361a85d090fd8b5a87c5291d19e26cb1e))
* **worker:** start no more steps once a run is cancelled ([e145081](https://github.com/hegemony-sh/hegemony/commit/e145081613f34f5e320e12e318b623b0f2f55bb8))


### Features

* **api,perf:** run the API as several processes; name a full process ([187e569](https://github.com/hegemony-sh/hegemony/commit/187e5691364e1ff01a423f0106597ef455a7269f))
* **api,ui:** give a device its own gNMI port ([fcb7e08](https://github.com/hegemony-sh/hegemony/commit/fcb7e089cba8736ac92ccc0441313ab856a29feb))
* **api,ui:** resumable file uploads in chunks through the API ([087774a](https://github.com/hegemony-sh/hegemony/commit/087774aaa5473ea57dde3f22f410bf633ea2fb37))
* **api,ui:** show the health of secret backends and file repositories ([b23898b](https://github.com/hegemony-sh/hegemony/commit/b23898b4a752d3cb468283c5e20205f32408eb9f))
* **api,worker,ui:** send and obey Retry-After on HTTP 429 ([9b4e258](https://github.com/hegemony-sh/hegemony/commit/9b4e258050ea591c78606aa6c26c9a589953b837))
* **api:** decide approvals from external systems ([39a80b0](https://github.com/hegemony-sh/hegemony/commit/39a80b0d966b2da113de88d1a8a1dd6a42083ba9))
* **api:** export audit stream metrics and ship alert rules ([5bcb5b9](https://github.com/hegemony-sh/hegemony/commit/5bcb5b9e8ccd7bc9b4c2b4ae9e33d89816958e0c))
* **api:** export the audit log in journal order with a resumable cursor ([d5ff76a](https://github.com/hegemony-sh/hegemony/commit/d5ff76a1e263afc039257adf5ed8ca071228a616))
* **api:** keep audit-mirror log lines under Docker's 16 KiB split ([4ab8b0a](https://github.com/hegemony-sh/hegemony/commit/4ab8b0aa58b8f88e6f99e17493de8b01508ac8c4)), closes [#126](https://github.com/hegemony-sh/hegemony/issues/126)
* **api:** keep shared session tickets in Valkey ([350978e](https://github.com/hegemony-sh/hegemony/commit/350978e5747167622a29985e83d8ffa760d972b4))
* **api:** let approval providers check a decision's options at commit ([5199e64](https://github.com/hegemony-sh/hegemony/commit/5199e6496bcff41fd2483137b2b2910a44822a98))
* **api:** list a file repository's folders with their file counts ([1836b21](https://github.com/hegemony-sh/hegemony/commit/1836b217b9f80e2edf0e1007ec3a01f6f1ecbb17))
* **api:** list a run's pinned Git sources for the run page ([0dab99e](https://github.com/hegemony-sh/hegemony/commit/0dab99e01f04958b8065c80f5a1eea7c5018c2e5))
* **api:** pin file-repository folders as run sources, copied or linked ([f191306](https://github.com/hegemony-sh/hegemony/commit/f1913069f3a2e4915398e956f61133e7c71f0ded))
* **api:** pin Git run sources at run start ([2f50473](https://github.com/hegemony-sh/hegemony/commit/2f504739e787ff001881456add707d7d3854da4c))
* **api:** stream the audit log to platform-wide sinks ([42f767e](https://github.com/hegemony-sh/hegemony/commit/42f767eb51d073aeb998956a7d9de0c2bbcb0a06))
* **auth:** add a platform auditor token for the audit log ([b1c0774](https://github.com/hegemony-sh/hegemony/commit/b1c0774dd15935c6194ccf4be0cd8899542b8b1e))
* **ci:** let the docs freshness gate skip image digest-only changes ([a8fd508](https://github.com/hegemony-sh/hegemony/commit/a8fd508a05e8b950752ae488ea905544f72d96e6)), closes [#122](https://github.com/hegemony-sh/hegemony/issues/122) [#127](https://github.com/hegemony-sh/hegemony/issues/127)
* **ci:** scan each stack image at its resolved linux/amd64 digest ([522b60c](https://github.com/hegemony-sh/hegemony/commit/522b60cb961ae9667df78ca090f65aa2c7fb2e46))
* **deploy:** rotate container logs and ship them to a SIEM ([0d26dbb](https://github.com/hegemony-sh/hegemony/commit/0d26dbb36f9da0511acfef8a9297da67bbb58f88))
* **deploy:** ship container logs through Docker's fluentd driver ([49ef6bf](https://github.com/hegemony-sh/hegemony/commit/49ef6bf06265f4dd6f0e42eda900393d694ed458))
* **files:** drag-and-drop upload with progress into the open folder ([fe8d4a7](https://github.com/hegemony-sh/hegemony/commit/fe8d4a7c12612807a4917bb091c6e5b7f6adab07))
* **files:** rename files and drag them onto folders ([762c04f](https://github.com/hegemony-sh/hegemony/commit/762c04f569efb7921b62b59a6960d9e18342c1a4))
* **flows:** let a step override the device transport ([f4bc9fb](https://github.com/hegemony-sh/hegemony/commit/f4bc9fbf36e2758268fa7d42f773e6ecccb4cb33))
* **flows:** target devices of a role chosen at run time ([78cdd7a](https://github.com/hegemony-sh/hegemony/commit/78cdd7a95010e6ec5890ddf05d866a3f223b61db))
* **flows:** warn when a role_member device reads loop outside a loop ([41345c3](https://github.com/hegemony-sh/hegemony/commit/41345c3dc364c8cec79206f35fb7f4b9796ceba4))
* **inventory:** carry a device's gNMI port from inventory providers ([97c7567](https://github.com/hegemony-sh/hegemony/commit/97c7567fbedfdec264ee84619b520970ba7754f1))
* **inventory:** scope object-type record counts to one provider ([2b1e325](https://github.com/hegemony-sh/hegemony/commit/2b1e32597f0ac39497bddee514de323d287d978a))
* **inventory:** show what points at an object, a site's devices, and sort sites ([63b9a0b](https://github.com/hegemony-sh/hegemony/commit/63b9a0b3deaa9460de13a37fc63a3b8efa297577))
* **inventory:** take WinRM devices from inventory providers ([d41ee2e](https://github.com/hegemony-sh/hegemony/commit/d41ee2e2f259e42277f8fd69a76e2a3acb77682e))
* **perf:** run 30 s flows, wait out a ramp backlog, catch lost runs ([6637300](https://github.com/hegemony-sh/hegemony/commit/6637300d367ae4c8591986f8389aebdaf6d26657))
* **runs:** add step mode that pauses a run before each step ([a879dc2](https://github.com/hegemony-sh/hegemony/commit/a879dc22659223a5462dc90f03985cdb69ace810))
* **ui,api:** show plugin load errors and what each plugin adds ([55c4259](https://github.com/hegemony-sh/hegemony/commit/55c42591ab247269580da7c2c296dc7156e98112))
* **ui:** edit device queries in the form editor ([12da7a0](https://github.com/hegemony-sh/hegemony/commit/12da7a022f113e757ba043dfaf87ae74d446c699))
* **ui:** folder tree, row menu and bulk actions in the file browser ([fc0dd9f](https://github.com/hegemony-sh/hegemony/commit/fc0dd9ffbfcd88eccd4fd3140a9b915bad050cd8))
* **ui:** match the file browser layout to the redesign ([b4e4a43](https://github.com/hegemony-sh/hegemony/commit/b4e4a43eecb91f304480c52a17487352454b9159))
* **ui:** pick File Repository sources in a step's Sources field ([9dc451c](https://github.com/hegemony-sh/hegemony/commit/9dc451c532fdf226c952c05637d26cd52925df27))
* **ui:** pick Git sources in the step editor and show them on the run ([e07b692](https://github.com/hegemony-sh/hegemony/commit/e07b692d6c42217fb29fb016428c4c883ae255d6))
* **ui:** redesign inventory provider pages around health ([adbe3fe](https://github.com/hegemony-sh/hegemony/commit/adbe3feb75ba8ba7cea075b8b2e5e9318d2c58a5))
* **ui:** replace the step editor tabs with one column of cards ([8aa4751](https://github.com/hegemony-sh/hegemony/commit/8aa4751eefdda4fc524d7c5d3ac32f00e8a97f08))
* **ui:** share one file repository browser with server search and paging ([f51a438](https://github.com/hegemony-sh/hegemony/commit/f51a4387a6cb79fc2180accec58765208ccafc18))
* **ui:** show ANSI colors in step output logs ([7240916](https://github.com/hegemony-sh/hegemony/commit/7240916a52a8fec075aa0279cddaa8b33ba1ef8e))
* **ui:** show, override and configure external approvals ([a7bcc3e](https://github.com/hegemony-sh/hegemony/commit/a7bcc3e130b7e826f523b842888ced0d393e17a5))
* **worker,core:** watch approvals that an external system decides ([d376776](https://github.com/hegemony-sh/hegemony/commit/d376776a81274a9d464aeab8a4080928e55cc074))
* **worker:** check WinRM hosts against the organization's trusted CAs ([8465ce3](https://github.com/hegemony-sh/hegemony/commit/8465ce3de2f1b41146f3c1164f022de2ca655bb6))
* **worker:** open NAPALM sessions for the napalm steps ([124678f](https://github.com/hegemony-sh/hegemony/commit/124678f9df5f0a2400925b6abe6c77e01d7a92b9)), closes [hegemony-sh/hegemony-archive#903](https://github.com/hegemony-sh/hegemony-archive/issues/903)
* **worker:** report external approval checks for step plugins ([b5961ab](https://github.com/hegemony-sh/hegemony/commit/b5961abb7bab0d9b966dd9628067cfb6ae79ec8f))
* **worker:** run shell steps on Windows hosts over WinRM ([26d8fca](https://github.com/hegemony-sh/hegemony/commit/26d8fcaeb92c8b23a5971644b5a3b4d6e564f3b3))
* **worker:** tell shell steps that a WinRM host runs Windows ([bdcfc6f](https://github.com/hegemony-sh/hegemony/commit/bdcfc6f85a440fa3c6d152c718dde905d50f5432)), closes [hegemony-sh/hegemony-step-plugins#193](https://github.com/hegemony-sh/hegemony-step-plugins/issues/193)


### Performance Improvements

* **api:** reuse secret backend clients for credential lookups ([ddcab61](https://github.com/hegemony-sh/hegemony/commit/ddcab614c152715ff90204e13a641d3681b27972))
* **inventory:** build the edge index concurrently and link sites through the unique index ([4b8c906](https://github.com/hegemony-sh/hegemony/commit/4b8c90653472d0ba20f0c846431fb1c64aca5c84))
* **sync:** compare an import only with the live state it names ([afb2dc4](https://github.com/hegemony-sh/hegemony/commit/afb2dc4a33394bc586aa45164eafe78f5533121e))

# [1.1.0-rc.10](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.9...v1.1.0-rc.10) (2026-12-26)


### Bug Fixes

* **api:** accept the 1.0 names of the renamed ticket store settings ([4973d6a](https://github.com/hegemony-sh/hegemony/commit/4973d6a6a948af06a019fd10abd4c6b1c5f62e9f))
* **api:** announce a run cancelled twice at once only once ([9b8ec08](https://github.com/hegemony-sh/hegemony/commit/9b8ec080e4f2bdca6f9672b8df96b8d406494d01))
* **api:** keep connection checks off the event loop and in time ([4820d2f](https://github.com/hegemony-sh/hegemony/commit/4820d2faea402f35474132f670dc9fd5589665c7))
* **api:** leave a plugin's own sources setting to its step ([a8a6345](https://github.com/hegemony-sh/hegemony/commit/a8a63450e2d2e4484a89368f09cd3325caebc0b0))
* **api:** mark a harmless log line for the security scan ([4e64cf5](https://github.com/hegemony-sh/hegemony/commit/4e64cf5c69c3bdc5aa3e4e6ad60624a01af59464))
* **api:** read repository credentials off the event loop ([f90aac2](https://github.com/hegemony-sh/hegemony/commit/f90aac2943957ff9bd1d98c64fc16355e43d7f32))
* **api:** sign in again before a secret backend counts as failing ([0b4051c](https://github.com/hegemony-sh/hegemony/commit/0b4051c392d7ff64f3e6ad10ee5f7c39147b4c01))
* **api:** sign in again when a cached secret backend login ended early ([31b304e](https://github.com/hegemony-sh/hegemony/commit/31b304eb97dea4037639b625c49eb3d353e52707))
* **auth:** record no failed login for another registry's service name ([9074020](https://github.com/hegemony-sh/hegemony/commit/9074020d8223c514f1fbf4d3d8822dda22aa2153))
* **auth:** stop counting the registry's POST login as a failed one ([b5b9b30](https://github.com/hegemony-sh/hegemony/commit/b5b9b30ce024c45289d5d80d9fd81acdb2ef0e9b))
* **deps:** update Keycloak to 26.8.4 and OpenBao to 2.7.4 ([568e913](https://github.com/hegemony-sh/hegemony/commit/568e9135112b8ca2a77f1bce5d7384ff1c3689da))
* **security:** accept the private CAs that 1.0 accepted ([6e5580b](https://github.com/hegemony-sh/hegemony/commit/6e5580badfc4b26aee932cb3ba65fbd2f8bece46))
* **sync:** accept a cache path that another request removes ([fd8ddfc](https://github.com/hegemony-sh/hegemony/commit/fd8ddfca7a77df4fb9a3a1ca1d992b495d138a87))
* **sync:** show a flow from 1.0 as unchanged when it is ([2ef4b05](https://github.com/hegemony-sh/hegemony/commit/2ef4b057f361a7ad58b40f993b2ac8e05be6c9e5))
* **ui:** give the API tokens page its Back to Settings link ([8552a88](https://github.com/hegemony-sh/hegemony/commit/8552a88e3f77f9bf8a6629b5b5eb1e0963fec7d2))
* **ui:** keep a file upload when the session ends ([6bc9e5e](https://github.com/hegemony-sh/hegemony/commit/6bc9e5edf8cca1eae9f92f6406a45a50078b1c3e))
* **ui:** keep a whole number too large for JavaScript as typed ([2f75a81](https://github.com/hegemony-sh/hegemony/commit/2f75a816e82f09a236f4ea287158124c0507f06d))
* **ui:** keep objects and lists in step settings intact ([d5147b5](https://github.com/hegemony-sh/hegemony/commit/d5147b5f8cd056c6817d6caec523e89990411502))
* **ui:** keep run graph nodes clickable during live updates ([1410505](https://github.com/hegemony-sh/hegemony/commit/1410505f6682c5983a57fd9a39271c22541b7df4))
* **ui:** keep the run graph while the same run loads again ([aca55ea](https://github.com/hegemony-sh/hegemony/commit/aca55ea26c1ac7210f94496e3d83ed17409f0873))
* **ui:** let an audit sink whose plugin is gone be turned off ([4f677e5](https://github.com/hegemony-sh/hegemony/commit/4f677e5ed26dcc039843d85e8063ff797b26a3c7))
* **ui:** show Referenced by only to users who may read it ([a04cab7](https://github.com/hegemony-sh/hegemony/commit/a04cab72a348f542dc70f476724f60bd180adca5))
* **worker:** end the approval watch when the workflow cancels it ([43bd044](https://github.com/hegemony-sh/hegemony/commit/43bd0443d1e70515126c6434253b3367fdfe36b1))
* **worker:** keep a run cancelled when a step was running ([eb17d29](https://github.com/hegemony-sh/hegemony/commit/eb17d295b1cf29390b42be2d9e0ed8a9e53621ed))
* **worker:** start no more steps once a run is cancelled ([e145081](https://github.com/hegemony-sh/hegemony/commit/e145081613f34f5e320e12e318b623b0f2f55bb8))


### Features

* **api,ui:** show the health of secret backends and file repositories ([b23898b](https://github.com/hegemony-sh/hegemony/commit/b23898b4a752d3cb468283c5e20205f32408eb9f))
* **ui,api:** show plugin load errors and what each plugin adds ([55c4259](https://github.com/hegemony-sh/hegemony/commit/55c42591ab247269580da7c2c296dc7156e98112))

# [1.1.0-rc.9](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.8...v1.1.0-rc.9) (2026-12-25)


### Bug Fixes

* **api:** keep shortening audit details past an earlier digest ([7c4bb8e](https://github.com/hegemony-sh/hegemony/commit/7c4bb8ed9ea099e0f3003c65a82b3c5331fc7290))
* **api:** let go of a secret backend client when its check ends ([a79e676](https://github.com/hegemony-sh/hegemony/commit/a79e67656dd50f6fe369e896fbbc4711656d7e52))
* **api:** make two Retry-After values exact ([1c4189f](https://github.com/hegemony-sh/hegemony/commit/1c4189f578171744d7192ce88905b4a1a01f0645))
* **api:** stop platform health failing secret backends that work ([2e0c7d6](https://github.com/hegemony-sh/hegemony/commit/2e0c7d6c9b32bc6b85ca9db7257057a910796a06))
* **core:** bound the wait a Retry-After can ask for ([1b204c8](https://github.com/hegemony-sh/hegemony/commit/1b204c8ae50c571ab6ae53b5e8238272953aec98))
* **core:** survive an unreadable Retry-After date ([87f429c](https://github.com/hegemony-sh/hegemony/commit/87f429cbbefd665a364673a49e67e2ca429c8da1))
* **deploy:** drop the path after a webhook token in the UI access log ([96009b0](https://github.com/hegemony-sh/hegemony/commit/96009b0fcbc863d17380fceb9b7e32261589b684))
* **deploy:** supervise ulogd so its last lines reach the log ([4cf0d86](https://github.com/hegemony-sh/hegemony/commit/4cf0d863572b486329ff69a4853df494f959d3cc))
* **deploy:** write UI access log and egress-nflog log as JSON ([c06ea33](https://github.com/hegemony-sh/hegemony/commit/c06ea33703d0e75e5ae461686d198197dcca8ac4))
* **deps:** bump es-toolkit to 1.54.0 ([ce932a7](https://github.com/hegemony-sh/hegemony/commit/ce932a739c8aefa8cccd8b293d6be7a09a8cf179)), closes [#199](https://github.com/hegemony-sh/hegemony/issues/199)
* **inventory:** count only sites a sync changed as updated ([3bc02fa](https://github.com/hegemony-sh/hegemony/commit/3bc02fa8f1789e66da0d86c91dd6405f74a72abb))
* **release:** count feat! as a breaking change ([4d9a0e4](https://github.com/hegemony-sh/hegemony/commit/4d9a0e44a8c72561e8f57ab23fa9f58b7d27e0ff))
* **release:** count only a real footer as a breaking change ([99e6506](https://github.com/hegemony-sh/hegemony/commit/99e6506f99efd81575f851cfa5b87ffcc65e1d93))
* **release:** keep a breaking note that looks like a trailer ([3c01e18](https://github.com/hegemony-sh/hegemony/commit/3c01e18590135da9217c3657dd2165dac7ab5bfa))
* **release:** read the breaking marker only from the header ([2bb491a](https://github.com/hegemony-sh/hegemony/commit/2bb491a596bb9bd7e4877ee4ad02fe8ce02148a4))
* **ui:** give up on a Retry-After too long for a number ([164e5cd](https://github.com/hegemony-sh/hegemony/commit/164e5cd86878d1aec30002c4667907187ec17b80))
* **ui:** keep a refused tag name with its own query filter ([c3aaa31](https://github.com/hegemony-sh/hegemony/commit/c3aaa311038ddc47b0c5d56dd08568e38dc37aa5))
* **ui:** name the default device query in the run form field ([2de98eb](https://github.com/hegemony-sh/hegemony/commit/2de98eb7fb77361068331fe3ccb005347be1f3ac))
* **ui:** read query filter names the way the server does ([1bcd022](https://github.com/hegemony-sh/hegemony/commit/1bcd0223581c91cc51e7e9473dbd1b6846ea4b4e))
* **ui:** show one filter for tag names that differ only in spaces ([b773a90](https://github.com/hegemony-sh/hegemony/commit/b773a90e0db4b89640ebdfbc6addcddeb91ecbd3))
* **ui:** wait out a rate-limited upload status check ([d97c570](https://github.com/hegemony-sh/hegemony/commit/d97c570a6584c0c2b6596bbfceaf46c7009bbff1))
* **worker,ui:** obey Retry-After in the run-source and upload retries ([b813f33](https://github.com/hegemony-sh/hegemony/commit/b813f337d32ec72b5411f5a50db603ba293adbf0))
* **worker:** keep a run going when its Pause times out ([4e0afe7](https://github.com/hegemony-sh/hegemony/commit/4e0afe76d9b535db5a045c78053b83fcc87080c4))
* **worker:** outlast the pause after a rate-limited login ([7cd473d](https://github.com/hegemony-sh/hegemony/commit/7cd473dd6b79bd3941d24849171fcedab93027e5))
* **worker:** report an unwired failed wait and apply its loop's policy ([a1c68ce](https://github.com/hegemony-sh/hegemony/commit/a1c68cec0459e03d8a295a4358db880b415ca719))


### Features

* **api,worker,ui:** send and obey Retry-After on HTTP 429 ([9b4e258](https://github.com/hegemony-sh/hegemony/commit/9b4e258050ea591c78606aa6c26c9a589953b837))
* **api:** keep audit-mirror log lines under Docker's 16 KiB split ([4ab8b0a](https://github.com/hegemony-sh/hegemony/commit/4ab8b0aa58b8f88e6f99e17493de8b01508ac8c4)), closes [#126](https://github.com/hegemony-sh/hegemony/issues/126)
* **ui:** edit device queries in the form editor ([12da7a0](https://github.com/hegemony-sh/hegemony/commit/12da7a022f113e757ba043dfaf87ae74d446c699))


### Performance Improvements

* **api:** reuse secret backend clients for credential lookups ([ddcab61](https://github.com/hegemony-sh/hegemony/commit/ddcab614c152715ff90204e13a641d3681b27972))
* **sync:** compare an import only with the live state it names ([afb2dc4](https://github.com/hegemony-sh/hegemony/commit/afb2dc4a33394bc586aa45164eafe78f5533121e))

# [1.1.0-rc.8](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.7...v1.1.0-rc.8) (2026-12-22)


### Bug Fixes

* **api:** report why an inventory sync started by a flow failed ([d1468ca](https://github.com/hegemony-sh/hegemony/commit/d1468ca52edbc0a1ef899da564f7a34d46a06d06))

# [1.1.0-rc.7](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.6...v1.1.0-rc.7) (2026-12-22)


### Bug Fixes

* **api,ui:** export step config under params, keep container options ([79e0d48](https://github.com/hegemony-sh/hegemony/commit/79e0d48cf75485d91f47e127ae7ea7596990063f))
* **api,ui:** keep step settings under params, deprecate config ([b15e71f](https://github.com/hegemony-sh/hegemony/commit/b15e71f7ca0a80bb1df9fe8ab3eb100786f4f506))
* **api,ui:** leave malformed params to the schema, keep __proto__ keys ([f4bcc3e](https://github.com/hegemony-sh/hegemony/commit/f4bcc3e39974ff773aeb9cea0d0c786844ebad72))
* **api:** close the retention, preset and lease gaps in the audit stream ([ad90dfe](https://github.com/hegemony-sh/hegemony/commit/ad90dfeebf4fb0d9445558d60d715b04d0dd8bad))
* **api:** correct audit stream lag, counters and collector config ([54b90d9](https://github.com/hegemony-sh/hegemony/commit/54b90d9880a7b124f48520e9621403f5bc8dac00))
* **api:** keep the stream lease during sends and resolve sinks off the loop ([eaf7e2c](https://github.com/hegemony-sh/hegemony/commit/eaf7e2c9c3fc310b97bd62efcd2f987287acacff))
* **api:** read merged step settings in the loop check, keep aliases ([d974e1c](https://github.com/hegemony-sh/hegemony/commit/d974e1c76b5b58a8c219c15d6e5c78753748a792))
* **api:** regenerate the API contract for the disable-only sink update ([431b30d](https://github.com/hegemony-sh/hegemony/commit/431b30d6e8ddb371277f44819d831fa1bad77c81))
* **api:** report a sink host that does not resolve as a failure that may pass ([0a64808](https://github.com/hegemony-sh/hegemony/commit/0a64808db41dbb0f6199bb77d8c80392add878df))
* **api:** send to each audit sink on its own and fence outcomes by revision ([2fd4c07](https://github.com/hegemony-sh/hegemony/commit/2fd4c075a73ab6f1f88824ce90f6e073edac13c0))
* **api:** start audit sends before the metrics read ([10ee4b8](https://github.com/hegemony-sh/hegemony/commit/10ee4b84fc1976961f559a4df5b97c47397b295f))
* **api:** stop claiming the audit stream lease when passes fail ([f190762](https://github.com/hegemony-sh/hegemony/commit/f1907623256c6970de0d5a504c822f3f0a0f0d52))
* **api:** write a CEF field label only with its value ([5768267](https://github.com/hegemony-sh/hegemony/commit/5768267f1df3b6b47ae8940c282186889000bd05))
* **db:** give audit_sinks.status a plain string server default ([6d35ae0](https://github.com/hegemony-sh/hegemony/commit/6d35ae07577dac9144f6a232ff9cc0555a14a686))
* **deploy:** read audit sink alerts from the lease holder only ([9dc2c06](https://github.com/hegemony-sh/hegemony/commit/9dc2c06f39e514fba64a78322a6fc573e42e6520))


### Features

* **api:** export audit stream metrics and ship alert rules ([5bcb5b9](https://github.com/hegemony-sh/hegemony/commit/5bcb5b9e8ccd7bc9b4c2b4ae9e33d89816958e0c))
* **api:** stream the audit log to platform-wide sinks ([42f767e](https://github.com/hegemony-sh/hegemony/commit/42f767eb51d073aeb998956a7d9de0c2bbcb0a06))

# [1.1.0-rc.6](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.5...v1.1.0-rc.6) (2026-12-21)


### Bug Fixes

* **deploy:** build worker Go binaries with Go 1.26.12 and x/net 0.64.0 ([719e724](https://github.com/hegemony-sh/hegemony/commit/719e7244877c2f40c63ac3e307aa19236fea26e4))
* **deploy:** require busybox 1.37.0-r35 in the ui image ([e1f53e1](https://github.com/hegemony-sh/hegemony/commit/e1f53e10775b09f7b9a11d8541e019ba55c91129))

# [1.1.0-rc.5](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.4...v1.1.0-rc.5) (2026-12-21)


### Bug Fixes

* **api:** keep audit seq numbers unique across retention and report backlog ([92e2fd4](https://github.com/hegemony-sh/hegemony/commit/92e2fd4ca1fe9bbf88fa481bb6bc73860eeb15c0))
* **api:** read export headers and page from one snapshot ([79d7b4d](https://github.com/hegemony-sh/hegemony/commit/79d7b4d3bfac06262afc800376b0d9292f4ba2cf))
* **auth:** keep the platform auditor token working when the default org is off ([52cd274](https://github.com/hegemony-sh/hegemony/commit/52cd27486df2d4ab94ac68e608bd8f4f096c8aea))
* **auth:** name the missing default org for a platform auditor token ([4f9d90f](https://github.com/hegemony-sh/hegemony/commit/4f9d90fe84623c2e2ee290fbcf9314fae3ee546a))
* **flows:** check step transport on every node and at commit ([4d446e7](https://github.com/hegemony-sh/hegemony/commit/4d446e70e54e33721e3b40483a558d203d4ed0fe))
* **inventory:** refuse an empty or blank winrm block from a provider ([6e6647f](https://github.com/hegemony-sh/hegemony/commit/6e6647f40c3516d0ab4f28c8dee8298fc2420b2f))
* **legal:** hold vendored files' packages and licence texts to the rule ([a1609ed](https://github.com/hegemony-sh/hegemony/commit/a1609edf68a29202101ce361f0f5b5f81b50f9e0))
* **ui:** count restored sites and refresh totals after a provider sync ([35cac25](https://github.com/hegemony-sh/hegemony/commit/35cac25d1176300e97545de6835dfbb4be7f95a0))
* **ui:** read and undo step fields that store more than one value ([9464e8e](https://github.com/hegemony-sh/hegemony/commit/9464e8e0a867c2a188ef2b700b4038f26fa4dcea))
* **ui:** show the insert-variable button when a field frame is hovered ([3029ebf](https://github.com/hegemony-sh/hegemony/commit/3029ebf64534f41ecbc5dd8553329d8b29c60b39))
* **worker:** check WinRM hosts against the system store without trusted CAs ([d288513](https://github.com/hegemony-sh/hegemony/commit/d288513264e42e440eccf833638920403797a8a4))
* **worker:** explain a WinRM login that may not open a shell ([912c739](https://github.com/hegemony-sh/hegemony/commit/912c73980483cc4eb345c3d63bfb98bea65302d3))
* **worker:** give opening a WinRM shell the connect budget ([2d6faa3](https://github.com/hegemony-sh/hegemony/commit/2d6faa3ebf4d4e32582f765d0226d17c0e44fb01))
* **worker:** hand shell steps their command lines as written ([83440ad](https://github.com/hegemony-sh/hegemony/commit/83440ad90190e010753d868b054138cbb31c45df))
* **worker:** let later steps read a decision's choice ([58f910a](https://github.com/hegemony-sh/hegemony/commit/58f910a01ee248c62da4bac16404ab7999a40698))
* **worker:** never drop a queued WinRM stop, and refuse null WinRM options ([0c1ae28](https://github.com/hegemony-sh/hegemony/commit/0c1ae28982ab6973a7b63b92dcff209fd4ac8c9b))
* **worker:** refuse WinRM redirects and free late or closed shells ([91975e9](https://github.com/hegemony-sh/hegemony/commit/91975e9393a4cd6bf153d3150cca8fd97976eb38))


### Features

* **api,ui:** give a device its own gNMI port ([fcb7e08](https://github.com/hegemony-sh/hegemony/commit/fcb7e089cba8736ac92ccc0441313ab856a29feb))
* **api:** export the audit log in journal order with a resumable cursor ([d5ff76a](https://github.com/hegemony-sh/hegemony/commit/d5ff76a1e263afc039257adf5ed8ca071228a616))
* **auth:** add a platform auditor token for the audit log ([b1c0774](https://github.com/hegemony-sh/hegemony/commit/b1c0774dd15935c6194ccf4be0cd8899542b8b1e))
* **flows:** let a step override the device transport ([f4bc9fb](https://github.com/hegemony-sh/hegemony/commit/f4bc9fbf36e2758268fa7d42f773e6ecccb4cb33))
* **inventory:** carry a device's gNMI port from inventory providers ([97c7567](https://github.com/hegemony-sh/hegemony/commit/97c7567fbedfdec264ee84619b520970ba7754f1))
* **inventory:** scope object-type record counts to one provider ([2b1e325](https://github.com/hegemony-sh/hegemony/commit/2b1e32597f0ac39497bddee514de323d287d978a))
* **inventory:** take WinRM devices from inventory providers ([d41ee2e](https://github.com/hegemony-sh/hegemony/commit/d41ee2e2f259e42277f8fd69a76e2a3acb77682e))
* **ui:** redesign inventory provider pages around health ([adbe3fe](https://github.com/hegemony-sh/hegemony/commit/adbe3feb75ba8ba7cea075b8b2e5e9318d2c58a5))
* **ui:** replace the step editor tabs with one column of cards ([8aa4751](https://github.com/hegemony-sh/hegemony/commit/8aa4751eefdda4fc524d7c5d3ac32f00e8a97f08))
* **worker:** check WinRM hosts against the organization's trusted CAs ([8465ce3](https://github.com/hegemony-sh/hegemony/commit/8465ce3de2f1b41146f3c1164f022de2ca655bb6))
* **worker:** run shell steps on Windows hosts over WinRM ([26d8fca](https://github.com/hegemony-sh/hegemony/commit/26d8fcaeb92c8b23a5971644b5a3b4d6e564f3b3))
* **worker:** tell shell steps that a WinRM host runs Windows ([bdcfc6f](https://github.com/hegemony-sh/hegemony/commit/bdcfc6f85a440fa3c6d152c718dde905d50f5432)), closes [hegemony-sh/hegemony-step-plugins#193](https://github.com/hegemony-sh/hegemony-step-plugins/issues/193)

# [1.1.0-rc.4](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.3...v1.1.0-rc.4) (2026-12-15)


### Bug Fixes

* **api,ui:** close review gaps in resumable uploads ([1c5be5d](https://github.com/hegemony-sh/hegemony/commit/1c5be5d3cddf4f7de318a2b4f263de895019fb2f))
* **api,ui:** make resumable uploads work on PostgreSQL and recover ([5f922c5](https://github.com/hegemony-sh/hegemony/commit/5f922c585b036614338cf140730a2fdc365450fe))
* **api,ui:** restore under the checked name and keep batch tags right ([71885b9](https://github.com/hegemony-sh/hegemony/commit/71885b97fd7f73e708d88ce2189bb1587f7f8e3f))
* **api:** keep an unclaimed upload object instead of deleting it ([dfe9420](https://github.com/hegemony-sh/hegemony/commit/dfe9420be50be9c4e209bd134ada1b1fb3d2ff5f))
* **api:** keep resumable upload records until store cleanup succeeds ([040b6b8](https://github.com/hegemony-sh/hegemony/commit/040b6b851e7195b9ad7e64eb28471cf55d433786))
* **api:** read each staging prefix to its end when sweeping uploads ([eaf04e6](https://github.com/hegemony-sh/hegemony/commit/eaf04e6106489fed182c82587f326150835d0bba))
* **api:** remove an upload's object when the late check saves no row for it ([f3b5c79](https://github.com/hegemony-sh/hegemony/commit/f3b5c7996e383737a7c814b447705586284d1388))
* **api:** sweep every page and spare uploads of repositories sharing a prefix ([65aac0c](https://github.com/hegemony-sh/hegemony/commit/65aac0cdb59140a9b6a09f09ee808ee6ce96c41a))
* **api:** sweep staged multipart uploads that no upload record names ([a85f6a2](https://github.com/hegemony-sh/hegemony/commit/a85f6a2d7a5f927e239e1bfaa4481cf18a198a74))
* **docs:** keep screenshots with a malformed PNG header ([e971c58](https://github.com/hegemony-sh/hegemony/commit/e971c584b87523ab486ee6d185b1b3b929c6c889))
* **files:** check names again under the lock and on restore; report bad drops ([dc7b7f8](https://github.com/hegemony-sh/hegemony/commit/dc7b7f8ffffd0ba44e1b94fcc57c19872df37286))
* **files:** keep batch tags in step and refresh the upload's repository ([ec5adf5](https://github.com/hegemony-sh/hegemony/commit/ec5adf5dd517f3c8a72e80b7202c331bf78e9ec0))
* **ui:** key remembered uploads by the whole attributes, not a digest ([f1aed10](https://github.com/hegemony-sh/hegemony/commit/f1aed1093e4cfc8978e4fdca8b9127568d277b25))
* **ui:** order tag saves per stored file, across upload batches ([b79c4b2](https://github.com/hegemony-sh/hegemony/commit/b79c4b2e67c06d11922608e114e41402892c4c16))


### Features

* **api,ui:** resumable file uploads in chunks through the API ([087774a](https://github.com/hegemony-sh/hegemony/commit/087774aaa5473ea57dde3f22f410bf633ea2fb37))
* **files:** drag-and-drop upload with progress into the open folder ([fe8d4a7](https://github.com/hegemony-sh/hegemony/commit/fe8d4a7c12612807a4917bb091c6e5b7f6adab07))

# [1.1.0-rc.3](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.2...v1.1.0-rc.3) (2026-12-14)


### Bug Fixes

* **deploy:** raise go-openapi yamlutils in the worker's buildx build ([03b6e1e](https://github.com/hegemony-sh/hegemony/commit/03b6e1ebf33a2f323dd2e7d55a8cd0aa58f3d6a7))

# [1.1.0-rc.2](https://github.com/hegemony-sh/hegemony/compare/v1.1.0-rc.1...v1.1.0-rc.2) (2026-12-14)


### Bug Fixes

* **api,perf:** act on the second review of the API processes change ([1fe66c6](https://github.com/hegemony-sh/hegemony/commit/1fe66c6b3bd4c15fb1bf45ce0fd55d6958d9cd01))
* **api,perf:** act on the third review of the API processes change ([798e98c](https://github.com/hegemony-sh/hegemony/commit/798e98c23c34af6bd8cb0e952c2af46fabe57367))
* **api,perf:** lock the Git cache index across API processes ([68250ed](https://github.com/hegemony-sh/hegemony/commit/68250edf0d5e5febc61614e155381150dd43c0d9))
* **api,worker:** bind approval checks to their step run; override only by its route ([ed66528](https://github.com/hegemony-sh/hegemony/commit/ed66528406d3aa988f663a99935baf0ac0b43e0a))
* **api,worker:** recover external decisions and check the settings the worker runs ([c9caa41](https://github.com/hegemony-sh/hegemony/commit/c9caa4105a116a791b41a50420090859598f57c4))
* **api:** clean up run sources on any failure and keep store outages retryable ([906ad82](https://github.com/hegemony-sh/hegemony/commit/906ad828f9d38cb9fc145c440e90b010daaea38d))
* **api:** deliver an external approval's override when its signal failed ([81eaf63](https://github.com/hegemony-sh/hegemony/commit/81eaf6328dc3a3758385af9904b7c74d1bd4b200))
* **api:** do not refuse a flow over the host's own _approval key ([11d7fb9](https://github.com/hegemony-sh/hegemony/commit/11d7fb97bac4088d1ebc46da2c4d1d836cfa5727))
* **api:** give a provider one shape of options at commit and at run time ([6ae0b06](https://github.com/hegemony-sh/hegemony/commit/6ae0b06f6cd98adc28408dcab224dfa407ab02d6))
* **api:** issue session tickets on a Redis server again ([2491a16](https://github.com/hegemony-sh/hegemony/commit/2491a16de44f25a1ae896c76557fd41a991fc8e7))
* **api:** lock before the rename check and sign the download name ([f26368d](https://github.com/hegemony-sh/hegemony/commit/f26368de9e3e3fe95cf86cbd3d3ed84dc500f0e1))
* **api:** pin run sources outside the run-limit lock and harden their handling ([223924d](https://github.com/hegemony-sh/hegemony/commit/223924df0ddcd00cf48f1ece779dd2e7823c2177))
* **api:** refuse file sources that clash or outgrow their recorded size ([5bbb559](https://github.com/hegemony-sh/hegemony/commit/5bbb55938a23b894415fafcdd96b0e0a19d8996a))
* **api:** refuse renaming a file a running step is downloading ([b69c7a6](https://github.com/hegemony-sh/hegemony/commit/b69c7a6656c1a437a1606369d084a81b2d6929e9))
* **api:** send run.resumed for a Pause step after a step-mode pause ([1143799](https://github.com/hegemony-sh/hegemony/commit/114379903158fc192c3ca486feda594fc535df6a))
* **api:** show a verdict an approval cannot take, and keep an override's mark ([a9c605d](https://github.com/hegemony-sh/hegemony/commit/a9c605daef31a5fadb0e921e171a2c7a0c350d4c))
* **api:** stop a download link once its file is replaced in place ([1ed3bd7](https://github.com/hegemony-sh/hegemony/commit/1ed3bd7aecca8524efef8fa2a175f2e97350681f))
* **api:** stop loading a file source's folder past the file limit ([15a5697](https://github.com/hegemony-sh/hegemony/commit/15a56973a3e69880baa8a51aa4096b09b4445f34))
* **ci:** count digests as image digests only on image lines ([69fcbfb](https://github.com/hegemony-sh/hegemony/commit/69fcbfbf08d7b9e1879c31faef96dbe66b5c442b))
* **ci:** exempt only image digests from the docs freshness gate ([18565e3](https://github.com/hegemony-sh/hegemony/commit/18565e36083078d887d9c464b5c1e7d0269f360e))
* **ci:** let a third-party test file keep its Apache-2.0 licence ([8d75b97](https://github.com/hegemony-sh/hegemony/commit/8d75b97f6e11e6a14eb908c5158707826ab4afd2))
* **ci:** match RUN image mounts in RUN's options only ([26c85a8](https://github.com/hegemony-sh/hegemony/commit/26c85a8df0e7ea459195d55183af070aacebe092))
* **ci:** read ARG and digest uses from the image reference alone ([0c137ac](https://github.com/hegemony-sh/hegemony/commit/0c137ac1b4eb3ed8a7433313cac843203b4cb457))
* **ci:** read HTML licence headers and test-local REUSE annotations ([d571fc6](https://github.com/hegemony-sh/hegemony/commit/d571fc6617c9973bf7051af38b5a3a1685f5370a))
* **ci:** treat only a compose service's image key as an image ([1955517](https://github.com/hegemony-sh/hegemony/commit/1955517bd8febc9e945b45b4df2065c92c5518ab))
* **core:** check the value's own delimiters before lexing ([3c15ee0](https://github.com/hegemony-sh/hegemony/commit/3c15ee0e98677bd4f5f29408e19ba83ab50d755f))
* **core:** detect whole Jinja expressions with the lexer ([8b59dbd](https://github.com/hegemony-sh/hegemony/commit/8b59dbde104a081b251a10dcf03d87aa9cd7924c))
* **core:** lex with the sandboxed template environment ([ce7d0f6](https://github.com/hegemony-sh/hegemony/commit/ce7d0f62912e99b6b6a4ac64449d71af341d1cc5))
* **core:** satisfy Bandit on the lexing environment ([fd0cb2f](https://github.com/hegemony-sh/hegemony/commit/fd0cb2fa68968db180b57cb0d2f675a83f344806))
* **db:** renumber the external approvals migration to 008 ([a46514b](https://github.com/hegemony-sh/hegemony/commit/a46514bfee39c99408e47e4264ee4310057d43ff))
* **deploy:** harden the production auth check and hostname script ([974f232](https://github.com/hegemony-sh/hegemony/commit/974f2321c42a61eea799bab18970476198342f43))
* **deploy:** keep the auth check from removing production volumes ([c05dc50](https://github.com/hegemony-sh/hegemony/commit/c05dc50e18ae35313ba5a200a3ecc04a2c47c24b))
* **deploy:** keep the bundled OpenBao CA key in a volume of its own ([c761fdf](https://github.com/hegemony-sh/hegemony/commit/c761fdfa0845df6a5796189232d3e3d253a35ebd))
* **deploy:** make OpenBao certificate renewal safe for supplied material ([267b973](https://github.com/hegemony-sh/hegemony/commit/267b97302555257ba124018707e605da65252257))
* **deploy:** move log shipping to a log-shipper alone on its own network ([01fdf26](https://github.com/hegemony-sh/hegemony/commit/01fdf264c4d8d7c9e05d8c37b06f93b7b9dc57e3))
* **deploy:** never ship the openbao-token helper's output ([7331178](https://github.com/hegemony-sh/hegemony/commit/7331178cec4e9a5eddfc20260f5a736286105526))
* **deploy:** pass a Keycloak hostname in the production stack ([6f7b743](https://github.com/hegemony-sh/hegemony/commit/6f7b74340ef108b5ea2ee5e57e164852ae46fe3f))
* **deploy:** pick the log driver from every SERVICES and env file spelling ([2323018](https://github.com/hegemony-sh/hegemony/commit/2323018b6eff61950f18b08b63bf144136106643))
* **deploy:** publish the OpenBao server key and certificate as a pair ([d82612b](https://github.com/hegemony-sh/hegemony/commit/d82612b60cc7d4a82ce19877309efb162723ef71))
* **deploy:** renew the bundled OpenBao certificate without an operator ([9a1fffc](https://github.com/hegemony-sh/hegemony/commit/9a1fffce35a24011d37bad22c6cd2759611314a8)), closes [#11](https://github.com/hegemony-sh/hegemony/issues/11)
* **deploy:** ship only this stack, keep rotated lines, resend on backpressure ([678c017](https://github.com/hegemony-sh/hegemony/commit/678c0170308bfe9b3743a6c41762120f5902bb9f))
* **docs,tests:** regenerate docs for external approvals and name shared fixtures ([3181614](https://github.com/hegemony-sh/hegemony/commit/3181614658bd0bd8828e308c22ba17df77106812))
* **docs:** drop duplicate RBAC links from the docs index ([5194876](https://github.com/hegemony-sh/hegemony/commit/5194876e24047bcb749f801c09c45d349e5612cf))
* **openbao:** give the internal CA a key usage, and repair old ones ([93e5f01](https://github.com/hegemony-sh/hegemony/commit/93e5f01807611077e709a5956647b89d853f2dfa))
* **openbao:** keep the server key and certificate together across a stopped run ([bc1eba2](https://github.com/hegemony-sh/hegemony/commit/bc1eba2dbfb29aa27d88fbdda72e76015a049267))
* **openbao:** restore the old TLS pair when a write fails halfway ([8538185](https://github.com/hegemony-sh/hegemony/commit/85381856bf2318b2dba2792a7184b458f27f796a))
* **release:** refresh the licence map in the plugin pin bump ([870c163](https://github.com/hegemony-sh/hegemony/commit/870c16375a2f61fc8894c54c785f16dd47b54a8e))
* **runs:** act on the first review of step mode ([84cd8e9](https://github.com/hegemony-sh/hegemony/commit/84cd8e96fc67f096823fe61ee7503837f97574a4))
* **runs:** act on the second review of step mode ([d71f735](https://github.com/hegemony-sh/hegemony/commit/d71f735c892ba9afad88888794b6dc9bfe56d022))
* **runs:** record step-mode pauses strictly and lock the turn-off ([588c14a](https://github.com/hegemony-sh/hegemony/commit/588c14a946be1f6735b819513d7793323fc42a78))
* **runs:** send run.resumed only when the pause sent run.paused ([375e930](https://github.com/hegemony-sh/hegemony/commit/375e9302581eaf7d7bba8be16eb44ef953a60c2c))
* **ui,api:** keep paged lists recoverable and site sources consistent ([587bb8b](https://github.com/hegemony-sh/hegemony/commit/587bb8b1e6b47cd25e9d61f616f5702e6b173573))
* **ui:** add a Git source only once the repository list has loaded ([d24b372](https://github.com/hegemony-sh/hegemony/commit/d24b37284b230b54bcc4e13c511ce62a1386e1a7))
* **ui:** address review of the external approvals UI ([c47148b](https://github.com/hegemony-sh/hegemony/commit/c47148b37029d87527d784383ef353afaa359ae5))
* **ui:** close gaps in the file browser found in review ([e393355](https://github.com/hegemony-sh/hegemony/commit/e393355f27a46ba58d17dcdab904db6062293017))
* **ui:** copy file refs as JSON, keep tag dialog on screen ([7662a39](https://github.com/hegemony-sh/hegemony/commit/7662a3985d9e16ca0bf47090774716ae63e79ed1))
* **ui:** drop string controls whole, default unsupported colors ([9a04b6d](https://github.com/hegemony-sh/hegemony/commit/9a04b6deb7f3b67a3a1562a054d08b2059ec9adf))
* **ui:** keep other ticked files after a row action ([10e16ab](https://github.com/hegemony-sh/hegemony/commit/10e16aba40cb763d32acb02c0dc5c8548ba87d7b))
* **ui:** keep the next step named when an approval is decided ([1c061ef](https://github.com/hegemony-sh/hegemony/commit/1c061ef0cef650a014b38de3b5ee734fc5e323fd))
* **ui:** live approval dialog, flow context for provider fields ([5b537fb](https://github.com/hegemony-sh/hegemony/commit/5b537fb167cd5b8adeedd39debbf7bc5f657d9eb))
* **ui:** refresh the file browser after a file is edited or deleted ([8f9d573](https://github.com/hegemony-sh/hegemony/commit/8f9d5736c7e3a31d5ebf5d61902656330089912f))
* **ui:** say "decision" when an external system decides a decision node ([df067a2](https://github.com/hegemony-sh/hegemony/commit/df067a23f2ebc7c0f8cba9703a84f17c6f1681e0))
* **ui:** show why the API refused a flow commit ([d9de3bd](https://github.com/hegemony-sh/hegemony/commit/d9de3bd40858697791c1403cd1f0280b32033f10))
* **ui:** start a site's device list and referenced-by groups afresh on another page ([c1a4897](https://github.com/hegemony-sh/hegemony/commit/c1a48975783d6be9db5227f2e1e0711d9ce906a4))
* **ui:** theme tokens for ANSI colors, keep colon subparameters together ([56cde5c](https://github.com/hegemony-sh/hegemony/commit/56cde5cfc62643ece1caab7e691309335b01c0d7))
* **worker:** act on a saved decision when its approval times out ([596d346](https://github.com/hegemony-sh/hegemony/commit/596d346a243ff70704a2963f02a5d5b27bac82c9))
* **worker:** keep the run going when a rejection follows its wired output ([dac3626](https://github.com/hegemony-sh/hegemony/commit/dac3626a215dc76e8fc76b9c707fac9f4632881f))
* **worker:** keep the run going when a timeout follows its wired output ([7139571](https://github.com/hegemony-sh/hegemony/commit/7139571c092a789f9e4e462f4024afd26949990b))
* **worker:** keep watching when the approval check answer names no status ([5a2725f](https://github.com/hegemony-sh/hegemony/commit/5a2725fc4ceb148d974aa77deb8cb7efe48b5a6c))
* **worker:** name approval outcomes and note unrouted window failures ([0e42c9e](https://github.com/hegemony-sh/hegemony/commit/0e42c9e3d0d3697203ff1406844e6dc86999ed1d))
* **worker:** name the failed step when a run ends on an unrouted failure ([da4216e](https://github.com/hegemony-sh/hegemony/commit/da4216ec2fa64770d9ca2e3e3730ed5e175e1d79))
* **worker:** record a Pause step's event before the run shows paused ([b6af4ed](https://github.com/hegemony-sh/hegemony/commit/b6af4edab356a21f83b72acd04dbbf4cd85e6711))
* **worker:** redact the step's secrets from external approval checks ([60afef3](https://github.com/hegemony-sh/hegemony/commit/60afef3915e3e480eec4c092390732524310f12e))
* **worker:** refuse device and jump-host credentials below the redaction floor ([cdd1e9d](https://github.com/hegemony-sh/hegemony/commit/cdd1e9d77b51bfbbc67bcb4fe3202483540949a6)), closes [#12](https://github.com/hegemony-sh/hegemony/issues/12)
* **worker:** splice destination title and body in one pass ([0442cff](https://github.com/hegemony-sh/hegemony/commit/0442cff4f6b3ab1baa9f1b84d51dba629f6b27f6))
* **worker:** start an external approval's watch again when it ends on its own ([a673be3](https://github.com/hegemony-sh/hegemony/commit/a673be3361a85d090fd8b5a87c5291d19e26cb1e))


### Features

* **api,perf:** run the API as several processes; name a full process ([187e569](https://github.com/hegemony-sh/hegemony/commit/187e5691364e1ff01a423f0106597ef455a7269f))
* **api:** decide approvals from external systems ([39a80b0](https://github.com/hegemony-sh/hegemony/commit/39a80b0d966b2da113de88d1a8a1dd6a42083ba9))
* **api:** keep shared session tickets in Valkey ([350978e](https://github.com/hegemony-sh/hegemony/commit/350978e5747167622a29985e83d8ffa760d972b4))
* **api:** let approval providers check a decision's options at commit ([5199e64](https://github.com/hegemony-sh/hegemony/commit/5199e6496bcff41fd2483137b2b2910a44822a98))
* **api:** list a file repository's folders with their file counts ([1836b21](https://github.com/hegemony-sh/hegemony/commit/1836b217b9f80e2edf0e1007ec3a01f6f1ecbb17))
* **api:** list a run's pinned Git sources for the run page ([0dab99e](https://github.com/hegemony-sh/hegemony/commit/0dab99e01f04958b8065c80f5a1eea7c5018c2e5))
* **api:** pin file-repository folders as run sources, copied or linked ([f191306](https://github.com/hegemony-sh/hegemony/commit/f1913069f3a2e4915398e956f61133e7c71f0ded))
* **api:** pin Git run sources at run start ([2f50473](https://github.com/hegemony-sh/hegemony/commit/2f504739e787ff001881456add707d7d3854da4c))
* **ci:** let the docs freshness gate skip image digest-only changes ([a8fd508](https://github.com/hegemony-sh/hegemony/commit/a8fd508a05e8b950752ae488ea905544f72d96e6)), closes [#122](https://github.com/hegemony-sh/hegemony/issues/122) [#127](https://github.com/hegemony-sh/hegemony/issues/127)
* **deploy:** rotate container logs and ship them to a SIEM ([0d26dbb](https://github.com/hegemony-sh/hegemony/commit/0d26dbb36f9da0511acfef8a9297da67bbb58f88))
* **deploy:** ship container logs through Docker's fluentd driver ([49ef6bf](https://github.com/hegemony-sh/hegemony/commit/49ef6bf06265f4dd6f0e42eda900393d694ed458))
* **files:** rename files and drag them onto folders ([762c04f](https://github.com/hegemony-sh/hegemony/commit/762c04f569efb7921b62b59a6960d9e18342c1a4))
* **inventory:** show what points at an object, a site's devices, and sort sites ([63b9a0b](https://github.com/hegemony-sh/hegemony/commit/63b9a0b3deaa9460de13a37fc63a3b8efa297577))
* **runs:** add step mode that pauses a run before each step ([a879dc2](https://github.com/hegemony-sh/hegemony/commit/a879dc22659223a5462dc90f03985cdb69ace810))
* **ui:** folder tree, row menu and bulk actions in the file browser ([fc0dd9f](https://github.com/hegemony-sh/hegemony/commit/fc0dd9ffbfcd88eccd4fd3140a9b915bad050cd8))
* **ui:** match the file browser layout to the redesign ([b4e4a43](https://github.com/hegemony-sh/hegemony/commit/b4e4a43eecb91f304480c52a17487352454b9159))
* **ui:** pick File Repository sources in a step's Sources field ([9dc451c](https://github.com/hegemony-sh/hegemony/commit/9dc451c532fdf226c952c05637d26cd52925df27))
* **ui:** pick Git sources in the step editor and show them on the run ([e07b692](https://github.com/hegemony-sh/hegemony/commit/e07b692d6c42217fb29fb016428c4c883ae255d6))
* **ui:** share one file repository browser with server search and paging ([f51a438](https://github.com/hegemony-sh/hegemony/commit/f51a4387a6cb79fc2180accec58765208ccafc18))
* **ui:** show ANSI colors in step output logs ([7240916](https://github.com/hegemony-sh/hegemony/commit/7240916a52a8fec075aa0279cddaa8b33ba1ef8e))
* **ui:** show, override and configure external approvals ([a7bcc3e](https://github.com/hegemony-sh/hegemony/commit/a7bcc3e130b7e826f523b842888ced0d393e17a5))
* **worker,core:** watch approvals that an external system decides ([d376776](https://github.com/hegemony-sh/hegemony/commit/d376776a81274a9d464aeab8a4080928e55cc074))
* **worker:** open NAPALM sessions for the napalm steps ([124678f](https://github.com/hegemony-sh/hegemony/commit/124678f9df5f0a2400925b6abe6c77e01d7a92b9)), closes [hegemony-sh/hegemony-archive#903](https://github.com/hegemony-sh/hegemony-archive/issues/903)
* **worker:** report external approval checks for step plugins ([b5961ab](https://github.com/hegemony-sh/hegemony/commit/b5961abb7bab0d9b966dd9628067cfb6ae79ec8f))


### Performance Improvements

* **inventory:** build the edge index concurrently and link sites through the unique index ([4b8c906](https://github.com/hegemony-sh/hegemony/commit/4b8c90653472d0ba20f0c846431fb1c64aca5c84))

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
