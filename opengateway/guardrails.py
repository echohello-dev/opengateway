"""Deterministic input/output guardrails pipeline.

Rules are configured declaratively through ``GUARDRAILS_JSON`` and can also
be managed at runtime through ``/admin/v1/guardrails`` (process-local).
Every rule names a built-in deterministic plugin, a stage (``input`` or
``output``), a mode (``observe``, ``deny`` or ``modify``), optional
workspace/model scoping and a fail-closed error policy.

Built-in plugins (no network/LLM calls):

* ``deny_terms`` - deny/observe when configured literal terms appear
* ``regex_deny`` - deny/observe when configured regular expressions match
* ``redact_patterns`` - modify matching text with a replacement string
* ``max_chars`` - deny/observe/modify text longer than a character budget

Streaming responses are guarded chunk by chunk: modifications and denies
apply to each upstream chunk's text deltas. Matches that span chunk
boundaries are not detected; use a buffered proxy or non-streaming response
when whole-message inspection is required. Input guardrails always inspect
the complete request before dispatch.
"""

from __future__ import annotations

import contextlib
import copy
import fnmatch
import json
import re
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Literal

from opengateway.audit import record_audit_event
from opengateway.config import Settings, get_settings
from opengateway.errors import GuardrailBlockedError, InvalidRequestError

Stage = Literal["input", "output"]
Mode = Literal["observe", "deny", "modify"]

_RULE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEXT_PART_TYPES = frozenset(
    {"text", "input_text", "output_text", "reasoning", "reasoning_text", "thinking"}
)
_PLUGIN_MODIFIES: dict[str, bool] = {
    "deny_terms": False,
    "regex_deny": False,
    "redact_patterns": True,
    "max_chars": True,
}


@dataclass(frozen=True, slots=True)
class GuardrailRule:
    id: str
    stage: Stage
    plugin: str
    mode: Mode
    config: Mapping[str, Any]
    workspaces: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    fail_closed: bool = True

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "stage": self.stage,
            "plugin": self.plugin,
            "mode": self.mode,
            "config": dict(self.config),
            "workspaces": list(self.workspaces),
            "models": list(self.models),
            "fail_closed": self.fail_closed,
        }


def _normalize_patterns(rule_id: str, config: Mapping[str, Any]) -> list[re.Pattern[str]]:
    raw = config.get("patterns")
    if not isinstance(raw, list) or not raw or not all(isinstance(p, str) and p for p in raw):
        raise InvalidRequestError(
            f"guardrail {rule_id}: config.patterns must be a non-empty list of strings"
        )
    case_sensitive = bool(config.get("case_sensitive", True))
    flags = 0 if case_sensitive else re.IGNORECASE
    compiled: list[re.Pattern[str]] = []
    for pattern in raw:
        try:
            compiled.append(re.compile(str(pattern), flags))
        except re.error as exc:
            raise InvalidRequestError(
                f"guardrail {rule_id}: invalid regular expression in config.patterns"
            ) from exc
    return compiled


def validate_rule_config(rule_id: str, plugin: str, config: Mapping[str, Any]) -> None:
    if plugin == "deny_terms":
        terms = config.get("terms")
        if (
            not isinstance(terms, list)
            or not terms
            or not all(isinstance(term, str) and term for term in terms)
        ):
            raise InvalidRequestError(
                f"guardrail {rule_id}: config.terms must be a non-empty list of strings"
            )
    elif plugin in {"regex_deny", "redact_patterns"}:
        _normalize_patterns(rule_id, config)
        if plugin == "redact_patterns":
            replacement = config.get("replacement", "[REDACTED]")
            if not isinstance(replacement, str):
                raise InvalidRequestError(
                    f"guardrail {rule_id}: config.replacement must be a string"
                )
    elif plugin == "max_chars":
        max_chars = config.get("max_chars")
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars <= 0:
            raise InvalidRequestError(
                f"guardrail {rule_id}: config.max_chars must be a positive integer"
            )
    else:
        raise InvalidRequestError(f"guardrail {rule_id}: unknown plugin {plugin!r}")


