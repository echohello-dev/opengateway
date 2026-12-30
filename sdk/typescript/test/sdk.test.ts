import test from "node:test";
import assert from "node:assert/strict";
import * as http from "node:http";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  AllRoutesFailedError,
  Capabilities,
  Completion,
  Conversation,
  CoreRouter,
  GatewayError,
  Hooks,
  JsonlSink,
  MemorySink,
  Message,
  Request,
  RetryPolicy,
  Route,
  Router,
  StreamEvent,
  StructuredOutputParseError,
  Usage,
  computeDelayMs,
  resolveRetryPolicy,
  type ProviderClient,
} from "../src/index";

interface Capture {
  url: string;
  method: string;
  headers: Record<string, string>;
  body?: Record<string, unknown>;
}

type HandlerResult = {
  status?: number;
  body?: unknown;
  headers?: Record<string, string>;
  sse?: string;
};

function mockFetch(handler: (capture: Capture) => HandlerResult) {
  const captured: Capture[] = [];
  const fetchImpl = (async (input: string | URL | globalThis.Request, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const rawHeaders = (init?.headers ?? {}) as Record<string, string>;
    const headers: Record<string, string> = {};
    for (const [k, v] of Object.entries(rawHeaders)) headers[k.toLowerCase()] = String(v);
    let body: Record<string, unknown> | undefined;
    if (typeof init?.body === "string") {
      body = JSON.parse(init.body) as Record<string, unknown>;
    }
    const capture: Capture = { url, method: init?.method ?? "GET", headers, body };
    captured.push(capture);
    const result = handler(capture);
    const responseHeaders = {
      ...(result.sse ? { "content-type": "text/event-stream" } : { "content-type": "application/json" }),
      ...(result.headers ?? {}),
    };
    if (result.sse !== undefined) {
      return new Response(result.sse, { status: result.status ?? 200, headers: responseHeaders });
    }
    const payload = result.body === undefined ? {} : result.body;
    const text = typeof payload === "string" ? payload : JSON.stringify(payload);
    return new Response(text, { status: result.status ?? 200, headers: responseHeaders });
  }) as typeof fetch;
  return { fetchImpl, captured };
}

function openaiOk(text = "Hello", toolCalls?: unknown[]): Record<string, unknown> {
  const message: Record<string, unknown> = { role: "assistant", content: text };
  if (toolCalls) message.tool_calls = toolCalls;
  return {
    id: "chatcmpl-1",
    object: "chat.completion",
    model: "openai/gpt-4o-mini",
    choices: [
      {
        index: 0,
        message,
        finish_reason: toolCalls ? "tool_calls" : "stop",
      },
    ],
    usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
  };
}

