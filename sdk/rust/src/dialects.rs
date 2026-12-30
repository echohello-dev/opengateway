use crate::errors::{error_from_payload, parse_gateway_error, GatewayError, OpenGatewayError};
use crate::types::{
    content_to_text, Completion, Dialect, GatewayMetadata, Message, Request, StreamBatch,
    StreamEvent, ToolCall, Usage,
};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

const DEFAULT_ANTHROPIC_MAX_TOKENS: u64 = 1024;

fn object(value: &Value) -> Map<String, Value> {
    value.as_object().cloned().unwrap_or_default()
}

fn field_str(value: &Value, key: &str) -> Option<String> {
    value
        .get(key)
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
}

fn parse_arguments(value: &Value) -> Value {
    match value {
        Value::Object(_) => value.clone(),
        Value::String(text) => {
            if text.trim().is_empty() {
                json!({})
            } else {
                match serde_json::from_str::<Value>(text) {
                    Ok(Value::Object(map)) => Value::Object(map),
                    Ok(other) => json!({"value": other}),
                    Err(_) => json!({"_raw": text}),
                }
            }
        }
        Value::Null => json!({}),
        other => json!({"value": other}),
    }
}

fn args_string(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Null) | None => "{}".to_string(),
        Some(other) => other.to_string(),
    }
}

fn structured_format(
    request: &Request,
) -> Result<(Option<&'static str>, Option<Value>), OpenGatewayError> {
    if let Some(schema) = &request.schema {
        return Ok((Some("json_schema"), Some(schema.clone())));
    }
    let rf = match &request.response_format {
        Some(value) => value,
        None => return Ok((None, None)),
    };
    let obj = object(rf);
    let fmt_type = obj.get("type").and_then(|v| v.as_str());
    match fmt_type {
        None | Some("object") => Ok((Some("json_schema"), Some(rf.clone()))),
        Some("text") => Ok((None, None)),
        Some("json_object") => Ok((Some("json_object"), None)),
        Some("json_schema") => {
            let nested = obj.get("json_schema").and_then(|v| v.as_object());
            let schema = nested
                .and_then(|n| n.get("schema"))
                .cloned()
                .or_else(|| obj.get("schema").cloned());
            Ok((Some("json_schema"), schema))
        }
        Some("grammar") => Ok((Some("grammar"), None)),
        Some(other) => Err(OpenGatewayError::InvalidInput(format!(
            "unsupported response_format type: {other}"
        ))),
    }
}

fn schema_name(request: &Request) -> String {
    if let Some(name) = &request.schema_name {
        return name.clone();
    }
    if let Some(rf) = request.response_format.as_ref().and_then(|v| v.as_object()) {
        if let Some(name) = rf
            .get("json_schema")
            .and_then(|v| v.as_object())
            .and_then(|n| n.get("name"))
            .and_then(|v| v.as_str())
        {
            return name.to_string();
        }
        if let Some(name) = rf.get("name").and_then(|v| v.as_str()) {
            return name.to_string();
        }
    }
    "response".to_string()
}

fn system_text(request: &Request) -> String {
    let mut pieces = Vec::new();
    if let Some(system) = &request.system {
        pieces.push(system.clone());
    }
    for message in &request.messages {
        if message.role == "system" {
            pieces.push(content_to_text(&message.content));
        }
    }
    pieces
        .into_iter()
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n")
}

fn non_system_messages(request: &Request) -> Vec<&Message> {
    request
        .messages
        .iter()
        .filter(|message| message.role != "system")
        .collect()
}

fn tool_choice_name(choice: &Value) -> Option<String> {
    if let Some(name) = choice.get("name").and_then(|v| v.as_str()) {
        return Some(name.to_string());
    }
    choice
        .get("function")
        .and_then(|v| v.get("name"))
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
}

fn chat_response_format(request: &Request) -> Result<Option<Value>, OpenGatewayError> {
    let (kind, schema) = structured_format(request)?;
    Ok(match kind {
        None => None,
        Some("json_schema") => {
            let schema = schema.ok_or_else(|| {
                OpenGatewayError::InvalidInput(
                    "json_schema structured output requires a schema".to_string(),
                )
            })?;
            Some(json!({
                "type": "json_schema",
                "json_schema": {"name": schema_name(request), "schema": schema}
            }))
        }
        Some("grammar") => {
            let rf = request.response_format.clone().unwrap_or_else(|| json!({}));
            Some(json!({
                "type": "grammar",
                "grammar": rf.get("grammar").cloned().unwrap_or(rf)
            }))
        }
        Some(kind) => Some(json!({"type": kind})),
    })
}

