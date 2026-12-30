use crate::dialects::{build_payload, parse_completion, parse_stream_body};
use crate::errors::{parse_gateway_error, GatewayError, OpenGatewayError};
use crate::types::{Capabilities, Completion, Dialect, GatewayMetadata, Request, StreamBatch};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

#[derive(Clone, Debug)]
pub struct HttpRequest {
    pub method: String,
    pub url: String,
    pub headers: HashMap<String, String>,
    pub body: Option<String>,
}

impl HttpRequest {
    pub fn header(&self, name: &str) -> Option<&str> {
        let lower = name.to_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| k.to_lowercase() == lower)
            .map(|(_, v)| v.as_str())
    }
}

#[derive(Clone, Debug)]
pub struct HttpResponse {
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body: String,
}

impl HttpResponse {
    pub fn header(&self, name: &str) -> Option<&str> {
        let lower = name.to_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| k.to_lowercase() == lower)
            .map(|(_, v)| v.as_str())
    }
}

pub trait Transport: Send + Sync {
    fn send(&self, request: HttpRequest) -> Result<HttpResponse, GatewayError>;
}

pub struct UreqTransport {
    agent: ureq::Agent,
}

impl Default for UreqTransport {
    fn default() -> Self {
        Self::new(30)
    }
}

impl UreqTransport {
    pub fn new(timeout_secs: u64) -> Self {
        let config = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .timeout_global(Some(Duration::from_secs(timeout_secs)))
            .build();
        Self {
            agent: config.into(),
        }
    }

    fn map_error(error: ureq::Error, provider: Option<&str>) -> GatewayError {
        match error {
            ureq::Error::Timeout(_) => GatewayError::new("provider timeout", "provider_timeout")
                .with_status(504)
                .with_retryable(true)
                .with_provider(provider.unwrap_or("unknown")),
            other => GatewayError::new(format!("transport error: {other}"), "provider_unavailable")
                .with_status(503)
                .with_retryable(true)
                .with_provider(provider.unwrap_or("unknown")),
        }
    }
}

fn read_response(
    response: Result<ureq::http::Response<ureq::Body>, ureq::Error>,
) -> Result<HttpResponse, ureq::Error> {
    let mut response = response?;
    let status = response.status().as_u16();
    let mut headers = HashMap::new();
    for (name, value) in response.headers().iter() {
        if let Ok(text) = value.to_str() {
            headers.insert(name.as_str().to_lowercase(), text.to_string());
        }
    }
    let body = response.body_mut().read_to_string()?;
    Ok(HttpResponse {
        status,
        headers,
        body,
    })
}

impl Transport for UreqTransport {
    fn send(&self, request: HttpRequest) -> Result<HttpResponse, GatewayError> {
        let result = match request.method.as_str() {
            "GET" => {
                let mut builder = self.agent.get(&request.url);
                for (key, value) in &request.headers {
                    builder = builder.header(key.as_str(), value.as_str());
                }
                read_response(builder.call())
            }
            _ => {
                let mut builder = self.agent.post(&request.url);
                for (key, value) in &request.headers {
                    builder = builder.header(key.as_str(), value.as_str());
                }
                let body = request.body.unwrap_or_default();
                read_response(builder.send(body.as_str()))
            }
        };
        result.map_err(|error| Self::map_error(error, None))
    }
}

pub trait ProviderClient: Send + Sync {
    fn provider(&self) -> &str;
    fn dialects(&self) -> &[Dialect];
    fn capabilities(&self) -> Capabilities;

    fn capabilities_for(&self, dialect: Dialect) -> Capabilities {
        if self.dialects().contains(&dialect) {
            self.capabilities()
        } else {
            Capabilities::none()
        }
    }

    fn request(
        &self,
        dialect: Dialect,
        request: &Request,
        model: &str,
    ) -> Result<Completion, GatewayError>;

    fn stream(
        &self,
        dialect: Dialect,
        request: &Request,
        model: &str,
    ) -> Result<StreamBatch, GatewayError>;
}

