# Changelog

## [1.58.1](https://github.com/gigaverse-app/ci-esta/compare/v1.58.0...v1.58.1) (2027-01-02)


### Bug fixes

* **adoption,observability:** block planner-job display-name mismatches and show completed icons on work rows ([#448](https://github.com/gigaverse-app/ci-esta/issues/448)) ([15bca74](https://github.com/gigaverse-app/ci-esta/commit/15bca74873c6ff38cc749093cbb2ea5f6a423457))


### Documentation

* **benchmarks:** add Rust CI acceleration case study and promo video ([#447](https://github.com/gigaverse-app/ci-esta/issues/447)) ([31a9a80](https://github.com/gigaverse-app/ci-esta/commit/31a9a80fd7b07fc7e6af532f3807d88284548d16))

## [1.58.0](https://github.com/gigaverse-app/ci-esta/compare/v1.57.0...v1.58.0) (2027-01-02)


### Features

* **actions:** add cargo-selective installer, init cargo scaffold, and nextest log streaming ([#437](https://github.com/gigaverse-app/ci-esta/issues/437)) ([42891e0](https://github.com/gigaverse-app/ci-esta/commit/42891e008748203d7aa404a48dc3d7bea2c7ebe3))
* **adoption:** add lane-input poka-yoke guards and lift skill/docs ([#444](https://github.com/gigaverse-app/ci-esta/issues/444)) ([ad4c0f3](https://github.com/gigaverse-app/ci-esta/commit/ad4c0f3f00f8c23f8ff915298ce802abb14ccd9f))
* **cargo:** plan affected packages for check, clippy, doc and MSRV lanes ([#436](https://github.com/gigaverse-app/ci-esta/issues/436)) ([dda8676](https://github.com/gigaverse-app/ci-esta/commit/dda8676cec90673c266547be4613aa932be793ba))
* **observability:** distinguish skipped and reused lanes on PR board ([#442](https://github.com/gigaverse-app/ci-esta/issues/442)) ([3b7457a](https://github.com/gigaverse-app/ci-esta/commit/3b7457ab492f488a0c3a136ec15a77322ee0dfab))
* **planning:** scope lanes to their test runner and run Cargo lanes for unmapped targets ([#438](https://github.com/gigaverse-app/ci-esta/issues/438)) ([22f1b4d](https://github.com/gigaverse-app/ci-esta/commit/22f1b4d3227de613ada63b470965881321a73120))


### Bug fixes

* **adoption,ci:** add workflow concurrency rules and eliminate gate-indirect false positives ([#435](https://github.com/gigaverse-app/ci-esta/issues/435)) ([678dca6](https://github.com/gigaverse-app/ci-esta/commit/678dca60068dbd154a9e1fb405a0d200a2311ecb))
* **reuse:** bound execution_context measurement and disambiguate lane-decision artifacts ([#446](https://github.com/gigaverse-app/ci-esta/issues/446)) ([552e2f7](https://github.com/gigaverse-app/ci-esta/commit/552e2f7eda6bc7c84647e0e6c0485172f754508a))


### Performance

* **planning:** batch git file reads, use CSafeLoader, and reuse workflow graphs ([#445](https://github.com/gigaverse-app/ci-esta/issues/445)) ([e593fef](https://github.com/gigaverse-app/ci-esta/commit/e593fef3295154afc8d205d87f962198eb5b518e))


### Documentation

* add case studies and frontpage measured impact highlights ([#440](https://github.com/gigaverse-app/ci-esta/issues/440)) ([02fffa2](https://github.com/gigaverse-app/ci-esta/commit/02fffa2ea5d9cea8edf74379990cfd405a2d1ec1))

## [1.57.0](https://github.com/gigaverse-app/ci-esta/compare/v1.56.0...v1.57.0) (2027-01-02)


### Features

* **adoption,check-repo:** detect shell type=gha Docker cache and reuse-after-merge cache starvation ([#430](https://github.com/gigaverse-app/ci-esta/issues/430)) ([f44f9cb](https://github.com/gigaverse-app/ci-esta/commit/f44f9cbae70882a74ba83d68aa153c2b775bc4d5))
* **cargo:** add Cargo and cargo-nextest test selection, sharding, and lane planning ([#432](https://github.com/gigaverse-app/ci-esta/issues/432)) ([1ec30cf](https://github.com/gigaverse-app/ci-esta/commit/1ec30cf961cc972026f89b05de61ec29c0a5eb56))
* **cargo:** add cargo-declarations audit CLI and Rust adoption guides ([#434](https://github.com/gigaverse-app/ci-esta/issues/434)) ([f837795](https://github.com/gigaverse-app/ci-esta/commit/f83779542fa4e9c6b5c83edc582d5134c2e5fae6))
* **planning:** do not classify non-Python packaging jobs as Python wheel builds ([#433](https://github.com/gigaverse-app/ci-esta/issues/433)) ([2f8b208](https://github.com/gigaverse-app/ci-esta/commit/2f8b208d93bdfbe238f4357ca6df72884541512a))
* **selection:** unify git diff reading, report dialects, and shard scheduling ([#427](https://github.com/gigaverse-app/ci-esta/issues/427)) ([7c87f08](https://github.com/gigaverse-app/ci-esta/commit/7c87f08731e29787ec320bc4d010e8b4b2ddae96))

## [1.56.0](https://github.com/gigaverse-app/ci-esta/compare/v1.55.0...v1.56.0) (2027-01-02)


### Features

* **doctor:** live mode, step breakdown, check-repo gate, and signal cleanup ([#422](https://github.com/gigaverse-app/ci-esta/issues/422)) ([317addf](https://github.com/gigaverse-app/ci-esta/commit/317addfc723f5adcc530d102e2e5834e54e5c837))
* **replay,actions:** counterfactual lane replay, setup-native-postgres, and docker-stage-key ([#423](https://github.com/gigaverse-app/ci-esta/issues/423)) ([e27145d](https://github.com/gigaverse-app/ci-esta/commit/e27145d642e102911ab58b3d69b4b07502a44f6c))


### Bug fixes

* **evidence,adoption:** classify HTTP 403 permission denial and guard checks: read ([#426](https://github.com/gigaverse-app/ci-esta/issues/426)) ([c0e2795](https://github.com/gigaverse-app/ci-esta/commit/c0e27957b4889597c34474d25cc13c562264ace0))

## [1.55.0](https://github.com/gigaverse-app/ci-esta/compare/v1.54.1...v1.55.0) (2027-01-01)


### Features

* **adoption:** report waste that any workflow file shows ([#413](https://github.com/gigaverse-app/ci-esta/issues/413)) ([8cdf25e](https://github.com/gigaverse-app/ci-esta/commit/8cdf25eb0edb317c9050226dcdf228f0a56f4f1a))
* harden onboarding guards, per-lane evidence, sticky PR resolution, doctor and scaffolds ([#421](https://github.com/gigaverse-app/ci-esta/issues/421)) ([812bbf1](https://github.com/gigaverse-app/ci-esta/commit/812bbf1cc762cdea23b275e1c5a0a2ff7befc72e))
* **local-tests:** record a local test run beside the branch ([#418](https://github.com/gigaverse-app/ci-esta/issues/418)) ([b828f35](https://github.com/gigaverse-app/ci-esta/commit/b828f353286bd27075ba64282cc94e607a36abfd))
* **observability:** price Namespace runners and six new GitHub labels ([#414](https://github.com/gigaverse-app/ci-esta/issues/414)) ([785e8fa](https://github.com/gigaverse-app/ci-esta/commit/785e8fa26b1871c91912342fc49825eb5651ceef))
* **observability:** report wasted runner time with ci-esta waste ([#415](https://github.com/gigaverse-app/ci-esta/issues/415)) ([91b49bc](https://github.com/gigaverse-app/ci-esta/commit/91b49bc870996c2cfc6ff85e386583e98044f39e))
* **testing:** list slow tests and repeated setup from recorded times ([#416](https://github.com/gigaverse-app/ci-esta/issues/416)) ([ed8f3bb](https://github.com/gigaverse-app/ci-esta/commit/ed8f3bbfaf138f0942067670734a5a0a77d0dd67))


### Bug fixes

* **skills:** make the setup skill's frontmatter valid YAML ([#417](https://github.com/gigaverse-app/ci-esta/issues/417)) ([86908b0](https://github.com/gigaverse-app/ci-esta/commit/86908b02686fcc4547a8980961a529360afa6b21))

## [1.54.1](https://github.com/gigaverse-app/ci-esta/compare/v1.54.0...v1.54.1) (2026-12-23)


### Bug fixes

* **sticky:** bring back the banner and the badges ([#410](https://github.com/gigaverse-app/ci-esta/issues/410)) ([e5fa60a](https://github.com/gigaverse-app/ci-esta/commit/e5fa60af625e15b9f3b7e188b8de7d1198d70f69))
* **sticky:** draw the board in the logo's style ([#412](https://github.com/gigaverse-app/ci-esta/issues/412)) ([4878815](https://github.com/gigaverse-app/ci-esta/commit/4878815ec78bae07c0e25aeb647b219a10a0c88b))

## [1.54.0](https://github.com/gigaverse-app/ci-esta/compare/v1.53.0...v1.54.0) (2026-12-23)


### Features

* **adoption:** warn about hand-written lists that decide whether a check runs ([#408](https://github.com/gigaverse-app/ci-esta/issues/408)) ([6282502](https://github.com/gigaverse-app/ci-esta/commit/62825020ea57918c9a455e992fd806a5c61d6a3e))
* **report:** one board from start to finish ([#405](https://github.com/gigaverse-app/ci-esta/issues/405)) ([710b5ad](https://github.com/gigaverse-app/ci-esta/commit/710b5ad45373157cef345461c47c7f9940cae23f))
* **report:** predicted duration and clearer diagnostic folds ([#404](https://github.com/gigaverse-app/ci-esta/issues/404)) ([28d483f](https://github.com/gigaverse-app/ci-esta/commit/28d483f80cf749bb15100cf6d052b8cc00cc97b8))
* **reuse:** publish why each lane rested or ran ([#403](https://github.com/gigaverse-app/ci-esta/issues/403)) ([b986443](https://github.com/gigaverse-app/ci-esta/commit/b986443a7344ec06e23fb0fc828b6221ad40510c))


### Bug fixes

* **ci:** run the quint lane when anything it imports changes ([#406](https://github.com/gigaverse-app/ci-esta/issues/406)) ([80051e0](https://github.com/gigaverse-app/ci-esta/commit/80051e0e81b95c8327b5c07f2eac352b7947fba5))
* **report:** say "1 lane reused" ([#409](https://github.com/gigaverse-app/ci-esta/issues/409)) ([80e3ada](https://github.com/gigaverse-app/ci-esta/commit/80e3adaf8d59dade7f516c08634c198b48280ae8))

## [1.53.0](https://github.com/gigaverse-app/ci-esta/compare/v1.52.2...v1.53.0) (2026-12-22)


### Features

* **testing:** run the parts of one divided test file safely ([#401](https://github.com/gigaverse-app/ci-esta/issues/401)) ([5978998](https://github.com/gigaverse-app/ci-esta/commit/5978998c75fa886d165f466d6f904c76812c2520))

## [1.52.2](https://github.com/gigaverse-app/ci-esta/compare/v1.52.1...v1.52.2) (2026-12-22)


### Bug fixes

* **release-base:** accept a merged release run listed under the next release PR ([#399](https://github.com/gigaverse-app/ci-esta/issues/399)) ([2b6bfcf](https://github.com/gigaverse-app/ci-esta/commit/2b6bfcf2581cb5190b4c402a901502477ea8d7ca))

## [1.52.1](https://github.com/gigaverse-app/ci-esta/compare/v1.52.0...v1.52.1) (2026-12-22)


### Bug fixes

* **release-base:** recheck past a merged release PR ([#397](https://github.com/gigaverse-app/ci-esta/issues/397)) ([2f0a5b7](https://github.com/gigaverse-app/ci-esta/commit/2f0a5b7c947897573488c0d33c9728340eb6a6c4))

## [1.52.0](https://github.com/gigaverse-app/ci-esta/compare/v1.51.0...v1.52.0) (2026-12-21)


### Features

* **release-please:** read release history from Git instead of the REST API ([#394](https://github.com/gigaverse-app/ci-esta/issues/394)) ([6676012](https://github.com/gigaverse-app/ci-esta/commit/66760127654126dedc2ecde59668347705a4a6c4))
* **runs:** read the jobs and steps of many workflow runs in batches ([#392](https://github.com/gigaverse-app/ci-esta/issues/392)) ([729cb5f](https://github.com/gigaverse-app/ci-esta/commit/729cb5f7ff1edf186f764b978967bd56e575e7e4))
* **test-recovery:** resume Playwright cases on the same deployed build ([#387](https://github.com/gigaverse-app/ci-esta/issues/387)) ([f80df19](https://github.com/gigaverse-app/ci-esta/commit/f80df197d1044521c26940ca145877362bf813ea))

## [1.51.0](https://github.com/gigaverse-app/ci-esta/compare/v1.50.1...v1.51.0) (2026-12-21)


### Features

* **release-base:** recheck from the nearest proven ancestor of stale squashes ([#390](https://github.com/gigaverse-app/ci-esta/issues/390)) ([91c4524](https://github.com/gigaverse-app/ci-esta/commit/91c4524aee66454b778282f7e70b0bd5c30b1107))

## [1.50.1](https://github.com/gigaverse-app/ci-esta/compare/v1.50.0...v1.50.1) (2026-12-21)


### Performance

* **bun:** keep CI test and post-gate edits out of full-suite fallback ([#388](https://github.com/gigaverse-app/ci-esta/issues/388)) ([47fad79](https://github.com/gigaverse-app/ci-esta/commit/47fad79f351246e0919059edd847a1769211581b))

## [1.50.0](https://github.com/gigaverse-app/ci-esta/compare/v1.49.0...v1.50.0) (2026-12-21)


### Features

* **actions:** recover a verified comparison base for stale squash merges ([#384](https://github.com/gigaverse-app/ci-esta/issues/384)) ([fa72a70](https://github.com/gigaverse-app/ci-esta/commit/fa72a7019c7c19e4f1d1a9c16f5b6722a35ae2ce))


### Bug fixes

* **release-scope:** verify bot approvals before first execution ([#386](https://github.com/gigaverse-app/ci-esta/issues/386)) ([6ff44c0](https://github.com/gigaverse-app/ci-esta/commit/6ff44c053895559baeef93ef1a0ffa18126151f0))

## [1.49.0](https://github.com/gigaverse-app/ci-esta/compare/v1.48.0...v1.49.0) (2026-12-21)


### Features

* **release-scope:** add python-workspace release classifier profile ([#382](https://github.com/gigaverse-app/ci-esta/issues/382)) ([e8295e3](https://github.com/gigaverse-app/ci-esta/commit/e8295e340879a1c04af1b713bcc620e8b3eacb65))

## [1.48.0](https://github.com/gigaverse-app/ci-esta/compare/v1.47.0...v1.48.0) (2026-12-21)


### Features

* **actions:** add publish-pytest-evidence action and workflow helpers ([#377](https://github.com/gigaverse-app/ci-esta/issues/377)) ([d1968a6](https://github.com/gigaverse-app/ci-esta/commit/d1968a6950d65ebe8c4b7e6d5ff9e41f1e2ae272))
* **actions:** add verify-release-base action for release-base validation proof ([#381](https://github.com/gigaverse-app/ci-esta/issues/381)) ([b6e2be6](https://github.com/gigaverse-app/ci-esta/commit/b6e2be60772ed861176301ec9c668dde079f2fa2))
* **actions:** add verify-release-lock offline lock verification action ([#379](https://github.com/gigaverse-app/ci-esta/issues/379)) ([64749f2](https://github.com/gigaverse-app/ci-esta/commit/64749f266b2018468a82307e1061690a82b2e22b))
* **policy:** guard release-scope wiring and skipped-ancestor implicit success ([#374](https://github.com/gigaverse-app/ci-esta/issues/374)) ([7d7c04f](https://github.com/gigaverse-app/ci-esta/commit/7d7c04fd9b2e5dca2268a183d878ba66dd8b83fa))
* **release-scope:** add override label inputs and python version output ([#375](https://github.com/gigaverse-app/ci-esta/issues/375)) ([9740f5b](https://github.com/gigaverse-app/ci-esta/commit/9740f5bfe80a4c7a51675be135cdfe01aa39eee4))
* **release-version:** add simple and python-module classifier profiles ([#378](https://github.com/gigaverse-app/ci-esta/issues/378)) ([83ee625](https://github.com/gigaverse-app/ci-esta/commit/83ee625adedbffa0b363318395e27b569e5a9071))
* **validation-gate:** add native release-only waiver, summary, and output ([#376](https://github.com/gigaverse-app/ci-esta/issues/376)) ([344231d](https://github.com/gigaverse-app/ci-esta/commit/344231d36a5cdb1075e43a5eea6f3431c6e9de62))

## [1.47.0](https://github.com/gigaverse-app/ci-esta/compare/v1.46.0...v1.47.0) (2026-12-21)


### Features

* **observability:** add historical runner sizing and opportunity ranking ([#367](https://github.com/gigaverse-app/ci-esta/issues/367)) ([cb83618](https://github.com/gigaverse-app/ci-esta/commit/cb836186769a108b49075693e61751f82876dce2))
* **observability:** add provider-neutral per-phase CPU, overlap and bottleneck diagnostics ([#368](https://github.com/gigaverse-app/ci-esta/issues/368)) ([e7cb862](https://github.com/gigaverse-app/ci-esta/commit/e7cb8626e5b679e6cb7edbe72ab03527e420eea3))
* **observability:** add scoped workload evidence producers and interpreter ([#371](https://github.com/gigaverse-app/ci-esta/issues/371)) ([d201251](https://github.com/gigaverse-app/ci-esta/commit/d201251dff85b255d64a97c0661a047b2bfcf0f0))


### Bug fixes

* **ci:** eliminate cold-typecheck-scope smoke timing race ([#373](https://github.com/gigaverse-app/ci-esta/issues/373)) ([6b0a4c8](https://github.com/gigaverse-app/ci-esta/commit/6b0a4c8bb82e95f9f68d9f2113ab930e9357f7eb))

## [1.46.0](https://github.com/gigaverse-app/ci-esta/compare/v1.45.0...v1.46.0) (2026-12-21)


### Features

* **actions:** add release-scope action and untrack test-impact cache ([#363](https://github.com/gigaverse-app/ci-esta/issues/363)) ([1ce7ca9](https://github.com/gigaverse-app/ci-esta/commit/1ce7ca9d1444c89e67803f4ad3e8b1672a0b4c73))
* **ci-observability:** render Shard balance and Runner sizing sticky sections ([#369](https://github.com/gigaverse-app/ci-esta/issues/369)) ([44a69a1](https://github.com/gigaverse-app/ci-esta/commit/44a69a1cc737af33f9ac763ea2905f72a7ccd324))
* **ci:** skip regression and Quint on strict version-only releases ([#365](https://github.com/gigaverse-app/ci-esta/issues/365)) ([99571a5](https://github.com/gigaverse-app/ci-esta/commit/99571a539f45b430cb566e90a902708634647db9))
* **evidence:** add bounded freshness, pre-filtered search, and per-lane decisions ([#364](https://github.com/gigaverse-app/ci-esta/issues/364)) ([f17516c](https://github.com/gigaverse-app/ci-esta/commit/f17516cb8da10470ea26b036367658f6cdffe23a))
* **observability:** ingest native Jog step samples via generic evidence hooks ([#366](https://github.com/gigaverse-app/ci-esta/issues/366)) ([e2d937b](https://github.com/gigaverse-app/ci-esta/commit/e2d937b815bdb205021836135d6bb27c690c71b4))

## [1.45.0](https://github.com/gigaverse-app/ci-esta/compare/v1.44.1...v1.45.0) (2026-12-21)


### Features

* **image:** generate independent uv layers from an ordered group plan ([#362](https://github.com/gigaverse-app/ci-esta/issues/362)) ([d3f9cab](https://github.com/gigaverse-app/ci-esta/commit/d3f9cabb5321128ba8e79f3d40623ddcd00ba41e))


### Performance

* **timings:** overlap independent merged PR evidence reads ([#360](https://github.com/gigaverse-app/ci-esta/issues/360)) ([d72d9b0](https://github.com/gigaverse-app/ci-esta/commit/d72d9b0543d5d5d240c39fa8b4805f8b74dadf66))

## [1.44.1](https://github.com/gigaverse-app/ci-esta/compare/v1.44.0...v1.44.1) (2026-12-20)


### Performance

* **github:** reduce GitHub REST API calls in observability and obsolete-run cancellation ([#358](https://github.com/gigaverse-app/ci-esta/issues/358)) ([e59b6c8](https://github.com/gigaverse-app/ci-esta/commit/e59b6c8bc4b299139255e2a7cfe0abc0a8666b91))

## [1.44.0](https://github.com/gigaverse-app/ci-esta/compare/v1.43.0...v1.44.0) (2026-12-20)


### Features

* **actions:** expose timing restore hits and forward the graph cache policy ([#356](https://github.com/gigaverse-app/ci-esta/issues/356)) ([4a5fd81](https://github.com/gigaverse-app/ci-esta/commit/4a5fd8188a05d9fe5060b94e675cf457928be2ab))

## [1.43.0](https://github.com/gigaverse-app/ci-esta/compare/v1.42.0...v1.43.0) (2026-12-20)


### Features

* **cache:** default to automatic backend selection and zstd on Jog ([#355](https://github.com/gigaverse-app/ci-esta/issues/355)) ([3bcbfde](https://github.com/gigaverse-app/ci-esta/commit/3bcbfde309b84831628e12390214de17536a8287))


### Bug fixes

* **testing:** publish the diagnostic child PID atomically ([#353](https://github.com/gigaverse-app/ci-esta/issues/353)) ([c0a0201](https://github.com/gigaverse-app/ci-esta/commit/c0a0201058fbb72074f321b43283f2d7bab06fc4))

## [1.42.0](https://github.com/gigaverse-app/ci-esta/compare/v1.41.3...v1.42.0) (2026-12-20)


### Features

* **adoption:** support matrix include and exclude in check-workflow ([#346](https://github.com/gigaverse-app/ci-esta/issues/346)) ([306ef30](https://github.com/gigaverse-app/ci-esta/commit/306ef30ac7380f2e1ffefd1d2d994ba5cc2a9672))
* **observability:** add runner pricing plugins with per-second Jog billing ([#349](https://github.com/gigaverse-app/ci-esta/issues/349)) ([68cd358](https://github.com/gigaverse-app/ci-esta/commit/68cd35816be37d3c08684189fb08105ec1e15236))
* **observability:** extend runner plugins with Jog telemetry, cache reporting and cost comparisons ([#350](https://github.com/gigaverse-app/ci-esta/issues/350)) ([e00d051](https://github.com/gigaverse-app/ci-esta/commit/e00d051c77558a67af9c11da317ecea25e9e0253))


### Performance

* **actions:** reuse caller uv and share stamped tool-runtime across actions ([#347](https://github.com/gigaverse-app/ci-esta/issues/347)) ([4375391](https://github.com/gigaverse-app/ci-esta/commit/43753910d0babeee6efd74a2bdbd160744ab579b))
* **evidence:** resolve independent lanes and inventory subtrees concurrently ([#348](https://github.com/gigaverse-app/ci-esta/issues/348)) ([3d1b54e](https://github.com/gigaverse-app/ci-esta/commit/3d1b54edcfba3446f2f2abd124bdf39fd483e697))


### Documentation

* **adoption:** preserve producer evidence across partial reruns ([#342](https://github.com/gigaverse-app/ci-esta/issues/342)) ([b437e21](https://github.com/gigaverse-app/ci-esta/commit/b437e2159e65201784f6122eadec9ea344310ba9))

## [1.41.3](https://github.com/gigaverse-app/ci-esta/compare/v1.41.2...v1.41.3) (2026-11-30)


### Bug fixes

* **setup:** make room on the runner by removing the environments used longest ago ([#340](https://github.com/gigaverse-app/ci-esta/issues/340)) ([c28885b](https://github.com/gigaverse-app/ci-esta/commit/c28885b715fe7a41e3c66030e352ddb75c97b061))

## [1.41.2](https://github.com/gigaverse-app/ci-esta/compare/v1.41.1...v1.41.2) (2026-11-30)


### Performance

* **setup:** start from the environment an earlier job left on the runner ([#338](https://github.com/gigaverse-app/ci-esta/issues/338)) ([e616af6](https://github.com/gigaverse-app/ci-esta/commit/e616af6619c501c0397403ca448b9e1b718e7eba))

## [1.41.1](https://github.com/gigaverse-app/ci-esta/compare/v1.41.0...v1.41.1) (2026-11-30)


### Bug fixes

* **setup:** keep the first job on a runner fast and fill its folder afterwards ([#336](https://github.com/gigaverse-app/ci-esta/issues/336)) ([0eedd98](https://github.com/gigaverse-app/ci-esta/commit/0eedd981d65b5084854028c0ef0398a5dde359c0))

## [1.41.0](https://github.com/gigaverse-app/ci-esta/compare/v1.40.0...v1.41.0) (2026-11-30)


### Features

* **setup:** install from the folder a runner keeps packages in ([#334](https://github.com/gigaverse-app/ci-esta/issues/334)) ([ecd103b](https://github.com/gigaverse-app/ci-esta/commit/ecd103b5274b43da7b4a9e3ca4fe2922d3cff974))

## [1.40.0](https://github.com/gigaverse-app/ci-esta/compare/v1.39.0...v1.40.0) (2026-11-27)


### Features

* **adoption:** stop advising Python selection for a workflow that calls plan-work ([#329](https://github.com/gigaverse-app/ci-esta/issues/329)) ([1b669ae](https://github.com/gigaverse-app/ci-esta/commit/1b669ae41a2b4afec00bc10a1f0b0b22bf3147c0))
* **queue:** measure workflows started by any event, and say why a report is empty ([#328](https://github.com/gigaverse-app/ci-esta/issues/328)) ([8034afd](https://github.com/gigaverse-app/ci-esta/commit/8034afd25b74f73e320b83a54bc47d682528c14a))


### Bug fixes

* **git:** keep the tracked-file inventory when GIT_LITERAL_PATHSPECS is set ([#331](https://github.com/gigaverse-app/ci-esta/issues/331)) ([581725a](https://github.com/gigaverse-app/ci-esta/commit/581725abef76bd0120e3436a20ac1fd487fadf3c))
* read the GitHub event payload as UTF-8 whatever the locale ([#330](https://github.com/gigaverse-app/ci-esta/issues/330)) ([7446451](https://github.com/gigaverse-app/ci-esta/commit/7446451b78fc02650a1d82455437ed6c041158a2))
* **retry:** find Bun failures in GitHub Actions logs and name the file each belongs to ([#326](https://github.com/gigaverse-app/ci-esta/issues/326)) ([9e082e7](https://github.com/gigaverse-app/ci-esta/commit/9e082e73194bff67a84997399fc741cd52504705))
* **retry:** name the test file when pytest prints no FAILED line for a failure ([#327](https://github.com/gigaverse-app/ci-esta/issues/327)) ([1a593e0](https://github.com/gigaverse-app/ci-esta/commit/1a593e01877cc5f640f537c15554767c977e6c5c))

## [1.39.0](https://github.com/gigaverse-app/ci-esta/compare/v1.38.1...v1.39.0) (2026-11-27)


### Features

* **cli:** measure runner wait, cache and work time for any workflow job ([#319](https://github.com/gigaverse-app/ci-esta/issues/319)) ([846cf3c](https://github.com/gigaverse-app/ci-esta/commit/846cf3cbd28fedb5ad3028feaba40eeca78b2199))
* **cli:** print the commands that rerun pytest, Bun and Lake failures from a log ([#318](https://github.com/gigaverse-app/ci-esta/issues/318)) ([243b12c](https://github.com/gigaverse-app/ci-esta/commit/243b12c6b50b06b077998d48baef46fc6a2568b8))

## [1.38.1](https://github.com/gigaverse-app/ci-esta/compare/v1.38.0...v1.38.1) (2026-11-27)


### Documentation

* report the Lean extractor's coverage after the command scanner ([#316](https://github.com/gigaverse-app/ci-esta/issues/316)) ([5515ab3](https://github.com/gigaverse-app/ci-esta/commit/5515ab38e32fad9dd73ce2a03e267476a88c7469))

## [1.38.0](https://github.com/gigaverse-app/ci-esta/compare/v1.37.0...v1.38.0) (2026-11-27)


### Features

* **adoption:** recognize lean-action and chained Lake builds as the proof workflow ([#312](https://github.com/gigaverse-app/ci-esta/issues/312)) ([61ca195](https://github.com/gigaverse-app/ci-esta/commit/61ca19529dc991d673260ebd4ef037bbcd9d8c1b))


### Bug fixes

* **actions:** report a Lean seed miss when python3 has no tomllib ([#311](https://github.com/gigaverse-app/ci-esta/issues/311)) ([89fb952](https://github.com/gigaverse-app/ci-esta/commit/89fb95276af50fcb61716230f2690e2d633b5935))
* **lean:** stop preflight from reporting nothing to do when it missed work ([#310](https://github.com/gigaverse-app/ci-esta/issues/310)) ([86acdf7](https://github.com/gigaverse-app/ci-esta/commit/86acdf7468791a687bd6ca57c227e954f2792db0))
* **lean:** take retry targets from Lake's own failure lines ([#309](https://github.com/gigaverse-app/ci-esta/issues/309)) ([c74f701](https://github.com/gigaverse-app/ci-esta/commit/c74f70193e3313d3030253e43ae96f50b275ca93))

## [1.37.0](https://github.com/gigaverse-app/ci-esta/compare/v1.36.0...v1.37.0) (2026-11-27)


### Features

* **lean:** compare compiled declaration types across builds ([64416a3](https://github.com/gigaverse-app/ci-esta/commit/64416a39119d53237f69c4abe4c060637b784c18))

## [1.36.0](https://github.com/gigaverse-app/ci-esta/compare/v1.35.1...v1.36.0) (2026-11-26)


### Features

* **lean:** derive Lake retry commands from failed build logs ([6020195](https://github.com/gigaverse-app/ci-esta/commit/6020195a1104244cd107b06ca7a860a789c7aa3f))

## [1.35.1](https://github.com/gigaverse-app/ci-esta/compare/v1.35.0...v1.35.1) (2026-11-26)


### Bug fixes

* **lean:** retain the CLI entry point in published wheels ([#303](https://github.com/gigaverse-app/ci-esta/issues/303)) ([3153abe](https://github.com/gigaverse-app/ci-esta/commit/3153abe62f3a1ea58755b0d0b7ce7d4b17670f27))

## [1.35.0](https://github.com/gigaverse-app/ci-esta/compare/v1.34.1...v1.35.0) (2026-11-26)


### Features

* **lean:** ship advisory preflight and CI timing commands ([#300](https://github.com/gigaverse-app/ci-esta/issues/300)) ([9249480](https://github.com/gigaverse-app/ci-esta/commit/924948065ded56d1c7e1e16c2792274dd31d056a))


### Documentation

* clarify how contributors can work on the Riemann proof ([#298](https://github.com/gigaverse-app/ci-esta/issues/298)) ([a730799](https://github.com/gigaverse-app/ci-esta/commit/a730799f43ef98770fde608949f8e55e87d5b085))
* make the case for failure-first Lean feedback ([#299](https://github.com/gigaverse-app/ci-esta/issues/299)) ([33315dc](https://github.com/gigaverse-app/ci-esta/commit/33315dc28c04d228cf4a942c56154ca4f5ca072e))
* put the 2× speedup in the Riemann article title ([#302](https://github.com/gigaverse-app/ci-esta/issues/302)) ([9244a3d](https://github.com/gigaverse-app/ci-esta/commit/9244a3d35bc5deb77f77aefe981b65af35089f62))

## [1.34.1](https://github.com/gigaverse-app/ci-esta/compare/v1.34.0...v1.34.1) (2026-11-26)


### Bug fixes

* **report:** write observer artifacts and summaries as UTF-8 ([#296](https://github.com/gigaverse-app/ci-esta/issues/296)) ([b3e344b](https://github.com/gigaverse-app/ci-esta/commit/b3e344ba11410d47c0b930c4375610e6786882ff))


### Documentation

* add the Riemann Hypothesis CI case study ([#294](https://github.com/gigaverse-app/ci-esta/issues/294)) ([ef35652](https://github.com/gigaverse-app/ci-esta/commit/ef35652890faf1d97313c3bb8e53c3285896eb08))
* show how to measure Lean cache verification ([#297](https://github.com/gigaverse-app/ci-esta/issues/297)) ([d8d0f25](https://github.com/gigaverse-app/ci-esta/commit/d8d0f2513d5f43c2cff39ea4e625cfe33c78357a))

## [1.34.0](https://github.com/gigaverse-app/ci-esta/compare/v1.33.0...v1.34.0) (2026-11-26)


### Features

* **actions:** restore prehydrated Lean dependencies ([f35e9fc](https://github.com/gigaverse-app/ci-esta/commit/f35e9fc3f536e12f934804cbd570b39ca5d54449))
* **planner:** follow dependency manifests for workflow commands ([71d3a57](https://github.com/gigaverse-app/ci-esta/commit/71d3a57dbc738a365e3ab6d0ad4c05633791ba6f))


### Bug fixes

* **lean:** keep artifacts outside linked Elan toolchains ([c6e463d](https://github.com/gigaverse-app/ci-esta/commit/c6e463ddf8a6763f95c08d8d428ace23e902b0fa))

## [1.33.0](https://github.com/gigaverse-app/ci-esta/compare/v1.32.0...v1.33.0) (2026-11-20)


### Features

* **ci:** resolve prior test failures from the parent workflow ([b98d746](https://github.com/gigaverse-app/ci-esta/commit/b98d7465c8aacc7e81e21e7ced62297f8bbb892d))

## [1.32.0](https://github.com/gigaverse-app/ci-esta/compare/v1.31.1...v1.32.0) (2026-11-20)


### Features

* **pytest:** learn lane weights for wholly deselected files ([3c5e3ca](https://github.com/gigaverse-app/ci-esta/commit/3c5e3ca9fa9ae2581c961c6eec5a3b47a269f22e))

## [1.31.1](https://github.com/gigaverse-app/ci-esta/compare/v1.31.0...v1.31.1) (2026-11-20)


### Bug fixes

* **planner:** include graph-selected Bun files in lane plans ([5691e41](https://github.com/gigaverse-app/ci-esta/commit/5691e411dd165a8c31f73c941b708f5ad89574f1))

## [1.31.0](https://github.com/gigaverse-app/ci-esta/compare/v1.30.2...v1.31.0) (2026-11-20)


### Features

* **observability:** account for workers dispatched by a workflow ([40ee8f3](https://github.com/gigaverse-app/ci-esta/commit/40ee8f337113c38f8b4f05d326665206d4720dad))

## [1.30.2](https://github.com/gigaverse-app/ci-esta/compare/v1.30.1...v1.30.2) (2026-11-20)


### Performance

* **selection:** skip unreachable scan history on rewritten PRs ([#280](https://github.com/gigaverse-app/ci-esta/issues/280)) ([33352f5](https://github.com/gigaverse-app/ci-esta/commit/33352f5566aac1b8356fcf11eb46319f293d39be))

## [1.30.1](https://github.com/gigaverse-app/ci-esta/compare/v1.30.0...v1.30.1) (2026-11-20)


### Bug fixes

* **evidence:** recognize normalized Python distribution names ([a6c373d](https://github.com/gigaverse-app/ci-esta/commit/a6c373da25c6861a9db333969b702586d6d7aa1f))

## [1.30.0](https://github.com/gigaverse-app/ci-esta/compare/v1.29.1...v1.30.0) (2026-11-20)


### Features

* **bun:** recognize completed-run observers in file selection ([5090ff7](https://github.com/gigaverse-app/ci-esta/commit/5090ff798bd8b6dfccba7f9b381051da2f071892))

## [1.29.1](https://github.com/gigaverse-app/ci-esta/compare/v1.29.0...v1.29.1) (2026-11-20)


### Bug fixes

* **selection:** recognize virtual uv roots in version-only releases ([1063196](https://github.com/gigaverse-app/ci-esta/commit/106319664eba70bfda9e9b469f7c7710f1118629))

## [1.29.0](https://github.com/gigaverse-app/ci-esta/compare/v1.28.1...v1.29.0) (2026-11-20)


### Features

* **report:** measure CPU in the assigned hosted slim container ([6b4034c](https://github.com/gigaverse-app/ci-esta/commit/6b4034c12ea2804f2ec02aecb2cea1fc1e005bd6))

## [1.28.1](https://github.com/gigaverse-app/ci-esta/compare/v1.28.0...v1.28.1) (2026-11-20)


### Performance

* **selection:** skip unreachable pytest history on rewritten PRs ([#270](https://github.com/gigaverse-app/ci-esta/issues/270)) ([05b1210](https://github.com/gigaverse-app/ci-esta/commit/05b12107cafb0214d3e247d64e4fd288ee1d3866))

## [1.28.0](https://github.com/gigaverse-app/ci-esta/compare/v1.27.0...v1.28.0) (2026-11-20)


### Features

* **selection:** recognize completed-workflow inputs in Bun lane plans ([2956407](https://github.com/gigaverse-app/ci-esta/commit/295640737e2b67fe7ba6d4be21c965652b4fc07e))

## [1.27.0](https://github.com/gigaverse-app/ci-esta/compare/v1.26.0...v1.27.0) (2026-11-20)


### Features

* **report:** measure hosted Linux CPU through job cleanup ([700de36](https://github.com/gigaverse-app/ci-esta/commit/700de36f2f0ac3b39ed2286632cd0094d2becadd))

## [1.26.0](https://github.com/gigaverse-app/ci-esta/compare/v1.25.1...v1.26.0) (2026-11-19)


### Features

* **report:** measure hosted runner CPU from resource logs ([68043d6](https://github.com/gigaverse-app/ci-esta/commit/68043d6e6ea9e60bfc3aa262c3d032d9247a241d))

## [1.25.1](https://github.com/gigaverse-app/ci-esta/compare/v1.25.0...v1.25.1) (2026-11-19)


### Bug fixes

* **report:** retain CPU reservations without a metrics endpoint ([e0c95e7](https://github.com/gigaverse-app/ci-esta/commit/e0c95e7636de25a123d75656515e14953dd82ff8))

## [1.25.0](https://github.com/gigaverse-app/ci-esta/compare/v1.24.0...v1.25.0) (2026-11-19)


### Features

* **report:** measure occupied and unused CPU capacity by runner pool ([#261](https://github.com/gigaverse-app/ci-esta/issues/261)) ([040ad93](https://github.com/gigaverse-app/ci-esta/commit/040ad93e955e8351b54b2b2eeef801cacb37e98b))


### Performance

* **bun:** speed up dependency reader checks during selection ([#259](https://github.com/gigaverse-app/ci-esta/issues/259)) ([a05fee8](https://github.com/gigaverse-app/ci-esta/commit/a05fee8846c18c374abc8db7d033d820cc1f5b33))

## [1.24.0](https://github.com/gigaverse-app/ci-esta/compare/v1.23.0...v1.24.0) (2026-11-19)


### Features

* **plan-work:** expose the selection base to downstream jobs ([#256](https://github.com/gigaverse-app/ci-esta/issues/256)) ([9c48f72](https://github.com/gigaverse-app/ci-esta/commit/9c48f722aea8191dbb39fea9c0fc6c5c0a8eb905))


### Performance

* **evidence:** read default-branch push runs eight at a time ([#258](https://github.com/gigaverse-app/ci-esta/issues/258)) ([fadf663](https://github.com/gigaverse-app/ci-esta/commit/fadf6632b56d8e8b4fc0c1b311dc3b87566adcda))

## [1.23.0](https://github.com/gigaverse-app/ci-esta/compare/v1.22.0...v1.23.0) (2026-11-19)


### Features

* **failed-first:** re-run what failed last time first, for Bun and pytest ([#255](https://github.com/gigaverse-app/ci-esta/issues/255)) ([33cc729](https://github.com/gigaverse-app/ci-esta/commit/33cc7292b4a110a9de70dec7cc7bb83dd831a9e2))


### Bug fixes

* **ci:** declare subprocess inputs for Bun selection ([#251](https://github.com/gigaverse-app/ci-esta/issues/251)) ([0baed0b](https://github.com/gigaverse-app/ci-esta/commit/0baed0befe95172216c7dd148ab92d7968b1c9ad))


### Documentation

* show where CI-esta beats 10× on time and runner cost ([#253](https://github.com/gigaverse-app/ci-esta/issues/253)) ([fbcacfa](https://github.com/gigaverse-app/ci-esta/commit/fbcacfa43665dba36b0f5a236068d49e73c104f9))

## [1.22.0](https://github.com/gigaverse-app/ci-esta/compare/v1.21.0...v1.22.0) (2026-11-18)


### Features

* **adoption:** record reviewed decisions with reasons in the repository ([#250](https://github.com/gigaverse-app/ci-esta/issues/250)) ([a0c088a](https://github.com/gigaverse-app/ci-esta/commit/a0c088a87aafe94f69a8fe9ac1bf2ef3460f2284))


### Documentation

* help new adopters try the tools on their own changes ([#248](https://github.com/gigaverse-app/ci-esta/issues/248)) ([2dd0ed6](https://github.com/gigaverse-app/ci-esta/commit/2dd0ed661ceda821daaef979a79ef5f0c59ef899))

## [1.21.0](https://github.com/gigaverse-app/ci-esta/compare/v1.20.1...v1.21.0) (2026-11-18)


### Features

* **adoption:** count only result-judging jobs as gates ([#247](https://github.com/gigaverse-app/ci-esta/issues/247)) ([9c411f9](https://github.com/gigaverse-app/ci-esta/commit/9c411f90ca083f43f18f87c8507b59528c02d929))

## [1.20.1](https://github.com/gigaverse-app/ci-esta/compare/v1.20.0...v1.20.1) (2026-11-18)


### Documentation

* **bun:** drop the deprecated policy from the example and cover push-triggered CI ([#245](https://github.com/gigaverse-app/ci-esta/issues/245)) ([18dd1ee](https://github.com/gigaverse-app/ci-esta/commit/18dd1ee1802bf3d4af0e478d340902ae7c0c53a3))
* show what CI saves and how to get started ([#243](https://github.com/gigaverse-app/ci-esta/issues/243)) ([bf2a5fd](https://github.com/gigaverse-app/ci-esta/commit/bf2a5fd36408424400c15344eaed855bfeb89db1))

## [1.20.0](https://github.com/gigaverse-app/ci-esta/compare/v1.19.1...v1.20.0) (2026-11-18)


### Features

* **bun:** ignore comments when detecting readers ([#240](https://github.com/gigaverse-app/ci-esta/issues/240)) ([46a66c5](https://github.com/gigaverse-app/ci-esta/commit/46a66c5074902279e6b810b63c6ff3a36c7cc1d0))
* **bun:** report no affected work when declarations select only always-run tests ([#241](https://github.com/gigaverse-app/ci-esta/issues/241)) ([365c7e9](https://github.com/gigaverse-app/ci-esta/commit/365c7e9a49f3d3580e9831076fe92eb2ea59079a))


### Bug fixes

* **api:** list the adopter Python API and test every name in it ([#239](https://github.com/gigaverse-app/ci-esta/issues/239)) ([6724d67](https://github.com/gigaverse-app/ci-esta/commit/6724d674bb8d4bf695f6a0977aff6080e66baa43))

## [1.19.1](https://github.com/gigaverse-app/ci-esta/compare/v1.19.0...v1.19.1) (2026-11-18)


### Bug fixes

* **bun:** follow fs bindings, report every undeclared reader, audit declarations ([#238](https://github.com/gigaverse-app/ci-esta/issues/238)) ([d23365f](https://github.com/gigaverse-app/ci-esta/commit/d23365f719e9608a0d6e38f49b9f95a0f18f3038))
* **bun:** require declarations only for reads and module-relative paths ([#236](https://github.com/gigaverse-app/ci-esta/issues/236)) ([9042ea7](https://github.com/gigaverse-app/ci-esta/commit/9042ea736679d00bc8ce87029799547b6b8143db))

## [1.19.0](https://github.com/gigaverse-app/ci-esta/compare/v1.18.1...v1.19.0) (2026-11-17)


### Features

* **cache:** compile bytecode once before parallel test shards ([#234](https://github.com/gigaverse-app/ci-esta/issues/234)) ([be8c4cf](https://github.com/gigaverse-app/ci-esta/commit/be8c4cf33ff9194a64781a4e7bb1d9b777eb7b4e))

## [1.18.1](https://github.com/gigaverse-app/ci-esta/compare/v1.18.0...v1.18.1) (2026-11-17)


### Bug fixes

* **shards:** give each shard its own physical core while cores last ([#232](https://github.com/gigaverse-app/ci-esta/issues/232)) ([e92cd4e](https://github.com/gigaverse-app/ci-esta/commit/e92cd4eae465b37bfce5415cc1f2eb7da9b3e8bc))

## [1.18.0](https://github.com/gigaverse-app/ci-esta/compare/v1.17.3...v1.18.0) (2026-11-17)


### Features

* **shards:** place local shards on idle CPUs ([#230](https://github.com/gigaverse-app/ci-esta/issues/230)) ([c458b4a](https://github.com/gigaverse-app/ci-esta/commit/c458b4aaca5e9fa879e9ffb7eed0d9bef39f3010))

## [1.17.3](https://github.com/gigaverse-app/ci-esta/compare/v1.17.2...v1.17.3) (2026-11-17)


### Bug fixes

* **report:** expose selection artifacts in the CLI ([cd366e0](https://github.com/gigaverse-app/ci-esta/commit/cd366e008dabd02f5289233c03ef6f1fb4de9e2c))

## [1.17.2](https://github.com/gigaverse-app/ci-esta/compare/v1.17.1...v1.17.2) (2026-11-17)


### Bug fixes

* **adoption:** recognize native Bun execution and timing history ([6103b14](https://github.com/gigaverse-app/ci-esta/commit/6103b14fbf22b0880f924933a7515f6b0e75b33c))

## [1.17.1](https://github.com/gigaverse-app/ci-esta/compare/v1.17.0...v1.17.1) (2026-11-17)


### Bug fixes

* **cli:** support the isolated Actions source runtime ([23f4aca](https://github.com/gigaverse-app/ci-esta/commit/23f4acaf5efc10f13adc78b02c8568674d19c8e9))
* **timings:** let inherited cases and busy repositories teach shard timings ([#222](https://github.com/gigaverse-app/ci-esta/issues/222)) ([53c8c2f](https://github.com/gigaverse-app/ci-esta/commit/53c8c2f10d373ad6aa7e92f504fd0d7a3f900bbb))

## [1.17.0](https://github.com/gigaverse-app/ci-esta/compare/v1.16.0...v1.17.0) (2026-11-17)


### Features

* **cache:** let the uv cache share the workspace volume on self-hosted runners ([#218](https://github.com/gigaverse-app/ci-esta/issues/218)) ([7bf1f51](https://github.com/gigaverse-app/ci-esta/commit/7bf1f5145a8a72f92c8b30d266ba5cd44c7a60d0))


### Bug fixes

* **bun:** apply unknown-input fallback before lane admission ([1738435](https://github.com/gigaverse-app/ci-esta/commit/1738435c0f485d791b825964448c3dd276758d04))
* **bun:** keep admitted contracts out of pending lane graphs ([859fd87](https://github.com/gigaverse-app/ci-esta/commit/859fd87f069e0788401e24e1569d1aeb3e2ebf9f))
* **bun:** retain full fallback for undeclared runtime readers ([b852498](https://github.com/gigaverse-app/ci-esta/commit/b8524981c55490a0e81af267b646c6e3f7c63e7c))

## [1.16.0](https://github.com/gigaverse-app/ci-esta/compare/v1.15.4...v1.16.0) (2026-11-17)


### Features

* **selection:** reuse portable dependency declarations for Bun ([#215](https://github.com/gigaverse-app/ci-esta/issues/215)) ([84439d6](https://github.com/gigaverse-app/ci-esta/commit/84439d6d4c3e1ff70925c8582f50ad84a7d07a32))

## [1.15.4](https://github.com/gigaverse-app/ci-esta/compare/v1.15.3...v1.15.4) (2026-11-16)


### Performance

* **evidence:** read immutable validation inputs from checkout ([#212](https://github.com/gigaverse-app/ci-esta/issues/212)) ([2923a68](https://github.com/gigaverse-app/ci-esta/commit/2923a68348db8a64658ebafb50112f85837a4906))

## [1.15.3](https://github.com/gigaverse-app/ci-esta/compare/v1.15.2...v1.15.3) (2026-11-15)


### Bug fixes

* **quota:** bound optional evidence and artifact discovery ([#209](https://github.com/gigaverse-app/ci-esta/issues/209)) ([a81f7bc](https://github.com/gigaverse-app/ci-esta/commit/a81f7bcaef93928775e064845428429e5dd2ed85))
* **quota:** centralize evidence discovery and preserve newer results ([#211](https://github.com/gigaverse-app/ci-esta/issues/211)) ([e0987d0](https://github.com/gigaverse-app/ci-esta/commit/e0987d035f2994c69a8583b31b0dcecea7697cf6))

## [1.15.2](https://github.com/gigaverse-app/ci-esta/compare/v1.15.1...v1.15.2) (2026-11-15)


### Bug fixes

* **actions:** bound obsolete run discovery to active work ([#208](https://github.com/gigaverse-app/ci-esta/issues/208)) ([6e3e327](https://github.com/gigaverse-app/ci-esta/commit/6e3e327e5d07b3a66a717bd03b65263c4deccef7))


### Documentation

* **adoption:** preserve tested revision across evidence jobs ([#206](https://github.com/gigaverse-app/ci-esta/issues/206)) ([42b8971](https://github.com/gigaverse-app/ci-esta/commit/42b8971c81f71cf0968131d4dcac23092d4240b3))

## [1.15.1](https://github.com/gigaverse-app/ci-esta/compare/v1.15.0...v1.15.1) (2026-11-14)


### Bug fixes

* **selection:** centralize baseline policy and preserve checkout identity ([#204](https://github.com/gigaverse-app/ci-esta/issues/204)) ([9f33d04](https://github.com/gigaverse-app/ci-esta/commit/9f33d042f4d02ea5c2531a3bffe0a2b99005b37a))

## [1.15.0](https://github.com/gigaverse-app/ci-esta/compare/v1.14.1...v1.15.0) (2026-11-11)


### Features

* **timings:** learn from final merged PR validation ([#202](https://github.com/gigaverse-app/ci-esta/issues/202)) ([4f4725f](https://github.com/gigaverse-app/ci-esta/commit/4f4725f432d7cfb45bc107af2132337ee75acc0d))
* **timings:** learn merged PR costs automatically during restore ([#203](https://github.com/gigaverse-app/ci-esta/issues/203)) ([3bbdc48](https://github.com/gigaverse-app/ci-esta/commit/3bbdc489edb121ac78f7cd685fb58a624fe7e7b7))


### Bug fixes

* **security:** upgrade scanners and separate secret detection ([#200](https://github.com/gigaverse-app/ci-esta/issues/200)) ([ceeaf9a](https://github.com/gigaverse-app/ci-esta/commit/ceeaf9ac3db4c5658a60e32ad37dd69a8dfc3bc2))


### Documentation

* publish the case study's charts as standalone share-ready images ([#199](https://github.com/gigaverse-app/ci-esta/issues/199)) ([58dd490](https://github.com/gigaverse-app/ci-esta/commit/58dd490c3406b6a438443666c284191e4de4b17c))

## [1.14.1](https://github.com/gigaverse-app/ci-esta/compare/v1.14.0...v1.14.1) (2026-11-09)


### Bug fixes

* **report:** refresh sticky reports after gate configuration changes ([fb029e1](https://github.com/gigaverse-app/ci-esta/commit/fb029e10f88866d362825a02c1c1677bab701346))

## [1.14.0](https://github.com/gigaverse-app/ci-esta/compare/v1.13.0...v1.14.0) (2026-11-09)


### Features

* **planning:** support filename lanes and correct workflow input ownership ([9018f39](https://github.com/gigaverse-app/ci-esta/commit/9018f39c16abdef8383bb00d2d8732fe9e2a0122))


### Bug fixes

* **check-workflow:** reject jobs the gate requires but their conditions can skip ([#190](https://github.com/gigaverse-app/ci-esta/issues/190)) ([13ab0b4](https://github.com/gigaverse-app/ci-esta/commit/13ab0b492f2ab29d305f777fc15c2a241cdda6fb))
* **plan-work:** handle a missing base, plan against the tested merge, and read pytest-selective runners ([#185](https://github.com/gigaverse-app/ci-esta/issues/185)) ([310b0bf](https://github.com/gigaverse-app/ci-esta/commit/310b0bfe9239ae996022f1034db127400c3656bb))
* **plan-work:** require pytest-selective 1.3 for the tested-merge base and prove it ([#188](https://github.com/gigaverse-app/ci-esta/issues/188)) ([e47eb84](https://github.com/gigaverse-app/ci-esta/commit/e47eb84f7a27cb2bc8445f6b15b76c367ab4b56e))
* **planning:** read lanes from conditions that give the planner output a fallback ([#183](https://github.com/gigaverse-app/ci-esta/issues/183)) ([67fe170](https://github.com/gigaverse-app/ci-esta/commit/67fe170f266880cfd1b11cb96184b6890d4e3916))
* **planning:** select a job when the module it runs by name changes ([0ab88ce](https://github.com/gigaverse-app/ci-esta/commit/0ab88cefb92004f0e4b79580b39288a5ef1b7d76))

## [1.13.0](https://github.com/gigaverse-app/ci-esta/compare/v1.12.0...v1.13.0) (2026-11-09)


### Features

* check plain gates, report gate failures plainly and fix round-3 adoption friction ([#184](https://github.com/gigaverse-app/ci-esta/issues/184)) ([ee20f06](https://github.com/gigaverse-app/ci-esta/commit/ee20f06ea48f4a6c7ad756d0daae475a7a84d513))
* **reuse:** admit lanes in resolve-lane-evidence and verify they cover every gated job ([#176](https://github.com/gigaverse-app/ci-esta/issues/176)) ([9aa904e](https://github.com/gigaverse-app/ci-esta/commit/9aa904ee22e2bd777f71c8e3fb06aa02bb683398))


### Bug fixes

* **ci:** keep the timing example out of a re-dispatched Publish ([#181](https://github.com/gigaverse-app/ci-esta/issues/181)) ([8cf2367](https://github.com/gigaverse-app/ci-esta/commit/8cf23671a76385f4f0441b6afbfd3d674512df30))

## [1.12.0](https://github.com/gigaverse-app/ci-esta/compare/v1.11.0...v1.12.0) (2026-11-09)


### Features

* **ci:** share weekly checkpoints and reduce repeated validation work ([a5ea6bf](https://github.com/gigaverse-app/ci-esta/commit/a5ea6bf101be3c7ebd9ba5730362ab7f8ddb54cb))


### Bug fixes

* **bun:** build the module graph of a React Native app ([#170](https://github.com/gigaverse-app/ci-esta/issues/170)) ([e5d96ae](https://github.com/gigaverse-app/ci-esta/commit/e5d96ae68a07237488587aa70850702a7e00e1f4))
* **docs:** install CI-esta 1.11 or newer everywhere ([#171](https://github.com/gigaverse-app/ci-esta/issues/171)) ([3967b7d](https://github.com/gigaverse-app/ci-esta/commit/3967b7d23a558a0e02943ddccd257bc0b8eaf109))
* **plan-work:** install Bun when the repository has Bun tests ([#166](https://github.com/gigaverse-app/ci-esta/issues/166)) ([28f88a9](https://github.com/gigaverse-app/ci-esta/commit/28f88a93ad6023de006412e1a2bae8976abb4623))
* **reuse:** keep proof across CI-esta releases and accept trusted default-branch runs ([#172](https://github.com/gigaverse-app/ci-esta/issues/172)) ([686ffc1](https://github.com/gigaverse-app/ci-esta/commit/686ffc16286ae289b158bb8b50af4c13133baaa8))


### Performance

* **ci:** skip redundant planning and share workflow discovery ([147cde6](https://github.com/gigaverse-app/ci-esta/commit/147cde60185471b9c747f6ab88084f27f154ac9c))

## [1.11.0](https://github.com/gigaverse-app/ci-esta/compare/v1.10.0...v1.11.0) (2026-11-09)


### Features

* agent setup round 2, from a second adoption trial ([#167](https://github.com/gigaverse-app/ci-esta/issues/167)) ([a0453ae](https://github.com/gigaverse-app/ci-esta/commit/a0453aef2bab0ba39a89a89541f2cf5432b8c44a))

## [1.10.0](https://github.com/gigaverse-app/ci-esta/compare/v1.9.1...v1.10.0) (2026-11-09)


### Features

* **adoption:** flag version-only reuse with Release Please on push ([#157](https://github.com/gigaverse-app/ci-esta/issues/157)) ([2ed587b](https://github.com/gigaverse-app/ci-esta/commit/2ed587b9d8e34f062bede9810837791bb274fed0))


### Bug fixes

* **ci:** install Bun before planning the mixed test graph ([#160](https://github.com/gigaverse-app/ci-esta/issues/160)) ([c562ef1](https://github.com/gigaverse-app/ci-esta/commit/c562ef1df1322e750a4f5974582a175ff555eee8))


### Performance

* **planning:** select jobs by the Python they run, and give each public smoke job its own lane ([#158](https://github.com/gigaverse-app/ci-esta/issues/158)) ([c9ac500](https://github.com/gigaverse-app/ci-esta/commit/c9ac500648419f267a4fa038f1d81c65fa66032f))

## [1.9.1](https://github.com/gigaverse-app/ci-esta/compare/v1.9.0...v1.9.1) (2026-11-09)


### Bug fixes

* **docs:** install CI-esta 1.9 or newer everywhere ([#154](https://github.com/gigaverse-app/ci-esta/issues/154)) ([7e1ac39](https://github.com/gigaverse-app/ci-esta/commit/7e1ac391cc55e1f73c6005c74d43d48b955396eb))

## [1.9.0](https://github.com/gigaverse-app/ci-esta/compare/v1.8.0...v1.9.0) (2026-11-09)


### Features

* **adoption:** flag lane reuse that can never fire ([#147](https://github.com/gigaverse-app/ci-esta/issues/147)) ([0a93e6d](https://github.com/gigaverse-app/ci-esta/commit/0a93e6dc76f2bec75f66b00e7d4a2bef00495120))
* one-prompt agent setup, and fixes from a real adoption trial ([#152](https://github.com/gigaverse-app/ci-esta/issues/152)) ([40258b7](https://github.com/gigaverse-app/ci-esta/commit/40258b7376b630d8f4fad66722f4e452709059e2))


### Bug fixes

* **planning:** follow working directories, the repository's own action, declared reads and JavaScript runners ([#149](https://github.com/gigaverse-app/ci-esta/issues/149)) ([d8a6b0c](https://github.com/gigaverse-app/ci-esta/commit/d8a6b0cf783da79343a054c4e10cc95820dcfb4f))
* **windows:** discover native Git after the UCRT64 migration ([#148](https://github.com/gigaverse-app/ci-esta/issues/148)) ([e0ef53c](https://github.com/gigaverse-app/ci-esta/commit/e0ef53c9b0c5f4df521fb7b503edda1996cb4346))

## [1.8.0](https://github.com/gigaverse-app/ci-esta/compare/v1.7.0...v1.8.0) (2026-11-08)


### Features

* **check-workflow:** check against inferred lanes when there is no lane file ([#146](https://github.com/gigaverse-app/ci-esta/issues/146)) ([3e8747d](https://github.com/gigaverse-app/ci-esta/commit/3e8747d288e37d05ff83e523cbfc0e2b9e291679))
* **planning:** rules, with CI-esta's defaults as named rules you can replace ([#143](https://github.com/gigaverse-app/ci-esta/issues/143)) ([5437b18](https://github.com/gigaverse-app/ci-esta/commit/5437b1802b8f2e126ceaed678099531479736ddf))
* **planning:** show where each lane comes from and override only what is wrong ([#142](https://github.com/gigaverse-app/ci-esta/issues/142)) ([01bd51a](https://github.com/gigaverse-app/ci-esta/commit/01bd51a4272d4d301bbe6770ac835a8d858a9bdc))


### Bug fixes

* **ci:** refresh self-adoption and support pytest-selective 1.x ([#145](https://github.com/gigaverse-app/ci-esta/issues/145)) ([ad7f1a2](https://github.com/gigaverse-app/ci-esta/commit/ad7f1a2128f5a6f79113191ac1e75052dd9fd74a))

## [1.7.0](https://github.com/gigaverse-app/ci-esta/compare/v1.6.5...v1.7.0) (2026-11-08)


### Features

* **planning:** Bun tests reach lanes through Bun's module graph ([#138](https://github.com/gigaverse-app/ci-esta/issues/138)) ([3f59022](https://github.com/gigaverse-app/ci-esta/commit/3f5902222cd1af82bc82aac3945a22d36d3ca630))
* **planning:** plan lanes through a workflow graph ([#134](https://github.com/gigaverse-app/ci-esta/issues/134)) ([ad38587](https://github.com/gigaverse-app/ci-esta/commit/ad38587300f6a7fdff1d91e0d8ad00625af7805a))
* **planning:** run package jobs when the package's inputs change ([#139](https://github.com/gigaverse-app/ci-esta/issues/139)) ([d0e7955](https://github.com/gigaverse-app/ci-esta/commit/d0e7955529dfa43b76aa6d9bb47233199f1194b3))


### Bug fixes

* **planning:** follow every repository import Bun hides from the Bun lane graph ([#140](https://github.com/gigaverse-app/ci-esta/issues/140)) ([3100361](https://github.com/gigaverse-app/ci-esta/commit/31003618da34789bc300c3b65538888629cbd275))
* **resolve-lane-evidence:** never open bytecode caches while hashing shared tooling ([#135](https://github.com/gigaverse-app/ci-esta/issues/135)) ([0026b8e](https://github.com/gigaverse-app/ci-esta/commit/0026b8e0797459a9b5a7c51b3773a5f485372f40))

## [1.6.5](https://github.com/gigaverse-app/ci-esta/compare/v1.6.4...v1.6.5) (2026-11-08)


### Bug fixes

* **lint-ci-code:** fall back to the REST API when a release download fails ([#128](https://github.com/gigaverse-app/ci-esta/issues/128)) ([4b6fe8f](https://github.com/gigaverse-app/ci-esta/commit/4b6fe8f1a56b22a017cde1bb61aa2adb9ae366b0))

## [1.6.4](https://github.com/gigaverse-app/ci-esta/compare/v1.6.3...v1.6.4) (2026-11-08)


### Bug fixes

* **lint-ci-code:** cache checksum-pinned tool downloads and retry release-host errors ([#127](https://github.com/gigaverse-app/ci-esta/issues/127)) ([63a52f2](https://github.com/gigaverse-app/ci-esta/commit/63a52f2e079086dbdfbd89addf3a243697466d08))
* **testing:** let a lane's filter empty a shard without failing it ([#125](https://github.com/gigaverse-app/ci-esta/issues/125)) ([5f21d93](https://github.com/gigaverse-app/ci-esta/commit/5f21d9306f27ecb43912771980f67a1489c5aba6))

## [1.6.3](https://github.com/gigaverse-app/ci-esta/compare/v1.6.2...v1.6.3) (2026-10-28)


### Bug fixes

* **report:** count reused contracts behind aggregate gates ([#121](https://github.com/gigaverse-app/ci-esta/issues/121)) ([9ca9f70](https://github.com/gigaverse-app/ci-esta/commit/9ca9f70935b57aa50cfac677a5b1bb5f4dbe4822))
* **report:** refresh stale jobs after workflow completion ([#119](https://github.com/gigaverse-app/ci-esta/issues/119)) ([4dd8e64](https://github.com/gigaverse-app/ci-esta/commit/4dd8e64324d06e55292c91509aa5152703932058))

## [1.6.2](https://github.com/gigaverse-app/ci-esta/compare/v1.6.1...v1.6.2) (2026-10-26)


### Bug fixes

* **ci:** unify Python selection policy and validation evidence ([#117](https://github.com/gigaverse-app/ci-esta/issues/117)) ([d4347d5](https://github.com/gigaverse-app/ci-esta/commit/d4347d515da456263bfb7ebbdc21a9a486e9e836))
* **report:** distinguish CI gate completion from merge readiness ([#114](https://github.com/gigaverse-app/ci-esta/issues/114)) ([c101f10](https://github.com/gigaverse-app/ci-esta/commit/c101f1085b66ba2904b2e0605fc933d88add62f3))
* **report:** retain reports when test summaries exceed the display limit ([#115](https://github.com/gigaverse-app/ci-esta/issues/115)) ([e14c416](https://github.com/gigaverse-app/ci-esta/commit/e14c416310bb5e781d162a7359e4e9e71b927534))

## [1.6.1](https://github.com/gigaverse-app/ci-esta/compare/v1.6.0...v1.6.1) (2026-10-24)


### Bug fixes

* **ci:** align validation inputs and reuse accounting ([5e6059d](https://github.com/gigaverse-app/ci-esta/commit/5e6059d4e6bf9ab415a8d4de6fa2dc85ebefc06d))


### Performance

* **ci:** reuse merged validation for version-only releases ([2f363d0](https://github.com/gigaverse-app/ci-esta/commit/2f363d081b59484c8cc1bf16c6965c28e74cea7c))

## [1.6.0](https://github.com/gigaverse-app/ci-esta/compare/v1.5.1...v1.6.0) (2026-10-24)


### Features

* **cache:** report Bun setup and runner identity ([#108](https://github.com/gigaverse-app/ci-esta/issues/108)) ([29fd9b9](https://github.com/gigaverse-app/ci-esta/commit/29fd9b907a81064b9986cc92a0b59de08857ac91))
* **ci:** report bun capacity and require validated selection bases ([#110](https://github.com/gigaverse-app/ci-esta/issues/110)) ([aa9a171](https://github.com/gigaverse-app/ci-esta/commit/aa9a1711e9a58f49203016b1a05ddc0c8527fd37))

## [1.5.1](https://github.com/gigaverse-app/ci-esta/compare/v1.5.0...v1.5.1) (2026-10-24)


### Bug fixes

* **ci:** unblock secure consumers and deduplicate receipt reads ([#106](https://github.com/gigaverse-app/ci-esta/issues/106)) ([1edd5a9](https://github.com/gigaverse-app/ci-esta/commit/1edd5a96fbb7163e5922249bbd326e67ca2096dd))

## [1.5.0](https://github.com/gigaverse-app/ci-esta/compare/v1.4.2...v1.5.0) (2026-10-24)


### Features

* **ci:** centralize test policy and reusable execution mechanisms ([#98](https://github.com/gigaverse-app/ci-esta/issues/98)) ([3c476cd](https://github.com/gigaverse-app/ci-esta/commit/3c476cda3bc7d70c959ee6f52321b24e3aa942c0))
* **policy:** distinguish affected and affected-deep test profiles ([#104](https://github.com/gigaverse-app/ci-esta/issues/104)) ([7e0d65f](https://github.com/gigaverse-app/ci-esta/commit/7e0d65f81582046cd566f9615db50ddea85cc50e))

## [1.4.2](https://github.com/gigaverse-app/ci-esta/compare/v1.4.1...v1.4.2) (2026-10-24)


### Bug fixes

* **actions:** resolve reporting interpreters across platforms ([8fbbbfa](https://github.com/gigaverse-app/ci-esta/commit/8fbbbfa8c2b75d00c1c4ab7a2094822694ffdeec))
* **report:** align sticky metrics and compact header badges ([#100](https://github.com/gigaverse-app/ci-esta/issues/100)) ([a80ee5d](https://github.com/gigaverse-app/ci-esta/commit/a80ee5d695fe7fd3c3b44bfd47f3ee002f0a4173))
* **report:** centralize GitHub runner SKU prices ([#99](https://github.com/gigaverse-app/ci-esta/issues/99)) ([f53a36e](https://github.com/gigaverse-app/ci-esta/commit/f53a36e0461211d73f273a3913db2dcb182a12cc))
* **report:** recover observed sticky metrics and runner prices ([#96](https://github.com/gigaverse-app/ci-esta/issues/96)) ([5b8fb5a](https://github.com/gigaverse-app/ci-esta/commit/5b8fb5ae20b5bf465eb6b930047efebf2b6db2ee))
* **report:** show the actual test selection reason ([5486501](https://github.com/gigaverse-app/ci-esta/commit/5486501f9961b53d1f6b336f5f90b446c23994f7))

## [1.4.1](https://github.com/gigaverse-app/ci-esta/compare/v1.4.0...v1.4.1) (2026-10-24)


### Bug fixes

* **actions:** install the typecheck scope toolchain ([69e156f](https://github.com/gigaverse-app/ci-esta/commit/69e156fdf400c6d899167d5401d87ce4f46dd55e))


### Performance

* **actions:** overlap service pulls and use locked timing runtimes ([e56e382](https://github.com/gigaverse-app/ci-esta/commit/e56e382c3d4ca625d54e2aaeb9d2f6ef9cbf7dbb))
* **reporting:** reuse locked runtimes and overlap artifact reads ([28a5bd0](https://github.com/gigaverse-app/ci-esta/commit/28a5bd09aa9db2886d112ec1e32f351d73b07888))

## [1.4.0](https://github.com/gigaverse-app/ci-esta/compare/v1.3.1...v1.4.0) (2026-10-24)


### Features

* **adoption:** report integration gaps and share selector defaults ([#90](https://github.com/gigaverse-app/ci-esta/issues/90)) ([070ef1a](https://github.com/gigaverse-app/ci-esta/commit/070ef1a2819f7d86e7ecf67a3a94c61f71a85380))

## [1.3.1](https://github.com/gigaverse-app/ci-esta/compare/v1.3.0...v1.3.1) (2026-10-23)


### Bug fixes

* **actions:** derive planner runtimes from package metadata ([#88](https://github.com/gigaverse-app/ci-esta/issues/88)) ([1a93b6c](https://github.com/gigaverse-app/ci-esta/commit/1a93b6ca48b78a93e6c15d0bffda52f023d391e1))

## [1.3.0](https://github.com/gigaverse-app/ci-esta/compare/v1.2.0...v1.3.0) (2026-10-23)


### Features

* **timings:** add opt-in retained history adoption ([#86](https://github.com/gigaverse-app/ci-esta/issues/86)) ([cb12365](https://github.com/gigaverse-app/ci-esta/commit/cb12365d98ff4128d1dac0d86418708f06a3ea54))

## [1.2.0](https://github.com/gigaverse-app/ci-esta/compare/v1.1.4...v1.2.0) (2026-10-23)


### Features

* **timings:** share retained observation history ([#81](https://github.com/gigaverse-app/ci-esta/issues/81)) ([2615def](https://github.com/gigaverse-app/ci-esta/commit/2615def18d09f38e7377549286d770c78bb474a5))


### Bug fixes

* **branding:** restore CI-esta's Gantt banner ([b012d44](https://github.com/gigaverse-app/ci-esta/commit/b012d440303fe09ab932085fdddc6a9235f8c289))
* **ci:** preserve documentation skips after merge ([c376316](https://github.com/gigaverse-app/ci-esta/commit/c3763160b0a1a8e956b87bda86896a2e0e49caed))
* **ci:** select all runtime tests by declared dependencies ([9454e80](https://github.com/gigaverse-app/ci-esta/commit/9454e808977b7add231417fc687cb793eda8cc28))

## [1.1.4](https://github.com/gigaverse-app/ci-esta/compare/v1.1.3...v1.1.4) (2026-10-23)


### Bug fixes

* **docs:** refresh cached artwork when branding changes ([49ffd45](https://github.com/gigaverse-app/ci-esta/commit/49ffd45bcea1498f904c5a39d38a088e4bc15d72))
* **report:** unify Python and Bun headlines and publication ([360e170](https://github.com/gigaverse-app/ci-esta/commit/360e17064c777ad75678dbd0d96472d1ce9ae4e1))

## [1.1.3](https://github.com/gigaverse-app/ci-esta/compare/v1.1.2...v1.1.3) (2026-10-23)


### Bug fixes

* **report:** restore the approved sticky layout ([#67](https://github.com/gigaverse-app/ci-esta/issues/67)) ([5e196ba](https://github.com/gigaverse-app/ci-esta/commit/5e196ba7fe2acebc515a47288a19587ba7d67688))

## [1.1.2](https://github.com/gigaverse-app/ci-esta/compare/v1.1.1...v1.1.2) (2026-10-23)


### Bug fixes

* **report:** render shared pytest timing totals once ([#65](https://github.com/gigaverse-app/ci-esta/issues/65)) ([ae330a5](https://github.com/gigaverse-app/ci-esta/commit/ae330a539dc048c439a34730bdbe4d6c607a5851))

## [1.1.1](https://github.com/gigaverse-app/ci-esta/compare/v1.1.0...v1.1.1) (2026-10-23)


### Bug fixes

* **actions:** use the stable selector action API ([#62](https://github.com/gigaverse-app/ci-esta/issues/62)) ([a184c33](https://github.com/gigaverse-app/ci-esta/commit/a184c33f639cee2bcd163f7ac4d692659870bcd4))

## [1.1.0](https://github.com/gigaverse-app/ci-esta/compare/v1.0.0...v1.1.0) (2026-10-23)


### ⚠ BREAKING CHANGES

* **actions:** named action callers upgrading from older layouts must replace `.github/actions/NAME` or `NAME` with `actions/NAME` and select a revision containing that path.

### Features

* **actions:** group public entry points under actions directory ([#56](https://github.com/gigaverse-app/ci-esta/issues/56)) ([29c2008](https://github.com/gigaverse-app/ci-esta/commit/29c2008efb36d17bd4ddcc688f86e365f937152d))
* **report:** expose measured reuse, caches and shard efficiency ([#55](https://github.com/gigaverse-app/ci-esta/issues/55)) ([9cbd40e](https://github.com/gigaverse-app/ci-esta/commit/9cbd40ee1eac770348683ee22a4b1dd838f4486d))


### Bug fixes

* **actions:** keep the v1 API independent of package versions ([#61](https://github.com/gigaverse-app/ci-esta/issues/61)) ([698469b](https://github.com/gigaverse-app/ci-esta/commit/698469b4561f639ab2a4f54607028d6d8b991ca8))


### Refactoring

* **actions:** move implementations into the public actions directory ([#59](https://github.com/gigaverse-app/ci-esta/issues/59)) ([df41034](https://github.com/gigaverse-app/ci-esta/commit/df410342aa4bf53fd743b8c5d82e951cffb29492))

## [1.0.0](https://github.com/gigaverse-app/ci-esta/compare/v0.4.0...v1.0.0) (2026-10-23)


### Features

* publish stable major action aliases ([29d10d4](https://github.com/gigaverse-app/ci-esta/commit/29d10d42f1e364ab4cac10441558129b08c87cac))

## [0.4.0](https://github.com/gigaverse-app/ci-esta/compare/v0.3.0...v0.4.0) (2026-10-23)


### Features

* add public action entry points and task-focused onboarding ([#51](https://github.com/gigaverse-app/ci-esta/issues/51)) ([ecfbdca](https://github.com/gigaverse-app/ci-esta/commit/ecfbdca0fd895276e2f7503629d659485bd3b070))

## [0.3.0](https://github.com/gigaverse-app/ci-esta/compare/v0.2.2...v0.3.0) (2026-10-23)


### Features

* **report:** lead with verified impact and Bun execution evidence ([#49](https://github.com/gigaverse-app/ci-esta/issues/49)) ([91d2975](https://github.com/gigaverse-app/ci-esta/commit/91d2975f8580811550fa757cf5ba3fe118a381b4))

## [0.2.2](https://github.com/gigaverse-app/ci-esta/compare/v0.2.1...v0.2.2) (2026-10-23)


### Bug fixes

* **report:** measure completed gates before downstream publication ([#47](https://github.com/gigaverse-app/ci-esta/issues/47)) ([7fd7f61](https://github.com/gigaverse-app/ci-esta/commit/7fd7f61aacaf0b14a446001f06f8a7f2c63d6a20))

## [0.2.1](https://github.com/gigaverse-app/ci-esta/compare/v0.2.0...v0.2.1) (2026-10-23)


### Bug fixes

* **setup:** preserve caller uv conformance versions ([#44](https://github.com/gigaverse-app/ci-esta/issues/44)) ([7e522bf](https://github.com/gigaverse-app/ci-esta/commit/7e522bfebcdba1dcb3c82857b7a3463b8c46136b))

## [0.2.0](https://github.com/gigaverse-app/ci-esta/compare/v0.1.2...v0.2.0) (2026-10-23)


### Features

* **ci:** expand reusable workflow critical paths ([#39](https://github.com/gigaverse-app/ci-esta/issues/39)) ([7c87180](https://github.com/gigaverse-app/ci-esta/commit/7c87180aae89ae351e825ed99ae42eb5217d79e3))


### Bug fixes

* **report:** preserve source identity and show unavailable usage honestly ([#40](https://github.com/gigaverse-app/ci-esta/issues/40)) ([d880533](https://github.com/gigaverse-app/ci-esta/commit/d8805330dd08f8dfe517503902bcfe752685ce2e))

## 0.1.2 (2026-10-23)

- Adopt pytest-selective 0.1.1 and preserve prior-failure canary plans when native local selection is enabled. Canary collection and execution explicitly disable re-selection, including when pytest plugin autoload is disabled.
- Keep pytest selection optional for core CI reporting; install the `selection` or `pytest` extra for Python test tooling.
- Measure rerun critical paths from the current attempt rather than counting the wait since the original run.

## 0.1.1 (2026-10-23)

- Match PostgreSQL client tools to the service image so cached test databases restore across runner image updates.

## 0.1.0 (2026-10-23)

First PyPI and GitHub release.

- GitHub Actions timing reports, dependency critical paths, and execution evidence.
- Conservative lane reuse, completion receipts, and strict aggregate gates.
- Test-pool execution, learned timings, resource diagnostics, and isolated Postgres helpers.
- Packaged action support resources and public command-line tools.
- Compatible pytest-selective dependency and versioned Actions references.