fn openai_chat_payload(
    model: &str,
    request: &Request,
    stream: bool,
) -> Result<Value, OpenGatewayError> {
    let mut messages: Vec<Value> = Vec::new();
    if let Some(system) = &request.system {
        messages.push(json!({"role": "system", "content": system}));
    }
    for message in &request.messages {
        if message.role == "system" {
            messages.push(json!({"role": "system", "content": content_to_text(&message.content)}));
        } else if message.role == "tool" {
            messages.push(json!({
                "role": "tool",
                "tool_call_id": message.tool_call_id.clone().or_else(|| message.name.clone()).unwrap_or_default(),
                "content": content_to_text(&message.content)
            }));
        } else if message.role == "assistant" && !message.tool_calls.is_empty() {
            let calls: Vec<Value> = message
                .tool_calls
                .iter()
                .map(|call| {
                    json!({
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": if call.arguments.is_empty() { "{}".to_string() } else { call.arguments.clone() }
                        }
                    })
                })
                .collect();
            let text = content_to_text(&message.content);
            messages.push(json!({
                "role": "assistant",
                "content": if text.is_empty() { Value::Null } else { json!(text) },
                "tool_calls": calls
            }));
        } else {
            let mut entry = json!({"role": message.role, "content": message.content});
            if let Some(name) = &message.name {
                entry["name"] = json!(name);
            }
            messages.push(entry);
        }
    }
    let mut payload = request.extra.clone();
    payload.insert("model".to_string(), json!(model));
    payload.insert("messages".to_string(), json!(messages));
    if let Some(max_tokens) = request.max_tokens {
        payload.insert("max_tokens".to_string(), json!(max_tokens));
    }
    if let Some(temperature) = request.temperature {
        payload.insert("temperature".to_string(), json!(temperature));
    }
    if let Some(top_p) = request.top_p {
        payload.insert("top_p".to_string(), json!(top_p));
    }
    if let Some(effort) = &request.reasoning_effort {
        payload.insert("reasoning_effort".to_string(), json!(effort));
    }
    if !request.tools.is_empty() {
        let tools: Vec<Value> = request
            .tools
            .iter()
            .map(|tool| {
                json!({
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters
                    }
                })
            })
            .collect();
        payload.insert("tools".to_string(), json!(tools));
    }
    if let Some(choice) = &request.tool_choice {
        let value = match choice {
            Value::Object(_) => {
                if let Some(name) = tool_choice_name(choice) {
                    json!({"type": "function", "function": {"name": name}})
                } else {
                    choice.clone()
                }
            }
            other => other.clone(),
        };
        payload.insert("tool_choice".to_string(), value);
    }
    if let Some(rf) = chat_response_format(request)? {
        payload.insert("response_format".to_string(), rf);
    }
    payload.insert("stream".to_string(), json!(stream));
    Ok(Value::Object(payload))
}

fn responses_payload(
    model: &str,
    request: &Request,
    stream: bool,
) -> Result<Value, OpenGatewayError> {
    let instructions = system_text(request);
    let mut items: Vec<Value> = Vec::new();
    for message in non_system_messages(request) {
        if message.role == "tool" {
            items.push(json!({
                "type": "function_call_output",
                "call_id": message.tool_call_id.clone().or_else(|| message.name.clone()).unwrap_or_default(),
                "output": content_to_text(&message.content)
            }));
        } else if message.role == "assistant" {
            let text = content_to_text(&message.content);
            if !text.is_empty() {
                items.push(json!({"role": "assistant", "content": text}));
            }
            for call in &message.tool_calls {
                items.push(json!({
                    "type": "function_call",
                    "call_id": call.id,
                    "name": call.name,
                    "arguments": if call.arguments.is_empty() { "{}".to_string() } else { call.arguments.clone() }
                }));
            }
        } else {
            let mut item = json!({"role": message.role, "content": message.content});
            if let Some(name) = &message.name {
                item["name"] = json!(name);
            }
            items.push(item);
        }
    }
    let mut payload = request.extra.clone();
    payload.insert("model".to_string(), json!(model));
    payload.insert("input".to_string(), json!(items));
    if !instructions.is_empty() {
        payload.insert("instructions".to_string(), json!(instructions));
    }
    if let Some(max_tokens) = request.max_tokens {
        payload.insert("max_output_tokens".to_string(), json!(max_tokens));
    }
    if let Some(temperature) = request.temperature {
        payload.insert("temperature".to_string(), json!(temperature));
    }
    if let Some(top_p) = request.top_p {
        payload.insert("top_p".to_string(), json!(top_p));
    }
    if let Some(effort) = &request.reasoning_effort {
        payload.insert("reasoning".to_string(), json!({"effort": effort}));
    }
    if !request.tools.is_empty() {
        let tools: Vec<Value> = request
            .tools
            .iter()
            .map(|tool| {
                json!({
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters
                })
            })
            .collect();
        payload.insert("tools".to_string(), json!(tools));
    }
    if let Some(choice) = &request.tool_choice {
        let value = match choice {
            Value::Object(_) => {
                if let Some(name) = tool_choice_name(choice) {
                    json!({"type": "function", "name": name})
                } else {
                    choice.clone()
                }
            }
            other => other.clone(),
        };
        payload.insert("tool_choice".to_string(), value);
    }
    let (kind, schema) = structured_format(request)?;
    match kind {
        Some("json_object") => {
            payload.insert(
                "text".to_string(),
                json!({"format": {"type": "json_object"}}),
            );
        }
        Some("json_schema") => {
            let schema = schema.ok_or_else(|| {
                OpenGatewayError::InvalidInput(
                    "json_schema structured output requires a schema".to_string(),
                )
            })?;
            payload.insert(
                "text".to_string(),
                json!({"format": {
                    "type": "json_schema",
                    "name": schema_name(request),
                    "schema": schema
                }}),
            );
        }
        Some("grammar") => {
            let rf = request.response_format.clone().unwrap_or_else(|| json!({}));
            payload.insert(
                "text".to_string(),
                json!({"format": {"type": "grammar", "grammar": rf.get("grammar").cloned().unwrap_or(rf)}}),
            );
        }
        _ => {}
    }
    payload.insert("stream".to_string(), json!(stream));
    Ok(Value::Object(payload))
}

