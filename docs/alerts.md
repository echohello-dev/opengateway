# Budget alerts and delivery channels

Budget alerts warn operators as spend approaches a limit. They are defined
in ADR-008 and work alongside [budgets.md](budgets.md).

## Threshold crossing rules

- Each budget uses its configured `thresholds` percentages (default
  `50,80,100`, override globally with `ALERT_THRESHOLDS=50,80,100`).
- Crossing multiple thresholds in one evaluation groups them into a single
  alert containing every newly crossed threshold and the highest one.
- A threshold alerts **once per threshold per period** (`day`, `week`,
  `month`, `total`). Raising a limit keeps previously reported thresholds
  reported, so only thresholds beyond those reported earlier can alert in
  the same period.
- Lowering a limit re-alerts the crossed thresholds once at the new lower
  limit to reflect the increased severity.
- Alert-only (`on_limit: alert`) and refusing budgets both generate alerts.
  Alert-only budgets never refuse and never appear in budget headers.
- Evaluation runs on every settled spend and on a periodic background tick
  (`ALERT_EVAL_INTERVAL_SECONDS`, default 15s). `POST
  /admin/v1/alerts/evaluate` triggers an evaluation on demand.

Alerts older than `ALERT_RETENTION_DAYS` (default 180) are deleted. Alerts
older than `ALERT_READ_AFTER_DAYS` (default 30) are treated as read for
unread counts and inbox state without mutating stored read rows.

## Inbox and read state

`GET /v1/alerts` (any authenticated key) and `/admin/v1/alerts` (admin
keys) return alerts visible to the calling actor with `read`, `unread` and
`amounts_visible`. Read state is per actor: marking an alert read for one
key does not mark it for another.

| Endpoint | Purpose |
|---|---|
| `GET /v1/alerts?unread_only=true&limit=100` | Alert inbox (also `unread=true`). |
| `GET /v1/alerts/unread-count` | Unread visible alert count. |
| `POST /v1/alerts/{id}/read` | Mark one alert read for the caller. |
| `POST /v1/alerts/read-all` | Mark all visible unread alerts read. |
| `POST /admin/v1/alerts/evaluate` | Evaluate budgets and process due deliveries. |

### Visibility matrix

| Actor role | Alerts visible | Amounts |
|---|---|---|
| `owner`, `admin`, `finance` | All alerts in their organisation (all when unscoped). | Visible. |
| `workspace_admin` | Alerts in their workspace and their own key/person alerts; never organisation-scoped alerts. | Visible. |
| `workspace_developer`, `member` | Only key/person alerts targeting the actor. | Visible. |
| `viewer`, `workspace_viewer` | Org/workspace alerts within their scope. | Redacted (`amounts_visible: false`). |

Admin/root keys default to the `admin` role. Control-plane admin keys map
their preset to alert roles (`finance` -> finance, `viewer` -> viewer,
`workspace-admin` -> workspace_admin, `operator`/`admin` -> admin) and
workspace-scoped credentials only see alerts in their workspace. Alerts
without a `workspace_id`/`org_id` (for example unqualified key/person budget
alerts) are hidden from scoped principals by default. Alert-delivery list
and retry endpoints enforce the same workspace boundary; cross-workspace
retry requests return `404 not_found`.
Control-plane dashboard sessions map active organisation roles (`owner`,
`admin`, `viewer`, `member`). Sessions with no organisation role map to their
workspace roles (`workspace_admin`, `workspace_developer`,
`workspace_viewer`) and never default to `admin`; `workspace_viewer` sees
metadata only for its own workspace and never organisation-scoped alerts.
Inference keys inherit their owning user's active organisation/workspace role
from the control-plane key lookup; otherwise non-admin virtual-key rows may
carry a `role` column or default to `workspace_developer`.

## Delivery channels and environment

Configure transport through environment variables or stored channel
records. Secrets are never returned after creation: channel responses omit
`webhook_url`, `bot_token`, passwords and tokens and expose only
`has_secrets`.

| Variable | Default | Description |
|---|---|---|
| `SMTP_HOST` | unset | SMTP relay host. |
| `SMTP_PORT` | `587` | SMTP port (`1025` for Mailpit). |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | unset | Optional SMTP auth. |
| `SMTP_USE_TLS` | `true` | Require STARTTLS before login/send; failures abort without downgrading to plaintext. |
| `SMTP_SSL` | `false` | Use implicit TLS (`SMTP_SSL`, e.g. port 465) instead of STARTTLS. |
| `SMTP_FROM` | `opengateway@localhost` | Sender address. |
| `ALERT_EMAIL_TO` | unset | Comma-separated default email recipients (creates an implicit env email channel). |
| `SLACK_WEBHOOK_URL` | unset | Incoming webhook URL (implicit env Slack channel). |
| `SLACK_BOT_TOKEN` / `SLACK_CHANNEL` | unset | Optional Slack app delivery via `chat.postMessage`. |
| `ALERT_DELIVERY_MAX_ATTEMPTS` | `10` | Maximum attempts per delivery. |
| `ALERT_DELIVERY_WINDOW_HOURS` | `24` | Retry window from delivery creation. |
| `ALERT_DELIVERY_BACKOFF_SECONDS` | `1` | Base for exponential backoff, capped at 3600s. |
| `ALERT_MAX_CONNECTIONS` | `4` | Cap on concurrent SMTP/Slack connections. |
| `ALERT_TEST_SEND_COOLDOWN_SECONDS` | `30` | Per-actor/per-kind test-send cooldown. |
| `ALERT_WEBHOOK_ALLOWED_HOSTS` | _(empty)_ | Additional allowlisted webhook hostnames beyond `hooks.slack.com` (HTTPS only). |
| `ALERT_ALLOW_PRIVATE_WEBHOOKS` | `false` | Explicit local/test override for private/loopback webhook sinks. |

