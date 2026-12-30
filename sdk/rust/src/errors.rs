use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::fmt;

pub fn error_spec(code: &str) -> Option<(u16, bool)> {
    Some(match code {
        "invalid_request" => (400, false),
        "invalid_json" => (400, false),
        "invalid_strategy" => (400, false),
        "invalid_api_key" => (401, false),
        "budget_exceeded" => (402, false),
        "permission_denied" => (403, false),
        "key_disabled" => (403, false),
        "key_expired" => (403, false),
        "session_required" => (403, false),
        "price_unavailable" => (403, false),
        "model_not_found" => (404, false),
        "not_found" => (404, false),
        "method_not_allowed" => (405, false),
        "review_required" => (409, false),
        "setting_pinned" => (409, false),
        "unsupported" => (422, false),
        "provider_not_served" => (422, false),
        "rate_limited" => (429, true),
        "internal_error" => (500, true),
        "upstream_error" => (502, true),
        "invalid_upstream_response" => (502, true),
        "structured_output_failed" => (502, false),
        "provider_unavailable" => (503, true),
        "limits_unavailable" => (503, true),
        "continuation_unavailable" => (503, true),
        "provider_not_configured" => (503, false),
        "provider_adapter_missing" => (503, false),
        "provider_timeout" => (504, true),
        _ => return None,
    })
}

pub fn code_for_status(status: u16) -> &'static str {
    match status {
        400 => "invalid_request",
        401 => "invalid_api_key",
        402 => "budget_exceeded",
        403 => "permission_denied",
        404 => "not_found",
        405 => "method_not_allowed",
        409 => "review_required",
        422 => "unsupported",
        429 => "rate_limited",
        500 => "internal_error",
        502 => "upstream_error",
        503 => "provider_unavailable",
        504 => "provider_timeout",
        400..=499 => "invalid_request",
        _ => "internal_error",
    }
}

pub fn retryable_status(status: u16) -> bool {
    matches!(status, 408 | 425 | 429 | 500 | 502 | 503 | 504)
}

#[derive(Clone, Debug)]
pub struct GatewayError {
    pub message: String,
    pub status: u16,
    pub code: String,
    pub error_type: Option<String>,
    pub param: Option<String>,
    pub request_id: Option<String>,
    pub retryable: bool,
    pub retry_after_seconds: Option<f64>,
    pub provider: Option<String>,
    pub provider_details: Value,
    pub limit: Option<Value>,
    pub headers: HashMap<String, String>,
    pub body: Value,
    pub dialect: Option<String>,
}

impl GatewayError {
    pub fn new(message: impl Into<String>, code: impl Into<String>) -> Self {
        let message = message.into();
        let code = code.into();
        let (status, retryable) = error_spec(&code).unwrap_or((500, false));
        Self {
            message,
            status,
            code,
            error_type: None,
            param: None,
            request_id: None,
            retryable,
            retry_after_seconds: None,
            provider: None,
            provider_details: json!({}),
            limit: None,
            headers: HashMap::new(),
            body: Value::Null,
            dialect: None,
        }
    }

    pub fn with_status(mut self, status: u16) -> Self {
        self.status = status;
        self
    }

    pub fn with_retryable(mut self, retryable: bool) -> Self {
        self.retryable = retryable;
        self
    }

    pub fn with_param(mut self, param: impl Into<String>) -> Self {
        self.param = Some(param.into());
        self
    }

    pub fn with_provider(mut self, provider: impl Into<String>) -> Self {
        self.provider = Some(provider.into());
        self
    }

    pub fn with_dialect(mut self, dialect: impl Into<String>) -> Self {
        self.dialect = Some(dialect.into());
        self
    }

    pub fn to_value(&self) -> Value {
        json!({
            "message": self.message,
            "status": self.status,
            "code": self.code,
            "type": self.error_type,
            "param": self.param,
            "request_id": self.request_id,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            "provider": self.provider,
            "provider_details": self.provider_details,
            "limit": self.limit,
        })
    }

    pub fn metadata_value(&self) -> Value {
        // Metadata only: deliberately excludes message/body/prompt text.
        json!({
            "code": self.code,
            "status": self.status,
            "retryable": self.retryable,
            "retry_after_s": self.retry_after_seconds,
            "param": self.param,
            "request_id": self.request_id,
            "provider": self.provider,
        })
    }
}

impl fmt::Display for GatewayError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} [{}]", self.message, self.code)
    }
}

impl std::error::Error for GatewayError {}

