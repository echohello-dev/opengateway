"""Core ordered-route router, hooks/observers/sinks and high-level Router."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .clients import (
    AnthropicClient,
    GatewayClient,
    GoogleClient,
    LocalClient,
    OpenAIClient,
    OpenAICompatibleClient,
    ProviderClient,
)
from .errors import (
    AllRoutesFailedError,
    AttemptFailure,
    GatewayError,
    StructuredOutputParseError,
)
from .retry import RetryPolicy, exception_to_gateway_error, should_retry_error
from .types import (
    Capabilities,
    Completion,
    GatewayMetadata,
    LimitsResult,
    ModelsResult,
    Request,
    StreamEvent,
    StructuredResult,
    coerce_request,
    required_capabilities,
)


@dataclass
class HookContext:
    route: str
    provider: str | None
    model: str
    dialect: str
    attempt: int
    request: Request
    stream: bool = False


@dataclass
class Hooks:
    """Trusted in-process hooks. Observers/sinks never receive prompt text."""

    before_request: Callable[[HookContext], Request | None] | None = None
    after_response: Callable[[HookContext, Completion], None] | None = None
    on_error: Callable[[HookContext, GatewayError], None] | None = None
    after_attempt: Callable[[HookContext, GatewayError | None], None] | None = None


class Observer:
    """Base observer interface: receives metadata events only."""

    def on_event(self, event: dict[str, Any]) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class MemorySink(Observer):
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def on_event(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))


class JsonlSink(Observer):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def on_event(self, event: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, default=str) + "\n")


@dataclass
class Route:
    client: ProviderClient
    model: str
    name: str = ""
    provider: str | None = None
    dialect: str | None = None
    capabilities: Capabilities | dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.provider is None:
            self.provider = self.client.provider
        if not self.name:
            self.name = f"{self.provider}:{self.model}"

    def capabilities_for(self, dialect: str) -> Capabilities:
        base = self.client.capabilities_for(dialect)
        if self.capabilities is None:
            return base
        return base.merge(self.capabilities)


def _error_metadata(error: GatewayError) -> dict[str, Any]:
    # Metadata only, deliberately excludes error.message and body.
    return {
        "code": error.code,
        "status": error.status,
        "retryable": error.retryable,
        "retry_after_s": error.retry_after_seconds,
        "param": error.param,
        "request_id": error.request_id,
        "provider": error.provider,
    }


def _deliver(target: Any, event: dict[str, Any]) -> None:
    try:
        if hasattr(target, "on_event"):
            target.on_event(event)
        elif hasattr(target, "write"):
            target.write(event)
        elif callable(target):
            target(event)
    except Exception:
        # Observability must never break a model call.
        pass


class CoreRouter:
    """Lower-level ordered-route router with retries, hooks and observers."""

    def __init__(
        self,
        routes: list[Route],
        *,
        retry_policy: RetryPolicy | None = None,
        observers: list[Any] | None = None,
        sinks: list[Any] | None = None,
        hooks: Hooks | None = None,
        sleep: Callable[[float], None] | None = None,
        rand: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.routes = list(routes)
        self.retry_policy = retry_policy or RetryPolicy()
        self.observers: list[Any] = list(observers or [])
        self.sinks: list[Any] = list(sinks or [])
        self.hooks = hooks
        self._sleep = sleep or time.sleep
        self._rand = rand
        self._clock = clock or time.monotonic

    def _emit(self, kind: str, route: Route, dialect: str, attempt: int, **fields: Any) -> None:
        event: dict[str, Any] = {
            "event": kind,
            "timestamp": time.time(),
            "route": route.name,
            "provider": route.provider,
            "model": route.model,
            "dialect": dialect,
            "attempt": attempt,
        }
        event.update(fields)
        for target in [*self.observers, *self.sinks]:
            _deliver(target, event)

    def _capability_error(
        self, route: Route, dialect: str, required: set[str]
    ) -> GatewayError | None:
        caps = route.capabilities_for(dialect)
        missing = sorted(name for name in required if not getattr(caps, name, False))
        if dialect not in route.client.dialects:
            missing.insert(0, "dialect")
        if not missing:
            return None
        return GatewayError(
            f"route {route.name} does not support: {', '.join(missing)}",
            status=422,
            code="unsupported",
            retryable=False,
            param=missing[0],
            dialect=dialect,
            provider=route.provider,
        )

    def _apply_before_hook(self, context: HookContext) -> Request:
        if self.hooks and self.hooks.before_request is not None:
            updated = self.hooks.before_request(context)
            if isinstance(updated, Request):
                return updated
        return context.request

    def complete(
        self, request: Request | str | dict[str, Any], *, dialect: str | None = None
    ) -> Completion:
        base_request = coerce_request(request)
        requested_dialect = dialect or "openai"
        attempts: list[AttemptFailure] = []
        required = required_capabilities(base_request, stream=False)
        deadline = self._clock() + self.retry_policy.max_elapsed_s
        deadline_exceeded = False

        for route in self.routes:
            route_dialect = route.dialect or requested_dialect
            cap_error = self._capability_error(route, route_dialect, required)
            if cap_error is not None:
                attempts.append(
                    AttemptFailure(
                        route=route.name,
                        provider=route.provider,
                        model=route.model,
                        dialect=route_dialect,
                        attempt=1,
                        error=cap_error,
                        dispatched=False,
                    )
                )
                self._emit(
                    "route_skipped",
                    route,
                    route_dialect,
                    1,
                    code=cap_error.code,
                    status=cap_error.status,
                    dispatched=False,
                )
                continue

            current_request = base_request
            for attempt in range(1, self.retry_policy.max_attempts + 1):
                context = HookContext(
                    route=route.name,
                    provider=route.provider,
                    model=route.model,
                    dialect=route_dialect,
                    attempt=attempt,
                    request=current_request,
                )
                current_request = self._apply_before_hook(context)
                context = replace(context, request=current_request)
                self._emit("attempt_started", route, route_dialect, attempt, stream=False)
                started = time.monotonic()
                try:
                    completion = route.client.request(route_dialect, current_request, route.model)
                except Exception as exc:
                    error = exception_to_gateway_error(
                        exc, dialect=route_dialect, provider_hint=route.provider
                    )
                    duration_ms = round((time.monotonic() - started) * 1000.0, 3)
                    attempts.append(
                        AttemptFailure(
                            route=route.name,
                            provider=route.provider,
                            model=route.model,
                            dialect=route_dialect,
                            attempt=attempt,
                            error=error,
                            dispatched=True,
                        )
                    )
                    self._emit(
                        "attempt_failed",
                        route,
                        route_dialect,
                        attempt,
                        stream=False,
                        duration_ms=duration_ms,
                        dispatched=True,
                        **_error_metadata(error),
                    )
                    if self.hooks is not None:
                        if self.hooks.after_attempt is not None:
                            self.hooks.after_attempt(context, error)
                        if self.hooks.on_error is not None:
                            self.hooks.on_error(context, error)
                    if attempt >= self.retry_policy.max_attempts or not should_retry_error(error):
                        break
                    delay = self.retry_policy.compute_delay(
                        attempt,
                        retry_after_s=error.retry_after_seconds,
                        rand=self._rand() if self._rand else None,
                    )
                    remaining = deadline - self._clock()
                    if delay > remaining:
                        # The requested wait (for example a long Retry-After
                        # maintenance window) would exceed the caller's retry
                        # budget. Stop without sleeping and return this
                        # retryable error with its timing metadata intact.
                        deadline_exceeded = True
                        break
                    self._emit(
                        "retry_scheduled",
                        route,
                        route_dialect,
                        attempt + 1,
                        stream=False,
                        delay_s=delay,
                        code=error.code,
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue
                duration_ms = round((time.monotonic() - started) * 1000.0, 3)
                self._emit(
                    "attempt_succeeded",
                    route,
                    route_dialect,
                    attempt,
                    stream=False,
                    duration_ms=duration_ms,
                    status=completion.status,
                    usage=completion.usage.to_dict(),
                    gateway=completion.gateway.to_dict(),
                )
                if self.hooks is not None:
                    if self.hooks.after_attempt is not None:
                        self.hooks.after_attempt(context, None)
                    if self.hooks.after_response is not None:
                        self.hooks.after_response(context, completion)
                return completion
            if deadline_exceeded:
                break

        self._emit_request_failed(attempts, requested_dialect, stream=False)
        raise AllRoutesFailedError(attempts)

    def _emit_request_failed(
        self, attempts: list[AttemptFailure], dialect: str, *, stream: bool
    ) -> None:
        event = {
            "event": "request_failed",
            "timestamp": time.time(),
            "dialect": dialect,
            "stream": stream,
            "attempt_count": len(attempts),
            "attempts": [attempt.to_dict() for attempt in attempts],
        }
        for target in [*self.observers, *self.sinks]:
            _deliver(target, event)

    def stream(
        self, request: Request | str | dict[str, Any], *, dialect: str | None = None
    ) -> Iterator[StreamEvent]:
        base_request = coerce_request(request)
        requested_dialect = dialect or "openai"
        attempts: list[AttemptFailure] = []
        required = required_capabilities(base_request, stream=True)

        for route in self.routes:
            route_dialect = route.dialect or requested_dialect
            cap_error = self._capability_error(route, route_dialect, required)
            if cap_error is not None:
                attempts.append(
                    AttemptFailure(
                        route=route.name,
                        provider=route.provider,
                        model=route.model,
                        dialect=route_dialect,
                        attempt=1,
                        error=cap_error,
                        dispatched=False,
                    )
                )
                self._emit(
                    "route_skipped",
                    route,
                    route_dialect,
                    1,
                    stream=True,
                    code=cap_error.code,
                    status=cap_error.status,
                    dispatched=False,
                )
                continue

            context = HookContext(
                route=route.name,
                provider=route.provider,
                model=route.model,
                dialect=route_dialect,
                attempt=1,
                request=base_request,
                stream=True,
            )
            current_request = self._apply_before_hook(context)
            context = replace(context, request=current_request)
            self._emit("attempt_started", route, route_dialect, 1, stream=True)
            started = time.monotonic()
            generator: Iterator[StreamEvent] | None = None
            first: StreamEvent | None = None
            try:
                generator = route.client.stream(route_dialect, current_request, route.model)
                first = next(generator)
            except StopIteration:
                first = None
            except Exception as exc:
                error = exception_to_gateway_error(
                    exc, dialect=route_dialect, provider_hint=route.provider
                )
                duration_ms = round((time.monotonic() - started) * 1000.0, 3)
                attempts.append(
                    AttemptFailure(
                        route=route.name,
                        provider=route.provider,
                        model=route.model,
                        dialect=route_dialect,
                        attempt=1,
                        error=error,
                        dispatched=True,
                    )
                )
                self._emit(
                    "attempt_failed",
                    route,
                    route_dialect,
                    1,
                    stream=True,
                    duration_ms=duration_ms,
                    dispatched=True,
                    **_error_metadata(error),
                )
                if self.hooks is not None:
                    if self.hooks.after_attempt is not None:
                        self.hooks.after_attempt(context, error)
                    if self.hooks.on_error is not None:
                        self.hooks.on_error(context, error)
                if generator is not None:
                    with contextlib.suppress(Exception):
                        generator.close()  # type: ignore[attr-defined]
                continue

            self._emit("stream_started", route, route_dialect, 1, stream=True)
            if self.hooks is not None and self.hooks.after_attempt is not None:
                self.hooks.after_attempt(context, None)
            emitted = False
            try:
                if first is not None:
                    emitted = True
                    yield first
                    yield from generator  # type: ignore[union-attr,misc]
                duration_ms = round((time.monotonic() - started) * 1000.0, 3)
                self._emit(
                    "stream_completed",
                    route,
                    route_dialect,
                    1,
                    stream=True,
                    duration_ms=duration_ms,
                )
                return
            except Exception as exc:
                error = exception_to_gateway_error(
                    exc, dialect=route_dialect, provider_hint=route.provider
                )
                duration_ms = round((time.monotonic() - started) * 1000.0, 3)
                if emitted:
                    # Streams get one attempt per route; after output has
                    # been yielded we surface the error instead of falling back.
                    attempts.append(
                        AttemptFailure(
                            route=route.name,
                            provider=route.provider,
                            model=route.model,
                            dialect=route_dialect,
                            attempt=1,
                            error=error,
                            dispatched=True,
                        )
                    )
                    self._emit(
                        "stream_failed",
                        route,
                        route_dialect,
                        1,
                        stream=True,
                        duration_ms=duration_ms,
                        emitted=True,
                        **_error_metadata(error),
                    )
                    if self.hooks is not None and self.hooks.on_error is not None:
                        self.hooks.on_error(context, error)
                    raise error from exc
                attempts.append(
                    AttemptFailure(
                        route=route.name,
                        provider=route.provider,
                        model=route.model,
                        dialect=route_dialect,
                        attempt=1,
                        error=error,
                        dispatched=True,
                    )
                )
                self._emit(
                    "attempt_failed",
                    route,
                    route_dialect,
                    1,
                    stream=True,
                    duration_ms=duration_ms,
                    dispatched=True,
                    **_error_metadata(error),
                )
                if self.hooks is not None and self.hooks.on_error is not None:
                    self.hooks.on_error(context, error)
                continue
            finally:
                if generator is not None:
                    with contextlib.suppress(Exception):
                        generator.close()  # type: ignore[attr-defined]

        self._emit_request_failed(attempts, requested_dialect, stream=True)
        raise AllRoutesFailedError(attempts)

    def close(self) -> None:
        for route in self.routes:
            route.client.close()


class Router:
    """High-level catalogue router.

    Switch from gateway mode to direct-provider mode by changing only
    constructor options: ``mode="gateway"`` with ``gateway_api_key`` or
    ``mode="direct"`` with ``provider`` and ``provider_api_key``.
    """

    def __init__(
        self,
        model: str,
        *,
        mode: str = "gateway",
        base_url: str | None = None,
        gateway_api_key: str | None = None,
        provider: str | None = None,
        provider_api_key: str | None = None,
        dialect: str = "openai",
        retry_policy: RetryPolicy | None = None,
        capabilities: Capabilities | dict[str, Any] | None = None,
        observers: list[Any] | None = None,
        sinks: list[Any] | None = None,
        hooks: Hooks | None = None,
        headers: dict[str, str] | None = None,
        timeout_s: float = 30.0,
        http_client: Any = None,
        sleep: Callable[[float], None] | None = None,
        rand: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if mode not in {"gateway", "direct"}:
            raise ValueError("mode must be 'gateway' or 'direct'")
        self.model = model
        self.mode = mode
        self.dialect = dialect
        if dialect not in {"openai", "responses", "anthropic", "gemini"}:
            raise ValueError(f"unsupported dialect: {dialect}")

        if mode == "gateway":
            if provider_api_key is not None:
                raise ValueError(
                    "provider_api_key is only accepted in direct mode; "
                    "gateway mode uses gateway_api_key"
                )
            if not gateway_api_key:
                raise ValueError("gateway_api_key is required in gateway mode")
            gateway_url = base_url or "http://localhost:8080"
            client: ProviderClient = GatewayClient(
                base_url=gateway_url,
                gateway_api_key=gateway_api_key,
                headers=headers,
                timeout_s=timeout_s,
                http_client=http_client,
                capabilities=capabilities,
            )
            route_model = model
        else:
            if gateway_api_key is not None:
                raise ValueError(
                    "gateway_api_key is only accepted in gateway mode; "
                    "direct mode uses provider_api_key"
                )
            if not provider:
                raise ValueError("provider is required in direct mode")
            normalized = provider.lower().replace("_", "-")
            provider_aliases = {
                "openai-compatible": "openai-compatible",
                "openai-compat": "openai-compatible",
                "compatible": "openai-compatible",
                "local": "local",
                "ollama": "local",
                "openai": "openai",
                "anthropic": "anthropic",
                "google": "google",
                "gemini": "google",
            }
            canonical_provider = provider_aliases.get(normalized)
            if canonical_provider is None:
                raise ValueError(f"unsupported direct provider: {provider}")
            self.provider = canonical_provider
            if canonical_provider == "openai":
                if not provider_api_key:
                    raise ValueError("provider_api_key is required for the openai provider")
                client = OpenAIClient(
                    base_url=base_url or "https://api.openai.com/v1",
                    api_key=provider_api_key,
                    headers=headers,
                    timeout_s=timeout_s,
                    http_client=http_client,
                    capabilities=capabilities,
                )
            elif canonical_provider == "anthropic":
                if not provider_api_key:
                    raise ValueError("provider_api_key is required for the anthropic provider")
                client = AnthropicClient(
                    base_url=base_url or "https://api.anthropic.com",
                    api_key=provider_api_key,
                    headers=headers,
                    timeout_s=timeout_s,
                    http_client=http_client,
                    capabilities=capabilities,
                )
            elif canonical_provider == "google":
                if not provider_api_key:
                    raise ValueError("provider_api_key is required for the google provider")
                client = GoogleClient(
                    base_url=base_url or "https://generativelanguage.googleapis.com",
                    api_key=provider_api_key,
                    headers=headers,
                    timeout_s=timeout_s,
                    http_client=http_client,
                    capabilities=capabilities,
                )
            elif canonical_provider == "openai-compatible":
                if not base_url:
                    raise ValueError("base_url is required for the openai-compatible provider")
                client = OpenAICompatibleClient(
                    base_url=base_url,
                    api_key=provider_api_key,
                    headers=headers,
                    timeout_s=timeout_s,
                    http_client=http_client,
                    capabilities=capabilities,
                )
            else:
                if not base_url:
                    raise ValueError("base_url is required for the local provider")
                client = LocalClient(
                    base_url=base_url,
                    api_key=provider_api_key,
                    headers=headers,
                    timeout_s=timeout_s,
                    http_client=http_client,
                    capabilities=capabilities,
                )
            route_model = self._direct_model(model, canonical_provider)

        self._client = client
        self._route = Route(
            client=client,
            model=route_model,
            name="router",
            provider=client.provider,
            capabilities=capabilities,
        )
        self._core = CoreRouter(
            [self._route],
            retry_policy=retry_policy,
            observers=observers,
            sinks=sinks,
            hooks=hooks,
            sleep=sleep,
            rand=rand,
            clock=clock,
        )

    @staticmethod
    def _direct_model(model: str, provider: str) -> str:
        prefixes = {
            "openai": ("openai",),
            "anthropic": ("anthropic",),
            "google": ("google", "gemini"),
            "openai-compatible": ("openai-compatible", "openai"),
            "local": ("local",),
        }.get(provider, (provider,))
        if "/" in model:
            head, rest = model.split("/", 1)
            if head.lower() in prefixes:
                return rest
        return model

    def complete(
        self, request: Request | str | dict[str, Any], *, dialect: str | None = None
    ) -> Completion:
        target = dialect or self.dialect
        try:
            return self._core.complete(request, dialect=target)
        except AllRoutesFailedError as exc:
            if exc.last_error is not None:
                raise exc.last_error from exc
            raise

    def chat(self, request: Request | str | dict[str, Any]) -> Completion:
        return self.complete(request, dialect="openai")

    def responses(self, request: Request | str | dict[str, Any]) -> Completion:
        return self.complete(request, dialect="responses")

    def messages(self, request: Request | str | dict[str, Any]) -> Completion:
        return self.complete(request, dialect="anthropic")

    def generate_content(self, request: Request | str | dict[str, Any]) -> Completion:
        return self.complete(request, dialect="gemini")

    def stream(
        self, request: Request | str | dict[str, Any], *, dialect: str | None = None
    ) -> Iterator[StreamEvent]:
        target = dialect or self.dialect
        try:
            yield from self._core.stream(request, dialect=target)
        except AllRoutesFailedError as exc:
            if exc.last_error is not None:
                raise exc.last_error from exc
            raise

    def stream_chat(self, request: Request | str | dict[str, Any]) -> Iterator[StreamEvent]:
        return self.stream(request, dialect="openai")

    def stream_responses(self, request: Request | str | dict[str, Any]) -> Iterator[StreamEvent]:
        return self.stream(request, dialect="responses")

    def stream_messages(self, request: Request | str | dict[str, Any]) -> Iterator[StreamEvent]:
        return self.stream(request, dialect="anthropic")

    def stream_generate_content(
        self, request: Request | str | dict[str, Any]
    ) -> Iterator[StreamEvent]:
        return self.stream(request, dialect="gemini")

    def structured(
        self,
        request: Request | str | dict[str, Any],
        *,
        schema: dict[str, Any] | None = None,
        parser: Callable[[Any], Any] | None = None,
        dialect: str | None = None,
    ) -> StructuredResult:
        req = coerce_request(request)
        if schema is not None:
            req = replace(req, schema=schema)
        if req.schema is None and req.response_format is None:
            raise ValueError("structured output requires a schema or response_format")
        completion = self.complete(req, dialect=dialect)
        try:
            parsed = json.loads(completion.text)
        except json.JSONDecodeError as exc:
            raise StructuredOutputParseError(
                f"structured output is not valid JSON: {exc}", cause=exc
            ) from exc
        if parser is not None:
            try:
                parsed = parser(parsed)
            except Exception as exc:
                raise StructuredOutputParseError(
                    f"structured output failed typed parsing: {exc}", cause=exc
                ) from exc
        return StructuredResult(data=parsed, text=completion.text, response=completion)

    def tool_loop(
        self,
        request: Request | str | dict[str, Any],
        handlers: dict[str, Callable[[dict[str, Any]], Any]],
        *,
        dialect: str | None = None,
        max_iterations: int = 8,
    ) -> Any:
        from .features import run_tool_loop

        return run_tool_loop(
            self, request, handlers, dialect=dialect, max_iterations=max_iterations
        )

    def batch(
        self,
        requests: list[Request | str | dict[str, Any]],
        *,
        dialect: str | None = None,
        concurrency: int = 4,
        raise_errors: bool = False,
    ) -> Any:
        from .features import run_batch

        return run_batch(
            self,
            requests,
            dialect=dialect,
            concurrency=concurrency,
            raise_errors=raise_errors,
        )

    def list_models(
        self, *, dialect: str | None = None, include_unavailable: bool = False
    ) -> ModelsResult:
        if not isinstance(self._client, GatewayClient):
            raise ValueError("model listing requires gateway mode")
        raw, headers = self._client.list_models(
            dialect=dialect or self.dialect, include_unavailable=include_unavailable
        )
        if isinstance(raw.get("data"), list):
            models = list(raw["data"])
        elif isinstance(raw.get("models"), list):
            models = list(raw["models"])
        else:
            models = []
        return ModelsResult(
            models=models,
            raw=raw,
            headers=headers,
            gateway=GatewayMetadata.from_headers(headers),
        )

    def get_model(self, model_id: str, *, dialect: str | None = None) -> dict[str, Any]:
        if not isinstance(self._client, GatewayClient):
            raise ValueError("model lookup requires gateway mode")
        raw, _ = self._client.get_model(model_id, dialect=dialect or self.dialect)
        return raw

    def limits(self) -> LimitsResult:
        if not isinstance(self._client, GatewayClient):
            raise ValueError("limits lookup requires gateway mode")
        raw, headers = self._client.limits()
        return LimitsResult(
            data=raw,
            raw=raw,
            headers=headers,
            gateway=GatewayMetadata.from_headers(headers),
        )

    def close(self) -> None:
        self._core.close()

    def __enter__(self) -> Router:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
