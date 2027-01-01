use opengateway_sdk::clients::{
    HttpRequest, HttpResponse, ProviderClient, Transport, UreqTransport,
};
use opengateway_sdk::errors::{AllRoutesFailedError, GatewayError, OpenGatewayError};
use opengateway_sdk::features::ToolHandler;
use opengateway_sdk::router::{
    CoreRouter, HookContext, Hooks, JsonlSink, MemorySink, Route, Router, RouterOptions,
};
use opengateway_sdk::types::{
    BatchItem, Capabilities, Completion, Dialect, GatewayMetadata, Request, StreamBatch,
    StreamEvent, Tool, ToolCall, Usage,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

struct FakeTransport {
    handler: Box<dyn Fn(&HttpRequest) -> HttpResponse + Send + Sync>,
    requests: Mutex<Vec<HttpRequest>>,
}

impl FakeTransport {
    fn new(handler: impl Fn(&HttpRequest) -> HttpResponse + Send + Sync + 'static) -> Arc<Self> {
        Arc::new(Self {
            handler: Box::new(handler),
            requests: Mutex::new(Vec::new()),
        })
    }

    fn requests(&self) -> Vec<HttpRequest> {
        self.requests.lock().map(|r| r.clone()).unwrap_or_default()
    }
}

impl Transport for FakeTransport {
    fn send(&self, request: HttpRequest) -> Result<HttpResponse, GatewayError> {
        if let Ok(mut guard) = self.requests.lock() {
            guard.push(request.clone());
        }
        Ok((self.handler)(&request))
    }
}

fn json_response(status: u16, body: Value, headers: Vec<(&str, &str)>) -> HttpResponse {
    HttpResponse {
        status,
        headers: headers
            .into_iter()
            .map(|(k, v)| (k.to_lowercase(), v.to_string()))
            .collect(),
        body: body.to_string(),
    }
}

fn sse_response(body: &str, headers: Vec<(&str, &str)>) -> HttpResponse {
    let mut all = headers
        .into_iter()
        .map(|(k, v)| (k.to_lowercase(), v.to_string()))
        .collect::<HashMap<_, _>>();
    all.insert("content-type".to_string(), "text/event-stream".to_string());
    HttpResponse {
        status: 200,
        headers: all,
        body: body.to_string(),
    }
}

fn openai_ok(text: &str, tool_calls: Option<Vec<Value>>) -> Value {
    let mut message = json!({"role": "assistant", "content": text});
    if let Some(calls) = &tool_calls {
        message["tool_calls"] = json!(calls);
    }
    json!({
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "openai/gpt-4o-mini",
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": if tool_calls.is_some() { "tool_calls" } else { "stop" }
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    })
}

fn parse_body(request: &HttpRequest) -> Value {
    serde_json::from_str(request.body.as_deref().unwrap_or("{}")).unwrap_or(Value::Null)
}

#[test]
fn gateway_all_four_dialects_unary_auth_and_payloads() {
    for dialect in ["openai", "responses", "anthropic", "gemini"] {
        let transport = FakeTransport::new(move |_request| match dialect {
            "openai" => json_response(200, openai_ok("chat-hello", None), vec![]),
            "responses" => json_response(
                200,
                json!({
                    "id": "resp_1",
                    "object": "response",
                    "status": "completed",
                    "model": "openai/gpt-4o-mini",
                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "responses-hello"}]}],
                    "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
                }),
                vec![],
            ),
            "anthropic" => json_response(
                200,
                json!({
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "openai/gpt-4o-mini",
                    "content": [{"type": "text", "text": "messages-hello"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 2}
                }),
                vec![],
            ),
            _ => json_response(
                200,
                json!({
                    "responseId": "g1",
                    "modelVersion": "openai/gpt-4o-mini",
                    "candidates": [{"content": {"role": "model", "parts": [{"text": "gemini-hello"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5}
                }),
                vec![],
            ),
        });
        let options = RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::gateway("http://gw:8080", "gw-key")
        };
        let router = Router::new("openai/gpt-4o-mini", options).unwrap();
        let request = Request {
            messages: vec![opengateway_sdk::types::Message::user(json!("hi"))],
            system: Some("be nice".to_string()),
            max_tokens: Some(64),
            ..Default::default()
        };
        let completion = match dialect {
            "openai" => router.chat(request).unwrap(),
            "responses" => router.responses(request).unwrap(),
            "anthropic" => router.messages(request).unwrap(),
            _ => router.generate_content(request).unwrap(),
        };
        let expected = match dialect {
            "openai" => "chat-hello",
            "responses" => "responses-hello",
            "anthropic" => "messages-hello",
            _ => "gemini-hello",
        };
        assert_eq!(completion.text, expected);
        assert_eq!(completion.usage.input_tokens, 3);
        assert_eq!(completion.usage.output_tokens, 2);
        assert_eq!(completion.usage.total_tokens, 5);
        let requests = transport.requests();
        let cap = &requests[0];
        match dialect {
            "openai" => {
                assert!(cap.url.ends_with("/v1/chat/completions"));
                assert_eq!(cap.header("authorization"), Some("Bearer gw-key"));
            }
            "responses" => {
                assert!(cap.url.ends_with("/v1/responses"));
                assert_eq!(cap.header("authorization"), Some("Bearer gw-key"));
            }
            "anthropic" => {
                assert!(cap.url.ends_with("/v1/messages"));
                assert_eq!(cap.header("x-api-key"), Some("gw-key"));
                assert_eq!(cap.header("anthropic-version"), Some("2023-06-01"));
                assert_eq!(cap.header("authorization"), None);
            }
            _ => {
                assert!(cap
                    .url
                    .contains("/v1/models/openai/gpt-4o-mini:generateContent"));
                assert_eq!(cap.header("x-goog-api-key"), Some("gw-key"));
                assert_eq!(cap.header("authorization"), None);
            }
        }
        let body = parse_body(cap);
        if dialect != "gemini" {
            assert_eq!(body["model"], "openai/gpt-4o-mini");
        } else {
            assert!(body.get("model").is_none());
            assert_eq!(body["contents"][0]["parts"][0]["text"], "hi");
            assert_eq!(body["generationConfig"]["maxOutputTokens"], 64);
        }
    }
}

#[test]
fn direct_and_gateway_switch_only_constructor_options() {
    let gateway_transport =
        FakeTransport::new(|_| json_response(200, openai_ok("from-gateway", None), vec![]));
    let direct_transport =
        FakeTransport::new(|_| json_response(200, openai_ok("from-provider", None), vec![]));
    let gateway = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(gateway_transport.clone()),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let direct = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(direct_transport.clone()),
            ..RouterOptions::direct(
                "openai",
                Some("provider-key".to_string()),
                Some("http://provider/v1".to_string()),
            )
        },
    )
    .unwrap();
    assert_eq!(
        gateway.chat(Request::from_prompt("hi")).unwrap().text,
        "from-gateway"
    );
    assert_eq!(
        direct.chat(Request::from_prompt("hi")).unwrap().text,
        "from-provider"
    );
    let gw = &gateway_transport.requests()[0];
    assert_eq!(gw.url, "http://gw/v1/chat/completions");
    assert_eq!(gw.header("authorization"), Some("Bearer gw-key"));
    assert_eq!(parse_body(gw)["model"], "openai/gpt-4o-mini");
    let dp = &direct_transport.requests()[0];
    assert_eq!(dp.url, "http://provider/v1/chat/completions");
    assert_eq!(dp.header("authorization"), Some("Bearer provider-key"));
    assert_eq!(parse_body(dp)["model"], "gpt-4o-mini");

    let err = Router::new(
        "m",
        RouterOptions {
            mode: opengateway_sdk::router::RouterMode::Gateway,
            base_url: Some("http://gw".to_string()),
            gateway_api_key: Some("g".to_string()),
            provider_api_key: Some("p".to_string()),
            ..Default::default()
        },
    )
    .err()
    .unwrap();
    assert!(err.to_string().contains("gateway_api_key"));
    let err = Router::new(
        "m",
        RouterOptions {
            mode: opengateway_sdk::router::RouterMode::Direct,
            provider: Some("openai".to_string()),
            provider_api_key: Some("p".to_string()),
            gateway_api_key: Some("g".to_string()),
            ..Default::default()
        },
    )
    .err()
    .unwrap();
    assert!(err.to_string().contains("provider_api_key"));
    assert!(Router::new("m", RouterOptions::default()).is_err());
    assert!(Router::new("m", RouterOptions::direct("openai", None, None)).is_err());
}