def parse_rule(raw: Mapping[str, Any]) -> GuardrailRule:
    rule_id = raw.get("id")
    if not isinstance(rule_id, str) or not _RULE_ID_RE.match(rule_id):
        raise InvalidRequestError(
            "guardrail id must be 1-64 characters of letters, digits, '.', '_' or '-'"
        )
    stage = str(raw.get("stage") or "").strip().lower()
    if stage not in {"input", "output"}:
        raise InvalidRequestError("guardrail stage must be 'input' or 'output'")
    plugin = str(raw.get("plugin") or "").strip().lower()
    mode = str(raw.get("mode") or "").strip().lower()
    if mode not in {"observe", "deny", "modify"}:
        raise InvalidRequestError("guardrail mode must be 'observe', 'deny' or 'modify'")
    config_raw = raw.get("config") or {}
    if not isinstance(config_raw, Mapping):
        raise InvalidRequestError("guardrail config must be an object")
    config = dict(config_raw)
    validate_rule_config(rule_id, plugin, config)
    if mode == "modify" and not _PLUGIN_MODIFIES.get(plugin, False):
        raise InvalidRequestError(
            f"guardrail {rule_id}: plugin {plugin!r} does not support mode 'modify'"
        )
    workspaces_raw = raw.get("workspaces") or []
    models_raw = raw.get("models") or []
    if not isinstance(workspaces_raw, list) or not all(
        isinstance(item, str) and item for item in workspaces_raw
    ):
        raise InvalidRequestError("guardrail workspaces must be a list of workspace IDs")
    if not isinstance(models_raw, list) or not all(
        isinstance(item, str) and item for item in models_raw
    ):
        raise InvalidRequestError("guardrail models must be a list of model IDs or glob patterns")
    fail_closed = raw.get("fail_closed", True)
    if not isinstance(fail_closed, bool):
        raise InvalidRequestError("guardrail fail_closed must be a boolean")
    return GuardrailRule(
        id=rule_id,
        stage=stage,  # type: ignore[arg-type]
        plugin=plugin,
        mode=mode,  # type: ignore[arg-type]
        config=config,
        workspaces=tuple(str(item) for item in workspaces_raw),
        models=tuple(str(item) for item in models_raw),
        fail_closed=fail_closed,
    )


# ── Runtime store (config rules + process-local admin overrides) ────────────


_runtime_lock = threading.Lock()
_runtime_rules: dict[str, GuardrailRule] = {}


def reset_guardrail_state() -> None:
    """Clear admin-managed runtime rules. Used by tests."""
    with _runtime_lock:
        _runtime_rules.clear()


def config_rules(settings: Settings | None = None) -> list[GuardrailRule]:
    resolved = settings or get_settings()
    rules: list[GuardrailRule] = []
    for raw in resolved.guardrails:
        if not isinstance(raw, Mapping):
            raise InvalidRequestError("GUARDRAILS_JSON entries must be objects")
        rules.append(parse_rule(raw))
    return rules


def effective_rules(settings: Settings | None = None) -> list[GuardrailRule]:
    resolved = settings or get_settings()
    configured = config_rules(resolved)
    with _runtime_lock:
        runtime = list(_runtime_rules.values())
    by_id = {rule.id: rule for rule in configured}
    order = [rule.id for rule in configured]
    for rule in runtime:
        if rule.id not in by_id:
            order.append(rule.id)
        by_id[rule.id] = rule
    return [by_id[rule_id] for rule_id in order]


def get_rule(rule_id: str, settings: Settings | None = None) -> GuardrailRule | None:
    for rule in effective_rules(settings):
        if rule.id == rule_id:
            return rule
    return None


def save_runtime_rule(raw: Mapping[str, Any]) -> GuardrailRule:
    rule = parse_rule(raw)
    with _runtime_lock:
        _runtime_rules[rule.id] = rule
    return rule


