use crate::clients::{
    AnthropicClient, GatewayClient, GoogleClient, LocalClient, OpenAIClient,
    OpenAICompatibleClient, ProviderClient, Transport,
};
use crate::errors::{AllRoutesFailedError, AttemptFailure, GatewayError, OpenGatewayError};
use crate::features::{run_batch, run_tool_loop, Conversation, ToolHandler};
use crate::retry::{should_retry_error, RetryPolicy};
use crate::types::{
    required_capabilities, Capabilities, Completion, Dialect, LimitsResult, ModelsResult, Request,
    StreamEvent, StructuredResult,
};
use serde::de::DeserializeOwned;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub trait EventSink: Send + Sync {
    fn write(&self, event: &Value);
}

pub struct MemorySink {
    events: Mutex<Vec<Value>>,
}

impl Default for MemorySink {
    fn default() -> Self {
        Self::new()
    }
}

impl MemorySink {
    pub fn new() -> Self {
        Self {
            events: Mutex::new(Vec::new()),
        }
    }

    pub fn events(&self) -> Vec<Value> {
        self.events
            .lock()
            .map(|guard| guard.clone())
            .unwrap_or_default()
    }
}

impl EventSink for MemorySink {
    fn write(&self, event: &Value) {
        if let Ok(mut guard) = self.events.lock() {
            guard.push(event.clone());
        }
    }
}

pub struct JsonlSink {
    path: PathBuf,
}

impl JsonlSink {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }
}

impl EventSink for JsonlSink {
    fn write(&self, event: &Value) {
        if let Some(parent) = self.path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        if let Ok(mut file) = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)
        {
            let _ = writeln!(file, "{}", event);
        }
    }
}

impl<F> EventSink for F
where
    F: Fn(&Value) + Send + Sync,
{
    fn write(&self, event: &Value) {
        self(event);
    }
}

#[derive(Clone, Debug)]
pub struct HookContext {
    pub route: String,
    pub provider: Option<String>,
    pub model: String,
    pub dialect: Dialect,
    pub attempt: usize,
    pub request: Request,
    pub stream: bool,
}

pub type BeforeRequestHook = Arc<dyn Fn(&HookContext) -> Option<Request> + Send + Sync>;
pub type AfterResponseHook = Arc<dyn Fn(&HookContext, &Completion) + Send + Sync>;
pub type ErrorHook = Arc<dyn Fn(&HookContext, &GatewayError) + Send + Sync>;
pub type AfterAttemptHook = Arc<dyn Fn(&HookContext, Option<&GatewayError>) + Send + Sync>;

#[derive(Clone, Default)]
pub struct Hooks {
    pub before_request: Option<BeforeRequestHook>,
    pub after_response: Option<AfterResponseHook>,
    pub on_error: Option<ErrorHook>,
    pub after_attempt: Option<AfterAttemptHook>,
}

impl std::fmt::Debug for Hooks {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Hooks").finish()
    }
}

#[derive(Clone)]
pub struct Route {
    pub client: Arc<dyn ProviderClient>,
    pub model: String,
    pub name: String,
    pub provider: Option<String>,
    pub dialect: Option<Dialect>,
    pub capabilities: Option<Capabilities>,
}

impl Route {
    pub fn new(client: Arc<dyn ProviderClient>, model: impl Into<String>) -> Self {
        let model = model.into();
        let provider = Some(client.provider().to_string());
        let name = format!("{}:{}", client.provider(), model);
        Self {
            client,
            model,
            name,
            provider,
            dialect: None,
            capabilities: None,
        }
    }

    pub fn with_name(mut self, name: impl Into<String>) -> Self {
        self.name = name.into();
        self
    }

    pub fn with_provider(mut self, provider: impl Into<String>) -> Self {
        self.provider = Some(provider.into());
        self
    }

    pub fn with_dialect(mut self, dialect: Dialect) -> Self {
        self.dialect = Some(dialect);
        self
    }

    pub fn with_capabilities(mut self, capabilities: Capabilities) -> Self {
        self.capabilities = Some(capabilities);
        self
    }

    pub fn provider_name(&self) -> &str {
        self.provider
            .as_deref()
            .unwrap_or_else(|| self.client.provider())
    }

    pub fn capabilities_for(&self, dialect: Dialect) -> Capabilities {
        let base = self.client.capabilities_for(dialect);
        match &self.capabilities {
            Some(override_caps) => {
                if self.client.dialects().contains(&dialect) {
                    override_caps.clone()
                } else {
                    base
                }
            }
            None => base,
        }
    }
}

