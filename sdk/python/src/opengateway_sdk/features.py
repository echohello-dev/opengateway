"""Higher-level helpers: tool loops, conversations and batch jobs."""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from .router import Router
from .types import BatchItem, Completion, Message, Request, ToolLoopResult, coerce_request


def run_tool_loop(
    router: Router,
    request: Request | str | dict[str, Any],
    handlers: dict[str, Callable[[dict[str, Any]], Any]],
    *,
    dialect: str | None = None,
    max_iterations: int = 8,
) -> ToolLoopResult:
    """Run a tool loop until the model answers without tool calls."""

    if max_iterations < 1:
        raise ValueError("max_iterations must be >= 1")
    base = coerce_request(request)
    messages = list(base.messages)
    last_response: Completion | None = None
    for iteration in range(1, max_iterations + 1):
        current = replace(base, messages=list(messages))
        response = router.complete(current, dialect=dialect)
        last_response = response
        if not response.tool_calls:
            messages.append(Message(role="assistant", content=response.text))
            return ToolLoopResult(messages=messages, response=response, iterations=iteration)
        messages.append(
            Message(
                role="assistant",
                content=response.text,
                tool_calls=response.tool_calls,
            )
        )
        for call in response.tool_calls:
            handler = handlers.get(call.name)
            if handler is None:
                raise ValueError(f"no handler registered for tool '{call.name}'")
            try:
                arguments = call.parsed_arguments()
            except json.JSONDecodeError as exc:
                raise ValueError(f"tool '{call.name}' arguments are not valid JSON") from exc
            result = handler(arguments)
            content = result if isinstance(result, str) else json.dumps(result, default=str)
            messages.append(
                Message(
                    role="tool",
                    tool_call_id=call.id,
                    name=call.name,
                    content=content,
                )
            )
    raise RuntimeError(
        f"tool loop did not finish within {max_iterations} iterations"
        f"{f' (last finish: {last_response.finish_reason})' if last_response else ''}"
    )


def run_batch(
    router: Router,
    requests: list[Request | str | dict[str, Any]],
    *,
    dialect: str | None = None,
    concurrency: int = 4,
    raise_errors: bool = False,
) -> list[BatchItem]:
    """Client-side batch job helper preserving request order."""

    def one(index: int, request: Request | str | dict[str, Any]) -> BatchItem:
        try:
            return BatchItem(index=index, response=router.complete(request, dialect=dialect))
        except Exception as exc:
            return BatchItem(index=index, error=exc)

    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    if concurrency == 1 or len(requests) <= 1:
        results = [one(index, request) for index, request in enumerate(requests)]
    else:
        with ThreadPoolExecutor(max_workers=min(concurrency, len(requests) or 1)) as pool:
            results = list(pool.map(lambda pair: one(*pair), list(enumerate(requests))))
    if raise_errors:
        for item in results:
            if item.error is not None:
                raise item.error
    return results


class Conversation:
    """Client-side multi-turn conversation working across all dialects."""

    def __init__(
        self,
        router: Router,
        *,
        dialect: str | None = None,
        system: str | None = None,
        messages: list[Message] | None = None,
    ) -> None:
        self.router = router
        self.dialect = dialect or router.dialect
        self.system = system
        self._messages: list[Message] = list(messages or [])

    @property
    def messages(self) -> list[Message]:
        return list(self._messages)

    def history(self) -> list[dict[str, Any]]:
        return [
            {
                "role": message.role,
                "content": message.content,
                **({"name": message.name} if message.name else {}),
                **({"tool_call_id": message.tool_call_id} if message.tool_call_id else {}),
                **(
                    {"tool_calls": [call.to_dict() for call in message.tool_calls]}
                    if message.tool_calls
                    else {}
                ),
            }
            for message in self._messages
        ]

    def add(self, role: str, content: Any, **kwargs: Any) -> Message:
        message = Message(role=role, content=content, **kwargs)
        self._messages.append(message)
        return message

    def add_user(self, content: Any) -> Message:
        return self.add("user", content)

    def add_assistant(self, content: Any) -> Message:
        return self.add("assistant", content)

    def send(
        self,
        message: Request | str | dict[str, Any],
        *,
        dialect: str | None = None,
        **request_kwargs: Any,
    ) -> Completion:
        if isinstance(message, str):
            self.add_user(message)
            req = Request(
                messages=list(self._messages),
                system=self.system,
                **request_kwargs,
            )
        else:
            incoming = coerce_request(message)
            req = replace(
                incoming,
                messages=[*self._messages, *incoming.messages],
                system=incoming.system or self.system,
            )
        completion = self.router.complete(req, dialect=dialect or self.dialect)
        self.add_assistant(completion.text)
        if completion.tool_calls:
            self._messages[-1].tool_calls = list(completion.tool_calls)
        return completion

    chat = send

    def fork(self) -> Conversation:
        return Conversation(
            self.router,
            dialect=self.dialect,
            system=self.system,
            messages=list(self._messages),
        )

    def clear(self) -> None:
        self._messages.clear()

    def __len__(self) -> int:
        return len(self._messages)