def delete_runtime_rule(rule_id: str, settings: Settings | None = None) -> bool:
    if any(rule.id == rule_id for rule in config_rules(settings)):
        raise InvalidRequestError(
            f"guardrail {rule_id!r} comes from GUARDRAILS_JSON; remove it from configuration"
        )
    with _runtime_lock:
        return _runtime_rules.pop(rule_id, None) is not None


# ── Text extraction and rewriting ───────────────────────────────────────────


def _message_texts(message: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, Mapping):
                continue
            part_type = part.get("type")
            text = part.get("text")
            if isinstance(text, str) and (part_type in _TEXT_PART_TYPES or part_type is None):
                texts.append(text)
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            if isinstance(function, Mapping) and isinstance(function.get("arguments"), str):
                texts.append(str(function["arguments"]))
    return texts


def _filter_text_parts(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, Mapping):
            continue
        part_type = part.get("type")
        if isinstance(part.get("text"), str) and (
            part_type in _TEXT_PART_TYPES or part_type is None
        ):
            parts.append(part)  # type: ignore[arg-type]
    return parts


def _extract_texts(stage: Stage, payload: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    if stage == "input":
        messages = payload.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, Mapping):
                    texts.extend(_message_texts(message))
        return texts
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            message = choice.get("message")
            if isinstance(message, Mapping):
                texts.extend(_message_texts(message))
    return texts


def _replace_all_texts(
    stage: Stage, payload: dict[str, Any], new_texts: list[str]
) -> dict[str, Any]:
    iterator = iter(new_texts)

    def next_text(original: str) -> str:
        try:
            return next(iterator)
        except StopIteration:
            return original

    if stage == "input":
        messages = payload.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if not isinstance(message, dict):
                    continue
                content = message.get("content")
                if isinstance(content, str):
                    message["content"] = next_text(content)
                elif isinstance(content, list):
                    for part in _filter_text_parts(message):
                        if isinstance(part.get("text"), str):
                            part["text"] = next_text(str(part["text"]))
                tool_calls = message.get("tool_calls")
                if isinstance(tool_calls, list):
                    for call in tool_calls:
                        if not isinstance(call, dict):
                            continue
                        function = call.get("function")
                        if isinstance(function, dict) and isinstance(
                            function.get("arguments"), str
                        ):
                            function["arguments"] = next_text(str(function["arguments"]))
        return payload
    choices = payload.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = next_text(content)
            elif isinstance(content, list):
                for part in _filter_text_parts(message):
                    if isinstance(part.get("text"), str):
                        part["text"] = next_text(str(part["text"]))
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function")
                    if isinstance(function, dict) and isinstance(function.get("arguments"), str):
                        function["arguments"] = next_text(str(function["arguments"]))
    return payload


def _chunk_texts(payload: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return texts
    for choice in choices:
        if not isinstance(choice, Mapping):
            continue
        delta = choice.get("delta")
        if isinstance(delta, Mapping):
            content = delta.get("content")
            if isinstance(content, str):
                texts.append(content)
            tool_calls = delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, Mapping):
                        continue
                    function = call.get("function")
                    if isinstance(function, Mapping) and isinstance(function.get("arguments"), str):
                        texts.append(str(function["arguments"]))
    return texts


def _replace_chunk_texts(payload: dict[str, Any], new_texts: list[str]) -> dict[str, Any]:
    iterator = iter(new_texts)

    def next_text(original: str) -> str:
        try:
            return next(iterator)
        except StopIteration:
            return original

    choices = payload.get("choices")
    if not isinstance(choices, list):
        return payload
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        content = delta.get("content")
        if isinstance(content, str):
            delta["content"] = next_text(content)
        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if isinstance(function, dict) and isinstance(function.get("arguments"), str):
                    function["arguments"] = next_text(str(function["arguments"]))
    return payload


# ── Plugin evaluation ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _RuleOutcome:
    rule: GuardrailRule
    triggered: bool
    modified_texts: list[str] | None
    detail: str | None = None


