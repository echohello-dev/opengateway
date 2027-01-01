"""Fidelity negotiation, degradation reports and structured-output checks.

ADR-004 §5-§6:

- ``x-og-fidelity: strict | best_effort`` selects the policy (default
  ``best_effort``).
- Under ``strict`` an unsupported field raises ``422 unsupported`` naming
  the field before provider dispatch (including streaming requests).
- Under ``best_effort`` fields the selected route cannot honour are
  dropped or approximated when safe, and the response carries a JSON
  ``x-og-degradation`` header describing requested vs effective values.
  Fields that cannot be degraded safely (streaming, images/files and
  oversized prompts) are still refused.
- Structured-output requests (``response_format`` json_object /
  json_schema) are checked against the response; a violation raises the
  stable ``structured_output_failed`` signal instead of looking like an
  ordinary success.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from opengateway.capabilities import ModelCapabilities
from opengateway.errors import (
    InvalidRequestError,
    StructuredOutputError,
    UnsupportedError,
)

FidelityPolicy = Literal["strict", "best_effort"]
Action = Literal["dropped", "approximated"]

FIDELITY_HEADER = "x-og-fidelity"
DEGRADATION_HEADER = "x-og-degradation"
DEFAULT_FIDELITY: FidelityPolicy = "best_effort"

TOOLS_FIELDS = ("tools", "functions", "tool_choice", "function_call", "parallel_tool_calls")
REASONING_FIELDS = (
    "reasoning_effort",
    "reasoning",
    "reasoning_budget",
    "reasoning_max_tokens",
    "thinking",
    "thinking_budget",
)
OUTPUT_TOKEN_FIELDS = ("max_tokens", "max_completion_tokens")
WEB_SEARCH_FIELDS = ("web_search", "web_search_options")
WEB_SEARCH_TOOL_TYPES = frozenset({"web_search", "web_search_preview"})
IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})
FILE_PART_TYPES = frozenset({"file", "input_file", "file_url"})
MAX_SCHEMA_DEPTH = 32
MAX_SCHEMA_NODES = 1000
MAX_PATTERN_LENGTH = 256


def _unsafe_pattern(pattern: str) -> bool:
    """Conservatively reject patterns that can cause catastrophic backtracking."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        return True
    lowered = pattern
    # A repeated group containing a quantifier or alternation is the common
    # catastrophic-backtracking shape (e.g. ``(a+)+``, ``(a|aa)+``).
    index = 0
    in_class = False
    escaped = False
    while index < len(lowered):
        char = lowered[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\":
            escaped = True
            index += 1
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "(" and not in_class:
            depth = 1
            cursor = index + 1
            inner_class = False
            inner_escape = False
            has_quantifier = False
            has_alternation = False
            while cursor < len(lowered) and depth > 0:
                current = lowered[cursor]
                if inner_escape:
                    inner_escape = False
                elif current == "\\":
                    inner_escape = True
                elif current == "[":
                    inner_class = True
                elif current == "]":
                    inner_class = False
                elif not inner_class and current == "(":
                    depth += 1
                elif not inner_class and current == ")":
                    depth -= 1
                    if depth == 0:
                        break
                elif not inner_class and current in "+*{?":
                    has_quantifier = True
                elif not inner_class and current == "|":
                    has_alternation = True
                cursor += 1
            if cursor < len(lowered) and lowered[cursor] == ")":
                after = cursor + 1
                if (
                    after < len(lowered)
                    and lowered[after] in "+*{?"
                    and (has_quantifier or has_alternation)
                ):
                    return True
        index += 1
    return False


def validate_json_schema_definition(schema: Any) -> None:
    """Bound client-supplied JSON Schema depth/nodes and reject unsafe regexes."""
    if not isinstance(schema, (dict, list, bool)):
        return
    stack: list[tuple[Any, int]] = [(schema, 0)]
    nodes = 0
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > MAX_SCHEMA_NODES:
            raise InvalidRequestError(
                f"response_format schema exceeds maximum node count ({MAX_SCHEMA_NODES})"
            )
        if depth > MAX_SCHEMA_DEPTH:
            raise InvalidRequestError(
                f"response_format schema exceeds maximum depth ({MAX_SCHEMA_DEPTH})"
            )
        if isinstance(current, dict):
            pattern = current.get("pattern")
            if isinstance(pattern, str) and _unsafe_pattern(pattern):
                raise InvalidRequestError(
                    "response_format schema pattern is too long or too complex"
                )
            for value in current.values():
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(current, list):
            for value in current:
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))