#[test]
fn direct_provider_clients_endpoints_and_auth() {
    let transport = FakeTransport::new(|request| {
        if request.url.contains("anthropic.com") {
            json_response(
                200,
                json!({
                    "id": "m1", "type": "message", "role": "assistant",
                    "content": [{"type": "text", "text": "a"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}
                }),
                vec![],
            )
        } else if request.url.contains("generativelanguage") {
            json_response(
                200,
                json!({"candidates": [{"content": {"parts": [{"text": "g"}]}, "finishReason": "STOP"}]}),
                vec![],
            )
        } else {
            json_response(200, openai_ok("c", None), vec![])
        }
    });
    let anthropic = Router::new(
        "anthropic/claude-3-5-sonnet",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::direct("anthropic", Some("ant-key".to_string()), None)
        },
    )
    .unwrap();
    assert_eq!(
        anthropic.messages(Request::from_prompt("hi")).unwrap().text,
        "a"
    );
    let google = Router::new(
        "google/gemini-2.0-flash",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::direct("google", Some("goog-key".to_string()), None)
        },
    )
    .unwrap();
    assert_eq!(
        google
            .generate_content(Request::from_prompt("hi"))
            .unwrap()
            .text,
        "g"
    );
    let local = Router::new(
        "local/llama3",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::direct("local", None, Some("http://localhost:11434/v1".to_string()))
        },
    )
    .unwrap();
    assert_eq!(local.chat(Request::from_prompt("hi")).unwrap().text, "c");
    let requests = transport.requests();
    assert_eq!(requests[0].url, "https://api.anthropic.com/v1/messages");
    assert_eq!(requests[0].header("x-api-key"), Some("ant-key"));
    assert_eq!(parse_body(&requests[0])["model"], "claude-3-5-sonnet");
    assert_eq!(
        requests[1].url,
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"
    );
    assert_eq!(requests[1].header("x-goog-api-key"), Some("goog-key"));
    assert_eq!(requests[1].header("authorization"), None);
    assert_eq!(
        requests[2].url,
        "http://localhost:11434/v1/chat/completions"
    );
    assert_eq!(requests[2].header("authorization"), None);
    assert_eq!(parse_body(&requests[2])["model"], "llama3");
}

fn stream_frames(dialect: &str) -> String {
    match dialect {
        "openai" => concat!(
            "data: {\"choices\":[{\"delta\":{\"content\":\"Hel\"},\"finish_reason\":null}]}\n\n",
            "data: {\"choices\":[{\"delta\":{\"content\":\"lo\"},\"finish_reason\":\"stop\"}]}\n\n",
            "data: [DONE]\n\n"
        )
        .to_string(),
        "responses" => concat!(
            "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"Hel\"}\n\n",
            "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"lo\"}\n\n",
            "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r1\",\"status\":\"completed\",\"usage\":{\"input_tokens\":1,\"output_tokens\":2,\"total_tokens\":3}}}\n\n"
        )
        .to_string(),
        "anthropic" => concat!(
            "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m1\",\"usage\":{\"input_tokens\":1,\"output_tokens\":0}}}\n\n",
            "event: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
            "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hel\"}}\n\n",
            "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"lo\"}}\n\n",
            "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":2}}\n\n",
            "event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
        )
        .to_string(),
        _ => concat!(
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"Hel\"}]}}]}\n\n",
            "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"lo\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":1,\"candidatesTokenCount\":2,\"totalTokenCount\":3}}\n\n"
        )
        .to_string(),
    }
}

