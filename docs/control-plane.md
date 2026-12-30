# Control plane: workspaces, roles, keys and review workflow

This page documents the versioned control-plane HTTP API (ADR-009, issues
#138 and #139). It lives under `/admin/v1/...`, separate from model
invocation routes (`/v1/...`). Management routes never accept inference
keys (`sk-og-...`). The provider credential, key-pool and workload-identity
admin endpoints documented in [provider-credentials.md](provider-credentials.md)
use the same auth model and scopes.

## Authentication and boundaries

Every management request carries `Authorization: Bearer <credential>` (or
`X-OG-Session: <session token>` for a dashboard session).

| Credential | How it authenticates | Notes |
|---|---|---|
| Root key (`ROOT_KEY`) | Compared locally as `sk-root-...` | Bootstrap credential with all scopes. Not a dashboard session: sensitive grants and policy-file apply return `403 session_required`. Can create the first dashboard session with `POST /admin/v1/sessions`. |
| Admin key (`sk-admin-og-...`) | Hashed lookup in the control-plane store | Has a least-privilege preset, optional narrowed `scopes`, optional expiry and optional `workspace_id` scope. Secret shown once at creation/rotation. |
| Dashboard session (`sess_...`) | Hashed lookup in the control-plane store | Created via `POST /admin/v1/sessions`. Permissions are recomputed from active, non-expired org/workspace role assignments at request time. Required for sensitive operations. |
| Legacy admin virtual key | Existing `virtual_keys` row with `is_admin=true` | Kept for compatibility; treated like a full admin key, not a dashboard session. |
| Inference key (`sk-og-...`) | Existing key auth on `/v1/...` | Always rejected on `/admin/v1/...` with `403 permission_denied`. |
| Admin key on inference routes | Not a virtual key | Rejected with `401 invalid_api_key`. |

Missing/unknown/revoked management credentials return `401 invalid_api_key`;
disabled/expired keys return `403 key_disabled` / `403 key_expired`.

### Dashboard sessions

The browser dashboard is served at `/dashboard` (issue #143); see
[dashboard.md](dashboard.md) for its flows, workspace selector and HTTPS
guidance. `GET /admin/v1/me` returns the authenticated principal, active
roles/scopes and accessible workspaces for the dashboard shell.

`POST /dashboard/api/invites/accept` accepts an invite token and returns a new
dashboard session token for the invited account (single-use invite tokens);
the account is signed in without needing the master key.

```bash
# Bootstrap an owner session (root key or an existing dashboard session):
curl -X POST http://localhost:8080/admin/v1/sessions \
  -H "Authorization: Bearer $ROOT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"email":"owner@example.com","ttl_hours":12}'
```

The response contains `session_token` once, plus the session metadata and
user. Pass it as `Authorization: Bearer sess_...`. Sessions expire (default
12h), can be listed (`GET /admin/v1/sessions`) and revoked
(`DELETE /admin/v1/sessions/{id}`). Admin keys cannot mint sessions
(`session_required`). When SSO is not configured, the root key is the local
bootstrap path for the first session. With `require_sso` enabled, local
session creation returns `403 sso_required`; sign in through OIDC SSO
([sso.md](sso.md)) or use the audited root-key break-glass endpoint
`POST /admin/v1/sso/recovery`.

### Admin-key presets (least privilege)

Presets are fixed scope sets; a request may pass `scopes` to narrow a preset
further (never widen it). `GET /admin/v1/authz` returns the live matrix.

| Preset | Scopes |
|---|---|
| `admin` | All scopes. |
| `operator` | `workspaces:read`, `workspaces:write`, `keys:read`, `keys:write`, `policies:read`, `policies:write`, `roles:read`, `providers:read`, `providers:write`, `usage:read`, `observability:read`, `observability:write`, `audit:read`. |
| `viewer` | `workspaces:read`, `keys:read`, `policies:read`, `roles:read`, `providers:read`, `usage:read`, `observability:read`, `audit:read`. |
| `finance` | `workspaces:read`, `keys:read`, `policies:read`, `usage:read`, `audit:read`, `observability:read`. |
| `credential-admin` | `workspaces:read`, `providers:read`, `credentials:read`, `credentials:write`. |
| `workspace-admin` | `workspaces:read`, `workspaces:write`, `keys:read`, `keys:write`, `policies:read`, `policies:write`, `roles:read`, `roles:write`, `providers:read`, `usage:read`. |

An admin key with `workspace_id` is restricted to that workspace, and its
preset scopes are clamped to workspace-relevant scopes (`workspace-admin`
plus `audit:read`/`observability:read`) even if a broader preset is requested.
A session whose org role is `owner`/`admin` acts org-wide; other sessions reach
only workspaces where they hold an active workspace role. Workspace roles grant
inside that workspace only.

Creating workspaces, listing SSO settings/identities, SCIM tokens or disable
holds, and provider credential management require an organisation-wide
principal. Workspace-only dashboard sessions are rejected with
`403 permission_denied` on those routes.

List endpoints enforce that boundary: workspace, key, user/role/invite,
admin-key, budget/spend, alert/delivery, audit, session and trace
list/detail reads filter to accessible workspaces; requesting or mutating
another workspace returns `403 permission_denied` (cross-workspace trace,
delivery-retry, invite-revoke and admin-key reads return `404 not_found` to
avoid an existence oracle). Session list/revoke is limited to users with
roles/keys in the principal's accessible workspaces. Global alert
evaluation/delivery processing requires organisation scope. Audit events
carry a workspace id derived from their target so workspace-scoped principals
only see their own events. Global routing configuration reads require
`providers:read`, and router/strategy mutations require `providers:write`
(owner/admin/operator or `admin` preset; workspace roles are read-only).

### Roles and authz matrix

- Organisation roles: `owner`, `admin`, `viewer`, `member`.
- Workspace roles: `workspace_admin`, `workspace_developer`,
  `workspace_viewer` (`admin`/`developer`/`viewer` are accepted aliases on
  workspace role assignment and normalised to the `workspace_*` names).
- Role assignments accept optional `expires_at` (ISO-8601). Expiry is
  enforced at request time: an expired assignment grants no permissions,
  and list filters (`?active=true`) compute it live.
- Personal keys (`kind: personal`, `owner_user_id`) authenticate only while
  the owner is active and has an active workspace role in that workspace.
  Ending or expiring the role stops personal-key requests with
  `403 key_disabled`; workspace keys (`kind: workspace`) continue.
- Sensitive operations require a dashboard session with an active org
  `owner`/`admin` role: granting org `owner`/`admin`, granting
  `workspace_admin`, creating/rotating/revoking admin keys, and applying
  policy files. Admin keys and the root key receive `403 session_required`.
- Any invite carrying a non-null `org_role` requires organisation admin
  authority (root or an org owner/admin dashboard session); workspace admins
  cannot grant org-wide roles or revoke org/other-workspace invites.

## Persistence and configuration

| Variable | Default | Description |
|---|---|---|
| `CONTROL_PLANE_STORE` | `auto` | `auto` uses Postgres when `DATABASE_URL` is set, otherwise embedded SQLite. Override with `sqlite` or `postgres`. |
| `CONTROL_PLANE_DB_PATH` | `.opengateway/control-plane.sqlite3` | SQLite control-plane state path for dev/tests. |
| `VERIFIER_ROOT` | _(unset → `ROOT_KEY`)_ | Server-side pepper for versioned HMAC-SHA256 hashing of keys/sessions/tokens. |
| `VERIFIER_ROOT_PREVIOUS` | _(unset)_ | Previous verifier pepper accepted during pepper rotation (comma-separated allowed). |
| `FINGERPRINT_KEY` | _(unset → `VERIFIER_ROOT`/`ROOT_KEY`)_ | HMAC key for non-secret `fp_...` fingerprints. |
| `KEY_HASH_LEGACY_UNTIL` | _(unset)_ | ISO-8601 deadline for accepting legacy truncated SHA-256 hashes. |
| `KEY_ROTATION_GRACE_SECONDS` | `86400` | Default overlap window for rotated secrets. |
| `KEY_ROTATION_MAX_GRACE_SECONDS` | `604800` | Maximum allowed `grace_seconds` on rotation. |

Local SQLite stores create/tighten their directory to `0700` and database
files (including WAL/SHM sidecars) to `0600`. Sensitive persisted values
(approved device-login handoff tokens and alert channel secrets) are sealed
with a key derived from `ROOT_KEY`; rotating `ROOT_KEY` invalidates pending
handoff tokens and requires re-saving stored channel secrets. Keep SQLite
backups protected as well.

Every control-plane mutation is applied inside one store transaction
(`BEGIN IMMEDIATE` in SQLite, `SELECT ... FOR UPDATE` in Postgres), so
multiple replicas serialise read-modify-write updates and cannot lose a
concurrent revocation, workspace pause or role change. Provider credential
file updates use a shared process lock plus an advisory file lock for the
same reason.

`python -m opengateway.migrate migrate` creates the `control_plane_state`
table and the `virtual_keys.workspace_id` migration. Control-plane keys
carry `workspace_id` into `AuthResult`/`VirtualKey`, model discovery
(workspace availability state `workspace_paused`), catalogue routing
(workspace provider allow-list), provider key pools and trace workspace
metadata. `GET /v1/models` and chat requests respect workspace policy and
pause/archive state immediately.

## Workspaces

| Method | Path | Behaviour |
|---|---|---|
| `POST` | `/admin/v1/workspaces` | Create `{slug, name, purpose?, policy?}`. `slug` is immutable. Purposes: `project`, `team`, `app`, `environment`, `sandbox`. |
| `GET` | `/admin/v1/workspaces` | List; filters `status`, `purpose`, `slug`; cursor pagination `cursor`, `limit` (1–200). |
| `GET` | `/admin/v1/workspaces/{id}` | Fetch workspace. |
| `PATCH` | `/admin/v1/workspaces/{id}` | Rename `{name}`. |
| `POST` | `/admin/v1/workspaces/{id}/pause` | Active → paused; access-reducing (review required). |
| `POST` | `/admin/v1/workspaces/{id}/resume` | Paused → active; applies immediately. |
| `POST` | `/admin/v1/workspaces/{id}/archive` | Active/paused → archived; requires all live (active/disabled) keys revoked first, and is review-gated. History remains. |
| `POST` | `/admin/v1/workspaces/{id}/restore` | Archived → active; applies immediately. |

Paused/archived workspaces block inference with `403 permission_denied`
and report `workspace_paused` availability in model discovery. Management
reads still work.

### Model/provider policy

```json
{
  "model_allowlist": ["openai/gpt-4o-mini"],
  "provider_allowlist": ["openai"],
  "max_budget": 100000,
  "max_cost_usd": 25.0,
  "rpm_limit": 60,
  "tpm_limit": 1000,
  "max_key_lifetime_days": 30
}
```

`null` means no restriction. Effective policy is the tightest intersection
of workspace policy and the key's own allow-list and limits. Workspace
`max_budget`/`max_cost_usd`/`rpm_limit`/`tpm_limit` are enforced as upper
bounds on keys.

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/admin/v1/workspaces/{id}/policy` | Current policy and slug. |
| `PUT` | `/admin/v1/workspaces/{id}/policy` | Replace provided fields. Access-reducing updates return `409 review_required`. |
| `GET` | `/admin/v1/workspaces/{id}/policy/export` | Policy exported as YAML (`version`, `workspace.slug`, `policy`). |
| `POST` | `/admin/v1/workspaces/{id}/policy/apply` | Dashboard-session-only policy-file apply (raw YAML or `{"content": "<yaml>", "acknowledge": "<digest>", "remediation": ...}`). |

## API keys

| Method | Path | Behaviour |
|---|---|---|
| `POST` | `/admin/v1/workspaces/{id}/keys` | Create `{name, kind?, owner_user_id?, models?, expires_at?, lifetime_days?, max_budget?, max_cost_usd?, rpm_limit?, tpm_limit?, auto_rotate?, rotation_interval_days?}`. Returns `secret` once (format `sk-og-...`, 43-char URL-safe base64 / 256 bits). |
| `GET` | `/admin/v1/keys` | Metadata list; filters `workspace_id`, `status`, `kind`, `owner_user_id`, `name` (case-insensitive substring); cursor/limit pagination. |
| `GET` | `/admin/v1/keys/{id}` | Key metadata and fingerprint (never the secret). |
| `PATCH` | `/admin/v1/keys/{id}` | Update `name`, `models`, `expires_at`, `lifetime_days`, limits/budgets. Access-reducing changes are review-gated. |
| `POST` | `/admin/v1/keys/{id}/rotate` | Rotate secret with bounded overlap; returns new `secret` once and `grace_expires_at`. Optional `expires_at`/`lifetime_days`/`grace_seconds` (default `KEY_ROTATION_GRACE_SECONDS=86400`, bounded by `KEY_ROTATION_MAX_GRACE_SECONDS=604800`; `0` = immediate cutover). Old secret remains valid until grace expiry. Shortening expiry requires review. |
| `POST` | `/admin/v1/keys/rotate-due` | Rotate all active keys with `auto_rotate=true` whose `next_rotation_at` is due; atomic across replicas, returns new secrets once. Intended for a scheduler/cron job. |
| `POST` | `/admin/v1/keys/cleanup-grace` | Prune expired rotation grace hashes from key/admin-key/SCIM records. |
| `POST` | `/admin/v1/keys/{id}/enable` | Disabled → active. Expired/revoked keys cannot be enabled. |
| `POST` | `/admin/v1/keys/{id}/disable` | Active → disabled. |
| `POST` | `/admin/v1/keys/{id}/revoke` | Terminal revoked state. |

States are `active`, `disabled`, `revoked`, `expired` (`expired` is computed
from `expires_at` at request time). Rotating an expired key is an explicit
revival: it requires a future `expires_at`/`lifetime_days` and is audited with
`revived: true`. Rotation records the previous hash under
`previous_hashes` with a bounded `expires_at`; both current and grace secrets
authenticate while the key is active, while disable/revoke/expiry stop both.
Expired grace entries are pruned by `rotate-due`, `cleanup-grace` or lazily
ignored during lookup.

Only a non-secret HMAC fingerprint (`fp_...`) and versioned peppered
HMAC-SHA256 hashes (`hmac-sha256:v1:<key_id>:<digest>`) are persisted/exposed;
full secrets and key encodings are never stored or logged. The pepper is read
from `VERIFIER_ROOT` (falling back to `ROOT_KEY` when unset), with
`VERIFIER_ROOT_PREVIOUS` accepted during pepper rotation. Existing legacy
truncated SHA-256 hashes authenticate during the backward-verification window
(`KEY_HASH_LEGACY_UNTIL`, unset = open) and are upgraded in place to the
current HMAC on first successful authentication. Create/rotate responses are
the only places a secret appears. Usage updates key `budget_used`.

## Users, invites and role assignments

| Method | Path | Behaviour |
|---|---|---|
| `POST` | `/admin/v1/users` | Create `{email, name?}`. |
| `GET` | `/admin/v1/users` | List; filters `email`, `status`; cursor pagination. |
| `GET` | `/admin/v1/users/{id}` | Fetch user. |
| `PATCH` | `/admin/v1/users/{id}` | Update `name`/`status` (`active`/`disabled`). Disabling stops sessions and personal keys at request time. |
| `POST` | `/admin/v1/invites` | Create invite `{email, name?, org_role?, workspace_id?, workspace_role?, expires_at?}`; returns `token` once. |
| `GET` | `/admin/v1/invites` | List invites; filter `status` (`pending`, `accepted`, `revoked`, `expired`). |
| `DELETE` | `/admin/v1/invites/{id}` | Revoke pending invite. |
| `POST` | `/admin/v1/invites/accept` | Accept `{token, name?}`; creates/reuses user and materialises invited role assignments. |
| `POST` | `/admin/v1/users/{id}/roles` | Assign `{role, workspace_id?, expires_at?}`. Omit `workspace_id` for an org role. |
| `GET` | `/admin/v1/users/{id}/roles` | Assignments for a user. |
| `GET` | `/admin/v1/role-assignments` | List; filters `user_id`, `workspace_id`, `role`, `scope`, `active`. |
| `DELETE` | `/admin/v1/role-assignments/{id}` | Revoke assignment (takes effect immediately). |

## SSO, SCIM and disable holds

OIDC SSO configuration, login/callback endpoints, group-to-role mapping,
account linking, require-SSO confirmation and break-glass recovery are
documented in [sso.md](sso.md). SCIM 2.0 token create/rotate/revoke,
`/scim/v2/Users` and `/scim/v2/Groups`, disable holds and conflict codes are
documented in [scim.md](scim.md).

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/admin/v1/sso/config` | Public non-secret SSO provider config and presets. |
| `GET`/`PUT` | `/admin/v1/sso/settings` | Read/update sign-in settings; PUT is dashboard-session-only and requires `acknowledge` confirmation digest (`409 review_required`). |
| `GET` | `/admin/v1/sso/login` | Start OIDC authorization-code flow (PKCE + state + nonce). |
| `GET` | `/admin/v1/sso/callback` | Complete OIDC login and create a dashboard session. |
| `GET`/`DELETE` | `/admin/v1/sso/identities[/{id}]` | List/unlink linked SSO identities. |
| `POST` | `/admin/v1/sso/recovery` | Root-key break-glass session (`confirm: "break-glass"`, audited). |
| `POST`/`GET` | `/admin/v1/scim-tokens` | Create/list SCIM provisioning tokens (create requires dashboard session; secret shown once). |
| `POST` | `/admin/v1/scim-tokens/{id}/rotate` | Rotate SCIM token secret (dashboard session required). |
| `POST` | `/admin/v1/scim-tokens/{id}/revoke` | Revoke SCIM token (dashboard session required). |
| `GET` | `/admin/v1/disable-holds` | List SCIM disable holds (`?active=true`). |
| `POST` | `/admin/v1/users/{id}/disable-hold/release` | Explicitly release a disable hold (dashboard session required). |

SCIM-managed users reject manual `PATCH /admin/v1/users/{id}` and invites for
their email with `409 managed_by_scim`; existing manual-user invite conflicts
return `409 email_taken`. See [errors.md](errors.md) for the stable codes.

## Admin keys, audit and observability

| Method | Path | Behaviour |
|---|---|---|
| `POST` | `/admin/v1/admin-keys` | Create `{name, preset, scopes?, workspace_id?, expires_at?}`; dashboard session required; returns `secret` once. |
| `GET` | `/admin/v1/admin-keys` | List metadata/fingerprints; filters `preset`, `status`, `workspace_id`. |
| `GET` | `/admin/v1/admin-keys/{id}` | Fetch admin-key metadata. |
| `POST` | `/admin/v1/admin-keys/{id}/rotate` | Rotate secret with optional `{grace_seconds}` overlap (same default/bound as inference keys); dashboard session required. |
| `POST` | `/admin/v1/admin-keys/{id}/revoke` | Revoke; dashboard session required. |
| `GET` | `/admin/v1/authz` | Public scope/preset/role matrix. |
| `GET` | `/admin/v1/me` | Authenticated principal context: roles, scopes, accessible workspaces (`org_wide`). |
| `GET` | `/admin/v1/models` | Catalogue rows with availability/access for the dashboard (optional `workspace_id`). |
| `GET` | `/admin/v1/audit-events` | Control-plane mutation audit log; filters `action`, `target_type`, `target_id`, `actor_id`; cursor pagination. |

Every control-plane mutation appends an audit event with actor, action,
target, timestamp, safe details and `review_digest` when a reviewed change
was applied. This is a hook point for the OpenTelemetry/audit work (#142);
no secrets or key material are recorded.

## Review-before-apply workflow (#139)

Any access-reducing control-plane change first returns `409 review_required`
with a deterministic review payload and digest:

```json
{
  "error": {
    "message": "this change removes access and requires review",
    "type": "invalid_request_error",
    "param": null,
    "code": "review_required",
    "review": { "...": "..." },
    "digest": "<sha256 hex>"
  },
  "review": { "...": "..." },
  "digest": "<sha256 hex>"
}
```

The same request resent with `"acknowledge": "<digest>"` applies the change.
The digest is SHA-256 over canonical JSON (sorted keys, compact separators)
of the review payload, so repeated identical requests produce the same
payload and digest. If any dependency changed since review was generated
(keys added/revoked, limits changed, policy changed), the recomputed digest
differs; the acknowledgement is refused with `409 review_required` (message
says stale/mismatch) and nothing is applied. Request a fresh review and use
its digest.

Review payload fields (all arrays sorted by key id where applicable):

| Field | Meaning |
|---|---|
| `operation` | Mutation, e.g. `workspace.policy.update`, `key.update`, `workspace.pause`. |
| `target` | `{type, id}` target object. |
| `changes` | Field diffs `{scope, field, from, to}` (workspace, key or status changes). |
| `providers_narrowed` | Sorted provider IDs removed from the workspace provider allow-list. |
| `keys_losing_models` | `[{key_id, name, lost_models}]` for every non-revoked key in the workspace whose effective model set shrinks. `lost_models: ["*"]` means an unrestricted key was narrowed to a list. |
| `keys_suspended` | `[{key_id, name}]` active keys that will stop serving (workspace pause). |
| `limits_lowered` | `[{scope, field, from, to, ...}]` for `rpm_limit`, `tpm_limit`, `max_key_lifetime_days` and key `expires_at` shortening. |
| `budgets_lowered` | `[{scope, field, from, to, ...}]` for `max_budget` / `max_cost_usd`. |
| `non_compliant_keys` | `[{key_id, name, expires_at, reason}]` keys with no expiry or expiry beyond a new `max_key_lifetime_days`. |
| `remediation` | Optional clamp effects requested with `remediation.clamp_key_lifetime_days`. |
| `remediation_options` | Bounded clamp choices for `clamp_key_lifetime_days`: 1, 7 or 30, when a lifetime limit is set/lowered. |

Access-reducing operations are: restricting model/provider allow-lists;
lowering workspace or key budgets/limits; shortening key expiry/lifetime
(create/update/rotate); pausing or archiving a workspace; applying a policy
file that contains any of the above. Non-reducing changes (raising/clearing
limits, broadening allow-lists, renaming, resuming/restoring, creating keys,
enabling/disabling/revoking, plain rotation) apply immediately without a
digest.

### Lifetime remediation clamp

When lowering `max_key_lifetime_days` (or setting it for the first time),
pass `"remediation": {"clamp_key_lifetime_days": 1|7|30}`. The review lists
the non-compliant keys and the clamp effect; acknowledging the matching
digest clamps **only** those keys to `min(current_expiry, now + days)` and
returns the applied effects in `remediation.effects` (`key_id`, `from`, `to`).
Other values are rejected with `400 invalid_request`.

### Example two-step request

```bash
# 1. Reducing policy change -> 409 review_required + digest
curl -s -X PUT http://localhost:8080/admin/v1/workspaces/$WS/policy \
  -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model_allowlist":["openai/gpt-4o-mini"],"rpm_limit":30}'

# 2. Re-send the same request with acknowledge=<digest>
curl -s -X PUT http://localhost:8080/admin/v1/workspaces/$WS/policy \
  -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model_allowlist":["openai/gpt-4o-mini"],"rpm_limit":30,"acknowledge":"<digest>"}'
```

## Device login and admin model read endpoints (#144)

`og auth login` uses browser-approved device login so the CLI never reads the
root/master key:

| Method | Path | Auth | Behaviour |
|---|---|---|---|
| `POST` | `/admin/v1/device/codes` | none | Create a short-code device request (`client_name`, `preset`). Returns `device_code` (secret, poll only), `user_code`, `verification_uri`, `verification_uri_complete`, `expires_in`, `interval`. |
| `GET` | `/admin/v1/device/verify` | none (HTML page) | Browser approval page; the user enters their own root key or `sess_...` credential locally in the page. |
| `POST` | `/admin/v1/device/approve` | root key or org owner/admin dashboard session | Approve `{user_code, preset?, scopes?, name?}` and mint a personal admin key. |
| `POST` | `/admin/v1/device/deny` | root key or dashboard session | Deny a pending request. |
| `POST` | `/admin/v1/device/token` | none | Poll `{device_code}`; returns pending/approved/consumed/expired/denied. The minted token is returned once and then cleared. |

Device codes are persisted hashed with a 10-minute TTL; approval creates an
audited admin key (`device_login: true`) whose preset/scopes cannot exceed the
requested preset unless the approver selects another valid preset. Admin keys
cannot approve device login; the root key or a dashboard owner/admin session
is required.

For CLI model/pricing discovery without an inference key, `GET /admin/v1/models`
and `GET /admin/v1/models/{model_id}` return the same catalogue rows (routes,
availability, capabilities and pricing) to principals with `providers:read`.
See [cli.md](cli.md) for the full `og` command map, envelopes, exit codes and
masking contract.

## Pagination and filter semantics

All list endpoints use the same cursor scheme: results are sorted
deterministically by `(created_at, id)` ascending; `limit` is 1–200 (default
50); `next_cursor` is an opaque base64url token to pass as `?cursor=...` and
is `null` on the last page. Unknown/invalid cursors return `400
invalid_request`. Filters are exact matches unless documented (`keys.name`
is a case-insensitive substring; `status` filters compute expiry live).