function streamFrames(dialect: string): string {
  if (dialect === "openai") {
    return (
      'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}\n\n' +
      'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n' +
      "data: [DONE]\n\n"
    );
  }
  if (dialect === "responses") {
    return (
      'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Hel"}\n\n' +
      'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"lo"}\n\n' +
      'event: response.completed\ndata: {"type":"response.completed","response":{"id":"r1","status":"completed","usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n'
    );
  }
  if (dialect === "anthropic") {
    return (
      'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","usage":{"input_tokens":1,"output_tokens":0}}}\n\n' +
      'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n' +
      'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hel"}}\n\n' +
      'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"lo"}}\n\n' +
      'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n' +
      'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    );
  }
  return (
    'data: {"candidates":[{"content":{"parts":[{"text":"Hel"}]}}]}\n\n' +
    'data: {"candidates":[{"content":{"parts":[{"text":"lo"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":2,"totalTokenCount":3}}\n\n'
  );
}

test("gateway all four dialects unary, auth and payload conversion", async () => {
  for (const dialect of ["openai", "responses", "anthropic", "gemini"]) {
    const { fetchImpl, captured } = mockFetch(() => {
      if (dialect === "openai") return { body: openaiOk("chat-hello") };
      if (dialect === "responses") {
        return {
          body: {
            id: "resp_1",
            object: "response",
            status: "completed",
            model: "openai/gpt-4o-mini",
            output: [
              {
                type: "message",
                role: "assistant",
                content: [{ type: "output_text", text: "responses-hello" }],
              },
            ],
            usage: { input_tokens: 3, output_tokens: 2, total_tokens: 5 },
          },
        };
      }
      if (dialect === "anthropic") {
        return {
          body: {
            id: "msg_1",
            type: "message",
            role: "assistant",
            model: "openai/gpt-4o-mini",
            content: [{ type: "text", text: "messages-hello" }],
            stop_reason: "end_turn",
            usage: { input_tokens: 3, output_tokens: 2 },
          },
        };
      }
      return {
        body: {
          responseId: "g1",
          modelVersion: "openai/gpt-4o-mini",
          candidates: [
            { content: { role: "model", parts: [{ text: "gemini-hello" }] }, finishReason: "STOP" },
          ],
          usageMetadata: { promptTokenCount: 3, candidatesTokenCount: 2, totalTokenCount: 5 },
        },
      };
    });
    const router = new Router("openai/gpt-4o-mini", {
      mode: "gateway",
      baseUrl: "http://gw:8080",
      gatewayApiKey: "gw-key",
      fetch: fetchImpl,
    });
    const request: Request = {
      messages: [{ role: "user", content: "hi" }],
      system: "be nice",
      maxTokens: 64,
    };
    const completion =
      dialect === "openai"
        ? await router.chat(request)
        : dialect === "responses"
          ? await router.responses(request)
          : dialect === "anthropic"
            ? await router.messages(request)
            : await router.generateContent(request);
    const expected = {
      openai: "chat-hello",
      responses: "responses-hello",
      anthropic: "messages-hello",
      gemini: "gemini-hello",
    }[dialect];
    assert.equal(completion.text, expected);
    assert.equal(completion.usage.inputTokens, 3);
    assert.equal(completion.usage.outputTokens, 2);
    assert.equal(completion.usage.totalTokens, 5);
    const cap = captured[0];
    assert.equal(cap.method, "POST");
    if (dialect === "openai") {
      assert.ok(cap.url.endsWith("/v1/chat/completions"));
      assert.equal(cap.headers.authorization, "Bearer gw-key");
      assert.equal((cap.body!.messages as unknown[])[0] && ((cap.body!.messages as Array<Record<string, unknown>>)[0].content), "be nice");
    } else if (dialect === "responses") {
      assert.ok(cap.url.endsWith("/v1/responses"));
      assert.equal(cap.headers.authorization, "Bearer gw-key");
      assert.equal(cap.body!.instructions, "be nice");
      assert.equal(cap.body!.max_output_tokens, 64);
    } else if (dialect === "anthropic") {
      assert.ok(cap.url.endsWith("/v1/messages"));
      assert.equal(cap.headers["x-api-key"], "gw-key");
      assert.equal(cap.headers["anthropic-version"], "2023-06-01");
      assert.equal(cap.headers.authorization, undefined);
      assert.equal(cap.body!.system, "be nice");
      assert.equal(cap.body!.max_tokens, 64);
    } else {
      assert.ok(cap.url.includes("/v1/models/openai/gpt-4o-mini:generateContent"));
      assert.equal(cap.headers["x-goog-api-key"], "gw-key");
      assert.equal(cap.headers.authorization, undefined);
      assert.equal(cap.body!.model, undefined);
      assert.deepEqual(cap.body!.contents, [{ role: "user", parts: [{ text: "hi" }] }]);
    }
    if (dialect !== "gemini") assert.equal(cap.body!.model, "openai/gpt-4o-mini");
  }
});

test("direct and gateway mode differ only by constructor options", async () => {
  const gateway = mockFetch(() => ({ body: openaiOk("from-gateway") }));
  const direct = mockFetch(() => ({ body: openaiOk("from-provider") }));
  const gatewayRouter = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: gateway.fetchImpl,
  });
  const directRouter = new Router("openai/gpt-4o-mini", {
    mode: "direct",
    provider: "openai",
    providerApiKey: "provider-key",
    baseUrl: "http://provider/v1",
    fetch: direct.fetchImpl,
  });
  const req: Request = { messages: [{ role: "user", content: "hi" }] };
  assert.equal((await gatewayRouter.chat(req)).text, "from-gateway");
  assert.equal((await directRouter.chat(req)).text, "from-provider");
  assert.equal(gateway.captured[0].url, "http://gw/v1/chat/completions");
  assert.equal(gateway.captured[0].headers.authorization, "Bearer gw-key");
  assert.equal(gateway.captured[0].body!.model, "openai/gpt-4o-mini");
  assert.equal(direct.captured[0].url, "http://provider/v1/chat/completions");
  assert.equal(direct.captured[0].headers.authorization, "Bearer provider-key");
  assert.equal(direct.captured[0].body!.model, "gpt-4o-mini");
  assert.throws(
    () =>
      new Router("m", {
        mode: "gateway",
        baseUrl: "http://gw",
        gatewayApiKey: "g",
        providerApiKey: "p",
      }),
    /gatewayApiKey/,
  );
  assert.throws(
    () =>
      new Router("m", {
        mode: "direct",
        provider: "openai",
        providerApiKey: "p",
        gatewayApiKey: "g",
      }),
    /providerApiKey/,
  );
  assert.throws(
    () => new Router("m", { mode: "gateway", baseUrl: "http://gw" }),
    /gatewayApiKey is required/,
  );
  assert.throws(
    () => new Router("m", { mode: "direct", provider: "openai" }),
    /providerApiKey is required/,
  );
});

test("direct anthropic, google and local clients use native endpoints and auth", async () => {
  const anthropic = mockFetch(() => ({
    body: {
      id: "m1",
      type: "message",
      role: "assistant",
      content: [{ type: "text", text: "a" }],
      stop_reason: "end_turn",
      usage: { input_tokens: 1, output_tokens: 1 },
    },
  }));
  const ar = new Router("anthropic/claude-3-5-sonnet", {
    mode: "direct",
    provider: "anthropic",
    providerApiKey: "ant-key",
    fetch: anthropic.fetchImpl,
  });
  assert.equal((await ar.messages({ messages: [{ role: "user", content: "hi" }] })).text, "a");
  assert.equal(anthropic.captured[0].url, "https://api.anthropic.com/v1/messages");
  assert.equal(anthropic.captured[0].headers["x-api-key"], "ant-key");
  assert.equal(anthropic.captured[0].body!.model, "claude-3-5-sonnet");

  const google = mockFetch(() => ({
    body: { candidates: [{ content: { parts: [{ text: "g" }] }, finishReason: "STOP" }] },
  }));
  const gr = new Router("google/gemini-2.0-flash", {
    mode: "direct",
    provider: "google",
    providerApiKey: "goog-key",
    fetch: google.fetchImpl,
  });
  assert.equal((await gr.generateContent({ messages: [{ role: "user", content: "hi" }] })).text, "g");
  assert.equal(
    google.captured[0].url,
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
  );
  assert.equal(google.captured[0].headers["x-goog-api-key"], "goog-key");
  assert.equal(google.captured[0].headers.authorization, undefined);

  const local = mockFetch(() => ({ body: openaiOk("c") }));
  const lr = new Router("local/llama3", {
    mode: "direct",
    provider: "local",
    baseUrl: "http://localhost:11434/v1",
    fetch: local.fetchImpl,
  });
  assert.equal((await lr.chat({ messages: [{ role: "user", content: "hi" }] })).text, "c");
  assert.equal(local.captured[0].url, "http://localhost:11434/v1/chat/completions");
  assert.equal(local.captured[0].headers.authorization, undefined);
  assert.equal(local.captured[0].body!.model, "llama3");
});