type SleepFn = Arc<dyn Fn(u64) + Send + Sync>;
type RandomFn = Arc<dyn Fn() -> f64 + Send + Sync>;
type ClockFn = Arc<dyn Fn() -> f64 + Send + Sync>;

pub struct CoreRouter {
    pub routes: Vec<Route>,
    pub retry_policy: RetryPolicy,
    pub observers: Vec<Arc<dyn EventSink>>,
    pub sinks: Vec<Arc<dyn EventSink>>,
    pub hooks: Option<Hooks>,
    sleep_fn: SleepFn,
    random_fn: Option<RandomFn>,
    clock_fn: ClockFn,
}

impl CoreRouter {
    pub fn new(routes: Vec<Route>) -> Self {
        let start = Instant::now();
        Self {
            routes,
            retry_policy: RetryPolicy::default(),
            observers: Vec::new(),
            sinks: Vec::new(),
            hooks: None,
            sleep_fn: Arc::new(|ms| std::thread::sleep(Duration::from_millis(ms))),
            random_fn: None,
            clock_fn: Arc::new(move || start.elapsed().as_secs_f64() * 1000.0),
        }
    }

    pub fn with_retry_policy(mut self, policy: RetryPolicy) -> Self {
        self.retry_policy = policy;
        self
    }

    pub fn with_observers(mut self, observers: Vec<Arc<dyn EventSink>>) -> Self {
        self.observers = observers;
        self
    }

    pub fn with_sinks(mut self, sinks: Vec<Arc<dyn EventSink>>) -> Self {
        self.sinks = sinks;
        self
    }

    pub fn with_hooks(mut self, hooks: Hooks) -> Self {
        self.hooks = Some(hooks);
        self
    }

    pub fn with_sleep(mut self, sleep: impl Fn(u64) + Send + Sync + 'static) -> Self {
        self.sleep_fn = Arc::new(sleep);
        self
    }

    pub fn with_random(mut self, random: impl Fn() -> f64 + Send + Sync + 'static) -> Self {
        self.random_fn = Some(Arc::new(random));
        self
    }

    pub fn with_clock(mut self, clock: impl Fn() -> f64 + Send + Sync + 'static) -> Self {
        self.clock_fn = Arc::new(clock);
        self
    }

