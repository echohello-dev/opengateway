# Self-host chat models

OpenGateway forwards OpenAI-compatible chat completions to a running model server.
It does not install weights or manage inference processes. Start with one server
and one explicit route. Both the Mojo and Python gateways use the same adapters.

## Choose hardware and a server

For a laptop, try LM Studio or llama.cpp with a small quantised instruct model.
llama.cpp can run on CPU or offload layers to a supported GPU. On Apple silicon,
leave room in unified memory for the OS. LocalAI hardware support depends on
the backend and image. For concurrent GPU workloads, consider vLLM or SGLang.
Check their supported accelerators, driver and runtime versions first. Use separate
environments for their Python packages.

Estimate weight memory as parameter count times bits per weight divided by eight.
A 7B model at 4 bits needs roughly 3.5 GB for weights alone. Allow extra space
for quantisation metadata, runtime buffers and the key/value cache, which grows
with context and concurrent requests. Reduce context or concurrency on allocation
errors. Two resident models for fallback need room at the same time.

## Start a backend

Run one example after installing the linked server. Check model licences and
download requirements before working offline. Use a chat model with a suitable
chat template. These examples reserve 8080 for OpenGateway. LocalAI and
llama.cpp often use 8080 too, so assign them separate ports. Check listeners
with `lsof -nP -iTCP -sTCP:LISTEN` and change both the command and base URL
if a port is occupied.

- [LM Studio](https://lmstudio.ai/docs/cli/serve/server-start) (`lmstudio`). Load a model in the app first.
- [vLLM](https://docs.vllm.ai/en/stable/getting_started/quickstart/) (`vllm`).
- [llama.cpp](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) (`llamacpp`). Substitute your GGUF path.
- [LocalAI](https://localai.io/docs/reference/cli-reference/) (`localai`). Use an installed model or a trusted gallery identifier.
- [SGLang](https://docs.sglang.io/docs/get-started/quickstart) (`sglang`).

```sh
lms server start --bind 127.0.0.1 --port 1234
vllm serve Qwen/Qwen2.5-1.5B-Instruct --host 127.0.0.1 --port 8000
llama-server -m /models/chat.gguf --host 127.0.0.1 --port 8081
LOCALAI_ADDRESS=127.0.0.1:8082 local-ai run gemma-4-e2b-it-qat-q4_0
sglang serve Qwen/Qwen2.5-1.5B-Instruct --host 127.0.0.1 --port 30000
```

Check the advertised model ID from the gateway's network namespace, for example
with `curl -fsS http://127.0.0.1:1234/v1/models`. Supply the server's own
bearer token if it requires authentication.

## Configure and verify

For a single LM Studio route, replace `loaded-id` with the returned ID.
Run from the repository root in a private shell.

```sh
export ROOT_KEY="$(openssl rand -hex 32)"
export LOCAL_SERVERS='{"lmstudio":{"base_url":"http://127.0.0.1:1234/v1","models":{"desk":"loaded-id"}}}'
export ROUTES_JSON='[{"model":"desk","primary":"lmstudio"}]'
HOST=127.0.0.1 PORT=8080 uv run opengateway
```

Use a second shell with the same gateway key for this local smoke test.
Issue restricted virtual keys for applications. Keep secrets out of source control.

```sh
curl -N --fail-with-body http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $ROOT_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"desk","messages":[{"role":"user","content":"Say hello"}],"stream":true}'
```

Expect SSE data events followed by `[DONE]`. Set `stream` to false for one JSON
response. If the server rejects the model, verify the ID and chat template.
For slow first tokens, warm the model or adjust `DEFAULT_TIMEOUT` in seconds.

For several servers, replace the two JSON settings and restart. Remove unused
routes and endpoints. Replace example IDs with the IDs each backend serves.

```sh
export LOCAL_SERVERS='{
  "lmstudio":{"base_url":"http://127.0.0.1:1234/v1","models":{"desk":"loaded-id"}},
  "llamacpp":{"base_url":"http://127.0.0.1:8081/v1","models":{"desk":"chat.gguf"}},
  "localai":{"base_url":"http://127.0.0.1:8082/v1"},
  "vllm":{"base_url":"http://127.0.0.1:8000/v1","models":{"gpu":"Qwen/Qwen2.5-1.5B-Instruct"}},
  "sglang":{"base_url":"http://127.0.0.1:30000/v1","models":{"gpu":"Qwen/Qwen2.5-1.5B-Instruct"}}
}'
export ROUTES_JSON='[
  {"model":"desk","primary":"lmstudio","fallback":"llamacpp"},
  {"model":"gpu","primary":"vllm","fallback":"sglang"},
  {"model":"gemma-4-e2b-it-qat-q4_0","primary":"localai"}
]'
```

Each base URL ends in `/v1`. Add an optional `api_key` alongside `base_url`
for a server that requires bearer authentication. An omitted key sends no
Authorization header. The optional `models` map translates the requested name
independently for each attempt. Unmapped names pass through unchanged. Responses
may identify the backend model. Listing a server alone creates no route.

Fallback retries once for retryable errors such as 429, 5xx or a connection
failure, only before the first stream event. A partial stream cannot switch
servers. For private workloads, use only trusted local fallbacks. Unmatched
cloud model prefixes still follow the [normal configuration](configuration.md).
Restrict permitted models on virtual keys, omit cloud keys and limit egress.

## Keep inference private

Loopback works when both processes share a network namespace. Inside a container,
127.0.0.1 points to that container. On a private container network use service DNS
such as `http://vllm:8000/v1`, bind the backend to its container interface and
leave its port unpublished. Publish only the gateway to host loopback. For a
host backend, use a reachable host address such as `host.docker.internal` where
supported. A host loopback listener may be unreachable. Prefer a dedicated
private interface with firewall rules allowing only the gateway. Never expose
an unauthenticated model port to the LAN or internet.

Use authenticated HTTPS with a trusted certificate across hosts. Local adapters
ignore environment proxy and CA settings. Install required trust roots in the
client trust store or terminate TLS in a trusted local proxy. Avoid logging
prompts, tokens or environment settings. Model downloads and backend telemetry
may require separate network controls.
