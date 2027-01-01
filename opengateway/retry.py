"""Bounded provider retry policy: exponential backoff, jitter and Retry-After.

The policy is provider-agnostic and intentionally small so the scheduling
loop stays explicit (no third-party retry library internals). Delays are
bounded by a per-request retry time budget: if an upstream hint asks for a
longer wait than the remaining budget, the retry is skipped rather than
sleeping past the caller's patience.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

_RETRY_AFTER_MS_HEADERS = ("retry-after-ms", "x-ms-retry-after-ms")


def _header_map(exc: BaseException) -> Mapping[str, str] | None:
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        if response is not None:
            return response.headers
    headers = getattr(exc, "headers", None)
    if isinstance(headers, Mapping):
        return headers
    return None


def _parse_non_negative(value: str) -> float | None:
    try:
        parsed = float(value.strip())
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in {float("inf"), float("-inf")}:
        return None
    return max(0.0, parsed)


def parse_retry_after(
    exc: BaseException,
    *,
    now: datetime | None = None,
) -> tuple[float | None, str | None]:
    """Extract an upstream retry hint in seconds.

    Supports ``retry-after-ms``, ``x-ms-retry-after-ms`` and ``Retry-After``
    (numeric seconds or an HTTP date). Returns ``(seconds, header_name)``;
    invalid or absent headers return ``(None, None)``.
    """
    headers = _header_map(exc)
    if headers is None:
        return None, None
    lowered = {str(key).lower(): str(value) for key, value in headers.items()}
    for name in _RETRY_AFTER_MS_HEADERS:
        if name in lowered:
            milliseconds = _parse_non_negative(lowered[name])
            if milliseconds is not None:
                return milliseconds / 1000.0, name
    raw = lowered.get("retry-after")
    if raw is None:
        return None, None
    seconds = _parse_non_negative(raw)
    if seconds is not None:
        return seconds, "retry-after"
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None, None
    if when is None:
        return None, None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    reference = now or datetime.now(UTC)
    return max(0.0, (when - reference).total_seconds()), "retry-after"


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    base_delay_seconds: float = 0.25
    max_delay_seconds: float = 8.0
    jitter_fraction: float = 0.25
    time_budget_seconds: float = 30.0
    same_target_attempts: int = 1

    @classmethod
    def from_settings(cls, settings: Any) -> RetryPolicy:
        return cls(
            base_delay_seconds=float(settings.retry_backoff_base_seconds),
            max_delay_seconds=float(settings.retry_backoff_max_seconds),
            jitter_fraction=float(settings.retry_jitter_fraction),
            time_budget_seconds=float(settings.retry_time_budget_seconds),
            same_target_attempts=int(settings.retry_same_target_attempts),
        )

    def compute_delay(
        self,
        retry_index: int,
        *,
        rng: random.Random | None = None,
    ) -> float:
        """Exponential delay with ± jitter, capped at ``max_delay_seconds``."""
        if self.base_delay_seconds <= 0 or self.max_delay_seconds <= 0:
            return 0.0
        index = max(0, retry_index)
        # Avoid overflow for large retry indexes.
        exponent = min(index, 32)
        raw = min(self.base_delay_seconds * (2**exponent), self.max_delay_seconds)
        factor = 1.0
        if self.jitter_fraction > 0:
            jitter: float = (
                float(rng.uniform(-self.jitter_fraction, self.jitter_fraction))
                if rng is not None
                else float(random.uniform(-self.jitter_fraction, self.jitter_fraction))
            )
            factor = 1.0 + jitter
        jittered: float = float(raw) * float(factor)
        return float(max(0.0, min(jittered, float(self.max_delay_seconds))))


@dataclass(frozen=True, slots=True)
class RetryPlan:
    """Result of planning one retry wait.

    ``delay_seconds`` is the wait to perform (0 when skipped/not retryable).
    ``skipped_seconds`` records a provider hint or backoff that exceeded the
    remaining retry budget so traces explain why no wait happened.
    """

    delay_seconds: float = 0.0
    source: str | None = None
    retry_after_seconds: float | None = None
    retry_after_header: str | None = None
    skipped_seconds: float | None = None
    skipped_reason: str | None = None

    @property
    def should_wait(self) -> bool:
        return self.source is not None and self.skipped_reason is None

    def to_metadata(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.source is not None:
            payload["retry_wait_ms"] = round(self.delay_seconds * 1000.0, 3)
            payload["retry_wait_source"] = self.source
        if self.retry_after_seconds is not None:
            payload["retry_after_seconds"] = round(self.retry_after_seconds, 6)
        if self.retry_after_header is not None:
            payload["retry_after_header"] = self.retry_after_header
        if self.skipped_seconds is not None:
            payload["retry_skipped_ms"] = round(self.skipped_seconds * 1000.0, 3)
        if self.skipped_reason is not None:
            payload["retry_skipped_reason"] = self.skipped_reason
        return payload


class RetryController:
    """Per-request retry budget and scheduler state."""

    def __init__(
        self,
        policy: RetryPolicy,
        *,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
        time_budget_seconds: float | None = None,
    ) -> None:
        self.policy = policy
        self._rng = rng
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._budget = (
            policy.time_budget_seconds if time_budget_seconds is None else time_budget_seconds
        )
        self._spent = 0.0
        self._retry_index = 0

    @property
    def budget_seconds(self) -> float:
        return self._budget

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self._clock() - self._started)

    def remaining_seconds(self) -> float:
        wall_remaining = max(0.0, self._budget - self.elapsed_seconds)
        planned_remaining = max(0.0, self._budget - self._spent)
        return min(wall_remaining, planned_remaining)

    def plan(self, exc: BaseException) -> RetryPlan:
        """Plan the next wait for ``exc`` and advance the retry index."""
        hint, header_name = parse_retry_after(exc)
        if hint is not None:
            candidate = hint
            source = "retry-after"
        else:
            candidate = self.policy.compute_delay(self._retry_index, rng=self._rng)
            source = "backoff"
        self._retry_index += 1
        if candidate <= 0:
            return RetryPlan(
                delay_seconds=0.0,
                source=source,
                retry_after_seconds=hint,
                retry_after_header=header_name,
            )
        remaining = self.remaining_seconds()
        if candidate > remaining + 1e-9:
            return RetryPlan(
                delay_seconds=0.0,
                source=source,
                retry_after_seconds=hint,
                retry_after_header=header_name,
                skipped_seconds=candidate,
                skipped_reason=(
                    "retry_hint_exceeds_budget"
                    if source == "retry-after"
                    else "retry_budget_exhausted"
                ),
            )
        self._spent += candidate
        return RetryPlan(
            delay_seconds=candidate,
            source=source,
            retry_after_seconds=hint,
            retry_after_header=header_name,
        )


async def wait_for_retry(
    delay_seconds: float,
    *,
    cancel: threading.Event | None = None,
    poll_interval_seconds: float = 0.05,
) -> bool:
    """Sleep up to ``delay_seconds``; return False if cancelled while waiting."""
    if delay_seconds <= 0:
        return not (cancel is not None and cancel.is_set())
    if cancel is None:
        await asyncio.sleep(delay_seconds)
        return True
    deadline = time.monotonic() + delay_seconds
    while True:
        if cancel.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        await asyncio.sleep(min(poll_interval_seconds, remaining))


# Keep a module attribute so unit tests can patch the sleeper without touching
# asyncio globally.
sleeper = wait_for_retry
