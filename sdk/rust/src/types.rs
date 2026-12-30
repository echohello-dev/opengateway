use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::fmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Dialect {
    OpenAi,
    Responses,
    Anthropic,
    Gemini,
}

impl Dialect {
    pub fn as_str(&self) -> &'static str {
        match self {
            Dialect::OpenAi => "openai",
            Dialect::Responses => "responses",
            Dialect::Anthropic => "anthropic",
            Dialect::Gemini => "gemini",
        }
    }

    pub fn parse(value: &str) -> Option<Dialect> {
        match value {
            "openai" => Some(Dialect::OpenAi),
            "responses" => Some(Dialect::Responses),
            "anthropic" => Some(Dialect::Anthropic),
            "gemini" => Some(Dialect::Gemini),
            _ => None,
        }
    }
}

impl fmt::Display for Dialect {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct Usage {
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub total_tokens: u64,
}

impl Usage {
    pub fn to_value(&self) -> Value {
        json!({
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        })
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    pub arguments: String,
}

impl ToolCall {
    pub fn parsed_arguments(&self) -> Result<Map<String, Value>, serde_json::Error> {
        if self.arguments.trim().is_empty() {
            return Ok(Map::new());
        }
        let value: Value = serde_json::from_str(&self.arguments)?;
        Ok(match value {
            Value::Object(map) => map,
            other => {
                let mut map = Map::new();
                map.insert("value".to_string(), other);
                map
            }
        })
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Message {
    pub role: String,
    pub content: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub tool_calls: Vec<ToolCall>,
}

impl Message {
    pub fn user(content: impl Into<Value>) -> Self {
        Self {
            role: "user".to_string(),
            content: content.into(),
            name: None,
            tool_call_id: None,
            tool_calls: Vec::new(),
        }
    }
    pub fn assistant(content: impl Into<Value>) -> Self {
        Self {
            role: "assistant".to_string(),
            content: content.into(),
            name: None,
            tool_call_id: None,
            tool_calls: Vec::new(),
        }
    }
    pub fn system(content: impl Into<String>) -> Self {
        Self {
            role: "system".to_string(),
            content: json!(content.into()),
            name: None,
            tool_call_id: None,
            tool_calls: Vec::new(),
        }
    }
    pub fn tool(
        tool_call_id: impl Into<String>,
        name: impl Into<String>,
        content: impl Into<String>,
    ) -> Self {
        Self {
            role: "tool".to_string(),
            content: json!(content.into()),
            name: Some(name.into()),
            tool_call_id: Some(tool_call_id.into()),
            tool_calls: Vec::new(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Tool {
    pub name: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub description: String,
    #[serde(default = "default_tool_parameters")]
    pub parameters: Value,
}

fn default_tool_parameters() -> Value {
    json!({"type": "object", "properties": {}})
}

impl Tool {
    pub fn new(name: impl Into<String>, description: impl Into<String>, parameters: Value) -> Self {
        Self {
            name: name.into(),
            description: description.into(),
            parameters,
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct Request {
    pub messages: Vec<Message>,
    pub system: Option<String>,
    pub max_tokens: Option<u64>,
    pub temperature: Option<f64>,
    pub top_p: Option<f64>,
    pub tools: Vec<Tool>,
    pub tool_choice: Option<Value>,
    pub schema: Option<Value>,
    pub schema_name: Option<String>,
    pub response_format: Option<Value>,
    pub reasoning_effort: Option<String>,
    pub extra: Map<String, Value>,
    pub headers: HashMap<String, String>,
}

impl Request {
    pub fn new(messages: Vec<Message>) -> Self {
        Self {
            messages,
            ..Default::default()
        }
    }

    pub fn from_prompt(prompt: impl Into<String>) -> Self {
        Self::new(vec![Message::user(json!(prompt.into()))])
    }

    pub fn with_system(mut self, system: impl Into<String>) -> Self {
        self.system = Some(system.into());
        self
    }

    pub fn with_schema(mut self, schema: Value) -> Self {
        self.schema = Some(schema);
        self
    }

    pub fn with_max_tokens(mut self, max_tokens: u64) -> Self {
        self.max_tokens = Some(max_tokens);
        self
    }

    pub fn with_tools(mut self, tools: Vec<Tool>) -> Self {
        self.tools = tools;
        self
    }

    pub fn with_reasoning_effort(mut self, effort: impl Into<String>) -> Self {
        self.reasoning_effort = Some(effort.into());
        self
    }
}

impl From<&str> for Request {
    fn from(value: &str) -> Self {
        Request::from_prompt(value)
    }
}

impl From<String> for Request {
    fn from(value: String) -> Self {
        Request::from_prompt(value)
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Capabilities {
    pub streaming: bool,
    pub tools: bool,
    pub structured_output: bool,
    pub reasoning: bool,
    pub images: bool,
    pub files: bool,
    pub web_search: bool,
}

impl Default for Capabilities {
    fn default() -> Self {
        Self {
            streaming: true,
            tools: true,
            structured_output: true,
            reasoning: true,
            images: true,
            files: false,
            web_search: false,
        }
    }
}

impl Capabilities {
    pub fn none() -> Self {
        Self {
            streaming: false,
            tools: false,
            structured_output: false,
            reasoning: false,
            images: false,
            files: false,
            web_search: false,
        }
    }

    pub fn supports(&self, required: &[&str]) -> bool {
        required.iter().all(|name| match *name {
            "streaming" => self.streaming,
            "tools" => self.tools,
            "structured_output" => self.structured_output,
            "reasoning" => self.reasoning,
            "images" => self.images,
            "files" => self.files,
            "web_search" => self.web_search,
            _ => false,
        })
    }

    pub fn missing(&self, required: &[&str]) -> Vec<String> {
        required
            .iter()
            .filter(|name| !self.supports(&[name]))
            .map(|name| (*name).to_string())
            .collect()
    }
}

#[derive(Clone, Debug, Default)]
pub struct GatewayMetadata {
    pub request_id: Option<String>,
    pub error_code: Option<String>,
    pub should_retry: Option<bool>,
    pub budget_remaining_usd: Option<f64>,
    pub budget_limit_usd: Option<f64>,
    pub budget_scope: Option<String>,
    pub budget_window: Option<String>,
    pub budget_reset: Option<String>,
    pub degradation: Option<Value>,
    pub model_trust: Option<String>,
    pub structured_output_failed: bool,
    pub available_providers: Vec<String>,
    pub limit_scope: Option<String>,
    pub limit_kind: Option<String>,
}

impl GatewayMetadata {
    pub fn from_headers(headers: &HashMap<String, String>) -> Self {
        let h: HashMap<String, String> = headers
            .iter()
            .map(|(k, v)| (k.to_lowercase(), v.clone()))
            .collect();
        let parse_f = |name: &str| h.get(name).and_then(|v| v.parse::<f64>().ok());
        let parse_b = |name: &str| {
            h.get(name)
                .and_then(|v| match v.trim().to_lowercase().as_str() {
                    "true" | "1" | "yes" => Some(true),
                    "false" | "0" | "no" => Some(false),
                    _ => None,
                })
        };
        let providers = h
            .get("x-og-available-providers")
            .map(|value| {
                value
                    .split(',')
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        let degradation = h
            .get("x-og-degradation")
            .and_then(|value| serde_json::from_str::<Value>(value).ok())
            .filter(|value| value.is_object());
        Self {
            request_id: h
                .get("x-request-id")
                .or_else(|| h.get("request-id"))
                .or_else(|| h.get("x-og-request-id"))
                .cloned(),
            error_code: h.get("x-og-error-code").cloned(),
            should_retry: parse_b("x-should-retry"),
            budget_remaining_usd: parse_f("x-og-budget-remaining-usd"),
            budget_limit_usd: parse_f("x-og-budget-limit-usd"),
            budget_scope: h.get("x-og-budget-scope").cloned(),
            budget_window: h.get("x-og-budget-window").cloned(),
            budget_reset: h.get("x-og-budget-reset").cloned(),
            degradation,
            model_trust: h.get("x-og-model-trust").cloned(),
            structured_output_failed: h
                .get("x-og-structured-output")
                .map(|v| v == "failed")
                .unwrap_or(false),
            available_providers: providers,
            limit_scope: h.get("x-og-limit-scope").cloned(),
            limit_kind: h.get("x-og-limit-kind").cloned(),
        }
    }

    pub fn to_value(&self) -> Value {
        json!({
            "request_id": self.request_id,
            "error_code": self.error_code,
            "should_retry": self.should_retry,
            "budget_remaining_usd": self.budget_remaining_usd,
            "budget_limit_usd": self.budget_limit_usd,
            "budget_scope": self.budget_scope,
            "budget_window": self.budget_window,
            "budget_reset": self.budget_reset,
            "degradation": self.degradation,
            "model_trust": self.model_trust,
            "structured_output_failed": self.structured_output_failed,
            "available_providers": self.available_providers,
            "limit_scope": self.limit_scope,
            "limit_kind": self.limit_kind,
        })
    }
}

#[derive(Clone, Debug)]
pub struct Completion {
    pub text: String,
    pub tool_calls: Vec<ToolCall>,
    pub finish_reason: Option<String>,
    pub usage: Usage,
    pub model: Option<String>,
    pub response_id: Option<String>,
    pub dialect: Dialect,
    pub raw: Value,
    pub headers: HashMap<String, String>,
    pub gateway: GatewayMetadata,
    pub status: u16,
}

impl Completion {
    pub fn json(&self) -> Result<Value, serde_json::Error> {
        serde_json::from_str(&self.text)
    }

    pub fn parse<T: serde::de::DeserializeOwned>(&self) -> Result<T, serde_json::Error> {
        serde_json::from_str(&self.text)
    }
}

#[derive(Clone, Debug, Default)]
pub struct StreamEvent {
    pub event_type: String,
    pub text: Option<String>,
    pub tool_call: Option<ToolCall>,
    pub tool_index: Option<usize>,
    pub arguments_delta: Option<String>,
    pub usage: Option<Usage>,
    pub finish_reason: Option<String>,
    pub gateway: Option<GatewayMetadata>,
    pub raw: Option<Value>,
}

#[derive(Clone, Debug, Default)]
pub struct StreamBatch {
    pub events: Vec<StreamEvent>,
    pub error: Option<crate::errors::GatewayError>,
}

#[derive(Clone, Debug)]
pub struct StructuredResult<T> {
    pub data: T,
    pub text: String,
    pub response: Completion,
}

#[derive(Clone, Debug)]
pub struct ToolLoopResult {
    pub messages: Vec<Message>,
    pub response: Completion,
    pub iterations: usize,
}

#[derive(Clone, Debug)]
pub struct BatchItem {
    pub index: usize,
    pub response: Option<Completion>,
    pub error: Option<String>,
}

impl BatchItem {
    pub fn ok(&self) -> bool {
        self.error.is_none() && self.response.is_some()
    }
}

#[derive(Clone, Debug)]
pub struct ModelsResult {
    pub models: Vec<Value>,
    pub raw: Value,
    pub headers: HashMap<String, String>,
    pub gateway: GatewayMetadata,
}

#[derive(Clone, Debug)]
pub struct LimitsResult {
    pub data: Value,
    pub raw: Value,
    pub headers: HashMap<String, String>,
    pub gateway: GatewayMetadata,
}

pub fn content_to_text(content: &Value) -> String {
    match content {
        Value::Null => String::new(),
        Value::String(text) => text.clone(),
        Value::Array(parts) => {
            let mut pieces = Vec::new();
            for part in parts {
                match part {
                    Value::String(text) => pieces.push(text.clone()),
                    Value::Object(map) => {
                        if let Some(text) = map.get("text").and_then(|v| v.as_str()) {
                            pieces.push(text.to_string());
                        } else if let Some(text) = map.get("content").and_then(|v| v.as_str()) {
                            pieces.push(text.to_string());
                        }
                    }
                    _ => {}
                }
            }
            pieces.join("\n")
        }
        other => other.to_string(),
    }
}

pub fn required_capabilities(request: &Request, stream: bool) -> Vec<&'static str> {
    let mut required: Vec<&'static str> = Vec::new();
    if stream {
        required.push("streaming");
    }
    if !request.tools.is_empty() {
        required.push("tools");
    }
    if request.schema.is_some() || request.response_format.is_some() {
        required.push("structured_output");
    }
    if request.reasoning_effort.is_some()
        || request.extra.contains_key("reasoning")
        || request.extra.contains_key("thinking")
        || request.extra.contains_key("reasoning_effort")
    {
        required.push("reasoning");
    }
    let mut seen: HashSet<&str> = required.iter().copied().collect();
    for message in &request.messages {
        if let Value::Array(parts) = &message.content {
            for part in parts {
                if let Some(part_type) = part.get("type").and_then(|v| v.as_str()) {
                    if matches!(part_type, "image" | "image_url" | "input_image")
                        && seen.insert("images")
                    {
                        required.push("images");
                    }
                    if matches!(part_type, "file" | "input_file") && seen.insert("files") {
                        required.push("files");
                    }
                }
            }
        }
    }
    required
}

pub fn map_to_value(map: &Map<String, Value>) -> Value {
    Value::Object(map.clone())
}