test("streaming across dialects and typed mid-stream error", async () => {
  for (const dialect of ["openai", "responses", "anthropic", "gemini"]) {
    const { fetchImpl } = mockFetch(() => ({
      sse: streamFrames(dialect),
      headers: { "x-request-id": "req-stream", "x-og-budget-remaining-usd": "4.5" },
    }));
    const router = new Router("openai/gpt-4o-mini", {
      mode: "gateway",
      baseUrl: "http://gw",
      gatewayApiKey: "gw-key",
      fetch: fetchImpl,
    });
    const stream =
      dialect === "openai"
        ? router.streamChat("hi")
        : dialect === "responses"
          ? router.streamResponses("hi")
          : dialect === "anthropic"
            ? router.streamMessages("hi")
            : router.streamGenerateContent("hi");
    const events: StreamEvent[] = [];
    for await (const event of stream) events.push(event);
    const text = events
      .filter((event) => event.type === "text_delta")
      .map((event) => event.text ?? "")
      .join("");
    assert.equal(text, "Hello");
    const done = events.find((event) => event.type === "done");
    assert.ok(done);
    assert.equal(done.gateway?.requestId, "req-stream");
    assert.equal(done.gateway?.budgetRemainingUsd, 4.5);
  }

  const errorFetch = mockFetch(() => ({
    sse:
      'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n\n' +
      'data: {"error":{"message":"upstream provider error","type":"upstream_error","param":null,"code":"upstream_error"}}\n\n' +
      "data: [DONE]\n\n",
  }));
  const router = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: errorFetch.fetchImpl,
  });
  const stream = router.streamChat("hi");
  const first = await stream.next();
  assert.equal(first.value.type, "text_delta");
  await assert.rejects(async () => {
    await stream.next();
  }, (error: unknown) => {
    assert.ok(error instanceof GatewayError);
    assert.equal(error.code, "upstream_error");
    assert.equal(error.status, 502);
    assert.equal(error.retryable, true);
    return true;
  });
});

test("structured output with typed parsing and dialect translation", async () => {
  const schema = {
    type: "object",
    properties: { name: { type: "string" }, age: { type: "integer" } },
    required: ["name", "age"],
  };
  const { fetchImpl, captured } = mockFetch(() => ({ body: openaiOk('{"name":"Ada","age":36}') }));
  const router = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: fetchImpl,
  });
  const result = await router.structured<{ name: string; age: number }>(
    { messages: [{ role: "user", content: "extract" }] },
    { schema, parser: (value) => value as { name: string; age: number } },
  );
  assert.deepEqual(result.data, { name: "Ada", age: 36 });
  assert.deepEqual(captured[0].body!.response_format, {
    type: "json_schema",
    json_schema: { name: "response", schema },
  });
  await router.responses({
    messages: [{ role: "user", content: "x" }],
    schema,
    schemaName: "person",
  });
  await router.messages({ messages: [{ role: "user", content: "x" }], schema });
  await router.generateContent({ messages: [{ role: "user", content: "x" }], schema });
  const respFmt = (captured[1].body!.text as Record<string, unknown>).format as Record<string, unknown>;
  assert.equal(respFmt.type, "json_schema");
  assert.equal(respFmt.name, "person");
  assert.equal(
    ((captured[2].body!.output_config as Record<string, unknown>).format as Record<string, unknown>).type,
    "json_schema",
  );
  assert.deepEqual(
    (captured[3].body!.generationConfig as Record<string, unknown>).responseSchema,
    schema,
  );

  const bad = mockFetch(() => ({ body: openaiOk("not json") }));
  const badRouter = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: bad.fetchImpl,
  });
  await assert.rejects(
    () => badRouter.structured("x", { schema: { type: "object" } }),
    (error: unknown) => {
      assert.ok(error instanceof StructuredOutputParseError);
      assert.equal(error.code, "structured_output_failed");
      assert.equal(error.retryable, false);
      return true;
    },
  );
});