fn anthropic_payload(
    model: &str,
    request: &Request,
    stream: bool,
) -> Result<Value, OpenGatewayError> {
    let mut messages: Vec<Value> = Vec::new();
    for message in non_system_messages(request) {
        if message.role == "tool" {
            let block = json!({
                "type": "tool_result",
                "tool_use_id": message.tool_call_id.clone().or_else(|| message.name.clone()).unwrap_or_default(),
                "content": content_to_text(&message.content)
            });
            let can_append = messages
                .last()
                .map(|last| {
                    last.get("role").and_then(|v| v.as_str()) == Some("user")
                        && last.get("content").map(|v| v.is_array()).unwrap_or(false)
                })
                .unwrap_or(false);
            if can_append {
                if let Some(last) = messages.last_mut() {
                    if let Some(content) = last.get_mut("content").and_then(|v| v.as_array_mut()) {
                        content.push(block);
                    }
                }
            } else {
                messages.push(json!({"role": "user", "content": [block]}));
            }
        } else if message.role == "assistant" {
            if !message.tool_calls.is_empty() {
                let mut blocks: Vec<Value> = Vec::new();
                let text = content_to_text(&message.content);
                if !text.is_empty() {
                    blocks.push(json!({"type": "text", "text": text}));
                }
                for call in &message.tool_calls {
                    blocks.push(json!({
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": parse_arguments(&Value::String(call.arguments.clone()))
                    }));
                }
                messages.push(json!({"role": "assistant", "content": blocks}));
            } else {
                messages.push(json!({
                    "role": "assistant",
                    "content": content_to_text(&message.content)
                }));
            }
        } else if message.role == "user" {
            messages.push(json!({"role": "user", "content": message.content}));
        } else {
            return Err(OpenGatewayError::InvalidInput(format!(
                "unsupported Anthropic message role: {}",
                message.role
            )));
        }
    }
    let mut payload = request.extra.clone();
    payload.insert("model".to_string(), json!(model));
    payload.insert("messages".to_string(), json!(messages));
    let system = system_text(request);
    if !system.is_empty() {
        payload.insert("system".to_string(), json!(system));
    }
    payload.insert(
        "max_tokens".to_string(),
        json!(request.max_tokens.unwrap_or(DEFAULT_ANTHROPIC_MAX_TOKENS)),
    );
    if let Some(temperature) = request.temperature {
        payload.insert("temperature".to_string(), json!(temperature));
    }
    if let Some(top_p) = request.top_p {
        payload.insert("top_p".to_string(), json!(top_p));
    }
    if !request.tools.is_empty() {
        let tools: Vec<Value> = request
            .tools
            .iter()
            .map(|tool| {
                json!({
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters
                })
            })
            .collect();
        payload.insert("tools".to_string(), json!(tools));
    }
    if let Some(choice) = &request.tool_choice {
        let value = match choice {
            Value::String(s) => match s.as_str() {
                "auto" => json!({"type": "auto"}),
                "required" | "any" => json!({"type": "any"}),
                "none" => json!({"type": "none"}),
                _ => choice.clone(),
            },
            Value::Object(_) => {
                if let Some(name) = tool_choice_name(choice) {
                    json!({"type": "tool", "name": name})
                } else {
                    choice.clone()
                }
            }
            other => other.clone(),
        };
        payload.insert("tool_choice".to_string(), value);
    }
    let (kind, schema) = structured_format(request)?;
    let mut output_config = payload
        .get("output_config")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    match kind {
        Some("json_object") => {
            output_config.insert("format".to_string(), json!({"type": "json_object"}));
        }
        Some("json_schema") => {
            let schema = schema.ok_or_else(|| {
                OpenGatewayError::InvalidInput(
                    "json_schema structured output requires a schema".to_string(),
                )
            })?;
            output_config.insert(
                "format".to_string(),
                json!({"type": "json_schema", "schema": schema, "name": schema_name(request)}),
            );
        }
        Some("grammar") => {
            let rf = request.response_format.clone().unwrap_or_else(|| json!({}));
            output_config.insert(
                "format".to_string(),
                json!({"type": "grammar", "grammar": rf.get("grammar").cloned().unwrap_or(rf)}),
            );
        }
        _ => {}
    }
    if let Some(effort) = &request.reasoning_effort {
        output_config.insert("effort".to_string(), json!(effort));
    }
    if !output_config.is_empty() {
        payload.insert("output_config".to_string(), Value::Object(output_config));
    }
    payload.insert("stream".to_string(), json!(stream));
    Ok(Value::Object(payload))
}

