# Capability matrix

Last reviewed: 2027-01-02 (against the OSS tree in this repository).

This table distinguishes what is **implemented and tested** here from what is
planned, routed-but-unimplemented, or explicitly out of scope. If a feature is
listed as not implemented it is not available by another name or hidden behind
a flag.

## API surface and providers

| Capability | Status | Notes / limits |
|---|---|---|
| OpenAI Chat Completions (`POST /v1/chat/completions`) | Implemented | FastAPI and Mojo bridge paths |
| OpenAI Responses (`POST /v1/responses`) | Implemented | Stored state with `previous_response_id` and TTL |
| Anthropic Messages (`POST /v1/messages`, count_tokens) | Implemented | Native dialect translation |
| Gemini GenerateContent (`:generateContent`, `:streamGenerateContent`, `:countTokens`) | Implemented | Plus limited Gemini Files endpoints |
| Model discovery (`/v1/models`, `/v1/models/{id}`) | Implemented | Key/workspace scoped |
| OpenAI provider adapter | Implemented | OpenAI-compatible chat completions |
| Anthropic provider adapter | Implemented | Native Messages translation to `{base}/messages`; both servers also expose the `/v1/messages` dialect |
| AWS Bedrock | **Not implemented** | Routed prefix exists, adapter module is absent (`provider_adapter_missing`) |
| Hosted OpenAI-compatible providers | Implemented | `HOSTED_PROVIDERS` registry with verified defaults and custom `hosted_*` endpoints |
| Self-hosted local servers (LM Studio, vLLM, llama.cpp, LocalAI, SGLang) | Implemented | `LOCAL_SERVERS` with model mapping and optional bearer key |
| Azure OpenAI, Google Vertex | **Not implemented** | Planned only |
| Additional endpoint families (embeddings, images, audio, files, batches, rerank) | **Not implemented** | Only dialect/files routes above |

## Routing, reliability and cost

| Capability | Status | Notes / limits |
|---|---|---|
| Declarative routes, model catalogue, aliases and discovery | Implemented | `ROUTES_JSON`, `MODELS_JSON`, `PROVIDERS_JSON` |
| Declarative routing strategies and synthetic `og/` routers with explain API | Implemented | `STRATEGIES_JSON`, `ROUTERS_JSON`, `BENCHMARKS_JSON` |
| Fallbacks by structured failure class and attempt caps | Implemented | `MAX_NATIVE_ATTEMPTS` / `x-og-max-attempts` |
| Streaming fallback before first frame | Implemented | Mid-stream becomes an in-stream dialect error |
| Multi-scope USD budgets and UTC windows | Implemented | Key, person, model, workspace, organisation, group |
| RPM/TPM rate limits via Redis | Implemented | Per-key atomic weighted sliding windows; configurable fail-open/fail-closed |
| Concurrency caps | Implemented | Process-local key/scope counters |
| Budget alerts, inbox and Slack/SMTP delivery | Implemented | Webhook SSRF validation with explicit allowlist/private override |
| Response cache (exact/semantic) | **Not implemented** | No gateway response cache |
| Idempotency keys / replay protection | **Not implemented** | Responses state is not an idempotency mechanism |
| Provider/deployment health and circuit breaker | Implemented | Process-wide failure-rate/consecutive breaker with cooldown; no live latency-based model selection |

## Identity, governance and control plane

| Capability | Status | Notes / limits |
|---|---|---|
| Root key, admin keys with least-privilege presets, dashboard sessions | Implemented | Sessions have expiry/revocation |
| Workspaces, org/workspace roles, role expiry, review-before-apply | Implemented | Access-reducing changes require digest acknowledgement |
| Virtual keys with model/provider allowlists and expiry | Implemented | Inference keys never accepted on `/admin/v1` |
| OIDC SSO (PKCE, nonce, RSA JWT verification, group mapping, linking) | Implemented | Generic/Entra/Okta presets; dashboard only |
| SCIM 2.0 users/groups/tokens | Implemented | `/scim/v2` |
| Encrypted provider credentials, key pools, workload identity | Implemented | File KEK or AWS KMS |
| **SAML SSO** | **Not implemented** | OIDC is the only SSO protocol |
| Local password store / password login | **Not implemented** | Authentication is via IdP or sessions/keys |
| Source-IP ACLs | **Not implemented** | Use ingress/network policy for IP restrictions |
| Custom branding / per-tenant theming | **Not implemented** | Dashboard ships static assets |

## Guardrails and request/outbound safety

| Capability | Status | Notes / limits |
|---|---|---|
| Deterministic input/output guardrail pipeline | Implemented | Built-in plugins `deny_terms`, `regex_deny`, `redact_patterns`, `max_chars` |
| Guardrail modes `observe`, `deny`, `modify` | Implemented | `modify` only for plugins that support rewriting |
| Workspace/model scoping, sequential or parallel evaluation | Implemented | Parallel is used only when no matched rule uses `modify` |
| Fail-closed plugin errors | Implemented | Per-rule `fail_closed` defaults to `true` |
| Guardrail config via `GUARDRAILS_JSON` and `/admin/v1/guardrails` | Implemented | Admin-managed rules are process-local, not persisted across restarts |
| Streaming output guardrails | **Partial** | Inspected and rewritten per upstream chunk; matches spanning chunk boundaries are not detected; pre-first-frame input rules are complete |
| External/LLM-judge/partner guardrails, PII ML models, plugin code loading | **Not implemented** | Only the built-in deterministic plugin registry ships |
| Request body size, JSON depth, media-type allowlist | Implemented | Shared by FastAPI routes and Mojo bridge |
| Bounded gzip/deflate/brotli decompression, layer and ratio limits | Implemented | Unknown/multiple encodings fail closed; brotli decoder is a dependency |
| Central SSRF-safe URL/DNS validation for webhooks, OIDC, OTLP, provider base URLs | Implemented | Explicit `OUTBOUND_ALLOWED_HOSTS` / `OUTBOUND_ALLOW_PRIVATE_NETWORKS` overrides; alert-specific env vars remain supported |

## Observability and operations

| Capability | Status | Notes / limits |
|---|---|---|
| Privacy-first request traces (metadata by default, text opt-in) | Implemented | SQLite/Postgres; guardrail findings recorded |
| Control-plane/authentication audit log | Implemented | Configuration/auth/guardrail events; model request bodies are not written |
| Prometheus metrics | Implemented | Mojo flare series differ from FastAPI as documented |
| OTLP/HTTP export, named drains, write-only OTLP ingest | Implemented | Bounded non-blocking exporter; destinations validated by outbound policy |
| Usage/cost response headers | Implemented (non-streaming only) | `x-og-tokens-*`, `x-og-cost-usd`; streaming settles at end without headers |
| Helm chart, migrations, backup/restore, KMS KEK | Implemented | See `docs/operations/` |
| Mojo default binary serving the full management plane natively | **Partial** | Mojo delegates management/control-plane routes to the in-process FastAPI app; chat/dialect routes use the Python bridge |

## Known scope notes for README comparisons

- OpenGateway's SSO is **OIDC**, not SAML.
- OpenGateway's guardrails are **deterministic local rules**, not the hosted
  safety-model ecosystem some commercial gateways offer.
- OpenAI, native Anthropic Messages, hosted OpenAI-compatible providers and
  the five local server adapters are shipped; Bedrock is routed without an
  adapter.
- Audit logs cover control-plane/authentication/governance events, not raw
  model prompts or responses.