test("tool loop helpers translate tool calls and results for Chat and Anthropic", async () => {
  const chat = mockFetch((cap) => {
    const messages = cap.body!.messages as Array<Record<string, unknown>>;
    if (messages.length === 1) {
      return {
        body: openaiOk("", [
          {
            id: "call_1",
            type: "function",
            function: { name: "weather", arguments: '{"city":"Sydney"}' },
          },
        ]),
      };
    }
    return { body: openaiOk("It is 22C in Sydney") };
  });
  const router = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: chat.fetchImpl,
  });
  const req: Request = {
    messages: [{ role: "user", content: "weather?" }],
    tools: [
      {
        name: "weather",
        description: "Get weather",
        parameters: { type: "object", properties: { city: { type: "string" } } },
      },
    ],
  };
  const result = await router.toolLoop(req, {
    weather: (args) => ({ temperature_c: 22, city: args.city }),
  });
  assert.equal(result.iterations, 2);
  assert.equal(result.response.text, "It is 22C in Sydney");
  const secondMessages = chat.captured[1].body!.messages as Array<Record<string, unknown>>;
  assert.equal(secondMessages[secondMessages.length - 1].role, "tool");
  assert.equal(secondMessages[secondMessages.length - 1].tool_call_id, "call_1");

  const anthropic = mockFetch((cap) => {
    const messages = cap.body!.messages as Array<Record<string, unknown>>;
    if (messages.length === 1) {
      return {
        body: {
          id: "m1",
          type: "message",
          role: "assistant",
          content: [
            { type: "tool_use", id: "toolu_1", name: "weather", input: { city: "Sydney" } },
          ],
          stop_reason: "tool_use",
          usage: { input_tokens: 1, output_tokens: 1 },
        },
      };
    }
    return {
      body: {
        id: "m2",
        type: "message",
        role: "assistant",
        content: [{ type: "text", text: "done" }],
        stop_reason: "end_turn",
        usage: { input_tokens: 1, output_tokens: 1 },
      },
    };
  });
  const antRouter = new Router("anthropic/claude-3-5-sonnet", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: anthropic.fetchImpl,
  });
  const result2 = await antRouter.toolLoop(
    req,
    { weather: () => ({ temperature_c: 22 }) },
    { dialect: "anthropic" },
  );
  assert.equal(result2.response.text, "done");
  const tools = anthropic.captured[0].body!.tools as Array<Record<string, unknown>>;
  assert.equal(tools[0].input_schema && (tools[0].input_schema as Record<string, unknown>).type, "object");
  const antMessages = anthropic.captured[1].body!.messages as Array<Record<string, unknown>>;
  assert.equal(
    (((antMessages[2].content as Array<Record<string, unknown>>)[0]) as Record<string, unknown>)
      .type,
    "tool_result",
  );
});

test("conversation multi-turn, fork and batch jobs", async () => {
  const { fetchImpl, captured } = mockFetch((cap) => {
    const messages = cap.body!.messages as Array<Record<string, unknown>>;
    const last = messages[messages.length - 1];
    if (last.content === "boom") {
      return {
        status: 402,
        body: {
          error: {
            message: "budget exceeded",
            type: "insufficient_quota",
            param: null,
            code: "budget_exceeded",
          },
        },
        headers: { "x-should-retry": "false", "x-request-id": "req-budget" },
      };
    }
    return { body: openaiOk(`reply:${String(last.content)}`) };
  });
  const router = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    retryPolicy: { maxAttempts: 3 },
    fetch: fetchImpl,
  });
  const conversation = new Conversation(router, { system: "concise" });
  assert.equal((await conversation.send("first")).text, "reply:first");
  assert.equal((await conversation.send("second")).text, "reply:second");
  const secondMessages = captured[1].body!.messages as Array<Record<string, unknown>>;
  assert.equal(secondMessages[0].content, "concise");
  assert.deepEqual(
    secondMessages.filter((m) => m.role !== "system").map((m) => m.content),
    ["first", "reply:first", "second"],
  );
  assert.equal(conversation.length, 4);
  const forked = conversation.fork();
  assert.equal(forked.length, 4);
  forked.clear();
  assert.equal(forked.length, 0);
  assert.equal(conversation.length, 4);

  const items = await router.batch(["a", "boom", "c"], { concurrency: 2 });
  assert.deepEqual(items.map((item) => item.index), [0, 1, 2]);
  assert.equal(items[0].ok, true);
  assert.equal(items[0].response?.text, "reply:a");
  assert.equal(items[2].response?.text, "reply:c");
  assert.equal(items[1].ok, false);
  assert.ok(items[1].error instanceof GatewayError);
  assert.equal((items[1].error as GatewayError).code, "budget_exceeded");
  await assert.rejects(() => router.batch(["boom"], { raiseErrors: true }), GatewayError);
});

test("model listing, limits and gateway headers", async () => {
  const { fetchImpl } = mockFetch((cap) => {
    if (cap.url.includes("/v1/models")) {
      if (cap.headers["x-goog-api-key"]) {
        return { body: { models: [{ name: "models/openai/gpt-4o-mini" }] } };
      }
      if (cap.url.includes("/v1/models/openai/gpt-4o-mini")) {
        return { body: { id: "openai/gpt-4o-mini", availability: "available" } };
      }
      return {
        body: {
          object: "list",
          data: [{ id: "openai/gpt-4o-mini", dialect: "openai", providers: [{ id: "openai" }] }],
        },
      };
    }
    if (cap.url.endsWith("/v1/limits")) {
      return { body: { budgets: [{ scope: "key" }], rate_limits: [] } };
    }
    return {
      body: openaiOk("hi"),
      headers: {
        "x-request-id": "req-1",
        "x-og-budget-remaining-usd": "12.5",
        "x-og-budget-limit-usd": "20",
        "x-og-budget-scope": "key",
        "x-og-budget-window": "month",
        "x-og-budget-reset": "never",
        "x-og-model-trust": "reviewed",
        "x-og-degradation": JSON.stringify({
          policy: "best_effort",
          degraded: true,
          changes: [
            {
              field: "reasoning_effort",
              requested: "high",
              effective: null,
              action: "dropped",
              reason: "reasoning_not_supported",
            },
          ],
        }),
      },
    };
  });
  const router = new Router("openai/gpt-4o-mini", {
    mode: "gateway",
    baseUrl: "http://gw",
    gatewayApiKey: "gw-key",
    fetch: fetchImpl,
  });
  const models = await router.listModels();
  assert.equal(models.models[0].id, "openai/gpt-4o-mini");
  const geminiModels = await router.listModels("gemini");
  assert.equal(geminiModels.models[0].name, "models/openai/gpt-4o-mini");
  assert.equal((await router.getModel("openai/gpt-4o-mini")).availability, "available");
  assert.deepEqual((await router.limits()).data.budgets, [{ scope: "key" }]);
  const completion = await router.chat("hi");
  assert.equal(completion.gateway.requestId, "req-1");
  assert.equal(completion.gateway.budgetRemainingUsd, 12.5);
  assert.equal(completion.gateway.budgetLimitUsd, 20);
  assert.equal(completion.gateway.budgetScope, "key");
  assert.equal(completion.gateway.budgetWindow, "month");
  assert.equal(completion.gateway.budgetReset, "never");
  assert.equal(completion.gateway.modelTrust, "reviewed");
  assert.equal(completion.gateway.degradation?.degraded, true);
});

