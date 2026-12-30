# SCIM 2.0 provisioning

OpenGateway implements SCIM 2.0 Users and Groups under `/scim/v2` so an
identity provider (Okta, Entra ID, etc.) can push users, groups, role mappings
and group default budgets (ADR-009 / issue #140). Provisioning is token-based
and completely separate from dashboard sessions and management admin keys.

## SCIM tokens

SCIM tokens are created, rotated and revoked through the management API:

| Method | Path | Behaviour |
|---|---|---|
| `POST` | `/admin/v1/scim-tokens` | Create `{name?, expires_at?}`; returns `scim_token.token` once (prefix `scim_`). |
| `GET` | `/admin/v1/scim-tokens` | List metadata/fingerprints; filters `status`, cursor pagination. |
| `POST` | `/admin/v1/scim-tokens/{id}/rotate` | Rotate the token secret with optional `{grace_seconds}` overlap (default `KEY_ROTATION_GRACE_SECONDS`, `0` for immediate cutover); returns the new secret once. Old token stays valid until grace expiry. Revoked tokens cannot be rotated. |
| `POST` | `/admin/v1/scim-tokens/{id}/revoke` | Terminal revoked state. |

Creation, rotation and revocation require a dashboard session with org
`owner`/`admin` (root key and admin keys receive `403 session_required`).
Only a versioned peppered HMAC-SHA256 hash (`hmac-sha256:v1:<key_id>:<digest>`)
and a non-secret HMAC fingerprint (`fp_...`) are stored; the full token is
shown once. Legacy SHA-256 hashes are accepted during the backward-verification
window and upgraded on successful authentication. Setting `SCIM_ENABLED=false` disables `/scim/v2` authentication
(returns a SCIM error), and `SCIM_TOKEN_PREFIX` defaults to `scim_`.

Use the token as `Authorization: Bearer scim_...` on `/scim/v2/...` only.
SCIM tokens are rejected on `/admin/v1/...`; management credentials, root
keys, dashboard sessions and inference keys are rejected on `/scim/v2`.

## Endpoints

All responses use SCIM envelopes. Errors use the standard
`urn:ietf:params:scim:api:messages:2.0:Error` schema and carry the stable
gateway `code` at top level (also in `error.code` and `x-og-error-code`).

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/scim/v2/ServiceProviderConfig` | Capabilities (PATCH/filter supported, bearer auth). |
| `GET` | `/scim/v2/Schemas` | Core and OpenGateway extension schema identifiers. |
| `GET` | `/scim/v2/ResourceTypes` | User and Group resource types. |
| `GET` | `/scim/v2/Users` | List; supports `filter=attr eq "value"` on `userName`, `externalId`, `emails.value`, `displayName`, `id`, `active`; `startIndex`/`count`. |
| `POST` | `/scim/v2/Users` | Create or provision a user. Returns `201` with `Location`. |
| `GET` | `/scim/v2/Users/{id}` | Fetch a user resource. |
| `PUT` | `/scim/v2/Users/{id}` | Replace profile (`userName`, `name`, `emails`, `externalId`, `active`). |
| `PATCH` | `/scim/v2/Users/{id}` | PatchOp (`add`/`replace`/`remove`) paths such as `active`, `userName`, `name.givenName`, `name.familyName`, `displayName`, `emails`, `externalId`; pathless object form accepted. |
| `DELETE` | `/scim/v2/Users/{id}` | Deactivate (204). It does not hard-delete history; it creates a disable hold. |
| `GET` | `/scim/v2/Groups` | List; supports `filter=displayName eq "..."`, `externalId`, `id`; `startIndex`/`count`. |
| `POST` | `/scim/v2/Groups` | Create group with members, role mapping and optional default budget. |
| `GET` | `/scim/v2/Groups/{id}` | Fetch group. |
| `PUT` | `/scim/v2/Groups/{id}` | Replace group attributes/members/role/budget. |
| `PATCH` | `/scim/v2/Groups/{id}` | Add/remove/replace members and group attributes. |
| `DELETE` | `/scim/v2/Groups/{id}` | Delete group, revoke its role assignments and delete its default budget (204). |

User resources carry the OpenGateway extension
`urn:opengateway:params:scim:schemas:extension:user:1.0:User`:

```json
{
  "managedBy": "scim",
  "scimActive": true,
  "disableHold": {
    "id": "hold_...", "active": true, "reason": "scim_disable",
    "createdAt": "...", "createdBy": "scimtok_...",
    "releasedAt": null, "releasedBy": null
  }
}
```

## Disable holds

Disabling a user through SCIM (`active: false`, PATCH replace, or DELETE) does
all of the following:

1. sets `status: disabled` (sessions and personal keys stop at request time),
2. sets `scimActive: false`,
3. creates an active disable hold on the user.

If the IdP later re-activates the user (`active: true`), OpenGateway records
`scimActive: true` but **keeps the user disabled while an active hold
exists**. The SCIM resource still reports `active: false` and exposes the
active hold in the extension. The hold survives any number of IdP
re-activations until an operator explicitly releases it:

```bash
curl -X POST https://<gateway>/admin/v1/users/<user-id>/disable-hold/release \
  -H "Authorization: Bearer $SESSION_TOKEN"
```

Release requires a dashboard session with org `owner`/`admin` role (root and
admin keys get `403 session_required`). On release the hold is marked inactive
with `released_at`/`released_by`; the user becomes `active` only when
`scimActive` is still true, otherwise remains disabled until the IdP activates
them. `GET /admin/v1/disable-holds?active=true` lists holds for operators.
Every disable, reactivation-while-held and release is audited
(`scim.user.update`, `user.disable_hold.release`).

## Conflict codes (`409`)

SCIM-managed users cannot be edited through manual control-plane paths:

- `PATCH /admin/v1/users/{id}` on a SCIM-managed user returns
  `409 managed_by_scim` (rename/profile/status changes belong to SCIM).
- `POST /admin/v1/invites` or accepting an invite for a SCIM-managed user's
  email returns `409 managed_by_scim`.
- Creating/accepting an invite for an email that already belongs to a manual
  user or has a pending invite returns `409 email_taken`.
- `POST /scim/v2/Users` with a duplicate email or duplicate `externalId`, or
  renaming/updating a SCIM user onto another user's email/externalId, returns
  `409 email_taken` (SCIM `scimType: uniqueness`).
- Manual profile edits on non-SCIM users still work; users created by SCIM
  carry `managed_by: scim`.

These codes are in the stable gateway error table ([errors.md](errors.md)).

## Groups: role mapping and default budgets

SCIM Groups can carry an OpenGateway extension
`urn:opengateway:params:scim:schemas:extension:group:1.0:Group` (top-level
`role`/`workspaceId`/`defaultBudget` aliases are also accepted):

```json
{
  "displayName": "Platform",
  "members": [{"value": "usr_..."}],
  "urn:opengateway:params:scim:schemas:extension:group:1.0:Group": {
    "role": "workspace_developer",
    "workspaceId": "ws_...",
    "defaultBudget": {
      "limit_usd": 50.0,
      "window": "month",
      "on_limit": "refuse",
      "unknown_price": "deny",
      "thresholds": [50, 80, 100]
    }
  }
}
```

- **Role mapping:** with `workspaceId`, `role` is a workspace role
  (`workspace_admin`, `workspace_developer`, `workspace_viewer`; aliases
  `admin`/`developer`/`viewer` accepted) and requires an existing workspace.
  Without `workspaceId`, `role` must be an org role (`owner`, `admin`,
  `viewer`, `member`). Members receive role assignments tagged
  `created_by: scim_group:<group-id>`; adding/removing members or changing the
  role reconciles only those SCIM-group-sourced assignments. Role expiry and
  manual assignments are untouched. Member removals and group deletion revoke
  the group-sourced roles immediately.
- **Default budget:** `defaultBudget` creates/updates a real budget with
  `scope=group`, `target=<group-id>`, id `bgt_scim_<group-id>` (visible and
  editable through `/admin/v1/budgets`). `limit_usd` is required; `window` is
  `day`/`week`/`month`/`total` (default `total`), `on_limit` is `refuse` or
  `alert`, `unknown_price` is `deny` or `allow`. Removing the budget or
  deleting the group deletes the budget. Members' auth context includes the
  group id and display name in `groups`, so group-scoped budgets apply to
  their inference requests.
- **Membership:** each member's `groups` field is refreshed with the SCIM
  group id and display name alongside any OIDC group claims. Unknown member
  ids return `400 invalid_request` (`scimType: invalidValue`).

## Security model and trust boundaries

- **SCIM token = provisioning authority.** A valid SCIM token can create
  users, assign the roles configured on groups (including org `owner`/`admin`
  if the IdP pushes such a group) and set group budgets. Treat tokens like
  identity-provider admin credentials: store them in the IdP only, rotate on
  staff changes or suspected leakage, set an expiry, and prefer one token per
  IdP tenant/app. Token values are shown once and stored hashed.
- **Separate surface.** SCIM routes never accept root/admin keys, dashboard
  sessions or inference keys, and SCIM tokens never work on `/admin/v1`.
  Token lifecycle changes require a dashboard session, so a leaked SCIM token
  cannot mint new tokens or manage SSO/control-plane settings.
- **Managed ownership.** SCIM-managed users are authoritative at the IdP;
  manual rename/status/invite paths return `409 managed_by_scim` to prevent
  drift. Disable holds prevent a compromised IdP from silently re-enabling a
  user that an operator deliberately held; release is an audited
  dashboard-session action.
- **No secrets in responses/audit.** SCIM resources include emails, names,
  groups, role/budget metadata and hold reasons, never credentials. Audit
  events record SCIM token ids, user/group ids and changed fields only.
- **Identity linking.** OIDC SSO can link a SCIM user by `(issuer, subject)`
  or verified email; profile fields remain SCIM-owned. See
  [sso.md](sso.md#account-linking).