#[derive(Clone, Debug)]
pub struct AttemptFailure {
    pub route: String,
    pub provider: Option<String>,
    pub model: String,
    pub dialect: String,
    pub attempt: usize,
    pub error: GatewayError,
    pub dispatched: bool,
}

impl AttemptFailure {
    pub fn code(&self) -> &str {
        &self.error.code
    }
    pub fn status(&self) -> u16 {
        self.error.status
    }
    pub fn param(&self) -> Option<&str> {
        self.error.param.as_deref()
    }
    pub fn to_value(&self) -> Value {
        json!({
            "route": self.route,
            "provider": self.provider,
            "model": self.model,
            "dialect": self.dialect,
            "attempt": self.attempt,
            "code": self.error.code,
            "status": self.error.status,
            "retryable": self.error.retryable,
            "dispatched": self.dispatched,
            "request_id": self.error.request_id,
        })
    }
}

#[derive(Clone, Debug)]
pub struct AllRoutesFailedError {
    pub attempts: Vec<AttemptFailure>,
    pub last_error: Option<GatewayError>,
}

impl AllRoutesFailedError {
    pub fn new(attempts: Vec<AttemptFailure>) -> Self {
        let last_error = attempts.last().map(|a| a.error.clone());
        Self {
            attempts,
            last_error,
        }
    }
}

impl fmt::Display for AllRoutesFailedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let summary = self
            .attempts
            .iter()
            .map(|a| format!("{}:{}", a.route, a.error.code))
            .collect::<Vec<_>>()
            .join(", ");
        write!(
            f,
            "all routes failed ({})",
            if summary.is_empty() {
                "no routes".to_string()
            } else {
                summary
            }
        )
    }
}

impl std::error::Error for AllRoutesFailedError {}

#[derive(Clone, Debug)]
pub enum OpenGatewayError {
    Gateway(GatewayError),
    AllRoutesFailed(AllRoutesFailedError),
    InvalidInput(String),
    StructuredOutputParse { message: String },
}

impl OpenGatewayError {
    pub fn gateway(message: impl Into<String>, code: impl Into<String>) -> Self {
        OpenGatewayError::Gateway(GatewayError::new(message, code))
    }
}

impl fmt::Display for OpenGatewayError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            OpenGatewayError::Gateway(e) => write!(f, "{e}"),
            OpenGatewayError::AllRoutesFailed(e) => write!(f, "{e}"),
            OpenGatewayError::InvalidInput(message) => write!(f, "{message}"),
            OpenGatewayError::StructuredOutputParse { message } => write!(f, "{message}"),
        }
    }
}

impl std::error::Error for OpenGatewayError {}

impl From<GatewayError> for OpenGatewayError {
    fn from(error: GatewayError) -> Self {
        OpenGatewayError::Gateway(error)
    }
}

impl From<AllRoutesFailedError> for OpenGatewayError {
    fn from(error: AllRoutesFailedError) -> Self {
        OpenGatewayError::AllRoutesFailed(error)
    }
}

pub fn parse_retry_after(headers: &HashMap<String, String>) -> Option<f64> {
    let h: HashMap<String, String> = headers
        .iter()
        .map(|(k, v)| (k.to_lowercase(), v.clone()))
        .collect();
    if let Some(ms) = h.get("retry-after-ms").and_then(|v| v.parse::<f64>().ok()) {
        return Some((ms / 1000.0).max(0.0));
    }
    if let Some(seconds) = h.get("retry-after").and_then(|v| v.parse::<f64>().ok()) {
        return Some(seconds.max(0.0));
    }
    None
}

fn string_field(value: &Value, key: &str) -> Option<String> {
    value
        .get(key)
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
}

