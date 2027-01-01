# OpenGateway Rust SDK

Official Rust client for OpenGateway's four dialects, with a high-level
`Router` and lower-level ordered-route `CoreRouter`. Blocking HTTP transport
via `ureq` with Rustls; tests can inject a custom `Transport`.

## Install

```toml
[dependencies]
opengateway-sdk = "0.1"
```

## Router: gateway mode vs direct-provider mode

```rust
use opengateway_sdk::{Request, Router, RouterOptions};

// Gateway mode: gateway API key only
let router = Router::new(
    "openai/gpt-4o-mini",
    RouterOptions::gateway("http://localhost:8080", "sk-og-..."),
)?;

// Direct provider mode: provider key only; same model ID and calls
// let direct = Router::new(
//     "openai/gpt-4o-mini",
//     RouterOptions::direct("openai", Some("sk-...".into()), None),
// )?;

let reply = router.chat(Request::from_prompt("Hi"))?;
println!("{:?}", reply.text);
```

All four dialects are available on the same router. Direct-provider mode only
supports dialects the provider speaks (OpenAI: chat + responses, Anthropic:
messages, Google: Gemini, compatible/local: chat by default).

```rust
router.chat(Request::from_prompt("hi"))?;             // POST /v1/chat/completions
router.responses(Request::from_prompt("hi"))?;        // POST /v1/responses
router.messages(Request::from_prompt("hi"))?;         // POST /v1/messages
router.generate_content(Request::from_prompt("hi"))?; // POST /v1/models/{model}:generateContent
```

Streaming parses the dialect SSE frames into `StreamEvent` values
(`text_delta`, `thinking_delta`, `tool_call_delta`, `usage`, `done`):

```rust
for event in router.stream_chat(Request::from_prompt("Count to three"))? {
    if event.event_type == "text_delta" {
        print!("{}", event.text.unwrap_or_default());
    }
}
```

## Structured output with typed parsing

```rust
use serde::Deserialize;
use serde_json::json;

#[derive(Debug, Deserialize)]
struct Person { name: String, age: u32 }

let schema = json!({
    "type": "object",
    "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
    "required": ["name", "age"]
});
let result: opengateway_sdk::StructuredResult<Person> = router.structured(
    Request::from_prompt("Extract the person as JSON"),
    Some(schema),
    None,
)?;
assert_eq!(result.data.name, "Ada");
```

Request options translate to `response_format`, `text.format`,
`output_config.format` or `generationConfig.responseSchema` per dialect.
Invalid JSON or deserialization errors return
`OpenGatewayError::StructuredOutputParse` (code `structured_output_failed`).

## Tools, conversations and batch jobs

```rust
use opengateway_sdk::{Message, Request, Tool};
use serde_json::json;
use std::collections::HashMap;

let mut handlers: HashMap<String, opengateway_sdk::ToolHandler> = HashMap::new();
handlers.insert(
    "weather".to_string(),
    Box::new(|args| Ok(json!({"temperature_c": 22, "city": args["city"]}))),
);
let request = Request::from_prompt("Weather in Sydney?").with_tools(vec![
    Tool::new(
        "weather",
        "Get weather",
        json!({"type": "object", "properties": {"city": {"type": "string"}}}),
    ),
]);
let result = router.tool_loop(request, &handlers, None, 8)?;
println!("{}", result.response.text);

let mut conversation = router.conversation(Some("Be concise.".into()), None);
conversation.send("Hello")?;
conversation.send("What did I just say?")?;
println!("{}", conversation.messages().len());

let items = router.batch(
    vec![Request::from_prompt("one"), Request::from_prompt("two")],
    None,
    2,
    false,
)?;
```

## Models, limits and gateway headers

```rust
let models = router.list_models(None, false)?;
let limits = router.limits()?;
let completion = router.chat(Request::from_prompt("hi"))?;
println!("{:?}", completion.gateway.budget_remaining_usd);
println!("{:?}", completion.gateway.degradation);
```

## Errors and retry policy

```rust
use opengateway_sdk::{GatewayError, OpenGatewayError, RetryPolicy, Router, RouterOptions};

let options = RouterOptions {
    retry_policy: Some(RetryPolicy {
        max_attempts: 3,       // attempts per route including the first
        base_delay_ms: 250.0,  // 250ms base
        max_delay_ms: 8000.0,  // 8s cap
        jitter: 0.25,          // +/-25%
        max_elapsed_ms: 30000.0, // overall retry deadline
    }),
    ..RouterOptions::gateway("http://localhost:8080", "sk-...")
};
let router = Router::new("openai/gpt-4o-mini", options)?;
match router.chat("hi") {
    Ok(completion) => println!("{}", completion.text),
    Err(OpenGatewayError::Gateway(error)) => {
        println!("{} {} {:?} {:?}", error.status, error.code, error.param, error.provider_details);
    }
    Err(other) => eprintln!("{other}"),
}
```

Retries only happen for retryable failures (`x-should-retry: true` or the
ADR-005 table), respect `retry-after` / `retry-after-ms`, and never retry
`budget_exceeded` / `price_unavailable`. Waits beyond `max_elapsed_ms` are
not attempted; the retryable error keeps its timing metadata. Streams get
one attempt per route.

## Lower-level core router

```rust
use opengateway_sdk::{
    Capabilities, CoreRouter, MemorySink, OpenAICompatibleClient, Route,
};
use std::sync::Arc;

let client = Arc::new(OpenAICompatibleClient::new("http://localhost:11434/v1"));
let core = CoreRouter::new(vec![
    Route::new(client, "llama3")
        .with_name("local")
        .with_capabilities(Capabilities { tools: false, ..Default::default() }),
])
.with_retry_policy(RetryPolicy { max_attempts: 2, ..Default::default() })
.with_observers(vec![Arc::new(MemorySink::new())]);
let reply = core.complete("hi", opengateway_sdk::Dialect::OpenAi)?;
```

Routes are tried in order. Capability declarations prevent dispatch of
unsupported requests. `AllRoutesFailedError.attempts` carries per-attempt
failures including `dispatched: false` capability skips. Hooks are trusted
in-process; observers/sinks (`MemorySink`, `JsonlSink`, closures) receive
metadata only — never prompt text.