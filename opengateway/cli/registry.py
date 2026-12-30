"""Single-source command registry for the ``og`` CLI (ADR-011).

Every control-plane CLI command is declared here once: CLI name, HTTP method and
path, parameters and whether the endpoint uses cursor pagination. The parser,
``og schema`` and the documentation table are generated from this registry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class OptionSpec:
    name: str
    flag: str | None
    kind: str  # str, int, float, json, csv, bool, flag, file
    location: str  # path, query, body, local
    help: str
    required: bool = False
    metavar: str | None = None
    default: Any = None


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    method: str | None = None
    path: str | None = None
    options: tuple[OptionSpec, ...] = ()
    paginated: bool = False
    auth: bool = True
    response_kind: str = "json"  # json | text | local
    mutating: bool = False
    show_secret_option: bool = False
    special: str | None = None
    notes: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _dash(name: str) -> str:
    return "--" + name.replace("_", "-")


def q(
    name: str,
    *,
    kind: str = "str",
    help: str = "",
    required: bool = False,
    flag: str | None = None,
) -> OptionSpec:
    return OptionSpec(
        name=name,
        flag=flag if flag is not None else _dash(name),
        kind=kind,
        location="query",
        help=help,
        required=required,
    )


def qflag(name: str, *, help: str = "", flag: str | None = None) -> OptionSpec:
    return OptionSpec(
        name=name,
        flag=flag if flag is not None else _dash(name),
        kind="flag",
        location="query",
        help=help,
    )


def b(
    name: str,
    *,
    kind: str = "str",
    help: str = "",
    required: bool = False,
    flag: str | None = None,
    metavar: str | None = None,
) -> OptionSpec:
    return OptionSpec(
        name=name,
        flag=flag if flag is not None else _dash(name),
        kind=kind,
        location="body",
        help=help,
        required=required,
        metavar=metavar,
    )


def p(name: str, *, help: str = "") -> OptionSpec:
    return OptionSpec(
        name=name,
        flag=None,
        kind="str",
        location="path",
        help=help,
        required=True,
        metavar=name.upper(),
    )


def local(
    name: str,
    *,
    kind: str = "str",
    help: str = "",
    required: bool = False,
    default: Any = None,
    metavar: str | None = None,
) -> OptionSpec:
    return OptionSpec(
        name=name,
        flag=_dash(name),
        kind=kind,
        location="local",
        help=help,
        required=required,
        default=default,
        metavar=metavar,
    )


BODY = OptionSpec(
    name="body",
    flag="--body",
    kind="json",
    location="body",
    help="Raw JSON object merged into the request body (explicit flags override).",
)
ACK = b(
    "acknowledge", flag="--ack", help="Review digest previously returned with 409 review_required."
)
SHOW_SECRET = local(
    "show_secret",
    kind="flag",
    help="Reveal the one-time secret field in output. Never affects `og api`.",
)


def _body_cmd(
    name: str,
    method: str,
    path: str,
    description: str,
    *,
    path_options: tuple[OptionSpec, ...] = (),
    body_options: tuple[OptionSpec, ...] = (),
    query_options: tuple[OptionSpec, ...] = (),
    ack: bool = False,
    show_secret: bool = False,
    auth: bool = True,
    notes: str | None = None,
) -> CommandSpec:
    opts: list[OptionSpec] = [*path_options, *query_options]
    if method in {"POST", "PUT", "PATCH"}:
        opts.extend(body_options)
        if ack:
            opts.append(ACK)
        opts.append(BODY)
    if show_secret:
        opts.append(SHOW_SECRET)
    return CommandSpec(
        name=name,
        description=description,
        method=method,
        path=path,
        options=tuple(opts),
        auth=auth,
        mutating=method in {"POST", "PUT", "PATCH", "DELETE"},
        show_secret_option=show_secret,
        notes=notes,
    )


def _get_cmd(
    name: str,
    path: str,
    description: str,
    *,
    path_options: tuple[OptionSpec, ...] = (),
    query_options: tuple[OptionSpec, ...] = (),
    paginated: bool = False,
    auth: bool = True,
    response_kind: str = "json",
    mutating: bool = False,
    notes: str | None = None,
) -> CommandSpec:
    return CommandSpec(
        name=name,
        description=description,
        method="GET",
        path=path,
        options=(*path_options, *query_options),
        paginated=paginated,
        auth=auth,
        response_kind=response_kind,
        mutating=mutating,
        notes=notes,
    )


def _commands() -> list[CommandSpec]:
    cursor = q("cursor", help="Opaque cursor from a previous page's pagination.nextCursor.")
    limit = q("limit", kind="int", help="Page size (1-200, default 50).")

    specs: list[CommandSpec] = []

    # ── Auth / device login / sessions ──────────────────────────────────
    specs.extend(
        [
            CommandSpec(
                name="auth.login",
                description="Browser-approved device login; stores a personal token in the user-only profile.",
                special="auth_login",
                mutating=True,
                notes="The CLI never reads the master key. The user approves the printed code in a browser.",
                options=(
                    local("preset", help="Requested admin-key preset (default operator)."),
                    local("client_name", help="Label shown on the approval page and admin key."),
                    local(
                        "max_wait",
                        kind="float",
                        help="Maximum seconds to wait for approval.",
                        default=600.0,
                    ),
                ),
            ),
            CommandSpec(
                name="auth.logout",
                description="Remove the stored token for a profile (or all profiles).",
                special="auth_logout",
                mutating=True,
                options=(local("all", kind="flag", help="Clear all stored profiles."),),
            ),
            CommandSpec(
                name="auth.status",
                description="Show the active profile, URL and masked token status without contacting the API.",
                special="auth_status",
                auth=False,
            ),
            CommandSpec(
                name="auth.sessions.list",
                description="List dashboard sessions (GET /admin/v1/sessions).",
                method="GET",
                path="/admin/v1/sessions",
                paginated=True,
                options=(q("user_id", help="Filter by user id."), cursor, limit),
            ),
            CommandSpec(
                name="auth.sessions.revoke",
                description="Revoke a dashboard session (DELETE /admin/v1/sessions/{session_id}).",
                method="DELETE",
                path="/admin/v1/sessions/{session_id}",
                mutating=True,
                options=(p("session_id", help="Session id (ses_...)."),),
            ),
            CommandSpec(
                name="auth.sessions.create",
                description="Create a dashboard session (POST /admin/v1/sessions). Root key required for bootstrap.",
                method="POST",
                path="/admin/v1/sessions",
                mutating=True,
                options=(
                    b("user_id", help="Existing user id."),
                    b("email", help="User email (creates a bootstrap user if new)."),
                    b("name", help="User display name."),
                    b("role", help="Organisation role when creating a user (default owner)."),
                    b("ttl_hours", kind="int", help="Session lifetime in hours (1-720)."),
                    BODY,
                ),
            ),
            _get_cmd(
                "authz.get",
                "/admin/v1/authz",
                "Read the public scope/preset/role matrix (GET /admin/v1/authz).",
                auth=False,
            ),
        ]
    )

    # ── Workspaces ──────────────────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "workspaces.list",
                "/admin/v1/workspaces",
                "List workspaces (GET /admin/v1/workspaces).",
                query_options=(
                    q("status", help="active|paused|archived"),
                    q("purpose", help="project|team|app|environment|sandbox"),
                    q("slug", help="Exact slug."),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            _get_cmd(
                "workspaces.get",
                "/admin/v1/workspaces/{workspace_id}",
                "Get a workspace (GET /admin/v1/workspaces/{workspace_id}).",
                path_options=(p("workspace_id"),),
            ),
            _body_cmd(
                "workspaces.create",
                "POST",
                "/admin/v1/workspaces",
                "Create a workspace (POST /admin/v1/workspaces).",
                body_options=(
                    b("slug", required=True, help="Immutable slug."),
                    b("name", required=True, help="Display name."),
                    b("purpose", help="project|team|app|environment|sandbox."),
                    b("policy", kind="json", help="Workspace policy JSON object."),
                ),
            ),
            _body_cmd(
                "workspaces.update",
                "PATCH",
                "/admin/v1/workspaces/{workspace_id}",
                "Rename a workspace (PATCH /admin/v1/workspaces/{workspace_id}).",
                path_options=(p("workspace_id"),),
                body_options=(b("name", required=True, help="New display name."),),
            ),
            _body_cmd(
                "workspaces.pause",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/pause",
                "Pause a workspace; access-reducing and review-gated (POST /admin/v1/workspaces/{workspace_id}/pause).",
                path_options=(p("workspace_id"),),
                ack=True,
            ),
            _body_cmd(
                "workspaces.resume",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/resume",
                "Resume a paused workspace (POST /admin/v1/workspaces/{workspace_id}/resume).",
                path_options=(p("workspace_id"),),
            ),
            _body_cmd(
                "workspaces.archive",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/archive",
                "Archive a workspace after revoking live keys; review-gated (POST /admin/v1/workspaces/{workspace_id}/archive).",
                path_options=(p("workspace_id"),),
                ack=True,
            ),
            _body_cmd(
                "workspaces.restore",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/restore",
                "Restore an archived workspace (POST /admin/v1/workspaces/{workspace_id}/restore).",
                path_options=(p("workspace_id"),),
            ),
            _get_cmd(
                "workspaces.policy.get",
                "/admin/v1/workspaces/{workspace_id}/policy",
                "Get workspace policy (GET /admin/v1/workspaces/{workspace_id}/policy).",
                path_options=(p("workspace_id"),),
            ),
            _body_cmd(
                "workspaces.policy.update",
                "PUT",
                "/admin/v1/workspaces/{workspace_id}/policy",
                "Update workspace policy; reducing changes are review-gated (PUT /admin/v1/workspaces/{workspace_id}/policy).",
                path_options=(p("workspace_id"),),
                body_options=(
                    b(
                        "model_allowlist",
                        kind="csv",
                        help="Comma-separated model IDs; use null in --body to clear.",
                    ),
                    b("provider_allowlist", kind="csv", help="Comma-separated provider IDs."),
                    b("max_budget", kind="float", help="Maximum token budget."),
                    b("max_cost_usd", kind="float", help="Maximum USD cost."),
                    b("rpm_limit", kind="int", help="Requests per minute."),
                    b("tpm_limit", kind="int", help="Tokens per minute."),
                    b("max_key_lifetime_days", kind="int", help="Maximum key lifetime in days."),
                    b(
                        "remediation",
                        kind="json",
                        help='Remediation object, e.g. {"clamp_key_lifetime_days":7}.',
                    ),
                ),
                ack=True,
            ),
            _get_cmd(
                "workspaces.policy.export",
                "/admin/v1/workspaces/{workspace_id}/policy/export",
                "Export workspace policy YAML (GET /admin/v1/workspaces/{workspace_id}/policy/export).",
                path_options=(p("workspace_id"),),
                response_kind="text",
            ),
            _body_cmd(
                "workspaces.policy.apply",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/policy/apply",
                "Apply a policy YAML file; dashboard-session only (POST /admin/v1/workspaces/{workspace_id}/policy/apply).",
                path_options=(p("workspace_id"),),
                body_options=(
                    b(
                        "content",
                        kind="file",
                        flag="--file",
                        required=True,
                        help="Path to policy YAML (or JSON).",
                    ),
                    b("remediation", kind="json", help="Optional remediation object."),
                ),
                ack=True,
                notes="Requires a signed-in dashboard session (sess_...), not just a root/admin key.",
            ),
        ]
    )

    # ── Users, invites and roles ────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "users.list",
                "/admin/v1/users",
                "List users (GET /admin/v1/users).",
                query_options=(
                    q("email", help="Filter by email."),
                    q("status", help="active|disabled"),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            _get_cmd(
                "users.get",
                "/admin/v1/users/{user_id}",
                "Get a user (GET /admin/v1/users/{user_id}).",
                path_options=(p("user_id"),),
            ),
            _body_cmd(
                "users.create",
                "POST",
                "/admin/v1/users",
                "Create a user (POST /admin/v1/users).",
                body_options=(
                    b("email", required=True, help="User email."),
                    b("name", help="Display name."),
                ),
            ),
            _body_cmd(
                "users.update",
                "PATCH",
                "/admin/v1/users/{user_id}",
                "Update a user's name or status (PATCH /admin/v1/users/{user_id}).",
                path_options=(p("user_id"),),
                body_options=(
                    b("name", help="Display name."),
                    b("status", help="active|disabled."),
                ),
            ),
            _get_cmd(
                "users.roles.list",
                "/admin/v1/users/{user_id}/roles",
                "List role assignments for a user (GET /admin/v1/users/{user_id}/roles).",
                path_options=(p("user_id"),),
            ),
            _body_cmd(
                "users.roles.assign",
                "POST",
                "/admin/v1/users/{user_id}/roles",
                "Assign an org or workspace role (POST /admin/v1/users/{user_id}/roles).",
                path_options=(p("user_id"),),
                body_options=(
                    b("role", required=True, help="Org or workspace role."),
                    b("workspace_id", help="Omit for an org role."),
                    b("expires_at", help="Optional ISO-8601 expiry."),
                ),
            ),
            _get_cmd(
                "roles.assignments.list",
                "/admin/v1/role-assignments",
                "List role assignments (GET /admin/v1/role-assignments).",
                query_options=(
                    q("user_id"),
                    q("workspace_id"),
                    q("role"),
                    q("scope", help="org|workspace"),
                    q("active", kind="bool", help="true|false"),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            CommandSpec(
                name="roles.assignments.revoke",
                description="Revoke a role assignment (DELETE /admin/v1/role-assignments/{assignment_id}).",
                method="DELETE",
                path="/admin/v1/role-assignments/{assignment_id}",
                mutating=True,
                options=(p("assignment_id"),),
            ),
            _get_cmd(
                "invites.list",
                "/admin/v1/invites",
                "List invites (GET /admin/v1/invites).",
                query_options=(q("status", help="pending|accepted|revoked|expired"), cursor, limit),
                paginated=True,
            ),
            _body_cmd(
                "invites.create",
                "POST",
                "/admin/v1/invites",
                "Create an invite; token is shown once (POST /admin/v1/invites).",
                body_options=(
                    b("email", required=True, help="Invitee email."),
                    b("name", help="Invitee name."),
                    b("org_role", help="Organisation role."),
                    b("workspace_id", help="Workspace id."),
                    b("workspace_role", help="Workspace role."),
                    b("expires_at", help="ISO-8601 expiry."),
                ),
                show_secret=True,
            ),
            CommandSpec(
                name="invites.revoke",
                description="Revoke a pending invite (DELETE /admin/v1/invites/{invite_id}).",
                method="DELETE",
                path="/admin/v1/invites/{invite_id}",
                mutating=True,
                options=(p("invite_id"),),
            ),
            _body_cmd(
                "invites.accept",
                "POST",
                "/admin/v1/invites/accept",
                "Accept an invite token (POST /admin/v1/invites/accept).",
                body_options=(
                    b("token", required=True, help="Invite token."),
                    b("name", help="Display name."),
                ),
                auth=False,
                notes="Unauthenticated endpoint.",
            ),
        ]
    )

    # ── API keys ────────────────────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "keys.list",
                "/admin/v1/keys",
                "List API key metadata (GET /admin/v1/keys).",
                query_options=(
                    q("workspace_id"),
                    q("status", help="active|disabled|revoked|expired"),
                    q("kind", help="workspace|personal"),
                    q("owner_user_id"),
                    q("name", help="Case-insensitive name substring."),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            _get_cmd(
                "keys.get",
                "/admin/v1/keys/{key_id}",
                "Get API key metadata (GET /admin/v1/keys/{key_id}).",
                path_options=(p("key_id"),),
            ),
            _body_cmd(
                "keys.create",
                "POST",
                "/admin/v1/workspaces/{workspace_id}/keys",
                "Create an inference key; secret shown once (POST /admin/v1/workspaces/{workspace_id}/keys).",
                path_options=(p("workspace_id"),),
                body_options=(
                    b("name", required=True, help="Key name."),
                    b("kind", help="workspace|personal (default workspace)."),
                    b("owner_user_id", help="Owner user id for personal keys."),
                    b("models", kind="csv", help="Comma-separated model allow-list."),
                    b("expires_at", help="ISO-8601 expiry."),
                    b("lifetime_days", kind="int", help="Key lifetime in days."),
                    b("max_budget", kind="float", help="Token budget."),
                    b("max_cost_usd", kind="float", help="USD cost budget."),
                    b("rpm_limit", kind="int", help="Requests per minute."),
                    b("tpm_limit", kind="int", help="Tokens per minute."),
                    b(
                        "auto_rotate",
                        kind="bool",
                        help="Schedule automatic rotation via the rotate-due job.",
                    ),
                    b(
                        "rotation_interval_days",
                        kind="int",
                        help="Auto-rotation interval in days (default 30).",
                    ),
                ),
                show_secret=True,
                notes="Secret is masked unless --show-secret is passed.",
            ),
            _body_cmd(
                "keys.update",
                "PATCH",
                "/admin/v1/keys/{key_id}",
                "Update key metadata/limits; reducing changes are review-gated (PATCH /admin/v1/keys/{key_id}).",
                path_options=(p("key_id"),),
                body_options=(
                    b("name"),
                    b("models", kind="csv"),
                    b("expires_at"),
                    b("lifetime_days", kind="int"),
                    b("max_budget", kind="float"),
                    b("max_cost_usd", kind="float"),
                    b("rpm_limit", kind="int"),
                    b("tpm_limit", kind="int"),
                    b("auto_rotate", kind="bool"),
                    b("rotation_interval_days", kind="int"),
                ),
                ack=True,
            ),
            _body_cmd(
                "keys.rotate",
                "POST",
                "/admin/v1/keys/{key_id}/rotate",
                "Rotate key secret with bounded overlap; new secret shown once (POST /admin/v1/keys/{key_id}/rotate).",
                path_options=(p("key_id"),),
                body_options=(
                    b("expires_at", help="Optional new expiry."),
                    b("lifetime_days", kind="int", help="Optional new lifetime."),
                    b(
                        "grace_seconds",
                        kind="int",
                        help="Overlap window for the previous secret (default 86400; 0 = immediate cutover).",
                    ),
                ),
                ack=True,
                show_secret=True,
                notes="Secret is masked unless --show-secret is passed. Previous secret stays valid until grace expiry.",
            ),
            CommandSpec(
                name="keys.rotate-due",
                description="Rotate all auto_rotate keys whose schedule is due (POST /admin/v1/keys/rotate-due).",
                method="POST",
                path="/admin/v1/keys/rotate-due",
                mutating=True,
                show_secret_option=True,
                options=(BODY, SHOW_SECRET),
                notes="Secrets are returned once; run from a scheduler and store them. Secret masked unless --show-secret.",
            ),
            CommandSpec(
                name="keys.cleanup-grace",
                description="Prune expired rotation grace hashes (POST /admin/v1/keys/cleanup-grace).",
                method="POST",
                path="/admin/v1/keys/cleanup-grace",
                mutating=True,
                options=(BODY,),
            ),
            CommandSpec(
                name="keys.enable",
                description="Enable a disabled key (POST /admin/v1/keys/{key_id}/enable).",
                method="POST",
                path="/admin/v1/keys/{key_id}/enable",
                mutating=True,
                options=(p("key_id"), BODY),
            ),
            CommandSpec(
                name="keys.disable",
                description="Disable an active key (POST /admin/v1/keys/{key_id}/disable).",
                method="POST",
                path="/admin/v1/keys/{key_id}/disable",
                mutating=True,
                options=(p("key_id"), BODY),
            ),
            CommandSpec(
                name="keys.revoke",
                description="Revoke a key permanently (POST /admin/v1/keys/{key_id}/revoke).",
                method="POST",
                path="/admin/v1/keys/{key_id}/revoke",
                mutating=True,
                options=(p("key_id"), BODY),
            ),
        ]
    )

    # ── Admin keys ──────────────────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "admin-keys.list",
                "/admin/v1/admin-keys",
                "List admin keys (GET /admin/v1/admin-keys).",
                query_options=(
                    q("preset"),
                    q("status"),
                    q("workspace_id"),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            _get_cmd(
                "admin-keys.get",
                "/admin/v1/admin-keys/{admin_key_id}",
                "Get admin key metadata (GET /admin/v1/admin-keys/{admin_key_id}).",
                path_options=(p("admin_key_id"),),
            ),
            _body_cmd(
                "admin-keys.create",
                "POST",
                "/admin/v1/admin-keys",
                "Create an admin key; dashboard session required (POST /admin/v1/admin-keys).",
                body_options=(
                    b("name", required=True),
                    b(
                        "preset",
                        required=True,
                        help="admin|operator|viewer|finance|credential-admin|workspace-admin",
                    ),
                    b("scopes", kind="csv", help="Optional subset of preset scopes."),
                    b("workspace_id", help="Optional workspace scope."),
                    b("expires_at", help="ISO-8601 expiry."),
                ),
                show_secret=True,
                notes="Requires a dashboard session (sess_...). Secret masked unless --show-secret.",
            ),
            CommandSpec(
                name="admin-keys.rotate",
                description="Rotate an admin key with bounded overlap; dashboard session required (POST /admin/v1/admin-keys/{admin_key_id}/rotate).",
                method="POST",
                path="/admin/v1/admin-keys/{admin_key_id}/rotate",
                mutating=True,
                show_secret_option=True,
                options=(p("admin_key_id"), BODY, SHOW_SECRET),
                notes="Requires a dashboard session (sess_...). Secret masked unless --show-secret; optional grace_seconds in --body.",
            ),
            CommandSpec(
                name="admin-keys.revoke",
                description="Revoke an admin key; dashboard session required (POST /admin/v1/admin-keys/{admin_key_id}/revoke).",
                method="POST",
                path="/admin/v1/admin-keys/{admin_key_id}/revoke",
                mutating=True,
                options=(p("admin_key_id"), BODY),
                notes="Requires a dashboard session (sess_...).",
            ),
        ]
    )

    # ── Budgets and spend/usage ─────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "budgets.list",
                "/admin/v1/budgets",
                "List budgets with amounts (GET /admin/v1/budgets).",
                query_options=(q("workspace_id"),),
            ),
            _get_cmd(
                "budgets.get",
                "/admin/v1/budgets/{budget_id}",
                "Get a budget (GET /admin/v1/budgets/{budget_id}).",
                path_options=(p("budget_id"),),
            ),
            _body_cmd(
                "budgets.create",
                "POST",
                "/admin/v1/budgets",
                "Create a budget (POST /admin/v1/budgets).",
                body_options=(
                    b("id", help="Optional caller-supplied id."),
                    b("scope", required=True, help="key|person|model|workspace|organisation|group"),
                    b("target", help="Scope target id or *."),
                    b("scope_id", help="Alias for target."),
                    b("limit_usd", kind="float", required=True, help="Limit in USD."),
                    b("window", required=True, help="day|week|month|total"),
                    b("mode", help="refuse|alert (or use --on-limit)."),
                    b("on_limit", help="refuse|alert."),
                    b("unknown_price", help="deny|allow."),
                    b(
                        "thresholds",
                        kind="json",
                        help="JSON array of percentages, e.g. [50,80,100].",
                    ),
                    b("workspace_id"),
                    b("org_id"),
                    b("metadata", kind="json"),
                ),
            ),
            _body_cmd(
                "budgets.update",
                "PATCH",
                "/admin/v1/budgets/{budget_id}",
                "Update a budget (PATCH /admin/v1/budgets/{budget_id}).",
                path_options=(p("budget_id"),),
                body_options=(
                    b("limit_usd", kind="float"),
                    b("mode"),
                    b("on_limit"),
                    b("unknown_price"),
                    b("thresholds", kind="json"),
                    b("window"),
                    b("target"),
                    b("workspace_id"),
                    b("org_id"),
                ),
            ),
            CommandSpec(
                name="budgets.delete",
                description="Delete a budget (DELETE /admin/v1/budgets/{budget_id}).",
                method="DELETE",
                path="/admin/v1/budgets/{budget_id}",
                mutating=True,
                options=(p("budget_id"),),
            ),
            _get_cmd(
                "spend.report",
                "/admin/v1/spend",
                "Spend/usage ledger report (GET /admin/v1/spend).",
                query_options=(
                    q("key_id"),
                    q("person_id"),
                    q("model"),
                    q("workspace_id"),
                    q("org_id"),
                    q("since"),
                    q("until"),
                    q("limit", kind="int"),
                ),
            ),
            _get_cmd(
                "usage.report",
                "/admin/v1/spend",
                "Alias for spend.report (GET /admin/v1/spend).",
                query_options=(
                    q("key_id"),
                    q("person_id"),
                    q("model"),
                    q("workspace_id"),
                    q("org_id"),
                    q("since"),
                    q("until"),
                    q("limit", kind="int"),
                ),
            ),
            _body_cmd(
                "spend.reprice",
                "POST",
                "/admin/v1/spend/reprice",
                "Retroactively price unpriced spend (POST /admin/v1/spend/reprice).",
                body_options=(
                    b("model", required=True),
                    b("input_price_per_1k", kind="float", required=True),
                    b("output_price_per_1k", kind="float", required=True),
                ),
            ),
        ]
    )

    # ── Alerts, channels and deliveries ─────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "alerts.list",
                "/admin/v1/alerts",
                "List visible alerts (GET /admin/v1/alerts).",
                query_options=(
                    qflag("unread_only", help="Only unread alerts."),
                    qflag("unread", help="Alias for --unread-only."),
                    q("limit", kind="int"),
                ),
            ),
            _get_cmd(
                "alerts.unread-count",
                "/admin/v1/alerts/unread-count",
                "Unread alert count (GET /admin/v1/alerts/unread-count).",
            ),
            CommandSpec(
                name="alerts.read",
                description="Mark an alert read (POST /admin/v1/alerts/{alert_id}/read).",
                method="POST",
                path="/admin/v1/alerts/{alert_id}/read",
                mutating=True,
                options=(p("alert_id"), BODY),
            ),
            CommandSpec(
                name="alerts.read-all",
                description="Mark all visible alerts read (POST /admin/v1/alerts/read-all).",
                method="POST",
                path="/admin/v1/alerts/read-all",
                mutating=True,
                options=(BODY,),
            ),
            CommandSpec(
                name="alerts.evaluate",
                description="Evaluate budgets and process due deliveries (POST /admin/v1/alerts/evaluate).",
                method="POST",
                path="/admin/v1/alerts/evaluate",
                mutating=True,
                options=(BODY,),
            ),
            _body_cmd(
                "alerts.test-send",
                "POST",
                "/admin/v1/alerts/test-send",
                "Send a test alert (POST /admin/v1/alerts/test-send).",
                body_options=(
                    b("kind", help="email|slack|slack_app"),
                    b("channel_id"),
                    b("channel"),
                    b("to"),
                    b("email"),
                    b("recipient"),
                    b("webhook_url"),
                    b("url"),
                ),
            ),
            _get_cmd(
                "alert-channels.list",
                "/admin/v1/alert-channels",
                "List alert channels with secrets redacted (GET /admin/v1/alert-channels).",
            ),
            _get_cmd(
                "alert-channels.get",
                "/admin/v1/alert-channels/{channel_id}",
                "Get an alert channel (GET /admin/v1/alert-channels/{channel_id}).",
                path_options=(p("channel_id"),),
            ),
            _body_cmd(
                "alert-channels.create",
                "POST",
                "/admin/v1/alert-channels",
                "Create an alert channel (POST /admin/v1/alert-channels).",
                body_options=(
                    b("name", required=True),
                    b("kind", required=True, help="email|slack|slack_app"),
                    b("config", kind="json"),
                    b("to"),
                    b("email"),
                    b("webhook_url"),
                    b("url"),
                    b("channel"),
                    b("recipient_role"),
                    b("workspace_id"),
                    b("org_id"),
                    b("id"),
                ),
            ),
            _body_cmd(
                "alert-channels.update",
                "PATCH",
                "/admin/v1/alert-channels/{channel_id}",
                "Update an alert channel (PATCH /admin/v1/alert-channels/{channel_id}).",
                path_options=(p("channel_id"),),
                body_options=(
                    b("name"),
                    b("config", kind="json"),
                    b("recipient_role"),
                    b("workspace_id"),
                    b("org_id"),
                ),
            ),
            CommandSpec(
                name="alert-channels.delete",
                description="Delete an alert channel (DELETE /admin/v1/alert-channels/{channel_id}).",
                method="DELETE",
                path="/admin/v1/alert-channels/{channel_id}",
                mutating=True,
                options=(p("channel_id"),),
            ),
            CommandSpec(
                name="alert-channels.test",
                description="Test a stored alert channel (POST /admin/v1/alert-channels/{channel_id}/test).",
                method="POST",
                path="/admin/v1/alert-channels/{channel_id}/test",
                mutating=True,
                options=(p("channel_id"), BODY),
            ),
            _get_cmd(
                "alert-deliveries.list",
                "/admin/v1/alert-deliveries",
                "List alert deliveries (GET /admin/v1/alert-deliveries).",
                query_options=(
                    q("alert_id"),
                    q("status", help="pending|sent|failed"),
                    q("limit", kind="int"),
                ),
            ),
            CommandSpec(
                name="alert-deliveries.process",
                description="Process due or forced alert deliveries (POST /admin/v1/alert-deliveries/process).",
                method="POST",
                path="/admin/v1/alert-deliveries/process",
                mutating=True,
                options=(qflag("force", help="Force processing due retries."), BODY),
            ),
            CommandSpec(
                name="alert-deliveries.retry",
                description="Retry one alert delivery (POST /admin/v1/alert-deliveries/{delivery_id}/retry).",
                method="POST",
                path="/admin/v1/alert-deliveries/{delivery_id}/retry",
                mutating=True,
                options=(p("delivery_id"), BODY),
            ),
        ]
    )

    # ── Providers / credentials / key pools ─────────────────────────────
    provider_secret_opts = (
        b("name", help="Credential name (required for create)."),
        b("provider", required=True, help="Provider id, e.g. openai."),
        b("kind", help="key|companion|bearer-token|slot."),
        b("value", help="Credential value (prefer --value-env to avoid argv)."),
        local(
            "value_env",
            help="Read the credential value from this environment variable without printing it.",
            metavar="VAR",
        ),
        b("companion", kind="json", help="Companion settings JSON object."),
    )
    specs.extend(
        [
            _get_cmd(
                "providers.list",
                "/admin/v1/provider-credentials",
                "List provider credential summaries and provider specs (GET /admin/v1/provider-credentials).",
            ),
            _get_cmd(
                "providers.credentials.list",
                "/admin/v1/provider-credentials",
                "List provider credentials (GET /admin/v1/provider-credentials).",
            ),
            _get_cmd(
                "providers.credentials.get",
                "/admin/v1/provider-credentials/{name}",
                "Get a provider credential summary (GET /admin/v1/provider-credentials/{name}).",
                path_options=(p("name"),),
            ),
            _body_cmd(
                "providers.credentials.create",
                "POST",
                "/admin/v1/provider-credentials",
                "Save a provider credential (POST /admin/v1/provider-credentials).",
                body_options=provider_secret_opts,
                notes="Responses are secret-free. Use --value-env to avoid putting keys in shell history.",
            ),
            _body_cmd(
                "providers.credentials.update",
                "PUT",
                "/admin/v1/provider-credentials/{name}",
                "Upsert a provider credential by name (PUT /admin/v1/provider-credentials/{name}).",
                path_options=(p("name"),),
                body_options=tuple(o for o in provider_secret_opts if o.name != "name"),
            ),
            _body_cmd(
                "providers.credentials.reseal",
                "POST",
                "/admin/v1/provider-credentials/reseal",
                "Re-encrypt stored provider credentials to the current AEAD envelope/KEK (POST /admin/v1/provider-credentials/reseal).",
                body_options=(
                    b(
                        "force",
                        kind="bool",
                        help="Re-encrypt all records, including ones already on the current format/KEK.",
                    ),
                ),
                notes="Use after configuring CREDENTIAL_KEK_FILE_PREVIOUS / CREDENTIAL_KMS_KEY_ID_PREVIOUS for KEK rotation.",
            ),
            CommandSpec(
                name="providers.credentials.delete",
                description="Delete a stored provider credential (DELETE /admin/v1/provider-credentials/{name}).",
                method="DELETE",
                path="/admin/v1/provider-credentials/{name}",
                mutating=True,
                options=(p("name"),),
            ),
            _get_cmd(
                "providers.key-pools.list",
                "/admin/v1/provider-key-pools",
                "List provider key-pool health snapshots (GET /admin/v1/provider-key-pools).",
                query_options=(q("workspace_id"),),
            ),
            _get_cmd(
                "providers.workload-identities.list",
                "/admin/v1/workload-identities",
                "List workload identity principals (GET /admin/v1/workload-identities).",
            ),
        ]
    )

    # ── Models, pricing, limits ─────────────────────────────────────────
    model_query = (qflag("include_unavailable", help="Include unavailable/disabled models."),)
    specs.extend(
        [
            _get_cmd(
                "models.list",
                "/admin/v1/models",
                "List catalogue models, routes and pricing (GET /admin/v1/models).",
                query_options=model_query,
            ),
            _get_cmd(
                "models.get",
                "/admin/v1/models/{model_id}",
                "Get one catalogue model with pricing and routes (GET /admin/v1/models/{model_id}).",
                path_options=(p("model_id"),),
            ),
            _get_cmd(
                "pricing.list",
                "/admin/v1/models",
                "List model pricing alongside routes (GET /admin/v1/models).",
                query_options=model_query,
            ),
            _get_cmd(
                "pricing.get",
                "/admin/v1/models/{model_id}",
                "Get one model's pricing (GET /admin/v1/models/{model_id}).",
                path_options=(p("model_id"),),
            ),
            _body_cmd(
                "pricing.reprice",
                "POST",
                "/admin/v1/spend/reprice",
                "Reprice unpriced model spend (POST /admin/v1/spend/reprice).",
                body_options=(
                    b("model", required=True),
                    b("input_price_per_1k", kind="float", required=True),
                    b("output_price_per_1k", kind="float", required=True),
                ),
            ),
            _get_cmd(
                "limits.get",
                "/v1/limits",
                "Show budgets and rate limits reaching the calling key (GET /v1/limits).",
                notes="Inference/root key endpoint: use an inference key or root key via OG_TOKEN for one-off runs.",
            ),
        ]
    )

    # ── Strategies and routers ──────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "strategies.list",
                "/admin/v1/strategies",
                "List routing strategies (GET /admin/v1/strategies).",
            ),
            _get_cmd(
                "strategies.get",
                "/admin/v1/strategies/{strategy_id}",
                "Get a routing strategy (GET /admin/v1/strategies/{strategy_id}).",
                path_options=(p("strategy_id"),),
            ),
            _body_cmd(
                "strategies.create",
                "POST",
                "/admin/v1/strategies",
                "Create a routing strategy (POST /admin/v1/strategies).",
                notes="Pass the strategy document as --body JSON.",
            ),
            _body_cmd(
                "strategies.update",
                "PUT",
                "/admin/v1/strategies/{strategy_id}",
                "Update a routing strategy (PUT /admin/v1/strategies/{strategy_id}).",
                path_options=(p("strategy_id"),),
                notes="Pass the strategy document as --body JSON.",
            ),
            CommandSpec(
                name="strategies.delete",
                description="Delete a routing strategy (DELETE /admin/v1/strategies/{strategy_id}).",
                method="DELETE",
                path="/admin/v1/strategies/{strategy_id}",
                mutating=True,
                options=(p("strategy_id"),),
            ),
            _get_cmd(
                "routers.list",
                "/admin/v1/routers",
                "List router model definitions (GET /admin/v1/routers).",
            ),
            _get_cmd(
                "routers.get",
                "/admin/v1/routers/{router_id}",
                "Get a router definition (GET /admin/v1/routers/{router_id}).",
                path_options=(p("router_id"),),
            ),
            _body_cmd(
                "routers.create",
                "POST",
                "/admin/v1/routers",
                "Create a router definition (POST /admin/v1/routers).",
                notes="Pass the router document as --body JSON.",
            ),
            _body_cmd(
                "routers.update",
                "PUT",
                "/admin/v1/routers/{router_id}",
                "Update a router definition (PUT /admin/v1/routers/{router_id}).",
                path_options=(p("router_id"),),
                notes="Pass the router document as --body JSON.",
            ),
            CommandSpec(
                name="routers.delete",
                description="Delete a router definition (DELETE /admin/v1/routers/{router_id}).",
                method="DELETE",
                path="/admin/v1/routers/{router_id}",
                mutating=True,
                options=(p("router_id"),),
            ),
            _get_cmd(
                "routers.explain",
                "/admin/v1/routers/{router_id}/explain",
                "Explain routing for a router request (GET /admin/v1/routers/{router_id}/explain).",
                path_options=(p("router_id"),),
            ),
            _body_cmd(
                "routers.explain.request",
                "POST",
                "/admin/v1/routers/{router_id}/explain",
                "Explain routing for a candidate request body (POST /admin/v1/routers/{router_id}/explain).",
                path_options=(p("router_id"),),
                body_options=(
                    b("request", kind="json", help="Candidate request body."),
                    b("provider_allow", kind="csv"),
                    b("provider_order", kind="csv"),
                    b("dialect", help="openai|anthropic|gemini|responses"),
                ),
            ),
        ]
    )

    # ── Observability and audit ─────────────────────────────────────────
    specs.extend(
        [
            _get_cmd(
                "observability.status",
                "/observability/status",
                "Observability/trace/export/audit status (GET /observability/status).",
                auth=False,
            ),
            _get_cmd(
                "observability.traces.list",
                "/observability/traces",
                "List recent request traces (GET /observability/traces).",
                query_options=(
                    q("limit", kind="int"),
                    q("session_id"),
                    q("project"),
                    q("model"),
                    q("outcome"),
                    q("status_code", kind="int"),
                ),
            ),
            _get_cmd(
                "observability.traces.get",
                "/observability/traces/{request_id}",
                "Get one request trace (GET /observability/traces/{request_id}).",
                path_options=(p("request_id"),),
            ),
            _get_cmd(
                "observability.sessions.get",
                "/observability/sessions/{session_id}",
                "Get all traces for a session (GET /observability/sessions/{session_id}).",
                path_options=(p("session_id"),),
                query_options=(q("limit", kind="int"),),
            ),
            _body_cmd(
                "observability.recording.set",
                "POST",
                "/observability/trace-recording",
                "Toggle runtime trace recording (POST /observability/trace-recording).",
                body_options=(b("enabled", kind="bool", required=True, help="true|false"),),
            ),
            _get_cmd(
                "audit.events",
                "/admin/v1/audit-events",
                "List control-plane audit events (GET /admin/v1/audit-events).",
                query_options=(
                    q("action"),
                    q("target_type"),
                    q("target_id"),
                    q("actor_id"),
                    cursor,
                    limit,
                ),
                paginated=True,
            ),
            _get_cmd(
                "audit.log",
                "/admin/v1/audit",
                "List control-plane and auth audit log entries (GET /admin/v1/audit).",
                query_options=(
                    q("limit", kind="int"),
                    q("actor"),
                    q("action"),
                    q("target"),
                ),
            ),
        ]
    )

    # ── Meta / local helpers ────────────────────────────────────────────
    specs.extend(
        [
            CommandSpec(
                name="guide",
                description="Print the agent onboarding guide and safe credential workflow.",
                special="guide",
                auth=False,
                response_kind="local",
            ),
            CommandSpec(
                name="schema",
                description="Print the full versioned command schema.",
                special="schema",
                auth=False,
                response_kind="local",
                options=(local("command", help="Filter to one dotted command name."),),
            ),
            CommandSpec(
                name="doctor",
                description="Check profile, URL security, connectivity and authentication.",
                special="doctor",
                auth=False,
                response_kind="local",
                options=(local("skip_auth", kind="flag", help="Only check /health, not auth."),),
            ),
            CommandSpec(
                name="version",
                description="Print CLI and API schema versions.",
                special="version",
                auth=False,
                response_kind="local",
            ),
            CommandSpec(
                name="gateway.run",
                description="Start the gateway server; use --env-file to load secrets without printing them.",
                special="gateway_run",
                auth=False,
                response_kind="local",
                options=(
                    local("host", help="Bind host (default from settings)."),
                    local("port", kind="int", help="Bind port (default from settings)."),
                    local("workers", kind="int", help="Worker processes."),
                    local("reload", kind="flag", help="Enable auto-reload (dev only)."),
                    local(
                        "env_file",
                        help="Load environment variables from this file before start.",
                        metavar="PATH",
                    ),
                ),
            ),
            CommandSpec(
                name="api",
                description="Call any management endpoint with fail-closed secret masking.",
                special="api",
                auth=True,
                response_kind="local",
                options=(
                    OptionSpec(
                        name="method",
                        flag=None,
                        kind="str",
                        location="local",
                        help="HTTP method (GET, POST, PUT, PATCH, DELETE).",
                        required=True,
                        metavar="METHOD",
                    ),
                    OptionSpec(
                        name="path",
                        flag=None,
                        kind="str",
                        location="local",
                        help="Absolute in-gateway path starting with / (for example /admin/v1/keys).",
                        required=True,
                        metavar="PATH",
                    ),
                    local("body", kind="json", help="JSON request body."),
                    local(
                        "body_file",
                        kind="file",
                        help="Read JSON request body from file.",
                        metavar="PATH",
                    ),
                    local(
                        "query",
                        kind="append",
                        help="Query key=value (repeatable).",
                        metavar="KEY=VALUE",
                    ),
                    local("anonymous", kind="flag", help="Do not send the profile/env token."),
                ),
            ),
            CommandSpec(
                name="start",
                description="Alias for gateway.run.",
                special="gateway_run",
                auth=False,
                response_kind="local",
                options=(
                    local("host", help="Bind host."),
                    local("port", kind="int", help="Bind port."),
                    local("workers", kind="int", help="Worker processes."),
                    local("reload", kind="flag", help="Enable auto-reload (dev only)."),
                    local(
                        "env_file",
                        help="Load environment variables from this file.",
                        metavar="PATH",
                    ),
                ),
            ),
        ]
    )
    return specs


COMMANDS: dict[str, CommandSpec] = {spec.name: spec for spec in _commands()}