def parse_fidelity_policy(header_value: str | None) -> FidelityPolicy:
    """Parse ``x-og-fidelity``; missing/empty uses the best_effort default."""
    if header_value is None or not header_value.strip():
        return DEFAULT_FIDELITY
    value = header_value.strip().lower()
    if value == "strict":
        return "strict"
    if value == "best_effort":
        return "best_effort"
    raise InvalidRequestError(
        f"invalid {FIDELITY_HEADER} header: {header_value!r}; expected 'strict' or 'best_effort'"
    )


@dataclass(frozen=True, slots=True)
class Degradation:
    """One requested vs effective field change in a degradation report."""

    field: str
    requested: Any
    effective: Any
    action: Action
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "requested": self.requested,
            "effective": self.effective,
            "action": self.action,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class NegotiationResult:
    """Effective request body plus any best-effort degradations."""

    body: dict[str, Any]
    policy: FidelityPolicy
    degradations: tuple[Degradation, ...] = ()

    @property
    def degraded(self) -> bool:
        return bool(self.degradations)

    def headers(self) -> dict[str, str]:
        if not self.degradations:
            return {}
        report = {
            "policy": self.policy,
            "degraded": True,
            "changes": [item.to_dict() for item in self.degradations],
        }
        value = json.dumps(report, separators=(",", ":"), default=str)
        return {DEGRADATION_HEADER: value}


def _is_requested(value: Any) -> bool:
    if value is None:
        return False
    return not (isinstance(value, (list, dict, str)) and len(value) == 0)


