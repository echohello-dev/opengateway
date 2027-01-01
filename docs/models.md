# Model identity, discovery and provider routing

This page is the contract from ADR-006 (issues #132 and #133). It covers
canonical model IDs, the model catalogue, provider ordering, request-level
provider controls, `GET /v1/models` discovery and availability states.

## Canonical model IDs

A canonical model ID is `<provider>/<model>`, for example
`openai/gpt-4o-mini` or `anthropic/claude-3-5-sonnet`.

- The gateway routes the provider segment to that provider and sends the
  upstream model (`<model>`) to the provider API.
- Responses echo the exact model ID the caller sent. Sending
  `openai/gpt-4o-mini` returns `"model": "openai/gpt-4o-mini"` in JSON
  responses and streaming chunks; sending legacy `gpt-4o-mini` returns
  `"model": "gpt-4o-mini"`.
- Legacy un-namespaced names keep working through the prefix table
  (`gpt-*` → OpenAI, `claude-*` → Anthropic, `bedrock/*` → Bedrock) and
  through `ROUTES_JSON` rules. A legacy `ROUTES_JSON` rule for `gpt-4o`
  becomes canonical `openai/gpt-4o` with `gpt-4o` kept as an alias.
- Per-key model allow-lists accept either the canonical ID or any legacy
  alias for the same model.

### Bootstrapping the catalogue

The catalogue is built locally from configuration; discovery and routing
never call a provider to enumerate models.

1. `MODELS_JSON` (alias `CATALOGUE_JSON`) defines logical models. When it
   is set it is the explicit catalogue.
2. `ROUTES_JSON` legacy rules are converted into canonical entries with
   the legacy name kept as an alias. Legacy primary/fallback order is
   preserved as an explicit route override.
3. When neither `MODELS_JSON` nor `ROUTES_JSON` is set, a small built-in
   catalogue of common OpenAI/Anthropic models powers discovery. Prefix
   routing still serves any other `gpt-*` / `claude-*` name.

### `MODELS_JSON` schema

```json
[
  {
    "id": "openai/gpt-4o-mini",
    "aliases": ["gpt-4o-mini"],
    "enabled": true,
    "listed": true,
    "trust": "reviewed",
    "routes": {
      "openai": {
        "providers": [
          {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "input_price_per_1k": 0.00015,
            "output_price_per_1k": 0.0006,
            "first_party": true
          },
          {
            "provider": "anthropic",
            "model": "claude-3-5-haiku",
            "input_price_per_1k": 0.0008,
            "output_price_per_1k": 0.004
          }
        ],
        "provider_order": null,
        "context_window": 128000,
        "max_output_tokens": 16384,
        "pricing": {"input_per_1k": 0.00015, "output_per_1k": 0.0006}
      }
    }
  }
]
```

Fields:

- `id`: canonical model ID. Each route defines providers for one client
  `dialect` (`openai` is the dialect shipped today; the per-dialect model
  is ready for #128–#130).
- `aliases`: additional caller IDs; duplicate IDs or aliases are rejected.
- `enabled`: when `false` the model rejects requests (`404 model_not_found`).
- `listed`: when `false` the model is omitted from `GET /v1/models` but
  still serves existing callers (availability state `not_listed`).
- `trust`: `reviewed` or `unreviewed`. Custom models and aliases default
  to `unreviewed`; unreviewed routes add `x-og-model-trust: unreviewed`
  to chat responses and `"trust": "unreviewed"` in discovery rows.
- `providers`: each entry has a provider ID, upstream model name, optional
  prices, first-party flag, enabled flag, retirement date
  (`retiring_at: YYYY-MM-DD`) and optional `requires_key`. The upstream
  model defaults to the model part of the canonical ID.
- `provider_order`: operator override for this route. It must list every
  provider for the route exactly once. Omit it or set it to `null` to use
  the default order.
- `pricing`, `context_window`, `max_output_tokens`: discovery metadata and
  cost-cap inputs. Prices are USD per 1,000 tokens.
- `alias_of`: expose an existing model under a chosen ID (for example
  `"id": "acme/fast", "alias_of": "openai/gpt-4o-mini"`). Alias entries
  copy the target routes unless they declare their own.

`PROVIDERS_JSON` overrides provider-level metadata. A provider can be
switched off (`provider_off`), given a custom module/key requirement, or
given a retirement date:

```json
[
  {
    "id": "openai",
    "module": "opengateway.providers.openai",
    "enabled": true,
    "requires_key": true,
    "api_key_env": "OPENAI_API_KEY",
    "retiring_at": "2027-01-15"
  }
]
```

## Provider ordering

For a route with no explicit order, providers sort by:

1. **Cheapest list price.** Effective price is
   `input_price_per_1k + output_price_per_1k`. Offers with a missing price
   sort after priced offers (deterministically by the remaining keys).
2. **First-party.** A provider is first-party when it is the model's
   canonical provider unless `first_party` is set explicitly.
3. **Provider ID.** Lexicographic tie-break.
4. **Retiring soon last.** Any provider whose `retiring_at` is within 14
   days of today sorts after every non-retiring provider.

`provider_order` on a route replaces the default order completely;
setting it to `null` resets to the default. In-process control-plane
helpers (for #138) are available as
`opengateway.catalogue.set_provider_order(model_id, dialect, order)` and
`reset_provider_order(model_id, dialect)`.

The resolved order is shown in discovery rows as `provider_order` plus
per-provider `providers[].order` and eligibility/availability metadata.

## Request provider headers

Callers can narrow or prefer providers per request:

- `x-og-provider`: comma-separated **allow-list**. Only listed providers
  may serve the request.
- `x-og-provider-order`: comma-separated **preference order**. Listed
  providers are tried first in that order; the rest keep their default
  order.

```bash
curl -s http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $ROOT_KEY" \
  -H "Content-Type: application/json" \
  -H "x-og-provider: openai,anthropic" \
  -H "x-og-provider-order: anthropic,openai" \
  -d '{"model":"openai/gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}'
```

Validation:

- Empty tokens, invalid provider IDs, duplicate tokens, or an unknown
  provider ID return `400 invalid_request`.
- If none of the allowed providers can serve the model, the gateway returns
  `422 provider_not_served`. The error message and
  `x-og-available-providers` header list the providers that can serve it.
- Header eligibility intersects with the route's providers, provider
  enabled state, and the calling key's model allow-list.

## Discovery

### `GET /v1/models`

Authenticate with `Authorization: Bearer <key>` (or `x-goog-api-key` for a
Gemini-shaped listing). It returns only models the calling key can call
(`availability == "available"`), once per serving dialect:

```json
{
  "object": "list",
  "data": [
    {
      "id": "openai/gpt-4o-mini",
      "object": "model",
      "owned_by": "openai",
      "dialect": "openai",
      "model_id": "openai/gpt-4o-mini",
      "enabled": true,
      "listed": true,
      "trust": "reviewed",
      "custom": false,
      "availability": "available",
      "aliases": ["gpt-4o-mini"],
      "context_window": 128000,
      "max_output_tokens": 16384,
      "pricing": {"input_per_1k": 0.00015, "output_per_1k": 0.0006, "currency": "USD"},
      "providers": [
        {
          "id": "openai",
          "provider": "openai",
          "module": "opengateway.providers.openai",
          "model": "gpt-4o-mini",
          "order": 1,
          "eligible": true,
          "availability": "available",
          "first_party": true,
          "retiring_at": null,
          "retiring_soon": false,
          "pricing": {"input_per_1k": 0.00015, "output_per_1k": 0.0006, "currency": "USD"}
        }
      ],
      "provider_order": ["openai"],
      "provider_order_override": null
    }
  ]
}
```

`?include_unavailable=true` includes rows with non-available states for
diagnostics. A Gemini-shaped response (`{"models": [{"name":
"models/openai/gpt-4o-mini", "providerOrder": [...], ...}]}`) is returned
when the request authenticates with `x-goog-api-key`.

### `GET /v1/models/{model}`

Accepts a canonical ID or legacy alias (`GET /v1/models/openai/gpt-4o-mini`
or `/v1/models/gpt-4o-mini`) and returns the single row with route,
provider order/eligibility, pricing and availability metadata. Unknown
models return `404 model_not_found`. Hidden/disabled/restricted models are
returned with their availability state so operators and callers can see
why a model is unavailable. Neither discovery endpoint calls a provider.

## Availability states

| State | Meaning |
|---|---|
| `available` | Enabled, listed, permitted for the key, at least one enabled provider with a configured key. |
| `restricted` | The key's model allow-list excludes this model. |
| `not_listed` | `listed: false`; hidden from `GET /v1/models` but still serves existing callers. |
| `provider_off` | The model or every provider for its route is disabled. |
| `needs_provider_key` | No enabled provider for the route has a usable credential (credential store, key pool, workload identity or environment variable). |
| `workspace_paused` | The workspace is paused (`WORKSPACE_PAUSED=true`; full workspaces land in #138). |

State precedence is `workspace_paused` → `restricted` → `not_listed` →
`provider_off` → `needs_provider_key` → `available`. Chat requests are
enforced accordingly: restricted keys get `403 permission_denied`, paused
workspaces get `403 permission_denied`, disabled models get
`404 model_not_found`, all providers off gets `503 provider_unavailable`,
and missing provider keys keep `503 provider_not_configured`.

## Custom models and aliases

Custom routes are config-driven today; the control-plane CRUD API is #138.

1. **Create disabled.** Add a `MODELS_JSON` entry with `"custom": true`,
   `"enabled": false`, a provider entry pointing at your custom adapter
   module (and `PROVIDERS_JSON` metadata if it needs a key), plus any
   `aliases` and per-key restrictions via the key's `models` allow-list.
2. **Test before enabling.** Run the provider-free validation helper:

   ```bash
   python -c 'from opengateway.catalogue import test_custom_model; \
     import json; print(json.dumps(test_custom_model("custom/my-model"), indent=2))'
   ```

   It checks that each provider adapter imports and exposes a
   `BaseProvider` subclass and that required keys are configured. It never
   calls the upstream provider. A missing adapter reports
   `provider adapter not installed: <module>`.
3. **Enable.** Set `"enabled": true`, restart/reload config, and optionally
   review it (`"trust": "reviewed"`). Until reviewed, discovery rows carry
   `"trust": "unreviewed"` and chat responses carry
   `x-og-model-trust: unreviewed`.
4. **Alias an existing model.** Add
   `{"id": "acme/fast", "alias_of": "openai/gpt-4o-mini"}`. Requests to
   `acme/fast` route through the target model's providers and echo
   `acme/fast` in the response.

## Routers and declarative strategies

Synthetic router model IDs, built-in `og/` routers, `ordered` / `cheapest`
/ `highest_quality` strategies, the `strategy-tree.v1` pipeline DSL,
benchmark data and ranking explanations build on this catalogue. See
[docs/routing.md](routing.md) for `ROUTERS_JSON`, `STRATEGIES_JSON`,
`BENCHMARKS_JSON`, explain endpoints and fallback failure classes.

## Out of scope

Native OpenAI Responses, Anthropic Messages and Gemini GenerateContent
routes (#128–#130), the full control-plane/dashboard (#138) and budget
governance (#135–#136) build on this catalogue but are separate issues.