def _evaluate_texts(
    rule: GuardrailRule, texts: list[str]
) -> tuple[bool, list[str] | None, str | None]:
    joined = "\n".join(texts)
    config = rule.config
    if rule.plugin == "deny_terms":
        terms = [str(term) for term in config.get("terms", [])]
        case_sensitive = bool(config.get("case_sensitive", False))
        haystack = joined if case_sensitive else joined.lower()
        matched = []
        for index, term in enumerate(terms):
            needle = term if case_sensitive else term.lower()
            if needle and needle in haystack:
                matched.append(index)
        if matched:
            return True, None, f"matched deny term index {matched[0]}"
        return False, None, None
    if rule.plugin == "regex_deny":
        patterns = _normalize_patterns(rule.id, config)
        for index, pattern in enumerate(patterns):
            if pattern.search(joined):
                return True, None, f"matched deny pattern index {index}"
        return False, None, None
    if rule.plugin == "redact_patterns":
        patterns = _normalize_patterns(rule.id, config)
        replacement = str(config.get("replacement", "[REDACTED]"))
        changed = False
        matched_index: int | None = None
        new_texts: list[str] = []
        for text in texts:
            updated = text
            for index, pattern in enumerate(patterns):
                updated, count = pattern.subn(replacement, updated)
                if count:
                    changed = True
                    if matched_index is None:
                        matched_index = index
            new_texts.append(updated)
        if changed:
            return True, new_texts, f"redacted pattern index {matched_index}"
        return False, None, None
    if rule.plugin == "max_chars":
        max_chars = int(config["max_chars"])
        if sum(len(text) for text in texts) <= max_chars:
            return False, None, None
        remaining = max_chars
        truncated: list[str] = []
        for text in texts:
            if remaining <= 0:
                truncated.append("")
                continue
            piece = text[:remaining]
            truncated.append(piece)
            remaining -= len(piece)
        return True, truncated, f"text exceeded max_chars {max_chars}"
    raise InvalidRequestError(f"unknown guardrail plugin: {rule.plugin}")


def _rule_matches(rule: GuardrailRule, *, model: str | None, workspace: str | None) -> bool:
    if rule.stage not in {"input", "output"}:
        return False
    if rule.models:
        if not model:
            return False
        if not any(
            fnmatch.fnmatchcase(model, pattern) or model == pattern for pattern in rule.models
        ):
            return False
    if rule.workspaces:
        if not workspace:
            return False
        if not any(
            fnmatch.fnmatchcase(workspace, pattern) or workspace == pattern
            for pattern in rule.workspaces
        ):
            return False
    return True


def _finding(rule: GuardrailRule, action: str, detail: str | None = None) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "rule_id": rule.id,
        "plugin": rule.plugin,
        "stage": rule.stage,
        "mode": rule.mode,
        "action": action,
    }
    if detail:
        finding["detail"] = detail
    return finding


def _record_findings(
    findings: list[dict[str, Any]],
    *,
    stage: Stage,
    model: str | None,
    workspace: str | None,
    trace: Any,
    key_id: str | None,
    request_id: str | None,
) -> None:
    if not findings:
        return
    if trace is not None and hasattr(trace, "record_guardrails"):
        with contextlib.suppress(Exception):
            trace.record_guardrails(findings)
    actions = {str(item.get("action")) for item in findings}
    blocked = "blocked" in actions or "error" in actions
    rule_ids = sorted({str(item.get("rule_id")) for item in findings})
    with contextlib.suppress(Exception):
        record_audit_event(
            key_id or "anonymous",
            "guardrail.blocked" if blocked else "guardrail.enforced",
            model or "-",
            outcome="denied" if blocked else "success",
            details={
                "stage": stage,
                "rule_ids": rule_ids,
                "actions": sorted(actions),
            },
            workspace_id=workspace,
            request_id=request_id,
        )