    fn emit(&self, kind: &str, route: &Route, dialect: Dialect, attempt: usize, fields: Value) {
        let mut event = json!({
            "event": kind,
            "timestamp": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0),
            "route": route.name,
            "provider": route.provider_name(),
            "model": route.model,
            "dialect": dialect.as_str(),
            "attempt": attempt,
        });
        if let (Some(target), Some(extra)) = (event.as_object_mut(), fields.as_object()) {
            for (key, value) in extra {
                target.insert(key.clone(), value.clone());
            }
        }
        for target in self.observers.iter().chain(self.sinks.iter()) {
            target.write(&event);
        }
    }

    fn emit_request_failed(&self, attempts: &[AttemptFailure], dialect: Dialect, stream: bool) {
        let event = json!({
            "event": "request_failed",
            "timestamp": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0),
            "dialect": dialect.as_str(),
            "stream": stream,
            "attempt_count": attempts.len(),
            "attempts": attempts.iter().map(|a| a.to_value()).collect::<Vec<_>>(),
        });
        for target in self.observers.iter().chain(self.sinks.iter()) {
            target.write(&event);
        }
    }

    fn capability_error(
        &self,
        route: &Route,
        dialect: Dialect,
        required: &[&str],
    ) -> Option<GatewayError> {
        let caps = route.capabilities_for(dialect);
        let mut missing = Vec::new();
        if !route.client.dialects().contains(&dialect) {
            missing.push("dialect".to_string());
        }
        missing.extend(caps.missing(required));
        if missing.is_empty() {
            return None;
        }
        Some(
            GatewayError::new(
                format!(
                    "route {} does not support: {}",
                    route.name,
                    missing.join(", ")
                ),
                "unsupported",
            )
            .with_status(422)
            .with_retryable(false)
            .with_param(missing[0].clone())
            .with_dialect(dialect.as_str())
            .with_provider(route.provider_name()),
        )
    }

    fn apply_before_hook(&self, context: &HookContext) -> Request {
        if let Some(hooks) = &self.hooks {
            if let Some(before) = &hooks.before_request {
                if let Some(updated) = before(context) {
                    return updated;
                }
            }
        }
        context.request.clone()
    }

    pub fn complete(
        &self,
        request: impl Into<Request>,
        dialect: Dialect,
    ) -> Result<Completion, OpenGatewayError> {
        self.retry_policy.validate()?;
        let base_request = request.into();
        let required = required_capabilities(&base_request, false);
        let mut attempts: Vec<AttemptFailure> = Vec::new();
        let deadline_ms = (self.clock_fn)() + self.retry_policy.max_elapsed_ms;
        let mut deadline_exceeded = false;
        for route in &self.routes {
            let route_dialect = route.dialect.unwrap_or(dialect);
            if let Some(error) = self.capability_error(route, route_dialect, &required) {
                attempts.push(AttemptFailure {
                    route: route.name.clone(),
                    provider: Some(route.provider_name().to_string()),
                    model: route.model.clone(),
                    dialect: route_dialect.as_str().to_string(),
                    attempt: 1,
                    error: error.clone(),
                    dispatched: false,
                });
                self.emit(
                    "route_skipped",
                    route,
                    route_dialect,
                    1,
                    json!({
                        "stream": false,
                        "code": error.code,
                        "status": error.status,
                        "dispatched": false,
                    }),
                );
                continue;
            }
            let mut current_request = base_request.clone();
            for attempt in 1..=self.retry_policy.max_attempts {
                let base_context = HookContext {
                    route: route.name.clone(),
                    provider: Some(route.provider_name().to_string()),
                    model: route.model.clone(),
                    dialect: route_dialect,
                    attempt,
                    request: current_request.clone(),
                    stream: false,
                };
                current_request = self.apply_before_hook(&base_context);
                let context = HookContext {
                    request: current_request.clone(),
                    ..base_context
                };
                self.emit(
                    "attempt_started",
                    route,
                    route_dialect,
                    attempt,
                    json!({"stream": false}),
                );
                let started = Instant::now();
                match route
                    .client
                    .request(route_dialect, &current_request, &route.model)
                {
                    Ok(completion) => {
                        let duration_ms = started.elapsed().as_secs_f64() * 1000.0;
                        self.emit(
                            "attempt_succeeded",
                            route,
                            route_dialect,
                            attempt,
                            json!({
                                "stream": false,
                                "duration_ms": duration_ms,
                                "status": completion.status,
                                "usage": completion.usage.to_value(),
                                "gateway": completion.gateway.to_value(),
                            }),
                        );
                        if let Some(hooks) = &self.hooks {
                            if let Some(after_attempt) = &hooks.after_attempt {
                                after_attempt(&context, None);
                            }
                            if let Some(after_response) = &hooks.after_response {
                                after_response(&context, &completion);
                            }
                        }
                        return Ok(completion);
                    }
                    Err(error) => {
                        let duration_ms = started.elapsed().as_secs_f64() * 1000.0;
                        attempts.push(AttemptFailure {
                            route: route.name.clone(),
                            provider: Some(route.provider_name().to_string()),
                            model: route.model.clone(),
                            dialect: route_dialect.as_str().to_string(),
                            attempt,
                            error: error.clone(),
                            dispatched: true,
                        });
                        let mut fields = json!({
                            "stream": false,
                            "duration_ms": duration_ms,
                            "dispatched": true,
                        });
                        if let (Some(map), Some(meta)) =
                            (fields.as_object_mut(), error.metadata_value().as_object())
                        {
                            for (key, value) in meta {
                                map.insert(key.clone(), value.clone());
                            }
                        }
                        self.emit("attempt_failed", route, route_dialect, attempt, fields);
                        if let Some(hooks) = &self.hooks {
                            if let Some(after_attempt) = &hooks.after_attempt {
                                after_attempt(&context, Some(&error));
                            }
                            if let Some(on_error) = &hooks.on_error {
                                on_error(&context, &error);
                            }
                        }
                        if attempt >= self.retry_policy.max_attempts || !should_retry_error(&error)
                        {
                            break;
                        }
                        let random = self.random_fn.as_ref().map(|f| f());
                        let delay_ms = self.retry_policy.compute_delay_ms(
                            attempt,
                            error.retry_after_seconds,
                            random,
                        );
                        let remaining_ms = deadline_ms - (self.clock_fn)();
                        if delay_ms > remaining_ms {
                            // The requested wait would exceed the caller's
                            // retry deadline; do not sleep or retry, and keep
                            // the error's timing metadata intact.
                            deadline_exceeded = true;
                            break;
                        }
                        self.emit(
                            "retry_scheduled",
                            route,
                            route_dialect,
                            attempt + 1,
                            json!({
                                "stream": false,
                                "delay_ms": delay_ms,
                                "code": error.code,
                            }),
                        );
                        if delay_ms > 0.0 {
                            (self.sleep_fn)(delay_ms.round() as u64);
                        }
                    }
                }
            }
            if deadline_exceeded {
                break;
            }
        }
        self.emit_request_failed(&attempts, dialect, false);
        Err(OpenGatewayError::AllRoutesFailed(
            AllRoutesFailedError::new(attempts),
        ))
    }

    /// Streams get one attempt per route. Failures before any event fall back
    /// to the next route; failures after output are surfaced immediately.
    pub fn stream(
        &self,
        request: impl Into<Request>,
        dialect: Dialect,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.retry_policy.validate()?;
        let base_request = request.into();
        let required = required_capabilities(&base_request, true);
        let mut attempts: Vec<AttemptFailure> = Vec::new();
        for route in &self.routes {
            let route_dialect = route.dialect.unwrap_or(dialect);
            if let Some(error) = self.capability_error(route, route_dialect, &required) {
                attempts.push(AttemptFailure {
                    route: route.name.clone(),
                    provider: Some(route.provider_name().to_string()),
                    model: route.model.clone(),
                    dialect: route_dialect.as_str().to_string(),
                    attempt: 1,
                    error: error.clone(),
                    dispatched: false,
                });
                self.emit(
                    "route_skipped",
                    route,
                    route_dialect,
                    1,
                    json!({
                        "stream": true,
                        "code": error.code,
                        "status": error.status,
                        "dispatched": false,
                    }),
                );
                continue;
            }
            let base_context = HookContext {
                route: route.name.clone(),
                provider: Some(route.provider_name().to_string()),
                model: route.model.clone(),
                dialect: route_dialect,
                attempt: 1,
                request: base_request.clone(),
                stream: true,
            };
            let current_request = self.apply_before_hook(&base_context);
            let context = HookContext {
                request: current_request.clone(),
                ..base_context
            };
            self.emit(
                "attempt_started",
                route,
                route_dialect,
                1,
                json!({"stream": true}),
            );
            let started = Instant::now();
            match route
                .client
                .stream(route_dialect, &current_request, &route.model)
            {
                Ok(batch) => {
                    if !batch.events.is_empty() {
                        self.emit(
                            "stream_started",
                            route,
                            route_dialect,
                            1,
                            json!({"stream": true}),
                        );
                        if let Some(hooks) = &self.hooks {
                            if let Some(after_attempt) = &hooks.after_attempt {
                                after_attempt(&context, None);
                            }
                        }
                        if let Some(error) = batch.error {
                            let duration_ms = started.elapsed().as_secs_f64() * 1000.0;
                            attempts.push(AttemptFailure {
                                route: route.name.clone(),
                                provider: Some(route.provider_name().to_string()),
                                model: route.model.clone(),
                                dialect: route_dialect.as_str().to_string(),
                                attempt: 1,
                                error: error.clone(),
                                dispatched: true,
                            });
                            let mut fields = json!({
                                "stream": true,
                                "duration_ms": duration_ms,
                                "emitted": true,
                            });
                            if let (Some(map), Some(meta)) =
                                (fields.as_object_mut(), error.metadata_value().as_object())
                            {
                                for (key, value) in meta {
                                    map.insert(key.clone(), value.clone());
                                }
                            }
                            self.emit("stream_failed", route, route_dialect, 1, fields);
                            if let Some(hooks) = &self.hooks {
                                if let Some(on_error) = &hooks.on_error {
                                    on_error(&context, &error);
                                }
                            }
                            return Err(OpenGatewayError::Gateway(error));
                        }
                        self.emit(
                            "stream_completed",
                            route,
                            route_dialect,
                            1,
                            json!({
                                "stream": true,
                                "duration_ms": started.elapsed().as_secs_f64() * 1000.0,
                            }),
                        );
                        return Ok(batch.events);
                    }
                    if let Some(error) = batch.error {
                        let duration_ms = started.elapsed().as_secs_f64() * 1000.0;
                        attempts.push(AttemptFailure {
                            route: route.name.clone(),
                            provider: Some(route.provider_name().to_string()),
                            model: route.model.clone(),
                            dialect: route_dialect.as_str().to_string(),
                            attempt: 1,
                            error: error.clone(),
                            dispatched: true,
                        });
                        let mut fields = json!({
                            "stream": true,
                            "duration_ms": duration_ms,
                            "dispatched": true,
                        });
                        if let (Some(map), Some(meta)) =
                            (fields.as_object_mut(), error.metadata_value().as_object())
                        {
                            for (key, value) in meta {
                                map.insert(key.clone(), value.clone());
                            }
                        }
                        self.emit("attempt_failed", route, route_dialect, 1, fields);
                        if let Some(hooks) = &self.hooks {
                            if let Some(after_attempt) = &hooks.after_attempt {
                                after_attempt(&context, Some(&error));
                            }
                            if let Some(on_error) = &hooks.on_error {
                                on_error(&context, &error);
                            }
                        }
                        continue;
                    }
                    self.emit(
                        "stream_completed",
                        route,
                        route_dialect,
                        1,
                        json!({"stream": true}),
                    );
                    return Ok(Vec::new());
                }
                Err(error) => {
                    let duration_ms = started.elapsed().as_secs_f64() * 1000.0;
                    attempts.push(AttemptFailure {
                        route: route.name.clone(),
                        provider: Some(route.provider_name().to_string()),
                        model: route.model.clone(),
                        dialect: route_dialect.as_str().to_string(),
                        attempt: 1,
                        error: error.clone(),
                        dispatched: true,
                    });
                    let mut fields = json!({
                        "stream": true,
                        "duration_ms": duration_ms,
                        "dispatched": true,
                    });
                    if let (Some(map), Some(meta)) =
                        (fields.as_object_mut(), error.metadata_value().as_object())
                    {
                        for (key, value) in meta {
                            map.insert(key.clone(), value.clone());
                        }
                    }
                    self.emit("attempt_failed", route, route_dialect, 1, fields);
                    if let Some(hooks) = &self.hooks {
                        if let Some(after_attempt) = &hooks.after_attempt {
                            after_attempt(&context, Some(&error));
                        }
                        if let Some(on_error) = &hooks.on_error {
                            on_error(&context, &error);
                        }
                    }
                    continue;
                }
            }
        }
        self.emit_request_failed(&attempts, dialect, true);
        Err(OpenGatewayError::AllRoutesFailed(
            AllRoutesFailedError::new(attempts),
        ))
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RouterMode {
    Gateway,
    Direct,
}

pub struct RouterOptions {
    pub mode: RouterMode,
    pub base_url: Option<String>,
    pub gateway_api_key: Option<String>,
    pub provider: Option<String>,
    pub provider_api_key: Option<String>,
    pub dialect: Dialect,
    pub retry_policy: Option<RetryPolicy>,
    pub capabilities: Option<Capabilities>,
    pub observers: Vec<Arc<dyn EventSink>>,
    pub sinks: Vec<Arc<dyn EventSink>>,
    pub hooks: Option<Hooks>,
    pub headers: HashMap<String, String>,
    pub transport: Option<Arc<dyn Transport>>,
    pub sleep: Option<Arc<dyn Fn(u64) + Send + Sync>>,
    pub random: Option<Arc<dyn Fn() -> f64 + Send + Sync>>,
    pub clock: Option<Arc<dyn Fn() -> f64 + Send + Sync>>,
}

impl Default for RouterOptions {
    fn default() -> Self {
        Self {
            mode: RouterMode::Gateway,
            base_url: None,
            gateway_api_key: None,
            provider: None,
            provider_api_key: None,
            dialect: Dialect::OpenAi,
            retry_policy: None,
            capabilities: None,
            observers: Vec::new(),
            sinks: Vec::new(),
            hooks: None,
            headers: HashMap::new(),
            transport: None,
            sleep: None,
            random: None,
            clock: None,
        }
    }
}

impl RouterOptions {
    pub fn gateway(base_url: impl Into<String>, gateway_api_key: impl Into<String>) -> Self {
        Self {
            mode: RouterMode::Gateway,
            base_url: Some(base_url.into()),
            gateway_api_key: Some(gateway_api_key.into()),
            ..Default::default()
        }
    }

    pub fn direct(
        provider: impl Into<String>,
        provider_api_key: Option<String>,
        base_url: Option<String>,
    ) -> Self {
        Self {
            mode: RouterMode::Direct,
            provider: Some(provider.into()),
            provider_api_key,
            base_url,
            ..Default::default()
        }
    }
}

pub struct Router {
    pub model: String,
    pub mode: RouterMode,
    pub dialect: Dialect,
    pub provider: Option<String>,
    pub route: Route,
    core: CoreRouter,
    gateway: Option<Arc<GatewayClient>>,
}

fn invalid(message: impl Into<String>) -> OpenGatewayError {
    OpenGatewayError::InvalidInput(message.into())
}

impl Router {
    pub fn new(model: impl Into<String>, options: RouterOptions) -> Result<Self, OpenGatewayError> {
        let model = model.into();
        let (client, route_model, gateway, provider): (
            Arc<dyn ProviderClient>,
            String,
            Option<Arc<GatewayClient>>,
            Option<String>,
        ) = match options.mode {
            RouterMode::Gateway => {
                if options.provider_api_key.is_some() {
                    return Err(invalid(
                        "provider_api_key is only accepted in direct mode; gateway mode uses gateway_api_key",
                    ));
                }
                let key = options.gateway_api_key.unwrap_or_default();
                if key.is_empty() {
                    return Err(invalid("gateway_api_key is required in gateway mode"));
                }
                let base_url = options
                    .base_url
                    .unwrap_or_else(|| "http://localhost:8080".to_string());
                let mut gateway_client = GatewayClient::new(base_url, key)?;
                if !options.headers.is_empty() {
                    gateway_client = gateway_client.with_headers(options.headers.clone());
                }
                if let Some(caps) = options.capabilities.clone() {
                    gateway_client = gateway_client.with_capabilities(caps);
                }
                if let Some(transport) = options.transport.clone() {
                    gateway_client = gateway_client.with_transport(transport);
                }
                let gateway = Arc::new(gateway_client);
                (gateway.clone(), model.clone(), Some(gateway), None)
            }
            RouterMode::Direct => {
                if options.gateway_api_key.is_some() {
                    return Err(invalid(
                        "gateway_api_key is only accepted in gateway mode; direct mode uses provider_api_key",
                    ));
                }
                let raw_provider = options
                    .provider
                    .ok_or_else(|| invalid("provider is required in direct mode"))?;
                let normalized = raw_provider.to_lowercase().replace('_', "-");
                let canonical = match normalized.as_str() {
                    "openai" => "openai",
                    "anthropic" => "anthropic",
                    "google" | "gemini" => "google",
                    "openai-compatible" | "openai-compat" | "compatible" => "openai-compatible",
                    "local" | "ollama" => "local",
                    _ => {
                        return Err(invalid(format!(
                            "unsupported direct provider: {raw_provider}"
                        )))
                    }
                };
                let transport = options.transport.clone();
                let headers = options.headers.clone();
                let caps = options.capabilities.clone();
                let client: Arc<dyn ProviderClient> = match canonical {
                    "openai" => {
                        let key = options.provider_api_key.ok_or_else(|| {
                            invalid("provider_api_key is required for the openai provider")
                        })?;
                        let mut c = OpenAIClient::new(key);
                        if let Some(base) = options.base_url {
                            c = c.with_base_url(base);
                        }
                        if !headers.is_empty() {
                            c = c.with_headers(headers);
                        }
                        if let Some(caps) = caps {
                            c = c.with_capabilities(caps);
                        }
                        if let Some(transport) = transport {
                            c = c.with_transport(transport);
                        }
                        Arc::new(c)
                    }
                    "anthropic" => {
                        let key = options.provider_api_key.ok_or_else(|| {
                            invalid("provider_api_key is required for the anthropic provider")
                        })?;
                        let mut c = AnthropicClient::new(key);
                        if let Some(base) = options.base_url {
                            c = c.with_base_url(base);
                        }
                        if !headers.is_empty() {
                            c = c.with_headers(headers);
                        }
                        if let Some(caps) = caps {
                            c = c.with_capabilities(caps);
                        }
                        if let Some(transport) = transport {
                            c = c.with_transport(transport);
                        }
                        Arc::new(c)
                    }
                    "google" => {
                        let key = options.provider_api_key.ok_or_else(|| {
                            invalid("provider_api_key is required for the google provider")
                        })?;
                        let mut c = GoogleClient::new(key);
                        if let Some(base) = options.base_url {
                            c = c.with_base_url(base);
                        }
                        if !headers.is_empty() {
                            c = c.with_headers(headers);
                        }
                        if let Some(caps) = caps {
                            c = c.with_capabilities(caps);
                        }
                        if let Some(transport) = transport {
                            c = c.with_transport(transport);
                        }
                        Arc::new(c)
                    }
                    "openai-compatible" => {
                        let base = options.base_url.ok_or_else(|| {
                            invalid("base_url is required for the openai-compatible provider")
                        })?;
                        let mut c = OpenAICompatibleClient::new(base);
                        if let Some(key) = options.provider_api_key {
                            c = c.with_api_key(key);
                        }
                        if !headers.is_empty() {
                            c = c.with_headers(headers);
                        }
                        if let Some(caps) = caps {
                            c = c.with_capabilities(caps);
                        }
                        if let Some(transport) = transport {
                            c = c.with_transport(transport);
                        }
                        Arc::new(c)
                    }
                    _ => {
                        let base = options.base_url.ok_or_else(|| {
                            invalid("base_url is required for the local provider")
                        })?;
                        let mut c = LocalClient::new(base);
                        if let Some(key) = options.provider_api_key {
                            c = c.with_api_key(key);
                        }
                        if !headers.is_empty() {
                            c = c.with_headers(headers);
                        }
                        if let Some(caps) = caps {
                            c = c.with_capabilities(caps);
                        }
                        if let Some(transport) = transport {
                            c = c.with_transport(transport);
                        }
                        Arc::new(c)
                    }
                };
                let route_model = direct_model(&model, canonical);
                (client, route_model, None, Some(canonical.to_string()))
            }
        };
        let route = Route {
            client,
            model: route_model,
            name: "router".to_string(),
            provider: Some(provider.clone().unwrap_or_else(|| "gateway".to_string())),
            dialect: None,
            capabilities: options.capabilities,
        };
        let mut core = CoreRouter::new(vec![route.clone()]);
        if let Some(policy) = options.retry_policy {
            core = core.with_retry_policy(policy);
        }
        if !options.observers.is_empty() {
            core = core.with_observers(options.observers);
        }
        if !options.sinks.is_empty() {
            core = core.with_sinks(options.sinks);
        }
        if let Some(hooks) = options.hooks {
            core = core.with_hooks(hooks);
        }
        if let Some(sleep) = options.sleep {
            core = core.with_sleep(move |ms| sleep(ms));
        }
        if let Some(random) = options.random {
            core = core.with_random(move || random());
        }
        if let Some(clock) = options.clock {
            core = core.with_clock(move || clock());
        }
        Ok(Self {
            model,
            mode: options.mode,
            dialect: options.dialect,
            provider,
            route,
            core,
            gateway,
        })
    }

    fn unwrap_error(error: OpenGatewayError) -> OpenGatewayError {
        match error {
            OpenGatewayError::AllRoutesFailed(failed) if failed.last_error.is_some() => {
                OpenGatewayError::Gateway(failed.last_error.unwrap())
            }
            other => other,
        }
    }

    pub(crate) fn complete_with_dialect(
        &self,
        request: impl Into<Request>,
        dialect: Dialect,
    ) -> Result<Completion, OpenGatewayError> {
        self.core
            .complete(request, dialect)
            .map_err(Self::unwrap_error)
    }

    pub fn complete(&self, request: impl Into<Request>) -> Result<Completion, OpenGatewayError> {
        self.complete_with_dialect(request, self.dialect)
    }

    pub fn chat(&self, request: impl Into<Request>) -> Result<Completion, OpenGatewayError> {
        self.complete_with_dialect(request, Dialect::OpenAi)
    }

    pub fn responses(&self, request: impl Into<Request>) -> Result<Completion, OpenGatewayError> {
        self.complete_with_dialect(request, Dialect::Responses)
    }

    pub fn messages(&self, request: impl Into<Request>) -> Result<Completion, OpenGatewayError> {
        self.complete_with_dialect(request, Dialect::Anthropic)
    }

    pub fn generate_content(
        &self,
        request: impl Into<Request>,
    ) -> Result<Completion, OpenGatewayError> {
        self.complete_with_dialect(request, Dialect::Gemini)
    }

    fn stream_with_dialect(
        &self,
        request: impl Into<Request>,
        dialect: Dialect,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.core
            .stream(request, dialect)
            .map_err(Self::unwrap_error)
    }

    pub fn stream(
        &self,
        request: impl Into<Request>,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.stream_with_dialect(request, self.dialect)
    }

    pub fn stream_chat(
        &self,
        request: impl Into<Request>,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.stream_with_dialect(request, Dialect::OpenAi)
    }

    pub fn stream_responses(
        &self,
        request: impl Into<Request>,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.stream_with_dialect(request, Dialect::Responses)
    }

    pub fn stream_messages(
        &self,
        request: impl Into<Request>,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.stream_with_dialect(request, Dialect::Anthropic)
    }

    pub fn stream_generate_content(
        &self,
        request: impl Into<Request>,
    ) -> Result<Vec<StreamEvent>, OpenGatewayError> {
        self.stream_with_dialect(request, Dialect::Gemini)
    }

    pub fn structured<T: DeserializeOwned>(
        &self,
        mut request: Request,
        schema: Option<Value>,
        dialect: Option<Dialect>,
    ) -> Result<StructuredResult<T>, OpenGatewayError> {
        if let Some(schema) = schema {
            request.schema = Some(schema);
        }
        if request.schema.is_none() && request.response_format.is_none() {
            return Err(invalid(
                "structured output requires a schema or response_format",
            ));
        }
        let completion = self.complete_with_dialect(request, dialect.unwrap_or(self.dialect))?;
        let parsed: T = serde_json::from_str(&completion.text).map_err(|error| {
            OpenGatewayError::StructuredOutputParse {
                message: format!("structured output is not valid typed JSON: {error}"),
            }
        })?;
        Ok(StructuredResult {
            data: parsed,
            text: completion.text.clone(),
            response: completion,
        })
    }

    pub fn structured_with<T, F>(
        &self,
        mut request: Request,
        schema: Option<Value>,
        parser: F,
        dialect: Option<Dialect>,
    ) -> Result<StructuredResult<T>, OpenGatewayError>
    where
        F: FnOnce(Value) -> Result<T, String>,
    {
        if let Some(schema) = schema {
            request.schema = Some(schema);
        }
        if request.schema.is_none() && request.response_format.is_none() {
            return Err(invalid(
                "structured output requires a schema or response_format",
            ));
        }
        let completion = self.complete_with_dialect(request, dialect.unwrap_or(self.dialect))?;
        let value: Value = serde_json::from_str(&completion.text).map_err(|error| {
            OpenGatewayError::StructuredOutputParse {
                message: format!("structured output is not valid JSON: {error}"),
            }
        })?;
        let data = parser(value).map_err(|message| OpenGatewayError::StructuredOutputParse {
            message: format!("structured output failed typed parsing: {message}"),
        })?;
        Ok(StructuredResult {
            data,
            text: completion.text.clone(),
            response: completion,
        })
    }

    pub fn tool_loop(
        &self,
        request: Request,
        handlers: &HashMap<String, ToolHandler>,
        dialect: Option<Dialect>,
        max_iterations: usize,
    ) -> Result<crate::types::ToolLoopResult, OpenGatewayError> {
        run_tool_loop(self, request, handlers, dialect, max_iterations)
    }

    pub fn batch(
        &self,
        requests: Vec<Request>,
        dialect: Option<Dialect>,
        concurrency: usize,
        raise_errors: bool,
    ) -> Result<Vec<crate::types::BatchItem>, OpenGatewayError> {
        run_batch(self, requests, dialect, concurrency, raise_errors)
    }

    pub fn conversation(
        &self,
        system: Option<String>,
        dialect: Option<Dialect>,
    ) -> Conversation<'_> {
        Conversation::new(self, system, dialect)
    }

    pub fn list_models(
        &self,
        dialect: Option<Dialect>,
        include_unavailable: bool,
    ) -> Result<ModelsResult, OpenGatewayError> {
        let gateway = self
            .gateway
            .as_ref()
            .ok_or_else(|| invalid("model listing requires gateway mode"))?;
        let dialect = dialect.unwrap_or(self.dialect);
        let (raw, headers) = gateway
            .list_models(dialect, include_unavailable)
            .map_err(OpenGatewayError::Gateway)?;
        let models = raw
            .get("data")
            .and_then(|v| v.as_array())
            .or_else(|| raw.get("models").and_then(|v| v.as_array()))
            .cloned()
            .unwrap_or_default();
        Ok(ModelsResult {
            models,
            raw,
            gateway: crate::types::GatewayMetadata::from_headers(&headers),
            headers,
        })
    }

    pub fn get_model(
        &self,
        model_id: &str,
        dialect: Option<Dialect>,
    ) -> Result<Value, OpenGatewayError> {
        let gateway = self
            .gateway
            .as_ref()
            .ok_or_else(|| invalid("model lookup requires gateway mode"))?;
        let (raw, _) = gateway
            .get_model(model_id, dialect.unwrap_or(self.dialect))
            .map_err(OpenGatewayError::Gateway)?;
        Ok(raw)
    }

    pub fn limits(&self) -> Result<LimitsResult, OpenGatewayError> {
        let gateway = self
            .gateway
            .as_ref()
            .ok_or_else(|| invalid("limits lookup requires gateway mode"))?;
        let (raw, headers) = gateway.limits().map_err(OpenGatewayError::Gateway)?;
        Ok(LimitsResult {
            data: raw.clone(),
            raw,
            gateway: crate::types::GatewayMetadata::from_headers(&headers),
            headers,
        })
    }
}

fn direct_model(model: &str, provider: &str) -> String {
    let prefixes: &[&str] = match provider {
        "openai" => &["openai"],
        "anthropic" => &["anthropic"],
        "google" => &["google", "gemini"],
        "openai-compatible" => &["openai-compatible", "openai"],
        "local" => &["local"],
        _ => &[],
    };
    if let Some((head, rest)) = model.split_once('/') {
        if prefixes
            .iter()
            .any(|prefix| head.eq_ignore_ascii_case(prefix))
        {
            return rest.to_string();
        }
    }
    model.to_string()
}
