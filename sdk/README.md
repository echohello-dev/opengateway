# OpenGateway client SDKs

First-party SDKs for TypeScript, Python and Rust. All three share the same
contract:

- **High-level `Router`**: one model ID across the four gateway dialects
  (OpenAI Chat Completions, OpenAI Responses, Anthropic Messages, Gemini
  GenerateContent). Switch between gateway mode (gateway API key only) and
  direct-provider mode (provider key only) by changing constructor options.
- **Lower-level `core` router**: user-defined ordered routes, provider
  clients (`OpenAIClient`, `AnthropicClient`, `GoogleClient`,
  `OpenAICompatibleClient`, `LocalClient`), hooks, observers and sinks.
- **Features**: unary calls, streaming, structured output with typed
  parsing, tool loop helper, conversations, client-side batch jobs, model
  listing (`list_models` / `get_model`), gateway limits (`/v1/limits`) and
  response headers (budget, degradation, trust, request id), typed errors
  exposing status/gateway code/provider details.
- **Retry policy**: configurable attempts per route with exponential
  backoff (250ms base, 8s cap, ±25% jitter), Retry-After honoured, an
  overall retry deadline (30s default) that stops waits beyond the caller's
  budget while preserving timing metadata, and streams limited to one
  attempt per route. `AllRoutesFailedError` carries per-attempt failures,
  including capability-skipped routes.
- **Capability declarations**: `streaming`, `tools`, `structured_output`,
  `reasoning`, `images`, `files` and `web_search` are checked before
  dispatch so unsupported routes are skipped without a network call.
- **Safe observability**: observers/sinks receive metadata events only
  (route, provider, model, dialect, attempt, status, code, retryability,
  duration, token usage, safe gateway metadata) and never prompt text.

See [`docs/sdks.md`](../docs/sdks.md) for the shared contract and examples,
or each language README:

| Package | Path | Install |
|---|---|---|
| `opengateway-sdk` (Python) | [`python/`](python/) | `pip install opengateway-sdk` |
| `@opengateway/sdk` (TypeScript) | [`typescript/`](typescript/) | `npm install @opengateway/sdk` |
| `opengateway-sdk` (Rust) | [`rust/`](rust/) | `cargo add opengateway-sdk` |

All packages are versioned in lockstep with the gateway (`0.1.0` today);
`scripts/check_sdk_versions.py` enforces alignment in CI and at publish
time.

## Testing locally

```bash
# Python
cd sdk/python && uv sync --extra dev && uv run pytest -q

# TypeScript (Node 18+)
cd sdk/typescript && npm ci && npm test

# Rust
cd sdk/rust && cargo test
```
