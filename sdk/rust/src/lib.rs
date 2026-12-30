//! Official OpenGateway Rust SDK.
//!
//! Provides the high-level [`Router`] (one model ID across the four gateway
//! dialects, gateway mode or direct-provider mode) and the lower-level
//! [`CoreRouter`] with ordered routes, provider clients, hooks, observers
//! and sinks.

pub mod clients;
pub mod dialects;
pub mod errors;
pub mod features;
pub mod retry;
pub mod router;
pub mod types;

pub const VERSION: &str = "0.1.0";

pub use clients::{
    AnthropicClient, GatewayClient, GoogleClient, LocalClient, OpenAIClient,
    OpenAICompatibleClient, ProviderClient, Transport, UreqTransport,
};
pub use errors::{
    error_spec, AllRoutesFailedError, AttemptFailure, GatewayError, OpenGatewayError,
};
pub use features::{Conversation, ToolHandler};
pub use retry::RetryPolicy;
pub use router::{
    CoreRouter, EventSink, HookContext, Hooks, JsonlSink, MemorySink, Route, Router, RouterMode,
    RouterOptions,
};
pub use types::{
    Capabilities, Completion, Dialect, GatewayMetadata, LimitsResult, Message, ModelsResult,
    Request, StreamBatch, StreamEvent, StructuredResult, Tool, ToolCall, ToolLoopResult, Usage,
};
