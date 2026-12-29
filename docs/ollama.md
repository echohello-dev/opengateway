# Local Ollama routes for OpenClaw

## Gateway service (03)

Use the production Mojo binary and Python bridge from the same revision. Set these
environment variables on the gateway process:

```dotenv
HOST=0.0.0.0
PORT=8080
DEFAULT_TIMEOUT=300
OLLAMA_BASE_URL=http://ollama.ai.svc.cluster.local:11434
ROUTES_JSON=[{"model":"local-fast","primary":"ollama","upstream_model":"lfm3:1.7b-q8_0"},{"model":"local-code","primary":"ollama","upstream_model":"qwen3.5:4b"}]
```

The Mojo process defaults to `127.0.0.1:8080`. Set `HOST` explicitly in the pod.
Expose TCP 8080 internally and use `GET /health` for process health. This probe
doesn't check model availability. Permit only authorised clients to reach the
gateway and restrict gateway egress to DNS, Ollama, PostgreSQL and any configured
limiter. Keep the HTTP hops on a protected network.

Ollama must serve both exact tags at `POST /v1/chat/completions` with OpenAI
tool calls and SSE support. The gateway sends no bearer header upstream and
bypasses environment proxies. `DEFAULT_TIMEOUT` is the HTTPX timeout in seconds
per operation, including idle reads. Allow for cold starts in client and proxy
timeouts. With an Ollama URL or route configured, only explicitly listed models
resolve. Ollama routes require `upstream_model` and reject `fallback`. Leave
cloud credentials unset and disable cloud models at Ollama.

### Live context check

Set `OLLAMA_CONTEXT_LENGTH=32768` on the Ollama test server. Before accepting
either alias, warm it through the gateway and immediately check Ollama's
`GET /api/ps` for its exact upstream tag. Require `context_length` of at
least 32768 on the loaded model. Repeat for the other alias, even if loading
it evicts the first. A missing entry or missing context value fails the check.
Verify the client and gateway send no smaller `num_ctx` override. The server
environment alone cannot confirm the effective context.

### Production image prerequisites

`opengateway:mojo` is a local Compose tag. Build and validate an immutable
Linux amd64 image before referencing its digest. It needs the pinned flare/Mojo
toolchain at build time, `/usr/local/bin/opengateway-mojo` as entrypoint, the
Python 3.12 runtime and bridge dependencies, `/app/opengateway` including
`providers/ollama.py`, `PYTHONPATH=/app`, and the binary's shared libraries.
Run as a non-root user. Verify the listener from outside the container, the
virtual key path, and both models before enabling traffic.

Build from the repository root with `docker build --platform linux/amd64 -t
opengateway:mojo .`. The Dockerfile uses Pixi 0.70.2 and the pinned flare
fork in `pixi.toml`. Verify chat and SSE with
a mock upstream as well as `/health`: only chat exercises the Python bridge.

## Virtual key provisioning (03 → 04)

1. Supply a strong, independently generated `ROOT_KEY` and a PostgreSQL
   `DATABASE_URL` through gateway-only secrets. Without a database the gateway
   only accepts the root key. Never pass either secret to OpenClaw.
2. Use a separate provisioning identity to run
   `await PostgresVirtualKeyStore(database_url).ensure_schema()` from
   `opengateway.mojo_bridge.db`. Grant the runtime identity schema usage,
   `SELECT` on `virtual_keys` and `UPDATE (budget_used)` only.
3. In a trusted provisioning job generate a unique token with
   `opengateway.keys.generate_key()`. Compute the gateway lookup value with
   `opengateway.mojo_bridge.auth._hash_key(token)` (first 32 hex characters of
   SHA-256). Bind a unique non-root key ID and the hash as `$1` and `$2`:

   ```sql
   INSERT INTO virtual_keys (key_id, key_hash, name, is_admin, models)
   VALUES ($1, $2, 'OpenClaw', FALSE, '["local-fast","local-code"]'::jsonb);
   ```

4. Deliver only the raw virtual token to OpenClaw via its secret store. Keep it
   out of manifests, command lines and logs. Rotate by issuing a fresh row and
   revoking the old one with `revoked_at = now()`. Cached grants can persist for
   60 seconds. Token usage is best-effort and depends on upstream reporting.

## OpenClaw client (04)

Use OpenAI Chat Completions with base URL
`http://opengateway.ai.svc.cluster.local:8080/v1` and the virtual token as
the bearer credential. Send `local-fast` or `local-code` as `model`. The
response retains the alias. For streaming use `stream: true`, consume tool
deltas and the usage chunk, and read through `data: [DONE]`. Treat an SSE
`error` object as a failure even with HTTP 200: the Mojo server may have
committed streaming headers before the upstream failed. Disable client-side
cloud fallback. Verify each model's tool behaviour with a harmless tool before
relying on it for automation.
