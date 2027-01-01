# Dashboard SSO (OIDC)

OpenGateway signs dashboard users in through an external OpenID Connect
provider using the authorization-code flow with PKCE, nonce and RS256-family
ID token verification (ADR-009 / issue #140). Provider presets cover
Microsoft Entra ID and Okta, and any standards-compliant OIDC provider works
through the generic preset.

SSO sessions are ordinary dashboard sessions (`sess_...`): their permissions
are recomputed from active org/workspace role assignments on every request,
so role mapping changes and role expiry take effect immediately.

## Configuration

Set these environment variables (also listed in
[configuration.md](configuration.md)):

| Variable | Default | Description |
|---|---|---|
| `SSO_ENABLED` | `true` | Kill switch. The flow is usable only when enabled and an issuer + client id are configured. |
| `SSO_PRESET` | `generic` | `generic`, `entra` or `okta`. Presets set defaults/notes and document the IdP setup. |
| `SSO_DISPLAY_NAME` | `OpenID Connect` | Label shown to users by the dashboard. |
| `SSO_ISSUER` | _(unset)_ | OIDC issuer URL. Discovery uses `<issuer>/.well-known/openid-configuration`. |
| `SSO_CLIENT_ID` | _(unset)_ | OIDC client id. |
| `SSO_CLIENT_SECRET` | _(unset)_ | OIDC client secret. Never returned by the API. |
| `SSO_REDIRECT_URI` | `PUBLIC_URL` + callback | Registered redirect URI, normally `https://<gateway>/admin/v1/sso/callback`. Must be configured explicitly (or via `PUBLIC_URL`); the login endpoint rejects any caller-supplied override that does not exactly match it. |
| `SSO_SCOPES` | `openid profile email` | Space-separated scopes. |
| `SSO_GROUPS_CLAIM` | `groups` | Claim carrying group names (ID token or userinfo). |
| `SSO_GROUP_ROLE_MAP_JSON` | `{}` | Group-to-role mapping, see below. |
| `SSO_ALLOWED_EMAIL_DOMAINS` | _(unset)_ | Optional comma-separated or JSON array domain allow-list. |
| `SSO_DEFAULT_ORG_ROLE` | `member` | Org role granted when no mapped org group matches; set empty for no default. |
| `SSO_REQUIRE_SSO` | `false` | Disable local dashboard session creation. Runtime switch available through the settings API. |
| `SSO_ACCOUNT_LINKING` | `verified_email` | `verified_email` links an existing user by verified email; `disabled` refuses linking. |
| `SSO_AUTO_PROVISION` | `true` | Create a user on first successful SSO login. Set `false` when users must be pre-provisioned/SCIM-managed. |
| `SSO_SESSION_TTL_HOURS` | `12` | Dashboard session lifetime for SSO logins (1–720). |
| `SSO_POST_LOGIN_REDIRECT` | _(unset)_ | Optional dashboard URL/path to redirect to after callback (`#session_token=...`). Must be same-origin with `SSO_REDIRECT_URI`/`PUBLIC_URL` or a local `/path`; external origins are rejected. When unset callback returns JSON. |
| `SSO_AUTHORIZATION_ENDPOINT` | from discovery | Optional explicit endpoint override. |
| `SSO_TOKEN_ENDPOINT` | from discovery | Optional explicit endpoint override. |
| `SSO_JWKS_URI` | from discovery | Optional explicit JWKS URL override. |
| `SSO_USERINFO_ENDPOINT` | from discovery | Optional explicit userinfo URL override. |
| `SSO_HTTP_TIMEOUT` | `10` | Seconds for discovery, token, JWKS and userinfo requests. |
| `SSO_STATE_TTL_SECONDS` | `600` | Login authorization request lifetime. |

Aliases with the `OIDC_*` prefix are accepted for the same settings.

`SSO_GROUP_ROLE_MAP_JSON` maps IdP group names to one or both of an org role
and a workspace role:

```json
{
  "engineering": "viewer",
  "platform-admins": {"org_role": "admin"},
  "platform-devs": {
    "workspace_role": "workspace_developer",
    "workspace_id": "ws_abc123"
  }
}
```

Only roles sourced from `sso:default` are reconciled on login; manual role
assignments are preserved. If no mapped org role matches, `SSO_DEFAULT_ORG_ROLE`
is applied. Group names from the IdP claim also populate `user.groups`, which
group-scoped budgets use.

## Flow and endpoints

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/admin/v1/sso/config` | Public non-secret provider metadata and presets (org role mapping and domain policy are admin-only). |
| `GET` | `/admin/v1/sso/login` | Builds discovery, PKCE verifier/challenge, state and nonce; stores the one-time request, sets the HttpOnly `og_sso_state` browser-binding cookie and redirects (`302`) to the IdP. Use `?format=json` for `{authorization_url, state, expires_at}`. Any `redirect_uri` query parameter must exactly match the configured callback URI. |
| `GET` | `/admin/v1/sso/callback` | Requires the matching `og_sso_state` cookie and validates/consumes `state`, exchanges `code` at the token endpoint with the PKCE verifier, verifies ID token signature/issuer/audience/expiry/nonce, merges userinfo, links or provisions the user, reconciles mapped roles, creates a dashboard session and clears the state cookie. Returns `{session_token, session, user, org_roles, workspace_roles, identity, ...}` or redirects to same-origin `SSO_POST_LOGIN_REDIRECT`. |
| `GET` | `/admin/v1/sso/settings` | Effective settings (secret-free). Requires `roles:read` and an organisation-wide principal. |
| `PUT` | `/admin/v1/sso/settings` | Update `require_sso`, `group_role_map`, `allowed_email_domains`, `default_org_role`, `groups_claim`. Requires a dashboard session with org `owner`/`admin` role and confirmation, see below. |
| `GET` | `/admin/v1/sso/identities` | List linked OIDC identities. |
| `DELETE` | `/admin/v1/sso/identities/{id}` | Unlink an identity (dashboard session required). |
| `POST` | `/admin/v1/sso/recovery` | Break-glass recovery session, see below. |

Authorization requests are stored hashed and single-use, expire after
`SSO_STATE_TTL_SECONDS`, and carry a nonce and S256 PKCE challenge. The
authorization `state` is also bound to the initiating browser through an
HttpOnly, SameSite=Lax cookie scoped to `/admin/v1/sso`; callbacks without a
matching cookie are rejected before the state is consumed. Callback
errors use the stable gateway error codes (`400 invalid_request` for invalid
state/code/token, `403 permission_denied` for domain/disabled-user policy,
`409 email_taken` for refused account linking).

### Account linking

A user is matched first by `(issuer, subject)` in `sso_identities`. If no
identity exists and an existing user has the same email, `verified_email`
(default) links them only when the ID token asserts `email_verified=true` and
the user is active. Set `SSO_ACCOUNT_LINKING=disabled` to require pre-created
identities and refuse implicit email linking. Unverified or disabled linking
returns `409 email_taken`. SCIM-managed users can be linked to SSO; their
profile fields stay SCIM-owned.

## Require-SSO switch and confirmation

Sensitive sign-in settings changes require a dashboard session with org
`owner`/`admin` and an explicit confirmation digest. Without
`acknowledge`, `PUT /admin/v1/sso/settings` returns `409 review_required` with
a deterministic `review` payload and `digest`; re-send the same body with
`"acknowledge": "<digest>"` to apply. Admin keys and the root key are refused
with `403 session_required`.

When `require_sso` is true, local session creation (`POST /admin/v1/sessions`)
returns `403 sso_required` for everyone except the audited break-glass
endpoint. OIDC logins and existing sessions continue to work.

## Microsoft Entra ID setup

1. In Entra ID (Azure AD), create an **App registration** for the gateway.
2. Add a **Web** redirect URI: `https://<gateway>/admin/v1/sso/callback`.
3. Create a client secret (or federated credential) and copy the Application
   (client) ID and secret.
4. Configure token configuration:
   - Add the optional `email` and `groups` claims to the ID token (or keep
     `profile`/`email` scopes and allow userinfo).
   - For tenants with >200 groups, configure group claims as roles or use
     application roles / group filtering; Entra may omit `groups` in a token
     when the user has too many groups.
5. Set:
   ```bash
   SSO_PRESET=entra
   SSO_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0
   SSO_CLIENT_ID=<application-client-id>
   SSO_CLIENT_SECRET=<client-secret>
   SSO_REDIRECT_URI=https://<gateway>/admin/v1/sso/callback
   SSO_GROUPS_CLAIM=groups
   SSO_GROUP_ROLE_MAP_JSON='{"<group-object-id-or-name>":{"org_role":"viewer"}}'
   ```
   Single-tenant apps use the tenant-specific issuer above; `common` is not
   recommended because issuer validation is strict.
6. Confirm discovery works by opening
   `https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration`.

## Okta setup

1. In Okta create an **OIDC Web Application** (or use a custom
   authorization server).
2. Add sign-in redirect URI `https://<gateway>/admin/v1/sso/callback` and
   assign the app to the required users/groups.
3. Add a `groups` claim to the ID token (or userinfo) with the user's group
   names; request the `groups` scope if using a custom authorization server.
4. Set:
   ```bash
   SSO_PRESET=okta
   SSO_ISSUER=https://<your-domain>.okta.com/oauth2/default
   SSO_CLIENT_ID=<client-id>
   SSO_CLIENT_SECRET=<client-secret>
   SSO_REDIRECT_URI=https://<gateway>/admin/v1/sso/callback
   SSO_GROUPS_CLAIM=groups
   SSO_GROUP_ROLE_MAP_JSON='{"Engineering":{"workspace_role":"workspace_developer","workspace_id":"ws_..."}}'
   ```
5. Verify `https://<your-domain>.okta.com/oauth2/default/.well-known/openid-configuration`
   returns the authorization, token, JWKS and userinfo endpoints.

## Security model and trust boundaries

- The browser never receives the client secret; token exchange happens
  server-to-server. OIDC redirect URIs must be registered exactly and should
  use HTTPS behind the reverse proxy.
- ID tokens are verified with the provider JWKS using RS256/RS384/RS512
  (`alg: none` and unsupported algorithms are rejected), plus issuer,
  audience, expiry/`nbf`, nonce and subject checks.
- CSRF protection uses single-use hashed `state` bound to an HttpOnly
  SameSite=Lax browser cookie; PKCE binds the authorization code to the
  initiating browser. Redirect URIs are derived only from configuration and
  post-login redirects must be same-origin.
- `state`, authorization codes and tokens are never logged or audited. Audit
  events record link/login/settings changes with identity id, issuer and group
  names only.
- The IdP and any SCIM token are part of the identity trust boundary: groups
  mapped to org `owner`/`admin` grant full management access. Restrict IdP
  group administration accordingly.
- OIDC sessions still require an active, non-disabled user; a SCIM or manual
  disable blocks sign-in and existing sessions.

## Recovery paths

- **Lost user password:** OpenGateway has no local password store; password
  reset happens at the IdP. If the IdP is unavailable, an admin can use the
  break-glass recovery path below (or temporarily set `SSO_REQUIRE_SSO=false`
  and restart) using the root key.
- **Locked out by require-SSO / lost IdP:**
  ```bash
  curl -X POST https://<gateway>/admin/v1/sso/recovery \
    -H "Authorization: Bearer $ROOT_KEY" \
    -H "Content-Type: application/json" \
    -d '{"confirm":"break-glass","reason":"IdP outage"}'
  ```
  Only the root key is accepted. It creates a 1-hour owner session and appends
  an audited `sso.recovery` event with the reason. Use it to fix SSO settings
  or disable `require_sso` (with dashboard session confirmation).
- **Lost or compromised `ROOT_KEY`:** rotate it in the deployment secret store
  and restart replicas. Existing sessions remain until expired; revoke them
  with `DELETE /admin/v1/sessions/{id}` using a dashboard session. Keep a
  sealed copy of the root key and credential KEK outside the gateway for
  break-glass access.
- **Lost credential KEK:** provider credentials encrypted with the old KEK
  cannot be decrypted; restore the KEK from escrow or re-save credentials
  under a new KEK. See [provider-credentials.md](provider-credentials.md) and
  [operations/secrets.md](operations/secrets.md).
- **Unlink a compromised identity:** `DELETE /admin/v1/sso/identities/{id}`
  then revoke the user's sessions; re-linking requires verified email or a
  manual identity repair.

## Workload identity (different trust boundary)

OIDC SSO authenticates people to the dashboard. Workload identity is separate:
configured `WORKLOAD_IDENTITIES_JSON` principals exchange a mounted token file
for short-lived provider credentials and always take precedence over stored or
environment provider keys without fallback. See
[provider-credentials.md](provider-credentials.md#workload-identity-principals).
