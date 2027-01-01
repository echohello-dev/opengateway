# HTTPS and reverse proxy requirements

The gateway serves `/v1/chat/completions` including SSE streaming
(`stream: true`) and unauthenticated `/health` and `/metrics`. Reverse
proxies and ingress controllers must preserve streaming and not buffer
or time out long generations.

## TLS termination

Two supported options:

1. **Ingress / edge load balancer (chart default):** terminate TLS at
   the ingress controller or cloud LB and forward plaintext to the
   gateway Service on port 8080 inside the cluster. Set
   `gateway.publicUrl` to the external `https://...` URL, enable
   `ingress.enabled=true`, and provide `ingress.tls.secretName` (cert-manager
   or pre-created Secret). The chart validates `gateway.publicUrl`
   (scheme/host only, HTTPS required unless `gateway.allowInsecureHttp=true`
   for local smoke tests).
2. **In-binary TLS:** the Mojo binary supports `TLS_CERT_FILE` and
   `TLS_KEY_FILE` (PEM, `CN` matching the hostname). Mount the cert/key
   Secret read-only through `gateway.extraVolumes` /
   `gateway.extraVolumeMounts` and set the env vars through
   `gateway.extraEnv`. The chart's default ingress path does not enable
   in-binary TLS. When enabled, bind `PORT` and expose HTTPS.

Never expose plaintext HTTP on a public network. Container/local runs
default to loopback (`127.0.0.1`) unless `HOST` is set; the container
image sets `HOST=0.0.0.0` inside its isolated network namespace and the
chart sets `gateway.host=0.0.0.0` in the pod. The FastAPI dev server
still defaults to `0.0.0.0` for local development.

## Streaming: disable buffering

The gateway already sets `Content-Type: text/event-stream`,
`Cache-Control: no-cache` and `X-Accel-Buffering: no` on streams.
Proxies must still be configured to forward chunks immediately:

- **nginx ingress:** chart defaults set
  `nginx.ingress.kubernetes.io/proxy-buffering: "off"` and
  `proxy-request-buffering: "off"`. Do not override gzip/buffering such
  that SSE is buffered; if compression is enabled at the proxy, exclude
  `text/event-stream`.
- **Envoy/Istio/ALB:** disable response buffering for the route (or
  use streaming-friendly settings), keep HTTP/1.1 or HTTP/2 end-to-end
  streaming enabled, and avoid request-body buffering limits that reject
  large prompts.
- **Cloudflare/other CDNs:** disable “buffering”/transformations that
  buffer SSE and set appropriate read timeouts.

Verify with a streaming request while watching time-to-first-byte:
frames should arrive progressively, not all at once at completion.

## Timeouts and body size

Defaults in the chart (nginx annotations):

| Setting | Chart default | Rationale |
|---|---|---|
| `proxy-body-size` | `10m` | Large chat requests with long histories/tool outputs; raise if your workload needs more. Keep edge limit aligned with your max allowed prompt size; the gateway currently validates JSON shape but does not impose a separate body-size setting. |
| `proxy-read-timeout` | `600` | Upstream default timeout is 60s per attempt, with fallback and bounded retries (`DEFAULT_TIMEOUT`, `MAX_NATIVE_ATTEMPTS`), so worst-case non-streaming call can exceed 3 minutes; streaming generations can run longer. |
| `proxy-send-timeout` | `600` | Align with client upload behaviour. |
| `proxy-connect-timeout` | ingress default | Use a few seconds; connect failures should surface as 502 `upstream_error`. |

Set client/load-balancer idle timeouts to at least the proxy read
timeout. If clients use a shorter timeout, they may drop slow streams
before the gateway records usage (streaming usage is counted only when
the stream completes with a usage object).

## Trusted proxies and headers

- The ingress controller is the trust boundary. Have it overwrite
  `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host` rather
  than append untrusted client values. Do not expose the gateway Service
  via `NodePort`/`LoadBalancer` bypassing the proxy unless intended.
- The chart renders `gateway.trustedProxies` into `TRUSTED_PROXIES`
  (comma-separated CIDRs/hosts) and `PUBLIC_URL` into the ConfigMap for
  proxy-aware features. **Current gateway note:** this release does not
  parse `X-Forwarded-*` for auth, rate limiting or URL generation
  (rate limits are per virtual key), and does not yet read
  `TRUSTED_PROXIES`/`PUBLIC_URL`. The values are provisioned now so
  future proxy-aware features can rely on them; keep forwarding headers
  sanitised at the edge until then.
- Request ids: clients may send `X-Request-Id`; both servers echo it in
  `X-Request-Id`, `Request-Id`, `X-OG-Request-Id`. Preserve these headers
  through the proxy for tracing/support. Do not trust them for security
  decisions.
- `/health` and `/metrics` are unauthenticated. Restrict `/metrics` at
  the ingress/NetworkPolicy level to monitoring scrapers if exposed
  publicly; `/health` can remain reachable for probes/LB checks.

## Dashboard and management UI

The web dashboard is served at `/dashboard` with immutable versioned assets
(`/dashboard/assets/...?v=<version>`) and calls `/admin/v1/...` and
`/observability/...` on the same origin. Serve it over HTTPS and never expose
plaintext management traffic on a public network:

- Terminate TLS at the ingress/LB (chart default) or use the Mojo in-binary
  `TLS_CERT_FILE`/`TLS_KEY_FILE` path; use `https://<gateway-host>/dashboard`.
- `GET /dashboard` is `no-cache` and carries a strict
  `Content-Security-Policy` (`default-src 'self'; script-src 'self';
  style-src 'self'; connect-src 'self'; frame-ancestors 'none'`). Do not add
  inline scripts or external asset origins at the proxy; if TLS terminates at
  the gateway, `https://` already satisfies the same-origin policy.
- Dashboard sessions are bearer tokens in `sessionStorage`, sent as
  `X-OG-Session`; ensure proxies forward `X-OG-Session`, `Authorization` and
  `X-Request-Id` and do not log or cache them. Do not cache `/admin/v1` or
  `/observability` responses at shared caches.
- Restrict `/dashboard`, `/admin/v1` and `/observability` at the ingress or
  NetworkPolicy to trusted operator networks when the gateway also serves
  public model traffic. `/observability/status` and `/health` are public;
  trace reads and all management routes require credentials.
- Review changes use `409 review_required` and digest acknowledgement; do not
  strip error bodies or `409` responses in proxy error pages.

See [../dashboard.md](../dashboard.md) for flows, bootstrap/invite sign-in,
server-side workspace/role scoping and accessibility notes.

## NetworkPolicy and ingress

The chart's gateway NetworkPolicy allows ingress on the gateway port
(with optional `networkPolicy.ingressFrom` peers) and egress to DNS,
HTTPS/443, Postgres 5432 and Redis 6379. If your ingress controller is
in another namespace and you set `networkPolicy.ingressFrom`, include
that namespace's pods. For external stores/providers on non-standard
ports or private endpoints, add `networkPolicy.extraEgress`.