def _run_rule(
    rule: GuardrailRule,
    texts: list[str],
    *,
    stage: Stage,
    payload: Mapping[str, Any],
    streaming: bool = False,
) -> _RuleOutcome:
    triggered, new_texts, detail = _evaluate_texts(rule, texts)
    modified = None
    if triggered and rule.mode == "modify" and new_texts is not None:
        modified = new_texts
    return _RuleOutcome(rule=rule, triggered=triggered, modified_texts=modified, detail=detail)


def _execute_rules(
    stage: Stage,
    payload: Mapping[str, Any],
    matched: list[GuardrailRule],
    *,
    streaming: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], GuardrailBlockedError | None]:
    """Return (modified payload or None, findings, blocked error or None)."""
    texts_for = _chunk_texts if streaming else (lambda value: _extract_texts(stage, value))
    replace_for = (
        _replace_chunk_texts
        if streaming
        else (lambda value, new_texts: _replace_all_texts(stage, value, new_texts))
    )
    current: Mapping[str, Any] = payload
    modified_payload: dict[str, Any] | None = None
    findings: list[dict[str, Any]] = []
    for rule in matched:
        try:
            outcome = _run_rule(
                rule,
                texts_for(current),
                stage=stage,
                payload=current,
                streaming=streaming,
            )
        except Exception as exc:
            finding = _finding(rule, "error", type(exc).__name__)
            findings.append(finding)
            if rule.fail_closed:
                finding["action"] = "blocked"
                findings[-1] = _finding(rule, "blocked", "fail_closed")
                error = GuardrailBlockedError(f"guardrail {rule.id} failed closed")
                return modified_payload, findings, error
            continue
        if not outcome.triggered:
            continue
        if outcome.modified_texts is not None and rule.mode == "modify":
            base = (
                modified_payload if modified_payload is not None else copy.deepcopy(dict(payload))
            )
            modified_payload = replace_for(base, outcome.modified_texts)
            current = modified_payload
            findings.append(_finding(rule, "modified", outcome.detail))
            continue
        if rule.mode == "deny":
            findings.append(_finding(rule, "blocked", outcome.detail))
            return (
                modified_payload,
                findings,
                GuardrailBlockedError(f"guardrail {rule.id} blocked the request"),
            )
        findings.append(_finding(rule, "observed", outcome.detail))
    return modified_payload, findings, None


# ── Public pipeline API ─────────────────────────────────────────────────────


def _settings_and_rules(
    settings: Settings | None,
    *,
    stage: Stage,
    model: str | None,
    workspace: str | None,
) -> tuple[Settings, list[GuardrailRule], str]:
    resolved = settings or get_settings()
    execution = str(getattr(resolved, "guardrail_execution", "sequential")).lower()
    rules = [
        rule
        for rule in effective_rules(resolved)
        if rule.stage == stage and _rule_matches(rule, model=model, workspace=workspace)
    ]
    return resolved, rules, execution