test("typed errors expose status, gateway code and provider details across dialects", async () => {
  for (const dialect of ["openai", "anthropic", "gemini"]) {
    let body: Record<string, unknown>;
    if (dialect === "openai") {
      body = {
        error: {
          message: "budget exceeded",
          type: "insufficient_quota",
          param: null,
          code: "budget_exceeded",
          provider: "openai",
          details: { remaining_usd: 0 },
          limit: { scope: "key", window: "month" },
        },
      };
    } else if (dialect === "anthropic") {
      body = {
        type: "error",
        error: {
          type: "billing_error",
          message: "budget exceeded",
          code: "budget_exceeded",
          provider: "anthropic",
          limit: { scope: "key" },
        },
        request_id: "req-ant",
      };
    } else {
      body = {
        error: {
          code: 402,
          message: "budget exceeded",
          status: "FAILED_PRECONDITION",
          details: [
            {
              "@type": "type.googleapis.com/google.rpc.ErrorInfo",
              reason: "budget_exceeded",
              domain: "opengateway",
              metadata: { provider: "google" },
            },
          ],
        },
      };
    }
    const { fetchImpl } = mockFetch(() => ({
      status: 402,
      body,
      headers: {
        "x-should-retry": "false",
        "x-og-error-code": "budget_exceeded",
        "x-request-id": "req-abc",
        "retry-after": "3",
        ...(dialect === "openai"
          ? { "x-og-available-providers": "openai,anthropic" }
          : {}),
      },
    }));
    const router = new Router("openai/gpt-4o-mini", {
      mode: "gateway",
      baseUrl: "http://gw",
      gatewayApiKey: "gw-key",
      retryPolicy: { maxAttempts: 3 },
      fetch: fetchImpl,
    });
    await assert.rejects(
      () =>
        dialect === "openai"
          ? router.chat("hi")
          : dialect === "anthropic"
            ? router.messages("hi")
            : router.generateContent("hi"),
      (error: unknown) => {
        assert.ok(error instanceof GatewayError);
        assert.equal(error.status, 402);
        assert.equal(error.code, "budget_exceeded");
        assert.equal(error.retryable, false);
        assert.equal(error.requestId, "req-abc");
        assert.equal(error.retryAfterSeconds, 3);
        if (dialect === "openai") {
          assert.equal(error.provider, "openai");
          assert.deepEqual(error.providerDetails.details, { remaining_usd: 0 });
          assert.deepEqual(error.providerDetails.available_providers, ["openai", "anthropic"]);
          assert.deepEqual(error.limit, { scope: "key", window: "month" });
        } else if (dialect === "anthropic") {
          assert.equal(error.provider, "anthropic");
          assert.equal(error.type, "billing_error");
          assert.deepEqual(error.limit, { scope: "key" });
        } else {
          assert.equal(
            ((error.providerDetails.details as Array<Record<string, unknown>>)[0]).reason,
            "budget_exceeded",
          );
          assert.equal(error.limit, undefined);
        }
        return true;
      },
    );
  }
});

test("retry policy backoff bounds, retry-after and 250ms-8s +/-25% jitter", () => {
  const policy = resolveRetryPolicy();
  assert.equal(policy.baseDelayMs, 250);
  assert.equal(policy.maxDelayMs, 8000);
  assert.equal(policy.jitter, 0.25);
  assert.equal(computeDelayMs(1, policy, { random: 0 }), 187.5);
  assert.equal(computeDelayMs(1, policy, { random: 1 }), 312.5);
  assert.equal(computeDelayMs(1, policy, { random: 0.5 }), 250);
  assert.equal(computeDelayMs(2, policy, { random: 0.5 }), 500);
  assert.equal(computeDelayMs(10, policy, { random: 0.5 }), 8000);
  assert.equal(computeDelayMs(10, policy, { random: 1 }), 8000);
  assert.equal(computeDelayMs(1, policy, { retryAfterSeconds: 1.75, random: 0 }), 1750);
  assert.throws(() => resolveRetryPolicy({ maxAttempts: 0 }));
  assert.throws(() => resolveRetryPolicy({ jitter: 1.5 }));
});

class FakeClient {
  provider: string;
  dialects = new Set(["openai"]);
  capabilities: Capabilities;
  failures: Error[];
  calls: Array<Record<string, unknown>> = [];
  streamCalls: Array<Record<string, unknown>> = [];
  streamPartialError = false;