pub fn openai_capabilities() -> Capabilities {
    Capabilities {
        files: false,
        web_search: false,
        ..Default::default()
    }
}

pub fn anthropic_capabilities() -> Capabilities {
    Capabilities {
        files: true,
        web_search: false,
        ..Default::default()
    }
}

pub fn google_capabilities() -> Capabilities {
    Capabilities {
        files: true,
        web_search: true,
        ..Default::default()
    }
}

pub fn compatible_capabilities() -> Capabilities {
    Capabilities {
        reasoning: false,
        images: false,
        files: false,
        web_search: false,
        ..Default::default()
    }
}

pub fn local_capabilities() -> Capabilities {
    compatible_capabilities()
}

pub fn gateway_capabilities() -> Capabilities {
    Capabilities {
        files: true,
        web_search: true,
        ..Default::default()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ClientKind {
    Gateway,
    OpenAi,
    Anthropic,
    Google,
    Compatible,
    Local,
}

#[derive(Clone)]
struct BaseClient {
    kind: ClientKind,
    provider: String,
    base_url: String,
    api_key: Option<String>,
    headers: HashMap<String, String>,
    dialects: Vec<Dialect>,
    capabilities: Capabilities,
    transport: Arc<dyn Transport>,
}

fn merge_headers(parts: &[&HashMap<String, String>]) -> HashMap<String, String> {
    let mut merged: HashMap<String, String> = HashMap::new();
    for part in parts {
        for (key, value) in part.iter() {
            merged.insert(key.to_lowercase(), value.clone());
        }
    }
    merged
}

fn encode_path(value: &str, preserve_slash: bool) -> String {
    let mut out = String::new();
    for byte in value.as_bytes() {
        let ch = *byte as char;
        if ch.is_ascii_alphanumeric()
            || matches!(ch, '-' | '.' | '_' | '~')
            || (preserve_slash && ch == '/')
        {
            out.push(ch);
        } else {
            out.push_str(&format!("%{:02X}", byte));
        }
    }
    out
}

impl BaseClient {
    fn new(
        kind: ClientKind,
        provider: &str,
        base_url: &str,
        api_key: Option<String>,
        dialects: Vec<Dialect>,
        capabilities: Capabilities,
    ) -> Self {
        Self {
            kind,
            provider: provider.to_string(),
            base_url: base_url.trim_end_matches('/').to_string(),
            api_key,
            headers: HashMap::new(),
            dialects,
            capabilities,
            transport: Arc::new(UreqTransport::default()),
        }
    }

    fn auth_headers(&self, dialect: Dialect) -> HashMap<String, String> {
        let mut headers = HashMap::new();
        match self.kind {
            ClientKind::Gateway => match dialect {
                Dialect::OpenAi | Dialect::Responses => {
                    if let Some(key) = &self.api_key {
                        headers.insert("authorization".to_string(), format!("Bearer {key}"));
                    }
                }
                Dialect::Anthropic => {
                    if let Some(key) = &self.api_key {
                        headers.insert("x-api-key".to_string(), key.clone());
                    }
                    headers.insert("anthropic-version".to_string(), "2023-06-01".to_string());
                }
                Dialect::Gemini => {
                    if let Some(key) = &self.api_key {
                        headers.insert("x-goog-api-key".to_string(), key.clone());
                    }
                }
            },
            ClientKind::OpenAi => {
                if let Some(key) = &self.api_key {
                    headers.insert("authorization".to_string(), format!("Bearer {key}"));
                }
            }
            ClientKind::Anthropic => {
                if let Some(key) = &self.api_key {
                    headers.insert("x-api-key".to_string(), key.clone());
                }
                headers.insert("anthropic-version".to_string(), "2023-06-01".to_string());
            }
            ClientKind::Google => {
                if let Some(key) = &self.api_key {
                    headers.insert("x-goog-api-key".to_string(), key.clone());
                }
            }
            ClientKind::Compatible | ClientKind::Local => {
                if let Some(key) = &self.api_key {
                    headers.insert("authorization".to_string(), format!("Bearer {key}"));
                }
            }
        }
        headers
    }

    fn build_http_request(
        &self,
        dialect: Dialect,
        request: &Request,
        model: &str,
        stream: bool,
    ) -> Result<HttpRequest, GatewayError> {
        if !self.dialects.contains(&dialect) {
            return Err(GatewayError::new(
                format!(
                    "provider {} does not support dialect {}",
                    self.provider, dialect
                ),
                "unsupported",
            )
            .with_status(422)
            .with_retryable(false)
            .with_dialect(dialect.as_str())
            .with_provider(&self.provider));
        }
        let payload = build_payload(dialect, model, request, stream).map_err(|error| {
            let message = match error {
                OpenGatewayError::InvalidInput(message) => message,
                other => other.to_string(),
            };
            GatewayError::new(message, "invalid_request")
                .with_status(400)
                .with_retryable(false)
                .with_provider(&self.provider)
        })?;
        let content_type = {
            let mut map = HashMap::new();
            map.insert("content-type".to_string(), "application/json".to_string());
            map
        };
        let auth = self.auth_headers(dialect);
        let headers = merge_headers(&[&content_type, &auth, &self.headers, &request.headers]);
        let base = &self.base_url;
        let url = match self.kind {
            ClientKind::Gateway => {
                let safe_model = encode_path(model, true);
                match dialect {
                    Dialect::OpenAi => join_gateway(base, "/v1/chat/completions"),
                    Dialect::Responses => join_gateway(base, "/v1/responses"),
                    Dialect::Anthropic => join_gateway(base, "/v1/messages"),
                    Dialect::Gemini => {
                        if stream {
                            join_gateway(
                                base,
                                &format!("/v1/models/{safe_model}:streamGenerateContent?alt=sse"),
                            )
                        } else {
                            join_gateway(base, &format!("/v1/models/{safe_model}:generateContent"))
                        }
                    }
                }
            }
            ClientKind::OpenAi | ClientKind::Compatible | ClientKind::Local => match dialect {
                Dialect::OpenAi => format!("{base}/chat/completions"),
                Dialect::Responses => format!("{base}/responses"),
                projected => format!("{base}/unsupported/{projected}"),
            },
            ClientKind::Anthropic => join_api(base, "/v1/messages"),
            ClientKind::Google => {
                let safe_model = encode_path(model, false);
                if stream {
                    format!("{base}/v1beta/models/{safe_model}:streamGenerateContent?alt=sse")
                } else {
                    format!("{base}/v1beta/models/{safe_model}:generateContent")
                }
            }
        };
        Ok(HttpRequest {
            method: "POST".to_string(),
            url,
            headers,
            body: Some(payload.to_string()),
        })
    }

    fn request(
        &self,
        dialect: Dialect,
        request: &Request,
        model: &str,
    ) -> Result<Completion, GatewayError> {
        let http_request = self.build_http_request(dialect, request, model, false)?;
        let response = self.transport.send(http_request)?;
        let body_value: Value = serde_json::from_str(&response.body)
            .unwrap_or_else(|_| Value::String(response.body.clone()));
        if response.status >= 400 {
            return Err(parse_gateway_error(
                response.status,
                &body_value,
                &response.headers,
                Some(dialect.as_str()),
                Some(&self.provider),
            ));
        }
        if !body_value.is_object() {
            return Err(GatewayError::new(
                "provider returned invalid JSON",
                "invalid_upstream_response",
            )
            .with_status(502)
            .with_retryable(true)
            .with_dialect(dialect.as_str())
            .with_provider(&self.provider));
        }
        parse_completion(dialect, model, &body_value, &response.headers)
    }

    fn stream(
        &self,
        dialect: Dialect,
        request: &Request,
        model: &str,
    ) -> Result<StreamBatch, GatewayError> {
        let http_request = self.build_http_request(dialect, request, model, true)?;
        let response = self.transport.send(http_request)?;
        if response.status >= 400 {
            let body_value: Value = serde_json::from_str(&response.body)
                .unwrap_or_else(|_| Value::String(response.body.clone()));
            return Err(parse_gateway_error(
                response.status,
                &body_value,
                &response.headers,
                Some(dialect.as_str()),
                Some(&self.provider),
            ));
        }
        let gateway = GatewayMetadata::from_headers(&response.headers);
        Ok(parse_stream_body(dialect, &response.body, Some(gateway)))
    }

    fn get_json(
        &self,
        path: &str,
        dialect: Dialect,
        query: Option<&str>,
    ) -> Result<(Value, HashMap<String, String>), GatewayError> {
        let content_type = {
            let mut map = HashMap::new();
            map.insert("content-type".to_string(), "application/json".to_string());
            map
        };
        let auth = self.auth_headers(dialect);
        let headers = merge_headers(&[&content_type, &auth, &self.headers]);
        let url = format!(
            "{}{}",
            join_gateway(&self.base_url, path),
            query.unwrap_or("")
        );
        let response = self.transport.send(HttpRequest {
            method: "GET".to_string(),
            url,
            headers,
            body: None,
        })?;
        let value: Value = serde_json::from_str(&response.body)
            .unwrap_or_else(|_| Value::String(response.body.clone()));
        if response.status >= 400 {
            return Err(parse_gateway_error(
                response.status,
                &value,
                &response.headers,
                Some(dialect.as_str()),
                Some(&self.provider),
            ));
        }
        Ok((value, response.headers))
    }
}

fn join_gateway(base: &str, path: &str) -> String {
    let mut base = base.trim_end_matches('/').to_string();
    if base.ends_with("/v1") && path.starts_with("/v1/") {
        base.truncate(base.len() - 3);
    }
    format!("{base}{path}")
}

fn join_api(base: &str, path: &str) -> String {
    let mut base = base.trim_end_matches('/').to_string();
    if base.ends_with("/v1") && path.starts_with("/v1/") {
        base.truncate(base.len() - 3);
    }
    format!("{base}{path}")
}

macro_rules! delegate_provider {
    ($type:ty) => {
        impl ProviderClient for $type {
            fn provider(&self) -> &str {
                &self.inner.provider
            }
            fn dialects(&self) -> &[Dialect] {
                &self.inner.dialects
            }
            fn capabilities(&self) -> Capabilities {
                self.inner.capabilities.clone()
            }
            fn request(
                &self,
                dialect: Dialect,
                request: &Request,
                model: &str,
            ) -> Result<Completion, GatewayError> {
                self.inner.request(dialect, request, model)
            }
            fn stream(
                &self,
                dialect: Dialect,
                request: &Request,
                model: &str,
            ) -> Result<StreamBatch, GatewayError> {
                self.inner.stream(dialect, request, model)
            }
        }
    };
}

pub struct OpenAIClient {
    inner: BaseClient,
}

impl OpenAIClient {
    pub fn new(api_key: impl Into<String>) -> Self {
        Self {
            inner: BaseClient::new(
                ClientKind::OpenAi,
                "openai",
                "https://api.openai.com/v1",
                Some(api_key.into()),
                vec![Dialect::OpenAi, Dialect::Responses],
                openai_capabilities(),
            ),
        }
    }
    pub fn with_base_url(mut self, base_url: impl Into<String>) -> Self {
        self.inner.base_url = base_url.into().trim_end_matches('/').to_string();
        self
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
}
delegate_provider!(OpenAIClient);

pub struct AnthropicClient {
    inner: BaseClient,
}

impl AnthropicClient {
    pub fn new(api_key: impl Into<String>) -> Self {
        Self {
            inner: BaseClient::new(
                ClientKind::Anthropic,
                "anthropic",
                "https://api.anthropic.com",
                Some(api_key.into()),
                vec![Dialect::Anthropic],
                anthropic_capabilities(),
            ),
        }
    }
    pub fn with_base_url(mut self, base_url: impl Into<String>) -> Self {
        self.inner.base_url = base_url.into().trim_end_matches('/').to_string();
        self
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
}
delegate_provider!(AnthropicClient);

pub struct GoogleClient {
    inner: BaseClient,
}

impl GoogleClient {
    pub fn new(api_key: impl Into<String>) -> Self {
        Self {
            inner: BaseClient::new(
                ClientKind::Google,
                "google",
                "https://generativelanguage.googleapis.com",
                Some(api_key.into()),
                vec![Dialect::Gemini],
                google_capabilities(),
            ),
        }
    }
    pub fn with_base_url(mut self, base_url: impl Into<String>) -> Self {
        self.inner.base_url = base_url.into().trim_end_matches('/').to_string();
        self
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
}
delegate_provider!(GoogleClient);

pub struct OpenAICompatibleClient {
    inner: BaseClient,
}

impl OpenAICompatibleClient {
    pub fn new(base_url: impl Into<String>) -> Self {
        Self {
            inner: BaseClient::new(
                ClientKind::Compatible,
                "openai-compatible",
                &base_url.into(),
                None,
                vec![Dialect::OpenAi],
                compatible_capabilities(),
            ),
        }
    }
    pub fn with_api_key(mut self, api_key: impl Into<String>) -> Self {
        self.inner.api_key = Some(api_key.into());
        self
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
    pub fn with_responses_dialect(mut self) -> Self {
        if !self.inner.dialects.contains(&Dialect::Responses) {
            self.inner.dialects.push(Dialect::Responses);
        }
        self
    }
}
delegate_provider!(OpenAICompatibleClient);

pub struct LocalClient {
    inner: BaseClient,
}

impl LocalClient {
    pub fn new(base_url: impl Into<String>) -> Self {
        Self {
            inner: BaseClient::new(
                ClientKind::Local,
                "local",
                &base_url.into(),
                None,
                vec![Dialect::OpenAi],
                local_capabilities(),
            ),
        }
    }
    pub fn with_api_key(mut self, api_key: impl Into<String>) -> Self {
        self.inner.api_key = Some(api_key.into());
        self
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
}
delegate_provider!(LocalClient);

pub struct GatewayClient {
    inner: BaseClient,
}

impl GatewayClient {
    pub fn new(
        base_url: impl Into<String>,
        gateway_api_key: impl Into<String>,
    ) -> Result<Self, OpenGatewayError> {
        let key = gateway_api_key.into();
        if key.is_empty() {
            return Err(OpenGatewayError::InvalidInput(
                "gateway_api_key is required in gateway mode".to_string(),
            ));
        }
        Ok(Self {
            inner: BaseClient::new(
                ClientKind::Gateway,
                "gateway",
                &base_url.into(),
                Some(key),
                vec![
                    Dialect::OpenAi,
                    Dialect::Responses,
                    Dialect::Anthropic,
                    Dialect::Gemini,
                ],
                gateway_capabilities(),
            ),
        })
    }
    pub fn with_transport(mut self, transport: Arc<dyn Transport>) -> Self {
        self.inner.transport = transport;
        self
    }
    pub fn with_headers(mut self, headers: HashMap<String, String>) -> Self {
        self.inner.headers = headers;
        self
    }
    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.inner.capabilities = capabilities;
        self
    }
    pub fn list_models(
        &self,
        dialect: Dialect,
        include_unavailable: bool,
    ) -> Result<(Value, HashMap<String, String>), GatewayError> {
        self.inner.get_json(
            "/v1/models",
            dialect,
            if include_unavailable {
                Some("?include_unavailable=true")
            } else {
                None
            },
        )
    }
    pub fn get_model(
        &self,
        model_id: &str,
        dialect: Dialect,
    ) -> Result<(Value, HashMap<String, String>), GatewayError> {
        let safe_id = encode_path(model_id, true);
        self.inner
            .get_json(&format!("/v1/models/{safe_id}"), dialect, None)
    }
    pub fn limits(&self) -> Result<(Value, HashMap<String, String>), GatewayError> {
        self.inner.get_json("/v1/limits", Dialect::OpenAi, None)
    }
}
delegate_provider!(GatewayClient);