#[test]
fn streaming_all_dialects_and_typed_error_frame() {
    for dialect in ["openai", "responses", "anthropic", "gemini"] {
        let frames = stream_frames(dialect);
        let transport = FakeTransport::new(move |_| {
            sse_response(
                &frames,
                vec![
                    ("x-request-id", "req-stream"),
                    ("x-og-budget-remaining-usd", "4.5"),
                ],
            )
        });
        let router = Router::new(
            "openai/gpt-4o-mini",
            RouterOptions {
                transport: Some(transport),
                ..RouterOptions::gateway("http://gw", "gw-key")
            },
        )
        .unwrap();
        let events = match dialect {
            "openai" => router.stream_chat(Request::from_prompt("hi")).unwrap(),
            "responses" => router.stream_responses(Request::from_prompt("hi")).unwrap(),
            "anthropic" => router.stream_messages(Request::from_prompt("hi")).unwrap(),
            _ => router
                .stream_generate_content(Request::from_prompt("hi"))
                .unwrap(),
        };
        let text: String = events
            .iter()
            .filter(|event| event.event_type == "text_delta")
            .filter_map(|event| event.text.clone())
            .collect();
        assert_eq!(text, "Hello");
        let done = events
            .iter()
            .find(|event| event.event_type == "done")
            .unwrap();
        let gateway = done.gateway.as_ref().unwrap();
        assert_eq!(gateway.request_id.as_deref(), Some("req-stream"));
        assert_eq!(gateway.budget_remaining_usd, Some(4.5));
    }
    let error_transport = FakeTransport::new(|_| {
        sse_response(
            concat!(
                "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"},\"finish_reason\":null}]}\n\n",
                "data: {\"error\":{\"message\":\"upstream provider error\",\"type\":\"upstream_error\",\"param\":null,\"code\":\"upstream_error\"}}\n\n",
                "data: [DONE]\n\n"
            ),
            vec![],
        )
    });
    let router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(error_transport),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let error = router
        .stream_chat(Request::from_prompt("hi"))
        .err()
        .unwrap();
    match error {
        OpenGatewayError::Gateway(gateway) => {
            assert_eq!(gateway.code, "upstream_error");
            assert_eq!(gateway.status, 502);
            assert!(gateway.retryable);
        }
        other => panic!("expected gateway error, got {other}"),
    }
}

#[derive(Debug, Deserialize, PartialEq)]
struct Person {
    name: String,
    age: u32,
}

#[test]
fn structured_output_typed_parsing_and_dialect_translation() {
    let transport = FakeTransport::new(|_| {
        json_response(
            200,
            openai_ok("{\"name\":\"Ada\",\"age\":36}", None),
            vec![],
        )
    });
    let router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let schema = json!({
        "type": "object",
        "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "required": ["name", "age"]
    });
    let result: opengateway_sdk::types::StructuredResult<Person> = router
        .structured(Request::from_prompt("extract"), Some(schema.clone()), None)
        .unwrap();
    assert_eq!(
        result.data,
        Person {
            name: "Ada".to_string(),
            age: 36
        }
    );
    assert_eq!(result.text, "{\"name\":\"Ada\",\"age\":36}");
    let requests = transport.requests();
    assert_eq!(
        parse_body(&requests[0])["response_format"],
        json!({"type": "json_schema", "json_schema": {"name": "response", "schema": schema}})
    );
    let _ = router
        .responses(Request::from_prompt("x").with_schema(schema.clone()))
        .unwrap();
    let _ = router
        .messages(Request::from_prompt("x").with_schema(schema.clone()))
        .unwrap();
    let _ = router
        .generate_content(Request::from_prompt("x").with_schema(schema.clone()))
        .unwrap();
    let requests = transport.requests();
    assert_eq!(
        parse_body(&requests[1])["text"]["format"]["type"],
        "json_schema"
    );
    assert_eq!(
        parse_body(&requests[2])["output_config"]["format"]["type"],
        "json_schema"
    );
    assert_eq!(
        parse_body(&requests[3])["generationConfig"]["responseSchema"],
        schema
    );

    let bad_transport =
        FakeTransport::new(|_| json_response(200, openai_ok("not json", None), vec![]));
    let bad_router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(bad_transport),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let error = bad_router
        .structured::<Person>(
            Request::from_prompt("x"),
            Some(json!({"type": "object"})),
            None,
        )
        .err()
        .unwrap();
    assert!(matches!(
        error,
        OpenGatewayError::StructuredOutputParse { .. }
    ));
}

