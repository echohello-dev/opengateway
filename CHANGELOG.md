# Changelog

## [2027.1.1](https://github.com/echohello-dev/opengateway/compare/v0.1.0...v2027.1.1) (2027-01-01)


### Features

* db-backed virtual keys and redis rate limiting in the bridge ([#30](https://github.com/echohello-dev/opengateway/issues/30)) ([8136d5e](https://github.com/echohello-dev/opengateway/commit/8136d5ee7be450485e2558415ba70ac7386c1dc6))
* echo X-Request-Id on the FastAPI server ([#88](https://github.com/echohello-dev/opengateway/issues/88)) ([7debd52](https://github.com/echohello-dev/opengateway/commit/7debd529983e791e7f41f7d8c2143d3119dfcf08))
* emit a JSON line for each chat completion ([#98](https://github.com/echohello-dev/opengateway/issues/98)) ([1d1a556](https://github.com/echohello-dev/opengateway/commit/1d1a55696e62bd8dd6c5d0db85bf1a5612fc50ed))
* enforce per-key TPM on both servers ([#100](https://github.com/echohello-dev/opengateway/issues/100)) ([d1d39e0](https://github.com/echohello-dev/opengateway/commit/d1d39e0d89ef73305d6f1b339de59c6329c72d36))
* export chat token totals on the FastAPI scrape ([#90](https://github.com/echohello-dev/opengateway/issues/90)) ([22a3b91](https://github.com/echohello-dev/opengateway/commit/22a3b910c8cad9e9b6729cb7b586075a20db270c))
* export chat token totals on the Mojo scrape ([#92](https://github.com/echohello-dev/opengateway/issues/92)) ([8f67ba3](https://github.com/echohello-dev/opengateway/commit/8f67ba307c592ea0a3c5780eaeef4d3fa61bce01))
* expose Prometheus HTTP metrics on the FastAPI server ([#80](https://github.com/echohello-dev/opengateway/issues/80)) ([df76fa8](https://github.com/echohello-dev/opengateway/commit/df76fa8c3d1570344f945d8ccbaf7d8c261b1950))
* gateway roadmap, red-team hardening, Mojo parity and competitor-informed improvements ([#152](https://github.com/echohello-dev/opengateway/issues/152)) ([0a19ad9](https://github.com/echohello-dev/opengateway/commit/0a19ad9e7d825a0f618cbff47990c51a6f6d3f2c))
* guard h3 + honest ADR update on the reactor driver gap ([#38](https://github.com/echohello-dev/opengateway/issues/38)) ([5b96b70](https://github.com/echohello-dev/opengateway/commit/5b96b702e290a3b7bc1a07484ba5479222863e87))
* in-binary TLS proxy library (with honest re-scope) ([#32](https://github.com/echohello-dev/opengateway/issues/32)) ([9abe687](https://github.com/echohello-dev/opengateway/commit/9abe6872eb85755c08f3fa2b5e9fcc797dab1996))
* initial OpenGateway setup ([#5](https://github.com/echohello-dev/opengateway/issues/5)) ([6c50f05](https://github.com/echohello-dev/opengateway/commit/6c50f05399a6a625b5f1e8807d791ef6df455763))
* metrics and rate-limit middleware on the mojo server ([#27](https://github.com/echohello-dev/opengateway/issues/27)) ([4a7b141](https://github.com/echohello-dev/opengateway/commit/4a7b141783ee3db780240636bee699519d0a607d))
* Mojo (flare) API surface, release-please, CI, and positioning README ([#6](https://github.com/echohello-dev/opengateway/issues/6)) ([44cbb3a](https://github.com/echohello-dev/opengateway/commit/44cbb3aef877802681003fe1aed6fdb59b941cff))
* Mojo-on-flare default server with SSE streaming (ADR-003) ([#26](https://github.com/echohello-dev/opengateway/issues/26)) ([37dc66d](https://github.com/echohello-dev/opengateway/commit/37dc66d89d8f6c85ddefec3610b0f45ba9b9fb78))
* native TLS termination via flare's reactor-side serve_tls ([#36](https://github.com/echohello-dev/opengateway/issues/36)) ([5b79070](https://github.com/echohello-dev/opengateway/commit/5b79070a95e44b978b6fd3fd1f491b11ab1d253d))
* pass raw upstream SSE chunks through verbatim ([#28](https://github.com/echohello-dev/opengateway/issues/28)) ([b8fbfa3](https://github.com/echohello-dev/opengateway/commit/b8fbfa3c77a373168e5cd1706d4bbd02d81ccae4))
* **providers:** add verified hosted chat defaults for the catalogue ([#147](https://github.com/echohello-dev/opengateway/issues/147)) ([2ac2295](https://github.com/echohello-dev/opengateway/commit/2ac2295724799390016ea58a4efeb476ef8b4883))
* routing table, per-key cost cap, and single-hop provider fallback ([#4](https://github.com/echohello-dev/opengateway/issues/4)) ([#40](https://github.com/echohello-dev/opengateway/issues/40)) ([a98a3c0](https://github.com/echohello-dev/opengateway/commit/a98a3c07848b77b8730548c377ba7b788ea9752a))
* serve Claude chat completions through the Anthropic adapter ([#82](https://github.com/echohello-dev/opengateway/issues/82)) ([26c83c1](https://github.com/echohello-dev/opengateway/commit/26c83c13f43931dc3274aa114499e44f4d0688b8))
* support five local model servers and native Anthropic Messages ([#149](https://github.com/echohello-dev/opengateway/issues/149)) ([9250f8c](https://github.com/echohello-dev/opengateway/commit/9250f8cd102da69b5e920e849e169fa0498de5de))
* token-denominated spend recording + sliding-window rate limit ([#31](https://github.com/echohello-dev/opengateway/issues/31)) ([e7b9f93](https://github.com/echohello-dev/opengateway/commit/e7b9f93cb679cfce805e44e32525edc3853635a9))
* **workspace:** add Solar icons and shell foundations ([#75](https://github.com/echohello-dev/opengateway/issues/75)) ([00ceae4](https://github.com/echohello-dev/opengateway/commit/00ceae4a2c9042c15b026a1b4fed410ddb0666ee))
* **workspace:** implement the rail and inspector preview ([#76](https://github.com/echohello-dev/opengateway/issues/76)) ([fa223e5](https://github.com/echohello-dev/opengateway/commit/fa223e5ecb0fe4df5308aaa009abae0dad83842e))


### Bug Fixes

* accept anthropic-version 2026-10-21 so current Anthropic SDKs work ([#155](https://github.com/echohello-dev/opengateway/issues/155)) ([#156](https://github.com/echohello-dev/opengateway/issues/156)) ([a7d9532](https://github.com/echohello-dev/opengateway/commit/a7d953248faf4aeda274b6869ed8cf4314ae0e26))
* accept optional spacing in OpenAI SSE data ([#50](https://github.com/echohello-dev/opengateway/issues/50)) ([3b3fb4e](https://github.com/echohello-dev/opengateway/commit/3b3fb4eae60aed48fcca6303cddc4f0f5bfc40be))
* answer rejected streams with an error status and code upstream failures ([#148](https://github.com/echohello-dev/opengateway/issues/148)) ([b437cc2](https://github.com/echohello-dev/opengateway/commit/b437cc2431242d111264689cbf9a6b660e3dda99))
* appease ruff 0.16+ in _repro_tls.py ([86854c9](https://github.com/echohello-dev/opengateway/commit/86854c9cd495af9890bd3c7f26887181a1ffb9f9))
* authenticate before validating the chat body on the Mojo server ([#121](https://github.com/echohello-dev/opengateway/issues/121)) ([b65441f](https://github.com/echohello-dev/opengateway/commit/b65441fad5a7cb949754ffb31859b5991794f143))
* **ci:** add id-token: write for PyPI trusted publishing ([#14](https://github.com/echohello-dev/opengateway/issues/14)) ([767d424](https://github.com/echohello-dev/opengateway/commit/767d424edaef771126118a0c8974fbaa2938c379))
* **ci:** drop osx-64 pixi platform and apply ruff format ([#9](https://github.com/echohello-dev/opengateway/issues/9)) ([a7d404e](https://github.com/echohello-dev/opengateway/commit/a7d404e92503a828c4e16376a0f16c4264d45991))
* **ci:** handle Mojo versions without `mojo format --check` ([#10](https://github.com/echohello-dev/opengateway/issues/10)) ([8175eb1](https://github.com/echohello-dev/opengateway/commit/8175eb15208960eba7ad52cc2a476b5c37d0f859))
* **ci:** make entire mojo job non-blocking ([#13](https://github.com/echohello-dev/opengateway/issues/13)) ([713a240](https://github.com/echohello-dev/opengateway/commit/713a240f8cf74c3a2f6efdd76159114a3ab00627))
* **ci:** make mojo format check best-effort, not blocking ([#11](https://github.com/echohello-dev/opengateway/issues/11)) ([ef71bea](https://github.com/echohello-dev/opengateway/commit/ef71beae0edd46a21c10c272f281f8acd762cce5))
* **ci:** pin real action SHAs and add linux-64 pixi platform ([#7](https://github.com/echohello-dev/opengateway/issues/7)) ([0b68d7e](https://github.com/echohello-dev/opengateway/commit/0b68d7ecf3c5d02e3b64bcad1ab7e92615c34ad3))
* decode OpenAI streaming responses as UTF-8 ([#56](https://github.com/echohello-dev/opengateway/issues/56)) ([c1b957b](https://github.com/echohello-dev/opengateway/commit/c1b957b4e6457e5c5c1f5838572051d1f026e9e4))
* enforce per-key RPM on the FastAPI server ([#70](https://github.com/echohello-dev/opengateway/issues/70)) ([bbdd1fb](https://github.com/echohello-dev/opengateway/commit/bbdd1fb8c093c4f5a970933d3c9c5030063338fc))
* enforce the USD cost cap on the FastAPI server ([#68](https://github.com/echohello-dev/opengateway/issues/68)) ([57c98d5](https://github.com/echohello-dev/opengateway/commit/57c98d5fd092df14f3bac7e6024da5ec3d7d991b))
* fall back on connect timeouts and read/write errors ([#64](https://github.com/echohello-dev/opengateway/issues/64)) ([bdb5f36](https://github.com/echohello-dev/opengateway/commit/bdb5f368bfb7132667e398eae893df352e2b3cd6))
* honour DEFAULT_TIMEOUT when building provider clients ([#114](https://github.com/echohello-dev/opengateway/issues/114)) ([035b5a1](https://github.com/echohello-dev/opengateway/commit/035b5a129faaa845338cecfe960d82be2c53d0fd))
* honour LOG_LEVEL for Python loggers ([#96](https://github.com/echohello-dev/opengateway/issues/96)) ([05742bc](https://github.com/echohello-dev/opengateway/commit/05742bc98d73cc200ba2448a20a3c5fdc0562040))
* honour REQUIRE_AUTH when no bearer token is sent ([#94](https://github.com/echohello-dev/opengateway/issues/94)) ([6d1fe8b](https://github.com/echohello-dev/opengateway/commit/6d1fe8bcb436638f9afd9c8a51470aeb7f3c1000))
* look up virtual keys from the shared store on FastAPI ([#66](https://github.com/echohello-dev/opengateway/issues/66)) ([bc41ad0](https://github.com/echohello-dev/opengateway/commit/bc41ad04820bd51c08c2177ca4960cd2793781c3))
* make Postgres and Redis deployments work again ([#154](https://github.com/echohello-dev/opengateway/issues/154)) ([aeaa6a2](https://github.com/echohello-dev/opengateway/commit/aeaa6a2755adb3521e5985b1846f7bf2cb350d09))
* make the Docker image build and reachable from the host ([#125](https://github.com/echohello-dev/opengateway/issues/125)) ([e494bc6](https://github.com/echohello-dev/opengateway/commit/e494bc6f859d3b95e23f6d7e1f89394d1907e600))
* preserve multiline OpenAI streaming events ([#54](https://github.com/echohello-dev/opengateway/issues/54)) ([38a1b81](https://github.com/echohello-dev/opengateway/commit/38a1b81abf1f7310a4cb7f20065adfd0ff663cf6))
* preserve OpenAI tool_calls on non-streaming completions ([#58](https://github.com/echohello-dev/opengateway/issues/58)) ([eae5f1c](https://github.com/echohello-dev/opengateway/commit/eae5f1ca2c454444fe2f03373fa8818446f73f55))
* read provider config from Settings in FastAPI router ([#47](https://github.com/echohello-dev/opengateway/issues/47)) ([ad2223d](https://github.com/echohello-dev/opengateway/commit/ad2223df3b6c97c3378bc021ec256423aa185621))
* record virtual-key token usage on the FastAPI server ([#73](https://github.com/echohello-dev/opengateway/issues/73)) ([d037d0e](https://github.com/echohello-dev/opengateway/commit/d037d0e5d7db094a315bd1435ac303b93465104d))
* remove the unused DATABASE_POOL_SIZE setting ([#115](https://github.com/echohello-dev/opengateway/issues/115)) ([0859096](https://github.com/echohello-dev/opengateway/commit/08590960e012e60c13f1083c3f82f4ee692f6eb1))
* remove the unused MAX_RETRIES and RETRY_BACKOFF settings ([#116](https://github.com/echohello-dev/opengateway/issues/116)) ([cf5ed94](https://github.com/echohello-dev/opengateway/commit/cf5ed9403c0fe3b201aa33bf18c873c5f59a31db))
* return configuration_error when a provider adapter is missing ([#84](https://github.com/echohello-dev/opengateway/issues/84)) ([2f954f9](https://github.com/echohello-dev/opengateway/commit/2f954f9ef62bc872fd0212e61db2d7e3ed2d1f8d))
* return configuration_error when a provider API key is missing ([#86](https://github.com/echohello-dev/opengateway/issues/86)) ([a6a3614](https://github.com/echohello-dev/opengateway/commit/a6a3614c1b7086f27100d9f839eb9b26b31ba066))
* return the OpenAI error envelope from the FastAPI server ([#78](https://github.com/echohello-dev/opengateway/issues/78)) ([cde75f3](https://github.com/echohello-dev/opengateway/commit/cde75f3636c06509648183afa7bac357a8c25496))
* serve ROUTES_JSON models with no legacy prefix ([#60](https://github.com/echohello-dev/opengateway/issues/60)) ([53f802f](https://github.com/echohello-dev/opengateway/commit/53f802f2916e96f391eabb670c1e85f42c53cd89))
* stop Mojo chat requests crashing and return 400 for a malformed body ([#118](https://github.com/echohello-dev/opengateway/issues/118)) ([d346981](https://github.com/echohello-dev/opengateway/commit/d3469817840c094fb21d53b09edce08fa0092b77))
* stop provider fallback after streaming starts ([#52](https://github.com/echohello-dev/opengateway/issues/52)) ([22a26eb](https://github.com/echohello-dev/opengateway/commit/22a26ebbed20c5600f627fac47f14f940d294bc6))
* stop the Mojo server truncating streamed chat responses ([#123](https://github.com/echohello-dev/opengateway/issues/123)) ([04c3df5](https://github.com/echohello-dev/opengateway/commit/04c3df53865c7f3c824588c8b6165b903cb43780))
* use provider fallback and 502 error handling in FastAPI ([#62](https://github.com/echohello-dev/opengateway/issues/62)) ([6eb0d91](https://github.com/echohello-dev/opengateway/commit/6eb0d91fdabcf3d542088031cd6b02179db6fe0e))


### Documentation

* align gateway deployment instructions with the Docker runtime ([#106](https://github.com/echohello-dev/opengateway/issues/106)) ([e120942](https://github.com/echohello-dev/opengateway/commit/e12094211b26f781f42ab98475438dd12a8e63c6))
* align README client and provider claims with shipped adapters ([#104](https://github.com/echohello-dev/opengateway/issues/104)) ([4f00061](https://github.com/echohello-dev/opengateway/commit/4f00061997918af7869e8a6906f9cba4c20b32f0))
* clarify listener settings for Mojo and FastAPI ([#110](https://github.com/echohello-dev/opengateway/issues/110)) ([2653fa2](https://github.com/echohello-dev/opengateway/commit/2653fa212e362d260333f3d9599b8c14f1b67dce))
* clarify optional PostgreSQL and Redis defaults ([#108](https://github.com/echohello-dev/opengateway/issues/108)) ([5561385](https://github.com/echohello-dev/opengateway/commit/5561385d567acd3e92d92fde68d3d284729f6105))
* compact banner with Mojo flame logo ([#24](https://github.com/echohello-dev/opengateway/issues/24)) ([83b6382](https://github.com/echohello-dev/opengateway/commit/83b6382071501d5f904c30df7cb4e1c6cd8e6ea1))
* document in-binary TLS termination + self-signed cert gotcha ([0217ece](https://github.com/echohello-dev/opengateway/commit/0217ece7199abc487fa358d33f7cdb375d43deec))
* document routing table, cost cap, and provider fallback ([#45](https://github.com/echohello-dev/opengateway/issues/45)) ([6291df6](https://github.com/echohello-dev/opengateway/commit/6291df65937826a68dbee8fa123100b381e05610))
* gate-mark branding, Connect animation, and evergreen README ([#48](https://github.com/echohello-dev/opengateway/issues/48)) ([50ce522](https://github.com/echohello-dev/opengateway/commit/50ce52233e585f6ee925887002b59cc1e96e7718))
* link ADR-003 [#4](https://github.com/echohello-dev/opengateway/issues/4) to the upstream flare and Mojo-runtime issues ([#34](https://github.com/echohello-dev/opengateway/issues/34)) ([aa47158](https://github.com/echohello-dev/opengateway/commit/aa471583c45df94dfd8875dd1fbc4f0656effdf5))
* reimagine banner as editorial dashboard (4:1, smaller, stats + sparkline) ([#21](https://github.com/echohello-dev/opengateway/issues/21)) ([a319b24](https://github.com/echohello-dev/opengateway/commit/a319b249ae4f6d7a7887d0a532afb90f4c396447))
* reimagine banner as marketing hero (dashboard mockup + stats) ([#22](https://github.com/echohello-dev/opengateway/issues/22)) ([0ba16fc](https://github.com/echohello-dev/opengateway/commit/0ba16fcf31f91ffffeda48f8acc2b23149703374))
* replace ASCII banner with fal.ai-generated image ([#18](https://github.com/echohello-dev/opengateway/issues/18)) ([382580f](https://github.com/echohello-dev/opengateway/commit/382580fd8b12cb3c1ad79d6bed9745b6c48484b7))
* replace incorrect ASCII banner with figlet-generated art ([#16](https://github.com/echohello-dev/opengateway/issues/16)) ([9372252](https://github.com/echohello-dev/opengateway/commit/93722527192fa641c6e807febb6785810322a997))
* restyle banner to editorial wordmark (flatter, no icon) ([#20](https://github.com/echohello-dev/opengateway/issues/20)) ([2a23a9c](https://github.com/echohello-dev/opengateway/commit/2a23a9caee362ddc0d763a67dfce8d291ce9436f))
* restyle banner, add drop-in + integrations + repo structure ([#19](https://github.com/echohello-dev/opengateway/issues/19)) ([6634443](https://github.com/echohello-dev/opengateway/commit/6634443b75d3f16640dc2f56a2d38db704f28254))
* simplify banner to grid + archway logo + wordmark ([#23](https://github.com/echohello-dev/opengateway/issues/23)) ([2634bd7](https://github.com/echohello-dev/opengateway/commit/2634bd7f7e8c777cc36277ebac7ac0aee18d7abd))

## 0.1.0 (2026-08-09)


### Features

* db-backed virtual keys and redis rate limiting in the bridge ([#30](https://github.com/echohello-dev/opengateway/issues/30)) ([8136d5e](https://github.com/echohello-dev/opengateway/commit/8136d5ee7be450485e2558415ba70ac7386c1dc6))
* guard h3 + honest ADR update on the reactor driver gap ([#38](https://github.com/echohello-dev/opengateway/issues/38)) ([5b96b70](https://github.com/echohello-dev/opengateway/commit/5b96b702e290a3b7bc1a07484ba5479222863e87))
* in-binary TLS proxy library (with honest re-scope) ([#32](https://github.com/echohello-dev/opengateway/issues/32)) ([9abe687](https://github.com/echohello-dev/opengateway/commit/9abe6872eb85755c08f3fa2b5e9fcc797dab1996))
* initial OpenGateway setup ([#5](https://github.com/echohello-dev/opengateway/issues/5)) ([6c50f05](https://github.com/echohello-dev/opengateway/commit/6c50f05399a6a625b5f1e8807d791ef6df455763))
* metrics and rate-limit middleware on the mojo server ([#27](https://github.com/echohello-dev/opengateway/issues/27)) ([4a7b141](https://github.com/echohello-dev/opengateway/commit/4a7b141783ee3db780240636bee699519d0a607d))
* Mojo (flare) API surface, release-please, CI, and positioning README ([#6](https://github.com/echohello-dev/opengateway/issues/6)) ([44cbb3a](https://github.com/echohello-dev/opengateway/commit/44cbb3aef877802681003fe1aed6fdb59b941cff))
* Mojo-on-flare default server with SSE streaming (ADR-003) ([#26](https://github.com/echohello-dev/opengateway/issues/26)) ([37dc66d](https://github.com/echohello-dev/opengateway/commit/37dc66d89d8f6c85ddefec3610b0f45ba9b9fb78))
* native TLS termination via flare's reactor-side serve_tls ([#36](https://github.com/echohello-dev/opengateway/issues/36)) ([5b79070](https://github.com/echohello-dev/opengateway/commit/5b79070a95e44b978b6fd3fd1f491b11ab1d253d))
* pass raw upstream SSE chunks through verbatim ([#28](https://github.com/echohello-dev/opengateway/issues/28)) ([b8fbfa3](https://github.com/echohello-dev/opengateway/commit/b8fbfa3c77a373168e5cd1706d4bbd02d81ccae4))
* token-denominated spend recording + sliding-window rate limit ([#31](https://github.com/echohello-dev/opengateway/issues/31)) ([e7b9f93](https://github.com/echohello-dev/opengateway/commit/e7b9f93cb679cfce805e44e32525edc3853635a9))


### Bug Fixes

* appease ruff 0.16+ in _repro_tls.py ([86854c9](https://github.com/echohello-dev/opengateway/commit/86854c9cd495af9890bd3c7f26887181a1ffb9f9))
* **ci:** add id-token: write for PyPI trusted publishing ([#14](https://github.com/echohello-dev/opengateway/issues/14)) ([767d424](https://github.com/echohello-dev/opengateway/commit/767d424edaef771126118a0c8974fbaa2938c379))
* **ci:** drop osx-64 pixi platform and apply ruff format ([#9](https://github.com/echohello-dev/opengateway/issues/9)) ([a7d404e](https://github.com/echohello-dev/opengateway/commit/a7d404e92503a828c4e16376a0f16c4264d45991))
* **ci:** handle Mojo versions without `mojo format --check` ([#10](https://github.com/echohello-dev/opengateway/issues/10)) ([8175eb1](https://github.com/echohello-dev/opengateway/commit/8175eb15208960eba7ad52cc2a476b5c37d0f859))
* **ci:** make entire mojo job non-blocking ([#13](https://github.com/echohello-dev/opengateway/issues/13)) ([713a240](https://github.com/echohello-dev/opengateway/commit/713a240f8cf74c3a2f6efdd76159114a3ab00627))
* **ci:** make mojo format check best-effort, not blocking ([#11](https://github.com/echohello-dev/opengateway/issues/11)) ([ef71bea](https://github.com/echohello-dev/opengateway/commit/ef71beae0edd46a21c10c272f281f8acd762cce5))
* **ci:** pin real action SHAs and add linux-64 pixi platform ([#7](https://github.com/echohello-dev/opengateway/issues/7)) ([0b68d7e](https://github.com/echohello-dev/opengateway/commit/0b68d7ecf3c5d02e3b64bcad1ab7e92615c34ad3))


### Documentation

* compact banner with Mojo flame logo ([#24](https://github.com/echohello-dev/opengateway/issues/24)) ([83b6382](https://github.com/echohello-dev/opengateway/commit/83b6382071501d5f904c30df7cb4e1c6cd8e6ea1))
* document in-binary TLS termination + self-signed cert gotcha ([0217ece](https://github.com/echohello-dev/opengateway/commit/0217ece7199abc487fa358d33f7cdb375d43deec))
* link ADR-003 [#4](https://github.com/echohello-dev/opengateway/issues/4) to the upstream flare and Mojo-runtime issues ([#34](https://github.com/echohello-dev/opengateway/issues/34)) ([aa47158](https://github.com/echohello-dev/opengateway/commit/aa471583c45df94dfd8875dd1fbc4f0656effdf5))
* reimagine banner as editorial dashboard (4:1, smaller, stats + sparkline) ([#21](https://github.com/echohello-dev/opengateway/issues/21)) ([a319b24](https://github.com/echohello-dev/opengateway/commit/a319b249ae4f6d7a7887d0a532afb90f4c396447))
* reimagine banner as marketing hero (dashboard mockup + stats) ([#22](https://github.com/echohello-dev/opengateway/issues/22)) ([0ba16fc](https://github.com/echohello-dev/opengateway/commit/0ba16fcf31f91ffffeda48f8acc2b23149703374))
* replace ASCII banner with fal.ai-generated image ([#18](https://github.com/echohello-dev/opengateway/issues/18)) ([382580f](https://github.com/echohello-dev/opengateway/commit/382580fd8b12cb3c1ad79d6bed9745b6c48484b7))
* replace incorrect ASCII banner with figlet-generated art ([#16](https://github.com/echohello-dev/opengateway/issues/16)) ([9372252](https://github.com/echohello-dev/opengateway/commit/93722527192fa641c6e807febb6785810322a997))
* restyle banner to editorial wordmark (flatter, no icon) ([#20](https://github.com/echohello-dev/opengateway/issues/20)) ([2a23a9c](https://github.com/echohello-dev/opengateway/commit/2a23a9caee362ddc0d763a67dfce8d291ce9436f))
* restyle banner, add drop-in + integrations + repo structure ([#19](https://github.com/echohello-dev/opengateway/issues/19)) ([6634443](https://github.com/echohello-dev/opengateway/commit/6634443b75d3f16640dc2f56a2d38db704f28254))
* simplify banner to grid + archway logo + wordmark ([#23](https://github.com/echohello-dev/opengateway/issues/23)) ([2634bd7](https://github.com/echohello-dev/opengateway/commit/2634bd7f7e8c777cc36277ebac7ac0aee18d7abd))

## [0.1.1](https://github.com/echohello-dev/opengateway/compare/v0.1.0...v0.1.1) (2026-06-21)


### Bug Fixes

* **ci:** add id-token: write for PyPI trusted publishing ([#14](https://github.com/echohello-dev/opengateway/issues/14)) ([06493b2](https://github.com/echohello-dev/opengateway/commit/06493b227c8c18c7e6b1bb76ff1d2460454f6ffb))

## 0.1.0 (2026-06-21)


### Features

* initial OpenGateway setup ([#5](https://github.com/echohello-dev/opengateway/issues/5)) ([b97e0e8](https://github.com/echohello-dev/opengateway/commit/b97e0e8a040262409c9b3d8a613839992902b75f))
* Mojo (flare) API surface, release-please, CI, and positioning README ([#6](https://github.com/echohello-dev/opengateway/issues/6)) ([7e69537](https://github.com/echohello-dev/opengateway/commit/7e695375a9d811fa1f89f06ba7e77295c3a92da1))


### Bug Fixes

* **ci:** drop osx-64 pixi platform and apply ruff format ([#9](https://github.com/echohello-dev/opengateway/issues/9)) ([5faee88](https://github.com/echohello-dev/opengateway/commit/5faee88efb549b22c1c0a660490b8817d3cbd4e0))
* **ci:** handle Mojo versions without `mojo format --check` ([#10](https://github.com/echohello-dev/opengateway/issues/10)) ([2ab7050](https://github.com/echohello-dev/opengateway/commit/2ab70507c5f7b562add5cf61ad2d097184c9c29a))
* **ci:** make entire mojo job non-blocking ([#13](https://github.com/echohello-dev/opengateway/issues/13)) ([88c0474](https://github.com/echohello-dev/opengateway/commit/88c0474850d2433abdba5e07e855b8c8835ec715))
* **ci:** make mojo format check best-effort, not blocking ([#11](https://github.com/echohello-dev/opengateway/issues/11)) ([1f0c729](https://github.com/echohello-dev/opengateway/commit/1f0c7297137c36ae1dc39616f4d17d9e92577110))
* **ci:** pin real action SHAs and add linux-64 pixi platform ([#7](https://github.com/echohello-dev/opengateway/issues/7)) ([43a83c4](https://github.com/echohello-dev/opengateway/commit/43a83c46964f2909ed44d37432b85983516da559))
