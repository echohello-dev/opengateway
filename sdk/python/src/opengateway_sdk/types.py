"""Shared data types for the OpenGateway Python SDK."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, TypeVar

Dialect = Literal["openai", "responses", "anthropic", "gemini"]
T = TypeVar("T")

DEFAULT_TOOL_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str = "{}"

    def parsed_arguments(self) -> dict[str, Any]:
        if not self.arguments.strip():
            return {}
        value = json.loads(self.arguments)
        return value if isinstance(value, dict) else {"value": value}

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class Message:
    role: str
    content: Any = ""
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Message:
        calls: list[ToolCall] = []
        for call in raw.get("tool_calls") or []:
            if isinstance(call, ToolCall):
                calls.append(call)
            elif isinstance(call, dict):
                if "function" in call and isinstance(call["function"], dict):
                    fn = call["function"]
                    calls.append(
                        ToolCall(
                            id=str(call.get("id") or ""),
                            name=str(fn.get("name") or ""),
                            arguments=str(fn.get("arguments") or "{}"),
                        )
                    )
                else:
                    calls.append(
                        ToolCall(
                            id=str(call.get("id") or ""),
                            name=str(call.get("name") or ""),
                            arguments=str(call.get("arguments") or "{}"),
                        )
                    )
        return cls(
            role=str(raw.get("role") or "user"),
            content=raw.get("content", ""),
            name=raw.get("name"),
            tool_call_id=raw.get("tool_call_id"),
            tool_calls=calls,
        )


@dataclass
class Tool:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_TOOL_SCHEMA))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass
class Request:
    """Dialect-neutral request passed to a Router or CoreRouter.

    ``schema``/``response_format`` request structured output. ``extra`` is
    merged into the dialect payload after canonical fields and can carry
    dialect-specific options such as ``top_k`` or ``stop``.
    """

    messages: list[Message] = field(default_factory=list)
    system: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    tools: list[Tool | dict[str, Any]] = field(default_factory=list)
    tool_choice: Any = None
    schema: dict[str, Any] | None = None
    schema_name: str = "response"
    response_format: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_prompt(
        cls,
        prompt: Any,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
        tools: list[Tool | dict[str, Any]] | None = None,
        schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Request:
        messages = prompt if isinstance(prompt, list) else [Message(role="user", content=prompt)]
        return cls(
            messages=messages,
            system=system,
            max_tokens=max_tokens,
            tools=list(tools or []),
            schema=schema,
            **kwargs,
        )

    def with_schema(self, schema: dict[str, Any], *, name: str | None = None) -> Request:
        return replace(self, schema=schema, schema_name=name or self.schema_name)


def coerce_request(request: Request | str | dict[str, Any]) -> Request:
    if isinstance(request, Request):
        return replace(request)
    if isinstance(request, str):
        return Request(messages=[Message(role="user", content=request)])
    if not isinstance(request, dict):
        raise TypeError("request must be a Request, string or mapping")
    known = {
        "messages",
        "system",
        "max_tokens",
        "temperature",
        "top_p",
        "tools",
        "tool_choice",
        "schema",
        "schema_name",
        "response_format",
        "reasoning_effort",
        "extra",
        "headers",
    }
    raw_messages = request.get("messages", [])
    if isinstance(raw_messages, str):
        messages = [Message(role="user", content=raw_messages)]
    else:
        messages = [
            item if isinstance(item, Message) else Message.from_dict(item) for item in raw_messages
        ]
    tools: list[Tool | dict[str, Any]] = []
    for item in request.get("tools") or []:
        if isinstance(item, Tool):
            tools.append(item)
        elif isinstance(item, dict) and "type" not in item and "input_schema" not in item:
            tools.append(Tool(**item))
        else:
            tools.append(item)
    extra = dict(request.get("extra") or {})
    for key, value in request.items():
        if key not in known:
            extra[key] = value
    return Request(
        messages=messages,
        system=request.get("system"),
        max_tokens=request.get("max_tokens"),
        temperature=request.get("temperature"),
        top_p=request.get("top_p"),
        tools=tools,
        tool_choice=request.get("tool_choice"),
        schema=request.get("schema"),
        schema_name=request.get("schema_name") or "response",
        response_format=request.get("response_format"),
        reasoning_effort=request.get("reasoning_effort"),
        extra=extra,
        headers=dict(request.get("headers") or {}),
    )


@dataclass
class GatewayMetadata:
    request_id: str | None = None
    error_code: str | None = None
    should_retry: bool | None = None
    budget_remaining_usd: float | None = None
    budget_limit_usd: float | None = None
    budget_scope: str | None = None
    budget_window: str | None = None
    budget_reset: str | None = None
    degradation: dict[str, Any] | None = None
    model_trust: str | None = None
    structured_output_failed: bool = False
    available_providers: list[str] = field(default_factory=list)
    limit_scope: str | None = None
    limit_kind: str | None = None

    @classmethod
    def from_headers(cls, headers: dict[str, str] | None) -> GatewayMetadata:
        h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}

        def as_float(name: str) -> float | None:
            try:
                return float(h[name]) if name in h else None
            except ValueError:
                return None

        def as_bool(name: str) -> bool | None:
            if name not in h:
                return None
            value = h[name].strip().lower()
            if value in {"true", "1", "yes"}:
                return True
            if value in {"false", "0", "no"}:
                return False
            return None

        degradation: dict[str, Any] | None = None
        if "x-og-degradation" in h:
            try:
                parsed = json.loads(h["x-og-degradation"])
                degradation = parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                degradation = None
        providers = [
            item.strip()
            for item in h.get("x-og-available-providers", "").split(",")
            if item.strip()
        ]
        return cls(
            request_id=h.get("x-request-id") or h.get("request-id") or h.get("x-og-request-id"),
            error_code=h.get("x-og-error-code"),
            should_retry=as_bool("x-should-retry"),
            budget_remaining_usd=as_float("x-og-budget-remaining-usd"),
            budget_limit_usd=as_float("x-og-budget-limit-usd"),
            budget_scope=h.get("x-og-budget-scope"),
            budget_window=h.get("x-og-budget-window"),
            budget_reset=h.get("x-og-budget-reset"),
            degradation=degradation,
            model_trust=h.get("x-og-model-trust"),
            structured_output_failed=h.get("x-og-structured-output") == "failed",
            available_providers=providers,
            limit_scope=h.get("x-og-limit-scope"),
            limit_kind=h.get("x-og-limit-kind"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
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
            "available_providers": list(self.available_providers),
            "limit_scope": self.limit_scope,
            "limit_kind": self.limit_kind,
        }


@dataclass
class Completion:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    response_id: str | None = None
    dialect: str = "openai"
    raw: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    gateway: GatewayMetadata = field(default_factory=GatewayMetadata)
    status: int = 200

    def json(self) -> Any:
        return json.loads(self.text)

    def parse(self, parser: Callable[[Any], T]) -> T:
        return parser(self.json())


@dataclass
class StreamEvent:
    type: str
    text: str | None = None
    tool_call: ToolCall | None = None
    tool_index: int | None = None
    arguments_delta: str | None = None
    usage: Usage | None = None
    finish_reason: str | None = None
    gateway: GatewayMetadata | None = None
    raw: dict[str, Any] | None = None


@dataclass
class StructuredResult:
    data: Any
    text: str
    response: Completion


@dataclass
class ToolLoopResult:
    messages: list[Message]
    response: Completion
    iterations: int


@dataclass
class BatchItem:
    index: int
    response: Completion | None = None
    error: Exception | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.response is not None


@dataclass
class ModelsResult:
    models: list[dict[str, Any]]
    raw: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    gateway: GatewayMetadata = field(default_factory=GatewayMetadata)


@dataclass
class LimitsResult:
    data: dict[str, Any]
    raw: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    gateway: GatewayMetadata = field(default_factory=GatewayMetadata)


@dataclass
class Capabilities:
    """Declared features for a provider client or a route.

    The core router checks the capabilities required by a request before
    dispatch, so an unsupported route is skipped without a network call.
    """

    streaming: bool = True
    tools: bool = True
    structured_output: bool = True
    reasoning: bool = True
    images: bool = True
    files: bool = False
    web_search: bool = False

    def supports(self, required: set[str] | frozenset[str]) -> bool:
        return all(bool(getattr(self, name, False)) for name in required)

    def merge(self, overrides: Capabilities | dict[str, Any] | None) -> Capabilities:
        if overrides is None:
            return replace(self)
        if isinstance(overrides, Capabilities):
            return overrides
        values = {f: getattr(self, f) for f in self.__dataclass_fields__}
        for key, value in overrides.items():
            if key in values and isinstance(value, bool):
                values[key] = value
        return Capabilities(**values)

    def to_dict(self) -> dict[str, bool]:
        return {name: bool(getattr(self, name)) for name in self.__dataclass_fields__}


def required_capabilities(request: Request, *, stream: bool) -> set[str]:
    """Infer the route capabilities a canonical request needs."""

    required: set[str] = set()
    if stream:
        required.add("streaming")
    if request.tools:
        required.add("tools")
        for tool in request.tools:
            if isinstance(tool, dict):
                tool_type = str(tool.get("type") or "")
                if tool_type.startswith("web_search") or "googleSearch" in tool:
                    required.add("web_search")
    if request.schema is not None:
        required.add("structured_output")
    if request.response_format is not None:
        fmt_type = request.response_format.get("type")
        if fmt_type != "text":
            required.add("structured_output")
    if request.reasoning_effort is not None:
        required.add("reasoning")
    if any(key in request.extra for key in ("reasoning", "thinking", "reasoning_effort")):
        required.add("reasoning")
    for message in request.messages:
        content = message.content
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                part_type = part.get("type")
                if part_type in {"image", "image_url", "input_image"}:
                    required.add("images")
                if part_type in {"file", "input_file"}:
                    required.add("files")
    return required
