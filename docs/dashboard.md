# Web dashboard

OpenGateway serves a self-contained web dashboard from the gateway process at
`/dashboard` (issue #143, ADR-009, ADR-010). It uses only bundled HTML, CSS and
JavaScript: no CDN, external font, build step or separate runtime service is
required. Asset URLs carry the gateway package version (`?v=0.1.0`) and are
served immutable; `index.html` is served `no-cache` with a strict
`Content-Security-Policy`.

The same routes are available on both servers:

- **FastAPI** serves `/dashboard`, `/dashboard/assets/...`,
  `/dashboard/api/...`, `/admin/v1/...` and `/observability/...` directly.
- **Mojo** routes `/dashboard*`, `/admin/v1*` and `/observability*` through the
  Python bridge (`handle_dashboard_request`), so the static dashboard and its
  management API share one implementation in the default deployment.

## Sign-in, bootstrap and accounts

The dashboard never stores the master key in browser storage. The sign-in
screen offers three paths:

1. **Bootstrap with master key.** Enter the gateway `ROOT_KEY`, owner email and
   display name. The browser exchanges it for a `sess_...` dashboard session
   with `POST /admin/v1/sessions` (role `owner`, 12-hour TTL by default) and
   discards the master key.
2. **Sign in with session.** Paste an existing `sess_...` token; the dashboard
   validates it with `GET /admin/v1/me`.
3. **Accept invite / create account.** Paste a single-use invite token created
   on the Workspaces & members page. `POST /dashboard/api/invites/accept`
   creates (or reuses) the user, applies the invited roles, and returns a new
   dashboard session token. Revoked, expired and unknown tokens are rejected.

Session tokens are kept in `sessionStorage` for the current tab only and sent
with `X-OG-Session`. Signing out clears the tab and revokes the session when the
account has `sessions:write`. Sessions and role assignments are checked on
every request, so expiry and revocation take effect immediately.

Sensitive actions require a dashboard session with the appropriate role
(server-enforced): granting organisation `owner`/`admin`, granting
`workspace_admin`, creating/rotating/revoking admin keys, applying policy files
and similar operations. Admin keys and the master key receive
`403 session_required`; the UI shows a banner when a non-session credential is
in use.

## Pages and flows

- **Quickstart** — connect a provider credential (`PUT
  /admin/v1/provider-credentials/{name}`), create a workspace if needed, create
  an API key, copy the `curl` request or send the first chat request directly
  from the browser (`X-OG-Project: dashboard-quickstart`), then inspect the
  resulting trace and cost. Key secrets are displayed once in a dialog and are
  held only in tab memory for the test request.
- **Providers** — provider credential status (store/environment/unset; values
  are never listed), save/delete stored credentials, and read-only key-pool and
  workload-identity summaries.
- **Models & routing** — model catalogue with dialect, availability, enabled/
  listed state, provider order, pricing and router strategy; per-workspace
  access policy editor (model/provider allowlists, token/cost budgets, rate
  limits, max key lifetime); router and strategy explanations including
  provider-order/allow overrides (`POST /admin/v1/routers/{id}/explain`).
  Global routing mutations require `providers:write` (owner/admin/operator or
  admin preset), while read-only roles can inspect and explain.
- **API keys** — list/filter metadata and fingerprints, create workspace or
  personal keys, rotate, enable/disable, revoke and edit models/expiry/limits.
  Create and rotate responses are the only places a full `sk-og-...` secret
  appears. Access-reducing edits return `409 review_required`.
- **Workspaces & members** — create/rename/pause/resume/archive/restore
  workspaces; create users, invite members with org/workspace roles and expiry,
  assign/revoke role assignments, and view the role/preset reference.
- **Spend & budgets** — settled spend totals/ledger with pricing state,
  multi-scope budget create/edit/delete and unpriced-spend repricing.
- **Alerts & delivery** — budget alert inbox with read state, SMTP/Slack
  delivery channels (destinations are redacted after creation; only
  `has_secrets` is shown), test sends and retryable delivery log.
- **Traces** — observability status and runtime recording toggle (when not
  pinned by `TRACE_ENABLED`), metadata trace search by project/model/outcome/
  status/session, request-id lookup, and request detail with attempts, tokens,
  cost, masked key and captured text when enabled.
- **Audit log** — control-plane mutations from `/admin/v1/audit-events` plus
  runtime auth/configuration events from `/admin/v1/audit`.
- **Admin keys** — least-privilege admin key metadata, create/rotate/revoke
  with session requirement and one-time secret display.

## Workspace selector and role-aware enforcement

`GET /admin/v1/me` returns the authenticated principal, active organisation and
workspace roles, effective scopes and accessible workspaces. The header
workspace selector narrows lists and actions; it is a convenience only. The
gateway enforces the same boundary server-side:

- Organisation `owner`/`admin` sessions act org-wide. Other sessions reach only
  workspaces where they hold an active workspace role; admin keys with a
  `workspace_id` are clamped to it.
- Workspace and key lists, user/role/invite listings, budget/spend reports,
  alert/delivery data, model availability checks and trace list/detail/session
  reads filter to accessible workspaces. Requesting another workspace returns
  `403 permission_denied`.
- Navigation and action buttons are hidden or disabled from the principal's
  scopes, but every mutation and read is re-checked by the existing
  control-plane route dependencies (`keys:write`, `policies:write`,
  `providers:write`, `roles:write`, `credentials:write`, `admin_keys:write`,
  `session_required`, etc.).

## Review-before-apply and one-time secrets

Any access-reducing change (narrowing model/provider allowlists or key model
sets, lowering budgets/limits, shortening expiry/lifetime, pausing/archiving a
workspace, applying a narrower policy file) returns `409 review_required` with
the review payload (`changes`, `keys_losing_models`, `keys_suspended`,
`limits_lowered`, `budgets_lowered`, `non_compliant_keys`, remediation options)
and digest. The dashboard shows the payload and digest in an accessible modal
dialog; confirming re-sends the same request with `acknowledge: <digest>`.
Stale digests are refused and re-presented with a fresh digest.

Secrets (API key secrets, rotated secrets, admin key secrets, invite tokens,
provider credential values) are sent only in creation/rotation responses and
displayed once. Lists, details, traces, audit events and alert channel records
omit secret values.

## HTTPS and hosting

Serve the dashboard over HTTPS; session tokens are bearer credentials in
browser storage and must not cross plaintext networks. See
[operations/https-reverse-proxy.md](operations/https-reverse-proxy.md) for TLS
and ingress guidance. In short:

- Terminate TLS at the ingress/load balancer and forward to the gateway over
  the cluster network (chart default), or use the Mojo in-binary
  `TLS_CERT_FILE`/`TLS_KEY_FILE` path for single-binary deployments. Do not
  expose plaintext HTTP on untrusted networks.
- Keep the dashboard and management API on the same origin as the gateway
  (`https://<gateway-host>/dashboard`). The CSP allows only same-origin
  scripts, styles, images and connections.
- Restrict `/dashboard`, `/admin/v1` and `/observability` to trusted operator
  networks at the ingress/NetworkPolicy layer if the gateway has public model
  traffic. `/observability/status` is public like `/health`; trace and
  management reads require credentials.
- Do not cache `/dashboard` (no-cache) or management API responses at shared
  caches. Immutable asset cache headers are safe because the version query
  changes with gateway releases.
- Behind a proxy, preserve `X-OG-Session`, `Authorization` and `X-Request-Id`
  headers and keep the default body/timeout settings; the dashboard itself
  uses only small JSON requests.

## Accessibility and keyboard operation

Primary flows use native form controls with labels, semantic landmarks
(header/nav/main), a skip link, visible `:focus-visible` outlines, native
modal dialogs for review/secrets (Escape closes; focus moves into the dialog),
`aria-live` status/toast regions, text badges alongside colour, and wrapping
responsive layout for narrow screens. No custom drag/drop or hover-only
actions are required. Re-rendering a page after an action keeps keyboard focus
on the control that started it, and opening an edit panel moves focus into it.

`npm run test:dashboard` checks this in headless Chromium. It completes
bootstrap, provider credential, workspace, API key, first request, trace and
spend with the keyboard alone, and runs an axe scan over every page. It needs
`uv`, starts its own gateway and mock upstream on ports 4175 and 9175 with
temporary SQLite state, and contacts no provider. Screen reader output and
browsers other than Chromium are not covered.

## Privacy notes

- Traces record metadata by default; prompt/response/tool text appears in the
  dashboard only when `TRACE_CAPTURE_TEXT=true` and the request opted in with
  `x-og-trace-text: true`. Treat captured text as sensitive.
- The browser test request in Quickstart sends `X-OG-Project:
  dashboard-quickstart` so it is easy to find in trace search.
- The dashboard API uses header sessions rather than cookies, which avoids
  cross-site request forgery for management actions; keep the dashboard
  origin free of untrusted script injection and use HTTPS.