def _run_pipeline(
    stage: Stage,
    payload: dict[str, Any],
    *,
    model: str | None,
    workspace: str | None,
    trace: Any = None,
    key_id: str | None = None,
    request_id: str | None = None,
    settings: Settings | None = None,
    streaming: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _resolved, matched, execution = _settings_and_rules(
        settings, stage=stage, model=model, workspace=workspace
    )
    if not matched:
        return payload, []
    if (
        execution == "parallel"
        and len(matched) > 1
        and not any(rule.mode == "modify" for rule in matched)
    ):
        try:
            with ThreadPoolExecutor(max_workers=min(4, len(matched))) as pool:
                futures = [
                    pool.submit(
                        _run_rule,
                        rule,
                        _chunk_texts(payload) if streaming else _extract_texts(stage, payload),
                        stage=stage,
                        payload=payload,
                        streaming=streaming,
                    )
                    for rule in matched
                ]
                outcomes = [future.result() for future in futures]
        except Exception:
            # A failing hook falls back to the sequential path so its
            # fail_closed policy is applied deterministically.
            outcomes = None
        if outcomes is None:
            modified, findings, blocked_error = _execute_rules(
                stage, payload, matched, streaming=streaming
            )
            _record_findings(
                findings,
                stage=stage,
                model=model,
                workspace=workspace,
                trace=trace,
                key_id=key_id,
                request_id=request_id,
            )
            if blocked_error is not None:
                raise blocked_error
            return modified if modified is not None else payload, findings
        findings = []
        blocked: GuardrailBlockedError | None = None
        for outcome in outcomes:
            if not outcome.triggered:
                continue
            if outcome.rule.mode == "deny" and blocked is None:
                findings.append(_finding(outcome.rule, "blocked", outcome.detail))
                blocked = GuardrailBlockedError(f"guardrail {outcome.rule.id} blocked the request")
            else:
                findings.append(_finding(outcome.rule, "observed", outcome.detail))
        _record_findings(
            findings,
            stage=stage,
            model=model,
            workspace=workspace,
            trace=trace,
            key_id=key_id,
            request_id=request_id,
        )
        if blocked is not None:
            raise blocked
        return payload, findings
    modified, findings, blocked = _execute_rules(stage, payload, matched, streaming=streaming)
    _record_findings(
        findings,
        stage=stage,
        model=model,
        workspace=workspace,
        trace=trace,
        key_id=key_id,
        request_id=request_id,
    )
    if blocked is not None:
        raise blocked
    return modified if modified is not None else payload, findings


def run_input_guardrails(
    body: dict[str, Any],
    *,
    model: str | None,
    workspace: str | None = None,
    trace: Any = None,
    key_id: str | None = None,
    request_id: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    result, _findings = _run_pipeline(
        "input",
        body,
        model=model,
        workspace=workspace,
        trace=trace,
        key_id=key_id,
        request_id=request_id,
        settings=settings,
    )
    return result


def run_output_guardrails(
    envelope: dict[str, Any],
    *,
    model: str | None,
    workspace: str | None = None,
    trace: Any = None,
    key_id: str | None = None,
    request_id: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    result, _findings = _run_pipeline(
        "output",
        envelope,
        model=model,
        workspace=workspace,
        trace=trace,
        key_id=key_id,
        request_id=request_id,
        settings=settings,
    )
    return result


def apply_stream_output_guardrails(
    chunk: str,
    *,
    model: str | None,
    workspace: str | None = None,
    trace: Any = None,
    key_id: str | None = None,
    request_id: str | None = None,
    settings: Settings | None = None,
) -> tuple[str, GuardrailBlockedError | None]:
    """Guard one upstream SSE payload chunk.

    Returns ``(possibly rewritten chunk, blocked error)``. Non-JSON chunks
    pass through unchanged. Whole-message patterns spanning multiple chunks
    are a documented limitation of streaming inspection.
    """
    _resolved, matched, _execution = _settings_and_rules(
        settings, stage="output", model=model, workspace=workspace
    )
    if not matched:
        return chunk, None
    try:
        payload = json.loads(chunk)
    except (json.JSONDecodeError, TypeError):
        return chunk, None
    if not isinstance(payload, dict):
        return chunk, None
    modified, findings, blocked = _execute_rules("output", payload, matched, streaming=True)
    _record_findings(
        findings,
        stage="output",
        model=model,
        workspace=workspace,
        trace=trace,
        key_id=key_id,
        request_id=request_id,
    )
    if modified is not None:
        return json.dumps(modified, separators=(",", ":")), blocked
    return chunk, blocked


def validate_guardrail_settings(settings: Settings | None = None) -> None:
    """Validate configured rules eagerly (used by startup validation)."""
    resolved = settings or get_settings()
    for raw in resolved.guardrails:
        if not isinstance(raw, Mapping):
            raise InvalidRequestError("GUARDRAILS_JSON entries must be objects")
        parse_rule(raw)
    if str(resolved.guardrail_execution).lower() not in {"sequential", "parallel"}:
        raise InvalidRequestError("GUARDRAIL_EXECUTION must be sequential or parallel")