Each channel record has a `recipient_role`, optional `workspace_id` and
`org_id`. Before delivery, each recipient is evaluated with the visibility
matrix above: recipients who cannot see the alert are skipped, and
recipients without amount access receive a redacted message. Email
channels accept `to` (string/list) or `recipients` (list of addresses or
`{"address", "role", ...}` objects).

Channel administration is scope-aware: workspace-scoped principals may only
create/update channels in their own workspace(s), cannot create org-wide
channels (`workspace_id: null`), and cannot assign `admin`/`owner`/`finance`
to workspace-scoped channels (default is `workspace_viewer`). Channel
workspace/org scope is immutable after creation and duplicate caller-chosen
`channel_id`s are rejected. Channel summaries use an allowlist of non-secret
fields per channel kind and recursively omit nested secret keys (for example
`headers.Authorization`, `password`, `token`), reporting `has_secrets: true`.

### Webhook destination security

Outbound alert webhooks are validated on channel create/update, test send and
every delivery attempt. By default the URL must use HTTPS, target
`hooks.slack.com` (or a host in `ALERT_WEBHOOK_ALLOWED_HOSTS`), and resolve
only to globally routable addresses. Loopback, private, link-local, metadata
(`169.254.169.254`), CGNAT, multicast and reserved ranges are refused. The
validated IP is pinned for the outbound connection to prevent DNS rebinding,
and redirects are not followed. Workspace-scoped principals cannot test-send
arbitrary URLs; they must use a stored channel. Channel secrets
(`webhook_url`, `bot_token`, passwords and token-like fields, including nested
secret values) are encrypted at rest with the credential KEK (or a key
derived from `ROOT_KEY` when no KEK is configured).

### Local test sinks

Local test sinks require the explicit `ALERT_ALLOW_PRIVATE_WEBHOOKS=1`
override. Use a Mailpit-style SMTP sink on `127.0.0.1:1025` and a webhook
stub:

```bash
ALERT_ALLOW_PRIVATE_WEBHOOKS=1 \
SMTP_HOST=127.0.0.1 SMTP_PORT=1025 SMTP_USE_TLS=false \
ALERT_EMAIL_TO=ops@example.com SLACK_WEBHOOK_URL=http://127.0.0.1:9101/hook
```

```bash
curl -X POST http://localhost:8080/admin/v1/alerts/test-send \
  -H "Authorization: Bearer $ROOT_KEY" -H 'content-type: application/json' \
  -d '{"kind":"email","to":"ops@example.com"}'

curl -X POST http://localhost:8080/admin/v1/alerts/test-send \
  -H "Authorization: Bearer $ROOT_KEY" -H 'content-type: application/json' \
  -d '{"kind":"slack","webhook_url":"http://127.0.0.1:9101/hook"}'
```

Test sends are rate limited per actor and channel kind
(`429 rate_limited` with `retry-after`). `POST
/admin/v1/alert-channels/{id}/test` tests a stored channel without
returning its secrets.

## Delivery log and retries

Every attempt is visible in `GET /admin/v1/alert-deliveries` with
`status` (`pending`/`sent`/`failed`), `attempts`, `last_error`,
`next_attempt_at`, `sent_at`, recipient role and whether the payload was
redacted. Failed deliveries back off exponentially and are retried by the
periodic worker and on evaluation until they reach
`ALERT_DELIVERY_MAX_ATTEMPTS` or the 24-hour retry window expires
(`next_attempt_at` becomes `null`). `POST
/admin/v1/alert-deliveries/process?force=true` processes due or forced
retries; `POST /admin/v1/alert-deliveries/{id}/retry` retries one delivery.

## Minimal admin channel endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/admin/v1/alert-channels` | List channels with secrets redacted. |
| `POST` | `/admin/v1/alert-channels` | Create `email`, `slack` or `slack_app` channel. |
| `GET/PATCH/DELETE` | `/admin/v1/alert-channels/{id}` | Inspect, update or delete. |
| `POST` | `/admin/v1/alert-channels/{id}/test` | Test a stored channel. |
| `POST` | `/admin/v1/alerts/test-send` | Test-send (`kind`, `to`/`webhook_url` or `channel_id`). |
| `GET` | `/admin/v1/alert-deliveries` | Delivery history and failure log. |
| `POST` | `/admin/v1/alert-deliveries/process` | Process due retries (`force=true`). |

Full workspace/role management and review workflow are out of scope here
and tracked in #138/#139.
