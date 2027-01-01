<div align="center">

<img src="docs/assets/banner.gif" alt="OpenGateway, the AI gateway that doesn't paywall the features" width="100%">

**Add OIDC SSO, audit logs, deterministic guardrails, budgets and routing to any AI app.**

OpenAI-compatible with native Responses, Anthropic Messages and Gemini GenerateContent dialects ([docs](docs/dialects.md)). MIT, forever. See the implemented/not-implemented [capability matrix](docs/capabilities.md) for exactly what ships today.

[Docs](docs/architecture.md) · [Dashboard](docs/dashboard.md) · [Quick Start](#quick-start) · [Workspace Preview](#workspace-preview) · [Drop-in Replacement](#drop-in-replacement) · [Providers](#providers) · [Configuration](docs/configuration.md) · [ADRs](adr/)

|         |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| CI/CD   | [![CI](https://github.com/echohello-dev/opengateway/actions/workflows/ci.yml/badge.svg)](https://github.com/echohello-dev/opengateway/actions) [![release-please](https://github.com/echohello-dev/opengateway/actions/workflows/release-please.yml/badge.svg)](https://github.com/echohello-dev/opengateway/actions) |
| Docs    | [![Website](https://img.shields.io/website?label=documentation&up_message=online&url=https%3A//docs.opengateway.dev)](https://docs.opengateway.dev) |
| Package | [![License: MIT](https://img.shields.io/github/license/echohello-dev/opengateway?color=blue)](LICENSE) |
| Meta    | [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://python.org) [![Mojo](https://img.shields.io/badge/mojo-🔥-f44a03)](https://www.modular.com/mojo) [![Stars](https://img.shields.io/github/stars/echohello-dev/opengateway)](https://github.com/echohello-dev/opengateway/stargazers) |

</div>

---

## Why this exists

Every AI gateway on the market takes the same bet: **lock the good stuff behind an enterprise license**.

| | Open source | SSO | Audit logs | Guardrails | Advanced routing | License |
|---|---|---|---|---|---|---|
| **LiteLLM** | MIT | ❌ | ❌ | basic | basic | Commercial for the rest |
| **Bifrost** | Apache 2.0 | ❌ | ❌ | ❌ | basic | Enterprise for the rest |
| **Portkey** | AGPL | ✅ | ✅ | ✅ | ✅ | Source-available |
| **OpenGateway** | MIT | ✅ OIDC (no SAML) | ✅ | ✅ deterministic | ✅ | MIT forever |

The SSO and guardrail columns refer to what OpenGateway implements in this
repository, not feature parity with the commercial products: dashboard SSO is
OIDC only (SAML is not implemented), and guardrails are deterministic
input/output rules rather than hosted safety models. The full scope is in
[docs/capabilities.md](docs/capabilities.md).

> "Bifrost is Go. OpenGateway is Python/Mojo, easier to customise."

And unlike every other Python AI gateway, OpenGateway ships a **second server on Mojo + [flare](https://github.com/ehsanmok/flare)**: one static binary for the edge.

---

## Quick Start

### Default: Mojo (flare), single static binary

```bash
$ curl -fsSL https://pixi.sh/install.sh | sh     # one-time
$ pixi install -e mojo
$ pixi run -e mojo mojo run opengateway/mojo/main.mojo
opengateway (mojo): listening on 127.0.0.1:8080 with 1 workers
```

The [Dockerfile](Dockerfile) packages the Mojo binary with Python 3.12 and the dependencies the bridge needs at runtime.

```bash
$ docker build --platform linux/amd64 -t opengateway:mojo .
$ docker run --rm --platform linux/amd64 -p 8080:8080 --env-file .env opengateway:mojo
```

The image is `linux/amd64` only. The server listens on `0.0.0.0:8080` inside the container, so set a real `ROOT_KEY` before publishing the port beyond your machine.

### Python (FastAPI, opt-in for local dev)

```bash
$ uv pip install -e ".[dev]"
$ cp .env.example .env && $EDITOR .env   # set ROOT_KEY and OPENAI_API_KEY
$ opengateway
INFO:     Uvicorn running on http://0.0.0.0:8080
```

Both servers implement the same `POST /v1/chat/completions` endpoint and share the same provider adapters. Production ships the Mojo binary; FastAPI stays in-tree as the Python-only dev path. See [docs/architecture.md](docs/architecture.md) for the full story.

### Hit it

```bash
$ curl -s http://localhost:8080/health
{"status":"ok"}

$ curl -s -X POST http://localhost:8080/v1/chat/completions \
    -H "Authorization: Bearer $ROOT_KEY" \
    -H "Content-Type: application/json" \
    -d '{
      "model": "gpt-4o-mini",
      "messages": [{"role": "user", "content": "Say hi in five languages"}]
    }' | jq '.choices[0].message.content'
"Hello, Hola, Bonjour, Hallo, こんにちは"
```

No API key? Run the bundled mock upstream and exercise the full path offline ([docs/configuration.md](docs/configuration.md)).

## Workspace preview

Explore gateway metrics, routing rules and provider health in a browser using bundled sample data.

![OpenGateway workspace tour from Overview through Routing, Providers, API keys and Settings](docs/assets/workspace/navigation.gif)

Run this command from the repository root with Python 3.

```bash
python3 -m http.server 4173 --bind 127.0.0.1 --directory workspace
```

Open [the local workspace](http://127.0.0.1:4173/#overview). The preview runs without a gateway process, API key or JavaScript build step. [Explore the workspace and watch a request fall back between providers](workspace/README.md).

---

## Drop-in Replacement

For Chat Completions, set your OpenAI client's base URL to the gateway's `/v1` endpoint and use a gateway key.

```diff
# Python (openai SDK)
- client = OpenAI(api_key="sk-...")
+ client = OpenAI(base_url="http://localhost:8080/v1", api_key="sk-og-...")

# TypeScript (openai SDK)
- const client = new OpenAI({ apiKey: "sk-..." })
+ const client = new OpenAI({ baseURL: "http://localhost:8080/v1", apiKey: "sk-og-..." })

# curl
- curl https://api.openai.com/v1/chat/completions ...
+ curl http://localhost:8080/v1/chat/completions ...
```

Use `POST /v1/chat/completions` for both OpenAI and Anthropic. By default, a `gpt-*` model selects OpenAI and a `claude-*` model selects Anthropic. The gateway does not expose the native Anthropic Messages or Google GenAI APIs.

---

## Client SDKs (TypeScript, Python, Rust)

First-party SDKs share one contract: a high-level `Router` with one model ID across Chat Completions, Responses, Messages and GenerateContent — switching from direct-provider keys to the gateway changes only constructor options — plus a lower-level ordered-route core router with streaming, structured output with typed parsing, tool loops, conversations, batch jobs, model listing, limits, typed errors and retry/backoff with capability checks. See [docs/sdks.md](docs/sdks.md).

```python
from opengateway_sdk import Router, Request

router = Router("openai/gpt-4o-mini", mode="gateway",
                base_url="http://localhost:8080", gateway_api_key="sk-og-...")
print(router.chat(Request.from_prompt("Say hi")).text)
```

| Language | Package | Docs |
|---|---|---|
| TypeScript | `@opengateway/sdk` | [sdk/typescript](sdk/typescript/README.md) |
| Python | `opengateway-sdk` | [sdk/python](sdk/python/README.md) |
| Rust | `opengateway-sdk` | [sdk/rust](sdk/rust/README.md) |

---


## Features

### Core Infrastructure

- **OpenAI-compatible endpoint.** Same request shape, same response shape, same error format.
- **Multi-dialect endpoints.** Native OpenAI Responses, Anthropic Messages and Gemini GenerateContent routes alongside Chat Completions.
- **Shipped provider adapters.** OpenAI, Anthropic (native Messages translation), hosted OpenAI-compatible providers via `HOSTED_PROVIDERS`, and self-hosted LM Studio/vLLM/llama.cpp/LocalAI/SGLang servers. AWS Bedrock is routed but has no adapter yet; Azure OpenAI and Google Vertex are planned, not shipped.
- **Configurable fallbacks and routing.** Declarative routes, strategies and synthetic router model IDs; fallback follows structured failure classes, attempt caps and bounded same-target retries, and streaming falls back only before the first frame.
- **Streaming (SSE).** Server-sent events out of the box, same wire format as OpenAI.

### Governance, Safety and Security

- **Virtual keys with model allow-lists.** Per-key model/provider permissions restrict which models each caller can hit.
- **Budgets and rate limits.** Multi-scope USD budgets (key, person, model, workspace, organisation, group), per-key RPM/TPM limits with Redis and concurrency caps, alerts and delivery channels.
- **Audit log and request traces.** Control-plane/authentication audit events plus privacy-first per-request metadata traces (text capture requires server opt-in and request opt-in).
- **OIDC SSO and SCIM.** Dashboard OIDC SSO with PKCE/nonce, Entra ID/Okta presets, group-to-role mapping and break-glass recovery; SCIM 2.0 users/groups/tokens. **SAML is not implemented.**
- **Guardrails.** Deterministic input/output rules/plugins (`deny_terms`, `regex_deny`, `redact_patterns`, `max_chars`) with `observe`/`deny`/`modify` modes, workspace/model scoping, fail-closed defaults, admin config and streaming chunk-level inspection. No external/LLM-judge guardrail providers or third-party plugin loading yet; see [docs/guardrails.md](docs/guardrails.md).
- **Request and outbound safeguards.** Request body size, JSON depth, media-type allowlist and bounded gzip/deflate/brotli decompression (zip-bomb ratio/layer limits); central SSRF-safe URL/DNS validation for alert webhooks, OIDC endpoints, OTLP exporters and provider/custom base URLs with explicit allowlist/private-network override for local tests.
- **RBAC and workspaces.** Organisation/workspace roles, admin-key presets, review-before-apply for access-reducing changes, encrypted provider credentials/key pools and workload identity. **IP ACLs and custom branding are not implemented.**

### Observability and Developer Experience

- **Native Prometheus metrics.** Request counts, latency histograms, error rates, token usage.
- **Structured request logging.** JSON logs with key, model, latency, tokens, and cost.
- **Response usage headers.** Non-streaming responses expose `x-og-tokens-prompt`, `x-og-tokens-completion`, `x-og-tokens-total` and route-priced `x-og-cost-usd`; streaming usage is settled at stream end and is not available as response headers.
- **Simple startup.** Single command, single binary for Mojo, embedded SQLite stores without a database; a strong `ROOT_KEY` is required and startup fails with an insecure default.
- **Standard formats everywhere.** OpenAPI for the spec, JSON for config, dotenv for env.

---

## Providers

| Provider | Status | Routing prefixes | Key env var |
|---|---|---|---|
| **OpenAI** | shipped | `gpt-*`, `openai/*` | `OPENAI_API_KEY` |
| **Anthropic** | shipped ([native Messages](docs/providers/anthropic.md)) | `claude-*`, `anthropic/*` | `ANTHROPIC_API_KEY` |
| **AWS Bedrock** | routed, adapter pending | `bedrock/*`, `amazon.*` | _(AWS credentials)_ |
| **Azure OpenAI** | planned | `azure/*` | `AZURE_OPENAI_API_KEY` |
| **Google Vertex** | planned | `vertex/*` | _(GCP credentials)_ |
| **LM Studio, vLLM, llama.cpp, LocalAI, SGLang** | shipped ([self-hosted](docs/local-models.md)) | `ROUTES_JSON` only | `LOCAL_SERVERS` (key optional) |
| **Hosted OpenAI-compatible** | shipped ([catalogue](docs/providers.md)) | `ROUTES_JSON` only | `HOSTED_PROVIDERS` |

[Adding a provider](docs/architecture.md#adding-a-provider) takes three steps: implement `BaseProvider`, add a routing rule, configure the key.

---

## Architecture

```mermaid
flowchart TD
    client["OpenAI-compatible client"] --> api["HTTP API surface<br/>flare on Mojo, default<br/>or FastAPI, Python, opt-in"]
    api --> bridge["PythonObject bridge<br/>only in the Mojo path"]
    bridge -->|"single sync function call<br/>returns envelope dict"| logic["Python business logic<br/>auth, validation, provider dispatch"]
    logic --> adapters["Provider adapters<br/>OpenAI-compatible, Anthropic Messages,<br/>hosted registry, local servers"]
    adapters --> upstream["Upstream LLM API<br/>OpenAI / Anthropic / hosted / local"]
```

**Mojo on flare** is the default in the image. Single static binary, no `pip install` in your container. It hosts health/metrics and chat/dialect routes with flare middleware, SSE, request-id propagation, structured logging, panic safety and graceful drain; management/control-plane routes are bridged in-process to the shared FastAPI application. The binary calls Python for authentication and provider requests. **FastAPI** stays in-tree as the Python-only dev path for local iteration on the bridge or when you need a debugger attached to the Python stack.

Both servers share the same provider adapters, auth, config, guardrails and request validation in the Python bridge. The Mojo to PythonObject boundary is a synchronous function call (`bridge.handle_chat_completions_mojo` / `handle_http_request_mojo` / `handle_dashboard_request_mojo`) that returns an envelope dict so the Mojo handler never catches Python exceptions. Known parity details and streaming/decompression boundaries are documented in [docs/capabilities.md](docs/capabilities.md) and [docs/architecture.md](docs/architecture.md).

Full layout in [docs/architecture.md](docs/architecture.md); the decision to make Mojo the default lives in [ADR-003](adr/003-mojo-default.md); the original dual-server rationale is in [ADR-002](adr/002-mojo-api-surface.md).

---

## Philosophy

A few principles we hold ourselves to. They're non-negotiable.

1. **Every implemented feature ships in the OSS build.** OIDC SSO, audit logs, deterministic guardrails, budgets and routing. Nothing here is paywalled; the [capability matrix](docs/capabilities.md) says what is and is not implemented.
2. **OpenAI-compatible is the API contract.** Not "compatible-ish". Not "subset". The same request shape, the same response shape, the same error format.
3. **Boring tech where it matters.** FastAPI, Postgres, Redis, Pydantic. We don't get bonus points for picking weird.
4. **New tech where it pays off.** Mojo for the binary-deploy path. Conventional commits for release automation. Standard formats everywhere else.
5. **Tests in CI, not in promises.** No `// TODO: test this later` in main.
6. **The README is a contract.** If it doesn't run as written, the docs are wrong, not the code.

---

## Documentation

| Doc | What it covers |
|---|---|
| [docs/capabilities.md](docs/capabilities.md) | Implemented vs not-implemented capability matrix, scoped SSO/guardrail claims and known limitations |
| [docs/guardrails.md](docs/guardrails.md) | Deterministic input/output guardrails: rules, plugins, modes, scoping, admin API, fail-closed behaviour, streaming limitation |
| [docs/dashboard.md](docs/dashboard.md) | Bundled web dashboard: sessions/bootstrap, quickstart, keys, routing, spend/budgets, alerts, traces, audit, HTTPS and accessibility |
| [docs/roadmap.md](docs/roadmap.md) | Delivery roadmap, ADR map and issue phases |
| [docs/architecture.md](docs/architecture.md) | Runtime layout, dual-server design, Mojo to Python boundary |
| [docs/configuration.md](docs/configuration.md) | Env vars, routing table, cost caps, fallbacks, TLS, mock upstream |
| [docs/budgets.md](docs/budgets.md) | Multi-scope budgets, UTC windows, limits endpoint, headers, overrun guidance |
| [docs/alerts.md](docs/alerts.md) | Budget threshold alerts, inbox visibility, SMTP/Slack channels, retries |
| [docs/cli.md](docs/cli.md) | `og` CLI: JSON envelopes, exit codes, device login, secret masking, agent onboarding and endpoint map |
| [docs/provider-credentials.md](docs/provider-credentials.md) | Encrypted provider credentials, KEK/KMS, key pools, workload identity, rotation |
| [docs/sso.md](docs/sso.md) | Dashboard OIDC SSO, Entra ID/Okta setup, group mapping, account linking, require-SSO, recovery |
| [docs/scim.md](docs/scim.md) | SCIM 2.0 tokens, Users/Groups provisioning, disable holds, conflict codes, group budgets |
| [docs/errors.md](docs/errors.md) | Stable error codes, retry headers, streaming errors, request ids |
| [docs/fidelity.md](docs/fidelity.md) | Fidelity policies, capability metadata, degradation report, structured-output failures |
| [docs/release-process.md](docs/release-process.md) | release-please flow, conventional commits, PyPI trusted publisher |
| [docs/operations/](docs/operations/README.md) | Production Helm chart, secret custody/KEK, migrations, backup/restore, HTTPS/proxy, hardening, outbound hosts |
| [docs/mojo-python-ai-gateway.md](docs/mojo-python-ai-gateway.md) | Original design sketch (historical rationale) |
| [docs/assets/logo-explore](docs/assets/logo-explore/) | Brand assets: mark and lockup SVGs, banner source, logo animation |
| [adr/001-api-key-format.md](adr/001-api-key-format.md) | The `sk-og-{token}` key format |
| [adr/002-mojo-api-surface.md](adr/002-mojo-api-surface.md) | Why Mojo for the API surface |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, commit conventions, PR process |

---

## Contributing

We accept contributions under [DCO](./CONTRIBUTING.md). Commits follow [Conventional Commits](https://www.conventionalcommits.org/). `release-please` uses your commit messages to drive the version bump and the changelog, so prefix your commits with `feat:`, `fix:`, `docs:`, etc.

```bash
make test           # pytest
make lint           # ruff + mypy
make mojo-test      # Mojo router tests (requires pixi)
```

---

## Project Status

OpenGateway is alpha (0.x). The core proxy works end-to-end with OpenAI, native Anthropic Messages translation, hosted OpenAI-compatible providers and self-hosted local model servers (LM Studio, vLLM, llama.cpp, LocalAI, SGLang). The Bedrock adapter is routed but not yet implemented; Azure OpenAI, Google Vertex, SAML, IP ACLs, custom branding, response caching and imported third-party guardrail plugins are not implemented. Guardrails are deterministic local rules with chunk-level streaming inspection. Expect breaking changes before 1.0. Watch [releases](https://github.com/echohello-dev/opengateway/releases) for tagged versions, and check the [open issues](https://github.com/echohello-dev/opengateway/issues) for the current picture.

---

## Star History

<a href="https://star-history.com/#echohello-dev/opengateway&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=echohello-dev/opengateway&type=Date&theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=echohello-dev/opengateway&type=Date" />
    <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=echohello-dev/opengateway&type=Date" />
  </picture>
</a>

---

## License

[MIT](./LICENSE). The whole thing, forever. No telemetry, no callbacks, no surprise license change in 1.0.

<div align="center">

Made with 🐍 Python and 🔥 Mojo. Hosted on coffee.

</div>
