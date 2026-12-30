use crate::errors::OpenGatewayError;
use crate::router::Router;
use crate::types::{BatchItem, Completion, Dialect, Message, Request, ToolLoopResult};
use serde_json::{json, Map, Value};
use std::collections::HashMap;

pub type ToolHandler = Box<dyn Fn(&Map<String, Value>) -> Result<Value, String> + Send + Sync>;

pub fn run_tool_loop(
    router: &Router,
    request: Request,
    handlers: &HashMap<String, ToolHandler>,
    dialect: Option<Dialect>,
    max_iterations: usize,
) -> Result<ToolLoopResult, OpenGatewayError> {
    if max_iterations < 1 {
        return Err(OpenGatewayError::InvalidInput(
            "max_iterations must be >= 1".to_string(),
        ));
    }
    let base = request;
    let mut messages = base.messages.clone();
    let target = dialect.unwrap_or(router.dialect);
    for iteration in 1..=max_iterations {
        let current = Request {
            messages: messages.clone(),
            ..base.clone()
        };
        let response = router.complete_with_dialect(current, target)?;
        if response.tool_calls.is_empty() {
            messages.push(Message::assistant(json!(response.text)));
            return Ok(ToolLoopResult {
                messages,
                response,
                iterations: iteration,
            });
        }
        messages.push(Message {
            role: "assistant".to_string(),
            content: json!(response.text),
            name: None,
            tool_call_id: None,
            tool_calls: response.tool_calls.clone(),
        });
        for call in &response.tool_calls {
            let handler = handlers.get(&call.name).ok_or_else(|| {
                OpenGatewayError::InvalidInput(format!(
                    "no handler registered for tool '{}'",
                    call.name
                ))
            })?;
            let args = call.parsed_arguments().map_err(|_| {
                OpenGatewayError::InvalidInput(format!(
                    "tool '{}' arguments are not valid JSON",
                    call.name
                ))
            })?;
            let result = handler(&args).map_err(OpenGatewayError::InvalidInput)?;
            let content = match result {
                Value::String(text) => text,
                other => other.to_string(),
            };
            messages.push(Message::tool(call.id.clone(), call.name.clone(), content));
        }
    }
    Err(OpenGatewayError::InvalidInput(format!(
        "tool loop did not finish within {max_iterations} iterations"
    )))
}

pub fn run_batch(
    router: &Router,
    requests: Vec<Request>,
    dialect: Option<Dialect>,
    concurrency: usize,
    raise_errors: bool,
) -> Result<Vec<BatchItem>, OpenGatewayError> {
    if concurrency < 1 {
        return Err(OpenGatewayError::InvalidInput(
            "concurrency must be >= 1".to_string(),
        ));
    }
    let target = dialect.unwrap_or(router.dialect);
    let mut items = Vec::with_capacity(requests.len());
    for (index, request) in requests.into_iter().enumerate() {
        match router.complete_with_dialect(request, target) {
            Ok(response) => items.push(BatchItem {
                index,
                response: Some(response),
                error: None,
            }),
            Err(error) => {
                if raise_errors {
                    return Err(error);
                }
                items.push(BatchItem {
                    index,
                    response: None,
                    error: Some(error.to_string()),
                });
            }
        }
    }
    Ok(items)
}

pub struct Conversation<'a> {
    router: &'a Router,
    dialect: Dialect,
    system: Option<String>,
    messages: Vec<Message>,
}

impl<'a> Conversation<'a> {
    pub fn new(router: &'a Router, system: Option<String>, dialect: Option<Dialect>) -> Self {
        Self {
            router,
            dialect: dialect.unwrap_or(router.dialect),
            system,
            messages: Vec::new(),
        }
    }

    pub fn messages(&self) -> Vec<Message> {
        self.messages.clone()
    }

    pub fn len(&self) -> usize {
        self.messages.len()
    }

    pub fn is_empty(&self) -> bool {
        self.messages.is_empty()
    }

    pub fn add_user(&mut self, content: impl Into<String>) {
        self.messages.push(Message::user(json!(content.into())));
    }

    pub fn add_assistant(&mut self, content: impl Into<String>) {
        self.messages
            .push(Message::assistant(json!(content.into())));
    }

    pub fn clear(&mut self) {
        self.messages.clear();
    }

    pub fn fork(&self) -> Conversation<'a> {
        Conversation {
            router: self.router,
            dialect: self.dialect,
            system: self.system.clone(),
            messages: self.messages.clone(),
        }
    }

    pub fn send(&mut self, message: &str) -> Result<Completion, OpenGatewayError> {
        self.send_with_dialect(message, None)
    }

    pub fn chat(&mut self, message: &str) -> Result<Completion, OpenGatewayError> {
        self.send(message)
    }

    pub fn send_with_dialect(
        &mut self,
        message: &str,
        dialect: Option<Dialect>,
    ) -> Result<Completion, OpenGatewayError> {
        self.messages.push(Message::user(json!(message)));
        let request = Request {
            messages: self.messages.clone(),
            system: self.system.clone(),
            ..Default::default()
        };
        let completion = self
            .router
            .complete_with_dialect(request, dialect.unwrap_or(self.dialect))?;
        let mut assistant = Message::assistant(json!(completion.text));
        if !completion.tool_calls.is_empty() {
            assistant.tool_calls = completion.tool_calls.clone();
        }
        self.messages.push(assistant);
        Ok(completion)
    }
}