  constructor(options: {
    provider?: string;
    failures?: Error[];
    capabilities?: Partial<Capabilities>;
    dialects?: string[];
  } = {}) {
    this.provider = options.provider ?? "fake";
    this.failures = [...(options.failures ?? [])];
    this.capabilities = {
      streaming: true,
      tools: true,
      structuredOutput: true,
      reasoning: true,
      images: true,
      files: false,
      webSearch: false,
      ...(options.capabilities ?? {}),
    };
    if (options.dialects) this.dialects = new Set(options.dialects);
  }

  capabilitiesFor(dialect: string): Capabilities {
    if (!this.dialects.has(dialect)) {
      return {
        streaming: false,
        tools: false,
        structuredOutput: false,
        reasoning: false,
        images: false,
        files: false,
        webSearch: false,
      };
    }
    return this.capabilities;
  }

  async request(_dialect: string, _request: Request, model: string): Promise<Completion> {
    this.calls.push({ model });
    if (this.failures.length) throw this.failures.shift();
    const completion: Completion = {
      text: `ok:${model}`,
      toolCalls: [],
      usage: { inputTokens: 1, outputTokens: 2, totalTokens: 3 },
      model,
      dialect: "openai",
      raw: {},
      headers: {},
      gateway: {
        structuredOutputFailed: false,
        availableProviders: [],
      },
      status: 200,
      json: () => ({}),
      parse: (parser) => parser({}),
    };
    return completion;
  }

  async *stream(_dialect: string, _request: Request, model: string): AsyncGenerator<StreamEvent> {
    this.streamCalls.push({ model });
    if (this.streamPartialError) {
      yield { type: "text_delta", text: "partial" };
      throw new GatewayError("upstream error", {
        status: 502,
        code: "upstream_error",
        retryable: true,
      });
    }
    if (this.failures.length) throw this.failures.shift();
    yield { type: "text_delta", text: "stream-ok" };
    yield { type: "done" };
  }

  close(): void {}
}

test("core router retries ordered routes, honours Retry-After and AllRoutesFailedError", async () => {
  const retryable = () =>
    new GatewayError("slow down", {
      status: 429,
      code: "rate_limited",
      retryable: true,
      retryAfterSeconds: 0.5,
    });
  const first = new FakeClient({ provider: "a", failures: [retryable(), retryable()] });
  const second = new FakeClient({ provider: "b" });
  const sleeps: number[] = [];
  const core = new CoreRouter(
    [
      new Route({ client: first as unknown as ProviderClient, model: "m1", name: "primary" }),
      new Route({ client: second as unknown as ProviderClient, model: "m2", name: "backup" }),
    ],
    {
      retryPolicy: { maxAttempts: 2, baseDelayMs: 250 },
      sleep: (ms) => {
        sleeps.push(ms);
      },
      random: () => 0.5,
    },
  );
  const completion = await core.complete("SECRET_PROMPT");
  assert.equal(completion.text, "ok:m2");
  assert.equal(first.calls.length, 2);
  assert.equal(second.calls.length, 1);
  assert.deepEqual(sleeps, [500]);

  const failingA = new FakeClient({
    provider: "a",
    failures: [
      new GatewayError("bad request", { status: 400, code: "invalid_request", retryable: false }),
      new GatewayError("bad request", { status: 400, code: "invalid_request", retryable: false }),
    ],
  });
  const failingB = new FakeClient({
    provider: "b",
    failures: [0, 1, 2].map(
      () =>
        new GatewayError("rate", {
          status: 429,
          code: "rate_limited",
          retryable: true,
          retryAfterSeconds: 0,
        }),
    ),
  });
  const core2 = new CoreRouter(
    [
      new Route({ client: failingA as unknown as ProviderClient, model: "m1", name: "primary" }),
      new Route({ client: failingB as unknown as ProviderClient, model: "m2", name: "backup" }),
    ],
    { retryPolicy: { maxAttempts: 3 }, sleep: () => {}, random: () => 0.5 },
  );
  await assert.rejects(
    () => core2.complete("hi"),
    (error: unknown) => {
      assert.ok(error instanceof AllRoutesFailedError);
      assert.deepEqual(
        error.attempts.map((a) => [a.route, a.attempt, a.code]),
        [
          ["primary", 1, "invalid_request"],
          ["backup", 1, "rate_limited"],
          ["backup", 2, "rate_limited"],
          ["backup", 3, "rate_limited"],
        ],
      );
      assert.ok(error.attempts.every((a) => a.dispatched));
      assert.equal(error.lastError?.code, "rate_limited");
      return true;
    },
  );
  assert.equal(failingA.calls.length, 1);
  assert.equal(failingB.calls.length, 3);
});

