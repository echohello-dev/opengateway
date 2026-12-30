# Guardrails

OpenGateway ships a minimal **deterministic** guardrail pipeline for model
input and output. It runs locally without external calls, uses built-in
plugins (no arbitrary code loading), and fails closed by default.

This is intentionally not a clone of hosted guardrail suites: there are no
LLM-judge, moderation-service or ML PII providers, and third-party plugin
loading is not implemented. See [capabilities.md](capabilities.md).

## Rules

A rule is a JSON object:

```json
{
  "id": "redact-api-keys",
  "stage": "input",
  "plugin": "redact_patterns",
  "mode": "modify",
  "config": {
    "patterns": ["sk-live-[A-Za-z0-9]+"],
    "replacement": "[REDACTED]",
    "case_sensitive": true
  },
  "workspaces": ["ws_team_a"],
  "models": ["openai/*", "local-*"],
  "fail_closed": true
}
```

| Field | Values | Notes |
|---|---|---|
| `id` | 1–64 chars `[A-Za-z0-9._-]` | Unique rule id |
| `stage` | `input` or `output` | Input inspects full request before dispatch; output inspects response text |
| `plugin` | `deny_terms`, `regex_deny`, `redact_patterns`, `max_chars` | Built-in deterministic plugins only |
| `mode` | `observe`, `deny`, `modify` | `modify` requires a modifying plugin (`redact_patterns`, `max_chars`) |
| `config` | Plugin-specific object | See below |
| `workspaces` | list of workspace IDs or glob patterns | Empty = all workspaces |
| `models` | list of model IDs or glob patterns | Empty = all models |
| `fail_closed` | boolean, default `true` | Plugin/config evaluation errors block the request when true |

### Built-in plugins

| Plugin | Config | Modes | Behaviour |
|---|---|---|---|
| `deny_terms` | `{"terms": ["..."], "case_sensitive": false}` | `observe`, `deny` | Matches literal terms in request/response text |
| `regex_deny` | `{"patterns": ["regex"], "case_sensitive": true}` | `observe`, `deny` | Matches regular expressions |
| `redact_patterns` | `{"patterns": ["regex"], "replacement": "[REDACTED]", "case_sensitive": true}` | `observe`, `deny`, `modify` | Rewrites matched text; `observe` reports only, `deny` blocks on match |
| `max_chars` | `{"max_chars": 2000}` | `observe`, `deny`, `modify` | Measures combined text length; `modify` truncates to the budget |

Text extraction covers message string content, text content parts
(`text`/`input_text`/`output_text`/reasoning parts) and tool-call
`function.arguments`. Input runs after dialect translation on the canonical
message list; output runs on the canonical chat envelope before dialect
translation.

### Execution modes

- Rules run in configured order (`sequential`, default).
- `GUARDRAIL_EXECUTION=parallel` evaluates matched `observe`/`deny` rules in
  a small thread pool and combines findings in configured order. If any
  matched rule uses `modify`, execution falls back to sequential so rewrites
  stay deterministic.
- A `deny` match (or a fail-closed plugin error) raises
  `403 guardrail_blocked` before dispatch for input rules, or as a normal
  error for non-streaming output; streaming output emits the dialect's
  in-stream error event and terminates the stream.
- `observe` records a finding without changing the payload.
- `modify` rewrites the payload. Findings include rule id, plugin, stage,
  mode, action and a short non-content detail.

## Configuration

Rules are declared with `GUARDRAILS_JSON` (JSON array of rule objects):

```bash
export GUARDRAILS_JSON='[
  {"id":"in-deny","stage":"input","plugin":"deny_terms","mode":"deny",
   "config":{"terms":["project forbidden"],"case_sensitive":false}},
  {"id":"out-redact","stage":"output","plugin":"redact_patterns","mode":"modify",
   "config":{"patterns":["sk-live-[A-Za-z0-9]+"],"replacement":"[REDACTED]"}}
]'
export GUARDRAIL_EXECUTION=sequential
```

Invalid rule configuration fails startup validation (and admin writes).
`GUARDRAIL_EXECUTION` accepts `sequential` (default) or `parallel`.

### Admin API

Rules can also be managed at runtime under `/admin/v1/guardrails`:

| Method | Path | Behaviour |
|---|---|---|
| `GET` | `/admin/v1/guardrails` | List effective rules, `source` (`config`/`runtime`) and execution mode |
| `GET` | `/admin/v1/guardrails/{id}` | Fetch one rule |
| `POST` | `/admin/v1/guardrails` | Create a runtime rule (duplicate id rejected) |
| `PUT` | `/admin/v1/guardrails/{id}` | Replace/create a runtime rule |
| `PATCH` | `/admin/v1/guardrails/{id}` | Merge fields into an effective rule and store runtime override |
| `DELETE` | `/admin/v1/guardrails/{id}` | Delete a runtime rule; config-backed rules must be removed from `GUARDRAILS_JSON` |

Reads require `policies:read`; writes require `policies:write`. Runtime rules
are **process-local** and reset on restart; use `GUARDRAILS_JSON` for
replica-consistent configuration. Every admin mutation is audited.

## Streaming output limitation

Input rules always inspect the complete request before any upstream call.
Output rules on streaming responses run **per upstream SSE chunk**:

- `modify` rules rewrite the `delta.content` / tool argument text in each
  chunk before it is forwarded (and before trace/dialect translation).
- `deny` rules emit the dialect error event and stop the stream.
- A pattern or term that spans two chunks is **not** detected. If you need
  whole-message output inspection for streams, use a non-streaming request or
  an external buffering proxy.

Non-streaming responses are inspected as a complete envelope.

## Trace and audit integration

- Trace records include `guardrails: [{rule_id, plugin, stage, mode, action,
  detail?}]` without captured content. A blocked request finishes with
  `error_code: guardrail_blocked`.
- Audit events `guardrail.enforced` (observe/modify) and `guardrail.blocked`
  (deny/fail-closed error) record actor/key id, model target, workspace and
  request id, never the model content.
- Trial/mismatch diagnostics can be exercised with `mode: observe` before
  switching to `deny` or `modify`.