fn gemini_payload(model: &str, request: &Request) -> Result<Value, OpenGatewayError> {
    let _ = model;
    let mut contents: Vec<Value> = Vec::new();
    let mut call_names: HashMap<String, String> = HashMap::new();
    for message in non_system_messages(request) {
        if message.role == "tool" {
            let text = content_to_text(&message.content);
            let mut response_value = parse_arguments(&Value::String(text.clone()));
            if response_value
                .as_object()
                .map(|m| m.is_empty())
                .unwrap_or(true)
                && !text.is_empty()
            {
                response_value = json!({"content": text});
            }
            let name = message
                .name
                .clone()
                .or_else(|| {
                    message
                        .tool_call_id
                        .as_ref()
                        .and_then(|id| call_names.get(id).cloned())
                })
                .or_else(|| message.tool_call_id.clone())
                .unwrap_or_else(|| "tool".to_string());
            contents.push(json!({
                "role": "user",
                "parts": [{"functionResponse": {"name": name, "response": response_value}}]
            }));
        } else if message.role == "assistant" {
            let mut parts: Vec<Value> = Vec::new();
            let text = content_to_text(&message.content);
            if !text.is_empty() {
                parts.push(json!({"text": text}));
            }
            for call in &message.tool_calls {
                call_names.insert(call.id.clone(), call.name.clone());
                parts.push(json!({
                    "functionCall": {
                        "name": call.name,
                        "args": parse_arguments(&Value::String(call.arguments.clone()))
                    }
                }));
            }
            if parts.is_empty() {
                parts.push(json!({"text": ""}));
            }
            contents.push(json!({"role": "model", "parts": parts}));
        } else if message.role == "user" {
            let parts: Vec<Value> = match &message.content {
                Value::String(text) => vec![json!({"text": text})],
                Value::Array(items) => {
                    let mut parts = Vec::new();
                    for item in items {
                        if let Some(text) = item.as_str() {
                            parts.push(json!({"text": text}));
                        } else if item.get("type").and_then(|v| v.as_str()) == Some("text") {
                            parts.push(
                                json!({"text": item.get("text").cloned().unwrap_or(json!(""))}),
                            );
                        }
                    }
                    if parts.is_empty() {
                        parts.push(json!({"text": content_to_text(&message.content)}));
                    }
                    parts
                }
                other => vec![json!({"text": content_to_text(other)})],
            };
            contents.push(json!({"role": "user", "parts": parts}));
        } else {
            return Err(OpenGatewayError::InvalidInput(format!(
                "unsupported Gemini message role: {}",
                message.role
            )));
        }
    }
    let mut payload = request.extra.clone();
    payload.insert("contents".to_string(), json!(contents));
    let system = system_text(request);
    if !system.is_empty() {
        payload.insert(
            "systemInstruction".to_string(),
            json!({"parts": [{"text": system}]}),
        );
    }
    let mut generation_config = payload
        .get("generationConfig")
        .and_then(|v| v.as_object())
        .cloned()
        .unwrap_or_default();
    if let Some(max_tokens) = request.max_tokens {
        generation_config.insert("maxOutputTokens".to_string(), json!(max_tokens));
    }
    if let Some(temperature) = request.temperature {
        generation_config.insert("temperature".to_string(), json!(temperature));
    }
    if let Some(top_p) = request.top_p {
        generation_config.insert("topP".to_string(), json!(top_p));
    }
    let (kind, schema) = structured_format(request)?;
    match kind {
        Some("json_schema") => {
            let schema = schema.ok_or_else(|| {
                OpenGatewayError::InvalidInput(
                    "json_schema structured output requires a schema".to_string(),
                )
            })?;
            generation_config.insert("responseMimeType".to_string(), json!("application/json"));
            generation_config.insert("responseSchema".to_string(), schema);
        }
        Some("json_object") => {
            generation_config.insert("responseMimeType".to_string(), json!("application/json"));
        }
        _ => {}
    }
    if let Some(effort) = &request.reasoning_effort {
        generation_config.insert(
            "thinkingConfig".to_string(),
            json!({"thinkingLevel": effort}),
        );
    }
    if !generation_config.is_empty() {
        payload.insert(
            "generationConfig".to_string(),
            Value::Object(generation_config),
        );
    }
    if !request.tools.is_empty() {
        let declarations: Vec<Value> = request
            .tools
            .iter()
            .map(|tool| {
                json!({
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters
                })
            })
            .collect();
        payload.insert(
            "tools".to_string(),
            json!([{"functionDeclarations": declarations}]),
        );
    }
    if let Some(choice) = &request.tool_choice {
        let config = match choice {
            Value::String(s) => match s.as_str() {
                "auto" => Some(json!({"functionCallingConfig": {"mode": "AUTO"}})),
                "required" | "any" => Some(json!({"functionCallingConfig": {"mode": "ANY"}})),
                "none" => Some(json!({"functionCallingConfig": {"mode": "NONE"}})),
                _ => None,
            },
            Value::Object(_) => tool_choice_name(choice).map(|name| {
                json!({"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [name]}})
            }),
            _ => None,
        };
        if let Some(config) = config {
            payload.insert("toolConfig".to_string(), config);
        }
    }
    Ok(Value::Object(payload))
}

pub fn build_payload(
    dialect: Dialect,
    model: &str,
    request: &Request,
    stream: bool,
) -> Result<Value, OpenGatewayError> {
    match dialect {
        Dialect::OpenAi => openai_chat_payload(model, request, stream),
        Dialect::Responses => responses_payload(model, request, stream),
        Dialect::Anthropic => anthropic_payload(model, request, stream),
        Dialect::Gemini => gemini_payload(model, request),
    }
}

fn usage_from_any(raw: Option<&Value>) -> Usage {
    let Some(Value::Object(obj)) = raw else {
        return Usage::default();
    };
    if obj.contains_key("prompt_tokens") || obj.contains_key("completion_tokens") {
        let input = obj
            .get("prompt_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let output = obj
            .get("completion_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let total = obj
            .get("total_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(input + output);
        return Usage {
            input_tokens: input,
            output_tokens: output,
            total_tokens: total,
        };
    }
    if obj.contains_key("input_tokens") || obj.contains_key("output_tokens") {
        let input = obj
            .get("input_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let output = obj
            .get("output_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let total = obj
            .get("total_tokens")
            .and_then(|v| v.as_u64())
            .unwrap_or(input + output);
        return Usage {
            input_tokens: input,
            output_tokens: output,
            total_tokens: total,
        };
    }
    if obj.contains_key("promptTokenCount") || obj.contains_key("candidatesTokenCount") {
        let input = obj
            .get("promptTokenCount")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let output = obj
            .get("candidatesTokenCount")
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        let total = obj
            .get("totalTokenCount")
            .and_then(|v| v.as_u64())
            .unwrap_or(input + output);
        return Usage {
            input_tokens: input,
            output_tokens: output,
            total_tokens: total,
        };
    }
    Usage::default()
}

fn parse_openai(data: &Value, model: &str) -> Completion {
    let choice = data
        .get("choices")
        .and_then(|v| v.as_array())
        .and_then(|a| a.first())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let message = choice.get("message").cloned().unwrap_or_else(|| json!({}));
    let mut calls = Vec::new();
    if let Some(items) = message.get("tool_calls").and_then(|v| v.as_array()) {
        for item in items {
            let function = item.get("function").cloned().unwrap_or_else(|| json!({}));
            calls.push(ToolCall {
                id: field_str(item, "id").unwrap_or_default(),
                name: field_str(&function, "name")
                    .or_else(|| field_str(item, "name"))
                    .unwrap_or_default(),
                arguments: args_string(function.get("arguments").or_else(|| item.get("arguments"))),
            });
        }
    }
    Completion {
        text: content_to_text(message.get("content").unwrap_or(&Value::Null)),
        tool_calls: calls,
        finish_reason: field_str(&choice, "finish_reason"),
        usage: usage_from_any(data.get("usage")),
        model: Some(field_str(data, "model").unwrap_or_else(|| model.to_string())),
        response_id: field_str(data, "id"),
        dialect: Dialect::OpenAi,
        raw: data.clone(),
        headers: HashMap::new(),
        gateway: GatewayMetadata::default(),
        status: 200,
    }
}

fn parse_responses(data: &Value, model: &str) -> Result<Completion, GatewayError> {
    let mut texts = Vec::new();
    let mut calls = Vec::new();
    if let Some(items) = data.get("output").and_then(|v| v.as_array()) {
        for item in items {
            match item.get("type").and_then(|v| v.as_str()) {
                Some("message") => {
                    if let Some(content) = item.get("content").and_then(|v| v.as_array()) {
                        for part in content {
                            let part_type = part.get("type").and_then(|v| v.as_str()).unwrap_or("");
                            if matches!(part_type, "output_text" | "text" | "refusal") {
                                if let Some(text) = part
                                    .get("text")
                                    .or_else(|| part.get("refusal"))
                                    .and_then(|v| v.as_str())
                                {
                                    texts.push(text.to_string());
                                }
                            }
                        }
                    }
                }
                Some("function_call") => {
                    calls.push(ToolCall {
                        id: field_str(item, "call_id")
                            .or_else(|| field_str(item, "id"))
                            .unwrap_or_default(),
                        name: field_str(item, "name").unwrap_or_default(),
                        arguments: args_string(item.get("arguments")),
                    });
                }
                _ => {}
            }
        }
    }
    let mut finish_reason = "stop".to_string();
    match data.get("status").and_then(|v| v.as_str()) {
        Some("incomplete") => {
            let reason = data
                .get("incomplete_details")
                .and_then(|v| v.get("reason"))
                .and_then(|v| v.as_str())
                .unwrap_or("stop");
            finish_reason = if reason == "max_output_tokens" {
                "length".to_string()
            } else {
                reason.to_string()
            };
        }
        Some("failed") => {
            if let Some(error) = data.get("error") {
                if error.is_object() {
                    return Err(error_from_payload(
                        &json!({"error": error}),
                        Some("responses"),
                    ));
                }
            }
            finish_reason = "error".to_string();
        }
        _ => {}
    }
    if !calls.is_empty() && finish_reason == "stop" {
        finish_reason = "tool_calls".to_string();
    }
    Ok(Completion {
        text: texts.join(""),
        tool_calls: calls,
        finish_reason: Some(finish_reason),
        usage: usage_from_any(data.get("usage")),
        model: Some(field_str(data, "model").unwrap_or_else(|| model.to_string())),
        response_id: field_str(data, "id"),
        dialect: Dialect::Responses,
        raw: data.clone(),
        headers: HashMap::new(),
        gateway: GatewayMetadata::default(),
        status: 200,
    })
}

fn parse_anthropic(data: &Value, model: &str) -> Completion {
    let mut texts = Vec::new();
    let mut calls = Vec::new();
    if let Some(blocks) = data.get("content").and_then(|v| v.as_array()) {
        for block in blocks {
            match block.get("type").and_then(|v| v.as_str()) {
                Some("text") => texts.push(
                    block
                        .get("text")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string(),
                ),
                Some("tool_use") => calls.push(ToolCall {
                    id: field_str(block, "id").unwrap_or_default(),
                    name: field_str(block, "name").unwrap_or_default(),
                    arguments: block
                        .get("input")
                        .map(|v| v.to_string())
                        .unwrap_or_else(|| "{}".to_string()),
                }),
                _ => {}
            }
        }
    }
    let stop_reason = field_str(data, "stop_reason");
    let finish_reason = stop_reason
        .as_deref()
        .map(|s| match s {
            "end_turn" => "stop",
            "max_tokens" => "length",
            "tool_use" => "tool_calls",
            "stop_sequence" => "stop",
            "pause_turn" => "stop",
            "refusal" => "content_filter",
            other => other,
        })
        .map(|s| s.to_string());
    Completion {
        text: texts.join(""),
        tool_calls: calls,
        finish_reason,
        usage: usage_from_any(data.get("usage")),
        model: Some(field_str(data, "model").unwrap_or_else(|| model.to_string())),
        response_id: field_str(data, "id"),
        dialect: Dialect::Anthropic,
        raw: data.clone(),
        headers: HashMap::new(),
        gateway: GatewayMetadata::default(),
        status: 200,
    }
}

fn parse_gemini(data: &Value, model: &str) -> Completion {
    let candidate = data
        .get("candidates")
        .and_then(|v| v.as_array())
        .and_then(|a| a.first())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let parts = candidate
        .get("content")
        .and_then(|v| v.get("parts"))
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let mut texts = Vec::new();
    let mut calls = Vec::new();
    for (index, part) in parts.iter().enumerate() {
        if let Some(text) = part.get("text").and_then(|v| v.as_str()) {
            if part.get("thought").and_then(|v| v.as_bool()) != Some(true) {
                texts.push(text.to_string());
            }
        }
        if let Some(function) = part.get("functionCall").and_then(|v| v.as_object()) {
            calls.push(ToolCall {
                id: function
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| format!("call_{index}")),
                name: function
                    .get("name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                arguments: function
                    .get("args")
                    .map(|v| v.to_string())
                    .unwrap_or_else(|| "{}".to_string()),
            });
        }
    }
    let finish = field_str(&candidate, "finishReason");
    let finish_reason = finish
        .as_deref()
        .map(|s| match s {
            "STOP" => {
                if calls.is_empty() {
                    "stop"
                } else {
                    "tool_calls"
                }
            }
            "MAX_TOKENS" => "length",
            "SAFETY" | "RECITATION" => "content_filter",
            other => other,
        })
        .map(|s| s.to_string());
    Completion {
        text: texts.join(""),
        tool_calls: calls,
        finish_reason,
        usage: usage_from_any(data.get("usageMetadata")),
        model: Some(field_str(data, "modelVersion").unwrap_or_else(|| model.to_string())),
        response_id: field_str(data, "responseId"),
        dialect: Dialect::Gemini,
        raw: data.clone(),
        headers: HashMap::new(),
        gateway: GatewayMetadata::default(),
        status: 200,
    }
}

pub fn parse_completion(
    dialect: Dialect,
    model: &str,
    data: &Value,
    headers: &HashMap<String, String>,
) -> Result<Completion, GatewayError> {
    if data.get("error").map(|v| v.is_object()).unwrap_or(false) {
        return Err(error_from_payload(data, Some(dialect.as_str())));
    }
    let mut completion = match dialect {
        Dialect::OpenAi => parse_openai(data, model),
        Dialect::Responses => parse_responses(data, model)?,
        Dialect::Anthropic => parse_anthropic(data, model),
        Dialect::Gemini => parse_gemini(data, model),
    };
    completion.headers = headers.clone();
    completion.gateway = GatewayMetadata::from_headers(headers);
    Ok(completion)
}

fn parse_sse(body: &str) -> Vec<(String, String)> {
    let mut frames = Vec::new();
    let mut event_name = String::new();
    let mut data_lines: Vec<String> = Vec::new();
    let dispatch =
        |event: &mut String, lines: &mut Vec<String>, frames: &mut Vec<(String, String)>| {
            if !lines.is_empty() {
                frames.push((event.clone(), lines.join("\n")));
            }
            event.clear();
            lines.clear();
        };
    for raw_line in body.lines() {
        let line = raw_line.trim_end_matches('\r');
        if line.is_empty() {
            dispatch(&mut event_name, &mut data_lines, &mut frames);
            continue;
        }
        if line.starts_with(':') {
            continue;
        }
        if let Some(rest) = line.strip_prefix("event:") {
            event_name = rest.trim().to_string();
        } else if let Some(rest) = line.strip_prefix("data:") {
            let value = rest.strip_prefix(' ').unwrap_or(rest);
            data_lines.push(value.to_string());
        }
    }
    dispatch(&mut event_name, &mut data_lines, &mut frames);
    frames
}

fn maybe_json(data: &str) -> Option<Value> {
    serde_json::from_str::<Value>(data)
        .ok()
        .filter(|v| v.is_object())
}

fn event(kind: &str) -> StreamEvent {
    StreamEvent {
        event_type: kind.to_string(),
        ..Default::default()
    }
}

fn done_event(
    finish_reason: Option<String>,
    usage: Option<Usage>,
    gateway: Option<GatewayMetadata>,
    raw: Option<Value>,
) -> StreamEvent {
    let mut ev = event("done");
    ev.finish_reason = finish_reason;
    ev.usage = usage;
    ev.gateway = gateway;
    ev.raw = raw;
    ev
}

pub fn parse_stream_body(
    dialect: Dialect,
    body: &str,
    gateway: Option<GatewayMetadata>,
) -> StreamBatch {
    let frames = parse_sse(body);
    let mut batch = StreamBatch::default();
    match dialect {
        Dialect::OpenAi => {
            let mut finish_reason = None;
            let mut usage = None;
            for (_, data) in frames {
                if data.trim() == "[DONE]" {
                    break;
                }
                let Some(payload) = maybe_json(&data) else {
                    continue;
                };
                if payload.get("error").map(|v| v.is_object()).unwrap_or(false) {
                    batch.error = Some(parse_gateway_error(
                        502,
                        &payload,
                        &HashMap::new(),
                        Some("openai"),
                        None,
                    ));
                    break;
                }
                if payload.get("usage").map(|v| v.is_object()).unwrap_or(false) {
                    let u = usage_from_any(payload.get("usage"));
                    let mut ev = event("usage");
                    ev.usage = Some(u.clone());
                    ev.gateway = gateway.clone();
                    ev.raw = Some(payload.clone());
                    batch.events.push(ev);
                    usage = Some(u);
                }
                if let Some(choice) = payload
                    .get("choices")
                    .and_then(|v| v.as_array())
                    .and_then(|a| a.first())
                {
                    let delta = choice.get("delta").cloned().unwrap_or_else(|| json!({}));
                    if let Some(text) = delta.get("content").and_then(|v| v.as_str()) {
                        if !text.is_empty() {
                            let mut ev = event("text_delta");
                            ev.text = Some(text.to_string());
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    if let Some(text) = delta.get("reasoning_content").and_then(|v| v.as_str()) {
                        if !text.is_empty() {
                            let mut ev = event("thinking_delta");
                            ev.text = Some(text.to_string());
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    if let Some(calls) = delta.get("tool_calls").and_then(|v| v.as_array()) {
                        for call in calls {
                            let function =
                                call.get("function").cloned().unwrap_or_else(|| json!({}));
                            let mut ev = event("tool_call_delta");
                            ev.tool_call = Some(ToolCall {
                                id: field_str(call, "id").unwrap_or_default(),
                                name: field_str(&function, "name").unwrap_or_default(),
                                arguments: String::new(),
                            });
                            ev.tool_index = call
                                .get("index")
                                .and_then(|v| v.as_u64())
                                .map(|v| v as usize);
                            ev.arguments_delta = field_str(&function, "arguments");
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    if let Some(reason) = field_str(choice, "finish_reason") {
                        finish_reason = Some(reason);
                    }
                }
            }
            if batch.error.is_none() {
                batch
                    .events
                    .push(done_event(finish_reason, usage, gateway, None));
            }
        }
        Dialect::Responses => {
            let mut finish_reason = None;
            let mut usage = None;
            let mut final_raw = None;
            for (event_name, data) in frames {
                let Some(payload) = maybe_json(&data) else {
                    continue;
                };
                let event_type = field_str(&payload, "type").unwrap_or(event_name);
                if event_type == "error" {
                    batch.error = Some(error_from_payload(&payload, Some("responses")));
                    break;
                }
                match event_type.as_str() {
                    "response.output_text.delta" => {
                        if let Some(delta) = payload.get("delta").and_then(|v| v.as_str()) {
                            if !delta.is_empty() {
                                let mut ev = event("text_delta");
                                ev.text = Some(delta.to_string());
                                ev.gateway = gateway.clone();
                                ev.raw = Some(payload.clone());
                                batch.events.push(ev);
                            }
                        }
                    }
                    "response.function_call_arguments.delta" => {
                        let item = payload.get("item").cloned().unwrap_or_else(|| json!({}));
                        let mut ev = event("tool_call_delta");
                        ev.tool_call = Some(ToolCall {
                            id: field_str(&item, "call_id")
                                .or_else(|| field_str(&item, "id"))
                                .or_else(|| field_str(&payload, "item_id"))
                                .unwrap_or_default(),
                            name: field_str(&item, "name").unwrap_or_default(),
                            arguments: String::new(),
                        });
                        ev.tool_index = payload
                            .get("output_index")
                            .and_then(|v| v.as_u64())
                            .map(|v| v as usize);
                        ev.arguments_delta = field_str(&payload, "delta");
                        ev.gateway = gateway.clone();
                        ev.raw = Some(payload.clone());
                        batch.events.push(ev);
                    }
                    "response.output_item.added" => {
                        let item = payload.get("item").cloned().unwrap_or_else(|| json!({}));
                        if item.get("type").and_then(|v| v.as_str()) == Some("function_call") {
                            let mut ev = event("tool_call_delta");
                            ev.tool_call = Some(ToolCall {
                                id: field_str(&item, "call_id")
                                    .or_else(|| field_str(&item, "id"))
                                    .unwrap_or_default(),
                                name: field_str(&item, "name").unwrap_or_default(),
                                arguments: String::new(),
                            });
                            ev.tool_index = payload
                                .get("output_index")
                                .and_then(|v| v.as_u64())
                                .map(|v| v as usize);
                            ev.arguments_delta = Some(String::new());
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    "response.completed" | "response.incomplete" | "response.failed" => {
                        let response = payload
                            .get("response")
                            .cloned()
                            .unwrap_or_else(|| json!({}));
                        final_raw = Some(response.clone());
                        usage = Some(usage_from_any(response.get("usage")));
                        if event_type == "response.failed" {
                            if let Some(error) = response.get("error") {
                                if error.is_object() {
                                    batch.error = Some(error_from_payload(
                                        &json!({"error": error}),
                                        Some("responses"),
                                    ));
                                }
                            }
                        }
                        if event_type == "response.incomplete" {
                            let reason = response
                                .get("incomplete_details")
                                .and_then(|v| v.get("reason"))
                                .and_then(|v| v.as_str())
                                .unwrap_or("stop");
                            finish_reason = Some(if reason == "max_output_tokens" {
                                "length".to_string()
                            } else {
                                reason.to_string()
                            });
                        } else {
                            finish_reason = Some("stop".to_string());
                        }
                        if let Some(u) = &usage {
                            if u.total_tokens > 0 || u.input_tokens > 0 || u.output_tokens > 0 {
                                let mut ev = event("usage");
                                ev.usage = Some(u.clone());
                                ev.gateway = gateway.clone();
                                ev.raw = Some(payload.clone());
                                batch.events.push(ev);
                            }
                        }
                    }
                    _ => {}
                }
            }
            if batch.error.is_none() {
                batch
                    .events
                    .push(done_event(finish_reason, usage, gateway, final_raw));
            }
        }
        Dialect::Anthropic => {
            let mut input_tokens: u64 = 0;
            let mut output_tokens: u64 = 0;
            let mut finish_reason = None;
            for (event_name, data) in frames {
                let Some(payload) = maybe_json(&data) else {
                    continue;
                };
                let event_type = field_str(&payload, "type").unwrap_or(event_name);
                if event_type == "error" {
                    batch.error = Some(error_from_payload(&payload, Some("anthropic")));
                    break;
                }
                match event_type.as_str() {
                    "message_start" => {
                        let message = payload.get("message").cloned().unwrap_or_else(|| json!({}));
                        let u = usage_from_any(message.get("usage"));
                        input_tokens = u.input_tokens;
                        if u.input_tokens > 0 || u.output_tokens > 0 || u.total_tokens > 0 {
                            let mut ev = event("usage");
                            ev.usage = Some(u);
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    "content_block_start" => {
                        let block = payload
                            .get("content_block")
                            .cloned()
                            .unwrap_or_else(|| json!({}));
                        if block.get("type").and_then(|v| v.as_str()) == Some("tool_use") {
                            let mut ev = event("tool_call_delta");
                            ev.tool_call = Some(ToolCall {
                                id: field_str(&block, "id").unwrap_or_default(),
                                name: field_str(&block, "name").unwrap_or_default(),
                                arguments: String::new(),
                            });
                            ev.tool_index = payload
                                .get("index")
                                .and_then(|v| v.as_u64())
                                .map(|v| v as usize);
                            ev.arguments_delta = Some(String::new());
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                    "content_block_delta" => {
                        let delta = payload.get("delta").cloned().unwrap_or_else(|| json!({}));
                        match delta.get("type").and_then(|v| v.as_str()) {
                            Some("text_delta") => {
                                if let Some(text) = delta.get("text").and_then(|v| v.as_str()) {
                                    let mut ev = event("text_delta");
                                    ev.text = Some(text.to_string());
                                    ev.gateway = gateway.clone();
                                    ev.raw = Some(payload.clone());
                                    batch.events.push(ev);
                                }
                            }
                            Some("thinking_delta") => {
                                if let Some(text) = delta.get("thinking").and_then(|v| v.as_str()) {
                                    let mut ev = event("thinking_delta");
                                    ev.text = Some(text.to_string());
                                    ev.gateway = gateway.clone();
                                    ev.raw = Some(payload.clone());
                                    batch.events.push(ev);
                                }
                            }
                            Some("input_json_delta") => {
                                let mut ev = event("tool_call_delta");
                                ev.tool_index = payload
                                    .get("index")
                                    .and_then(|v| v.as_u64())
                                    .map(|v| v as usize);
                                ev.arguments_delta = field_str(&delta, "partial_json");
                                ev.gateway = gateway.clone();
                                ev.raw = Some(payload.clone());
                                batch.events.push(ev);
                            }
                            _ => {}
                        }
                    }
                    "message_delta" => {
                        let delta = payload.get("delta").cloned().unwrap_or_else(|| json!({}));
                        if let Some(stop_reason) = field_str(&delta, "stop_reason") {
                            finish_reason = Some(match stop_reason.as_str() {
                                "end_turn" => "stop".to_string(),
                                "max_tokens" => "length".to_string(),
                                "tool_use" => "tool_calls".to_string(),
                                "stop_sequence" => "stop".to_string(),
                                other => other.to_string(),
                            });
                        }
                        if let Some(usage_raw) = payload.get("usage").and_then(|v| v.as_object()) {
                            if let Some(output) =
                                usage_raw.get("output_tokens").and_then(|v| v.as_u64())
                            {
                                output_tokens = output;
                            }
                            if !usage_raw.is_empty() {
                                let usage = Usage {
                                    input_tokens,
                                    output_tokens,
                                    total_tokens: input_tokens + output_tokens,
                                };
                                let mut ev = event("usage");
                                ev.usage = Some(usage);
                                ev.gateway = gateway.clone();
                                ev.raw = Some(payload.clone());
                                batch.events.push(ev);
                            }
                        }
                    }
                    "message_stop" => {
                        let usage = if input_tokens > 0 || output_tokens > 0 {
                            Some(Usage {
                                input_tokens,
                                output_tokens,
                                total_tokens: input_tokens + output_tokens,
                            })
                        } else {
                            None
                        };
                        batch.events.push(done_event(
                            finish_reason.clone(),
                            usage,
                            gateway.clone(),
                            None,
                        ));
                        return batch;
                    }
                    _ => {}
                }
            }
            if batch.error.is_none() {
                let usage = if input_tokens > 0 || output_tokens > 0 {
                    Some(Usage {
                        input_tokens,
                        output_tokens,
                        total_tokens: input_tokens + output_tokens,
                    })
                } else {
                    None
                };
                batch
                    .events
                    .push(done_event(finish_reason, usage, gateway, None));
            }
        }
        Dialect::Gemini => {
            let mut finish_reason = None;
            let mut usage = None;
            for (_, data) in frames {
                let Some(payload) = maybe_json(&data) else {
                    continue;
                };
                if payload.get("error").map(|v| v.is_object()).unwrap_or(false) {
                    batch.error = Some(parse_gateway_error(
                        502,
                        &payload,
                        &HashMap::new(),
                        Some("gemini"),
                        None,
                    ));
                    break;
                }
                let candidate = payload
                    .get("candidates")
                    .and_then(|v| v.as_array())
                    .and_then(|a| a.first())
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                if let Some(parts) = candidate
                    .get("content")
                    .and_then(|v| v.get("parts"))
                    .and_then(|v| v.as_array())
                {
                    for (index, part) in parts.iter().enumerate() {
                        if let Some(text) = part.get("text").and_then(|v| v.as_str()) {
                            if part.get("thought").and_then(|v| v.as_bool()) != Some(true) {
                                let mut ev = event("text_delta");
                                ev.text = Some(text.to_string());
                                ev.gateway = gateway.clone();
                                ev.raw = Some(payload.clone());
                                batch.events.push(ev);
                            }
                        }
                        if let Some(function) = part.get("functionCall").and_then(|v| v.as_object())
                        {
                            let mut ev = event("tool_call_delta");
                            ev.tool_index = Some(index);
                            ev.tool_call = Some(ToolCall {
                                id: function
                                    .get("id")
                                    .and_then(|v| v.as_str())
                                    .map(|s| s.to_string())
                                    .unwrap_or_else(|| format!("call_{index}")),
                                name: function
                                    .get("name")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string(),
                                arguments: String::new(),
                            });
                            ev.arguments_delta = Some(
                                function
                                    .get("args")
                                    .map(|v| v.to_string())
                                    .unwrap_or_else(|| "{}".to_string()),
                            );
                            ev.gateway = gateway.clone();
                            ev.raw = Some(payload.clone());
                            batch.events.push(ev);
                        }
                    }
                }
                if let Some(finish) = field_str(&candidate, "finishReason") {
                    finish_reason = Some(match finish.as_str() {
                        "STOP" => "stop".to_string(),
                        "MAX_TOKENS" => "length".to_string(),
                        "SAFETY" | "RECITATION" => "content_filter".to_string(),
                        other => other.to_string(),
                    });
                }
                if payload
                    .get("usageMetadata")
                    .map(|v| v.is_object())
                    .unwrap_or(false)
                {
                    let u = usage_from_any(payload.get("usageMetadata"));
                    let mut ev = event("usage");
                    ev.usage = Some(u.clone());
                    ev.gateway = gateway.clone();
                    ev.raw = Some(payload.clone());
                    batch.events.push(ev);
                    usage = Some(u);
                }
            }
            if batch.error.is_none() {
                batch
                    .events
                    .push(done_event(finish_reason, usage, gateway, None));
            }
        }
    }
    batch
}