#[test]
fn tool_loop_and_conversation_and_batch() {
    let counter = Arc::new(AtomicUsize::new(0));
    let counter_clone = counter.clone();
    let transport = FakeTransport::new(move |request| {
        let body = parse_body(request);
        let messages = body["messages"].as_array().cloned().unwrap_or_default();
        if request.url.ends_with("/v1/messages") {
            if messages.len() == 1 {
                return json_response(
                    200,
                    json!({
                        "id": "m1", "type": "message", "role": "assistant",
                        "content": [{"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Sydney"}}],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 1, "output_tokens": 1}
                    }),
                    vec![],
                );
            }
            return json_response(
                200,
                json!({
                    "id": "m2", "type": "message", "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}
                }),
                vec![],
            );
        }
        if request.url.ends_with("/v1/chat/completions") {
            let n = counter_clone.fetch_add(1, Ordering::SeqCst);
            if n == 0 {
                return json_response(
                    200,
                    openai_ok(
                        "",
                        Some(vec![json!({
                            "id": "call_1", "type": "function",
                            "function": {"name": "weather", "arguments": "{\"city\":\"Sydney\"}"}
                        })]),
                    ),
                    vec![],
                );
            }
            return json_response(200, openai_ok("It is 22C in Sydney", None), vec![]);
        }
        json_response(200, openai_ok("ok", None), vec![])
    });
    let router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let mut handlers: HashMap<String, ToolHandler> = HashMap::new();
    handlers.insert(
        "weather".to_string(),
        Box::new(|args| {
            let city = args
                .get("city")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            Ok(json!({"temperature_c": 22, "city": city}))
        }),
    );
    let request = Request::from_prompt("weather?").with_tools(vec![Tool::new(
        "weather",
        "Get weather",
        json!({"type": "object", "properties": {"city": {"type": "string"}}}),
    )]);
    let result = router
        .tool_loop(request.clone(), &handlers, None, 8)
        .unwrap();
    assert_eq!(result.iterations, 2);
    assert_eq!(result.response.text, "It is 22C in Sydney");
    let requests = transport.requests();
    let follow_up = parse_body(&requests[1]);
    assert_eq!(follow_up["messages"][2]["role"], "tool");
    assert_eq!(follow_up["messages"][2]["tool_call_id"], "call_1");
    assert_eq!(follow_up["tools"][0]["type"], "function");

    let anthropic_router = Router::new(
        "anthropic/claude-3-5-sonnet",
        RouterOptions {
            transport: Some(transport.clone()),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let result2 = anthropic_router
        .tool_loop(request.clone(), &handlers, Some(Dialect::Anthropic), 8)
        .unwrap();
    assert_eq!(result2.response.text, "done");
    let requests = transport.requests();
    let ant_first = parse_body(&requests[requests.len() - 2]);
    assert_eq!(ant_first["tools"][0]["input_schema"]["type"], "object");
    let ant_second = parse_body(&requests[requests.len() - 1]);
    assert_eq!(
        ant_second["messages"][2]["content"][0]["type"],
        "tool_result"
    );

    let conversation_transport = FakeTransport::new(|request| {
        let messages = parse_body(request)["messages"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        let last = messages
            .last()
            .and_then(|m| m.get("content"))
            .and_then(|v| v.as_str())
            .unwrap_or("");
        json_response(200, openai_ok(&format!("reply:{last}"), None), vec![])
    });
    let conv_router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(conversation_transport.clone()),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let mut conv = conv_router.conversation(Some("concise".to_string()), None);
    assert_eq!(conv.send("first").unwrap().text, "reply:first");
    assert_eq!(conv.send("second").unwrap().text, "reply:second");
    assert_eq!(conv.len(), 4);
    let mut forked = conv.fork();
    assert_eq!(forked.len(), 4);
    forked.clear();
    assert_eq!(forked.len(), 0);
    assert_eq!(conv.len(), 4);
    let reqs = conversation_transport.requests();
    let second_messages = parse_body(&reqs[1])["messages"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert_eq!(second_messages[0]["content"], "concise");
    assert_eq!(second_messages[1]["content"], "first");

    let batch_transport = FakeTransport::new(|request| {
        let messages = parse_body(request)["messages"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        let last = messages
            .last()
            .and_then(|m| m.get("content"))
            .and_then(|v| v.as_str())
            .unwrap_or("");
        if last == "boom" {
            return json_response(
                402,
                json!({"error": {"message": "budget exceeded", "type": "insufficient_quota", "param": null, "code": "budget_exceeded"}}),
                vec![("x-should-retry", "false"), ("x-request-id", "req-budget")],
            );
        }
        json_response(200, openai_ok(&format!("ok:{last}"), None), vec![])
    });
    let batch_router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(batch_transport),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let items: Vec<BatchItem> = batch_router
        .batch(
            vec![
                Request::from_prompt("a"),
                Request::from_prompt("boom"),
                Request::from_prompt("c"),
            ],
            None,
            2,
            false,
        )
        .unwrap();
    assert_eq!(items.len(), 3);
    assert_eq!(items[0].index, 0);
    assert!(items[0].ok());
    assert_eq!(items[0].response.as_ref().unwrap().text, "ok:a");
    assert!(!items[1].ok());
    assert!(items[1].error.as_ref().unwrap().contains("budget_exceeded"));
    assert_eq!(items[2].response.as_ref().unwrap().text, "ok:c");
    assert!(batch_router
        .batch(vec![Request::from_prompt("boom")], None, 1, true)
        .is_err());
}

#[test]
fn models_limits_and_gateway_headers() {
    let transport = FakeTransport::new(|request| {
        if request.url.contains("/v1/models/openai/gpt-4o-mini") {
            return json_response(
                200,
                json!({"id": "openai/gpt-4o-mini", "availability": "available"}),
                vec![],
            );
        }
        if request.url.contains("/v1/models") {
            if request.header("x-goog-api-key").is_some() {
                return json_response(
                    200,
                    json!({"models": [{"name": "models/openai/gpt-4o-mini"}]}),
                    vec![],
                );
            }
            return json_response(
                200,
                json!({"object": "list", "data": [{"id": "openai/gpt-4o-mini", "dialect": "openai", "providers": [{"id": "openai"}]}]}),
                vec![],
            );
        }
        if request.url.ends_with("/v1/limits") {
            return json_response(
                200,
                json!({"budgets": [{"scope": "key"}], "rate_limits": []}),
                vec![],
            );
        }
        json_response(
            200,
            openai_ok("hi", None),
            vec![
                ("x-request-id", "req-1"),
                ("x-og-budget-remaining-usd", "12.5"),
                ("x-og-budget-limit-usd", "20"),
                ("x-og-budget-scope", "key"),
                ("x-og-budget-window", "month"),
                ("x-og-budget-reset", "never"),
                ("x-og-model-trust", "reviewed"),
                (
                    "x-og-degradation",
                    "{\"policy\":\"best_effort\",\"degraded\":true}",
                ),
            ],
        )
    });
    let router = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(transport),
            ..RouterOptions::gateway("http://gw", "gw-key")
        },
    )
    .unwrap();
    let models = router.list_models(None, false).unwrap();
    assert_eq!(models.models[0]["id"], "openai/gpt-4o-mini");
    let gemini = router.list_models(Some(Dialect::Gemini), false).unwrap();
    assert_eq!(gemini.models[0]["name"], "models/openai/gpt-4o-mini");
    let single = router.get_model("openai/gpt-4o-mini", None).unwrap();
    assert_eq!(single["availability"], "available");
    let limits = router.limits().unwrap();
    assert_eq!(limits.data["budgets"][0]["scope"], "key");
    let completion = router.chat(Request::from_prompt("hi")).unwrap();
    assert_eq!(completion.gateway.request_id.as_deref(), Some("req-1"));
    assert_eq!(completion.gateway.budget_remaining_usd, Some(12.5));
    assert_eq!(completion.gateway.budget_limit_usd, Some(20.0));
    assert_eq!(completion.gateway.budget_scope.as_deref(), Some("key"));
    assert_eq!(completion.gateway.budget_window.as_deref(), Some("month"));
    assert_eq!(completion.gateway.budget_reset.as_deref(), Some("never"));
    assert_eq!(completion.gateway.model_trust.as_deref(), Some("reviewed"));
    assert_eq!(
        completion.gateway.degradation.as_ref().unwrap()["degraded"],
        true
    );
}

#[test]
fn typed_errors_status_code_provider_details_all_dialects() {
    for dialect in ["openai", "anthropic", "gemini"] {
        let body = match dialect {
            "openai" => json!({
                "error": {
                    "message": "budget exceeded",
                    "type": "insufficient_quota",
                    "param": null,
                    "code": "budget_exceeded",
                    "provider": "openai",
                    "details": {"remaining_usd": 0},
                    "limit": {"scope": "key", "window": "month"}
                }
            }),
            "anthropic" => json!({
                "type": "error",
                "error": {
                    "type": "billing_error",
                    "message": "budget exceeded",
                    "code": "budget_exceeded",
                    "provider": "anthropic",
                    "limit": {"scope": "key"}
                },
                "request_id": "req-ant"
            }),
            _ => json!({
                "error": {
                    "code": 402,
                    "message": "budget exceeded",
                    "status": "FAILED_PRECONDITION",
                    "details": [{
                        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "budget_exceeded",
                        "domain": "opengateway",
                        "metadata": {"provider": "google"}
                    }]
                }
            }),
        };
        let transport = FakeTransport::new(move |_| {
            json_response(
                402,
                body.clone(),
                vec![
                    ("x-should-retry", "false"),
                    ("x-og-error-code", "budget_exceeded"),
                    ("x-request-id", "req-abc"),
                    ("retry-after", "3"),
                ],
            )
        });
        let router = Router::new(
            "openai/gpt-4o-mini",
            RouterOptions {
                transport: Some(transport),
                retry_policy: Some(opengateway_sdk::RetryPolicy {
                    max_attempts: 3,
                    ..Default::default()
                }),
                ..RouterOptions::gateway("http://gw", "gw-key")
            },
        )
        .unwrap();
        let error = match dialect {
            "openai" => router.chat(Request::from_prompt("hi")).err().unwrap(),
            "anthropic" => router.messages(Request::from_prompt("hi")).err().unwrap(),
            _ => router
                .generate_content(Request::from_prompt("hi"))
                .err()
                .unwrap(),
        };
        match error {
            OpenGatewayError::Gateway(gateway) => {
                assert_eq!(gateway.status, 402);
                assert_eq!(gateway.code, "budget_exceeded");
                assert!(!gateway.retryable);
                assert_eq!(gateway.request_id.as_deref(), Some("req-abc"));
                assert_eq!(gateway.retry_after_seconds, Some(3.0));
                if dialect == "openai" {
                    assert_eq!(gateway.provider.as_deref(), Some("openai"));
                    assert_eq!(gateway.provider_details["details"]["remaining_usd"], 0);
                    assert_eq!(gateway.limit.as_ref().unwrap()["scope"], "key");
                } else if dialect == "anthropic" {
                    assert_eq!(gateway.provider.as_deref(), Some("anthropic"));
                    assert_eq!(gateway.error_type.as_deref(), Some("billing_error"));
                    assert_eq!(gateway.limit.as_ref().unwrap()["scope"], "key");
                } else {
                    assert_eq!(
                        gateway.provider_details["details"][0]["reason"],
                        "budget_exceeded"
                    );
                    assert!(gateway.limit.is_none());
                }
            }
            other => panic!("expected gateway error, got {other}"),
        }
    }
}

#[test]
fn retry_policy_backoff_bounds_and_retry_after() {
    let policy = opengateway_sdk::RetryPolicy::default();
    assert_eq!(policy.max_attempts, 3);
    assert_eq!(policy.base_delay_ms, 250.0);
    assert_eq!(policy.max_delay_ms, 8000.0);
    assert_eq!(policy.jitter, 0.25);
    assert!((policy.compute_delay_ms(1, None, Some(0.0)) - 187.5).abs() < 1e-9);
    assert!((policy.compute_delay_ms(1, None, Some(1.0)) - 312.5).abs() < 1e-9);
    assert!((policy.compute_delay_ms(1, None, Some(0.5)) - 250.0).abs() < 1e-9);
    assert!((policy.compute_delay_ms(2, None, Some(0.5)) - 500.0).abs() < 1e-9);
    assert_eq!(policy.compute_delay_ms(10, None, Some(0.5)), 8000.0);
    assert_eq!(policy.compute_delay_ms(10, None, Some(1.0)), 8000.0);
    assert_eq!(policy.compute_delay_ms(1, Some(1.75), Some(0.0)), 1750.0);
    assert!(opengateway_sdk::RetryPolicy {
        max_attempts: 0,
        ..Default::default()
    }
    .validate()
    .is_err());
    assert!(opengateway_sdk::RetryPolicy {
        jitter: 1.5,
        ..Default::default()
    }
    .validate()
    .is_err());
}

#[test]
fn retry_deadline_bounds_server_directed_waits() {
    let defaults = opengateway_sdk::RetryPolicy::default();
    assert_eq!(defaults.max_elapsed_ms, 30000.0);
    assert!(opengateway_sdk::RetryPolicy {
        max_elapsed_ms: -1.0,
        ..Default::default()
    }
    .validate()
    .is_err());

    for (delay_ms, should_retry) in [(1500.0_f64, true), (2000.0, true), (2500.0, false)] {
        let now = Arc::new(Mutex::new(0.0_f64));
        let sleeps = Arc::new(Mutex::new(Vec::<u64>::new()));
        let now_clock = now.clone();
        let now_sleep = now.clone();
        let sleeps_clone = sleeps.clone();
        let mut error = GatewayError::new("maintenance", "rate_limited")
            .with_status(429)
            .with_retryable(true);
        error.retry_after_seconds = Some(delay_ms / 1000.0);
        let client = FakeClient::new("a", vec![error]);
        let core = CoreRouter::new(vec![
            Route::new(client.clone(), "m1").with_name("primary"),
        ])
        .with_retry_policy(opengateway_sdk::RetryPolicy {
            max_attempts: 2,
            max_elapsed_ms: 2000.0,
            ..Default::default()
        })
        .with_clock(move || *now_clock.lock().unwrap())
        .with_sleep(move |ms| {
            sleeps_clone.lock().unwrap().push(ms);
            *now_sleep.lock().unwrap() += ms as f64;
        })
        .with_random(|| 0.5);
        if should_retry {
            let completion = core.complete("hi", Dialect::OpenAi).unwrap();
            assert_eq!(completion.text, "ok:m1");
            assert_eq!(client.calls.load(Ordering::SeqCst), 2);
            assert_eq!(*sleeps.lock().unwrap(), vec![delay_ms as u64]);
        } else {
            let error = core.complete("hi", Dialect::OpenAi).err().unwrap();
            assert_eq!(client.calls.load(Ordering::SeqCst), 1);
            assert!(sleeps.lock().unwrap().is_empty());
            match error {
                OpenGatewayError::AllRoutesFailed(failed) => {
                    let last = failed.last_error.unwrap();
                    assert_eq!(last.code, "rate_limited");
                    assert!(last.retryable);
                    assert_eq!(last.retry_after_seconds, Some(delay_ms / 1000.0));
                }
                other => panic!("expected AllRoutesFailed, got {other}"),
            }
        }
    }
}

struct FakeClient {
    provider: String,
    dialects: Vec<Dialect>,
    capabilities: Capabilities,
    failures: Mutex<Vec<GatewayError>>,
    calls: AtomicUsize,
    stream_calls: AtomicUsize,
    partial_error: bool,
}

impl FakeClient {
    fn new(provider: &str, failures: Vec<GatewayError>) -> Arc<Self> {
        Arc::new(Self {
            provider: provider.to_string(),
            dialects: vec![Dialect::OpenAi],
            capabilities: Capabilities::default(),
            failures: Mutex::new(failures),
            calls: AtomicUsize::new(0),
            stream_calls: AtomicUsize::new(0),
            partial_error: false,
        })
    }

    fn with_capabilities(self: Arc<Self>, capabilities: Capabilities) -> Arc<Self> {
        Arc::new(FakeClient {
            provider: self.provider.clone(),
            dialects: self.dialects.clone(),
            capabilities,
            failures: Mutex::new(std::mem::take(&mut *self.failures.lock().unwrap())),
            calls: AtomicUsize::new(0),
            stream_calls: AtomicUsize::new(0),
            partial_error: self.partial_error,
        })
    }

    fn with_partial_error() -> Arc<Self> {
        Arc::new(Self {
            provider: "a".to_string(),
            dialects: vec![Dialect::OpenAi],
            capabilities: Capabilities::default(),
            failures: Mutex::new(Vec::new()),
            calls: AtomicUsize::new(0),
            stream_calls: AtomicUsize::new(0),
            partial_error: true,
        })
    }

    fn pop_failure(&self) -> Option<GatewayError> {
        self.failures.lock().ok().and_then(|mut guard| {
            if guard.is_empty() {
                None
            } else {
                Some(guard.remove(0))
            }
        })
    }
}

impl ProviderClient for FakeClient {
    fn provider(&self) -> &str {
        &self.provider
    }
    fn dialects(&self) -> &[Dialect] {
        &self.dialects
    }
    fn capabilities(&self) -> Capabilities {
        self.capabilities.clone()
    }
    fn request(
        &self,
        dialect: Dialect,
        _request: &Request,
        model: &str,
    ) -> Result<Completion, GatewayError> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        if let Some(error) = self.pop_failure() {
            return Err(error);
        }
        Ok(Completion {
            text: format!("ok:{model}"),
            tool_calls: Vec::new(),
            finish_reason: Some("stop".to_string()),
            usage: Usage {
                input_tokens: 1,
                output_tokens: 2,
                total_tokens: 3,
            },
            model: Some(model.to_string()),
            response_id: None,
            dialect,
            raw: json!({}),
            headers: HashMap::new(),
            gateway: GatewayMetadata::default(),
            status: 200,
        })
    }
    fn stream(
        &self,
        _dialect: Dialect,
        _request: &Request,
        _model: &str,
    ) -> Result<StreamBatch, GatewayError> {
        self.stream_calls.fetch_add(1, Ordering::SeqCst);
        if self.partial_error {
            let mut event = StreamEvent::default();
            event.event_type = "text_delta".to_string();
            event.text = Some("partial".to_string());
            return Ok(StreamBatch {
                events: vec![event],
                error: Some(GatewayError::new("upstream error", "upstream_error").with_status(502)),
            });
        }
        if let Some(error) = self.pop_failure() {
            return Err(error);
        }
        let mut event = StreamEvent::default();
        event.event_type = "text_delta".to_string();
        event.text = Some("stream-ok".to_string());
        let mut done = StreamEvent::default();
        done.event_type = "done".to_string();
        Ok(StreamBatch {
            events: vec![event, done],
            error: None,
        })
    }
}

#[test]
fn core_router_retries_ordered_routes_and_all_routes_failed() {
    let retryable = || {
        let mut err = GatewayError::new("slow down", "rate_limited")
            .with_status(429)
            .with_retryable(true);
        err.retry_after_seconds = Some(0.5);
        err
    };
    let first = FakeClient::new("a", vec![retryable(), retryable()]);
    let second = FakeClient::new("b", vec![]);
    let sleeps = Arc::new(Mutex::new(Vec::<u64>::new()));
    let sleeps_clone = sleeps.clone();
    let core = CoreRouter::new(vec![
        Route::new(first.clone(), "m1").with_name("primary"),
        Route::new(second.clone(), "m2").with_name("backup"),
    ])
    .with_retry_policy(opengateway_sdk::RetryPolicy {
        max_attempts: 2,
        ..Default::default()
    })
    .with_sleep(move |ms| sleeps_clone.lock().unwrap().push(ms))
    .with_random(|| 0.5);
    let completion = core.complete("SECRET_PROMPT", Dialect::OpenAi).unwrap();
    assert_eq!(completion.text, "ok:m2");
    assert_eq!(first.calls.load(Ordering::SeqCst), 2);
    assert_eq!(second.calls.load(Ordering::SeqCst), 1);
    assert_eq!(*sleeps.lock().unwrap(), vec![500]);

    let failing_a = FakeClient::new(
        "a",
        vec![
            GatewayError::new("bad request", "invalid_request")
                .with_status(400)
                .with_retryable(false),
            GatewayError::new("bad request", "invalid_request")
                .with_status(400)
                .with_retryable(false),
        ],
    );
    let rate = || {
        let mut err = GatewayError::new("rate", "rate_limited")
            .with_status(429)
            .with_retryable(true);
        err.retry_after_seconds = Some(0.0);
        err
    };
    let failing_b = FakeClient::new("b", vec![rate(), rate(), rate()]);
    let core2 = CoreRouter::new(vec![
        Route::new(failing_a.clone(), "m1").with_name("primary"),
        Route::new(failing_b.clone(), "m2").with_name("backup"),
    ])
    .with_retry_policy(opengateway_sdk::RetryPolicy {
        max_attempts: 3,
        ..Default::default()
    })
    .with_sleep(|_| {})
    .with_random(|| 0.5);
    let error = core2.complete("hi", Dialect::OpenAi).err().unwrap();
    match error {
        OpenGatewayError::AllRoutesFailed(failed) => {
            let summary: Vec<(&str, usize, &str)> = failed
                .attempts
                .iter()
                .map(|a| (a.route.as_str(), a.attempt, a.error.code.as_str()))
                .collect();
            assert_eq!(
                summary,
                vec![
                    ("primary", 1, "invalid_request"),
                    ("backup", 1, "rate_limited"),
                    ("backup", 2, "rate_limited"),
                    ("backup", 3, "rate_limited"),
                ]
            );
            assert!(failed.attempts.iter().all(|a| a.dispatched));
            assert_eq!(failed.last_error.as_ref().unwrap().code, "rate_limited");
        }
        other => panic!("expected AllRoutesFailed, got {other}"),
    }
    assert_eq!(failing_a.calls.load(Ordering::SeqCst), 1);
    assert_eq!(failing_b.calls.load(Ordering::SeqCst), 3);
}

#[test]
fn observers_sinks_only_receive_metadata_and_hooks_run() {
    let memory = Arc::new(MemorySink::new());
    let path = std::env::temp_dir().join(format!(
        "og-sdk-{}-events.jsonl",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let jsonl = Arc::new(JsonlSink::new(path.clone()));
    let hook_calls = Arc::new(Mutex::new(Vec::<String>::new()));
    let hc_before = hook_calls.clone();
    let hc_after = hook_calls.clone();
    let hc_attempt = hook_calls.clone();
    let hooks = Hooks {
        before_request: Some(Arc::new(move |ctx: &HookContext| {
            hc_before.lock().unwrap().push("before".to_string());
            Some(ctx.request.clone())
        })),
        after_response: Some(Arc::new(move |_, _| {
            hc_after.lock().unwrap().push("after".to_string());
        })),
        on_error: None,
        after_attempt: Some(Arc::new(move |_, _| {
            hc_attempt.lock().unwrap().push("attempt".to_string());
        })),
    };
    let client = FakeClient::new("a", vec![]);
    let core = CoreRouter::new(vec![Route::new(client, "m1").with_name("primary")])
        .with_observers(vec![memory.clone()])
        .with_sinks(vec![jsonl])
        .with_hooks(hooks);
    let request = Request {
        messages: vec![opengateway_sdk::types::Message::user(json!(
            "SUPER_SECRET_PROMPT_TEXT"
        ))],
        max_tokens: Some(10),
        ..Default::default()
    };
    core.complete(request, Dialect::OpenAi).unwrap();
    let events = memory.events();
    let kinds: Vec<&str> = events
        .iter()
        .map(|e| e["event"].as_str().unwrap())
        .collect();
    assert_eq!(kinds, vec!["attempt_started", "attempt_succeeded"]);
    let serialized = serde_json::to_string(&events).unwrap();
    assert!(!serialized.contains("SUPER_SECRET_PROMPT_TEXT"));
    let file_text = std::fs::read_to_string(&path).unwrap();
    assert!(!file_text.contains("SUPER_SECRET"));
    let _ = std::fs::remove_file(&path);
    let event = &events[0];
    assert_eq!(event["route"], "primary");
    assert_eq!(event["provider"], "a");
    assert_eq!(event["model"], "m1");
    assert_eq!(event["dialect"], "openai");
    assert_eq!(event["attempt"], 1);
    assert_eq!(
        *hook_calls.lock().unwrap(),
        vec!["before", "attempt", "after"]
    );
}

#[test]
fn capability_declarations_prevent_dispatch() {
    let incapable = FakeClient::new("incapable", vec![]).with_capabilities(Capabilities {
        tools: false,
        ..Default::default()
    });
    let capable = FakeClient::new("capable", vec![]);
    let core = CoreRouter::new(vec![
        Route::new(incapable.clone(), "m1").with_name("no-tools"),
        Route::new(capable.clone(), "m2").with_name("with-tools"),
    ]);
    let request = Request::from_prompt("hi").with_tools(vec![Tool::new(
        "t",
        "",
        json!({"type": "object", "properties": {}}),
    )]);
    let result = core.complete(request.clone(), Dialect::OpenAi).unwrap();
    assert_eq!(result.text, "ok:m2");
    assert_eq!(incapable.calls.load(Ordering::SeqCst), 0);
    assert_eq!(capable.calls.load(Ordering::SeqCst), 1);

    let only = CoreRouter::new(vec![
        Route::new(incapable.clone(), "m1").with_name("no-tools")
    ]);
    let error = only
        .complete(request.clone(), Dialect::OpenAi)
        .err()
        .unwrap();
    match error {
        OpenGatewayError::AllRoutesFailed(failed) => {
            assert_eq!(failed.attempts[0].code(), "unsupported");
            assert!(!failed.attempts[0].dispatched);
            assert_eq!(failed.attempts[0].param(), Some("tools"));
        }
        other => panic!("expected AllRoutesFailed, got {other}"),
    }
    assert_eq!(incapable.calls.load(Ordering::SeqCst), 0);

    let stream_incapable = FakeClient::new("no-stream", vec![]).with_capabilities(Capabilities {
        streaming: false,
        ..Default::default()
    });
    let stream_core = CoreRouter::new(vec![
        Route::new(stream_incapable.clone(), "m1").with_name("no-stream")
    ]);
    let error = stream_core.stream("hi", Dialect::OpenAi).err().unwrap();
    match error {
        OpenGatewayError::AllRoutesFailed(failed) => {
            assert_eq!(failed.attempts[0].code(), "unsupported");
        }
        other => panic!("expected AllRoutesFailed, got {other}"),
    }
    assert_eq!(stream_incapable.stream_calls.load(Ordering::SeqCst), 0);

    let transport = FakeTransport::new(|_| json_response(200, openai_ok("hi", None), vec![]));
    let direct = Router::new(
        "openai/gpt-4o-mini",
        RouterOptions {
            transport: Some(transport),
            ..RouterOptions::direct("openai", Some("k".to_string()), None)
        },
    )
    .unwrap();
    let error = direct.messages(Request::from_prompt("hi")).err().unwrap();
    match error {
        OpenGatewayError::Gateway(gateway) => assert_eq!(gateway.code, "unsupported"),
        other => panic!("expected gateway unsupported, got {other}"),
    }
}

#[test]
fn streams_one_attempt_per_route_and_no_fallback_after_output() {
    let rate = {
        let mut err = GatewayError::new("rate", "rate_limited")
            .with_status(429)
            .with_retryable(true);
        err.retry_after_seconds = Some(0.0);
        err
    };
    let failing = FakeClient::new("a", vec![rate]);
    let working = FakeClient::new("b", vec![]);
    let core = CoreRouter::new(vec![
        Route::new(failing.clone(), "m1").with_name("a"),
        Route::new(working.clone(), "m2").with_name("b"),
    ])
    .with_retry_policy(opengateway_sdk::RetryPolicy {
        max_attempts: 5,
        ..Default::default()
    });
    let events = core.stream("hi", Dialect::OpenAi).unwrap();
    assert!(events
        .iter()
        .any(|e| e.event_type == "text_delta" && e.text.as_deref() == Some("stream-ok")));
    assert_eq!(failing.stream_calls.load(Ordering::SeqCst), 1);

    let partial = FakeClient::with_partial_error();
    let backup = FakeClient::new("b", vec![]);
    let core2 = CoreRouter::new(vec![
        Route::new(partial.clone(), "m1").with_name("a"),
        Route::new(backup.clone(), "m2").with_name("b"),
    ])
    .with_retry_policy(opengateway_sdk::RetryPolicy {
        max_attempts: 3,
        ..Default::default()
    });
    let error = core2.stream("hi", Dialect::OpenAi).err().unwrap();
    match error {
        OpenGatewayError::Gateway(gateway) => assert_eq!(gateway.code, "upstream_error"),
        other => panic!("expected gateway error, got {other}"),
    }
    assert_eq!(backup.stream_calls.load(Ordering::SeqCst), 0);
}

#[test]
fn real_mock_upstream_integration_unary_stream_tools_and_structured() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let tokens = vec!["Hello", ", streaming", " world", "!"];
    let server = std::thread::spawn(move || {
        for _ in 0..5 {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buffer = Vec::new();
            let mut temp = [0u8; 1024];
            let mut header_end = None;
            let mut content_length = 0usize;
            loop {
                let n = stream.read(&mut temp).unwrap();
                if n == 0 {
                    break;
                }
                buffer.extend_from_slice(&temp[..n]);
                if header_end.is_none() {
                    if let Some(pos) = buffer.windows(4).position(|w| w == b"\r\n\r\n") {
                        header_end = Some(pos + 4);
                        let headers = String::from_utf8_lossy(&buffer[..pos]).to_lowercase();
                        for line in headers.lines() {
                            if let Some(value) = line.strip_prefix("content-length:") {
                                content_length = value.trim().parse().unwrap_or(0);
                            }
                        }
                    }
                }
                if let Some(end) = header_end {
                    if buffer.len() >= end + content_length {
                        break;
                    }
                }
            }
            let end = header_end.unwrap();
            let body = String::from_utf8_lossy(&buffer[end..end + content_length]).to_string();
            let parsed: Value = serde_json::from_str(&body).unwrap_or(json!({}));
            let streaming = parsed["stream"].as_bool().unwrap_or(false);
            let (content_type, payload) = if !streaming {
                let messages = parsed["messages"].as_array().cloned().unwrap_or_default();
                let tools = parsed["tools"].as_array().cloned().unwrap_or_default();
                let tool_result = messages
                    .iter()
                    .find(|m| m["role"].as_str() == Some("tool"))
                    .cloned();
                let structured = matches!(
                    parsed["response_format"]["type"].as_str(),
                    Some("json_object" | "json_schema")
                );
                let (message, finish_reason) = if !tools.is_empty() && tool_result.is_none() {
                    let first = tools[0].clone();
                    let fn_value = if first["function"].is_object() {
                        first["function"].clone()
                    } else {
                        first.clone()
                    };
                    let name = fn_value["name"].as_str().unwrap_or("tool");
                    let has_city = fn_value["parameters"]["properties"]["city"].is_object();
                    let arguments = if has_city {
                        "{\"city\":\"Sydney\"}"
                    } else {
                        "{}"
                    };
                    (
                        json!({
                            "role": "assistant",
                            "content": null,
                            "tool_calls": [{
                                "id": "call_mock_1",
                                "type": "function",
                                "function": {"name": name, "arguments": arguments}
                            }]
                        }),
                        "tool_calls",
                    )
                } else if !tools.is_empty() && tool_result.is_some() {
                    let content = tool_result.unwrap()["content"]
                        .as_str()
                        .unwrap_or("")
                        .to_string();
                    (
                        json!({"role": "assistant", "content": format!("tool:{content}")}),
                        "stop",
                    )
                } else if structured {
                    (
                        json!({"role": "assistant", "content": "{\"name\":\"Ada\",\"age\":36}"}),
                        "stop",
                    )
                } else {
                    (
                        json!({"role": "assistant", "content": tokens.join("")}),
                        "stop",
                    )
                };
                (
                    "application/json",
                    json!({
                        "id": "chatcmpl-mock",
                        "object": "chat.completion",
                        "created": 0,
                        "model": parsed["model"],
                        "choices": [{
                            "index": 0,
                            "message": message,
                            "finish_reason": finish_reason
                        }],
                        "usage": {"prompt_tokens": 1, "completion_tokens": tokens.len(), "total_tokens": 1 + tokens.len()}
                    })
                    .to_string(),
                )
            } else {
                let mut sse = String::new();
                for token in &tokens {
                    sse.push_str(&format!(
                        "data: {}\n\n",
                        json!({
                            "id": "chatcmpl-mock",
                            "object": "chat.completion.chunk",
                            "created": 0,
                            "model": parsed["model"],
                            "choices": [{"index": 0, "delta": {"content": token}, "finish_reason": null}]
                        })
                    ));
                }
                sse.push_str("data: [DONE]\n\n");
                ("text/event-stream", sse)
            };
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                payload.len()
            );
            stream.write_all(response.as_bytes()).unwrap();
            stream.flush().unwrap();
        }
    });
    let router = Router::new(
        "gpt-4o-mini",
        RouterOptions {
            transport: Some(Arc::new(UreqTransport::new(5))),
            ..RouterOptions::direct(
                "openai",
                Some("provider-test".to_string()),
                Some(format!("http://127.0.0.1:{port}/v1")),
            )
        },
    )
    .unwrap();
    let reply = router.chat(Request::from_prompt("hi")).unwrap();
    assert_eq!(reply.text, "Hello, streaming world!");
    assert_eq!(reply.usage.total_tokens, 5);
    let events = router.stream_chat(Request::from_prompt("hi")).unwrap();
    let text: String = events
        .iter()
        .filter(|event| event.event_type == "text_delta")
        .filter_map(|event| event.text.clone())
        .collect();
    assert_eq!(text, "Hello, streaming world!");

    let mut handlers: HashMap<String, ToolHandler> = HashMap::new();
    handlers.insert(
        "weather".to_string(),
        Box::new(|args| {
            let city = args
                .get("city")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            Ok(json!({"temperature_c": 22, "city": city}))
        }),
    );
    let tool_result = router
        .tool_loop(
            Request::from_prompt("weather?").with_tools(vec![Tool::new(
                "weather",
                "Get weather",
                json!({"type": "object", "properties": {"city": {"type": "string"}}}),
            )]),
            &handlers,
            None,
            8,
        )
        .unwrap();
    assert_eq!(tool_result.iterations, 2);
    assert!(tool_result.response.text.starts_with("tool:"));
    assert!(tool_result.response.text.contains("temperature_c"));

    let structured: opengateway_sdk::types::StructuredResult<Person> = router
        .structured(
            Request::from_prompt("extract"),
            Some(json!({
                "type": "object",
                "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                "required": ["name", "age"]
            })),
            None,
        )
        .unwrap();
    assert_eq!(
        structured.data,
        Person {
            name: "Ada".to_string(),
            age: 36
        }
    );
    server.join().unwrap();
}

// Keep imports used so `cargo test` warns less about intentional API surface in tests.
#[allow(dead_code)]
fn _unused_types(_: StreamEvent, _: ToolCall, _: AllRoutesFailedError, _: Duration) {}