test("retry deadline bounds server-directed waits with fake clock", async () => {
  const defaults = resolveRetryPolicy();
  assert.equal(defaults.maxElapsedMs, 30000);
  assert.throws(() => resolveRetryPolicy({ maxElapsedMs: -1 }));

  for (const [delayMs, shouldRetry] of [
    [1500, true],
    [2000, true],
    [2500, false],
  ] as Array<[number, boolean]>) {
    let now = 0;
    const sleeps: number[] = [];
    const error = new GatewayError("maintenance", {
      status: 429,
      code: "rate_limited",
      retryable: true,
      retryAfterSeconds: delayMs / 1000,
    });
    const client = new FakeClient({ provider: "a", failures: [error] });
    const core = new CoreRouter(
      [new Route({ client: client as unknown as ProviderClient, model: "m1", name: "primary" })],
      {
        retryPolicy: { maxAttempts: 2, maxElapsedMs: 2000 },
        sleep: (ms) => {
          sleeps.push(ms);
          now += ms;
        },
        clock: () => now,
        random: () => 0.5,
      },
    );
    if (shouldRetry) {
      const completion = await core.complete("hi");
      assert.equal(completion.text, "ok:m1");
      assert.equal(client.calls.length, 2);
      assert.deepEqual(sleeps, [delayMs]);
    } else {
      await assert.rejects(
        () => core.complete("hi"),
        (caught: unknown) => {
          assert.ok(caught instanceof AllRoutesFailedError);
          assert.equal(client.calls.length, 1);
          assert.deepEqual(sleeps, []);
          const last = caught.lastError;
          assert.equal(last?.code, "rate_limited");
          assert.equal(last?.retryable, true);
          assert.equal(last?.retryAfterSeconds, delayMs / 1000);
          return true;
        },
      );
    }
  }
});

test("observers and sinks only receive metadata; hooks run", async () => {
  const memory = new MemorySink();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "og-sdk-"));
  const jsonlPath = path.join(dir, "events.jsonl");
  const jsonl = new JsonlSink(jsonlPath);
  const hookCalls: string[] = [];
  const hooks: Hooks = {
    beforeRequest: (ctx) => {
      hookCalls.push("before");
      return ctx.request;
    },
    afterResponse: () => {
      hookCalls.push("after");
    },
    onError: () => {
      hookCalls.push("error");
    },
    afterAttempt: () => {
      hookCalls.push("attempt");
    },
  };
  const client = new FakeClient({ provider: "a" });
  const core = new CoreRouter(
    [new Route({ client: client as unknown as ProviderClient, model: "m1", name: "primary" })],
    { observers: [memory], sinks: [jsonl], hooks },
  );
  await core.complete({
    messages: [{ role: "user", content: "SUPER_SECRET_PROMPT_TEXT" }],
    maxTokens: 10,
  });
  assert.deepEqual(
    memory.events.map((event) => event.event),
    ["attempt_started", "attempt_succeeded"],
  );
  const serialized = JSON.stringify(memory.events);
  assert.ok(!serialized.includes("SUPER_SECRET_PROMPT_TEXT"));
  assert.ok(!fs.readFileSync(jsonlPath, "utf8").includes("SUPER_SECRET"));
  const event = memory.events[0];
  assert.equal(event.route, "primary");
  assert.equal(event.provider, "a");
  assert.equal(event.model, "m1");
  assert.equal(event.dialect, "openai");
  assert.equal(event.attempt, 1);
  assert.deepEqual(hookCalls, ["before", "attempt", "after"]);
});

test("capability declarations prevent unsupported dispatch", async () => {
  const incapable = new FakeClient({ provider: "incapable", capabilities: { tools: false } });
  const capable = new FakeClient({ provider: "capable" });
  const core = new CoreRouter([
    new Route({ client: incapable as unknown as ProviderClient, model: "m1", name: "no-tools" }),
    new Route({ client: capable as unknown as ProviderClient, model: "m2", name: "with-tools" }),
  ]);
  const request: Request = {
    messages: [{ role: "user", content: "hi" }],
    tools: [{ name: "t" }],
  };
  const result = await core.complete(request);
  assert.equal(result.text, "ok:m2");
  assert.equal(incapable.calls.length, 0);
  assert.equal(capable.calls.length, 1);

  const only = new CoreRouter([
    new Route({ client: incapable as unknown as ProviderClient, model: "m1", name: "no-tools" }),
  ]);
  await assert.rejects(
    () => only.complete(request),
    (error: unknown) => {
      assert.ok(error instanceof AllRoutesFailedError);
      assert.equal(error.attempts[0].code, "unsupported");
      assert.equal(error.attempts[0].dispatched, false);
      assert.equal(error.attempts[0].param, "tools");
      return true;
    },
  );
  assert.equal(incapable.calls.length, 0);

  const streamIncapable = new FakeClient({
    provider: "no-stream",
    capabilities: { streaming: false },
  });
  const streamCore = new CoreRouter([
    new Route({
      client: streamIncapable as unknown as ProviderClient,
      model: "m1",
      name: "no-stream",
    }),
  ]);
  await assert.rejects(
    async () => {
      for await (const _event of streamCore.stream("hi")) {
        // no output expected
      }
    },
    (error: unknown) => {
      assert.ok(error instanceof AllRoutesFailedError);
      assert.equal(error.attempts[0].code, "unsupported");
      return true;
    },
  );
  assert.equal(streamIncapable.streamCalls.length, 0);

  const direct = new Router("openai/gpt-4o-mini", {
    mode: "direct",
    provider: "openai",
    providerApiKey: "k",
    fetch: mockFetch(() => ({ body: openaiOk() })).fetchImpl,
  });
  await assert.rejects(
    () => direct.messages("hi"),
    (error: unknown) => error instanceof GatewayError && error.code === "unsupported",
  );
});

