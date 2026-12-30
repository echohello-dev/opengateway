# ADR-010: Privacy-first observability, traces and OpenTelemetry

**Status:** Proposed

**Date:** 2026-12-30

**Author:** OpenGateway maintainers

---

## Context

OpenGateway exposes Prometheus metrics, structured logs and request IDs, but
does not record per-request traces or a control-plane audit log. Operators
debugging failures or unexpected spend need request-level detail; storing
prompt/response text by default creates privacy and retention risk. Traces
also need to reach existing observability stacks without blocking or
degrading model traffic.

## Decision

1. **Metadata recorded by default** for every request: model, provider, key,
   workspace, timings, token counts, cost, error codes, tool names, tags and
   session. Prompt/response/tool text is recorded only when the gateway
   enables text capture in its environment **and** the request opts in with a
   header (`x-og-trace-text: true`).
2. **Per-request opt-out** (`x-og-trace: false`) disables all recording and
   export, including metadata, once authenticated. A global env kill switch
   disables recording; a dashboard toggle can only re-enable when env has not
   pinned it.
3. **Sessions and search:** group requests by trajectory/session header,
   tags and project name; lookup by request ID; show fallback attempts,
   provider/model/cost and failure reasons.
4. **Retention caps:** configurable max age (default 30 days), max bytes
   (default 512 MiB) and optional max count; delete oldest beyond limits.
   Store in an embedded local store or shared Postgres; when replicas lack a
   shared store each records only its own traffic.
5. **Backends:** local SQLite-compatible store by default or
   Postgres when configured; recording failure never fails a model request;
   expose observability state (`ok`, `degraded`, `disabled`).
6. **Key masking:** mask the authenticating API key in traces and exports;
   keep documentation explicit that logs are separate and may hold error
   bodies.
7. **OpenTelemetry export:** OTLP/HTTP collector config plus named drains for
   common LLM observability destinations. Spans carry GenAI attributes and
   gateway attributes, one span per attempt sharing the request ID, routing
   step events, and error type on failed attempts. Text is exported only
   when captured and is masked.
8. **Non-blocking export:** bounded per-destination timeout and in-flight
   limit; drop spans rather than delay requests.
9. **OTLP ingest:** a write-only token allows SDK/external exporters to
   `POST /observability/v1/traces` and store spans locally; the token cannot
   read.
10. **Audit log:** records control-plane configuration/access changes and
    authentication attempts (not model requests), with actor/action/target,
    configurable age/event limits, and inclusion in backups.

## Consequences

### Positive

- Debugging and spend investigation work without third-party data flow.
- Privacy defaults are safe: no prompt text unless explicitly enabled.
- Existing observability stacks can receive GenAI spans.

### Negative / trade-offs

- Trace store adds storage, retention sweeps and backup scope.
- Captured text can be read by administrators and export destinations;
  operators must treat it as sensitive.
- Named drains multiply configuration surface.

### Follow-ups

- Issues #141 (trace store/capture/retention), #142 (OTel export/ingest and
  audit log).
- Document privacy review checklist and backup handling.
- Add tests for fallback attempt spans and text masking.

## References

- ADR-009: Workspaces, roles and control plane
- `docs/roadmap.md` — Phase 3: Observability
