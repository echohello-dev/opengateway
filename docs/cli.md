# `og` CLI, scripts and agent onboarding

The `og` CLI (ADR-011 / issue #144) is the scriptable, JSON-first interface to
OpenGateway's control plane. It ships in the same Python package as the gateway
(`og = "opengateway.cli.main:cli"` in `pyproject.toml`) and calls documented
control-plane endpoints. It does not implement a dashboard, SDKs or SSO.

Every command emits a versioned JSON envelope on stdout so shell scripts and
coding agents can parse results without screen-scraping. Diagnostics, login
instructions and human hints go to stderr.

## Install and invoke

```bash
pip install -e .                 # or `uv pip install -e ".[dev]"`
og --help
og guide                         # agent onboarding workflow
og schema                        # full command/option/endpoint schema
og schema --command keys.create  # one command
```

The existing `opengateway` entry point still launches the FastAPI server. The
`og gateway run` (and `og start`) helper starts the same server and can load
an env file without printing any values:

```bash
og gateway run --env-file /secure/path/gateway.env
```

### Global options and environment

| Option | Environment | Default | Purpose |
|---|---|---|---|
| `--url URL` | `OG_URL` | profile URL or `http://127.0.0.1:8080` | Gateway base URL. HTTPS is required except loopback (`localhost`, `127.0.0.1`, `::1`). |
| `--profile NAME` | `OG_PROFILE` | `default` | Profile name in the user-only credentials file. |
| `--timeout SECONDS` | — | `30` | HTTP timeout. |
| `--compact` | — | off | Compact single-line JSON. |
| — | `OG_TOKEN` | unset | One-off bearer token; overrides the profile token for that invocation and is never persisted. |
| — | `OG_CONFIG_DIR` | `~/.config/opengateway` (or `$XDG_CONFIG_HOME/opengateway`) | Profile directory. |

URLs containing credentials, query strings or fragments are rejected. A
base URL path prefix (for example `https://gateway.example/og`) is preserved
when building request paths. The CLI never follows redirects, so a token is
not forwarded to another host. Profile storage tightens existing credential
files to `0600` and the config directory to `0700` on load.

## JSON envelope and exit codes

Every result (success or failure) is one JSON object on stdout:

```json
{
  "schemaVersion": 1,
  "command": "keys.list",
  "ok": true,
  "data": { "keys": [], "next_cursor": null },
  "pagination": { "nextCursor": null, "hasMore": false },
  "error": null
}
```

- `schemaVersion` is the envelope version (`1`).
- `command` is the stable dotted command name (for example `keys.create`).
- `data` is the endpoint response body (secret-masked) or local command data.
- `pagination` is `{nextCursor, hasMore}` for cursor-paginated list commands
  and `null` otherwise. Pass `pagination.nextCursor` to `--cursor` for the
  next page. Server `next_cursor` values are retained in `data` for 1:1
  endpoint fidelity.
- `error` is `null` on success. On failure, `ok` is `false`, `data` is `null`,
  and `error` carries `code`, `message`, `status`, `retryable` plus optional
  masked `details`. Review-gated `409 review_required` responses also carry
  `error.review` and `error.digest`.

Documented exit codes (also in `og schema`):

| Exit | Name | Meaning |
|---|---|---|
| `0` | ok | Success. |
| `1` | error | Unexpected local error. |
| `2` | usage | Invalid CLI arguments, invalid URL policy or local validation failure. |
| `3` | auth | Missing/invalid/expired credential (HTTP 401) or device-login failure. |
| `4` | forbidden | Permission denied / dashboard session required (HTTP 403). |
| `5` | not_found | Resource or route not found (HTTP 404). |
| `6` | conflict | Conflict / `review_required` / `setting_pinned` (HTTP 409). Inspect `error.review` and `error.digest`, then re-run with `--ack <digest>`. |
| `7` | invalid | Invalid request rejected by the gateway (HTTP 400/422). |
| `8` | gateway | Gateway/upstream server failure (HTTP 5xx). |
| `9` | network | Connection failure, timeout or TLS error. |

### Review-before-apply

Access-reducing changes return exit code `6` with the review payload and
digest. Re-run the same command with `--ack <digest>` (or pass `acknowledge`
in `--body`):

```bash
og workspaces pause ws_123
# exit 6; inspect error.review / error.digest
og workspaces pause ws_123 --ack <digest>
```

## Authentication: browser-approved device login

The CLI never reads `ROOT_KEY`, `MASTER_KEY` or provider keys. Device login is
a standard short-code browser approval flow implemented by the control plane:

1. `og auth login --url https://gateway.example.com --profile work` calls
   `POST /admin/v1/device/codes`.
2. The CLI prints a short code and verification URL on stderr.
3. The user opens the URL in a browser (the page is
   `GET /admin/v1/device/verify?user_code=...`) and approves using **their own**
   root key or dashboard session (`POST /admin/v1/device/approve`). The user
   enters that credential in the browser; it is never passed to the CLI.
4. The CLI polls `POST /admin/v1/device/token` until approved, stores the
   resulting personal admin token in the profile, and prints a masked success
   envelope. The token is returned once and never printed.

```bash
og auth login --url http://127.0.0.1:8080 --preset operator
# stderr: Open http://127.0.0.1:8080/admin/v1/device/verify?user_code=ABCD-EFGH ...
# stdout: {"schemaVersion":1,"command":"auth.login","ok":true,...}
```

- Requested role is bounded by the admin-key presets (`--preset`, default
  `operator`). The approving user may choose a preset on the approval page.
- Prefer HTTPS. Plain HTTP is allowed only for loopback hosts.
- Profiles are stored in `~/.config/opengateway/credentials.json` (or
  `$OG_CONFIG_DIR`), directory mode `0700`, file mode `0600`, written
  atomically. `og auth status` and `og auth logout` never print tokens.
- For one-off/CI runs, skip the profile and pass `OG_TOKEN=...` in the
  environment.
- `POST /admin/v1/device/approve` accepts the root key or an org owner/admin
  dashboard session (`sess_...`). Admin keys cannot approve device login.

Other auth commands: `og auth sessions list|create|revoke`, `og authz get`,
`og admin-keys list|get|create|rotate|revoke` (sensitive admin-key mutations
still require a dashboard session).

## Fail-closed secret masking

Masking runs on every envelope before output (`opengateway/cli/masking.py`):

- Sensitive field names (`secret`, `token`, `password`, `authorization`,
  `api_key`, `session_token`, `webhook_url`, `value`, camelCase variants
  such as `scimToken`, and any key containing `token`, `secret`, `password`,
  `webhook` or `credential` — excluding counters such as `total_tokens`) are
  replaced with `***` at any depth.
- Values that look like OpenGateway/provider credentials (`sk-...`,
  `sk-og-...`, `sk-admin-og-...`, `sess_...`, `scim_...`, `inv_...`,
  `Bearer ...`, JWTs, GitHub, Slack, AWS and Google key formats), private-key
  PEM blocks, URL query secret parameters and database DSN passwords are
  replaced with `***` even under unknown field names or in free text.
- Unknown non-JSON objects fail closed as `***`.
- `og api` always masks output and has no reveal option. Dedicated one-time
  secret commands (`keys create`, `keys rotate`, `admin-keys create`,
  `admin-keys rotate`, `invites create`, `scim-tokens create`) mask by
  default; pass `--show-secret` only when the returned inference key/secret
  must be stored. The flag reveals only the exact allowlisted one-time field
  (`data.key.secret`, `data.admin_key.secret`, `data.invite.token`,
  `data.scim_token.token`), never other secrets/tokens.

Provider credential commands never return secret values (`--value-env VAR`
reads a provider key from the environment so it need not appear in argv or
shell history).

## Agent onboarding with `og guide` and `og schema`

`og guide` returns a structured onboarding guide (`data.markdown`,
`data.steps`, `data.credentialChoices`). `og schema` returns the envelope
contract, exit codes, environment variables, masking rules and every command
with its options, HTTP method/path, pagination flag and notes.

Recommended agent workflow:

1. Run `og schema` / `og guide` to discover the contract.
2. The **user** owns the gateway env file containing `ROOT_KEY` and provider
   keys (or starts the gateway separately). An agent may invoke
   `og gateway run --env-file ...`; it never reads or prints the file.
3. Run `og auth login`; ask the user to open the printed URL and approve in
   their browser. The agent never asks for or receives the master key.
4. Run `og doctor` to verify URL policy, `/health` and authenticated access.
5. Create a workspace and an inference key:
   ```bash
   og workspaces create --slug app-prod --name "App Production" --purpose app
   og keys create <workspace_id> --name app-key --models openai/gpt-4o-mini
   # add --show-secret only when the app secret manager needs the key value
   ```
6. Add budgets/policies, configure provider credentials (prefer user-owned
   env/secret; otherwise `--value-env`), and inspect observability/audit/spend.
7. Use `og api` for any endpoint not covered by a typed command.

### Credential choices

| Credential | How to provide it | Where it lives | Who handles it |
|---|---|---|---|
| Personal admin token | `og auth login` browser device flow | `~/.config/opengateway/credentials.json` (0600) | User approves; CLI uses token without printing it |
| One-off env token | `OG_TOKEN=... og ...` | Process environment only | CI/operator; not persisted |
| Inference key (`sk-og-...`) | `og keys create ... --show-secret` or API/secret manager | Application secret store | Returned once; masked by CLI unless explicitly revealed |
| Master/root key | Browser approval page or gateway env file | Gateway secret store / env file | User only; CLI never reads it |
| Provider keys | Gateway env/secret store or provider credential store | Gateway environment or encrypted credential store | User; admin responses and CLI output are secret-free |

### Script example

```bash
#!/usr/bin/env bash
set -euo pipefail
export OG_URL="https://gateway.example.com"
export OG_TOKEN="$CI_OG_TOKEN"        # one-off token, not stored

og doctor >/dev/null
ws=$(og workspaces create --slug "ci-${CI_PIPELINE_ID}" --name "CI ${CI_PIPELINE_ID}" \
  --compact | jq -r '.data.workspace.id')
og keys create "$ws" --name "ci-key" --models openai/gpt-4o-mini --show-secret --compact \
  | jq -r '.data.key.secret' > /run/secrets/og-key
og budgets create --scope workspace --target "$ws" --limit-usd 25 --window month >/dev/null
```

Coding agents should call `og ... --compact` or parse JSON, branch on
`error.code` (and exit code), never echo `OG_TOKEN`, and never request
`ROOT_KEY`/provider keys in chat.

## Command reference

Commands map 1:1 to documented control-plane/model endpoints unless marked
local. Run `og schema` for exact option schemas.

| Command | HTTP endpoint | Notes |
|---|---|---|
| `og admin-keys create` | `POST /admin/v1/admin-keys` | Requires a dashboard session (sess_...). Secret masked unless --show-secret. |
| `og admin-keys get` | `GET /admin/v1/admin-keys/{admin_key_id}` |  |
| `og admin-keys list` | `GET /admin/v1/admin-keys` |  |
| `og admin-keys revoke` | `POST /admin/v1/admin-keys/{admin_key_id}/revoke` | Requires a dashboard session (sess_...). |
| `og admin-keys rotate` | `POST /admin/v1/admin-keys/{admin_key_id}/rotate` | Requires a dashboard session (sess_...). Secret masked unless --show-secret. |
| `og alert-channels create` | `POST /admin/v1/alert-channels` |  |
| `og alert-channels delete` | `DELETE /admin/v1/alert-channels/{channel_id}` |  |
| `og alert-channels get` | `GET /admin/v1/alert-channels/{channel_id}` |  |
| `og alert-channels list` | `GET /admin/v1/alert-channels` |  |
| `og alert-channels test` | `POST /admin/v1/alert-channels/{channel_id}/test` |  |
| `og alert-channels update` | `PATCH /admin/v1/alert-channels/{channel_id}` |  |
| `og alert-deliveries list` | `GET /admin/v1/alert-deliveries` |  |
| `og alert-deliveries process` | `POST /admin/v1/alert-deliveries/process` |  |
| `og alert-deliveries retry` | `POST /admin/v1/alert-deliveries/{delivery_id}/retry` |  |
| `og alerts evaluate` | `POST /admin/v1/alerts/evaluate` |  |
| `og alerts list` | `GET /admin/v1/alerts` |  |
| `og alerts read` | `POST /admin/v1/alerts/{alert_id}/read` |  |
| `og alerts read-all` | `POST /admin/v1/alerts/read-all` |  |
| `og alerts test-send` | `POST /admin/v1/alerts/test-send` |  |
| `og alerts unread-count` | `GET /admin/v1/alerts/unread-count` |  |
| `og api` | local |  |
| `og audit events` | `GET /admin/v1/audit-events` |  |
| `og audit log` | `GET /admin/v1/audit` |  |
| `og auth login` | local | The CLI never reads the master key. The user approves the printed code in a browser. |
| `og auth logout` | local |  |
| `og auth sessions create` | `POST /admin/v1/sessions` |  |
| `og auth sessions list` | `GET /admin/v1/sessions` |  |
| `og auth sessions revoke` | `DELETE /admin/v1/sessions/{session_id}` |  |
| `og auth status` | local |  |
| `og authz get` | `GET /admin/v1/authz` |  |
| `og budgets create` | `POST /admin/v1/budgets` |  |
| `og budgets delete` | `DELETE /admin/v1/budgets/{budget_id}` |  |
| `og budgets get` | `GET /admin/v1/budgets/{budget_id}` |  |
| `og budgets list` | `GET /admin/v1/budgets` |  |
| `og budgets update` | `PATCH /admin/v1/budgets/{budget_id}` |  |
| `og doctor` | local |  |
| `og gateway run` | local |  |
| `og guide` | local |  |
| `og invites accept` | `POST /admin/v1/invites/accept` | Unauthenticated endpoint. |
| `og invites create` | `POST /admin/v1/invites` |  |
| `og invites list` | `GET /admin/v1/invites` |  |
| `og invites revoke` | `DELETE /admin/v1/invites/{invite_id}` |  |
| `og keys create` | `POST /admin/v1/workspaces/{workspace_id}/keys` | Secret is masked unless --show-secret is passed. |
| `og keys disable` | `POST /admin/v1/keys/{key_id}/disable` |  |
| `og keys enable` | `POST /admin/v1/keys/{key_id}/enable` |  |
| `og keys get` | `GET /admin/v1/keys/{key_id}` |  |
| `og keys list` | `GET /admin/v1/keys` |  |
| `og keys revoke` | `POST /admin/v1/keys/{key_id}/revoke` |  |
| `og keys rotate` | `POST /admin/v1/keys/{key_id}/rotate` | Secret is masked unless --show-secret is passed. |
| `og keys update` | `PATCH /admin/v1/keys/{key_id}` |  |
| `og limits get` | `GET /v1/limits` | Inference/root key endpoint: use an inference key or root key via OG_TOKEN for one-off runs. |
| `og models get` | `GET /admin/v1/models/{model_id}` |  |
| `og models list` | `GET /admin/v1/models` |  |
| `og observability recording set` | `POST /observability/trace-recording` |  |
| `og observability sessions get` | `GET /observability/sessions/{session_id}` |  |
| `og observability status` | `GET /observability/status` |  |
| `og observability traces get` | `GET /observability/traces/{request_id}` |  |
| `og observability traces list` | `GET /observability/traces` |  |
| `og pricing get` | `GET /admin/v1/models/{model_id}` |  |
| `og pricing list` | `GET /admin/v1/models` |  |
| `og pricing reprice` | `POST /admin/v1/spend/reprice` |  |
| `og providers credentials create` | `POST /admin/v1/provider-credentials` | Responses are secret-free. Use --value-env to avoid putting keys in shell history. |
| `og providers credentials delete` | `DELETE /admin/v1/provider-credentials/{name}` |  |
| `og providers credentials get` | `GET /admin/v1/provider-credentials/{name}` |  |
| `og providers credentials list` | `GET /admin/v1/provider-credentials` |  |
| `og providers credentials update` | `PUT /admin/v1/provider-credentials/{name}` |  |
| `og providers key-pools list` | `GET /admin/v1/provider-key-pools` |  |
| `og providers list` | `GET /admin/v1/provider-credentials` |  |
| `og providers workload-identities list` | `GET /admin/v1/workload-identities` |  |
| `og roles assignments list` | `GET /admin/v1/role-assignments` |  |
| `og roles assignments revoke` | `DELETE /admin/v1/role-assignments/{assignment_id}` |  |
| `og routers create` | `POST /admin/v1/routers` | Pass the router document as --body JSON. |
| `og routers delete` | `DELETE /admin/v1/routers/{router_id}` |  |
| `og routers explain` | `GET /admin/v1/routers/{router_id}/explain` |  |
| `og routers explain request` | `POST /admin/v1/routers/{router_id}/explain` |  |
| `og routers get` | `GET /admin/v1/routers/{router_id}` |  |
| `og routers list` | `GET /admin/v1/routers` |  |
| `og routers update` | `PUT /admin/v1/routers/{router_id}` | Pass the router document as --body JSON. |
| `og schema` | local |  |
| `og spend report` | `GET /admin/v1/spend` |  |
| `og spend reprice` | `POST /admin/v1/spend/reprice` |  |
| `og start` | local |  |
| `og strategies create` | `POST /admin/v1/strategies` | Pass the strategy document as --body JSON. |
| `og strategies delete` | `DELETE /admin/v1/strategies/{strategy_id}` |  |
| `og strategies get` | `GET /admin/v1/strategies/{strategy_id}` |  |
| `og strategies list` | `GET /admin/v1/strategies` |  |
| `og strategies update` | `PUT /admin/v1/strategies/{strategy_id}` | Pass the strategy document as --body JSON. |
| `og usage report` | `GET /admin/v1/spend` |  |
| `og users create` | `POST /admin/v1/users` |  |
| `og users get` | `GET /admin/v1/users/{user_id}` |  |
| `og users list` | `GET /admin/v1/users` |  |
| `og users roles assign` | `POST /admin/v1/users/{user_id}/roles` |  |
| `og users roles list` | `GET /admin/v1/users/{user_id}/roles` |  |
| `og users update` | `PATCH /admin/v1/users/{user_id}` |  |
| `og version` | local |  |
| `og workspaces archive` | `POST /admin/v1/workspaces/{workspace_id}/archive` |  |
| `og workspaces create` | `POST /admin/v1/workspaces` |  |
| `og workspaces get` | `GET /admin/v1/workspaces/{workspace_id}` |  |
| `og workspaces list` | `GET /admin/v1/workspaces` |  |
| `og workspaces pause` | `POST /admin/v1/workspaces/{workspace_id}/pause` |  |
| `og workspaces policy apply` | `POST /admin/v1/workspaces/{workspace_id}/policy/apply` | Requires a signed-in dashboard session (sess_...), not just a root/admin key. |
| `og workspaces policy export` | `GET /admin/v1/workspaces/{workspace_id}/policy/export` |  |
| `og workspaces policy get` | `GET /admin/v1/workspaces/{workspace_id}/policy` |  |
| `og workspaces policy update` | `PUT /admin/v1/workspaces/{workspace_id}/policy` |  |
| `og workspaces restore` | `POST /admin/v1/workspaces/{workspace_id}/restore` |  |
| `og workspaces resume` | `POST /admin/v1/workspaces/{workspace_id}/resume` |  |
| `og workspaces update` | `PATCH /admin/v1/workspaces/{workspace_id}` |  |

## Device endpoint contract (server side)

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| `POST` | `/admin/v1/device/codes` | none | Start flow `{client_name?, preset?}`; returns `device_code`, `user_code`, `verification_uri`, `verification_uri_complete`, `expires_in`, `interval`, `preset`. |
| `GET` | `/admin/v1/device/verify?user_code=...` | none (browser page) | Minimal approval page; the user enters their own root key or `sess_...` credential. |
| `POST` | `/admin/v1/device/approve` | root key or dashboard owner/admin session | `{user_code, preset?, scopes?, name?}`; mints a personal admin key and marks the code approved. |
| `POST` | `/admin/v1/device/deny` | root key or dashboard session | Deny a pending code. |
| `POST` | `/admin/v1/device/token` | none | `{device_code}`; returns `status: pending|approved|consumed|expired|denied`. On first approved poll returns `token` once plus admin-key metadata; later polls return `consumed` without the token. |

Device codes expire after 10 minutes; the device secret is stored hashed and
the minted personal token is cleared from state when first collected.
Approval and admin-key creation are recorded in the control-plane audit log.