def _wants_stream(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def _requires_structured_output(response_format: Any) -> bool:
    if not isinstance(response_format, dict):
        return False
    kind = response_format.get("type")
    if kind == "text":
        return False
    return kind in {"json_object", "json_schema", "grammar"}


def _message_part_fields(
    messages: Any,
) -> tuple[list[str], list[str]]:
    """Collect paths of image and file content parts in ``messages``."""
    image_fields: list[str] = []
    file_fields: list[str] = []
    if not isinstance(messages, list):
        return image_fields, file_fields
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part_index, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            part_type = part.get("type")
            if part_type in IMAGE_PART_TYPES:
                image_fields.append(f"messages[{index}].content[{part_index}].{part_type}")
            elif part_type in FILE_PART_TYPES:
                file_fields.append(f"messages[{index}].content[{part_index}].{part_type}")
    return image_fields, file_fields


def _estimate_prompt_tokens(messages: Any) -> int:
    try:
        chars = len(json.dumps(messages, default=str))
    except (TypeError, ValueError):
        chars = 0
    return max(1, chars // 4)


def _web_search_tool_entries(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    return [
        tool
        for tool in tools
        if isinstance(tool, dict) and tool.get("type") in WEB_SEARCH_TOOL_TYPES
    ]


def _mapped_field(field: str, field_map: Mapping[str, str]) -> str:
    """Translate a canonical field path to the caller's dialect field name."""
    if not field_map:
        return field
    if field in field_map:
        return field_map[field]
    mapped = field
    for canonical, external in field_map.items():
        if canonical in {"messages", "input", "contents"} and mapped.startswith(canonical):
            mapped = mapped.replace(canonical, external, 1)
        elif mapped.endswith(f".{canonical}"):
            mapped = mapped[: -len(canonical)] + external
    return mapped


def negotiate_request(
    body: dict[str, Any],
    capabilities: ModelCapabilities,
    policy: FidelityPolicy,
    *,
    field_map: Mapping[str, str] | None = None,
) -> NegotiationResult:
    """Check ``body`` against ``capabilities`` and apply ``policy``.

    Returns the effective body to dispatch plus a degradation list.
    Raises :class:`UnsupportedError` (422 ``unsupported``) when strict
    mode finds an unsupported field, or when best_effort encounters a
    field that cannot be degraded safely. ``field_map`` maps canonical
    internal field names back to the caller's dialect names for error and
    degradation reports.
    """
    effective = dict(body)
    degradations: list[Degradation] = []
    aliases: Mapping[str, str] = field_map or {}

    def refuse(field: str, reason: str) -> UnsupportedError:
        return UnsupportedError(_mapped_field(field, aliases), reason)

    def record(
        field: str,
        requested: Any,
        effective_value: Any,
        action: Action,
        reason: str,
    ) -> None:
        if policy == "strict":
            raise refuse(field, reason)
        degradations.append(
            Degradation(_mapped_field(field, aliases), requested, effective_value, action, reason)
        )

    # ── Tools ────────────────────────────────────────────────────────────
    if not capabilities.tools:
        for field in TOOLS_FIELDS:
            value = effective.get(field)
            if not _is_requested(value):
                continue
            record(field, value, None, "dropped", "tools_not_supported")
            effective.pop(field, None)

    # ── Structured output ────────────────────────────────────────────────
    response_format = effective.get("response_format")
    if _requires_structured_output(response_format) and not capabilities.structured_output:
        record(
            "response_format",
            response_format,
            None,
            "dropped",
            "structured_output_not_supported",
        )
        effective.pop("response_format", None)

    # ── Reasoning controls ───────────────────────────────────────────────
    if not capabilities.reasoning:
        for field in REASONING_FIELDS:
            value = effective.get(field)
            if not _is_requested(value):
                continue
            record(field, value, None, "dropped", "reasoning_not_supported")
            effective.pop(field, None)

    # ── Images and files (cannot be dropped without altering the prompt) ─
    image_fields, file_fields = _message_part_fields(effective.get("messages"))
    if image_fields and not capabilities.images:
        raise refuse(image_fields[0], "images_not_supported")
    if _is_requested(effective.get("files")) and not capabilities.files:
        raise refuse("files", "files_not_supported")
    if file_fields and not capabilities.files:
        raise refuse(file_fields[0], "files_not_supported")

    # ── Web search ───────────────────────────────────────────────────────
    if not capabilities.web_search:
        for field in WEB_SEARCH_FIELDS:
            value = effective.get(field)
            if not _is_requested(value):
                continue
            record(field, value, None, "dropped", "web_search_not_supported")
            effective.pop(field, None)
        tools = effective.get("tools")
        entries = _web_search_tool_entries(tools)
        if entries and isinstance(tools, list):
            requested = [entry.get("type") for entry in entries]
            if policy == "strict":
                raise refuse("tools", "web_search_not_supported")
            remaining = [
                tool
                for tool in tools
                if not (isinstance(tool, dict) and tool.get("type") in WEB_SEARCH_TOOL_TYPES)
            ]
            if remaining:
                effective["tools"] = remaining
            else:
                effective.pop("tools", None)
            degradations.append(
                Degradation(
                    _mapped_field("tools", aliases),
                    requested,
                    remaining if remaining else None,
                    "dropped",
                    "web_search_not_supported",
                )
            )

    # ── Streaming (no safe approximation) ────────────────────────────────
    if not capabilities.streaming and _wants_stream(effective.get("stream")):
        raise refuse("stream", "streaming_not_supported")

    # ── Context and output token limits ──────────────────────────────────
    messages = effective.get("messages")
    prompt_tokens = _estimate_prompt_tokens(messages)
    context_limit: int | None = None
    if capabilities.context_window is not None:
        if prompt_tokens > capabilities.context_window:
            raise refuse("messages", "context_window_exceeded")
        context_limit = capabilities.context_window - prompt_tokens

    for field in OUTPUT_TOKEN_FIELDS:
        value = effective.get(field)
        if not isinstance(value, int) or isinstance(value, bool):
            continue
        limits: list[int] = []
        if capabilities.max_output_tokens is not None:
            limits.append(capabilities.max_output_tokens)
        if context_limit is not None:
            limits.append(context_limit)
        if not limits:
            continue
        limit = min(limits)
        if value <= limit:
            continue
        reason = (
            "max_output_tokens_exceeded"
            if capabilities.max_output_tokens is not None
            and limit == capabilities.max_output_tokens
            else "context_window_exceeded"
        )
        record(field, value, limit, "approximated", reason)
        effective[field] = limit

    return NegotiationResult(effective, policy, tuple(degradations))


# ── Structured output enforcement ───────────────────────────────────────


@dataclass(frozen=True, slots=True)
class StructuredOutputRequirement:
    """Normalised ``response_format`` requirement for a request."""

    kind: Literal["json_object", "json_schema"]
    schema: dict[str, Any] | None = None
    name: str | None = None


def structured_output_requirement(body: dict[str, Any]) -> StructuredOutputRequirement | None:
    response_format = body.get("response_format")
    if not isinstance(response_format, dict):
        return None
    kind = response_format.get("type")
    if kind not in {"json_object", "json_schema"}:
        return None
    if kind == "json_object":
        return StructuredOutputRequirement(kind="json_object")
    json_schema = response_format.get("json_schema")
    schema: dict[str, Any] | None = None
    name: str | None = None
    if isinstance(json_schema, dict):
        raw_schema = json_schema.get("schema")
        if isinstance(raw_schema, dict):
            schema = raw_schema
        if isinstance(json_schema.get("name"), str):
            name = json_schema["name"]
    if schema is not None:
        validate_json_schema_definition(schema)
    return StructuredOutputRequirement(kind="json_schema", schema=schema, name=name)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _validate_schema(
    instance: Any,
    schema: Any,
    path: str = "$",
    *,
    _depth: int = 0,
) -> str | None:
    """Validate the JSON Schema subset commonly used by structured output."""
    if schema is True or not isinstance(schema, dict):
        return None
    if schema is False:
        return f"{path}: schema is false"
    if _depth > MAX_SCHEMA_DEPTH:
        return f"{path}: schema exceeds maximum depth"

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_type(instance, expected_type):
            return f"{path}: expected {expected_type}"
    elif isinstance(expected_type, list) and not any(
        isinstance(item, str) and _matches_type(instance, item) for item in expected_type
    ):
        return f"{path}: expected one of {expected_type}"

    if "const" in schema and instance != schema["const"]:
        return f"{path}: value does not match const"
    enum = schema.get("enum")
    if isinstance(enum, list) and instance not in enum:
        return f"{path}: value is not in enum"

    for combinator in ("allOf",):
        branches = schema.get(combinator)
        if isinstance(branches, list):
            for branch in branches:
                error = _validate_schema(instance, branch, path, _depth=_depth + 1)
                if error is not None:
                    return error
    for combinator in ("anyOf", "oneOf"):
        branches = schema.get(combinator)
        if isinstance(branches, list) and branches:
            matches = [
                b
                for b in branches
                if _validate_schema(instance, b, path, _depth=_depth + 1) is None
            ]
            if combinator == "anyOf" and not matches:
                return f"{path}: does not match any schema in anyOf"
            if combinator == "oneOf" and len(matches) != 1:
                return f"{path}: must match exactly one schema in oneOf"

    if isinstance(instance, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in instance:
                    return f"{path}: missing required property {key!r}"
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, subschema in properties.items():
                if key in instance:
                    error = _validate_schema(
                        instance[key], subschema, f"{path}.{key}", _depth=_depth + 1
                    )
                    if error is not None:
                        return error
        additional = schema.get("additionalProperties")
        if additional is False and isinstance(properties, dict):
            for key in instance:
                if key not in properties:
                    return f"{path}: unexpected property {key!r}"
        elif isinstance(additional, dict) and isinstance(properties, dict):
            for key, value in instance.items():
                if key not in properties:
                    error = _validate_schema(value, additional, f"{path}.{key}", _depth=_depth + 1)
                    if error is not None:
                        return error

    if isinstance(instance, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, value in enumerate(instance):
                error = _validate_schema(value, items, f"{path}[{index}]", _depth=_depth + 1)
                if error is not None:
                    return error
        elif isinstance(items, list):
            for index, (value, subschema) in enumerate(zip(instance, items, strict=False)):
                error = _validate_schema(value, subschema, f"{path}[{index}]", _depth=_depth + 1)
                if error is not None:
                    return error

    if isinstance(instance, str):
        if isinstance(schema.get("minLength"), int) and len(instance) < schema["minLength"]:
            return f"{path}: shorter than minLength"
        if isinstance(schema.get("maxLength"), int) and len(instance) > schema["maxLength"]:
            return f"{path}: longer than maxLength"
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if re.search(pattern, instance) is None:
                    return f"{path}: does not match pattern"
            except re.error:
                pass

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            return f"{path}: below minimum"
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and instance > maximum:
            return f"{path}: above maximum"

    return None


def check_structured_output(
    requirement: StructuredOutputRequirement | None, content: Any
) -> str | None:
    """Return a reason when ``content`` violates ``requirement``, else None."""
    if requirement is None:
        return None
    if not isinstance(content, str):
        return "response content is not a JSON string"
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return "response content is not valid JSON"
    if requirement.kind == "json_object":
        if not isinstance(parsed, dict):
            return "response content is not a JSON object"
        return None
    if requirement.schema is not None:
        try:
            validate_json_schema_definition(requirement.schema)
        except InvalidRequestError as exc:
            return str(exc.message)
        error = _validate_schema(parsed, requirement.schema)
        if error is not None:
            return error
    return None


def check_response_structured_output(
    requirement: StructuredOutputRequirement | None, envelope: dict[str, Any]
) -> str | None:
    """Check a non-streaming Chat Completions envelope."""
    if requirement is None:
        return None
    choices = envelope.get("choices")
    content: Any = None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = message.get("content")
    return check_structured_output(requirement, content)


def extract_stream_delta_content(chunk: str) -> str:
    """Extract ``choices[].delta.content`` text from one SSE data payload."""
    try:
        payload = json.loads(chunk)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    pieces: list[str] = []
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str):
                    pieces.append(content)
    return "".join(pieces)


def structured_output_error(reason: str) -> StructuredOutputError:
    return StructuredOutputError(reason)


def context_window_tokens(messages: Any) -> int:
    """Public estimate used by tests and future count_tokens routes."""
    return _estimate_prompt_tokens(messages)
