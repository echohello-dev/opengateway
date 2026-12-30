# OpenGateway TypeScript SDK

Official TypeScript client for OpenGateway's four dialects and ordered-route
core router. Zero runtime dependencies (uses `fetch`; Node 18+).

## Install

```bash
npm install @opengateway/sdk
```

## Router: gateway mode vs direct-provider mode

```ts
import { Router, Conversation, RetryPolicy, GatewayError, AllRoutesFailedError } from "@opengateway/sdk";

// Gateway mode: gateway API key only
const router = new Router("openai/gpt-4o-mini", {
  mode: "gateway",
  baseUrl: "http://localhost:8080",
  gatewayApiKey: "sk-og-...",
});

// Direct provider mode: provider key only; same model ID and calls
// const direct = new Router("openai/gpt-4o-mini", {
//   mode: "direct",
//   provider: "openai", // openai | anthropic | google | openai-compatible | local
//   providerApiKey: "sk-...",
// });

const reply = await router.chat({ messages: [{ role: "user", content: "Hi" }] });
console.log(reply.text, reply.gateway.budgetRemainingUsd);
```

The same model ID works across dialects:

```ts
await router.chat({ messages: [{ role: "user", content: "hi" }] });
await router.responses({ messages: [{ role: "user", content: "hi" }] });
await router.messages({ messages: [{ role: "user", content: "hi" }] });
await router.generateContent({ messages: [{ role: "user", content: "hi" }] });
```

Streaming returns an async iterable of `StreamEvent` (`text_delta`,
`thinking_delta`, `tool_call_delta`, `usage`, `done`):

```ts
for await (const event of router.streamChat("Count to three")) {
  if (event.type === "text_delta") process.stdout.write(event.text ?? "");
}
```

## Structured output with typed parsing

```ts
interface Person { name: string; age: number }
const schema = {
  type: "object",
  properties: { name: { type: "string" }, age: { type: "integer" } },
  required: ["name", "age"],
};

const result = await router.structured<Person>(
  "Extract the person as JSON",
  { schema, parser: (value) => value as Person },
);
console.log(result.data.name);
```

The request is translated to `response_format`, `text.format`,
`output_config.format` or `generationConfig.responseSchema` per dialect.
Invalid JSON or parser errors raise `StructuredOutputParseError`
(`GatewayError` with code `structured_output_failed`).

## Tools, conversations and batch jobs

```ts
const result = await router.toolLoop(
  {
    messages: [{ role: "user", content: "Weather in Sydney?" }],
    tools: [{
      name: "weather",
      description: "Get weather",
      parameters: {
        type: "object",
        properties: { city: { type: "string" } },
        required: ["city"],
      },
    }],
  },
  { weather: (args) => ({ temperature_c: 22, city: args.city }) },
);

const conversation = new Conversation(router, { system: "Be concise." });
await conversation.send("Hello");
await conversation.send("What did I just say?");
console.log(conversation.history());

const items = await router.batch(["one", "two"], { concurrency: 2 });
for (const item of items) {
  console.log(item.index, item.ok, item.ok ? item.response?.text : item.error?.message);
}
```

## Models, limits and gateway headers

```ts
const models = await router.listModels();
const limits = await router.limits();
const completion = await router.chat("hi");
console.log(completion.gateway.requestId);
console.log(completion.gateway.budgetRemainingUsd);
console.log(completion.gateway.degradation);
```

`listModels("gemini")` uses `x-goog-api-key` and returns the Gemini-shaped
listing. `getModel(id)` returns one discovery row.

## Errors and retry policy

```ts
const router = new Router("openai/gpt-4o-mini", {
  mode: "gateway",
  baseUrl: "http://localhost:8080",
  gatewayApiKey: "sk-...",
  retryPolicy: {
    maxAttempts: 3, // attempts per route including the first
    baseDelayMs: 250,
    maxDelayMs: 8000,
    jitter: 0.25, // +/-25%
    maxElapsedMs: 30000, // overall retry deadline
  },
});

try {
  await router.chat("hi");
} catch (error) {
  if (error instanceof GatewayError) {
    console.log(error.status, error.code, error.param, error.requestId, error.providerDetails);
  }
}
```

Retries only happen for retryable failures (`x-should-retry: true` or the
ADR-005 table). `retry-after` / `retry-after-ms` are honoured unless the
wait would exceed `maxElapsedMs`; in that case no retry occurs and the
retryable error is surfaced with its timing metadata intact.
Non-retryable errors such as `budget_exceeded` and `price_unavailable` are
never retried. Streams get one attempt per route.

## Lower-level core router

```ts
import { Capabilities, CoreRouter, MemorySink, OpenAICompatibleClient, Route } from "@opengateway/sdk";

const client = new OpenAICompatibleClient({ baseUrl: "http://localhost:11434/v1" });
const core = new CoreRouter(
  [new Route({ name: "local", client, model: "llama3", capabilities: { tools: false } })],
  { retryPolicy: { maxAttempts: 2 }, observers: [new MemorySink()] },
);
const reply = await core.complete("hi");
```

Routes are tried in order. A route that lacks a declared capability required
by the request is skipped before dispatch and recorded as an `unsupported`
attempt. Hooks (`beforeRequest`, `afterResponse`, `onError`, `afterAttempt`)
are trusted and in-process; observers/sinks (`MemorySink`, `JsonlSink`,
callbacks) receive metadata events only, never prompt text.

`AllRoutesFailedError.attempts` carries route, provider, model, dialect,
attempt, error, dispatched and metadata-only detail. `Router` methods
surface the underlying `GatewayError` for its single route.
