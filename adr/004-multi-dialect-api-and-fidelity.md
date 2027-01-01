# ADR-004: Multi-dialect client API surface and fidelity policy

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway currently exposes a single OpenAI-compatible endpoint (`POST /v1/chat/completions`). Modern clients and coding agents use several API dialects:

- OpenAI Chat Completions (what we serve today)
- OpenAI Responses
- Anthropic Messages
- Google Gemini GenerateContent

They also disagree on authentication headers, streaming event shapes and error envelopes. Supporting one dialect only forces agents and SDKs to downgrade or proxy, and blocks native Anthropic/Gemini clients.

Cross-provider translation adds a second problem: a model reachable through another provider may not support every field a caller sends (reasoning budgets, tools, structured output, images, web search). Silently dropping or approximating fields makes applications believe a constraint was honoured when it was not.

## Decision

1. **Serve four client dialects over one shared model catalogue:**
   - `POST /v1/chat/completions` (OpenAI Chat Completions)
   - `POST /v1/responses` (OpenAI Responses)
   - `POST /v1/messages` and `POST /v1/messages/count_tokens` (Anthropic Messages)
   - `POST /v1/models/{model}:generateContent`,
     `:streamGenerateContent?alt=sse` and `:countTokens` (Gemini
     GenerateContent), plus the limited Files endpoints the Google SDK needs.
2. **Introduce a canonical internal request/response representation** in the
   Python bridge. Dialect adapters parse inbound requests into it, and
   serialise responses, streams and errors back into the caller's dialect.
   Provider adapters translate between the canonical shape and upstream APIs.
3. **Authenticate per dialect:** OpenAI paths read only `Authorization:
   Bearer`; Anthropic paths read `x-api-key` or `Authorization: Bearer`
   (both must match if both are sent); Gemini paths read only
   `x-goog-api-key`. Authentication happens before body parsing. Master and
   admin credentials cannot call model endpoints.
4. **Track route capabilities per model and dialect** (streaming, tools,
   structured output, reasoning controls, vision/files, web search, context
   limits).
5. **Negotiate fidelity explicitly.** Requests may select a policy header
   (`x-og-fidelity: strict | best_effort`, default `best_effort`). Under
   `strict`, an unsupported field returns `422 unsupported` naming the field.
   Under `best_effort`, the gateway may drop or approximate a field only when
   the selected route permits it, and returns a JSON degradation report in a
   response header (e.g. `x-og-degradation`) describing requested vs
   effective values.
6. **Surface structured-output enforcement failures** with a stable signal in
   the dialect's response/stream rather than returning them as ordinary
   success.
7. **Validate before dispatch.** Streaming requests validate synchronously so
   `4xx`/`5xx` responses are written before SSE headers start.
8. **Keep dialect-native streaming error frames** (Chat Completions data
   error + `[DONE]`, Responses error event, Anthropic `event: error`, Gemini
   error object).

## Consequences

### Positive

- Coding agents and official SDKs can connect natively without an adapter.
- Applications can choose strict guarantees for fields they parse and
  best-effort throughput where approximations are acceptable.
- Capability metadata becomes shared infrastructure for routing, discovery
  and provider selection.
- Degradation reports make translation bugs and model limitations visible.

### Negative / trade-offs

- A canonical IR is a large surface area: every new field or dialect needs
  adapter tests and compatibility fixtures.
- Strict mode will refuse some provider/model combinations that currently
  appear to work; documentation and migration notes are required.
- Response headers add small overhead and must never leak prompt content.

### Follow-ups

- Issues #128 (Responses), #129 (Anthropic Messages), #130 (Gemini), #131
  (fidelity negotiation).
- Extend the existing Mojo/FastAPI parity tests to cover every dialect.
- Document supported fields per dialect and the degradation-report schema.

## References

- ADR-005: Error-code taxonomy and retry contract
- ADR-006: Model identity, discovery and provider routing order
- `docs/roadmap.md` — Phase 0: Protocol foundations