test("streams get one attempt per route and do not fall back after output", async () => {
  const failing = new FakeClient({
    provider: "a",
    failures: [
      new GatewayError("rate", {
        status: 429,
        code: "rate_limited",
        retryable: true,
      }),
    ],
  });
  const working = new FakeClient({ provider: "b" });
  const core = new CoreRouter(
    [
      new Route({ client: failing as unknown as ProviderClient, model: "m1", name: "a" }),
      new Route({ client: working as unknown as ProviderClient, model: "m2", name: "b" }),
    ],
    { retryPolicy: { maxAttempts: 5 } },
  );
  const events: StreamEvent[] = [];
  for await (const event of core.stream("hi")) events.push(event);
  assert.ok(events.some((event) => event.type === "text_delta" && event.text === "stream-ok"));
  assert.equal(failing.streamCalls.length, 1);

  const partial = new FakeClient({ provider: "a" });
  partial.streamPartialError = true;
  const backup = new FakeClient({ provider: "b" });
  const core2 = new CoreRouter(
    [
      new Route({ client: partial as unknown as ProviderClient, model: "m1", name: "a" }),
      new Route({ client: backup as unknown as ProviderClient, model: "m2", name: "b" }),
    ],
    { retryPolicy: { maxAttempts: 3 } },
  );
  const stream = core2.stream("hi");
  const first = await stream.next();
  assert.equal(first.value.type, "text_delta");
  assert.equal(first.value.text, "partial");
  await assert.rejects(async () => {
    await stream.next();
  }, GatewayError);
  assert.equal(backup.streamCalls.length, 0);
});

test("real mock upstream integration for direct OpenAI unary, streaming, tools and structured output", async () => {
  const tokens = ["Hello", ", streaming", " world", "!"];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => {
      raw += chunk;
    });
    req.on("end", () => {
      const body = JSON.parse(raw || "{}") as Record<string, unknown>;
      if (!body.stream) {
        const messages = (body.messages as Array<Record<string, unknown>>) ?? [];
        const tools = (body.tools as Array<Record<string, unknown>>) ?? [];
        const toolResult = messages.find((m) => m.role === "tool");
        const responseFormat = body.response_format as Record<string, unknown> | undefined;
        const structured =
          responseFormat !== undefined &&
          (responseFormat.type === "json_object" || responseFormat.type === "json_schema");
        let message: Record<string, unknown> = { role: "assistant", content: tokens.join("") };
        let finishReason = "stop";
        if (tools.length && !toolResult) {
          const first = tools[0];
          const fn = (first.function as Record<string, unknown>) ?? first;
          const name = String(fn.name ?? "tool");
          const params = fn.parameters as Record<string, unknown> | undefined;
          const properties = params?.properties as Record<string, unknown> | undefined;
          const args = properties && "city" in properties ? JSON.stringify({ city: "Sydney" }) : "{}";
          message = {
            role: "assistant",
            content: null,
            tool_calls: [
              { id: "call_mock_1", type: "function", function: { name, arguments: args } },
            ],
          };
          finishReason = "tool_calls";
        } else if (tools.length && toolResult) {
          message = { role: "assistant", content: `tool:${String(toolResult.content ?? "")}` };
        } else if (structured) {
          message = { role: "assistant", content: JSON.stringify({ name: "Ada", age: 36 }) };
        }
        const payload = {
          id: "chatcmpl-mock",
          object: "chat.completion",
          created: 0,
          model: body.model,
          choices: [
            {
              index: 0,
              message,
              finish_reason: finishReason,
            },
          ],
          usage: { prompt_tokens: 1, completion_tokens: tokens.length, total_tokens: 1 + tokens.length },
        };
        res.writeHead(200, { "content-type": "application/json" });
        res.end(JSON.stringify(payload));
        return;
      }
      res.writeHead(200, {
        "content-type": "text/event-stream",
        "cache-control": "no-cache",
      });
      for (const token of tokens) {
        const chunk = {
          id: "chatcmpl-mock",
          object: "chat.completion.chunk",
          created: 0,
          model: body.model,
          choices: [{ index: 0, delta: { content: token }, finish_reason: null }],
        };
        res.write(`data: ${JSON.stringify(chunk)}\n\n`);
      }
      res.write("data: [DONE]\n\n");
      res.end();
    });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address === "object");
  try {
    const router = new Router("gpt-4o-mini", {
      mode: "direct",
      provider: "openai",
      providerApiKey: "provider-test",
      baseUrl: `http://127.0.0.1:${address.port}/v1`,
    });
    const reply = await router.chat("hi");
    assert.equal(reply.text, "Hello, streaming world!");
    assert.equal(reply.usage.totalTokens, 5);
    const events: StreamEvent[] = [];
    for await (const event of router.streamChat("hi")) events.push(event);
    assert.equal(
      events
        .filter((event) => event.type === "text_delta")
        .map((event) => event.text ?? "")
        .join(""),
      "Hello, streaming world!",
    );
    assert.equal(events[events.length - 1].type, "done");

    const toolResult = await router.toolLoop(
      {
        messages: [{ role: "user", content: "weather?" }],
        tools: [
          {
            name: "weather",
            description: "Get weather",
            parameters: { type: "object", properties: { city: { type: "string" } } },
          },
        ],
      },
      { weather: (args) => ({ temperature_c: 22, city: args.city }) },
    );
    assert.equal(toolResult.iterations, 2);
    assert.equal(
      toolResult.response.text,
      'tool:{"temperature_c":22,"city":"Sydney"}',
    );

    const structured = await router.structured(
      "extract",
      {
        schema: {
          type: "object",
          properties: { name: { type: "string" }, age: { type: "integer" } },
          required: ["name", "age"],
        },
      },
    );
    assert.deepEqual(structured.data, { name: "Ada", age: 36 });
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});
