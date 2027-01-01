# Anthropic Messages

Both servers accept OpenAI Chat Completions at `POST /v1/chat/completions`
and also expose a native Anthropic Messages dialect at `POST /v1/messages`
(plus `/v1/messages/count_tokens`; see [dialects](../dialects.md)). The
provider adapter translates Chat Completions requests and sends
[Messages](https://platform.claude.com/docs/en/api/messages) to Anthropic.

## Configure a request

Set `ANTHROPIC_API_KEY` on the gateway. The adapter sends it in `x-api-key`
with `anthropic-version: 2023-06-01`. To use a trusted proxy, set
`ANTHROPIC_BASE_URL` to its versioned API root (default
`https://api.anthropic.com/v1`). The adapter appends `/messages`.
Use a gateway key for client authentication.

```sh
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "anthropic/claude-sonnet-4-6",
    "max_tokens": 256,
    "messages": [
      {"role": "system", "content": "Give a short answer."},
      {"role": "user", "content": "What time is it in Melbourne?"}
    ],
    "tools": [{"type": "function", "function": {
      "name": "local_time",
      "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    }}],
    "tool_choice": "auto"
  }'
```

By default, `claude-*` goes upstream unchanged and `anthropic/*` loses the
prefix. Choose a model available to your account. Set an explicit output
limit for your workload. The adapter uses `max_tokens`, then
`max_completion_tokens`, then the route's `max_output_tokens`, then 4096. It forwards `temperature` and `top_p`
when provided and converts `stop` to `stop_sequences`. Sampling options
depend on the model. Unmapped extra fields are omitted.

## Tool loop and response

System and developer text becomes the top-level system prompt in order.
User messages support text and image URLs, including base64 data URLs.
Function parameters become the tool input schema. Choices map from
`auto`, `none`, `required` and a named function to `auto`, `none`, `any`
and `tool`. Set `parallel_tool_calls` to false to limit calls to one.

When the finish reason is `tool_calls`, append the returned assistant
message to your history. Validate the arguments and execute authorised
functions in your application. Append one message like the following for
each call, using the actual returned ID, then send the updated history.

```json
{"role":"tool","tool_call_id":"toolu_example","content":"10:30"}
```

The adapter restores assistant `tool_use` blocks from JSON arguments and
groups consecutive results into a user turn with `tool_result` blocks.
Text blocks concatenate in order. Tool-only replies have null content.
Token limits map to `length`, refusals to `content_filter` and ordinary
completion to `stop`. Prompt usage includes cache reads and writes.

## Streaming and failures

Set `stream` to true for Chat Completions chunks. The adapter translates
[Messages events](https://platform.claude.com/docs/en/build-with-claude/streaming)
into role, text and tool deltas. Join argument fragments by tool index
before parsing JSON. With `stream_options.include_usage` enabled, the final
chunk has empty choices and cumulative usage. The server adds `[DONE]`.

A missing key gives 503. The [routing table](../configuration.md#routing-table)
applies bounded retries for structured retryable failures (429, 5xx or
transient network errors, including a stream overload before the first
chunk), within `MAX_NATIVE_ATTEMPTS` and the retry budget. Other upstream
4xx responses do not trigger fallback. The fallback receives the original model name,
so configure a destination that accepts it. Failed non-streaming upstream
calls return 502. Once streaming starts, an [error](https://platform.claude.com/docs/en/api/errors)
or premature disconnect sends one error event and `[DONE]` without switching
providers. See the [upstream failure codes](../configuration.md#upstream-failure-codes).
A request the adapter cannot translate is also a 502 `upstream_error`.
