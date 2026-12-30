# Provider verification record

Evidence behind each row the [catalogue crosswalk](providers.md#public-catalogue-crosswalk) had marked for a specification check. Sources are the provider's own pages, read on 30 December 2026. They can change, so recheck before depending on a limitation.

## Evidence levels

- **Mock:** every row with a route ID passed the offline gateway tests in [`test_catalogue_providers.py`](../tests/test_catalogue_providers.py) and [`test_hosted_providers.py`](../tests/test_hosted_providers.py). These cover the shared Chat Completions contract, not each provider's optional parameters.
- **Endpoint probe:** an empty POST without credentials to each new default returned 400, 401 or 403. It shows the route exists, nothing more.
- **Live:** none. No credential for any of these providers was configured.
- **Docs only:** rows without a route ID. Nothing was run against them.

## Outcomes

| Outcome | Meaning |
|---|---|
| A route ID | Official docs show a shared HTTPS root, Bearer auth and Chat Completions. Registered as a default. |
| Custom root (`hosted_*`) | The root is per account or deployment. Configure a [`hosted_*` provider](providers.md). |
| Needs adapter | Needs another path, header, payload or a streaming-only client. Not registered. |
| Not chat completions | Speech, media, retrieval, decision or agent APIs. |
| Local runtime | Self-hosted. Separate work. |
| No public API | Retired, unreachable or offered only inside a product. |
| Unverified | No official contract could be confirmed. Not registered. |

The gateway forwards the request body and model ID unchanged, so the notes below describe what the provider accepts. It does not forward client headers.

## Rows

| Public name | Outcome | Auth | Request and response | Streaming | Limitations | Sources |
|---|---|---|---|---|---|---|
| Abliteration | `abliteration` | Authorization: Bearer <key> | max_tokens or max_completion_tokens (up to 1,048,576); reasoning on by default (reasoning_effort 'none' to disable); 'user' not forwarded; usage in response | SSE with stream:true; stream_options.include_usage | Model list depends on project region; video input unsupported | [1](https://docs.abliteration.ai/api/openai-compatibility) [2](https://docs.abliteration.ai/api/introduction) |
| AI21 | No public API | n/a | Former Jamba API: POST https://api.ai21.com/studio/v1/chat/completions, Bearer | n/a | AI21 retired the Jamba API on 9 August 2026. Its reference pages still show the old URL. | [1](https://docs.ai21.com/august-deprecation-notice) [2](https://docs.ai21.com/reference/jamba-1-6-api-ref) |
| Aleph Alpha | Custom root (`hosted_*`) | Authorization: Bearer <key> | PhariaInference /chat/completions on the deployment host; response_format json_schema only on vllm workers | not documented in pages read | Enterprise PhariaAI installation; host is per customer (docs use example.com or a URL sent to you). Personal keys in the Bienenelfe guide expire after 30 days | [1](https://docs.aleph-alpha.com/phariaai-admin-guide/latest/pharia-inference/structured-output.html) [2](https://docs.aleph-alpha.com/inference-api/latest/index.html) |
| Alibaba Cloud | `dashscope` | Authorization: Bearer <key> | Same API as DashScope OpenAI-compatible mode | SSE (see dashscope entry) | Singapore shared domain shown; API keys are region-bound. Docs recommend per-workspace hosts {WorkspaceId}.<region>.maas.aliyuncs.com; shared DashScope domain still usable but gets no new features after 2026-09-30 | [1](https://www.alibabacloud.com/help/en/model-studio/base-url) [2](https://www.alibabacloud.com/help/en/model-studio/regions) |
| Anyscale | Custom root (`hosted_*`) | Authorization: Bearer <service token> | OpenAI-compatible when the service runs Ray Serve LLM; routes depend on the deployed app | not documented in pages read | Per-service URL on *.s.anyscaleuserdata.com; the old shared Endpoints API (api.endpoints.anyscale.com) ended 2024-08-01 | [1](https://docs.anyscale.com/services/query) [2](https://docs.anyscale.com/llm/serving) |
| Apertis AI (Stima API) | `apertis` | Authorization: Bearer <key> | max_tokens; optional X-Timeout header (default 60s) | stream:true; [DONE] not stated in pages read | Aggregator operated by STIMA AI LLC | [1](https://docs.apertis.ai/api/) [2](https://docs.apertis.ai/api/text-generation/chat-completions/) |
| Boundless | `boundless` | Authorization: Bearer <key> | max_tokens includes reasoning; custom tools 400 on chat completions; 402 when out of credits | Streaming; stream_options.include_usage gives final usage chunk with empty choices | Prepaid credits; keys may expire; docs say base URL may change during onboarding | [1](https://inference.boundless.network/docs/sdk-openai) [2](https://inference.boundless.network/docs/api-compatibility) |
| ByteDance | `volcengine` | Authorization: Bearer <key> | max_tokens and max_completion_tokens; reasoning_content; some models return usage on the finish_reason chunk and ignore stream_options | SSE, ends with data: [DONE] | Volcano Engine Ark, China (Beijing) region; models must be activated; Coding Plan uses a different base URL. BytePlus (ap-southeast) is the separate international service | [1](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh) [2](https://ark.volcengine.com/region:cn-beijing/docs/chat-api) |
| Bytez | `bytez` | Authorization: Bearer via OpenAI SDK sample; raw curl samples send the key with no 'Bearer' | max_completion_tokens default 256; documented message roles system/user/assistant with string content; closed-source models may need a provider-key header | stream:true shown; [DONE] not documented | Official curl samples omit `Bearer`; the OpenAI SDK sample sends it. Message content is documented as a string. Some closed models need an extra provider-key header. | [1](https://docs.bytez.com/http-reference/examples/openai-compliant/chatCompletionsExample) [2](https://docs.bytez.com/http-reference/oaiCompliant/chatCompletions) |
| Callstack | Unverified | Authorization: Bearer (implied by OpenAI-compatible client config; env CALLSTACK_AUTH_TOKEN) | Model IDs apex, apex-20261001; the first-party CLI also uses callstack/Apex | not documented publicly (full docs are in the console) | The first-party CLI shows an API root, but no page read documents the chat path or auth header. Terms forbid reselling as a gateway or router. | [1](https://github.com/callstackincubator/apex/blob/HEAD/src/assistants.js) [2](https://apex.callstack.com/models) |
| Clarifai | No public API | was Bearer PAT | Former OpenAI-compatible root https://api.clarifai.com/v2/ext/openai/v1 | n/a | api.clarifai.com and docs.clarifai.com do not resolve (checked 2026-12-30 via 1.1.1.1 and 8.8.8.8). Team and inference IP moved to Nebius in May 2026. I found no first-party shutdown notice | [1](https://docs.clarifai.com/compute/inference/) [2](https://nebius.com/newsroom/nebius-welcomes-clarifai-s-core-team-and-licenses-inference-ip-to-strengthen-nebius-token-factory) |
| CLF AI Gateway | `clf` | Authorization: Bearer <key> | reasoning_content; reasoning counts against max_tokens; reasoning_effort defaults to low; JSON response_format with stream returns 400; mid-stream errors use finish_reason 'error' | SSE data: events ending in [DONE]; usage always on final chunk | Prepaid; small reseller running on Cloudflare Workers AI | [1](https://clfaigateway.dev/docs) [2](https://clfaigateway.dev/docs/streaming) |
| Codestral API [Mistral AI] | Unverified | Bearer with a separate Codestral key | No current official page shows /v1/chat/completions on this host; an archived docs page says it offers FIM and instruct routes. Unauthenticated POST returns 401, so the route answers | not documented for this host | No current official page shows the chat path on codestral.mistral.ai. codestral-latest retires on 31 December 2026. | [1](https://github.com/mistralai/mistral-vibe/blob/main/tests/app_server/test_platform_credentials.py) [2](https://mistral.ai/news/codestral/) |