pub fn parse_error_body(
    body: &Value,
) -> (
    String,
    Option<String>,
    Option<String>,
    Option<String>,
    Map<String, Value>,
    Option<Value>,
) {
    let root = match body {
        Value::String(text) => match serde_json::from_str::<Value>(text) {
            Ok(parsed) => parsed,
            Err(_) => {
                return (
                    if text.trim().is_empty() {
                        "request failed".to_string()
                    } else {
                        text.trim().to_string()
                    },
                    None,
                    None,
                    None,
                    Map::new(),
                    None,
                );
            }
        },
        other => other.clone(),
    };
    let root_obj = match root {
        Value::Object(map) => map,
        _ => {
            return (
                "request failed".to_string(),
                None,
                None,
                None,
                Map::new(),
                None,
            )
        }
    };
    let envelope = root_obj
        .get("error")
        .and_then(|v| v.as_object())
        .cloned()
        .or_else(|| {
            if root_obj.contains_key("message") {
                Some(root_obj.clone())
            } else {
                None
            }
        })
        .unwrap_or_default();
    let message = string_field(&Value::Object(envelope.clone()), "message")
        .or_else(|| {
            root_obj
                .get("message")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
        })
        .or_else(|| {
            envelope
                .get("status")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
        })
        .unwrap_or_else(|| "request failed".to_string());
    let error_type = envelope
        .get("type")
        .or_else(|| envelope.get("status"))
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let param = envelope
        .get("param")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let mut code: Option<String> = None;
    if let Some(raw_code) = envelope.get("code").and_then(|v| v.as_str()) {
        if error_spec(raw_code).is_some() {
            code = Some(raw_code.to_string());
        } else if !raw_code.is_empty() && !raw_code.ends_with("_error") {
            code = Some(raw_code.to_string());
        }
    }
    let mut details = Map::new();
    if let Some(details_value) = envelope.get("details") {
        if let Some(items) = details_value.as_array() {
            if code.is_none()
                || code
                    .as_deref()
                    .map(|c| error_spec(c).is_none())
                    .unwrap_or(false)
            {
                for item in items {
                    if let Some(reason) = item.get("reason").and_then(|v| v.as_str()) {
                        if error_spec(reason).is_some() || code.is_none() {
                            code = Some(reason.to_string());
                        }
                        break;
                    }
                }
            }
        }
        details.insert("details".to_string(), details_value.clone());
    }
    for key in [
        "provider",
        "upstream",
        "upstream_provider",
        "provider_code",
        "provider_error",
    ] {
        if let Some(value) = envelope.get(key) {
            details.insert(key.to_string(), value.clone());
        }
    }
    if let Some(limit) = envelope.get("limit").or_else(|| root_obj.get("limit")) {
        details.insert("limit".to_string(), limit.clone());
    }
    if let Some(request_id) = root_obj.get("request_id") {
        details.insert("request_id".to_string(), request_id.clone());
    }
    let limit = details.get("limit").filter(|v| v.is_object()).cloned();
    (message, code, error_type, param, details, limit)
}

pub fn parse_gateway_error(
    status: u16,
    body: &Value,
    headers: &HashMap<String, String>,
    dialect: Option<&str>,
    provider_hint: Option<&str>,
) -> GatewayError {
    let h: HashMap<String, String> = headers
        .iter()
        .map(|(k, v)| (k.to_lowercase(), v.clone()))
        .collect();
    let (message, body_code, error_type, param, details, limit) = parse_error_body(body);
    let code = h
        .get("x-og-error-code")
        .filter(|c| error_spec(c).is_some())
        .cloned()
        .or(body_code)
        .unwrap_or_else(|| code_for_status(status).to_string());
    let spec = error_spec(&code);
    let mut provider_details = Value::Object(details);
    if let Some(provider_hint) = provider_hint {
        if provider_details.get("provider").is_none() {
            provider_details["provider"] = json!(provider_hint);
        }
    }
    if let Some(providers) = h.get("x-og-available-providers") {
        let list: Vec<String> = providers
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        provider_details["available_providers"] = json!(list);
    }
    if let Some(trust) = h.get("x-og-model-trust") {
        if provider_details.get("model_trust").is_none() {
            provider_details["model_trust"] = json!(trust);
        }
    }
    let retryable = match h.get("x-should-retry").map(|s| s.as_str()) {
        Some("true") => true,
        Some("false") => false,
        _ => spec
            .map(|(_, r)| r)
            .unwrap_or_else(|| retryable_status(status)),
    };
    let retry_after_seconds = parse_retry_after(&h);
    let request_id = h
        .get("x-request-id")
        .or_else(|| h.get("request-id"))
        .or_else(|| h.get("x-og-request-id"))
        .cloned()
        .or_else(|| {
            provider_details
                .get("request_id")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
        });
    let provider = provider_details
        .get("provider")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .or_else(|| provider_hint.map(|s| s.to_string()));
    GatewayError {
        message,
        status,
        code,
        error_type,
        param,
        request_id,
        retryable,
        retry_after_seconds,
        provider,
        provider_details,
        limit,
        headers: h,
        body: body.clone(),
        dialect: dialect.map(|s| s.to_string()),
    }
}

pub fn error_from_payload(payload: &Value, dialect: Option<&str>) -> GatewayError {
    let (_, code, _, _, _, _) = parse_error_body(payload);
    let status = code
        .as_deref()
        .and_then(error_spec)
        .map(|(s, _)| s)
        .unwrap_or(502);
    parse_gateway_error(status, payload, &HashMap::new(), dialect, None)
}
